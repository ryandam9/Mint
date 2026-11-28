"""Synthetic NSE market for end-to-end tests (generated, not committed as CSVs).

24 symbols in 4 industries (>= 20 so the history backstop never mistakes a single
mismatch for a market-wide one); every ``PREV_CLOSE`` equals the previous close exactly,
so no corporate actions are inferred. Files are produced in the real archive formats.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from mint.calendar import Calendar
from mint.history import backfill
from mint.nse import NseUnavailable
from mint.runs import write_backfill_snapshot

IST = ZoneInfo("Asia/Kolkata")
INDUSTRIES = {
    "Information Technology": ["ALPHA", "BRAVO", "CHARLIE", "DELTA", "ECHO", "FOXTROT"],
    "Power": ["GOLF", "HOTEL", "INDIA", "JULIET", "KILO", "LIMA"],
    "Financial Services": ["MIKE", "NOVEMBER", "OSCAR", "PAPA", "QUEBEC", "ROMEO"],
    "Healthcare": ["SIERRA", "TANGO", "UNIFORM", "VICTOR", "WHISKEY", "XRAY"],
}
SYMBOLS = [s for group in INDUSTRIES.values() for s in group]
BHAV_HEADER = (
    "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, "
    "CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER"
)
INDEX_HEADER = (
    "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,"
    "Closing Index Value,Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield"
)


def weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


class Market:
    """Deterministic random-walk prices for ``SYMBOLS`` over ``sessions``."""

    def __init__(self, sessions: list[date], seed: int = 7) -> None:
        rng = np.random.default_rng(seed)
        self.sessions = sorted(sessions)
        n = len(self.sessions)
        self.rows: dict[date, list[str]] = {d: [] for d in self.sessions}
        for k, sym in enumerate(SYMBOLS):
            drift = (k % 6 - 2) * 0.002
            rets = rng.normal(drift, 0.015, n)
            closes = np.round(200.0 * (1 + k / 10) * np.cumprod(1 + rets), 2)
            prev = round(float(closes[0]) / (1 + rets[0]), 2)
            for i, d in enumerate(self.sessions):
                c = float(closes[i])
                o = round(prev * (1 + rng.normal(0, 0.004)), 2)
                hi = round(max(o, c) * 1.008, 2)
                lo = round(min(o, c) * 0.992, 2)
                vol = int(rng.integers(500_000, 1_500_000))
                dp = round(float(rng.uniform(30, 70)), 2)
                avg = round((hi + lo + c) / 3, 2)
                self.rows[d].append(
                    f"{sym}, EQ, {d:%d-%b-%Y}, {prev:.2f}, {o:.2f}, {hi:.2f}, {lo:.2f}, "
                    f"{c:.2f}, {c:.2f}, {avg:.2f}, {vol}, {vol * avg / 1e5:.2f}, "
                    f"{vol // 100}, {int(vol * dp / 100)}, {dp:.2f}"
                )
                prev = c
        nifty = np.round(24000 * np.cumprod(1 + rng.normal(0.0005, 0.008, n)), 2)
        self.nifty = dict(zip(self.sessions, (float(x) for x in nifty), strict=True))

    def bhavcopy(self, d: date) -> bytes:
        return ("\n".join([BHAV_HEADER, *self.rows[d]]) + "\n").encode()

    def index_close(self, d: date) -> bytes:
        i = self.sessions.index(d)
        c = self.nifty[d]
        p = self.nifty[self.sessions[i - 1]] if i else c
        chg = (c / p - 1) * 100
        lines = [
            INDEX_HEADER,
            f"Nifty 50,{d:%d-%m-%Y},{p:.2f},{c * 1.01:.2f},{c * 0.99:.2f},{c:.2f},"
            f"{c - p:.2f},{chg:.2f},1,1,20,3,1.3",
            f"Nifty Bank,{d:%d-%m-%Y},5000,5100,4900,5050,10,0.2,1,1,15,2,1.0",
        ]
        return ("\n".join(lines) + "\n").encode()

    def industry_list(self) -> bytes:
        lines = ["Company Name,Industry,Symbol,Series,ISIN Code"]
        for ind, syms in INDUSTRIES.items():
            lines += [f"{s} Ltd.,{ind},{s},EQ,INE000000000" for s in syms]
        return ("\n".join(lines) + "\n").encode()


@dataclass
class FakeArchive:
    """NseArchive stand-in over a ``Market``. Days outside the market 404."""

    market: Market
    missing_bhav: set[date] = field(default_factory=set)
    missing_index: set[date] = field(default_factory=set)
    index_error: bool = False
    industry_error: bool = False
    surveillance_bytes: bytes | None = None
    surveillance_by_date: dict[date, bytes] = field(default_factory=dict)
    calls: list[tuple[str, date | None]] = field(default_factory=list)

    def bhavcopy(self, d: date) -> bytes | None:
        self.calls.append(("bhavcopy", d))
        if d in self.missing_bhav or d not in self.market.rows:
            return None
        return self.market.bhavcopy(d)

    def index_close(self, d: date) -> bytes | None:
        self.calls.append(("index_close", d))
        if self.index_error:
            raise NseUnavailable("index host down")
        if d in self.missing_index or d not in self.market.rows:
            return None
        return self.market.index_close(d)

    def industry_list(self) -> bytes | None:
        self.calls.append(("industry_list", None))
        if self.industry_error:
            raise NseUnavailable("industry host down")
        return self.market.industry_list()

    def surveillance(self, d: date) -> bytes | None:
        self.calls.append(("surveillance", d))
        return self.surveillance_by_date.get(d, self.surveillance_bytes)


class Clock:
    """Fake IST clock; ``sleep`` advances it."""

    def __init__(self, start: datetime) -> None:
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += timedelta(seconds=s)


def at_ist(d: date, hh: int = 19, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST)


def bootstrap(store, market: Market, end: date, days: int, calendar: Calendar) -> str:
    """Backfill ``days`` sessions ending at ``end`` and publish them as the first snapshot."""
    arch = FakeArchive(market)
    h, adj, ih = backfill(arch, end, days, calendar)
    return write_backfill_snapshot(store, end, h, adj, ih)
