"""Technical indicators (EMA, Wilder RSI, Wilder ATR).

Each function takes plain Series for one symbol. Pass ``groups`` (a Series aligned
to the input, e.g. the symbol column of a long frame sorted by date within symbol)
to compute per group in a single vectorised pass with no Python loop.
"""

from __future__ import annotations

import pandas as pd


def _ewm_mean(s: pd.Series, groups: pd.Series | None, **kw) -> pd.Series:
    if groups is None:
        return s.ewm(adjust=False, **kw).mean()
    out = s.groupby(groups, sort=False).ewm(adjust=False, **kw).mean()
    return out.reset_index(level=0, drop=True).reindex(s.index)


def _shift(s: pd.Series, groups: pd.Series | None) -> pd.Series:
    return s.shift(1) if groups is None else s.groupby(groups, sort=False).shift(1)


def ema(s: pd.Series, span: int, groups: pd.Series | None = None) -> pd.Series:
    return _ewm_mean(s, groups, span=span)


def rsi(close: pd.Series, n: int = 14, groups: pd.Series | None = None) -> pd.Series:
    """Wilder RSI, 0-100. All-up gives 100, all-down gives 0."""
    delta = close - _shift(close, groups)
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = _ewm_mean(gain.where(delta.notna()), groups, alpha=1 / n)
    avg_loss = _ewm_mean(loss.where(delta.notna()), groups, alpha=1 / n)
    return 100 - 100 / (1 + avg_gain / avg_loss)


def atr(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    n: int = 14,
    groups: pd.Series | None = None,
) -> pd.Series:
    """Wilder ATR in price units; the first bar's true range is high - low."""
    prev_close = _shift(close, groups)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(
        axis=1
    )
    return _ewm_mean(tr, groups, alpha=1 / n)
