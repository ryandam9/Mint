import dataclasses
from datetime import date

import numpy as np
import pandas as pd
import pytest

from mint.config import HoldingsConfig
from mint.history import Adjustment
from mint.holdings import (
    carry_state,
    compute_stop,
    decide,
    evaluate_holdings,
    holding_signals,
    ratchet_stop,
    used_stop,
)
from mint.indicators import atr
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


def idents(*lots):
    out = {}
    for d, price, q in lots:
        out[(d, price)] = out.get((d, price), 0) + q
    return out


def pos(symbol="INFY", avg=450.0, first=D0, latest=None, stop=None, qty=10, lots=None):
    latest = latest or first
    lots = lots if lots is not None else idents((first, avg, qty))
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
    return holding_signals(pos_, f, nifty, ind, CFG, stop)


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
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=16)
    h = hist("INFY", [(d, 105.0, 95.0, 100.0) for d in dates])
    stop = compute_stop(pos(avg=100.0), h, 1.0, CFG, D0)
    # anchor is the first bar (no ATR yet): the earliest ATR (bar 14) = 10 is used;
    # initial = 100 - 2*10 = 80; trailing = 100 - 2.5*1 = 97.5
    assert stop == pytest.approx(97.5)


def test_anchor_on_listing_day_uses_first_real_atr_not_one_bar_range():
    """Bought on a wide listing day: the initial stop must not use that single bar's range."""
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=20)
    rows = [(dates[0], 600.0, 480.0, 560.0)] + [(d, 562.0, 558.0, 560.0) for d in dates[1:]]
    h = hist("IPO", rows)
    atr_today = float(atr(h["high"], h["low"], h["close"], 14).iloc[-1])
    cfg = dataclasses.replace(CFG, trailing_atr_multiple=100.0)  # isolate the initial stop
    stop = compute_stop(pos("IPO", avg=555.0), h, atr_today, cfg, D0)
    atr_bar14 = float(atr(h["high"], h["low"], h["close"], 14).iloc[13])
    assert stop == pytest.approx(555.0 - 2 * atr_bar14)
    assert stop > 400  # not the one-bar-range stop 555 - 2 x 120 = 315


def test_stop_never_moves_down_when_atr_rises():
    p = pos(avg=450.0)
    prev = StopState(475.0, D0, p.lot_identities, AS_OF)
    dates = pd.bdate_range(start=pd.Timestamp(D0), periods=5)
    h = hist("INFY", [(d, 505.0, 495.0, 500.0) for d in dates])
    computed = compute_stop(p, h, 20.0, CFG, D0)
    assert computed == pytest.approx(450.0)  # 500 - 2.5*20
    st = ratchet_stop(p, computed, prev)
    assert st.computed_stop == 475.0 and st.anchor_date == D0


def test_new_lot_resets_anchor():
    old = (D0, 450.0, 10)
    new = (date(2026, 11, 20), 520.0, 10)
    p = pos(avg=485.0, first=D0, latest=new[0], lots=idents(old, new))
    prev = StopState(575.0, D0, idents(old), AS_OF)
    rows = [(date(2026, 10, 9), 605.0, 595.0, 600.0), (date(2026, 10, 10), 605.0, 595.0, 600.0)]
    rows += [(date(2026, 11, 20), 525.0, 515.0, 520.0), (date(2026, 11, 23), 535.0, 525.0, 530.0)]
    h = hist("INFY", rows)
    computed = compute_stop(p, h, 10.0, CFG, new[0])
    assert computed == pytest.approx(505.0)
    st = ratchet_stop(p, computed, prev)
    assert st.computed_stop == pytest.approx(505.0)
    assert st.anchor_date == new[0]
    assert st.lot_identities == p.lot_identities


def test_selling_lot_keeps_stop():
    a = (D0, 450.0, 10)
    b = (date(2026, 10, 1), 480.0, 10)
    p = pos(avg=450.0, lots=idents(a))
    prev = StopState(475.0, D0, idents(a, b), AS_OF)
    st = ratchet_stop(p, 460.0, prev)
    assert st.computed_stop == 475.0 and st.anchor_date == D0
    assert st.lot_identities == p.lot_identities


