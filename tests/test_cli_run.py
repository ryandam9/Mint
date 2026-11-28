from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from click.testing import CliRunner

import mint.notify
import mint.pipeline
from mint.cli import main
from mint.runs import acquire_lock
from mint.store import LocalStore, S3Store

IST = ZoneInfo("Asia/Kolkata")
ENV_KEYS = (
    "MINT_BUCKET",
    "MINT_EMAIL_FROM",
    "MINT_EMAIL_TO",
    "MINT_GITHUB_REPO",
    "MINT_GITHUB_REF",
    "MINT_GITHUB_TOKEN",
)


@pytest.fixture
def calls(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    got = Calls()

    def fake_run_daily(as_of, deps, base_cfg, opts=None):
        got.append((as_of, deps, opts))
        return got.code[0]

    monkeypatch.setattr(mint.pipeline, "run_daily", fake_run_daily)
    return got


class Calls(list):
    code = None

    def __init__(self):
        super().__init__()
        self.code = [0]


def _today():
    return datetime.now(IST).date()


def test_past_date_against_s3_is_diagnostic(calls, monkeypatch):
    monkeypatch.setenv("MINT_BUCKET", "b")
    past = _today() - timedelta(days=3)
    r = CliRunner().invoke(main, ["run", "--date", past.isoformat(), "--no-email"])
    assert r.exit_code == 0, r.output
    as_of, deps, opts = calls[-1]
    assert as_of == past and opts.diagnostic is True
    assert isinstance(deps.store, S3Store)


def test_write_flag_makes_past_date_production(calls, monkeypatch):
    monkeypatch.setenv("MINT_BUCKET", "b")
    past = _today() - timedelta(days=3)
    r = CliRunner().invoke(main, ["run", "--date", past.isoformat(), "--no-email", "--write"])
    assert r.exit_code == 0, r.output
    assert calls[-1][2].diagnostic is False


def test_default_date_is_today_ist(calls, monkeypatch):
    monkeypatch.setenv("MINT_BUCKET", "b")
    r = CliRunner().invoke(main, ["run", "--no-email"])
    assert r.exit_code == 0, r.output
    as_of, deps, opts = calls[-1]
    assert as_of == _today() and opts.diagnostic is False
    assert deps.now().utcoffset() == timedelta(hours=5, minutes=30)


def test_local_store_past_date_not_diagnostic(calls, tmp_path):
    past = _today() - timedelta(days=3)
    args = ["run", "--date", past.isoformat(), "--local-store", str(tmp_path), "--no-email"]
    args += ["--local-inputs", str(tmp_path), "--out", str(tmp_path / "o.html"), "--resend"]
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 0, r.output
    _, deps, opts = calls[-1]
    assert isinstance(deps.store, LocalStore) and deps.local_inputs == tmp_path
    assert opts.diagnostic is False and opts.resend is True and opts.out == tmp_path / "o.html"
    assert deps.email is None and deps.github is None


def test_exit_code_propagates(calls, tmp_path):
    calls.code[0] = 2
    r = CliRunner().invoke(main, ["run", "--local-store", str(tmp_path), "--no-email"])
    assert r.exit_code == 2


def test_email_needs_sender_env(calls, tmp_path):
    r = CliRunner().invoke(main, ["run", "--local-store", str(tmp_path)])
    assert r.exit_code == 1
    assert "MINT_EMAIL_FROM" in r.output
    assert calls == []


def test_email_wired_to_ses(calls, tmp_path, monkeypatch):
    monkeypatch.setenv("MINT_EMAIL_FROM", "Mint <mint@example.test>")
    monkeypatch.setenv("MINT_EMAIL_TO", "owner@example.test")
    sent = []
    monkeypatch.setattr(mint.notify, "send_email", lambda *a, **kw: sent.append(a) or "mid-1")
    r = CliRunner().invoke(main, ["run", "--local-store", str(tmp_path)])
    assert r.exit_code == 0, r.output
    deps = calls[-1][1]
    assert deps.email("s", "<p>h</p>", "t") == "mid-1"
    assert sent == [("s", "<p>h</p>", "t", "Mint <mint@example.test>", "owner@example.test")]


def test_github_from_env(calls, tmp_path, monkeypatch):
    monkeypatch.setenv("MINT_GITHUB_REPO", "someone/somerepo")
    monkeypatch.setenv("MINT_GITHUB_TOKEN", "tok")
    r = CliRunner().invoke(main, ["run", "--local-store", str(tmp_path), "--no-email"])
    assert r.exit_code == 0, r.output
    assert calls[-1][1].github.label == "someone/somerepo@master"
    monkeypatch.setenv("MINT_GITHUB_REF", "dev")
    CliRunner().invoke(main, ["run", "--local-store", str(tmp_path), "--no-email"])
    assert calls[-1][1].github.label == "someone/somerepo@dev"


def test_force_unlock_removes_stale_lock(calls, tmp_path):
    store = LocalStore(tmp_path)
    d = _today()
    assert acquire_lock(store, d, "crashed")
    r = CliRunner().invoke(
        main, ["run", "--local-store", str(tmp_path), "--no-email", "--force-unlock"]
    )
    assert r.exit_code == 0, r.output
    assert store.read_bytes(f"runs/{d}/lock.json") is None
    assert "removed stale lock" in r.output


def test_force_unlock_refused_in_diagnostic_mode(calls, monkeypatch):
    monkeypatch.setenv("MINT_BUCKET", "b")
    past = _today() - timedelta(days=3)
    r = CliRunner().invoke(
        main, ["run", "--date", past.isoformat(), "--no-email", "--force-unlock"]
    )
    assert r.exit_code == 1
    assert "--force-unlock" in r.output and "--write" in r.output
    assert calls == []


def test_cli_archive_follows_loaded_config(calls, tmp_path):
    r = CliRunner().invoke(main, ["run", "--local-store", str(tmp_path), "--no-email"])
    assert r.exit_code == 0, r.output
    deps = calls[-1][1]
    from mint.config import load_config

    arch = deps.archive_factory(load_config("run:\n  surveillance_url: https://x.test/a.csv\n"))
    assert arch._surveillance_url == "https://x.test/a.csv"


def test_force_unlock_error_is_clean(calls, tmp_path, monkeypatch):
    from botocore.exceptions import ClientError

    import mint.runs

    def denied(store, d):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")

    monkeypatch.setattr(mint.runs, "force_unlock", denied)
    r = CliRunner().invoke(
        main, ["run", "--local-store", str(tmp_path), "--no-email", "--force-unlock"]
    )
    assert r.exit_code == 1
    assert r.exception is None or isinstance(r.exception, SystemExit)
    assert "could not remove the lock" in r.output and "AccessDenied" in r.output
    assert calls == []


# --- backfill / probe load the owner's config like `run` ---------------------------------


class _Gh:
    label = "o/r@master"

    def __init__(self, files):
        self.files = files

    def get(self, path):
        return self.files.get(path)


def _capture_backfill(monkeypatch):
    import mint.history
    import mint.runs

    seen = {}

    def fake_backfill(nse, end, n, cal, params, notices):
        from mint.history import empty_history, empty_index_history

        seen.update(end=end, n=n, cal=cal)
        return empty_history(), [], empty_index_history()

    monkeypatch.setattr(mint.history, "backfill", fake_backfill)
    monkeypatch.setattr(mint.runs, "write_backfill_snapshot", lambda *a: "snapshots/x/backfill/")
    return seen


def test_backfill_uses_local_inputs_config(calls, tmp_path, monkeypatch):
    seen = _capture_backfill(monkeypatch)
    inputs = tmp_path / "in"
    inputs.mkdir()
    (inputs / "config.yaml").write_text(
        "holidays: ['2026-11-27']\nrun:\n  history_trading_days: 33\n"
    )
    r = CliRunner().invoke(
        main,
        ["backfill", "--end", "2026-11-30", "--local-store", str(tmp_path / "s"),
         "--local-inputs", str(inputs)],
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    assert seen["n"] == 33
    assert not seen["cal"].is_session(datetime(2026, 11, 27).date())


def test_backfill_uses_github_then_cached_config(calls, tmp_path, monkeypatch):
    import mint.cli

    seen = _capture_backfill(monkeypatch)
    monkeypatch.setenv("MINT_GITHUB_REPO", "o/r")
    monkeypatch.setenv("MINT_GITHUB_TOKEN", "t")
    gh = _Gh({"config.yaml": "run:\n  history_trading_days: 44\n"})
    monkeypatch.setattr(mint.cli, "_github_from_env", lambda: gh)
    store = tmp_path / "s"
    args = ["backfill", "--end", "2026-11-30", "--local-store", str(store)]
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 0, r.output
    assert seen["n"] == 44
    # GitHub down: the cached last-good copy written by a `run` is used
    LocalStore(store).write_bytes("inputs/config.yaml", b"run:\n  history_trading_days: 55\n")
    gh.files = {}
    r = CliRunner().invoke(main, args)
    assert r.exit_code == 0, r.output
    assert seen["n"] == 55
    assert "last saved copy" in r.output


def test_probe_uses_owner_config(calls, tmp_path, monkeypatch):
    import mint.cli

    seen = {}

    class Fake:
        def __init__(self, timeout_s, surveillance_url):
            seen["url"] = surveillance_url

        def bhavcopy(self, d):
            seen["d"] = d
            return None

        index_close = surveillance = bhavcopy

        def industry_list(self):
            return None

    monkeypatch.setattr(mint.cli, "NseArchive", Fake)
    inputs = tmp_path / "in"
    inputs.mkdir()
    (inputs / "config.yaml").write_text("run:\n  surveillance_url: https://x.test/s.csv\n")
    r = CliRunner().invoke(main, ["probe", "--date", "2026-11-27", "--local-inputs", str(inputs)])
    assert r.exit_code == 2, r.output
    assert seen["url"] == "https://x.test/s.csv"
