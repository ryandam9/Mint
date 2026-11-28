"""Mint command line interface."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import click

from mint.calendar import Calendar
from mint.config import default_config
from mint.nse import (
    NseArchive,
    NseUnavailable,
    parse_bhavcopy,
    parse_index_close,
    parse_industry_list,
    parse_surveillance,
)


@click.group()
def main() -> None:
    """Mint: daily NSE stock advisor."""


def _github_from_env():
    """GitHub inputs from MINT_GITHUB_REPO/TOKEN/REF, or None."""
    from mint.inputs import GithubFiles

    repo, token = os.environ.get("MINT_GITHUB_REPO"), os.environ.get("MINT_GITHUB_TOKEN")
    if repo and token:
        return GithubFiles(repo, os.environ.get("MINT_GITHUB_REF") or "master", token)
    if repo:
        click.echo("MINT_GITHUB_REPO set without MINT_GITHUB_TOKEN: GitHub inputs disabled")
    return None


def _owner_config(store, local_inputs: str | None):
    """The owner's config the way `run` loads it (local → GitHub → cache → default)."""
    from pathlib import Path

    from mint.pipeline import resolve_config

    warnings: list[str] = []
    cfg, _ = resolve_config(
        _github_from_env(),
        store,
        Path(local_inputs) if local_inputs else None,
        default_config(),
        warnings,
    )
    for w in warnings:
        click.echo(f"warning: {w}")
    return cfg


_LOCAL_INPUTS = click.option(
    "--local-inputs",
    type=click.Path(file_okay=False, exists=True),
    default=None,
    help="Read config.yaml from this directory first.",
)


def _probe_one(name: str, fetch: Callable[[], bytes | None], parse) -> tuple[str, bool]:
    t0 = time.monotonic()
    try:
        data = fetch()
    except NseUnavailable as e:
        secs = time.monotonic() - t0
        return f"{name} error 0 {secs:.2f} - ({e})", False
    secs = time.monotonic() - t0
    if data is None:
        return f"{name} 404 0 {secs:.2f} -", False
    try:
        rows = len(parse(data))
    except Exception as e:  # parse failure is reported, not raised
        return f"{name} 200 {len(data)} {secs:.2f} parse-error ({e})", False
    return f"{name} 200 {len(data)} {secs:.2f} {rows}", True


@main.command()
@click.option("--date", "date_", type=click.DateTime(["%Y-%m-%d"]), default=None)
@_LOCAL_INPUTS
def probe(date_: datetime | None, local_inputs: str | None) -> None:
    """Fetch the NSE archive resources for a session and report status (read-only)."""
    store = None
    if os.environ.get("MINT_BUCKET"):
        from mint.store import S3Store

        store = S3Store(os.environ["MINT_BUCKET"])
    cfg = _owner_config(store, local_inputs)
    if date_ is not None:
        d: date = date_.date()
    else:
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        d = Calendar.from_config(cfg).previous_session(today + timedelta(days=1))
    nse = NseArchive(timeout_s=cfg.run.http_timeout_s, surveillance_url=cfg.run.surveillance_url)
    click.echo(f"session {d.isoformat()}")
    bhav_line, bhav_ok = _probe_one("bhavcopy", lambda: nse.bhavcopy(d), parse_bhavcopy)
    click.echo(bhav_line)
    click.echo(_probe_one("index_close", lambda: nse.index_close(d), parse_index_close)[0])
    click.echo(_probe_one("industry_list", nse.industry_list, parse_industry_list)[0])
    click.echo(_probe_one("surveillance", lambda: nse.surveillance(d), parse_surveillance)[0])
    sys.exit(0 if bhav_ok else 2)


