"""Daily run orchestration: config → calendar → lock → poll → history → screens →
holdings → report → snapshot → email → pointer (spec §4, §6.2, §9.1)."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from mint.calendar import Calendar
from mint.config import Config, load_config
from mint.features import compute_features
from mint.history import (
    MARKET_WIDE,
    FillResult,
    append_index_day,
    fill_gaps,
    merge_adjustments,
    nifty_return,
)
from mint.holdings import evaluate_holdings
from mint.inputs import (
    GithubFiles,
    adjust_lots,
    aggregate,
    decode_text,
    fetch_input,
    parse_holdings,
)
from mint.models import DailyResult
from mint.nse import (
    NseArchive,
    NseUnavailable,
    parse_bhavcopy,
    parse_index_close,
    parse_industry_list,
    parse_surveillance,
)
from mint.report import render
from mint.runs import (
    EmailRecord,
    Pointer,
    Snapshot,
    acquire_lock,
    base_session,
    diagnostic_base,
    load_snapshot,
    new_run_id,
    prune_snapshots,
    publish_pointer,
    read_email_record,
    read_lock,
    read_pointer,
    release_lock,
    should_send,
    snapshot_prefix,
    start_watchdog,
    write_calendar,
    write_email_record,
    write_snapshot,
)
from mint.screen import (
    SURVEILLANCE_BANNER,
    filter_universe,
    industry_returns,
    market_overview,
    scan_unusual,
    score_buy_setups,
    top_buy_ideas,
)
from mint.state import HoldingState
from mint.store import Store

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
INDUSTRIES_CACHE = "ref/industries.csv"
SURVEILLANCE_CACHE = "ref/surveillance.csv"
SURVEILLANCE_CACHE_DATE = "ref/surveillance.json"  # {"source_date": "YYYY-MM-DD"}
CONFIG_FILE = "config.yaml"
DIAGNOSTIC_PREFIX = "[DIAGNOSTIC] "
MAX_ISSUE_SYMBOLS = 5
KEEP_SNAPSHOT_DATES = 10  # snapshot dates kept by pruning (plus current and previous)


@dataclass
class Deps:
    store: Store
    archive: NseArchive | None  # None when archive_factory builds it from the loaded config
    github: GithubFiles | None
    local_inputs: Path | None
    email: Callable[[str, str, str], str] | None  # (subject, html, text) -> SES message id
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    exit_fn: Callable[[int], None] = os._exit  # watchdog's hard exit (injected in tests)
    # Builds the archive from the *loaded* config (surveillance_url, http_timeout_s).
    archive_factory: Callable[[Config], NseArchive] | None = None


@dataclass(frozen=True)
class RunOptions:
    diagnostic: bool = False  # read-only: no lock/snapshot/pointer/email record/ref writes
    resend: bool = False  # send even if SES already accepted (diagnostic: send at all)
    out: Path | None = None  # also write the HTML report here


class BhavcopyUnavailable(Exception):
    """The session's bhavcopy is not (yet) in the archive: exit code 2."""


