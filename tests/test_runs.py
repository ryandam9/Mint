import json
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from mint.calendar import Calendar
from mint.history import Adjustment, empty_history, empty_index_history
from mint.runs import (
    CALENDAR_KEY,
    CURRENT_KEY,
    EmailRecord,
    Pointer,
    Snapshot,
    acquire_lock,
    base_session,
    base_snapshot,
    force_unlock,
    load_snapshot,
    prune_snapshots,
    publish_pointer,
    read_email_record,
    read_pointer,
    release_lock,
    should_send,
    snapshot_prefix,
    start_watchdog,
    write_backfill_snapshot,
    write_calendar,
    write_email_record,
    write_snapshot,
)
from mint.state import HoldingState, StopState
from mint.store import LocalStore

IST = ZoneInfo("Asia/Kolkata")
D1, D2, D3 = date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)


def test_lock_is_exclusive_and_released(tmp_path):
    s = LocalStore(tmp_path)
    assert acquire_lock(s, D3, "r1") is True
    assert json.loads(s.read_bytes("runs/2026-11-27/lock.json"))["run_id"] == "r1"
    assert acquire_lock(s, D3, "r2") is False
    assert acquire_lock(s, D2, "r2") is True  # date-scoped
    release_lock(s, D3)
    assert acquire_lock(s, D3, "r3") is True


def test_force_unlock(tmp_path):
    s = LocalStore(tmp_path)
    assert force_unlock(s, D3) is False
    acquire_lock(s, D3, "stale")
    assert force_unlock(s, D3) is True
    assert s.read_bytes("runs/2026-11-27/lock.json") is None


def test_pointer_roundtrip_and_conditional_publish(tmp_path):
    s = LocalStore(tmp_path)
    assert read_pointer(s) == (None, None)
    p1 = Pointer(D2, "snapshots/2026-11-26/backfill/", None, None)
    assert publish_pointer(s, p1, None) is True
    got, etag = read_pointer(s)
    assert got == p1 and etag
    assert json.loads(s.read_bytes(CURRENT_KEY)) == {
        "date": "2026-11-26",
        "prefix": "snapshots/2026-11-26/backfill/",
        "previous_date": None,
        "previous_prefix": None,
    }
    p2 = Pointer(D3, "snapshots/2026-11-27/r1/", D2, p1.prefix)
    assert publish_pointer(s, p2, None) is False  # someone else created it first
    assert publish_pointer(s, p2, etag) is True
    assert publish_pointer(s, p2, etag) is False  # concurrent update: etag moved on
    assert read_pointer(s)[0] == p2


def test_base_snapshot_rules():
    p = Pointer(D2, "snap/d2/", D1, "snap/d1/")
    assert base_snapshot(p, D3) == "snap/d2/"
    assert base_session(p, D3) == (D2, "snap/d2/")
    # rerun of the pointer's own date compares with the previous session, not the first run
    assert base_snapshot(p, D2) == "snap/d1/"
    assert base_session(p, D2) == (D1, "snap/d1/")
    with pytest.raises(ValueError, match="newer"):
        base_snapshot(p, D1)
    assert base_snapshot(None, D3) is None
    # a backfill ending on the run date has no previous: build on it (it already holds as_of)
    bf = Pointer(D3, "snap/d3/backfill/", None, None)
    assert base_session(bf, D3) == (D3, "snap/d3/backfill/")


def test_snapshot_roundtrip(tmp_path):
    s = LocalStore(tmp_path)
    prefix = snapshot_prefix(D3, "run1")
    assert prefix == "snapshots/2026-11-27/run1/"
    h = empty_history()
    ih = empty_index_history()
    adj = [Adjustment("AAA", D2, 0.5, "share_count")]
    st = HoldingState(D3, {"AAA": "HOLD"}, {"AAA": StopState(90.0, D1, {(D1, 100.0): 5}, D3)})
    write_snapshot(s, prefix, Snapshot(h, adj, ih, st))
    for f in ("history.parquet", "adjustments.parquet", "index_history.parquet"):
        assert s.read_bytes(prefix + f) is not None
    back = load_snapshot(s, prefix)
    assert back.adjustments == adj
    assert back.holding_state == st
    assert back.history.empty and back.index_history.empty


def test_snapshot_without_state_loads_none(tmp_path):
    s = LocalStore(tmp_path)
    write_snapshot(s, "p/", Snapshot(empty_history(), [], empty_index_history(), None))
    assert load_snapshot(s, "p/").holding_state is None


def test_backfill_snapshot_goes_through_runs(tmp_path):
    s = LocalStore(tmp_path)
    h = pd.DataFrame({"date": [pd.Timestamp(D3)]})
    prefix = write_backfill_snapshot(s, D3, h, [], empty_index_history())
    assert prefix == "snapshots/2026-11-27/backfill/"
    assert read_pointer(s)[0] == Pointer(D3, prefix, None, None)
    # rerunning backfill replaces the pointer (bootstrap)
    write_backfill_snapshot(s, D3, h, [], empty_index_history())
    assert read_pointer(s)[0] == Pointer(D3, prefix, None, None)


