"""Sell-side signals and verdicts for the owner's real positions."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd

from mint.config import HoldingsConfig
from mint.history import Adjustment
from mint.indicators import atr
from mint.models import HoldingVerdict, Position, Signal
from mint.state import HoldingState, StopState

NO_DATA_REASON = "no price today — check the symbol"
CHECK_REASON = "price adjusted by NSE (not a split/bonus) — verify your lot"
_STOP_SIGNALS = {"stop", "max_loss"}
ATR_SESSIONS = 14


def _rs(x: float) -> str:
    return f"₹{x:,.2f}"


def _nan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x)) or bool(pd.isna(x))


def decide(signals: list[Signal]) -> str:
    strengths = [s.strength for s in signals]
    if "exit" in strengths or strengths.count("strong") >= 2:
        return "EXIT"
    if "strong" in strengths or "warning" in strengths:
        return "WATCH"
    if "partial" in strengths:
        return "BOOK PARTIAL"
    return "HOLD"


def _added(pos: Position, prev: StopState) -> list[date]:
    """Buy dates of raw lot identities that are new or whose raw quantity increased."""
    return [
        d
        for (d, price), q in pos.lot_identities.items()
        if q > prev.lot_identities.get((d, price), 0)
    ]


def _anchor(pos: Position, prev: StopState | None) -> date:
    if prev is None:
        return pos.first_buy_date
    added = _added(pos, prev)
    return max(added) if added else prev.anchor_date


def carry_state(
    prev: StopState, symbol: str, adjustments: list[Adjustment], as_of: date
) -> StopState:
    """Rescale the persisted computed stop for every price adjustment since ``prev.as_of``.

    The computed stop lives in the adjusted-history price space, so it follows every
    factor applied to history — splits/bonuses and "other" actions (demergers, rights,
    special dividends) alike. Lot identities stay raw (as typed) and are not touched.
    """
    factor = 1.0
    for a in adjustments:
        if a.symbol == symbol and a.factor > 0 and prev.as_of < a.ex_date <= as_of:
            factor *= a.factor
    return StopState(prev.computed_stop * factor, prev.anchor_date, prev.lot_identities, as_of)


def compute_stop(
    pos: Position,
    sym_history: pd.DataFrame,
    atr14_today: float,
    cfg: HoldingsConfig,
    anchor_date: date,
) -> float:
    """max(initial, trailing) stop from ``anchor_date``; ignores the owner's stop."""
    fallback = pos.avg_price * (1 - cfg.max_loss_pct / 100)
    if _nan(atr14_today):
        return fallback
    h = sym_history.sort_values("date")
    anchor = pd.Timestamp(anchor_date)
    atr_anchor = float(atr14_today)
    if len(h):
        # ATR is unavailable for the first ATR_SESSIONS bars (as in features)
        full = atr(h["high"], h["low"], h["close"], ATR_SESSIONS)
        full = full.where(pd.Series(range(len(h)), index=h.index) >= ATR_SESSIONS - 1)
        valid = full.where(h["date"] <= anchor).dropna()
        # ATR as of the anchor date, else the earliest available one
        later = full.dropna()
        if len(valid):
            atr_anchor = float(valid.iloc[-1])
        elif len(later):
            atr_anchor = float(later.iloc[0])
    initial = pos.avg_price - cfg.initial_atr_multiple * atr_anchor
    since = h.loc[h["date"] >= anchor, "close"]
    if len(since):
        trailing = float(since.max()) - cfg.trailing_atr_multiple * float(atr14_today)
        return max(initial, trailing)
    return initial


def ratchet_stop(
    pos: Position, computed: float, prev: StopState | None, as_of: date | None = None
) -> StopState:
    """Ratchet only the computed stop; the owner's stop is applied separately each day.

    A new/larger raw lot resets (fresh computed stop, anchor = newest added buy date);
    removed or reduced lots keep the previous stop and anchor.
    """
    as_of = as_of or (prev.as_of if prev else pos.latest_buy_date)
    if prev is None or _added(pos, prev):
        return StopState(computed, _anchor(pos, prev), dict(pos.lot_identities), as_of)
    return StopState(
        max(prev.computed_stop, computed), prev.anchor_date, dict(pos.lot_identities), as_of
    )


def used_stop(pos: Position, state: StopState) -> float:
    return pos.stop_loss if pos.stop_loss is not None else state.computed_stop


