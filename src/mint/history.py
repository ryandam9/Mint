"""Adjusted daily price history, split/bonus detection, index history and backfill."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

import pandas as pd

from mint.calendar import Calendar
from mint.nse import NseArchive, NseUnavailable, parse_bhavcopy, parse_index_close
from mint.store import Store

log = logging.getLogger(__name__)

HISTORY_FILE = "history.parquet"
ADJUSTMENTS_FILE = "adjustments.parquet"
INDEX_HISTORY_FILE = "index_history.parquet"
CURRENT_KEY = "current.json"
KEEP_SERIES = ("EQ", "BE")
NIFTY_NAME = "Nifty 50"
SHARE_COUNT_FACTORS = (1 / 2, 1 / 5, 1 / 10, 2 / 5, 1 / 3, 2 / 3, 1 / 4, 4 / 5, 2, 5, 10)
SHARE_COUNT_TOL = 0.01
PRICE_COLS = ["open", "high", "low", "close", "prev_close"]
QTY_COLS = ["volume", "deliv_qty"]
HISTORY_COLUMNS = [
    "symbol", "series", "date", "prev_close", "open", "high", "low", "close", "volume",
    "turnover_lacs", "trades", "deliv_qty", "deliv_pct",
]  # fmt: skip


@dataclass
class Adjustment:
    symbol: str
    ex_date: date
    factor: float
    kind: Literal["share_count", "other"]


@dataclass
class DataIssue:
    symbol: str
    day: date
    message: str


def empty_history() -> pd.DataFrame:
    df = pd.DataFrame({c: pd.Series(dtype="object") for c in HISTORY_COLUMNS})
    for c in HISTORY_COLUMNS[3:]:
        df[c] = df[c].astype("float64")
    df["date"] = pd.Series(dtype="datetime64[ns]")
    return df


def empty_index_history() -> pd.DataFrame:
    return pd.DataFrame(
        {"date": pd.Series(dtype="datetime64[ns]"), "close": pd.Series(dtype="float64")}
    )


# --- classification -------------------------------------------------------------------------


def classify_factor(factor: float) -> Literal["share_count", "other"]:
    for f in SHARE_COUNT_FACTORS:
        if abs(factor / f - 1) <= SHARE_COUNT_TOL:
            return "share_count"
    return "other"


def merge_adjustments(existing: list[Adjustment], new: list[Adjustment]) -> list[Adjustment]:
    """Append ``new`` to ``existing``, deduplicating on ``(symbol, ex_date)`` (first wins)."""
    seen = {(a.symbol, a.ex_date) for a in existing}
    out = list(existing)
    for a in new:
        if (a.symbol, a.ex_date) not in seen:
            seen.add((a.symbol, a.ex_date))
            out.append(a)
    return out


def gap_symbols_for(history: pd.DataFrame, day: date, unfetchable: list[date]) -> set[str]:
    """Symbols whose last stored date and ``day`` strictly enclose an unfetchable session.

    A symbol that merely didn't trade on some sessions is not a gap: only sessions the
    archive could not supply count.
    """
    gaps = [g for g in unfetchable if g < day]
    if not gaps or history.empty:
        return set()
    prior = history[history["date"] < pd.Timestamp(day)]
    last = prior.groupby("symbol")["date"].max()
    out = set()
    for sym, last_d in last.items():
        if any(last_d.date() < g < day for g in gaps):
            out.add(sym)
    return out


def _fetch_day(archive: NseArchive, s: date) -> pd.DataFrame | None:
    """Parsed bhavcopy for session ``s``, or None if unavailable.

    On unlisted holidays the archive serves the previous session's file again (its rows carry
    the earlier date); that is not a session, so it is skipped without being a gap.
    """
    try:
        raw = archive.bhavcopy(s)
    except NseUnavailable as e:
        log.warning("bhavcopy %s unavailable: %s", s, e)
        return None
    if raw is None:
        log.warning("bhavcopy %s not available", s)
        return None
    return parse_bhavcopy(raw)


def _is_stale(df: pd.DataFrame, s: date) -> bool:
    return df.empty or df["date"].max().date() != s


# --- appending ------------------------------------------------------------------------------


def append_day(
    history: pd.DataFrame,
    day: pd.DataFrame,
    keep_days: int,
    gap_symbols: set[str],
    min_factor_dev: float = 0.02,
) -> tuple[pd.DataFrame, list[Adjustment], list[DataIssue]]:
    """Append one session's bhavcopy rows, adjusting stored history for corporate actions."""
    day = day[day["series"].isin(KEEP_SERIES)]
    adjustments: list[Adjustment] = []
    issues: list[DataIssue] = []
    if day.empty:
        return history, adjustments, issues
    d_ts = pd.Timestamp(day["date"].iloc[0]).normalize()
    d = d_ts.date()

    # Replacing the day makes re-appends idempotent: comparison is vs. rows strictly before D.
    history = history[history["date"] != d_ts].copy()
    prior = history.sort_values("date").groupby("symbol").tail(1).set_index("symbol")["close"]

    factors: dict[str, float] = {}
    for sym, prev_close in zip(day["symbol"], day["prev_close"], strict=True):
        last = prior.get(sym)
        if last is None or pd.isna(last) or pd.isna(prev_close) or last <= 0 or prev_close <= 0:
            continue
        factor = float(prev_close) / float(last)
        if abs(factor - 1) <= min_factor_dev:
            continue
        if sym in gap_symbols:
            issues.append(DataIssue(sym, d, "price discontinuity across missing session"))
            continue
        factors[sym] = factor
        adjustments.append(Adjustment(sym, d, factor, classify_factor(factor)))

    if factors:
        mask = history["symbol"].isin(factors)
        f = history.loc[mask, "symbol"].map(factors)
        for c in PRICE_COLS:
            history.loc[mask, c] = history.loc[mask, c] * f
        for c in QTY_COLS:
            history.loc[mask, c] = history.loc[mask, c] / f

    new_rows = day[HISTORY_COLUMNS].copy()
    new_rows["date"] = d_ts
    new_rows[HISTORY_COLUMNS[3:]] = new_rows[HISTORY_COLUMNS[3:]].astype("float64")
    history = new_rows if history.empty else pd.concat([history, new_rows], ignore_index=True)
    history = history.sort_values(["symbol", "date"], kind="stable").reset_index(drop=True)
    keep = sorted(history["date"].unique())[-keep_days:]
    history = history[history["date"].isin(keep)].reset_index(drop=True)
    return history, adjustments, issues


