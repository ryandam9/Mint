from datetime import date

import numpy as np
import pandas as pd

from mint.config import ScoringConfig, UniverseConfig, UnusualConfig
from mint.screen import (
    SURVEILLANCE_BANNER,
    filter_universe,
    industry_returns,
    market_overview,
    scan_unusual,
    score_buy_setups,
    top_buy_ideas,
    trade_levels,
)

UCFG = UniverseConfig(
    series=("EQ",),
    min_close=50,
    min_avg_turnover_lacs=100,
    min_history_days=60,
    long_history_days=200,
)
SCFG = ScoringConfig(
    top_n_ideas=5,
    top_n_report=20,
    weights={
        "trend": 30,
        "momentum": 15,
        "relative_strength": 25,
        "breakout": 20,
        "accumulation": 10,
    },
    rsi_healthy=(50, 70),
    rsi_overbought=75,
    breakout_lookbacks=(20, 55),
    breakout_volume_multiple=1.5,
    chase_gain_pct=8,
    chase_penalty=15,
    max_atr_pct=6,
    atr_penalty=10,
    stop_atr_multiple=2.0,
    entry_atr_band=0.5,
    target_risk_multiple=2.0,
)
XCFG = UnusualConfig(volume_multiple=3.0, min_deliv_pct=50, top_n=3)

BASE = dict(
    series="EQ",
    close=110.0,
    prev_close=108.0,
    pct_change=1.8,
    ema20=105.0,
    ema50=100.0,
    ema200=90.0,
    rsi14=60.0,
    atr14=2.0,
    atr_pct=2.0,
    vol_avg20=1000.0,
    vol_multiple=2.0,
    deliv_pct=60.0,
    deliv_avg20=45.0,
    turnover_avg20_lacs=500.0,
    high20_prior=108.0,
    high55_prior=109.0,
    ret_1m=0.1,
    ret_3m=0.2,
    days_history=250,
    days_above_ema20=12,
    down_streak=0,
    industry="Other",
)


def frame(rows):
    return pd.DataFrame({s: {**BASE, **o} for s, o in rows.items()}).T.infer_objects()


def test_universe_filters_each_rule():
    f = frame(
        {
            "OK": {},
            "SER": {"series": "BE"},
            "CHEAP": {"close": 10.0},
            "ILLIQ": {"turnover_avg20_lacs": 5.0},
            "SURV": {},
            "NEW": {"days_history": 10},
        }
    )
    out = filter_universe(f, UCFG, {"SURV"})
    assert list(out.index) == ["OK"]


def test_banner():
    assert "ASM/GSM" in SURVEILLANCE_BANNER


def test_perfect_setup_scores_high():
    s = score_buy_setups(frame({"A": {}}), SCFG)
    assert s.loc["A", "score"] >= 95
    assert any("Breakout" in r for r in s.loc["A", "reasons"])


def test_chasing_penalised():
    # weaken the setup so the clip at 100 is not hit
    a = score_buy_setups(frame({"A": {"deliv_pct": 10.0}}), SCFG).loc["A", "score"]
    b = score_buy_setups(frame({"A": {"deliv_pct": 10.0, "pct_change": 9.0}}), SCFG).loc[
        "A", "score"
    ]
    assert round(a - b, 6) == 15
    assert any(
        "chasing" in r
        for r in score_buy_setups(frame({"A": {"pct_change": 9.0}}), SCFG).loc["A", "reasons"]
    )


def test_short_history_trend_not_penalised():
    f = frame({"A": {"ema200": np.nan}})
    s = score_buy_setups(f, SCFG)
    full = score_buy_setups(frame({"A": {}}), SCFG)
    assert s.loc["A", "score"] == full.loc["A", "score"]


def test_nan_emas_are_unavailable_not_failed():
    """Only available averages count; a missing EMA neither passes nor fails a check."""
    s = score_buy_setups(frame({"A": {"ema20": np.nan, "ema200": np.nan}}), SCFG).loc["A"]
    full = score_buy_setups(frame({"A": {}}), SCFG).loc["A"]
    assert s["score"] == full["score"]
    assert "Above 50-day average (short history)" in s["reasons"]
    none = score_buy_setups(
        frame({"A": {"ema20": np.nan, "ema50": np.nan, "ema200": np.nan, "rsi14": np.nan}}),
        SCFG,
    ).loc["A"]
    assert none["score"] < full["score"]  # no trend or momentum credit, but no crash
    assert not any("Trend" in r or "Above" in r for r in none["reasons"])


