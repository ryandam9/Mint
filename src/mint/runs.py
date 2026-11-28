"""Run safety (spec §9.1): date lock, dated snapshots behind a conditional pointer,
email delivery record, calendar for the missed-report check, and the watchdog.

Store layout::

    runs/{date}/lock.json        {"run_id", "at"}                 (conditional create)
    runs/{date}/email.json       {"status", "message_id", "at"}   (read by check_delivery Lambda)
    snapshots/{date}/{run_id}/   history.parquet, adjustments.parquet,
                                 index_history.parquet, holding_state.json
    current.json                 {"date", "prefix", "previous_date", "previous_prefix"}
                                 (previous_* is the snapshot the run built on; right after a
                                 backfill-only bootstrap for the same date, previous_date may
                                 equal date, with previous_prefix the backfill snapshot)
    ref/calendar.json            Calendar.to_json()

Old snapshots are pruned by the run itself (``prune_snapshots``) after a successful pointer
switch — never by an S3 lifecycle rule, which could delete the snapshot ``current.json``
points at after a pause of more than its expiry.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

import pandas as pd

from mint.calendar import Calendar
from mint.history import (
    HISTORY_FILE,
    Adjustment,
    load_adjustments,
    load_history,
    load_index_history,
    save_adjustments,
    save_history,
    save_index_history,
)
from mint.state import HoldingState
from mint.store import Store

log = logging.getLogger(__name__)

CURRENT_KEY = "current.json"
CALENDAR_KEY = "ref/calendar.json"
HOLDING_STATE_FILE = "holding_state.json"
BACKFILL_RUN_ID = "backfill"
JSON = "application/json"
SNAPSHOTS_ROOT = "snapshots/"
KEEP_SNAPSHOT_DATES = 10


def lock_key(as_of: date) -> str:
    return f"runs/{as_of.isoformat()}/lock.json"


def email_key(as_of: date) -> str:
    return f"runs/{as_of.isoformat()}/email.json"


def snapshot_prefix(as_of: date, run_id: str) -> str:
    return f"snapshots/{as_of.isoformat()}/{run_id}/"


def new_run_id(now: datetime) -> str:
    return f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"


# --- lock -----------------------------------------------------------------------------------


def acquire_lock(store: Store, as_of: date, run_id: str, now: datetime | None = None) -> bool:
    """Conditionally create the date lock; False when another run holds it."""
    at = (now or datetime.now().astimezone()).isoformat()
    body = json.dumps({"run_id": run_id, "at": at}).encode()
    return store.create_if_absent(lock_key(as_of), body, JSON)


def read_lock(store: Store, as_of: date) -> dict | None:
    """The lock holder's ``{"run_id", "at"}``, or None (unreadable content counts as {})."""
    data = store.read_bytes(lock_key(as_of))
    if data is None:
        return None
    try:
        raw = json.loads(data)
    except ValueError:
        return {}
    return raw if isinstance(raw, dict) else {}


def release_lock(store: Store, as_of: date) -> None:
    store.delete(lock_key(as_of))


def force_unlock(store: Store, as_of: date) -> bool:
    """Delete a stale lock (left by a killed run). True if one existed."""
    existed = store.read_bytes(lock_key(as_of)) is not None
    if existed:
        store.delete(lock_key(as_of))
    return existed


# --- pointer --------------------------------------------------------------------------------


def _d(v: str | None) -> date | None:
    return None if v is None else date.fromisoformat(v)


@dataclass(frozen=True)
class Pointer:
    date: date
    prefix: str
    previous_date: date | None
    previous_prefix: str | None

    def to_json(self) -> str:
        prev = self.previous_date
        return json.dumps(
            {
                "date": self.date.isoformat(),
                "prefix": self.prefix,
                "previous_date": None if prev is None else prev.isoformat(),
                "previous_prefix": self.previous_prefix,
            }
        )

    @classmethod
    def from_json(cls, text: str | bytes) -> Pointer:
        raw = json.loads(text)
        return cls(
            date.fromisoformat(raw["date"]),
            raw["prefix"],
            _d(raw.get("previous_date")),
            raw.get("previous_prefix"),
        )


def read_pointer(store: Store) -> tuple[Pointer | None, str | None]:
    data, etag = store.read_with_etag(CURRENT_KEY)
    if data is None:
        return None, None
    return Pointer.from_json(data), etag


def base_session(pointer: Pointer | None, as_of: date) -> tuple[date, str] | None:
    """(date, prefix) of the snapshot a run for ``as_of`` builds on: the previous completed
    session, never an earlier run of the same date.

    A pointer for ``as_of`` without a previous snapshot is a backfill ending on ``as_of``;
    it already contains ``as_of`` and is the only base there is.
    """
    if pointer is None:
        return None
    if pointer.date < as_of:
        return pointer.date, pointer.prefix
    if pointer.date == as_of:
        if pointer.previous_prefix is not None and pointer.previous_date is not None:
            return pointer.previous_date, pointer.previous_prefix
        return pointer.date, pointer.prefix
    raise ValueError(
        f"current snapshot ({pointer.date}) is newer than the run date {as_of}; "
        "refusing to roll state back"
    )


def diagnostic_base(pointer: Pointer | None, as_of: date) -> tuple[date, str, bool] | None:
    """Base for a read-only diagnostic run: (date, prefix, truncate).

    Unlike ``base_session`` a pointer newer than ``as_of`` is allowed: its previous snapshot
    is used when that is older than ``as_of``; otherwise the current snapshot is used and
    ``truncate`` is True (the caller cuts it back to ``as_of`` and drops holding state).
    """
    if pointer is None:
        return None
    if pointer.date > as_of:
        prev_d, prev_p = pointer.previous_date, pointer.previous_prefix
        if prev_d is not None and prev_p is not None and prev_d < as_of:
            return prev_d, prev_p, False
        return pointer.date, pointer.prefix, True
    base = base_session(pointer, as_of)
    assert base is not None
    return base[0], base[1], False