@main.command()
@click.option("--days", type=int, default=None, help="Trading days (default: config).")
@click.option("--end", "end_", type=click.DateTime(["%Y-%m-%d"]), default=None)
@click.option("--local-store", type=click.Path(file_okay=False), default=None)
@_LOCAL_INPUTS
def backfill(
    days: int | None, end_: datetime | None, local_store: str | None, local_inputs: str | None
) -> None:
    """Build adjusted price history and write it as the first snapshot."""
    import logging
    from pathlib import Path

    from mint.history import backfill as run_backfill
    from mint.runs import write_backfill_snapshot
    from mint.store import LocalStore, S3Store

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    if local_store:
        store = LocalStore(Path(local_store))
    else:
        store = S3Store(os.environ["MINT_BUCKET"])
    cfg = _owner_config(store, local_inputs)
    cal = Calendar.from_config(cfg)
    n = days or cfg.run.history_trading_days
    if end_ is not None:
        end = end_.date()
    else:
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        end = cal.previous_session(today + timedelta(days=1))
    nse = NseArchive(timeout_s=cfg.run.http_timeout_s, surveillance_url=cfg.run.surveillance_url)
    notices: list[str] = []
    history, adjustments, index_history = run_backfill(nse, end, n, cal, cfg.history, notices)
    prefix = write_backfill_snapshot(store, end, history, adjustments, index_history)
    click.echo(
        f"wrote {prefix}: {history['date'].nunique()} dates, {history['symbol'].nunique()} "
        f"symbols, {len(index_history)} index rows, {len(adjustments)} adjustments"
    )
    for msg in notices:
        click.echo(f"notice: {msg}")
    for a in adjustments:
        click.echo(f"adjustment {a.symbol} {a.ex_date.isoformat()} {a.factor:.4f} {a.kind}")


@main.command()
@click.option(
    "--date",
    "date_",
    type=click.DateTime(["%Y-%m-%d"]),
    default=None,
    help="Session date (default: today in Asia/Kolkata).",
)
@click.option(
    "--local-store",
    type=click.Path(file_okay=False),
    default=None,
    help="Use a local directory instead of the S3 bucket (MINT_BUCKET).",
)
@click.option(
    "--local-inputs",
    type=click.Path(file_okay=False, exists=True),
    default=None,
    help="Read holdings.csv / config.yaml from this directory first.",
)
@click.option("--no-email", is_flag=True, help="Do not send the report.")
@click.option(
    "--out",
    type=click.Path(dir_okay=False),
    default=None,
    help="Also write the HTML report to this file.",
)
@click.option(
    "--write", is_flag=True, help="Allow a past-date run against S3 to write production state."
)
@click.option(
    "--resend", is_flag=True, help="Send even if already accepted (diagnostic runs: send at all)."
)
@click.option("--force-unlock", is_flag=True, help="Delete a stale lock for the date first.")
def run(
    date_: datetime | None,
    local_store: str | None,
    local_inputs: str | None,
    no_email: bool,
    out: str | None,
    write: bool,
    resend: bool,
    force_unlock: bool,
) -> None:
    """Run the daily pipeline for one session and email the report."""
    import logging
    from pathlib import Path

    from mint import notify, pipeline, runs
    from mint.store import LocalStore, S3Store

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ist = ZoneInfo("Asia/Kolkata")

    def now() -> datetime:
        return datetime.now(ist)

    today = now().date()
    d = date_.date() if date_ is not None else today
    if local_store:
        store = LocalStore(Path(local_store))
    else:
        store = S3Store(os.environ["MINT_BUCKET"])
    # Spec §9.1: a past-date run against production is read-only unless told to write.
    diagnostic = local_store is None and d != today and not write

    email = None
    if not no_email and (resend or not diagnostic):
        sender, recipient = os.environ.get("MINT_EMAIL_FROM"), os.environ.get("MINT_EMAIL_TO")
        if not sender or not recipient:
            click.echo("MINT_EMAIL_FROM and MINT_EMAIL_TO must be set (or pass --no-email)")
            sys.exit(1)

        def email(subject: str, html: str, text: str) -> str:
            return notify.send_email(subject, html, text, sender, recipient)

    github = _github_from_env()

    if force_unlock and diagnostic:
        click.echo("--force-unlock is refused for a read-only diagnostic run (add --write)")
        sys.exit(1)
    if force_unlock:
        try:
            removed = runs.force_unlock(store, d)
        except Exception as e:  # e.g. AccessDenied: report cleanly, do not run
            click.echo(f"could not remove the lock for {d}: {e}")
            sys.exit(1)
        click.echo(f"removed stale lock for {d}" if removed else f"no lock for {d}")

    cfg = default_config()
    deps = pipeline.Deps(
        store=store,
        archive=None,
        archive_factory=lambda c: NseArchive(
            timeout_s=c.run.http_timeout_s, surveillance_url=c.run.surveillance_url
        ),
        github=github,
        local_inputs=Path(local_inputs) if local_inputs else None,
        email=email,
        now=now,
        sleep=time.sleep,
    )
    opts = pipeline.RunOptions(diagnostic=diagnostic, resend=resend, out=Path(out) if out else None)
    sys.exit(pipeline.run_daily(d, deps, cfg, opts))
