"""End-to-end daily pipeline over a synthetic market (see e2e_market.py)."""

import dataclasses
import json
import shutil
from datetime import date
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import mint.pipeline as pipeline
from e2e_market import Clock, FakeArchive, Market, at_ist, bootstrap, weekdays
from mint.config import default_config
from mint.history import load_history
from mint.pipeline import Deps, RunOptions, run_daily, wait_for_bhavcopy
from mint.runs import (
    EmailRecord,
    Pointer,
    acquire_lock,
    read_email_record,
    read_pointer,
    write_email_record,
)
from mint.screen import SURVEILLANCE_BANNER
from mint.state import HoldingState
from mint.store import LocalStore, S3Store

FIXTURES = Path(__file__).parent / "fixtures" / "e2e"
SESSIONS = weekdays(date(2026, 8, 3), date(2026, 12, 4))
MARKET = Market(SESSIONS)
BOOT = date(2026, 11, 25)  # backfill end (Wed)
D1, D2, D3 = date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)
CFG = default_config()
CAL = CFG.calendar


class Mail:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.fail = fail

    def __call__(self, subject: str, html: str, text: str) -> str:
        if self.fail:
            raise RuntimeError("SES timed out")
        self.sent.append((subject, html, text))
        return f"msg-{len(self.sent)}"


@pytest.fixture(scope="module")
def boot_dir(tmp_path_factory):
    root = tmp_path_factory.mktemp("boot")
    bootstrap(LocalStore(root), MARKET, BOOT, 70, CAL)
    return root


@pytest.fixture
def env(tmp_path, boot_dir):
    root = tmp_path / "store"
    shutil.copytree(boot_dir, root)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    shutil.copy(FIXTURES / "holdings.csv", inputs / "holdings.csv")
    return Env(LocalStore(root), root, FakeArchive(MARKET), inputs, Mail())


@dataclasses.dataclass
class Env:
    store: object
    root: Path
    archive: FakeArchive
    inputs: Path
    mail: Mail

    def deps(self, d: date, clock: Clock | None = None, **over) -> Deps:
        clock = clock or Clock(at_ist(d))
        kw = dict(
            store=self.store,
            archive=self.archive,
            github=None,
            local_inputs=self.inputs,
            email=self.mail,
            now=clock.now,
            sleep=clock.sleep,
            exit_fn=lambda code: None,
        )
        kw.update(over)
        return Deps(**kw)

    def run(self, d: date, cfg=CFG, opts=None, **over) -> int:
        return run_daily(d, self.deps(d, **over), cfg, opts)


@pytest.fixture
def results(monkeypatch):
    """Capture every DailyResult handed to the renderer."""
    got = []
    real = pipeline.render

    def spy(r):
        got.append(r)
        return real(r)

    monkeypatch.setattr(pipeline, "render", spy)
    return got


def _dates(store, prefix):
    return sorted(load_history(store, prefix)["date"].dt.date.unique())


# --- happy path & reruns --------------------------------------------------------------------


def test_e2e_local_run(env, results):
    assert env.run(D1) == 0
    assert len(env.mail.sent) == 1
    subject, html, text = env.mail.sent[0]
    assert subject.startswith("Mint · ")
    report = env.store.read_bytes(f"reports/{D1}.html").decode()
    assert report == html
    assert "ALPHA" in report and "GOLF" in report
    r = results[-1]
    assert {h.symbol for h in r.holdings} == {"ALPHA", "GOLF"}
    alpha = next(h for h in r.holdings if h.symbol == "ALPHA")
    assert alpha.quantity == 50
    assert r.buy_ideas and len(r.buy_ideas) <= CFG.scoring.top_n_ideas
    # run protocol: snapshot, pointer, email record, calendar, lock released
    ptr, _ = read_pointer(env.store)
    assert ptr.date == D1 and ptr.previous_date == BOOT
    assert ptr.previous_prefix == f"snapshots/{BOOT}/backfill/"
    assert _dates(env.store, ptr.prefix)[-1] == D1
    assert env.store.read_bytes(ptr.prefix + "holding_state.json")
    rec = read_email_record(env.store, D1)
    assert rec.status == "accepted" and rec.message_id == "msg-1"
    assert json.loads(env.store.read_bytes("ref/calendar.json")) == json.loads(CAL.to_json())
    assert env.store.read_bytes(f"runs/{D1}/lock.json") is None


