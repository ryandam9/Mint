"""NSE archive client and CSV parsers (read-only, public archive files)."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable
from datetime import date

import httpx
import pandas as pd

BASE_URL = "https://nsearchives.nseindia.com"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://www.nseindia.com/",
    "Accept": "*/*",
}
ATTEMPTS = 3
BACKOFF_S = 1.0


class NseUnavailable(Exception):
    """NSE archive could not be fetched (5xx, timeout or unexpected status)."""


class NseArchive:
    def __init__(
        self,
        client: httpx.Client | None = None,
        base_url: str = BASE_URL,
        min_interval_s: float = 0.3,
        timeout_s: float = 30.0,
        surveillance_url: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        backoff_s: float = BACKOFF_S,
    ) -> None:
        self._client = client or httpx.Client(headers=HEADERS, follow_redirects=True)
        self._base_url = base_url.rstrip("/")
        self._min_interval_s = min_interval_s
        self._timeout_s = timeout_s
        self._surveillance_url = surveillance_url
        self._sleep = sleep
        self._backoff_s = backoff_s
        self._last_request = float("-inf")

    def _get(self, url: str) -> bytes | None:
        last: Exception | None = None
        for attempt in range(ATTEMPTS):
            if attempt:
                self._sleep(self._backoff_s * 2 ** (attempt - 1))
            wait = self._min_interval_s - (time.monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
            self._last_request = time.monotonic()
            try:
                resp = self._client.get(url, headers=HEADERS, timeout=self._timeout_s)
            except httpx.TransportError as e:  # includes timeouts
                last = e
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code >= 500:
                last = NseUnavailable(f"HTTP {resp.status_code} for {url}")
                continue
            if resp.status_code != 200:
                raise NseUnavailable(f"HTTP {resp.status_code} for {url}")
            return resp.content
        raise NseUnavailable(f"giving up on {url} after {ATTEMPTS} attempts: {last}")

    def bhavcopy(self, d: date) -> bytes | None:
        return self._get(f"{self._base_url}/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv")

    def index_close(self, d: date) -> bytes | None:
        return self._get(f"{self._base_url}/content/indices/ind_close_all_{d:%d%m%Y}.csv")

    def industry_list(self) -> bytes | None:
        return self._get(f"{self._base_url}/content/indices/ind_niftytotalmarket_list.csv")

    def surveillance(self, d: date) -> bytes | None:
        """Daily REG_IND file (GSM/ASM/ESM flags); ``surveillance_url`` may override it."""
        template = self._surveillance_url or f"{self._base_url}/content/cm/REG_IND{{ddmmyy}}.csv"
        return self._get(template.replace("{ddmmyy}", f"{d:%d%m%y}"))


_BHAV_COLS = {
    "SYMBOL": "symbol",
    "SERIES": "series",
    "DATE1": "date",
    "PREV_CLOSE": "prev_close",
    "OPEN_PRICE": "open",
    "HIGH_PRICE": "high",
    "LOW_PRICE": "low",
    "CLOSE_PRICE": "close",
    "TTL_TRD_QNTY": "volume",
    "TURNOVER_LACS": "turnover_lacs",
    "NO_OF_TRADES": "trades",
    "DELIV_QTY": "deliv_qty",
    "DELIV_PER": "deliv_pct",
}
_BHAV_NUMERIC = (
    "prev_close open high low close volume turnover_lacs trades deliv_qty deliv_pct".split()
)


def _read_csv(data: bytes) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(data), dtype=str, skipinitialspace=True, encoding="utf-8-sig")
    df.columns = [str(c).strip() for c in df.columns]
    for c in df.columns:
        df[c] = df[c].str.strip()
    return df


def parse_bhavcopy(data: bytes) -> pd.DataFrame:
    df = _read_csv(data)[list(_BHAV_COLS)].rename(columns=_BHAV_COLS)
    df["date"] = pd.to_datetime(df["date"], format="%d-%b-%Y").astype("datetime64[ns]")
    for c in _BHAV_NUMERIC:
        df[c] = pd.to_numeric(df[c].replace("-", pd.NA), errors="coerce")
    return df


def parse_index_close(data: bytes) -> pd.DataFrame:
    raw = _read_csv(data)
    out = pd.DataFrame(
        {
            "index_name": raw["Index Name"],
            "date": pd.to_datetime(raw["Index Date"], format="%d-%m-%Y").astype("datetime64[ns]"),
            "close": pd.to_numeric(raw["Closing Index Value"], errors="coerce"),
            "pct_change": pd.to_numeric(raw["Change(%)"], errors="coerce"),
        }
    )
    return out


def parse_industry_list(data: bytes) -> dict[str, str]:
    df = _read_csv(data)
    return dict(zip(df["Symbol"], df["Industry"], strict=True))


# Header names of the measures that exclude a stock; value 100 = not under the measure.
_SURVEILLANCE_COLS = (
    "gsm",
    "long_term_additional_surveillance_measure",
    "short_term_additional_surveillance_measure",
    "esm",
)


def parse_surveillance(data: bytes) -> set[str]:
    """Symbols under GSM, Long/Short Term ASM or ESM in a REG_IND file.

    Raises ValueError when the file has no Symbol column or none of the measure columns.
    """
    from mint.inputs import decode_text  # local: inputs -> history -> nse cycle

    rows = csv.reader(io.StringIO(decode_text(data)))
    header = next(rows, None)
    if header is None:
        raise ValueError("empty surveillance file")
    names = [h.strip().lower() for h in header]
    if "symbol" not in names:
        raise ValueError("no Symbol column")
    sym = names.index("symbol")
    cols = [i for i, n in enumerate(names) if n.startswith(_SURVEILLANCE_COLS)]
    if not cols:
        raise ValueError("no GSM/ASM/ESM columns")
    out: set[str] = set()
    for row in rows:  # rows may be longer or shorter than the header
        if len(row) <= sym or not row[sym].strip():
            continue
        if any(i < len(row) and row[i].strip() not in ("", "100") for i in cols):
            out.add(row[sym].strip().upper())
    return out