def fill_gaps(
    history: pd.DataFrame,
    archive: NseArchive,
    calendar: Calendar,
    upto: date,
    keep_days: int,
) -> tuple[pd.DataFrame, list[Adjustment], list[DataIssue], list[date]]:
    """Fetch sessions after the last stored date through ``upto`` (inclusive), oldest first.

    Returns the unfetchable sessions (404 or archive unavailable) as the last item.
    """
    adjustments: list[Adjustment] = []
    issues: list[DataIssue] = []
    gaps: list[date] = []
    if history.empty:
        return history, adjustments, issues, gaps
    last = history["date"].max().date()
    for s in calendar.sessions_between(last + timedelta(days=1), upto):
        df = _fetch_day(archive, s)
        if df is None:
            gaps.append(s)
            continue
        if _is_stale(df, s):
            log.warning("bhavcopy %s repeats an earlier session; treated as holiday", s)
            continue
        history, adj, iss = append_day(history, df, keep_days, gap_symbols_for(history, s, gaps))
        adjustments = merge_adjustments(adjustments, adj)
        issues += iss
    return history, adjustments, issues, gaps


# --- index history --------------------------------------------------------------------------


def append_index_day(index_history: pd.DataFrame, raw: bytes, keep_days: int) -> pd.DataFrame:
    df = parse_index_close(raw)
    df = df[df["index_name"] == NIFTY_NAME][["date", "close"]]
    if df.empty:
        return index_history
    out = pd.concat([index_history[~index_history["date"].isin(df["date"])], df])
    return out.sort_values("date").tail(keep_days).reset_index(drop=True)


def nifty_return(
    index_history: pd.DataFrame,
    as_of: date,
    sessions: int = 21,
    calendar: Calendar | None = None,
) -> float | None:
    """Return of Nifty 50 over ``sessions`` sessions to ``as_of``; None if stale or too short."""
    ih = index_history[index_history["date"] <= pd.Timestamp(as_of)].sort_values("date")
    if len(ih) < sessions + 1:
        return None
    last_d = ih["date"].iloc[-1].date()
    if calendar is not None:
        age = len(calendar.sessions_between(last_d + timedelta(days=1), as_of))
    else:
        age = int(pd.bdate_range(last_d + timedelta(days=1), as_of).size)
    if age > 2:
        return None
    start, end = float(ih["close"].iloc[-1 - sessions]), float(ih["close"].iloc[-1])
    if start <= 0:
        return None
    return end / start - 1