def test_rerun_same_day_idempotent(env):
    assert env.run(D1) == 0
    # mark the previous session's state so we can tell where previous_verdict came from
    p1, _ = read_pointer(env.store)
    st = HoldingState.from_json(env.store.read_bytes(p1.prefix + "holding_state.json").decode())
    marked = HoldingState(st.as_of, {s: "PREVSESSION" for s in st.verdicts}, st.stops)
    env.store.write_bytes(p1.prefix + "holding_state.json", marked.to_json().encode())

    assert env.run(D2) == 0
    first, _ = read_pointer(env.store)
    rows_first = len(load_history(env.store, first.prefix))
    st2 = HoldingState.from_json(env.store.read_bytes(first.prefix + "holding_state.json").decode())
    run1 = HoldingState(st2.as_of, {s: "FIRSTRUN" for s in st2.verdicts}, st2.stops)
    env.store.write_bytes(first.prefix + "holding_state.json", run1.to_json().encode())

    assert env.run(D2) == 0
    second, _ = read_pointer(env.store)
    assert second.prefix != first.prefix
    assert (second.previous_date, second.previous_prefix) == (D1, p1.prefix)
    assert len(load_history(env.store, second.prefix)) == rows_first
    assert len(env.mail.sent) == 2  # D1 + first D2; the rerun saw "accepted"
    assert sorted(p.name for p in (env.root / "reports").iterdir()) == [
        f"{D1}.html",
        f"{D2}.html",
    ]
    report = env.store.read_bytes(f"reports/{D2}.html").decode()
    assert "was PREVSESSION" in report and "FIRSTRUN" not in report


def test_next_session_builds_on_previous_run(env):
    assert env.run(D1) == 0
    assert env.run(D2) == 0
    p, _ = read_pointer(env.store)
    assert p.previous_date == D1
    assert _dates(env.store, p.prefix)[-2:] == [D1, D2]


def test_missed_day_is_filled(env):
    assert env.run(D2) == 0  # D1 never ran: fill_gaps fetches it too
    p, _ = read_pointer(env.store)
    assert _dates(env.store, p.prefix)[-3:] == [BOOT, D1, D2]


# --- run safety -----------------------------------------------------------------------------


def test_concurrent_start_second_exits(env):
    assert acquire_lock(env.store, D1, "other-run")
    assert env.run(D1) == 0
    assert env.archive.calls == []
    assert env.mail.sent == []
    assert read_pointer(env.store)[0].date == BOOT
    assert env.store.read_bytes(f"runs/{D1}/lock.json")  # the other run's lock is untouched