def test_calendar_written(tmp_path):
    s = LocalStore(tmp_path)
    cal = Calendar(frozenset({date(2026, 12, 25)}), frozenset({date(2026, 11, 8)}))
    write_calendar(s, cal)
    assert s.read_bytes(CALENDAR_KEY).decode() == cal.to_json()


def test_email_record_roundtrip_and_shape(tmp_path):
    s = LocalStore(tmp_path)
    assert read_email_record(s, D3) is None
    at = datetime(2026, 11, 27, 19, 5, tzinfo=IST)
    write_email_record(s, D3, EmailRecord("sending", None, at))
    raw = json.loads(s.read_bytes("runs/2026-11-27/email.json"))
    assert raw == {"status": "sending", "message_id": None, "at": at.isoformat()}
    write_email_record(s, D3, EmailRecord("accepted", "m-1", at))
    assert read_email_record(s, D3) == EmailRecord("accepted", "m-1", at)


def test_should_send():
    at = datetime(2026, 11, 27, 19, 5, tzinfo=IST)
    assert should_send(None, False) is True
    assert should_send(EmailRecord("sending", None, at), False) is True  # ambiguous -> resend
    assert should_send(EmailRecord("accepted", "m", at), False) is False
    assert should_send(EmailRecord("accepted", "m", at), True) is True


def test_watchdog_fires_exit():
    fired = threading.Event()
    codes = []

    def fake_exit(code):
        codes.append(code)
        fired.set()

    now = datetime.now(IST)
    t = start_watchdog(now + timedelta(milliseconds=50), lambda: now, exit_fn=fake_exit)
    assert t.daemon
    assert fired.wait(2)
    assert codes == [1]


def test_watchdog_cancel():
    codes = []
    now = datetime.now(IST)
    t = start_watchdog(now + timedelta(milliseconds=100), lambda: now, exit_fn=codes.append)
    t.cancel()
    t.join(1)
    assert codes == []


# --- snapshot pruning and missing snapshots --------------------------------------------------


def _snap_dates(n):
    return [date(2026, 10, 1) + timedelta(days=i) for i in range(n)]


def _write_snaps(s, dates, run_ids=("r1",)):
    prefixes = []
    for d in dates:
        for rid in run_ids:
            p = snapshot_prefix(d, rid)
            write_snapshot(s, p, Snapshot(empty_history(), [], empty_index_history(), None))
            prefixes.append(p)
    return prefixes


def _kept_prefixes(s):
    return sorted({k.rsplit("/", 1)[0] + "/" for k in s.list_keys("snapshots/")})


def test_prune_keeps_newest_ten_dates_current_and_previous(tmp_path):
    s = LocalStore(tmp_path)
    dates = _snap_dates(15)
    _write_snaps(s, dates, run_ids=("r1", "r2"))
    cur = snapshot_prefix(dates[-1], "r2")
    prev = snapshot_prefix(dates[-2], "r1")
    deleted = prune_snapshots(s, Pointer(dates[-1], cur, dates[-2], prev), keep_dates=10)
    kept = _kept_prefixes(s)
    assert {p.split("/")[1] for p in kept} == {d.isoformat() for d in dates[-10:]}
    assert len(kept) == 20  # both runs of each kept date survive
    assert deleted == 5 * 2 * 3  # 5 dates x 2 runs x 3 parquet files


def test_prune_never_deletes_current_or_previous_even_if_old(tmp_path):
    """A backfill far older than the 10 newest dates (or a clock jump) is still kept."""
    s = LocalStore(tmp_path)
    old = date(2026, 1, 5)
    old_prefix = _write_snaps(s, [old], run_ids=("backfill",))[0]
    _write_snaps(s, _snap_dates(12))
    cur = snapshot_prefix(_snap_dates(12)[-1], "r1")
    prune_snapshots(s, Pointer(_snap_dates(12)[-1], cur, old, old_prefix), keep_dates=10)
    kept = _kept_prefixes(s)
    assert old_prefix in kept and cur in kept
    assert len(kept) == 11


def test_prune_with_few_snapshots_deletes_nothing(tmp_path):
    s = LocalStore(tmp_path)
    ps = _write_snaps(s, _snap_dates(3))
    assert prune_snapshots(s, Pointer(_snap_dates(3)[-1], ps[-1], None, None)) == 0
    assert len(_kept_prefixes(s)) == 3


def test_prune_ignores_unexpected_keys(tmp_path):
    s = LocalStore(tmp_path)
    ps = _write_snaps(s, _snap_dates(12))
    s.write_bytes("snapshots/README", b"x")
    s.write_bytes("snapshots/not-a-date/r/x", b"x")
    prune_snapshots(s, Pointer(_snap_dates(12)[-1], ps[-1], None, None), keep_dates=10)
    assert s.read_bytes("snapshots/README") == b"x"
    assert s.read_bytes("snapshots/not-a-date/r/x") == b"x"


def test_load_snapshot_missing_history_raises(tmp_path):
    s = LocalStore(tmp_path)
    with pytest.raises(FileNotFoundError, match="snapshot missing: snapshots/2026-11-27/r1/"):
        load_snapshot(s, "snapshots/2026-11-27/r1/")