def test_ratchet_ignores_owner_stop_and_used_stop_prefers_it():
    p = pos(avg=450.0)
    st = ratchet_stop(p, 430.0, None)
    assert st.computed_stop == 430.0 and st.anchor_date == D0
    po = pos(avg=450.0, stop=440.0)
    prev = StopState(475.0, D0, po.lot_identities, AS_OF)
    assert ratchet_stop(po, 430.0, prev).computed_stop == 475.0
    assert used_stop(po, st) == 440.0 and used_stop(p, st) == 430.0


def test_split_on_as_of_rescales_prev_stop_not_exit():
    p = pos(avg=500.0, qty=20, lots=idents((D0, 1000.0, 10)))  # raw identity unchanged
    prev = HoldingState(
        date(2026, 11, 26),
        {},
        {"INFY": StopState(1000.0, D0, p.lot_identities, date(2026, 11, 26))},
    )
    adj = [Adjustment("INFY", AS_OF, 0.5, "share_count")]
    feats = pd.DataFrame([feat(close=520.0, ema20=515.0, ema50=505.0)], index=["INFY"])
    v, st = evaluate_holdings(
        [p],
        feats,
        flat_hist(close=520.0),
        0.02,
        {"IT": 0.02},
        CFG,
        prev,
        set(),
        AS_OF,
        adjustments=adj,
    )
    assert v[0].verdict != "EXIT"
    assert st.stops["INFY"].computed_stop == pytest.approx(500.0)
    assert v[0].stop == pytest.approx(500.0)


def test_reduced_lot_keeps_stop_and_anchor():
    a = (D0, 450.0, 50)
    b = (date(2026, 10, 1), 480.0, 10)
    p = pos(avg=461.25, latest=b[0], qty=40, lots=idents((D0, 450.0, 30), b))
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(675.0, D0, idents(a, b), AS_OF)})
    h = hist(
        "INFY",
        [
            (date(2026, 9, 1), 455, 445, 450),
            (date(2026, 9, 15), 705, 695, 700),
            (date(2026, 10, 1), 485, 475, 480),
            (date(2026, 11, 26), 505, 495, 500),
        ],
    )
    _, st = _run(p, feat(close=500.0, atr14=10.0), h, prev)
    assert st.stops["INFY"].computed_stop == 675.0
    assert st.stops["INFY"].anchor_date == D0


def test_lot_added_on_prev_anchor_date_resets():
    a = (D0, 450.0, 10)
    extra = (D0, 460.0, 5)
    p = pos(avg=453.33, qty=15, lots=idents(a, extra))
    prev = StopState(700.0, D0, idents(a), AS_OF)
    st = ratchet_stop(p, 430.0, prev)
    assert st.computed_stop == 430.0 and st.anchor_date == D0


def test_duplicate_identical_lot_is_added():
    a = (D0, 450.0, 10)
    p = pos(avg=450.0, qty=20, lots=idents(a, a))
    prev = StopState(700.0, D0, idents(a), AS_OF)
    assert ratchet_stop(p, 430.0, prev).computed_stop == 430.0


def test_owner_stop_removed_falls_back_to_computed():
    p = pos(avg=450.0)  # no owner stop now
    # last run the owner stop (495) was in use, but only computed (430) was persisted
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(430.0, D0, p.lot_identities, AS_OF)})
    v, st = _run(p, feat(close=494.0, ema20=490.0, ema50=480.0), flat_hist(close=494.0), prev)
    assert v[0].stop < 494.0 and v[0].verdict != "EXIT"
    po = pos(avg=450.0, stop=495.0)
    v2, st2 = _run(po, feat(close=494.0, ema20=490.0, ema50=480.0), flat_hist(close=494.0), prev)
    assert v2[0].verdict == "EXIT" and v2[0].stop == 495.0
    assert st2.stops["INFY"].computed_stop < 495.0


def test_check_without_prev_persists_no_stop():
    p = pos(avg=450.0)
    v, st = _run(p, feat(), flat_hist(), None, check={"INFY"})
    assert v[0].verdict == "CHECK" and "INFY" not in st.stops


