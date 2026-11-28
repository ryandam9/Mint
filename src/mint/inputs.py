"""Owner inputs: holdings parsing, split adjustment, GitHub/local/cache fetch."""

from __future__ import annotations

import csv
import io
import logging
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from mint.history import Adjustment
from mint.models import InputIssue, Lot, Position
from mint.store import Store

log = logging.getLogger(__name__)

HOLDINGS_FILE = "holdings.csv"
REQUIRED_COLUMNS = ("symbol", "buy_date", "buy_price", "quantity")
IST = ZoneInfo("Asia/Kolkata")
GITHUB_TIMEOUT = 30.0


def decode_text(data: bytes) -> str:
    """Decode owner-edited bytes without ever raising (utf-8, utf-16 BOM, else lossy)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        log.warning("input is not valid UTF-8; decoding with replacement characters")
        return data.decode("utf-8", errors="replace")


def parse_holdings(
    text: str, known_symbols: set[str], today: date | None = None
) -> tuple[list[Lot], list[InputIssue]]:
    today = today or datetime.now(IST).date()
    text = text.lstrip("\ufeff")
    # '#' comment lines are blanked (not removed) so reported line numbers stay true
    text = "".join(
        "\n" if ln.lstrip().startswith("#") else ln for ln in text.splitlines(keepends=True)
    )
    reader = csv.reader(io.StringIO(text))
    lots: list[Lot] = []
    issues: list[InputIssue] = []
    header: list[str] | None = None
    for row in reader:
        line = reader.line_num
        if not any(c.strip() for c in row):
            continue
        if header is None:
            header = [c.strip().lower() for c in row]
            missing = [c for c in REQUIRED_COLUMNS if c not in header]
            if missing:
                issues.append(
                    InputIssue(HOLDINGS_FILE, line, f"missing columns: {', '.join(missing)}")
                )
                return [], issues
            continue
        rec = {h: (row[i].strip() if i < len(row) else "") for i, h in enumerate(header)}

        def bad(msg: str, line: int = line) -> None:
            issues.append(InputIssue(HOLDINGS_FILE, line, msg))

        symbol = rec["symbol"].upper()
        if symbol not in known_symbols:
            bad(f"unknown symbol {rec['symbol']!r}")
            continue
        try:
            buy_date = date.fromisoformat(rec["buy_date"])
        except ValueError:
            bad(f"bad buy_date {rec['buy_date']!r} (expected YYYY-MM-DD)")
            continue
        if buy_date > today:
            bad(f"buy_date {buy_date} is in the future")
            continue
        try:
            price = float(rec["buy_price"])
        except ValueError:
            bad(f"bad buy_price {rec['buy_price']!r}")
            continue
        if not price > 0 or price == float("inf"):
            bad(f"buy_price must be positive, got {rec['buy_price']!r}")
            continue
        try:
            qty = int(rec["quantity"])
        except ValueError:
            bad(f"bad quantity {rec['quantity']!r} (must be an integer)")
            continue
        if qty <= 0:
            bad(f"quantity must be positive, got {qty}")
            continue
        stop: float | None = None
        if rec.get("stop_loss"):
            try:
                stop = float(rec["stop_loss"])
            except ValueError:
                bad(f"bad stop_loss {rec['stop_loss']!r}")
                continue
            if not stop > 0 or stop == float("inf"):
                bad(f"stop_loss must be positive, got {rec['stop_loss']!r}")
                continue
        lots.append(Lot(symbol, buy_date, price, qty, stop, rec.get("notes", "")))
    return lots, issues


def adjust_lots(
    lots: list[Lot], adjustments: list[Adjustment], as_of: date
) -> tuple[list[Lot], set[str]]:
    """Adjust lots for share-count changes; return symbols needing a CHECK."""
    out: list[Lot] = []
    check: set[str] = set()
    for lt in lots:
        factor = 1.0
        for a in adjustments:
            if a.symbol != lt.symbol or not (lt.buy_date < a.ex_date <= as_of):
                continue
            if a.kind == "share_count":
                if not a.factor > 0:
                    log.warning("ignoring non-positive factor for %s on %s", a.symbol, a.ex_date)
                    continue
                factor *= a.factor
            elif a.kind == "other" and a.ex_date == as_of:
                check.add(lt.symbol)
        if factor == 1.0:
            out.append(lt)
            continue
        out.append(
            Lot(
                lt.symbol,
                lt.buy_date,
                round(lt.buy_price * factor, 4),
                # round() is round-half-even; never let a holding shrink to zero shares
                max(1, round(lt.quantity / factor)),
                None if lt.stop_loss is None else round(lt.stop_loss * factor, 4),
                lt.notes,
                lt.raw_price if lt.raw_price is not None else lt.buy_price,
                lt.raw_quantity if lt.raw_quantity is not None else lt.quantity,
            )
        )
    return out, check


def aggregate(lots: list[Lot]) -> list[Position]:
    by_symbol: dict[str, list[Lot]] = {}
    for lt in lots:
        by_symbol.setdefault(lt.symbol, []).append(lt)
    positions: list[Position] = []
    for symbol, group in by_symbol.items():
        identities: dict[tuple[date, float], int] = {}
        for lt in group:
            rp = lt.raw_price if lt.raw_price is not None else lt.buy_price
            rq = lt.raw_quantity if lt.raw_quantity is not None else lt.quantity
            identities[(lt.buy_date, rp)] = identities.get((lt.buy_date, rp), 0) + rq
        qty = sum(lt.quantity for lt in group)
        avg = sum(lt.buy_price * lt.quantity for lt in group) / qty
        stops = [lt.stop_loss for lt in group if lt.stop_loss is not None]
        notes = "; ".join(lt.notes for lt in group if lt.notes)
        positions.append(
            Position(
                symbol=symbol,
                quantity=qty,
                avg_price=avg,
                first_buy_date=min(lt.buy_date for lt in group),
                stop_loss=max(stops) if stops else None,
                notes=notes,
                lot_identities=identities,
                latest_buy_date=max(lt.buy_date for lt in group),
            )
        )
    return positions


class GithubFiles:
    def __init__(self, repo: str, ref: str, token: str, client: httpx.Client | None = None) -> None:
        self._repo = repo
        self._ref = ref
        self._token = token
        self._client = client or httpx.Client(timeout=GITHUB_TIMEOUT)

    @property
    def label(self) -> str:
        """``owner/repo@ref`` for logs (never the token)."""
        return f"{self._repo}@{self._ref}"

    def get(self, path: str) -> str | None:
        """File text, or None on 404, any non-200 status or transport error."""
        url = f"https://api.github.com/repos/{self._repo}/contents/{path}"
        try:
            resp = self._client.get(
                url,
                params={"ref": self._ref},
                headers={
                    "Accept": "application/vnd.github.raw",
                    "Authorization": f"Bearer {self._token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=GITHUB_TIMEOUT,
            )
        except httpx.HTTPError as e:
            log.warning("github fetch of %s failed: %s", path, type(e).__name__)
            return None
        if resp.status_code != 200:
            log.warning("github fetch of %s returned HTTP %s", path, resp.status_code)
            return None
        return decode_text(resp.content)


def fetch_input(
    name: str,
    github: GithubFiles | None,
    store: Store,
    local_dir: Path | None,
    write_cache: bool = True,
) -> tuple[str | None, str]:
    """Precedence: local_dir -> github -> cached last-good copy -> missing."""
    if local_dir is not None:
        p = Path(local_dir) / name
        if p.is_file():
            return decode_text(p.read_bytes()), "local"
    key = f"inputs/{name}"
    if github is not None:
        text = github.get(name)
        if text is not None:
            if write_cache:
                try:
                    store.write_bytes(key, text.encode("utf-8"), content_type="text/plain")
                except Exception as e:  # cache is best-effort
                    log.warning("could not cache %s: %s", key, type(e).__name__)
            return text, "github"
    cached = store.read_bytes(key)
    if cached is not None:
        return decode_text(cached), "cache"
    return None, "missing"