def holding_signals(
    pos: Position,
    f: pd.Series,
    nifty_ret_1m: float | None,
    industry_ret_1m: float | None,
    cfg: HoldingsConfig,
    stop: float,
) -> list[Signal]:
    out: list[Signal] = []
    close = float(f["close"])
    pnl = (close / pos.avg_price - 1) * 100

    if close < stop:
        out.append(Signal("stop", "exit", f"Closed {_rs(close)}, below your stop {_rs(stop)}"))
    if pnl <= -cfg.max_loss_pct:
        out.append(
            Signal(
                "max_loss",
                "strong",
                f"Down {abs(pnl):.2f}% from your average {_rs(pos.avg_price)} "
                f"(limit {cfg.max_loss_pct:g}%)",
            )
        )

    ema50, ema20 = f["ema50"], f["ema20"]
    if not _nan(ema50) and close < ema50:
        out.append(
            Signal(
                "trend_break",
                "strong",
                f"Closed {_rs(close)}, below its 50-day average {_rs(ema50)}",
            )
        )
    elif (
        not _nan(ema20) and close < ema20 and f["days_above_ema20"] >= cfg.short_ema_min_days_above
    ):
        out.append(
            Signal(
                "trend_break",
                "strong",
                f"Closed {_rs(close)}, below its 20-day average {_rs(ema20)} "
                f"after {int(f['days_above_ema20'])} days above it",
            )
        )

    if (
        not _nan(f["pct_change"])
        and not _nan(f["vol_multiple"])
        and not _nan(f["deliv_pct"])
        and not _nan(f["deliv_avg20"])
        and f["pct_change"] < 0
        and f["vol_multiple"] >= cfg.distribution_volume_multiple
        and f["deliv_pct"] > f["deliv_avg20"]
    ):
        out.append(
            Signal(
                "distribution",
                "strong",
                f"Fell {abs(f['pct_change']):.2f}% on {f['vol_multiple']:.2f}x normal volume "
                f"with delivery {f['deliv_pct']:.2f}% (avg {f['deliv_avg20']:.2f}%)",
            )
        )

    if f["down_streak"] >= cfg.consecutive_down_days:
        out.append(
            Signal(
                "consecutive_falls", "warning", f"Down {int(f['down_streak'])} sessions in a row"
            )
        )

    ret = f["ret_1m"]
    benches = [b for b in (nifty_ret_1m, industry_ret_1m) if b is not None and not _nan(b)]
    if (
        benches
        and not _nan(ret)
        and all((b - ret) * 100 >= cfg.weak_vs_market_pts - 1e-9 for b in benches)
    ):
        worst = min(benches)
        out.append(
            Signal(
                "weak_vs_market",
                "warning",
                f"1-month return {ret * 100:.2f}% trails the market by at least "
                f"{(worst - ret) * 100:.2f} points",
            )
        )

    if not _nan(f["rsi14"]) and f["rsi14"] > cfg.overextended_rsi:
        out.append(
            Signal(
                "overextended",
                "partial",
                f"RSI {f['rsi14']:.2f} is above {cfg.overextended_rsi:g}"
                " — consider booking some profit",
            )
        )
    elif not _nan(ema20) and close > ema20 * (1 + cfg.overextended_above_ema20_pct / 100):
        out.append(
            Signal(
                "overextended",
                "partial",
                f"Closed {_rs(close)}, more than {cfg.overextended_above_ema20_pct:g}% above its "
                f"20-day average {_rs(ema20)} — consider booking some profit",
            )
        )
    return out


def evaluate_holdings(
    positions: list[Position],
    features: pd.DataFrame,
    history: pd.DataFrame,
    nifty_ret_1m: float | None,
    industry_ret_1m: dict[str, float],
    cfg: HoldingsConfig,
    previous: HoldingState | None,
    check_symbols: set[str],
    as_of: date,
    *,
    adjustments: list[Adjustment],
) -> tuple[list[HoldingVerdict], HoldingState]:
    """``adjustments`` must be the same list given to ``adjust_lots`` (it rescales the
    carried stop for every history adjustment — split, bonus or "other"; omitting it
    would bring back a false EXIT)."""
    prev_verdicts = previous.verdicts if previous else {}
    prev_stops = previous.stops if previous else {}
    verdicts: list[HoldingVerdict] = []
    new_stops: dict[str, StopState] = {}
    hist_by_sym = {s: g for s, g in history.groupby("symbol")} if len(history) else {}

    for pos in positions:
        sym = pos.symbol
        prev_v = prev_verdicts.get(sym)
        prev_stop = prev_stops.get(sym)
        carried = carry_state(prev_stop, sym, adjustments, as_of) if prev_stop else None
        if sym not in features.index:
            if carried is not None:
                new_stops[sym] = carried
            verdicts.append(
                HoldingVerdict(
                    sym,
                    "NO DATA",
                    [Signal("no_data", "warning", NO_DATA_REASON)],
                    None,
                    None,
                    used_stop(pos, carried) if carried else pos.stop_loss,
                    pos.quantity,
                    pos.avg_price,
                    prev_v,
                )  # fmt: skip
            )
            continue

        f = features.loc[sym]
        close = float(f["close"])
        sym_hist = hist_by_sym.get(sym, history.iloc[0:0])
        is_check = sym in check_symbols

        if is_check and carried is not None:
            state = carried  # prices are suspect: do not ratchet today
            new_stops[sym] = state
        else:
            computed = compute_stop(pos, sym_hist, f["atr14"], cfg, _anchor(pos, carried))
            state = ratchet_stop(pos, computed, carried, as_of)
            if not is_check:  # a CHECK session with no history persists nothing
                new_stops[sym] = state
        stop = used_stop(pos, state)

        signals = holding_signals(
            pos, f, nifty_ret_1m, industry_ret_1m.get(f["industry"]), cfg, stop
        )
        if is_check:
            signals = [s for s in signals if s.name not in _STOP_SIGNALS]
            signals.insert(0, Signal("check", "warning", CHECK_REASON))
            verdict = "CHECK"
        else:
            verdict = decide(signals)
        verdicts.append(
            HoldingVerdict(
                sym,
                verdict,
                signals,
                close,
                (close / pos.avg_price - 1) * 100,
                stop,
                pos.quantity,
                pos.avg_price,
                prev_v,
            )  # fmt: skip
        )

    new_state = HoldingState(as_of, {v.symbol: v.verdict for v in verdicts}, new_stops)
    return verdicts, new_state
