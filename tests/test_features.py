from datetime import date

import numpy as np
import pandas as pd

from mint.features import compute_features

AS_OF = date(2026, 6, 30)


def make_hist(symbol, closes, volumes=None, series="EQ", end=AS_OF, deliv=None):
    n = len(closes)
    dates = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "series": series,
            "date": dates,
            "prev_close": np.r_[np.nan, closes[:-1]],
            "open": closes,
            "high": closes + 1,
            "low": closes - 1,
            "close": closes,
            "volume": np.asarray(volumes if volumes is not None else [100.0] * n),
            "turnover_lacs": 50.0,
            "trades": 10.0,
            "deliv_qty": 10.0,
            "deliv_pct": np.asarray(deliv if deliv is not None else [40.0] * n),
        }
    )


def test_features_breakout_baseline_excludes_today():
    h = make_hist("AAA", [100.0] * 21, volumes=[100.0] * 20 + [400.0])
    f = compute_features(h, AS_OF, {})
    assert f.loc["AAA", "vol_avg20"] == 100
    assert f.loc["AAA", "vol_multiple"] == 4


def test_features_down_streak():
    closes = [100.0, 102, 104, 105, 103, 101]
    f = compute_features(make_hist("AAA", closes), AS_OF, {})
    assert f.loc["AAA", "down_streak"] == 2


def test_features_short_history():
    closes = np.linspace(100, 120, 50)
    f = compute_features(make_hist("AAA", closes), AS_OF, {})
    r = f.loc["AAA"]
    assert np.isnan(r["ema200"])
    assert r["days_history"] == 50
    assert np.isnan(r["ret_3m"])
    assert not np.isnan(r["ret_1m"])


def test_features_only_symbols_trading_today():
    a = make_hist("AAA", [100.0] * 30)
    b = make_hist("BBB", [100.0] * 30, end=date(2026, 6, 29))
    f = compute_features(pd.concat([a, b]), AS_OF, {})
    assert list(f.index) == ["AAA"]


def test_features_units_and_industry():
    closes = [100.0] * 69 + [110.0]
    f = compute_features(make_hist("AAA", closes), AS_OF, {"AAA": "Banks"})
    r = f.loc["AAA"]
    assert np.isclose(r["pct_change"], 10.0)
    assert np.isclose(r["ret_1m"], 0.10)
    assert np.isclose(r["ret_3m"], 0.10)
    assert np.isclose(r["atr_pct"], r["atr14"] / 110.0 * 100)
    assert r["industry"] == "Banks"
    assert (
        compute_features(make_hist("ZZZ", [100.0] * 5), AS_OF, {}).loc["ZZZ", "industry"] == "Other"
    )
    assert r["high20_prior"] == 101.0


def test_features_days_above_ema20_and_deliv():
    closes = list(np.linspace(100, 160, 40)) + [100.0]  # steady rise then crash today
    deliv = [np.nan] * 21 + [50.0] * 19 + [30.0]
    r = compute_features(make_hist("AAA", closes, deliv=deliv), AS_OF, {}).loc["AAA"]
    assert r["days_above_ema20"] == 39
    assert r["deliv_avg20"] == 50.0
    few = [np.nan] * 37 + [50.0] * 3 + [30.0]
    r2 = compute_features(make_hist("AAA", closes, deliv=few), AS_OF, {}).loc["AAA"]
    assert np.isnan(r2["deliv_avg20"])


def test_features_days_above_ema20_long_streak_old_breach():
    # 101 sessions: dip at k=80, then rising to today; true streak = 79 (k=1..79)
    closes = np.r_[np.linspace(100, 200, 21), [50.0], np.linspace(120, 400, 79)]
    assert len(closes) == 101
    r = compute_features(make_hist("AAA", closes), AS_OF, {}).loc["AAA"]
    # brute force: count back from yesterday while close > ema20
    c = pd.Series(closes)
    above = (c > c.ewm(span=20, adjust=False).mean()).to_numpy()[:-1][::-1]
    expected = int(np.argmin(above)) if not above.all() else len(above)
    assert expected > 55  # exercises the old 55-session cutoff
    assert r["days_above_ema20"] == expected


def test_features_ignores_rows_after_as_of():
    h = make_hist("AAA", [100.0] * 30, end=date(2026, 7, 7))
    f = compute_features(h, AS_OF, {})
    assert f.loc["AAA", "days_history"] == 25
    assert f.loc["AAA", "close"] == 100.0


def test_indicators_unavailable_below_their_spans():
    """A new listing has no ATR/EMA/RSI yet (NaN = unavailable), not a 1-3 bar estimate."""
    closes = list(np.linspace(100, 110, 13))
    f = compute_features(make_hist("NEW", closes), AS_OF, {}).loc["NEW"]
    for c in ("atr14", "atr_pct", "rsi14", "ema20", "ema50", "ema200"):
        assert np.isnan(f[c]), c
    at = {
        14: ("atr14", "atr_pct"),
        15: ("rsi14",),
        20: ("ema20",),
        50: ("ema50",),
        200: ("ema200",),
    }
    for n, cols in at.items():
        below = compute_features(make_hist("S", np.linspace(100, 110, n - 1)), AS_OF, {})
        enough = compute_features(make_hist("S", np.linspace(100, 110, n)), AS_OF, {})
        for c in cols:
            assert np.isnan(below.loc["S", c]), (c, n - 1)
            assert not np.isnan(enough.loc["S", c]), (c, n)