class CrashAfterSnapshot:
    """Store wrapper that fails on the first write after the snapshot (the email record)."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def write_bytes(self, key, data, content_type="application/octet-stream"):
        if key.endswith("/email.json"):
            raise OSError("disk full")
        return self._inner.write_bytes(key, data, content_type)


def test_crash_between_writes_keeps_pointer(env):
    before, _ = read_pointer(env.store)
    assert env.run(D1, store=CrashAfterSnapshot(env.store)) == 1
    assert read_pointer(env.store)[0] == before
    assert list((env.root / "snapshots" / str(D1)).iterdir())  # orphan snapshot exists
    assert env.store.read_bytes(f"runs/{D1}/lock.json") is None
    assert env.mail.sent == []
    assert env.run(D1) == 0
    after, _ = read_pointer(env.store)
    assert after.previous_prefix == before.prefix
    assert len(env.mail.sent) == 1


def test_ambiguous_send_resends_once(env):
    write_email_record(env.store, D1, EmailRecord("sending", None, at_ist(D1)))
    assert env.run(D1) == 0
    assert len(env.mail.sent) == 1
    rec = read_email_record(env.store, D1)
    assert rec.status == "accepted" and rec.message_id == "msg-1"
    assert env.run(D1) == 0
    assert len(env.mail.sent) == 1


def test_resend_forces_second_email(env):
    assert env.run(D1) == 0
    assert env.run(D1, opts=RunOptions(resend=True)) == 0
    assert len(env.mail.sent) == 2


def test_ses_failure_records_no_acceptance(env):
    before, _ = read_pointer(env.store)
    assert env.run(D1, email=Mail(fail=True)) == 1
    rec = read_email_record(env.store, D1)
    assert rec.status == "sending" and rec.message_id is None
    assert read_pointer(env.store)[0] == before
    assert env.store.read_bytes(f"runs/{D1}/lock.json") is None


def test_no_email_still_publishes(env):
    assert env.run(D1, email=None) == 0
    assert read_email_record(env.store, D1) is None
    assert read_pointer(env.store)[0].date == D1


def test_out_file_written(env, tmp_path):
    out = tmp_path / "out" / "report.html"
    assert env.run(D1, opts=RunOptions(out=out)) == 0
    assert out.read_text(encoding="utf-8").startswith("<!doctype html>")


def _s3_keys(client, bucket):
    resp = client.list_objects_v2(Bucket=bucket)
    return {o["Key"]: o["ETag"] for o in resp.get("Contents", [])}


@mock_aws
def test_diagnostic_run_is_read_only(tmp_path, boot_dir, results):
    client = boto3.client("s3", region_name="ap-southeast-2")
    client.create_bucket(
        Bucket="mint-diag", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"}
    )
    store = S3Store("mint-diag", client=client)
    bootstrap(store, MARKET, BOOT, 70, CAL)
    env = Env(store, tmp_path, FakeArchive(MARKET), FIXTURES, Mail())
    before = _s3_keys(client, "mint-diag")
    clock = Clock(at_ist(D3, 10))  # "today" is D3; running a past date
    assert env.run(D1, opts=RunOptions(diagnostic=True), clock=clock) == 0
    after = _s3_keys(client, "mint-diag")
    new = set(after) - set(before)
    assert len(new) == 1 and next(iter(new)).startswith(f"diagnostics/{D1}-")
    assert {k: after[k] for k in before} == before  # nothing modified
    assert env.mail.sent == []
    assert results[-1].holdings  # still a full report
    # --resend emails it, marked as a diagnostic, and still records nothing
    assert env.run(D1, opts=RunOptions(diagnostic=True, resend=True), clock=clock) == 0
    assert env.mail.sent[0][0].startswith("[DIAGNOSTIC] Mint · ")
    assert {k: v for k, v in _s3_keys(client, "mint-diag").items() if k in before} == before
    assert not any(k.startswith("runs/") for k in _s3_keys(client, "mint-diag"))


# --- calendar -------------------------------------------------------------------------------


def test_holiday_exits_quietly(env):
    cfg = dataclasses.replace(CFG, holidays=frozenset({D1}))
    assert env.run(D1, cfg=cfg) == 0
    assert env.archive.calls == []
    assert env.mail.sent == []
    assert not (env.root / "runs").exists()
    assert read_pointer(env.store)[0].date == BOOT


def test_weekend_exits_quietly(env):
    assert env.run(date(2026, 11, 28)) == 0
    assert env.archive.calls == [] and env.mail.sent == []


def test_extra_session_runs(env, results):
    sat = date(2026, 11, 28)
    market = Market([*SESSIONS, sat])
    env.archive = FakeArchive(market)
    # the stored history must agree with this market (same seed, extra day appended later)
    root2 = env.root.parent / "store2"
    bootstrap(LocalStore(root2), market, BOOT, 70, CAL)
    env.store, env.root = LocalStore(root2), root2
    cfg = dataclasses.replace(CFG, extra_sessions=frozenset({sat}))
    assert env.run(D2, cfg=cfg) == 0
    assert env.run(sat, cfg=cfg) == 0
    p, _ = read_pointer(env.store)
    assert p.date == sat and _dates(env.store, p.prefix)[-1] == sat
    assert env.store.read_bytes(f"reports/{sat}.html")
    assert json.loads(env.store.read_bytes("ref/calendar.json"))["extra_sessions"] == [str(sat)]


def test_missing_year_warns(env, results):
    assert env.run(D1) == 0
    assert "holiday list missing for 2026" in results[-1].warnings
    cfg = dataclasses.replace(CFG, holidays=frozenset({date(2026, 1, 26)}))
    assert env.run(D2, cfg=cfg) == 0
    assert not any("holiday list missing" in w for w in results[-1].warnings)


def test_unlisted_session_warns(env, results):
    sat = date(2026, 11, 28)
    market = Market([*SESSIONS, sat])
    root2 = env.root.parent / "store3"
    bootstrap(LocalStore(root2), market, D2, 70, CAL)
    env.store, env.archive = LocalStore(root2), FakeArchive(market)
    assert env.run(D3) == 0  # calendar doesn't know the Saturday session
    assert any(f"unlisted session found: {sat}" in w for w in results[-1].warnings)


# --- bhavcopy polling -----------------------------------------------------------------------


def test_missing_bhavcopy_returns_2(env):
    env.archive.missing_bhav.add(D1)
    clock = Clock(at_ist(D1, 19, 0))
    assert env.run(D1, clock=clock) == 2
    assert clock.sleeps and set(clock.sleeps) == {15 * 60}
    assert clock.t >= at_ist(D1, 21, 30)
    polls = [c for c in env.archive.calls if c == ("bhavcopy", D1)]
    assert len(polls) == len(clock.sleeps) + 1 == 11
    assert env.mail.sent == []
    assert read_pointer(env.store)[0].date == BOOT
    assert env.store.read_bytes(f"runs/{D1}/lock.json") is None


class LateArchive(FakeArchive):
    """Serves the previous session's file (as NSE does) until ``ready_after`` polls."""

    def __init__(self, market, day, prev, ready_after):
        super().__init__(market)
        self.day, self.prev, self.ready_after, self.n = day, prev, ready_after, 0

    def bhavcopy(self, d):
        if d == self.day:
            self.n += 1
            if self.n <= self.ready_after:
                self.calls.append(("bhavcopy", d))
                return self.market.bhavcopy(self.prev)
        return super().bhavcopy(d)


