"""Shared frozen dataclasses for owner inputs."""

from __future__ import annotations

from dataclasses import dataclass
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


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    avg_price: float
    first_buy_date: date
    stop_loss: float | None
    notes: str
    lots_key: frozenset[tuple[date, float, int]]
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
