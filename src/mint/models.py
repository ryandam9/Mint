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