def test_short_history_fallback_stop():
    p = pos(avg=100.0)
    h = flat_hist(close=100.0, n=3)
    assert compute_stop(p, h, float("nan"), CFG, D0) == pytest.approx(92.0)
    f = feat(close=95.0, atr14=np.nan, ema20=np.nan, ema50=np.nan)
    v, state = evaluate_holdings(
        [p],
        pd.DataFrame([f], index=["INFY"]),
        h,
        0.0,
        {"IT": 0.0},
        CFG,
        None,
        set(),
        AS_OF,
        adjustments=[],
    )
    assert v[0].stop == pytest.approx(92.0)
    assert v[0].verdict == "HOLD"
    assert state.stops["INFY"].computed_stop == pytest.approx(92.0)


def _run(p, f, h, prev=None, check=frozenset(), nifty=0.02, ind=None):
    feats = pd.DataFrame([f], index=[p.symbol])
    return evaluate_holdings(
        [p],
        feats,
        h,
        nifty,
        {"IT": 0.02} if ind is None else ind,
        CFG,
        prev,
        set(check),
        AS_OF,
        adjustments=[],
    )


def test_check_verdict_suppresses_stop():
    p = pos(avg=500.0)
    f = feat(close=395.0, ema20=410.0, ema50=420.0)
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(400.0, D0, p.lot_identities, AS_OF)})
    v, state = _run(p, f, flat_hist(), prev, check={"INFY"})
    assert v[0].verdict == "CHECK"
    assert "stop" not in names(v[0].signals) and "max_loss" not in names(v[0].signals)
    assert "trend_break" in names(v[0].signals)
    assert any("verify your lot" in s.reason for s in v[0].signals)
    assert state.verdicts["INFY"] == "CHECK"
    assert state.stops["INFY"].computed_stop == 400.0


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
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(400.0, D0, p.lot_identities, AS_OF)})
    v, state = evaluate_holdings(
        [p],
        pd.DataFrame(columns=list(feat().index)),
        flat_hist(),
        0.0,
        {},
        CFG,
        prev,
        set(),
        AS_OF,
        adjustments=[],
    )
    assert v[0].verdict == "NO DATA"
    assert v[0].signals[0].reason == "no price today — check the symbol"
    assert v[0].close is None and v[0].pnl_pct is None
    assert state.stops["INFY"].computed_stop == 400.0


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
    p = pos(avg=485.0, first=D0, latest=new[0], lots=idents(old, new))
    prev = HoldingState(AS_OF, {}, {"INFY": StopState(575.0, D0, idents(old), AS_OF)})
    rows = [(date(2026, 10, 10), 605.0, 595.0, 600.0)]
    rows += [(date(2026, 11, 20), 515.0, 505.0, 510.0), (date(2026, 11, 23), 535.0, 525.0, 530.0)]
    f = feat(close=530.0, atr14=10.0, ema20=520.0, ema50=500.0)
    v, state = _run(p, f, hist("INFY", rows), prev)
    assert state.stops["INFY"].anchor_date == new[0]
    assert state.stops["INFY"].computed_stop == pytest.approx(505.0)
    assert v[0].verdict == "HOLD"


def test_adjustments_is_required_keyword():
    p = pos()
    feats = pd.DataFrame([feat()], index=["INFY"])
    args = ([p], feats, flat_hist(), 0.0, {}, CFG, None, set(), AS_OF)
    with pytest.raises(TypeError):
        evaluate_holdings(*args)  # forgetting adjustments must not silently mean "none"
    with pytest.raises(TypeError):
        evaluate_holdings(*args, [])  # positional is not accepted either
    v, _ = evaluate_holdings(*args, adjustments=[])
    assert v[0].symbol == "INFY"