def test_wait_for_bhavcopy_ignores_stale_file():
    arch = LateArchive(MARKET, D1, BOOT, ready_after=2)
    clock = Clock(at_ist(D1, 19, 0))
    raw = wait_for_bhavcopy(arch, D1, at_ist(D1, 21, 30), 900, clock.now, clock.sleep)
    assert raw == MARKET.bhavcopy(D1)
    assert clock.sleeps == [900, 900]


def test_late_bhavcopy_then_success(env):
    env.archive = LateArchive(MARKET, D1, BOOT, ready_after=3)
    assert env.run(D1) == 0
    assert read_pointer(env.store)[0].date == D1


# --- degraded sources -----------------------------------------------------------------------


def test_degraded_sources(env, results, monkeypatch):
    seen = {}
    real = pipeline.evaluate_holdings

    def spy(*a, **kw):
        seen["nifty"] = a[3]
        return real(*a, **kw)

    monkeypatch.setattr(pipeline, "evaluate_holdings", spy)
    assert env.run(D1) == 0  # D1 index stored
    env.archive.missing_index.add(D2)
    env.archive.industry_error = True
    shutil.rmtree(env.root / "ref")  # no cached industry list either
    assert env.run(D2) == 0
    r = results[-1]
    assert seen["nifty"] is not None  # 1-day-old index history still used
    assert r.market.nifty_close is None
    html = env.store.read_bytes(f"reports/{D2}.html").decode()
    assert "Nifty n/a" in html
    assert r.buy_ideas and SURVEILLANCE_BANNER in r.warnings
    assert SURVEILLANCE_BANNER in html
    assert any("industry list" in w for w in r.warnings)
    assert all(i.industry == "Other" for i in r.top_setups)


def test_stale_index_history_skips_nifty(env, results, monkeypatch):
    seen = {}
    real = pipeline.evaluate_holdings

    def spy(*a, **kw):
        seen["nifty"] = a[3]
        return real(*a, **kw)

    monkeypatch.setattr(pipeline, "evaluate_holdings", spy)
    env.archive.missing_index.update({D1, D2, D3})
    assert env.run(D3) == 0  # last index value BOOT: 3 sessions old > 2
    assert seen["nifty"] is None
    assert any("weak-vs-market" in w for w in results[-1].warnings)


