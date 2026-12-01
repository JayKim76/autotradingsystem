"""
pead.py — 실적발표 후 추세(PEAD) 이벤트 백테스터 (Phase 3)

설계·사전등록: PEAD설계.md / 사전등록-PEAD.md
  - 이벤트: 분기 실적 공시. SUE = (분기 순이익 − 전년 동기) / 발표 전일 시가총액
  - 선정: 분기별 SUE 상위 분위 + SUE>0 → 공시 다음 거래일 시가 진입, 60거래일 보유
  - 포지션: 이벤트당 자본 × position_weight, 동시 보유 max_positions개까지
  - 1R = 명목금액 × 월간 변동성 (하한 0.5%). BTTrade 인코딩은 선물 엔진과 동일
"""
from __future__ import annotations

import csv
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .backtest import BTTrade
from .swing import DailyBar

logger = logging.getLogger("autotrader.pead")


@dataclass
class PeadEvent:
    symbol: str
    announce_date: str   # YYYYMMDD (공시 접수일)
    sue: float


@dataclass
class PeadConfig:
    events_path: str = "data/pead_events.csv"
    top_quantile: float = 0.20        # 분기별 상위 20%
    hold_days: int = 60               # 보유 거래일
    position_weight: float = 0.10     # 이벤트당 자본 비중
    max_positions: int = 10
    buy_cost_pct: float = 0.05        # 매수 편도 %
    sell_cost_pct: float = 0.28       # 매도 편도 % (거래세 포함)
    vol_window_days: int = 60

    @classmethod
    def from_config(cls, cfg: dict) -> "PeadConfig":
        sec = (cfg or {}).get("pead", {}) or {}
        out = cls()
        for key in ("events_path", "top_quantile", "hold_days", "position_weight",
                    "max_positions", "buy_cost_pct", "sell_cost_pct", "vol_window_days"):
            if key in sec and sec[key] is not None:
                setattr(out, key, sec[key])
        return out


def load_events_csv(path: str | Path) -> list[PeadEvent]:
    events: list[PeadEvent] = []
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            try:
                events.append(PeadEvent(
                    symbol=str(row["symbol"]).strip(),
                    announce_date=str(row["announce_date"]).replace("-", "").strip(),
                    sue=float(row["sue"]),
                ))
            except (KeyError, ValueError):
                continue
    return events


def select_events(events: list[PeadEvent], top_quantile: float = 0.20) -> list[PeadEvent]:
    """분기(공시 연도-분기)별 SUE 상위 분위 + SUE>0 선정. 순수 함수."""
    by_quarter: dict[str, list[PeadEvent]] = {}
    for e in events:
        month = int(e.announce_date[4:6]) if len(e.announce_date) >= 6 else 0
        quarter = (month - 1) // 3 + 1 if month else 0
        by_quarter.setdefault(f"{e.announce_date[:4]}Q{quarter}", []).append(e)
    selected: list[PeadEvent] = []
    for group in by_quarter.values():
        ranked = sorted(group, key=lambda e: e.sue, reverse=True)
        n = max(1, math.ceil(len(ranked) * top_quantile))
        selected.extend(e for e in ranked[:n] if e.sue > 0)
    return sorted(selected, key=lambda e: e.announce_date)


def compute_sue(net_income_q: float, net_income_q_prev_year: float,
                market_cap: float) -> Optional[float]:
    """SUE 대용치 = (분기 순이익 − 전년 동기) / 시가총액. 분모 무효 시 None."""
    if market_cap <= 0:
        return None
    return (net_income_q - net_income_q_prev_year) / market_cap


class _Pos:
    def __init__(self, symbol, entry_date, entry_price, qty_shares, notional,
                 entry_cost, r_unit_pct, exit_idx):
        self.symbol = symbol
        self.entry_date = entry_date
        self.entry_price = entry_price
        self.qty_shares = qty_shares
        self.notional = notional
        self.entry_cost = entry_cost
        self.r_unit_pct = r_unit_pct
        self.exit_idx = exit_idx  # 전역 날짜 인덱스 기준 청산 예정일


