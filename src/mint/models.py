"""Shared frozen dataclasses for owner inputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Literal


@dataclass(frozen=True)
class Lot:
    symbol: str
    buy_date: date
    buy_price: float
    quantity: int
    stop_loss: float | None
    notes: str
    # Raw values as typed by the owner (before split adjustment); None means unadjusted.
    raw_price: float | None = field(default=None, compare=False)
    raw_quantity: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    avg_price: float
    first_buy_date: date
    stop_loss: float | None
    notes: str
    # (buy_date, raw buy price) -> summed raw quantity; unchanged by split adjustment.
    lot_identities: dict[tuple[date, float], int] = field(hash=False)
    latest_buy_date: date


@dataclass(frozen=True)
class InputIssue:
    file: str
    line: int
    message: str


@dataclass(frozen=True)
class Signal:
    name: str
    strength: Literal["exit", "strong", "warning", "partial"]
    reason: str


@dataclass(frozen=True)
class HoldingVerdict:
    symbol: str
    verdict: Literal["EXIT", "WATCH", "BOOK PARTIAL", "HOLD", "NO DATA", "CHECK"]
    signals: list[Signal]
    close: float | None
    pnl_pct: float | None
    stop: float | None
    quantity: int
    avg_price: float
    previous_verdict: str | None


@dataclass(frozen=True)
class BuyIdea:
    symbol: str
    score: float
    close: float
    entry_low: float
    entry_high: float
    stop: float
    target: float
    reasons: list[str]
    industry: str


@dataclass(frozen=True)
class UnusualActivity:
    symbol: str
    volume_multiple: float
    deliv_pct: float
    pct_change: float
    industry: str


@dataclass(frozen=True)
class MarketOverview:
    as_of: date
    nifty_close: float | None
    nifty_pct: float | None
    advances: int
    declines: int
    strong_industries: list[str]
    weak_industries: list[str]


@dataclass(frozen=True)
class DailyResult:
    as_of: date
    market: MarketOverview
    holdings: list[HoldingVerdict]
    buy_ideas: list[BuyIdea]
    top_setups: list[BuyIdea]
    unusual: list[UnusualActivity]
    warnings: list[str]
    input_issues: list[InputIssue]
    history_start: date | None = None  # first session in the price history