def base_snapshot(pointer: Pointer | None, as_of: date) -> str | None:
    base = base_session(pointer, as_of)
    return None if base is None else base[1]


def publish_pointer(store: Store, new: Pointer, etag: str | None) -> bool:
    """Switch ``current.json`` only if it is unchanged since read (``etag``)."""
    return store.put_if_match(CURRENT_KEY, new.to_json().encode(), etag, JSON)


def write_calendar(store: Store, calendar: Calendar) -> None:
    store.write_bytes(CALENDAR_KEY, calendar.to_json().encode(), JSON)


# --- snapshot -------------------------------------------------------------------------------


@dataclass
class Snapshot:
    history: pd.DataFrame
    adjustments: list[Adjustment]
    index_history: pd.DataFrame
    holding_state: HoldingState | None


def write_snapshot(store: Store, prefix: str, snap: Snapshot) -> None:
    save_history(store, prefix, snap.history)
    save_adjustments(store, prefix, snap.adjustments)
    save_index_history(store, prefix, snap.index_history)
    if snap.holding_state is not None:
        store.write_bytes(prefix + HOLDING_STATE_FILE, snap.holding_state.to_json().encode(), JSON)


def load_snapshot(store: Store, prefix: str) -> Snapshot:
    """Load a snapshot; a missing ``history.parquet`` raises (never silently empty)."""
    if store.read_bytes(prefix + HISTORY_FILE) is None:
        raise FileNotFoundError(
            f"snapshot missing: {prefix} (history.parquet not found) — restore it from S3 "
            "object versions or rerun `mint backfill`"
        )
    raw = store.read_bytes(prefix + HOLDING_STATE_FILE)
    state = None if raw is None else HoldingState.from_json(raw.decode("utf-8"))
    return Snapshot(
        load_history(store, prefix),
        load_adjustments(store, prefix),
        load_index_history(store, prefix),
        state,
    )


def write_backfill_snapshot(
    store: Store,
    end: date,
    history: pd.DataFrame,
    adjustments: list[Adjustment],
    index_history: pd.DataFrame,
) -> str:
    """Write the bootstrap snapshot (run id ``backfill``) and point ``current.json`` at it."""
    prefix = snapshot_prefix(end, BACKFILL_RUN_ID)
    write_snapshot(store, prefix, Snapshot(history, adjustments, index_history, None))
    _, etag = read_pointer(store)
    if not publish_pointer(store, Pointer(end, prefix, None, None), etag):
        raise RuntimeError("current.json changed during backfill (concurrent update)")
    return prefix


def prune_snapshots(
    store: Store, pointer: Pointer, keep_dates: int = KEEP_SNAPSHOT_DATES
) -> int:
    """Delete snapshots older than the ``keep_dates`` newest snapshot dates; returns the
    number of objects deleted.

    Every run of a kept date survives, and the pointer's current and previous prefixes are
    never deleted whatever their age. Keys that are not ``snapshots/{YYYY-MM-DD}/{run}/…``
    are left alone. Call only after a successful ``publish_pointer``.
    """
    protected = {pointer.prefix, pointer.previous_prefix}
    by_date: dict[date, list[tuple[str, str]]] = {}  # date -> [(key, run prefix)]
    for key in store.list_keys(SNAPSHOTS_ROOT):
        parts = key[len(SNAPSHOTS_ROOT) :].split("/")
        if len(parts) < 3:
            continue
        try:
            d = date.fromisoformat(parts[0])
        except ValueError:
            continue
        by_date.setdefault(d, []).append((key, f"{SNAPSHOTS_ROOT}{parts[0]}/{parts[1]}/"))
    keep = set(sorted(by_date, reverse=True)[:keep_dates])
    deleted = 0
    for d, entries in sorted(by_date.items()):
        if d in keep:
            continue
        for key, run_prefix in entries:
            if run_prefix not in protected:
                store.delete(key)
                deleted += 1
    return deleted


# --- email record ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmailRecord:
    status: Literal["sending", "accepted"]
    message_id: str | None
    at: datetime


def read_email_record(store: Store, as_of: date) -> EmailRecord | None:
    data = store.read_bytes(email_key(as_of))
    if data is None:
        return None
    raw = json.loads(data)
    return EmailRecord(raw["status"], raw.get("message_id"), datetime.fromisoformat(raw["at"]))


def write_email_record(store: Store, as_of: date, rec: EmailRecord) -> None:
    body = {"status": rec.status, "message_id": rec.message_id, "at": rec.at.isoformat()}
    store.write_bytes(email_key(as_of), json.dumps(body).encode(), JSON)


def should_send(record: EmailRecord | None, force: bool) -> bool:
    """Send unless SES already accepted this date's report; an ambiguous ``sending`` record
    (crash or timeout during the call) is resent — a rare duplicate beats a missed report."""
    return force or record is None or record.status != "accepted"


# --- watchdog -------------------------------------------------------------------------------


def start_watchdog(
    deadline: datetime,
    now: Callable[[], datetime],
    exit_fn: Callable[[int], None] = os._exit,
) -> threading.Timer:
    """Daemon timer that hard-kills the process at ``deadline`` (no stage may hang)."""

    def fire() -> None:
        log.error("hard deadline reached (%s): exiting", deadline.isoformat())
        logging.shutdown()
        exit_fn(1)

    delay = max(0.0, (deadline - now()).total_seconds())
    t = threading.Timer(delay, fire)
    t.daemon = True
    t.start()
    return t
