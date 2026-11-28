from datetime import date

import numpy as np
import pandas as pd
import pytest

from mint.config import HoldingsConfig
from mint.holdings import (
    compute_stop,
    decide,
    evaluate_holdings,
    holding_signals,
    ratchet_stop,
)
from mint.models import Position, Signal
from mint.state import HoldingState, StopState

CFG = HoldingsConfig(
    trailing_atr_multiple=2.5,
    initial_atr_multiple=2.0,
    max_loss_pct=8,
    trend_ema=50,
    short_ema=20,
    short_ema_min_days_above=10,
    distribution_volume_multiple=1.5,
    consecutive_down_days=2,
    weak_vs_market_pts=5,
    overextended_rsi=80,
    overextended_above_ema20_pct=15,
)
AS_OF = date(2026, 11, 27)
D0 = date(2026, 9, 1)


def pos(symbol="INFY", avg=450.0, first=D0, latest=None, stop=None, qty=10, lots=None):
    latest = latest or first
    lots = lots if lots is not None else frozenset({(first, avg, qty)})
    return Position(symbol, qty, avg, first, stop, "", lots, latest)


def feat(**kw):
    base = dict(
        close=500.0, prev_close=500.0, pct_change=0.0, ema20=495.0, ema50=480.0,
        ema200=450.0, rsi14=55.0, atr14=10.0, atr_pct=2.0, vol_avg20=100.0,
        vol_multiple=1.0, deliv_pct=40.0, deliv_avg20=40.0, ret_1m=0.02, ret_3m=0.05,
        days_history=250, days_above_ema20=15, down_streak=0, industry="IT",
    )  # fmt: skip
    base.update(kw)
    return pd.Series(base)


def hist(symbol, rows):
    """rows: list of (date, high, low, close)."""
    return pd.DataFrame(
        {
            "symbol": symbol,
            "date": pd.to_datetime([r[0] for r in rows]),
            "high": [r[1] for r in rows],
            "low": [r[2] for r in rows],
            "close": [r[3] for r in rows],
        }
    )


def flat_hist(symbol="INFY", start=D0, n=30, close=500.0, spread=10.0):
    dates = pd.bdate_range(start=pd.Timestamp(start), periods=n)
    return hist(symbol, [(d, close + spread / 2, close - spread / 2, close) for d in dates])


def sigs(pos_, f, h=None, nifty=0.02, ind=0.02, stop=400.0):
    if h is None:
        h = flat_hist()
    return holding_signals(pos_, f, h, nifty, ind, CFG, stop)


def names(s):
    return {x.name for x in s}


def test_stop_hit_is_exit():
    s = sigs(pos(), feat(close=395.0, ema20=390, ema50=380), stop=400.0)
    assert "stop" in names(s)
    assert decide(s) == "EXIT"


def test_two_strong_is_exit():
    s = [Signal("a", "strong", ""), Signal("b", "strong", "")]
    assert decide(s) == "EXIT"


def test_one_strong_is_watch():
    assert decide([Signal("a", "strong", "")]) == "WATCH"


def test_two_down_days_only_is_watch():
    s = sigs(pos(), feat(down_streak=2))
    assert names(s) == {"consecutive_falls"}
    assert decide(s) == "WATCH"


def test_overextended_is_partial():
    s = sigs(pos(), feat(rsi14=85.0))
    assert names(s) == {"overextended"}
    assert decide(s) == "BOOK PARTIAL"
    s2 = sigs(pos(), feat(close=600.0, ema20=500.0))
    assert "overextended" in names(s2)


def test_watch_outranks_partial():
    s = [Signal("p", "partial", ""), Signal("w", "warning", "")]
    assert decide(s) == "WATCH"


def test_healthy_is_hold():
    s = sigs(pos(), feat())
    assert s == []
    assert decide(s) == "HOLD"


def test_trend_break_and_max_loss_and_reasons():
    s = sigs(pos(avg=500.0), feat(close=450.0, ema50=482.4, ema20=470.0), stop=300.0)
    assert {"trend_break", "max_loss"} <= names(s)
    tb = next(x for x in s if x.name == "trend_break")
    assert "₹450.00" in tb.reason and "₹482.40" in tb.reason
    # short-EMA break only counts after enough days above
    s2 = sigs(pos(), feat(close=490.0, ema20=495.0, ema50=480.0, days_above_ema20=10))
    assert "trend_break" in names(s2)
    s3 = sigs(pos(), feat(close=490.0, ema20=495.0, ema50=480.0, days_above_ema20=9))
    assert "trend_break" not in names(s3)