def test_new_listing_has_no_trend_break_and_uses_max_loss_stop():
    """3-session IPO (review probe): no 1-bar EMA50 'trend break', stop = avg x (1 - 8%)."""
    from mint.features import compute_features
    from mint.inputs import aggregate
    from mint.models import Lot

    rows = [
        ("IPO", "EQ", "2026-11-24", 500, 520, 600, 480, 560, 1e6),
        ("IPO", "EQ", "2026-11-25", 560, 555, 560, 530, 540, 4e5),
        ("IPO", "EQ", "2026-11-26", 540, 538, 540, 505, 510, 3e5),
    ]
    cols = ["symbol", "series", "date", "prev_close", "open", "high", "low", "close", "volume"]
    h = pd.DataFrame(rows, columns=cols)
    h["date"] = pd.to_datetime(h["date"])
    h["turnover_lacs"], h["trades"], h["deliv_qty"], h["deliv_pct"] = 1000.0, 1.0, 1e5, 40.0
    d = date(2026, 11, 26)
    f = compute_features(h, d, {})
    assert np.isnan(f.loc["IPO", "atr14"]) and np.isnan(f.loc["IPO", "ema50"])
    p = aggregate([Lot("IPO", date(2026, 11, 24), 555.0, 10, None, "")])
    v, st = evaluate_holdings(p, f, h, None, {}, CFG, None, set(), d, adjustments=[])
    assert v[0].stop == pytest.approx(555.0 * 0.92)
    assert "trend_break" not in names(v[0].signals)
    # a milder close on the same young listing is not an EXIT at all
    h.loc[2, ["low", "close"]] = 525.0, 530.0
    f = compute_features(h, d, {})
    v, _ = evaluate_holdings(p, f, h, None, {}, CFG, None, set(), d, adjustments=[])
    assert v[0].verdict == "WATCH" and v[0].stop == pytest.approx(510.6)
    assert names(v[0].signals) == {"consecutive_falls"}


def test_other_adjustment_rescales_carried_stop_no_false_exit():
    """Demerger/special dividend ('other', x0.95): CHECK on D, no stale-stop EXIT on D+1."""
    d_prev, d, d_next = date(2026, 11, 25), date(2026, 11, 26), AS_OF
    p = pos(avg=800.0)
    prev = HoldingState(d_prev, {}, {"INFY": StopState(920.0, D0, p.lot_identities, d_prev)})
    adj = [Adjustment("INFY", d, 0.95, "other")]

    f_d = pd.DataFrame([feat(close=910.0, ema20=900.0, ema50=890.0)], index=["INFY"])
    h = flat_hist(close=905.0)
    v, st = evaluate_holdings(
        [p], f_d, h, 0.02, {"IT": 0.02}, CFG, prev, {"INFY"}, d, adjustments=adj
    )
    assert v[0].verdict == "CHECK"
    assert v[0].stop == pytest.approx(874.0)
    assert st.stops["INFY"].computed_stop == pytest.approx(874.0)

    f_next = pd.DataFrame([feat(close=905.0, ema20=900.0, ema50=890.0, atr14=40.0)], index=["INFY"])
    v2, st2 = evaluate_holdings(
        [p], f_next, h, 0.02, {"IT": 0.02}, CFG, st, set(), d_next, adjustments=adj
    )
    assert v2[0].verdict != "EXIT"
    assert v2[0].stop == pytest.approx(874.0)
    assert st2.stops["INFY"].computed_stop == pytest.approx(874.0)


def test_carry_state_scales_by_every_factor_in_window():
    prev = StopState(1000.0, D0, {(D0, 100.0): 1}, date(2026, 11, 20))
    adj = [
        Adjustment("INFY", date(2026, 11, 20), 0.1, "share_count"),  # on prev.as_of: done
        Adjustment("INFY", date(2026, 11, 23), 0.5, "share_count"),
        Adjustment("INFY", date(2026, 11, 24), 0.9, "other"),
        Adjustment("TCS", date(2026, 11, 24), 0.5, "other"),
        Adjustment("INFY", date(2026, 11, 30), 0.5, "other"),  # after as_of
    ]
    got = carry_state(prev, "INFY", adj, AS_OF)
    assert got.computed_stop == pytest.approx(450.0)
    assert got.lot_identities == prev.lot_identities and got.as_of == AS_OF


def test_no_data_shows_rescaled_stop():
    p = pos(avg=500.0, qty=20, lots=idents((D0, 1000.0, 10)))
    prev = HoldingState(
        date(2026, 11, 26), {}, {"INFY": StopState(900.0, D0, p.lot_identities, date(2026, 11, 26))}
    )
    adj = [Adjustment("INFY", AS_OF, 0.5, "share_count")]
    v, st = evaluate_holdings(
        [p], pd.DataFrame(columns=list(feat().index)), flat_hist(), 0.0, {}, CFG, prev,
        set(), AS_OF, adjustments=adj,
    )  # fmt: skip
    assert v[0].verdict == "NO DATA"
    assert v[0].stop == pytest.approx(450.0)
    assert st.stops["INFY"].computed_stop == pytest.approx(450.0)
