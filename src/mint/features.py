"""Per-symbol feature table for one trading day, computed from adjusted history."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from mint.indicators import atr, ema, rsi

WINDOW = 20
MIN_DELIV_VALUES = 5
# Fewest own sessions before an indicator is reported; below it the value is NaN
# ("unavailable"), never an estimate from a handful of bars (spec §7.4 relies on a
# missing ATR to fall back to the max-loss stop for new listings).
MIN_SESSIONS = {"atr14": 14, "rsi14": 15, "ema20": 20, "ema50": 50, "ema200": 200}


def compute_features(
    history: pd.DataFrame, as_of: date, industries: dict[str, str]
) -> pd.DataFrame:
    """One row per symbol that traded on ``as_of``, indexed by symbol.

    Units: ``pct_change`` and ``atr_pct`` are percents (5.0 = 5%); ``ret_1m`` /
    ``ret_3m`` are fractions (0.10 = +10%); ``deliv_pct`` is a percent; prices are
    rupees; volumes are shares; turnover is in lacs.

    Lookbacks count the symbol's own sessions (rows), not calendar days. Averages and
    ``high20_prior``/``high55_prior`` use the sessions before ``as_of`` (today excluded);
    with fewer than 20 prior sessions the available ones are used. ``deliv_avg20``
    ignores NaN and is NaN with fewer than 5 valid values. Indicators are NaN below
    ``MIN_SESSIONS`` (atr14/atr_pct < 14, rsi14 < 15, ema20 < 20, ema50 < 50,
    ema200 < 200 sessions); consumers treat NaN as "unavailable", not as a failed check.
    ``days_above_ema20`` counts consecutive sessions before today with close > ema20;
    ``down_streak`` counts consecutive sessions ending today with close < prev_close.
    """
    cutoff = pd.Timestamp(as_of)
    df = history[history["date"] <= cutoff].sort_values(["symbol", "date"], kind="stable")
    df = df.reset_index(drop=True)
    sym = df["symbol"]
    g = df.groupby("symbol", sort=False)

    df["ema20"] = ema(df["close"], 20, sym)
    df["ema50"] = ema(df["close"], 50, sym)
    df["ema200"] = ema(df["close"], 200, sym)
    df["rsi14"] = rsi(df["close"], 14, sym)
    df["atr14"] = atr(df["high"], df["low"], df["close"], 14, sym)
    # k = sessions back from the symbol's latest row (0 = latest).
    df["k"] = g.cumcount(ascending=False)
    df["n"] = g["close"].transform("size")

    last = df[df["k"] == 0].set_index("symbol")
    last = last[last["date"] == cutoff]
    prior = df[(df["k"] >= 1) & (df["k"] <= 55)]
    p20 = prior[prior["k"] <= WINDOW]
    g20 = p20.groupby("symbol")
    g55 = prior.groupby("symbol")

    out = pd.DataFrame(index=last.index)
    out.index.name = "symbol"
    out["series"] = last["series"]
    out["close"] = last["close"]
    out["prev_close"] = last["prev_close"]
    out["pct_change"] = (last["close"] / last["prev_close"] - 1) * 100
    for c in ("ema20", "ema50", "ema200", "rsi14", "atr14"):
        out[c] = last[c]
    out["days_history"] = last["n"].astype(int)
    for c, need in MIN_SESSIONS.items():
        out.loc[out["days_history"] < need, c] = np.nan
    out["atr_pct"] = out["atr14"] / out["close"] * 100

    out["vol_avg20"] = g20["volume"].mean()
    out["vol_multiple"] = last["volume"] / out["vol_avg20"].where(out["vol_avg20"] > 0)
    out["deliv_pct"] = last["deliv_pct"]
    deliv = g20["deliv_pct"]
    out["deliv_avg20"] = deliv.mean().where(deliv.count() >= MIN_DELIV_VALUES)
    out["turnover_avg20_lacs"] = g20["turnover_lacs"].mean()
    out["high20_prior"] = g20["high"].max()
    out["high55_prior"] = g55["high"].max()
    for col, back in (("ret_1m", 21), ("ret_3m", 63)):
        ref = df[df["k"] == back].set_index("symbol")["close"]
        out[col] = last["close"] / ref - 1

    older = df[df["k"] >= 1]
    bad = older[~(older["close"] > older["ema20"])]
    first_bad = bad.groupby("symbol")["k"].min()
    out["days_above_ema20"] = (first_bad.reindex(out.index) - 1).fillna(out["days_history"] - 1)
    not_down = df[~(df["close"] < df["prev_close"])]
    first_up = not_down.groupby("symbol")["k"].min()
    out["down_streak"] = first_up.reindex(out.index).fillna(out["days_history"])
    for c in ("days_above_ema20", "down_streak"):
        out[c] = out[c].astype(int)

    out["industry"] = out.index.map(lambda s: industries.get(s, "Other"))
    cols = [
        "series", "close", "prev_close", "pct_change", "ema20", "ema50", "ema200",
        "rsi14", "atr14", "atr_pct", "vol_avg20", "vol_multiple", "deliv_pct",
        "deliv_avg20", "turnover_avg20_lacs", "high20_prior", "high55_prior",
        "ret_1m", "ret_3m", "days_history", "days_above_ema20", "down_streak",
        "industry",
    ]  # fmt: skip
    return out[cols]
