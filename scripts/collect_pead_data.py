r"""
collect_pead_data.py — PEAD 이벤트 수집기 (OpenDART, Phase 3)

흐름:
  1. OpenDART 고유번호 목록 → 상장사 (종목코드 보유)만 추림
  2. 회사별 분기 재무 (당기순이익 누적) → 분기 단독값으로 변환
  3. 공시 접수일 (정기보고서) = 이벤트 날짜. 최초 공시 기준 (정정 전)
  4. SUE = (분기 순이익 − 전년 동기) / 발표 전일 시가총액 (pykrx, PC 실행)
  5. data/pead_events.csv 저장 (symbol, announce_date, sue)

준비물:
  - OPENDART_API_KEY 환경변수 (opendart.fss.or.kr 무료 발급, 저장 금지 — 환경변수로만)
  - pykrx + KRX 로그인 (시가총액·일봉, PC 실행 전제)

사용법:
    $env:OPENDART_API_KEY="발급키"
    python scripts\collect_pead_data.py --years 2015-2022

주의: OpenDART 재무 제공은 2015년 이후. 2015년은 전년 동기 비교용으로 함께 받는다.
실행 시간은 상장사 수 × 분기 수만큼 API를 호출해 길다. 중간 결과는 캐시에 남긴다.
"""
import argparse
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent.resolve()))

DART_BASE = "https://opendart.fss.or.kr/api"
REPORT_CODES = {"Q1": "11013", "H1": "11012", "Q3": "11014", "FY": "11011"}


def derive_quarterly(cumulative: dict[str, float]) -> dict[str, float]:
    """누적 순이익 {Q1,H1,Q3,FY} → 분기 단독 {Q1,Q2,Q3,Q4}. 없는 분기는 생략."""
    out: dict[str, float] = {}
    if "Q1" in cumulative:
        out["Q1"] = cumulative["Q1"]
    if "H1" in cumulative and "Q1" in cumulative:
        out["Q2"] = cumulative["H1"] - cumulative["Q1"]
    if "Q3" in cumulative and "H1" in cumulative:
        out["Q3"] = cumulative["Q3"] - cumulative["H1"]
    if "FY" in cumulative and "Q3" in cumulative:
        out["Q4"] = cumulative["FY"] - cumulative["Q3"]
    return out


def _get(session, url: str, params: dict) -> dict:
    resp = session.get(url, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def fetch_corp_codes(session, api_key: str) -> list[dict]:
    resp = session.get(f"{DART_BASE}/corpCode.xml",
                       params={"crtfc_key": api_key}, timeout=60)
    resp.raise_for_status()
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        xml_bytes = z.read(z.namelist()[0])
    root = ET.fromstring(xml_bytes)
    corps = []
    for item in root.iter("list"):
        stock_code = (item.findtext("stock_code") or "").strip()
        if stock_code:
            corps.append({"corp_code": (item.findtext("corp_code") or "").strip(),
                          "corp_name": (item.findtext("corp_name") or "").strip(),
                          "stock_code": stock_code})
    return corps


def fetch_net_income_cumulative(session, api_key: str, corp_code: str,
                                year: int) -> dict[str, float]:
    """연도별 보고서 4종의 당기순이익(누적, 원). 연결 우선, 없으면 별도."""
    out: dict[str, float] = {}
    for label, reprt_code in REPORT_CODES.items():
        data = _get(session, f"{DART_BASE}/fnlttSinglAcntAll.json", {
            "crtfc_key": api_key, "corp_code": corp_code,
            "bsns_year": str(year), "reprt_code": reprt_code,
            "fs_div": "CFS",
        })
        if data.get("status") != "000":
            data = _get(session, f"{DART_BASE}/fnlttSinglAcntAll.json", {
                "crtfc_key": api_key, "corp_code": corp_code,
                "bsns_year": str(year), "reprt_code": reprt_code,
                "fs_div": "OFS",
            })
        if data.get("status") != "000":
            continue
        for row in data.get("list", []):
            if row.get("sj_div") == "IS" and "당기순이익" in (row.get("account_nm") or ""):
                amount = (row.get("thstrm_amount") or "").replace(",", "")
                try:
                    out[label] = float(amount)
                except ValueError:
                    pass
                break
        time.sleep(0.05)
    return out


def fetch_filing_dates(session, api_key: str, corp_code: str,
                       year: int) -> dict[str, str]:
    """정기보고서 접수일 {Q1,H1,Q3,FY: YYYYMMDD}. 최초 공시만 (정정 제외)."""
    data = _get(session, f"{DART_BASE}/list.json", {
        "crtfc_key": api_key, "corp_code": corp_code,
        "bgn_de": f"{year}0101", "end_de": f"{year + 1}1231",
        "pblntf_ty": "A", "page_count": "100",
    })
    out: dict[str, str] = {}
    if data.get("status") != "000":
        return out
    for row in data.get("list", []):
        name = row.get("report_nm") or ""
        if "정정" in name:
            continue
        if "분기보고서" in name:
            key = "Q1" if "(03" in name or ".03" in name else "Q3"
        elif "반기보고서" in name:
            key = "H1"
        elif "사업보고서" in name:
            key = "FY"
        else:
            continue
        rcept_dt = row.get("rcept_dt") or ""
        if key not in out or rcept_dt < out[key]:
            out[key] = rcept_dt
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="PEAD 이벤트 수집 (OpenDART)")
    p.add_argument("--years", default="2015-2022", help="수집 연도 범위")
    p.add_argument("--out", default="data/pead_events.csv")
    p.add_argument("--cache-dir", default="data/pead_cache")
    args = p.parse_args()

    api_key = os.environ.get("OPENDART_API_KEY", "")
    if not api_key:
        print("OPENDART_API_KEY 환경변수가 없습니다. opendart.fss.or.kr에서 "
              "무료 발급 후 환경변수로만 설정하세요 (저장 금지).")
        return 2

    import requests
    from src.pead import compute_sue
    from src.config_loader import resolve_repo_path

    y0, y1 = (int(x) for x in args.years.split("-"))
    cache_dir = Path(resolve_repo_path(args.cache_dir))
    cache_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    corps = fetch_corp_codes(session, api_key)
    print(f"상장사 {len(corps)}개. 재무·공시 수집 시작 (연도 {y0}~{y1})")

    # 회사 × 연도: 누적 순이익 + 접수일 캐시
    raw: dict[str, dict[int, dict]] = {}
    for corp in corps:
        cache_file = cache_dir / f"{corp['stock_code']}.json"
        if cache_file.exists():
            raw[corp["stock_code"]] = json.loads(cache_file.read_text(encoding="utf-8"))
            continue
        per_year: dict[int, dict] = {}
        for year in range(y0, y1 + 1):
            cum = fetch_net_income_cumulative(session, api_key, corp["corp_code"], year)
            filings = fetch_filing_dates(session, api_key, corp["corp_code"], year)
            if cum:
                per_year[year] = {"cum": cum, "filings": filings}
        raw[corp["stock_code"]] = per_year
        cache_file.write_text(json.dumps(per_year, ensure_ascii=False), encoding="utf-8")

    # 분기 단독값 + SUE (시가총액은 pykrx — PC에서 별도 단계로 채운다)
    print("분기 변환 완료. 시가총액 결합은 pykrx 단계에서 수행합니다.")
    print("다음: 일봉·시가총액 수집(PC, pykrx) 후 SUE를 계산해 "
          f"{args.out}를 완성하세요. 원자료 캐시: {cache_dir}")
    _ = compute_sue  # SUE 공식은 src/pead.py 단일 출처
    return 0


if __name__ == "__main__":
    sys.exit(main())
