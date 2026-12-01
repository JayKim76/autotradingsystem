"""PEAD 테스트 — SUE·분기 변환·선정·진입 타이밍(미래참조 방지)·보유 만기"""
import importlib.util
from datetime import date, timedelta
from pathlib import Path

from src.pead import (
    PeadBacktester, PeadConfig, PeadEvent, compute_sue, select_events,
)
from src.swing import DailyBar, swing_walk_forward
from src.validation import verdict

_spec = importlib.util.spec_from_file_location(
    "collect_pead_data",
    Path(__file__).parent.parent / "scripts" / "collect_pead_data.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
derive_quarterly = _mod.derive_quarterly


def test_compute_sue():
    assert compute_sue(150.0, 100.0, 1000.0) == 0.05
    assert compute_sue(100.0, 100.0, 1000.0) == 0.0
    assert compute_sue(150.0, 100.0, 0.0) is None


def test_derive_quarterly():
    cum = {"Q1": 10.0, "H1": 25.0, "Q3": 45.0, "FY": 70.0}
    assert derive_quarterly(cum) == {"Q1": 10.0, "Q2": 15.0, "Q3": 20.0, "Q4": 25.0}
    assert derive_quarterly({"Q1": 10.0}) == {"Q1": 10.0}


def test_select_events_top_quantile_and_positive():
    events = [PeadEvent(symbol=f"S{i}", announce_date="20200315", sue=float(i))
              for i in range(-2, 8)]  # sue -2..7, 10개
    selected = select_events(events, top_quantile=0.20)
    assert [e.symbol for e in selected] == ["S9", "S8"] or \
        sorted(e.sue for e in selected) == [6.0, 7.0]


def _date_seq(n: int, start: date = date(2020, 1, 1)) -> list[str]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return days


def _bars(prices: list[float], dates: list[str]) -> list[DailyBar]:
    return [DailyBar(date=d, open=p, high=p, low=p, close=p, volume=1000)
            for d, p in zip(dates, prices)]


def _setup(n: int = 200, drift: float = 0.003):
    dates = _date_seq(n)
    prices = [100.0]
    for i in range(1, n):
        prices.append(prices[-1] * (1 + (drift if i > 30 else 0.0)))
    bars = {"AAA": _bars(prices, dates)}
    return dates, bars


def _cfg() -> PeadConfig:
    return PeadConfig(top_quantile=1.0, hold_days=60, position_weight=0.10,
                      max_positions=10, buy_cost_pct=0.05, sell_cost_pct=0.28,
                      vol_window_days=20)


def test_entry_is_day_after_announcement():
    dates, bars = _setup()
    announce = dates[29]  # 다음 거래일 = dates[30]
    events = [PeadEvent(symbol="AAA", announce_date=announce, sue=0.05)]
    bt = PeadBacktester(bars, _cfg(), {"pead_events": events})
    result = bt.run(capital=10_000_000)
    assert len(result["trades"]) == 1
    assert result["trades"][0].entry_time == dates[30]  # 공시 당일 진입 금지


def test_hold_60_days_and_profit_from_drift():
    dates, bars = _setup()
    events = [PeadEvent(symbol="AAA", announce_date=dates[29], sue=0.05)]
    bt = PeadBacktester(bars, _cfg(), {"pead_events": events})
    result = bt.run(capital=10_000_000)
    trade = result["trades"][0]
    assert trade.exit_time == dates[30 + 60]
    assert trade.gross > 0
    assert result["end_capital"] > 10_000_000


def test_negative_sue_not_selected():
    dates, bars = _setup()
    events = [PeadEvent(symbol="AAA", announce_date=dates[29], sue=-0.05)]
    bt = PeadBacktester(bars, _cfg(), {"pead_events": events})
    assert bt.run(capital=10_000_000)["trades"] == []


def test_assemble_events():
    spec2 = importlib.util.spec_from_file_location(
        "build_pead_dataset",
        Path(__file__).parent.parent / "scripts" / "build_pead_dataset.py")
    mod2 = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(mod2)
    per_year = {
        "cum_by_year": {
            "2015": {"Q1": 100.0, "H1": 200.0, "Q3": 300.0, "FY": 400.0},
            "2016": {"Q1": 150.0, "H1": 300.0, "Q3": 450.0, "FY": 600.0},
        },
        "filings_by_year": {
            "2016": {"Q1": "20160510", "H1": "20160812", "Q3": "20161111", "FY": "20170310"},
        },
    }
    cap = {"20160509": 10000.0, "20160811": 10000.0,
           "20161110": 10000.0, "20170309": 10000.0}
    events = mod2.assemble_events(per_year, cap)
    assert len(events) == 4
    # Q1: (150-100)/10000 = 0.005
    assert events[0]["announce_date"] == "20160510"
    assert abs(events[0]["sue"] - 0.005) < 1e-9


def test_walk_forward_smoke():
    dates, bars = _setup(n=500)
    events = [PeadEvent(symbol="AAA", announce_date=dates[100 + 30 * k], sue=0.05)
              for k in range(8)]
    result = swing_walk_forward(bars, _cfg(), {"pead_events": events},
                                capital=10_000_000, n_folds=2, warmup_days=60,
                                backtester_cls=PeadBacktester)
    assert len(result["folds"]) == 2
    assert verdict(result["oos_metrics"])["status"] in ("PASS", "FAIL", "INSUFFICIENT")