def test_distribution_and_delivery_nan():
    f = feat(pct_change=-2.0, vol_multiple=2.0, deliv_pct=55.0, deliv_avg20=40.0)
    assert "distribution" in names(sigs(pos(), f))
    f2 = feat(pct_change=-2.0, vol_multiple=2.0, deliv_pct=np.nan, deliv_avg20=40.0)
    assert "distribution" not in names(sigs(pos(), f2))
    f3 = feat(pct_change=-2.0, vol_multiple=2.0, deliv_pct=55.0, deliv_avg20=np.nan)
    assert "distribution" not in names(sigs(pos(), f3))


def test_weak_vs_market():
    f = feat(ret_1m=-0.04)
    assert "weak_vs_market" in names(sigs(pos(), f, nifty=0.02, ind=0.03))
    # trails nifty by 6 but industry by only 4.9 -> no
    assert "weak_vs_market" not in names(sigs(pos(), feat(ret_1m=0.0), nifty=0.06, ind=0.049))
    # one benchmark missing -> compare against the other only
    assert "weak_vs_market" in names(sigs(pos(), f, nifty=0.02, ind=None))
    assert "weak_vs_market" in names(sigs(pos(), f, nifty=None, ind=0.02))
    assert "weak_vs_market" not in names(sigs(pos(), f, nifty=None, ind=None))


def test_trailing_stop_computed():
    # avg 450, ATR 10 on anchor -> initial 430; highest close 500 -> trailing 475
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=5)
    h = hist("INFY", [(d, 505.0, 495.0, 500.0) for d in dates])
    h = pd.concat([h, hist("INFY", [(date(2026, 8, 28), 455.0, 445.0, 450.0)])]).sort_values("date")
    p = pos(avg=450.0)
    stop = compute_stop(p, h, 10.0, CFG, D0)
    assert stop == pytest.approx(475.0)


def test_initial_stop_dominates_when_price_fell():
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=5)
    h = hist("INFY", [(d, 105.0, 95.0, 100.0) for d in dates])
    stop = compute_stop(pos(avg=100.0), h, 1.0, CFG, D0)
    # initial = 100 - 2*ATR(anchor); ATR(anchor) ~10 (first bar H-L) ; trailing = 100-2.5
    assert stop == pytest.approx(97.5)


def test_stop_never_moves_down_when_atr_rises():
    p = pos(avg=450.0)
    prev = StopState(475.0, D0, p.lots_key)
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=5)
    h = hist("INFY", [(d, 505.0, 495.0, 500.0) for d in dates])
    computed = compute_stop(p, h, 20.0, CFG, D0)
    assert computed == pytest.approx(450.0)  # 500 - 2.5*20
    st = ratchet_stop(p, computed, prev)
    assert st.stop == 475.0 and st.anchor_date == D0


def test_new_lot_resets_anchor():
    old = (D0, 450.0, 10)
    new = (date(2026, 11, 20), 520.0, 10)
    p = pos(avg=485.0, first=D0, latest=new[0], lots=frozenset({old, new}))
    prev = StopState(575.0, D0, frozenset({old}))
    rows = [(date(2026, 10, 9), 605.0, 595.0, 600.0), (date(2026, 10, 10), 605.0, 595.0, 600.0)]
    rows += [(date(2026, 11, 20), 525.0, 515.0, 520.0), (date(2026, 11, 23), 535.0, 525.0, 530.0)]
    h = hist("INFY", rows)
    st_anchor = new[0]
    computed = compute_stop(p, h, 10.0, CFG, st_anchor)
    assert computed == pytest.approx(505.0)
    st = ratchet_stop(p, computed, prev)
    assert st.stop == pytest.approx(505.0)
    assert st.anchor_date == new[0]
    assert st.lots_key == p.lots_key


def test_selling_lot_keeps_stop():
    a = (D0, 450.0, 10)
    b = (date(2026, 10, 1), 480.0, 10)
    p = pos(avg=450.0, lots=frozenset({a}))
    prev = StopState(475.0, D0, frozenset({a, b}))
    st = ratchet_stop(p, 460.0, prev)
    assert st.stop == 475.0 and st.anchor_date == D0 and st.lots_key == p.lots_key