def test_industry_list_falls_back_to_cache(env, results):
    assert env.run(D1) == 0
    assert env.store.read_bytes("ref/industries.csv")
    env.archive.industry_error = True
    assert env.run(D2) == 0
    r = results[-1]
    assert any("cached" in w for w in r.warnings)
    assert {i.industry for i in r.top_setups} - {"Other"}


def test_optional_sources_become_warnings(env, results):
    env.archive.index_error = True
    env.archive.industry_error = True
    assert env.run(D1) == 0
    w = " | ".join(results[-1].warnings)
    assert "index" in w.lower() and "industry list" in w


def _reg(*flagged: str) -> bytes:
    rows = [
        "Symbol,GSM,Long_Term_Additional_Surveillance_Measure (Long Term ASM),"
        "Short_Term_Additional_Surveillance_Measure (Short Term ASM),ESM"
    ]
    rows += [f"{s},100,1,100,100" for s in flagged]
    rows += ["CLEAN,100,100,100,100"]
    return "\n".join(rows).encode()


def test_surveillance_list_applied(env, results):
    env.archive.surveillance_bytes = _reg("ALPHA", "BRAVO")
    assert env.run(D1) == 0
    r = results[-1]
    assert SURVEILLANCE_BANNER not in r.warnings
    assert not {"ALPHA", "BRAVO"} & {i.symbol for i in r.top_setups}
    assert ("surveillance", D1) in env.archive.calls


def test_surveillance_falls_back_to_previous_session_file(env, results):
    env.archive.surveillance_by_date = {D1: _reg("ALPHA", "BRAVO")}
    assert env.run(D2) == 0
    r = results[-1]
    assert [c for c in env.archive.calls if c[0] == "surveillance"] == [
        ("surveillance", D2),
        ("surveillance", D1),
    ]
    assert SURVEILLANCE_BANNER not in r.warnings
    assert not {"ALPHA", "BRAVO"} & {i.symbol for i in r.top_setups}


def test_surveillance_falls_back_to_cache_then_banner(env, results):
    env.archive.surveillance_bytes = _reg("ALPHA")
    assert env.run(D1) == 0
    env.archive.surveillance_bytes = None
    assert env.run(D2) == 0
    assert f"surveillance list unavailable today: using the surveillance list from {D1}" in (
        results[-1].warnings
    )
    assert SURVEILLANCE_BANNER not in results[-1].warnings


def test_surveillance_cache_records_source_date_of_previous_session_file(env, results):
    env.archive.surveillance_by_date = {D1: _reg("ALPHA")}
    assert env.run(D2) == 0  # D2 not published: D1's file is used and cached
    env.archive.surveillance_by_date = {}
    assert env.run(D3) == 0
    assert any(f"surveillance list from {D1}" in w for w in results[-1].warnings)


def test_surveillance_cache_without_date_says_unknown(env, results):
    env.store.write_bytes("ref/surveillance.csv", _reg("ALPHA"))
    assert env.run(D1) == 0
    assert any("surveillance list of unknown date" in w for w in results[-1].warnings)


def test_bad_holdings_row_reported_not_fatal(env, results):
    (env.inputs / "holdings.csv").write_text(
        "symbol,buy_date,buy_price,quantity\nALPHA,2026-10-01,215.5,10\nNOPE,2026-10-01,1,1\n"
        "GOLF,2026-10-01,abc,5\n"
    )
    assert env.run(D1) == 0
    r = results[-1]
    assert [h.symbol for h in r.holdings] == ["ALPHA"]
    assert len(r.input_issues) == 2
    assert "NOPE" in env.store.read_bytes(f"reports/{D1}.html").decode()
    subject, html, text = env.mail.sent[-1]
    assert "2 input issues" in subject
    assert "holdings.csv: 2 row(s) ignored — line 3: unknown symbol 'NOPE'" in text
    assert text.index("row(s) ignored") < text.index("YOUR HOLDINGS")
    first = load_history(env.store, f"snapshots/{BOOT}/backfill/")["date"].min().date()
    assert r.history_start == first
    assert "Price history from" in html


