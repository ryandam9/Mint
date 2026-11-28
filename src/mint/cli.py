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
)


@click.group()
def main() -> None:
    """Mint: daily NSE stock advisor."""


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
def probe(date_: datetime | None) -> None:
    """Fetch the NSE archive resources for a session and report status (read-only)."""
    cfg = default_config()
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
    if cfg.run.surveillance_url:
        click.echo(_probe_one("surveillance", nse.surveillance, lambda b: b.splitlines())[0])
    else:
        click.echo("surveillance not configured")
    sys.exit(0 if bhav_ok else 2)


@main.command()
@click.option("--days", type=int, default=None, help="Trading days (default: config).")
@click.option("--end", "end_", type=click.DateTime(["%Y-%m-%d"]), default=None)
@click.option("--local-store", type=click.Path(file_okay=False), default=None)
def backfill(days: int | None, end_: datetime | None, local_store: str | None) -> None:
    """Build adjusted price history and write it as the first snapshot."""
    import logging
    from pathlib import Path

    from mint.history import backfill as run_backfill
    from mint.history import write_backfill_snapshot
    from mint.store import LocalStore, S3Store

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    cfg = default_config()
    cal = Calendar.from_config(cfg)
    n = days or cfg.run.history_trading_days
    if end_ is not None:
        end = end_.date()
    else:
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        end = cal.previous_session(today + timedelta(days=1))
    if local_store:
        store = LocalStore(Path(local_store))
    else:
        store = S3Store(os.environ["MINT_BUCKET"])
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