# --- persistence ----------------------------------------------------------------------------


def _to_parquet(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False, compression="zstd")
    return buf.getvalue()


def _from_parquet(data: bytes) -> pd.DataFrame:
    return pd.read_parquet(io.BytesIO(data))


def load_history(store: Store, prefix: str) -> pd.DataFrame:
    data = store.read_bytes(prefix + HISTORY_FILE)
    return empty_history() if data is None else _from_parquet(data)


def save_history(store: Store, prefix: str, df: pd.DataFrame) -> None:
    store.write_bytes(prefix + HISTORY_FILE, _to_parquet(df))


def load_index_history(store: Store, prefix: str) -> pd.DataFrame:
    data = store.read_bytes(prefix + INDEX_HISTORY_FILE)
    return empty_index_history() if data is None else _from_parquet(data)


def save_index_history(store: Store, prefix: str, df: pd.DataFrame) -> None:
    store.write_bytes(prefix + INDEX_HISTORY_FILE, _to_parquet(df))


def load_adjustments(store: Store, prefix: str) -> list[Adjustment]:
    data = store.read_bytes(prefix + ADJUSTMENTS_FILE)
    if data is None:
        return []
    df = _from_parquet(data)
    return [
        Adjustment(r.symbol, r.ex_date, float(r.factor), r.kind) for r in df.itertuples(index=False)
    ]


def save_adjustments(store: Store, prefix: str, adjustments: list[Adjustment]) -> None:
    df = pd.DataFrame(
        {
            "symbol": pd.Series([a.symbol for a in adjustments], dtype="object"),
            "ex_date": pd.Series([a.ex_date for a in adjustments], dtype="object"),
            "factor": pd.Series([a.factor for a in adjustments], dtype="float64"),
            "kind": pd.Series([a.kind for a in adjustments], dtype="object"),
        }
    )
    store.write_bytes(prefix + ADJUSTMENTS_FILE, _to_parquet(df))


# --- backfill -------------------------------------------------------------------------------


def backfill(
    archive: NseArchive, end: date, trading_days: int, calendar: Calendar
) -> tuple[pd.DataFrame, list[Adjustment], pd.DataFrame]:
    """Build history for the last ``trading_days`` sessions ending at ``end``.

    Walks sessions backwards from ``end``, skips archive 404s (logged), then appends
    oldest to newest through ``append_day`` so splits/bonuses are adjusted consistently.
    """
    sessions: list[date] = []
    cur = end
    if not calendar.is_session(cur):
        cur = calendar.previous_session(cur)
    while len(sessions) < trading_days:
        sessions.append(cur)
        cur = calendar.previous_session(cur)
    sessions.reverse()

    history = empty_history()
    index_history = empty_index_history()
    adjustments: list[Adjustment] = []
    gaps: list[date] = []
    for s in sessions:
        df = _fetch_day(archive, s)
        if df is None:
            gaps.append(s)
            continue
        if _is_stale(df, s):
            log.warning("bhavcopy %s repeats an earlier session; treated as holiday", s)
            continue
        history, adj, iss = append_day(history, df, trading_days, gap_symbols_for(history, s, gaps))
        adjustments = merge_adjustments(adjustments, adj)
        for i in iss:
            log.warning("%s %s: %s", i.symbol, i.day, i.message)
        try:
            idx_raw = archive.index_close(s)
        except NseUnavailable as e:
            log.warning("index %s unavailable: %s", s, e)
            idx_raw = None
        if idx_raw is not None:
            index_history = append_index_day(index_history, idx_raw, trading_days)
    return history, adjustments, index_history


def write_backfill_snapshot(
    store: Store,
    end: date,
    history: pd.DataFrame,
    adjustments: list[Adjustment],
    index_history: pd.DataFrame,
) -> str:
    """Write the first snapshot (run id ``backfill``) and point ``current.json`` at it."""
    prefix = f"snapshots/{end.isoformat()}/backfill/"
    save_history(store, prefix, history)
    save_adjustments(store, prefix, adjustments)
    save_index_history(store, prefix, index_history)
    pointer = {
        "date": end.isoformat(),
        "prefix": prefix,
        "previous_date": None,
        "previous_prefix": None,
    }
    store.write_bytes(CURRENT_KEY, json.dumps(pointer).encode(), "application/json")
    return prefix