def test_actions_since_carried_even_as_history_window_rolls(env, results):
    assert env.run(D1) == 0
    first = results[-1].history_start
    ptr, _ = read_pointer(env.store)
    st = HoldingState.from_json(env.store.read_bytes(ptr.prefix + "holding_state.json").decode())
    assert st.actions_since == first
    cfg = dataclasses.replace(CFG, run=dataclasses.replace(CFG.run, history_trading_days=30))
    assert env.run(D2, cfg=cfg) == 0  # window trimmed to 30 sessions
    p2, _ = read_pointer(env.store)
    assert _dates(env.store, p2.prefix)[0] > first
    assert results[-1].history_start == first


def test_no_holdings_file(env, results):
    (env.inputs / "holdings.csv").unlink()
    assert env.run(D1) == 0
    assert results[-1].holdings == []
    assert any("holdings.csv" in w for w in results[-1].warnings)


def test_invalid_config_yaml_uses_defaults(env, results):
    (env.inputs / "config.yaml").write_text("scoring: [this is: not valid")
    assert env.run(D1) == 0
    assert any("config.yaml" in w for w in results[-1].warnings)


def test_config_yaml_from_inputs_applies(env, results):
    (env.inputs / "config.yaml").write_text("scoring:\n  top_n_ideas: 2\n")
    assert env.run(D1) == 0
    assert len(results[-1].buy_ideas) == 2