class PeadBacktester:
    """이벤트 주도 백테스터 (swing_walk_forward 호환).

    이벤트는 cfg.events_path CSV에서 읽거나, base_config["pead_events"]로
    PeadEvent 목록을 주입할 수 있다 (테스트용).
    """

    def __init__(self, bars_by_symbol: dict[str, list[DailyBar]],
                 cfg: PeadConfig, base_config: dict):
        self.cfg = cfg
        self.bars_by_symbol = {s: sorted(b, key=lambda x: x.date)
                               for s, b in bars_by_symbol.items()}
        self.symbol_index = {s: {b.date: i for i, b in enumerate(bars)}
                             for s, bars in self.bars_by_symbol.items()}
        self.all_dates = sorted({b.date for bars in bars_by_symbol.values() for b in bars})
        self.date_pos = {d: i for i, d in enumerate(self.all_dates)}

        injected = (base_config or {}).get("pead_events")
        if injected is not None:
            self.events = list(injected)
        else:
            from .config_loader import resolve_repo_path
            path = resolve_repo_path(cfg.events_path)
            self.events = load_events_csv(path) if Path(path).exists() else []
            if not self.events:
                logger.warning("PEAD 이벤트가 없습니다: %s", path)

    def _monthly_vol(self, symbol: str, upto_idx: int) -> float:
        bars = self.bars_by_symbol[symbol]
        window = self.cfg.vol_window_days
        start = max(1, upto_idx - window + 1)
        rets = []
        for i in range(start, upto_idx + 1):
            if bars[i - 1].close > 0:
                rets.append(bars[i].close / bars[i - 1].close - 1.0)
        if len(rets) < 10:
            return 0.0
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        return math.sqrt(var) * math.sqrt(21)

    def run(self, capital: float = 10_000_000,
            window: Optional[tuple[str, str]] = None) -> dict:
        cfg = self.cfg
        dates = self.all_dates
        if window:
            dates = [d for d in dates if window[0] <= d <= window[1]]
        if not dates:
            return {"trades": [], "equity": [], "end_capital": capital}
        date_set = set(dates)
        last_date = dates[-1]

        selected = select_events(self.events, cfg.top_quantile)
        # 진입 예정: 공시 다음 거래일 (해당 종목 바 기준)
        entries: dict[str, list[PeadEvent]] = {}
        for e in selected:
            bars = self.bars_by_symbol.get(e.symbol)
            if not bars:
                continue
            idx = self.symbol_index[e.symbol]
            after = [d for d in (b.date for b in bars) if d > e.announce_date]
            if not after:
                continue
            entry_date = after[0]
            if entry_date in date_set:
                entries.setdefault(entry_date, []).append(e)

        realized = 0.0
        open_positions: list[_Pos] = []
        trades: list[BTTrade] = []
        equity: list[tuple[str, float]] = []

        def close_pos(p: _Pos, date: str, exit_price: float, reason: str) -> float:
            gross = (exit_price - p.entry_price) * p.qty_shares
            exit_cost = exit_price * p.qty_shares * cfg.sell_cost_pct / 100.0
            trades.append(BTTrade(
                symbol=p.symbol, entry_time=p.entry_date, exit_time=date,
                entry_price=p.entry_price, exit_price=exit_price, qty=1,
                reason=reason, gross=gross, cost=p.entry_cost + exit_cost,
                date=date, r_unit_pct=p.r_unit_pct,
            ))
            return gross - p.entry_cost - exit_cost

        for date in dates:
            gpos = self.date_pos[date]
            # 1) 청산 예정 도래 포지션 (종가)
            still_open: list[_Pos] = []
            for p in open_positions:
                if gpos >= p.exit_idx or date == last_date:
                    bars = self.bars_by_symbol[p.symbol]
                    i = self.symbol_index[p.symbol].get(date)
                    exit_price = bars[i].close if i is not None else p.entry_price
                    reason = "보유만기" if gpos >= p.exit_idx else "기간종료"
                    realized += close_pos(p, date, exit_price, reason)
                else:
                    still_open.append(p)
            open_positions = still_open

            # 2) 신규 진입 (시가)
            for e in entries.get(date, []):
                if len(open_positions) >= cfg.max_positions:
                    continue
                bars = self.bars_by_symbol[e.symbol]
                i = self.symbol_index[e.symbol][date]
                bar = bars[i]
                if bar.open <= 0:
                    continue
                notional = capital * cfg.position_weight
                qty_shares = notional / bar.open
                entry_cost = notional * cfg.buy_cost_pct / 100.0
                monthly_vol = self._monthly_vol(e.symbol, i)
                risk_amount = max(notional * monthly_vol, notional * 0.005)
                # BTTrade.trade_r = net / (entry_price × qty × r_unit_pct/100).
                # qty=1 인코딩이므로 net/risk_amount가 되도록 r_unit_pct = risk/entry_price×100
                r_unit_pct = risk_amount / bar.open * 100.0
                exit_idx = self.date_pos[date] + cfg.hold_days
                open_positions.append(_Pos(e.symbol, date, bar.open, qty_shares,
                                           notional, entry_cost, r_unit_pct, exit_idx))

            # 3) 종가 평가
            total = capital + realized
            for p in open_positions:
                bars = self.bars_by_symbol[p.symbol]
                i = self.symbol_index[p.symbol].get(date)
                if i is not None:
                    total += (bars[i].close - p.entry_price) * p.qty_shares - p.entry_cost
            equity.append((date, total))

        end_capital = equity[-1][1] if equity else capital
        return {"trades": trades, "equity": equity, "end_capital": end_capital}
