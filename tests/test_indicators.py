import numpy as np
import pandas as pd

from mint.indicators import atr, ema, rsi


def test_ema_constant_series():
    s = pd.Series([100.0] * 50)
    assert np.allclose(ema(s, 20), 100.0)


def test_rsi_all_up_is_100_all_down_is_0():
    up = pd.Series(np.arange(1.0, 60.0))
    down = pd.Series(np.arange(60.0, 1.0, -1.0))
    assert rsi(up).iloc[20:].eq(100.0).all()
    assert rsi(down).iloc[20:].eq(0.0).all()


def test_atr_known_values():
    # bar1: H10 L8 C9            -> TR = 10-8 = 2 (no previous close)
    # bar2: H12 L9 C8, prevC 9   -> TR = max(3, |12-9|=3, |9-9|=0) = 3
    # bar3: H11 L7 C10, prevC 8  -> TR = max(4, |11-8|=3, |7-8|=1) = 4
    high = pd.Series([10.0, 12.0, 11.0])
    low = pd.Series([8.0, 9.0, 7.0])
    close = pd.Series([9.0, 8.0, 10.0])
    # Wilder n=2 (alpha 0.5, seeded by first TR): 2, 2.5, 3.25
    assert np.allclose(atr(high, low, close, n=2), [2.0, 2.5, 3.25])


def test_grouped_matches_per_symbol():
    rng = np.random.default_rng(1)
    parts = []
    for name in ("A", "B"):
        c = 100 + np.cumsum(rng.normal(0, 2, 60))
        parts.append(pd.DataFrame({"s": name, "c": c, "h": c + 1.5, "l": c - 1.2}))
    df = pd.concat(parts).sort_index(kind="stable").reset_index(drop=True)  # interleaved
    df = pd.concat([df[df.s == "A"], df[df.s == "B"]]).reset_index(drop=True)
    for fn, args in (
        (ema, lambda d: (d.c, 20)),
        (rsi, lambda d: (d.c, 14)),
        (atr, lambda d: (d.h, d.l, d.c, 14)),
    ):
        got = fn(*args(df), groups=df.s)
        for name in ("A", "B"):
            d = df[df.s == name]
            assert np.allclose(got[d.index], fn(*args(d)), equal_nan=True)