def test_unhandled_error_returns_1(env, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("bug")

    monkeypatch.setattr(pipeline, "compute_features", boom)
    before, _ = read_pointer(env.store)
    assert env.run(D1) == 1
    assert read_pointer(env.store)[0] == before
    assert env.store.read_bytes(f"runs/{D1}/lock.json") is None
    assert env.mail.sent == []


def test_no_snapshot_returns_1(tmp_path):
    env = Env(LocalStore(tmp_path), tmp_path, FakeArchive(MARKET), FIXTURES, Mail())
    assert env.run(D1) == 1
    assert read_pointer(env.store) == (None, None)


def test_concurrent_pointer_update_returns_1(env, monkeypatch):
    real = pipeline.publish_pointer

    def racing(store, new, etag):
        store.write_bytes("current.json", Pointer(D1, "x/", None, None).to_json().encode())
        return real(store, new, etag)

    monkeypatch.setattr(pipeline, "publish_pointer", racing)
    assert env.run(D1) == 1
    assert read_pointer(env.store)[0].prefix == "x/"
    # report archive and calendar are only written once the pointer switch succeeded
    assert env.store.read_bytes(f"reports/{D1}.html") is None
    assert env.store.read_bytes("ref/calendar.json") is None


def test_run_on_backfill_end_date(env, results):
    """`mint backfill --end D` then `mint run --date D` (the live bootstrap path)."""
    root2 = env.root.parent / "store4"
    bootstrap(LocalStore(root2), MARKET, D1, 70, CAL)
    env.store = LocalStore(root2)
    assert env.run(D1) == 0
    r = results[-1]
    assert r.market.nifty_close == pytest.approx(MARKET.nifty[D1])
    p, _ = read_pointer(env.store)
    assert (p.date, p.previous_date, p.previous_prefix) == (D1, D1, f"snapshots/{D1}/backfill/")
    assert _dates(env.store, p.prefix)[-1] == D1
    assert env.run(D1) == 0  # rerun builds on the same backfill snapshot
    assert read_pointer(env.store)[0].previous_prefix == f"snapshots/{D1}/backfill/"


class FakeGithub:
    label = "owner/repo@master"

    def __init__(self, files):
        self.files = files
        self.down = False

    def get(self, path):
        return None if self.down else self.files.get(path)


def test_github_inputs_cached_and_fallback(env, results):
    gh = FakeGithub(
        {
            "holdings.csv": (FIXTURES / "holdings.csv").read_text(),
            "config.yaml": "scoring:\n  top_n_ideas: 3\n",
        }
    )
    assert env.run(D1, github=gh, local_inputs=None) == 0
    assert len(results[-1].buy_ideas) == 3
    assert env.store.read_bytes("inputs/config.yaml")
    assert env.store.read_bytes("inputs/holdings.csv")
    gh.down = True
    assert env.run(D2, github=gh, local_inputs=None) == 0
    r = results[-1]
    assert len(r.buy_ideas) == 3 and {h.symbol for h in r.holdings} == {"ALPHA", "GOLF"}
    assert any("config.yaml" in w and "last saved copy" in w for w in r.warnings)
    assert any("holdings.csv" in w and "last saved copy" in w for w in r.warnings)


def test_mistyped_github_config_not_cached_and_last_good_used(env, results):
    gh = FakeGithub({"config.yaml": "scoring:\n  top_n_ideas: 3\n"})
    assert env.run(D1, github=gh, local_inputs=None) == 0
    good = env.store.read_bytes("inputs/config.yaml")
    gh.files["config.yaml"] = 'holdings:\n  max_loss_pct: "8%"\n'
    assert env.run(D2, github=gh, local_inputs=None) == 0
    assert env.store.read_bytes("inputs/config.yaml") == good  # bad text never cached
    r = results[-1]
    assert len(r.buy_ideas) == 3  # the last good copy, not the defaults
    assert any("holdings.max_loss_pct" in w and "last good copy" in w for w in r.warnings)


def test_mistyped_config_without_cache_uses_defaults(env, results):
    gh = FakeGithub({"config.yaml": 'universe:\n  min_close: "20"\n'})
    assert env.run(D1, github=gh, local_inputs=None) == 0
    assert env.store.read_bytes("inputs/config.yaml") is None
    assert any(
        "universe.min_close" in w and "default configuration" in w for w in results[-1].warnings
    )


def test_holiday_with_github_config_writes_nothing(env):
    gh = FakeGithub({"config.yaml": f"holidays: ['{D1}']\n"})
    before = sorted(p.relative_to(env.root) for p in env.root.rglob("*"))
    assert env.run(D1, github=gh, local_inputs=None) == 0
    assert sorted(p.relative_to(env.root) for p in env.root.rglob("*")) == before
    assert env.archive.calls == []


def test_lock_held_logs_holder(env, caplog):
    assert acquire_lock(env.store, D1, "run-xyz", at_ist(D1, 18))
    with caplog.at_level("INFO", logger="mint.pipeline"):
        assert env.run(D1) == 0
    msg = caplog.text
    assert "run-xyz" in msg and at_ist(D1, 18).isoformat() in msg and "--force-unlock" in msg


def test_archive_built_from_loaded_config(env):
    (env.inputs / "config.yaml").write_text(
        "run:\n  surveillance_url: https://example.test/asm.csv\n  http_timeout_s: 12\n"
    )
    seen = []

    def factory(cfg):
        seen.append(cfg)
        return env.archive

    assert env.run(D1, archive=None, archive_factory=factory) == 0
    assert seen[-1].run.surveillance_url == "https://example.test/asm.csv"
    assert seen[-1].run.http_timeout_s == 12


def _publish_three(env):
    assert env.run(D1) == 0
    assert env.run(D2) == 0
    assert env.run(D3) == 0
    p, _ = read_pointer(env.store)
    assert (p.date, p.previous_date) == (D3, D2)


def _tree(root):
    return {p.relative_to(root): p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}


def test_diagnostic_past_date_behind_pointer(env, results):
    _publish_three(env)
    before = _tree(env.root)
    clock = Clock(at_ist(D3, 22))
    assert env.run(D1, opts=RunOptions(diagnostic=True), clock=clock) == 0
    after = _tree(env.root)
    new = set(after) - set(before)
    assert len(new) == 1 and str(next(iter(new))).startswith(f"diagnostics/{D1}-")
    assert {k: after[k] for k in before} == before
    r = results[-1]
    assert r.as_of == D1
    assert (
        f"diagnostic: built from a later snapshot truncated to {D1}; "
        "holdings comparison unavailable"
    ) in r.warnings
    assert all(h.previous_verdict is None for h in r.holdings)
    assert r.market.nifty_close == pytest.approx(MARKET.nifty[D1])


def test_diagnostic_uses_previous_snapshot_when_older(env, results):
    assert env.run(D1) == 0
    assert env.run(D3) == 0  # D2 filled inside; pointer D3, previous D1
    clock = Clock(at_ist(D3, 22))
    assert env.run(D2, opts=RunOptions(diagnostic=True), clock=clock) == 0
    r = results[-1]
    assert not any("truncated" in w for w in r.warnings)
    assert any(h.previous_verdict for h in r.holdings)  # compared with D1's state


def test_production_run_behind_pointer_still_errors(env):
    _publish_three(env)
    assert env.run(D1) == 1
    assert read_pointer(env.store)[0].date == D3


# --- lock release, snapshot pruning, post-pointer writes ------------------------------------


class FailingDelete:
    """Store wrapper whose deletes fail (e.g. IAM without s3:DeleteObject)."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def delete(self, key):
        raise PermissionError(f"AccessDenied: {key}")


def test_release_lock_failure_logged_as_error(env, caplog):
    with caplog.at_level("INFO", logger="mint.pipeline"):
        assert env.run(D1, store=FailingDelete(env.store)) == 0
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("could not release the lock" in r.getMessage() for r in errs)
    assert any("--force-unlock" in r.getMessage() for r in errs)


def _snapshot_dates(root):
    return sorted(p.name for p in (root / "snapshots").iterdir())


def test_old_snapshots_pruned_after_publish(env, monkeypatch):
    monkeypatch.setattr(pipeline, "KEEP_SNAPSHOT_DATES", 2)
    _publish_three(env)
    ptr, _ = read_pointer(env.store)
    # newest 2 dates (D2, D3) kept; the backfill and D1 are older and not current/previous
    assert _snapshot_dates(env.root) == [str(D2), str(D3)]
    assert ptr.previous_prefix.startswith(f"snapshots/{D2}/")


def test_prune_failure_is_a_warning_not_a_failure(env, monkeypatch, caplog):
    monkeypatch.setattr(pipeline, "KEEP_SNAPSHOT_DATES", 1)
    assert env.run(D1) == 0
    with caplog.at_level("WARNING", logger="mint.pipeline"):
        assert env.run(D2, store=FailingDelete(env.store)) == 0
    assert read_pointer(env.store)[0].date == D2
    assert "could not prune old snapshots" in caplog.text


def test_diagnostic_run_does_not_prune(env, monkeypatch):
    monkeypatch.setattr(pipeline, "KEEP_SNAPSHOT_DATES", 1)
    monkeypatch.setattr(pipeline, "prune_snapshots", lambda *a, **k: pytest.fail("pruned"))
    clock = Clock(at_ist(D3, 10))
    assert env.run(D1, opts=RunOptions(diagnostic=True), clock=clock) == 0


def test_missing_base_snapshot_fails_clearly(env, caplog):
    ptr, _ = read_pointer(env.store)
    (env.root / ptr.prefix / "history.parquet").unlink()
    with caplog.at_level("ERROR", logger="mint.pipeline"):
        assert env.run(D1) == 1
    assert f"snapshot missing: {ptr.prefix}" in caplog.text


class FailingReportWrite:
    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def write_bytes(self, key, data, content_type="application/octet-stream"):
        if key.startswith("reports/") or key == "ref/calendar.json":
            raise OSError("throttled")
        return self._inner.write_bytes(key, data, content_type)


def test_report_archive_and_calendar_writes_are_best_effort(env, caplog):
    with caplog.at_level("WARNING", logger="mint.pipeline"):
        assert env.run(D1, store=FailingReportWrite(env.store)) == 0
    assert read_pointer(env.store)[0].date == D1
    assert "could not archive the report" in caplog.text
    assert "could not write the calendar" in caplog.text


def test_top_ranked_stock_without_atr_never_crashes(env, results, monkeypatch):
    """Pins the NaN-ATR guard before top_buy_ideas: trade levels need an ATR."""
    real = pipeline.score_buy_setups
    top = []

    def no_atr_for_leader(universe, cfg):
        s = real(universe, cfg)
        top.append(s.index[0])
        s.loc[s.index[0], "atr14"] = float("nan")
        return s

    monkeypatch.setattr(pipeline, "score_buy_setups", no_atr_for_leader)
    assert env.run(D1) == 0
    r = results[-1]
    assert r.buy_ideas and top[0] not in {i.symbol for i in r.buy_ideas}
    assert top[0] not in {i.symbol for i in r.top_setups}