def _clock(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def _at(d: date, hhmm: str) -> datetime:
    return datetime.combine(d, _clock(hhmm), IST)


def hard_deadline(cfg: Config, now: datetime) -> datetime:
    """Today's ``hard_deadline_ist``; a run started after it gets the next day's."""
    local = now.astimezone(IST)
    deadline = _at(local.date(), cfg.run.hard_deadline_ist)
    return deadline if deadline > local else deadline + timedelta(days=1)


# --- polling --------------------------------------------------------------------------------


def wait_for_bhavcopy(
    archive: NseArchive,
    as_of: date,
    poll_until: datetime,
    interval_s: float,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> bytes | None:
    """Poll until the archive serves a bhavcopy whose own rows carry ``as_of``.

    On a not-yet-published day NSE either 404s or serves the previous session's file again;
    both mean "keep waiting". Returns None once ``poll_until`` has passed.
    """
    while True:
        raw: bytes | None = None
        try:
            raw = archive.bhavcopy(as_of)
        except NseUnavailable as e:
            log.warning("bhavcopy %s: archive unavailable (%s)", as_of, e)
        if raw is not None:
            try:
                df = parse_bhavcopy(raw)
                if not df.empty and df["date"].max().date() == as_of:
                    return raw
                log.info("bhavcopy %s: archive still serves an earlier file", as_of)
            except Exception as e:  # malformed partial upload: keep waiting
                log.warning("bhavcopy %s: unparseable (%s)", as_of, e)
        if now() >= poll_until:
            return None
        log.info("bhavcopy %s not yet available; retrying in %.0f min", as_of, interval_s / 60)
        sleep(interval_s)


class _Prefetched:
    """Archive view that answers ``bhavcopy(as_of)`` from the bytes already polled."""

    def __init__(self, archive: NseArchive, as_of: date, raw: bytes) -> None:
        self._archive, self._as_of, self._raw = archive, as_of, raw

    def bhavcopy(self, d: date) -> bytes | None:
        return self._raw if d == self._as_of else self._archive.bhavcopy(d)

    def __getattr__(self, name: str):
        return getattr(self._archive, name)


# --- entry point ----------------------------------------------------------------------------


def run_daily(as_of: date, deps: Deps, base_cfg: Config, opts: RunOptions | None = None) -> int:
    """One daily run. Exit code: 0 success / non-session / lock held, 1 error,
    2 bhavcopy unavailable after polling. Any failure leaves ``current.json`` untouched."""
    opts = opts or RunOptions()
    run_id = new_run_id(deps.now())
    watchdog = start_watchdog(hard_deadline(base_cfg, deps.now()), deps.now, deps.exit_fn)
    locked = False
    try:
        warnings: list[str] = []
        cfg, config_text = _load_config(deps, base_cfg, warnings)
        if cfg.run.hard_deadline_ist != base_cfg.run.hard_deadline_ist:
            watchdog.cancel()
            watchdog = start_watchdog(hard_deadline(cfg, deps.now()), deps.now, deps.exit_fn)
        if deps.archive_factory is not None:
            deps = dataclasses.replace(deps, archive=deps.archive_factory(cfg))
        if deps.archive is None:
            raise RuntimeError("Deps needs an archive or an archive_factory")
        cal = Calendar.from_config(cfg)
        if not cal.is_session(as_of):
            log.info("%s is not an NSE session: nothing to do", as_of)
            return 0
        if not opts.diagnostic:
            if not acquire_lock(deps.store, as_of, run_id, deps.now()):
                holder = read_lock(deps.store, as_of) or {}
                log.info(
                    "another run holds the lock for %s (run_id %s, taken at %s): exiting; "
                    "use --force-unlock if that run is dead",
                    as_of,
                    holder.get("run_id", "?"),
                    holder.get("at", "?"),
                )
                return 0
            locked = True
            if config_text is not None:
                _cache_input(deps.store, CONFIG_FILE, config_text)
        log.info("run %s for %s%s", run_id, as_of, " (diagnostic, read-only)" * opts.diagnostic)
        return _run(as_of, deps, cfg, cal, opts, run_id, warnings)
    except BhavcopyUnavailable as e:
        log.error("%s", e)
        return 2
    except Exception:
        log.exception("run for %s failed; current snapshot left unchanged", as_of)
        return 1
    finally:
        if locked:
            try:
                release_lock(deps.store, as_of)
            except Exception:
                log.exception(
                    "could not release the lock for %s: a rerun for this date will exit as "
                    "'lock held' until it is removed with `mint run --date %s --write "
                    "--force-unlock`",
                    as_of,
                    as_of,
                )
        watchdog.cancel()


def _load_config(deps: Deps, base_cfg: Config, warnings: list[str]) -> tuple[Config, str | None]:
    return resolve_config(deps.github, deps.store, deps.local_inputs, base_cfg, warnings)


def resolve_config(
    github: GithubFiles | None,
    store: Store | None,
    local_inputs: Path | None,
    base_cfg: Config,
    warnings: list[str],
) -> tuple[Config, str | None]:
    """Config from local inputs → GitHub → cached copy → ``base_cfg`` (also used by
    ``mint backfill`` / ``mint probe``; ``store`` None skips the cache).

    Nothing is written here (a non-session day must not write); returns the GitHub text to
    cache as the last-good copy once the run holds its lock — only if it parsed. Invalid
    GitHub text falls back to the cached last-good copy, then to ``base_cfg``.
    """
    if store is None:
        text, source = None, "missing"
        if local_inputs is not None and (Path(local_inputs) / CONFIG_FILE).is_file():
            text, source = decode_text((Path(local_inputs) / CONFIG_FILE).read_bytes()), "local"
        elif github is not None:
            text = github.get(CONFIG_FILE)
            source = "github" if text is not None else "missing"
    else:
        text, source = fetch_input(CONFIG_FILE, github, store, local_inputs, write_cache=False)
    if text is None:
        return base_cfg, None
    if source == "cache" and github is not None:
        warnings.append("config.yaml: GitHub unavailable, using the last saved copy")
    try:
        cfg = load_config(text)
    except Exception as e:
        # never cached: the last good copy stays the fallback for the next run too
        cached = store.read_bytes(f"inputs/{CONFIG_FILE}") if store is not None else None
        if source == "github" and cached is not None:
            try:
                cfg = load_config(decode_text(cached))
            except Exception as ce:
                log.warning("cached config.yaml is invalid too: %s", ce)
            else:
                warnings.append(f"config.yaml is invalid ({e}); using the last good copy")
                return cfg, None
        warnings.append(f"config.yaml is invalid ({e}); using the default configuration")
        return base_cfg, None
    log.info("config.yaml from %s", source)
    return cfg, text if source == "github" else None


def _cache_input(store: Store, name: str, text: str) -> None:
    try:
        store.write_bytes(f"inputs/{name}", text.encode("utf-8"), "text/plain")
    except Exception as e:  # cache is best-effort
        log.warning("could not cache %s: %s", name, type(e).__name__)


def _run(
    as_of: date,
    deps: Deps,
    cfg: Config,
    cal: Calendar,
    opts: RunOptions,
    run_id: str,
    warnings: list[str],
) -> int:
    store = deps.store
    write_ok = not opts.diagnostic
    if not cal.has_year(as_of.year):
        warnings.append(f"holiday list missing for {as_of.year}")

    # 1. the one required source
    raw = wait_for_bhavcopy(
        deps.archive,
        as_of,
        _at(as_of, cfg.run.poll_until_ist),
        cfg.run.poll_interval_minutes * 60,
        deps.now,
        deps.sleep,
    )
    if raw is None:
        raise BhavcopyUnavailable(
            f"bhavcopy for {as_of} not available by {cfg.run.poll_until_ist} IST"
        )

    # 2. state from the previous completed session
    pointer, etag = read_pointer(store)
    if opts.diagnostic:
        dbase = diagnostic_base(pointer, as_of)
        base = None if dbase is None else dbase[:2]
        truncate = dbase is not None and dbase[2]
    else:
        base, truncate = base_session(pointer, as_of), False
    if base is None:
        raise RuntimeError("no snapshot in the store (current.json missing): run `mint backfill`")
    base_date, base_prefix = base
    snap = load_snapshot(store, base_prefix)
    if truncate:
        snap = _truncated(snap, as_of)
        warnings.append(
            f"diagnostic: built from a later snapshot truncated to {as_of}; "
            "holdings comparison unavailable"
        )
    log.info("building on snapshot %s (%s)%s", base_prefix, base_date, " truncated" * truncate)

    # 3. history
    archive = _Prefetched(deps.archive, as_of, raw)
    fill = fill_gaps(
        snap.history, archive, cal, as_of, cfg.run.history_trading_days, params=cfg.history
    )
    if as_of in fill.gaps or as_of in fill.stale:
        raise BhavcopyUnavailable(f"bhavcopy for {as_of} could not be appended")
    history = fill.history
    if history.empty or history["date"].max() != pd.Timestamp(as_of):
        raise RuntimeError(f"history does not reach {as_of} after the update")
    adjustments = merge_adjustments(snap.adjustments, fill.adjustments)
    _history_warnings(fill, as_of, warnings)

    # 4. optional sources
    old_last = snap.history["date"].max() if not snap.history.empty else None
    # every newly appended session, plus as_of itself (a backfill may already hold it)
    new_days = sorted(
        {d.date() for d in history["date"].unique() if old_last is None or d > old_last} | {as_of}
    )
    index_history, index_today = _update_index(
        deps.archive, snap.index_history, new_days, as_of, cfg, warnings
    )
    nifty_ret = nifty_return(
        index_history,
        as_of,
        calendar=cal,
        max_stale_sessions=cfg.history.index_max_stale_sessions,
    )
    if nifty_ret is None:
        warnings.append(
            "Nifty 1-month return unavailable (index history missing or stale): "
            "weak-vs-market compares with the industry only"
        )
    industries = _industries(deps.archive, store, warnings, write_ok)
    surveillance = _surveillance(deps.archive, store, warnings, write_ok, as_of, cal)

    # 5. Track A
    features = compute_features(history, as_of, industries)
    universe = filter_universe(features, cfg.universe, surveillance or set())
    scored = score_buy_setups(universe, cfg.scoring)
    tradable = scored.dropna(subset=["close", "atr14"])  # levels need an ATR
    buy_ideas = top_buy_ideas(tradable, cfg.scoring.top_n_ideas, cfg.scoring)
    top_setups = top_buy_ideas(tradable, cfg.scoring.top_n_report, cfg.scoring)
    unusual = scan_unusual(universe, cfg.unusual)
    overview = market_overview(features, universe, index_today, as_of)

    # 6. holdings, compared with the base (previous session) state
    text, source = fetch_input(
        "holdings.csv", deps.github, store, deps.local_inputs, write_cache=write_ok
    )
    where = f"github {deps.github.label}" if source == "github" and deps.github else source
    log.info("inputs: holdings.csv from %s", where)
    previous = snap.holding_state
    verdicts, input_issues = [], []
    if text is None:
        warnings.append("holdings.csv not available: holdings not checked today")
        new_state = HoldingState(
            as_of,
            previous.verdicts if previous else {},
            previous.stops if previous else {},
        )
    else:
        if source == "cache" and deps.github is not None:
            warnings.append("holdings.csv: GitHub unavailable, using the last saved copy")
        known = set(history["symbol"].unique())
        lots, input_issues = parse_holdings(text, known, today=as_of)
        lots, check = adjust_lots(lots, adjustments, as_of)
        verdicts, new_state = evaluate_holdings(
            aggregate(lots),
            features,
            history,
            nifty_ret,
            industry_returns(universe),
            cfg.holdings,
            previous,
            check,
            as_of,
            adjustments=adjustments,
        )

    # corporate actions are recorded permanently from the first history Mint ever held
    actions_since = previous.actions_since if previous else None
    if actions_since is None:
        start = snap.history if not snap.history.empty else history
        actions_since = start["date"].min().date()
    new_state = dataclasses.replace(new_state, actions_since=actions_since)

    # 7. report
    result = DailyResult(
        as_of,
        overview,
        verdicts,
        buy_ideas,
        top_setups,
        unusual,
        warnings,
        input_issues,
        history_start=actions_since,
    )
    subject, html, text_body = render(result)
    if opts.out is not None:
        opts.out.parent.mkdir(parents=True, exist_ok=True)
        opts.out.write_text(html, encoding="utf-8")
        log.info("report written to %s", opts.out)

    if opts.diagnostic:
        key = f"diagnostics/{as_of.isoformat()}-{run_id}.html"
        store.write_bytes(key, html.encode("utf-8"), "text/html")
        log.info("diagnostic report saved to %s", key)
        if opts.resend and deps.email is not None:
            deps.email(DIAGNOSTIC_PREFIX + subject, html, text_body)
            log.info("diagnostic report emailed")
        return 0

    # 8. persist: snapshot, report, email, then the pointer switch
    prefix = snapshot_prefix(as_of, run_id)
    write_snapshot(store, prefix, Snapshot(history, adjustments, index_history, new_state))
    _deliver(deps, as_of, subject, html, text_body, opts.resend)
    if not publish_pointer(store, Pointer(as_of, prefix, base_date, base_prefix), etag):
        log.error("concurrent update of current.json: snapshot %s not published", prefix)
        return 1
    log.info("published %s; subject: %s", prefix, subject)
    # Everything below is best-effort: the run's result is already published.
    try:
        store.write_bytes(f"reports/{as_of.isoformat()}.html", html.encode("utf-8"), "text/html")
    except Exception as e:
        log.warning("could not archive the report for %s: %s", as_of, e)
    try:
        write_calendar(store, cal)
    except Exception as e:
        log.warning("could not write the calendar (missed-report check uses the old one): %s", e)
    try:
        n = prune_snapshots(
            store, Pointer(as_of, prefix, base_date, base_prefix), KEEP_SNAPSHOT_DATES
        )
        if n:
            log.info("pruned %d old snapshot object(s)", n)
    except Exception as e:
        log.warning("could not prune old snapshots: %s", e)
    return 0


def _truncated(snap: Snapshot, as_of: date) -> Snapshot:
    """A later snapshot cut back to ``as_of`` (diagnostics only). Prices stay adjusted for
    any later corporate action; holding state is dropped (it belongs to a later session)."""
    cut = pd.Timestamp(as_of)
    return Snapshot(
        snap.history[snap.history["date"] <= cut].reset_index(drop=True),
        [a for a in snap.adjustments if a.ex_date <= as_of],
        snap.index_history[snap.index_history["date"] <= cut].reset_index(drop=True),
        None,
    )


def _deliver(deps: Deps, as_of: date, subject: str, html: str, text: str, force: bool) -> None:
    if deps.email is None:
        log.info("email disabled")
        return
    rec = read_email_record(deps.store, as_of)
    if not should_send(rec, force):
        log.info("report for %s already accepted by SES (%s): not resending", as_of, rec.message_id)
        return
    write_email_record(deps.store, as_of, EmailRecord("sending", None, deps.now()))
    message_id = deps.email(subject, html, text)
    write_email_record(deps.store, as_of, EmailRecord("accepted", message_id, deps.now()))
    log.info("email accepted by SES: %s", message_id)


# --- warnings and optional sources ----------------------------------------------------------


def _history_warnings(fill: FillResult, as_of: date, warnings: list[str]) -> None:
    for d in fill.unlisted:
        warnings.append(f"unlisted session found: {d} — add to config extra_sessions")
    for d in fill.stale:
        warnings.append(f"{d} looks like an NSE holiday missing from config")
    for d in fill.gaps:
        warnings.append(f"bhavcopy for {d} was unavailable: price history has a gap")
    day_level = [i for i in fill.issues if i.symbol == MARKET_WIDE]
    for i in day_level:
        warnings.append(f"{i.day}: {i.message}")
    per_symbol = [i for i in fill.issues if i.symbol != MARKET_WIDE]
    if per_symbol:
        syms = sorted({i.symbol for i in per_symbol})
        shown = ", ".join(syms[:MAX_ISSUE_SYMBOLS]) + (
            ", …" if len(syms) > MAX_ISSUE_SYMBOLS else ""
        )
        warnings.append(
            f"price data issues for {len(syms)} symbol(s) ({shown}): {per_symbol[0].message}"
        )
    for a in fill.adjustments:
        what = "split/bonus" if a.kind == "share_count" else "other corporate action"
        warnings.append(
            f"{a.symbol}: price history adjusted ×{a.factor:.4f} on {a.ex_date} ({what})"
        )


def _update_index(
    archive: NseArchive,
    index_history: pd.DataFrame,
    days: list[date],
    as_of: date,
    cfg: Config,
    warnings: list[str],
) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    """Append each new session's Nifty close; return (history, today's index rows or None)."""
    today: pd.DataFrame | None = None
    for d in days:
        try:
            raw = archive.index_close(d)
            if raw is None:
                raise NseUnavailable("not in archive")
            rows = parse_index_close(raw)
            rows = rows[rows["date"] == pd.Timestamp(d)]
            if rows.empty:
                raise NseUnavailable("archive served another day's file")
        except Exception as e:
            log.warning("index file %s unavailable: %s", d, e)
            if d == as_of:
                warnings.append(f"index file unavailable for {d}: Nifty shown as n/a")
            continue
        index_history = append_index_day(index_history, raw, cfg.run.history_trading_days)
        if d == as_of:
            today = rows
    return index_history, today


def _industries(
    archive: NseArchive, store: Store, warnings: list[str], write_cache: bool
) -> dict[str, str]:
    try:
        raw = archive.industry_list()
        if raw is None:
            raise NseUnavailable("not in archive")
        mapping = parse_industry_list(raw)
        if not mapping:
            raise ValueError("empty list")
    except Exception as e:
        log.warning("industry list unavailable: %s", e)
        cached = store.read_bytes(INDUSTRIES_CACHE)
        if cached is not None:
            try:
                mapping = parse_industry_list(cached)
                warnings.append("industry list unavailable today: using the cached copy")
                return mapping
            except Exception as ce:
                log.warning("cached industry list unreadable: %s", ce)
        warnings.append(
            "industry list unavailable and no cached copy: all stocks counted as Other "
            "(industry-relative scoring dropped)"
        )
        return {}
    if write_cache:
        try:
            store.write_bytes(INDUSTRIES_CACHE, raw, "text/csv")
        except Exception as e:  # cache is best-effort
            log.warning("could not cache the industry list: %s", e)
    return mapping


def _surveillance(
    archive: NseArchive,
    store: Store,
    warnings: list[str],
    write_cache: bool,
    as_of: date,
    cal: Calendar,
) -> set[str] | None:
    """ASM/GSM/ESM symbols, or None (→ banner) when no list could be checked.

    The cache keeps the list's source session date (``SURVEILLANCE_CACHE_DATE``) so a
    stale cached copy is reported with its age.
    """
    try:
        source = as_of
        raw = archive.surveillance(as_of)
        if raw is None:  # not published yet: the previous session's list is close enough
            source = cal.previous_session(as_of)
            raw = archive.surveillance(source)
        if raw is None:
            raise NseUnavailable("not in archive")
        symbols = parse_surveillance(raw)
    except Exception as e:
        log.warning("surveillance list unavailable: %s", e)
        cached = store.read_bytes(SURVEILLANCE_CACHE)
        if cached is not None:
            try:
                symbols = parse_surveillance(cached)
            except Exception as ce:
                log.warning("cached surveillance list unreadable: %s", ce)
            else:
                when = _cached_surveillance_date(store)
                what = f"from {when}" if when else "of unknown date"
                warnings.append(
                    f"surveillance list unavailable today: using the surveillance list {what}"
                )
                return symbols
        warnings.append(SURVEILLANCE_BANNER)
        return None
    if write_cache:
        try:
            store.write_bytes(SURVEILLANCE_CACHE, raw, "text/csv")
            body = json.dumps({"source_date": source.isoformat()}).encode()
            store.write_bytes(SURVEILLANCE_CACHE_DATE, body, "application/json")
        except Exception as e:  # cache is best-effort
            log.warning("could not cache the surveillance list: %s", e)
    return symbols


def _cached_surveillance_date(store: Store) -> str | None:
    try:
        raw = store.read_bytes(SURVEILLANCE_CACHE_DATE)
        if raw is None:
            return None
        return date.fromisoformat(json.loads(raw)["source_date"]).isoformat()
    except Exception:
        return None
