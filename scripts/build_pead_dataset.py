"""
build_pead_dataset.py — PEAD 데이터셋 조립 (2단계, PC 실행)

입력: data/pead_cache/<종목>.json (1단계 OpenDART 수집 결과)
처리 (종목별):
  - pykrx로 2015~2022 시가총액·일봉 수집 → data/pead_daily/<종목>.csv
  - 분기 단독 순이익(전년 동기 대비) + 발표 전일 시가총액 → SUE
출력: data/pead_events.csv (symbol, announce_date, sue) — 2016~2022 이벤트만

KRX 로그인이 필요하다 (KRX_ID/KRX_PW 환경변수, pykrx 수집 때와 동일).
이미 받은 종목은 건너뛰므로 중단 후 재실행하면 이어서 진행된다.

사용법:
    python scripts\build_pead_dataset.py
"""
import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent.resolve()))

from scripts.collect_pead_data import derive_quarterly  # noqa: E402
from src.pead import compute_sue  # noqa: E402

FILING_TO_QUARTER = {"Q1": "Q1", "H1": "Q2", "Q3": "Q3", "FY": "Q4"}
EVENT_YEARS = range(2016, 2023)


def assemble_events(per_year: dict, cap_by_date: dict[str, float]) -> list[dict]:
    """캐시 1종목분 + {날짜: 시가총액} → 이벤트 목록. 순수 함수.

    per_year: {"cum_by_year": {연도: {Q1/H1/Q3/FY: 누적순이익}},
               "filings_by_year": {연도: {Q1/H1/Q3/FY: 접수일}}}
    시가총액은 발표일 직전 거래일 값을 쓴다 (발표 전일 기준).
    """
    cum_by_year = {int(y): v for y, v in (per_year.get("cum_by_year") or {}).items()}
    filings_by_year = {int(y): v for y, v in (per_year.get("filings_by_year") or {}).items()}
    quarterly = {y: derive_quarterly(cum) for y, cum in cum_by_year.items()}
    cap_dates = sorted(cap_by_date)
    events: list[dict] = []
    for year in EVENT_YEARS:
        for filing_key, quarter in FILING_TO_QUARTER.items():
            announce = (filings_by_year.get(year) or {}).get(filing_key)
            if not announce:
                continue
            ni_q = (quarterly.get(year) or {}).get(quarter)
            ni_prev = (quarterly.get(year - 1) or {}).get(quarter)
            if ni_q is None or ni_prev is None:
                continue
            prev_caps = [d for d in cap_dates if d < announce]
            if not prev_caps:
                continue
            cap = cap_by_date[prev_caps[-1]]
            sue = compute_sue(ni_q, ni_prev, cap)
            if sue is None:
                continue
            events.append({"announce_date": announce, "sue": sue})
    return events


def main() -> int:
    p = argparse.ArgumentParser(description="PEAD 데이터셋 조립 (pykrx)")
    p.add_argument("--cache-dir", default="data/pead_cache")
    p.add_argument("--prices-dir", default="data/pead_daily")
    p.add_argument("--out", default="data/pead_events.csv")
    p.add_argument("--start", default="20150101")
    p.add_argument("--end", default="20221231")
    args = p.parse_args()

    from pykrx import stock as krx_stock
    from src.config_loader import resolve_repo_path
    from src.swing import DailyBar, save_daily_csv

    cache_dir = Path(resolve_repo_path(args.cache_dir))
    prices_dir = Path(resolve_repo_path(args.prices_dir))
    cache_files = sorted(cache_dir.glob("*.json"))
    if not cache_files:
        print(f"캐시가 없습니다: {cache_dir} — 먼저 collect_pead_data.py를 실행하세요.")
        return 2
    print(f"대상 {len(cache_files)}개사")

    all_events: list[tuple[str, str, float]] = []
    done = skipped = 0
    for cache_file in cache_files:
        symbol = cache_file.stem
        per_year = json.loads(cache_file.read_text(encoding="utf-8"))
        price_path = prices_dir / f"{symbol}.csv"
        if price_path.exists():
            # 시총은 이벤트 조립에 필요하므로 다시 조회한다 (일봉 파일은 재사용)
            pass
        try:
            cap_df = krx_stock.get_market_cap_by_date(args.start, args.end, symbol)
            ohlcv_df = krx_stock.get_market_ohlcv_by_date(args.start, args.end, symbol)
        except Exception as e:
            print(f"  {symbol}: pykrx 실패 ({type(e).__name__}) — 건너뜀")
            skipped += 1
            continue
        if cap_df is None or len(cap_df) == 0:
            skipped += 1
            continue
        cap_by_date = {idx.strftime("%Y%m%d"): float(row["시가총액"])
                       for idx, row in cap_df.iterrows()}
        if not price_path.exists() and ohlcv_df is not None and len(ohlcv_df) > 0:
            bars = [DailyBar(date=idx.strftime("%Y%m%d"),
                             open=float(r["시가"]), high=float(r["고가"]),
                             low=float(r["저가"]), close=float(r["종가"]),
                             volume=int(r["거래량"]))
                    for idx, r in ohlcv_df.iterrows()]
            save_daily_csv(prices_dir, symbol, bars)
        for ev in assemble_events(per_year, cap_by_date):
            all_events.append((symbol, ev["announce_date"], ev["sue"]))
        done += 1
        if done % 200 == 0:
            print(f"  {done}개사 완료 (이벤트 누적 {len(all_events)})")

    out_path = Path(resolve_repo_path(args.out))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "announce_date", "sue"])
        for symbol, announce, sue in sorted(all_events, key=lambda x: x[1]):
            w.writerow([symbol, announce, f"{sue:.6f}"])
    print(f"완료: 처리 {done}개사, 건너뜀 {skipped}개사, 이벤트 {len(all_events)}건 → {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