def test_ratchet_no_prev_and_owner_stop():
    p = pos(avg=450.0)
    st = ratchet_stop(p, 430.0, None)
    assert st.stop == 430.0 and st.anchor_date == D0
    po = pos(avg=450.0, stop=440.0)
    prev = StopState(475.0, D0, po.lots_key)
    assert ratchet_stop(po, 430.0, prev).stop == 440.0
    assert ratchet_stop(po, 430.0, None).stop == 440.0


def test_short_history_fallback_stop():
    p = pos(avg=100.0)
    h = flat_hist(close=100.0, n=3)
    assert compute_stop(p, h, float("nan"), CFG, D0) == pytest.approx(92.0)
    f = feat(close=95.0, atr14=np.nan, ema20=np.nan, ema50=np.nan)
    v, state = evaluate_holdings(
        [p], pd.DataFrame([f], index=["INFY"]), h, 0.0, {"IT": 0.0}, CFG, None, set(), AS_OF
    )
    assert v[0].stop == pytest.approx(92.0)
    assert v[0].verdict == "HOLD"
    assert state.stops["INFY"].stop == pytest.approx(92.0)


def _run(p, f, h, prev=None, check=frozenset(), nifty=0.02, ind=None):
    feats = pd.DataFrame([f], index=[p.symbol])
    return evaluate_holdings(
        [p], feats, h, nifty, {"IT": 0.02} if ind is None else ind, CFG, prev, set(check), AS_OF
    )


def test_check_verdict_suppresses_stop():
    p = pos(avg=500.0)
    f = feat(close=395.0, ema20=410.0, ema50=420.0)
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(400.0, D0, p.lots_key)})
    v, state = _run(p, f, flat_hist(), prev, check={"INFY"})
    assert v[0].verdict == "CHECK"
    assert "stop" not in names(v[0].signals) and "max_loss" not in names(v[0].signals)
    assert "trend_break" in names(v[0].signals)
    assert any("verify your lot" in s.reason for s in v[0].signals)
    assert state.verdicts["INFY"] == "CHECK"
    assert state.stops["INFY"].stop == 400.0


def test_evaluate_exit_and_pnl():
    p = pos(avg=450.0)
    f = feat(close=400.0, ema20=420.0, ema50=430.0)
    v, state = _run(p, f, flat_hist(close=400.0))
    assert v[0].verdict == "EXIT"
    assert v[0].pnl_pct == pytest.approx((400 / 450 - 1) * 100)
    assert v[0].close == 400.0 and v[0].quantity == 10 and v[0].avg_price == 450.0
    assert state.verdicts == {"INFY": "EXIT"} and state.as_of == AS_OF


def test_missing_today_is_no_data():
    p = pos()
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(400.0, D0, p.lots_key)})
    v, state = evaluate_holdings(
        [p], pd.DataFrame(columns=list(feat().index)), flat_hist(), 0.0, {}, CFG, prev, set(), AS_OF
    )
    assert v[0].verdict == "NO DATA"
    assert v[0].signals[0].reason == "no price today — check the symbol"
    assert v[0].close is None and v[0].pnl_pct is None
    assert state.stops["INFY"].stop == 400.0


def test_previous_verdict_carried():
    p = pos()
    prev = HoldingState(AS_OF, {"INFY": "WATCH"}, {})
    v, _ = _run(p, feat(), flat_hist(), prev)
    assert v[0].previous_verdict == "WATCH"
    v2, _ = _run(p, feat(), flat_hist(), None)
    assert v2[0].previous_verdict is None


def test_evaluate_uses_new_anchor_when_lot_added():
    old = (D0, 450.0, 10)
    new = (date(2026, 11, 20), 520.0, 10)
    p = pos(avg=485.0, first=D0, latest=new[0], lots=frozenset({old, new}))
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(575.0, D0, frozenset({old}))})
    rows = [(date(2026, 10, 10), 605.0, 595.0, 600.0)]
    rows += [(date(2026, 11, 20), 515.0, 505.0, 510.0), (date(2026, 11, 23), 535.0, 525.0, 530.0)]
    f = feat(close=530.0, atr14=10.0, ema20=520.0, ema50=500.0)
    v, state = _run(p, f, hist("INFY", rows), prev)
    assert state.stops["INFY"].anchor_date == new[0]
    assert state.stops["INFY"].stop == pytest.approx(505.0)
    assert v[0].verdict == "HOLD"
