"""Market screen: universe filter, buy-setup scoring, unusual activity, overview."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from mint.config import ScoringConfig, UniverseConfig, UnusualConfig
from mint.models import BuyIdea, MarketOverview, UnusualActivity

SURVEILLANCE_BANNER = "surveillance lists not checked — verify ASM/GSM before buying"
MIN_INDUSTRY_MEMBERS = 5
TICK = 0.05


def filter_universe(
    features: pd.DataFrame, cfg: UniverseConfig, surveillance: set[str]
) -> pd.DataFrame:
    f = features
    mask = (
        f["series"].isin(cfg.series)
        & (f["close"] >= cfg.min_close)
        & (f["turnover_avg20_lacs"] >= cfg.min_avg_turnover_lacs)
        & ~f.index.isin(list(surveillance))
        & (f["days_history"] >= cfg.min_history_days)
    )
    return f[mask]


def _industry_medians(universe: pd.DataFrame, col: str) -> dict[str, float]:
    """Per-industry median of ``col`` (>= MIN_INDUSTRY_MEMBERS members, not Other)."""
    out: dict[str, float] = {}
    for name, grp in universe.groupby("industry"):
        if name != "Other" and len(grp) >= MIN_INDUSTRY_MEMBERS:
            out[str(name)] = float(grp[col].median())
    return out


def industry_returns(universe: pd.DataFrame) -> dict[str, float]:
    return _industry_medians(universe, "ret_1m")


def _rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True).fillna(0.0)


def _ok(x) -> bool:
    return not pd.isna(x)


def _fmt(x: float) -> str:
    return f"{x:.1f}"


def score_buy_setups(universe: pd.DataFrame, cfg: ScoringConfig) -> pd.DataFrame:
    u = universe.copy()
    w = cfg.weights
    n = len(u)
    if n == 0:
        u["score"] = pd.Series(dtype=float)
        u["reasons"] = pd.Series(dtype=object)
        return u

    # --- relative strength
    r1, r3 = _rank(u["ret_1m"]), _rank(u["ret_3m"])
    if (u["industry"] == "Other").all():
        rs = (r1 + r3) / 2
    else:
        med = _industry_medians(u, "ret_1m")
        uni_med = float(u["ret_1m"].median())
        ind_med = u["industry"].map(med).fillna(uni_med)
        rs = (r1 + r3 + _rank(u["ret_1m"] - ind_med)) / 3

    scores: list[float] = []
    reasons: list[list[str]] = []
    for i, (_, r) in enumerate(u.iterrows()):
        why: list[str] = []
        # trend: only available averages count (NaN = too little history, not a failure)
        close = r["close"]
        spans = [n for n, c in ((20, "ema20"), (50, "ema50"), (200, "ema200")) if _ok(r[c])]
        checks = [close > r[f"ema{n}"] for n in spans]
        if 50 in spans and 200 in spans:
            checks.append(r["ema50"] > r["ema200"])
        sat = sum(bool(c) for c in checks)
        trend = w["trend"] * sat / len(checks) if checks else 0.0
        if checks and sat == len(checks):
            label = "/".join(str(n) for n in spans)
            plural = "s" if len(spans) > 1 else ""
            short = "" if 200 in spans else " (short history)"
            why.append(f"Above {label}-day average{plural}{short}")
        elif sat:
            why.append(f"Trend: {sat} of {len(checks)} checks pass")
        # momentum
        lo, hi = cfg.rsi_healthy
        rsi = r["rsi14"]
        if lo <= rsi <= hi:
            mom = w["momentum"]
            why.append(f"RSI {rsi:.0f} in healthy range")
        elif hi < rsi <= cfg.rsi_overbought:
            mom = w["momentum"] / 2
        else:
            mom = 0.0
        # relative strength
        rel = w["relative_strength"] * float(rs.iloc[i])
        if rs.iloc[i] >= 0.8:
            why.append(f"Relative strength in top {max(1, round((1 - rs.iloc[i]) * 100))}%")
        # breakout
        brk = 0.0
        broke55 = close > r["high55_prior"]
        broke20 = close > r["high20_prior"]
        if broke20 or broke55:
            if r["vol_multiple"] >= cfg.breakout_volume_multiple:
                brk = w["breakout"]
                lvl = "55" if broke55 else "20"
                why.append(f"Breakout above {lvl}-day high on {r['vol_multiple']:.1f}× volume")
            else:
                brk = 0.4 * w["breakout"]
                why.append("Price breakout, volume not confirming")
        # accumulation
        acc = 0.0
        if r["deliv_pct"] > r["deliv_avg20"]:
            acc = w["accumulation"]
            why.append(f"Delivery {r['deliv_pct']:.0f}% vs {r['deliv_avg20']:.0f}% avg")
        total = trend + mom + rel + brk + acc
        if r["pct_change"] > cfg.chase_gain_pct:
            total -= cfg.chase_penalty
            why.append(f"Penalty: up {_fmt(r['pct_change'])}% today (chasing)")
        if r["atr_pct"] > cfg.max_atr_pct:
            total -= cfg.atr_penalty
            why.append(f"Penalty: volatile (ATR {_fmt(r['atr_pct'])}% of price)")
        scores.append(float(np.clip(total, 0, 100)))
        reasons.append(why)

    u["score"] = scores
    u["reasons"] = reasons
    u["_sym"] = u.index.astype(str)
    u = u.sort_values(["score", "_sym"], ascending=[False, True]).drop(columns="_sym")
    return u


def _tick(x: float) -> float:
    return round(round(x / TICK) * TICK, 2)


def trade_levels(close: float, atr: float, cfg: ScoringConfig) -> tuple[float, float, float, float]:
    stop = close - cfg.stop_atr_multiple * atr
    target = close + cfg.target_risk_multiple * (close - stop)
    return (
        _tick(close),
        _tick(close + cfg.entry_atr_band * atr),
        _tick(stop),
        _tick(target),
    )


def top_buy_ideas(scored: pd.DataFrame, n: int, cfg: ScoringConfig) -> list[BuyIdea]:
    ideas = []
    for sym, r in scored.head(n).iterrows():
        lo, hi, stop, target = trade_levels(float(r["close"]), float(r["atr14"]), cfg)
        ideas.append(
            BuyIdea(
                symbol=str(sym),
                score=float(r["score"]),
                close=float(r["close"]),
                entry_low=lo,
                entry_high=hi,
                stop=stop,
                target=target,
                reasons=list(r["reasons"]),
                industry=str(r["industry"]),
            )
        )
    return ideas


def scan_unusual(universe: pd.DataFrame, cfg: UnusualConfig) -> list[UnusualActivity]:
    u = universe
    hit = u[
        (u["vol_multiple"] >= cfg.volume_multiple)
        & (u["deliv_pct"] >= cfg.min_deliv_pct)
        & (u["deliv_pct"] > u["deliv_avg20"])
    ].copy()
    hit["_sym"] = hit.index.astype(str)
    hit = hit.sort_values(["vol_multiple", "_sym"], ascending=[False, True]).head(cfg.top_n)
    return [
        UnusualActivity(
            symbol=str(sym),
            volume_multiple=float(r["vol_multiple"]),
            deliv_pct=float(r["deliv_pct"]),
            pct_change=float(r["pct_change"]),
            industry=str(r["industry"]),
        )
        for sym, r in hit.iterrows()
    ]


def market_overview(
    features: pd.DataFrame,
    universe: pd.DataFrame,
    index_close: pd.DataFrame | None,
    as_of: date,
) -> MarketOverview:
    eq = features[features["series"] == "EQ"]
    advances = int((eq["pct_change"] > 0).sum())
    declines = int((eq["pct_change"] < 0).sum())

    med = _industry_medians(universe, "pct_change")
    ranked = sorted(med.items(), key=lambda kv: (-kv[1], kv[0]))
    strong = [k for k, _ in ranked[:2]]
    weak = [k for k, _ in sorted(med.items(), key=lambda kv: (kv[1], kv[0]))[:2] if k not in strong]

    nifty_close = nifty_pct = None
    if index_close is not None and not index_close.empty:
        row = index_close[index_close["index_name"] == "Nifty 50"]
        if not row.empty:
            nifty_close = float(row.iloc[0]["close"])
            nifty_pct = float(row.iloc[0]["pct_change"])
    return MarketOverview(as_of, nifty_close, nifty_pct, advances, declines, strong, weak)