def test_ranking_deterministic_ties():
    s = score_buy_setups(frame({"B": {}, "A": {}, "C": {}}), SCFG)
    assert list(s.index) == ["A", "B", "C"]


def test_rs_drops_industry_when_all_other():
    # two symbols; B is best in ret_1m, worse in ret_3m: ranks (1.0,0.5) vs (0.5,1.0) -> equal means
    f = frame({"A": {"ret_1m": 0.2, "ret_3m": 0.1}, "B": {"ret_1m": 0.1, "ret_3m": 0.2}})
    f["close"] = 40.0  # no trend/breakout: isolate other components
    f["ema20"] = f["ema50"] = f["ema200"] = 100.0
    f["high20_prior"] = f["high55_prior"] = 100.0
    f["rsi14"] = 10.0
    f["deliv_pct"] = 0.0
    s = score_buy_setups(f, SCFG)
    assert s.loc["A", "score"] == s.loc["B", "score"] == 25 * 0.75


def test_industry_median_needs_five_members():
    rows = {f"I{i}": {"industry": "Ind", "ret_1m": 0.01 * i} for i in range(5)}
    rows["X"] = {"industry": "Small", "ret_1m": 0.5}
    rows["Y"] = {"industry": "Small", "ret_1m": 0.4}
    r = industry_returns(frame(rows))
    assert "Ind" in r and "Small" not in r
    assert r["Ind"] == 0.02


def test_trade_levels():
    assert trade_levels(500.0, 10.0, SCFG) == (500.0, 505.0, 480.0, 540.0)


def test_top_buy_ideas():
    s = score_buy_setups(frame({"A": {}, "B": {"rsi14": 90.0}}), SCFG)
    ideas = top_buy_ideas(s, 1, SCFG)
    assert len(ideas) == 1 and ideas[0].symbol == "A"
    assert ideas[0].entry_low == 110.0 and ideas[0].stop == 106.0


def test_unusual_requires_delivery():
    f = frame(
        {
            "LOWD": {"vol_multiple": 4.0, "deliv_pct": 30.0},
            "GOOD": {"vol_multiple": 4.0, "deliv_pct": 60.0, "deliv_avg20": 40.0},
            "BELOWAVG": {"vol_multiple": 5.0, "deliv_pct": 60.0, "deliv_avg20": 70.0},
        }
    )
    out = scan_unusual(f, XCFG)
    assert [u.symbol for u in out] == ["GOOD"]


def test_market_overview_counts():
    f = frame(
        {
            "A": {"pct_change": 1.0},
            "B": {"pct_change": 2.0},
            "C": {"pct_change": 0.5},
            "D": {"pct_change": -1.0},
            "E": {"series": "BE", "pct_change": 5.0},
        }
    )
    idx = pd.DataFrame(
        [
            {
                "index_name": "Nifty 50",
                "date": date(2026, 11, 27),
                "close": 25000.0,
                "pct_change": 0.4,
            }
        ]
    )
    o = market_overview(f, f[f.series == "EQ"], idx, date(2026, 11, 27))
    assert (o.advances, o.declines) == (3, 1)
    assert o.nifty_close == 25000.0 and o.nifty_pct == 0.4
    o2 = market_overview(f, f, None, date(2026, 11, 27))
    assert o2.nifty_close is None and o2.nifty_pct is None


def test_overview_industries():
    rows = {}
    for i in range(5):
        rows[f"H{i}"] = {"industry": "Hot", "pct_change": 3.0}
        rows[f"M{i}"] = {"industry": "Mid", "pct_change": 0.0}
        rows[f"C{i}"] = {"industry": "Cold", "pct_change": -3.0}
        rows[f"O{i}"] = {"industry": "Other", "pct_change": 9.0}
    f = frame(rows)
    o = market_overview(f, f, None, date(2026, 11, 27))
    assert o.strong_industries[0] == "Hot" and o.weak_industries[0] == "Cold"
    assert "Other" not in o.strong_industries
