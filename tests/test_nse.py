from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import pytest
from click.testing import CliRunner

from mint.nse import (
    NseArchive,
    NseUnavailable,
    parse_bhavcopy,
    parse_index_close,
    parse_industry_list,
    parse_surveillance,
)

FIX = Path(__file__).parent / "fixtures"


def _read(name: str) -> bytes:
    return (FIX / name).read_bytes()


def test_parse_bhavcopy_real_header():
    df = parse_bhavcopy(_read("sec_bhavdata_full_27112026_head.csv"))
    assert list(df.columns) == [
        "symbol", "series", "date", "prev_close", "open", "high", "low", "close",
        "volume", "turnover_lacs", "trades", "deliv_qty", "deliv_pct",
    ]  # fmt: skip
    infy = df[df.symbol == "INFY"].iloc[0]
    assert infy.close == 1151.30
    assert infy.deliv_pct == 58.83
    assert infy.volume == 10015114
    assert infy.series == "EQ"
    assert infy.date == pd.Timestamp("2026-11-27")
    assert str(df.date.dtype) == "datetime64[ns]"
    be = df[df.series == "BE"].iloc[0]
    assert pd.isna(be.deliv_pct) and pd.isna(be.deliv_qty)


def test_parse_index_close():
    df = parse_index_close(_read("ind_close_all_27112026_head.csv"))
    assert list(df.columns) == ["index_name", "date", "close", "pct_change"]
    row = df[df.index_name == "Nifty 50"].iloc[0]
    assert row.close == 25607.2
    assert row["pct_change"] == -1.07
    assert row.date == pd.Timestamp("2026-11-27")


def test_parse_industry_list():
    m = parse_industry_list(_read("ind_niftytotalmarket_list_head.csv"))
    assert m["360ONE"] == "Financial Services"


def _archive(handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return NseArchive(client=client, min_interval_s=0, sleep=lambda s: None, **kw)


def test_bhavcopy_url_format_and_headers():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=b"x")

    assert _archive(handler).bhavcopy(date(2026, 11, 27)) == b"x"
    req = seen[0]
    assert req.url.path == "/products/content/sec_bhavdata_full_27112026.csv"
    assert req.url.host == "nsearchives.nseindia.com"
    assert "Mozilla" in req.headers["user-agent"]
    assert req.headers["referer"] == "https://www.nseindia.com/"


def test_other_urls():
    paths = []

    def handler(req):
        paths.append(req.url.path)
        return httpx.Response(200, content=b"x")

    a = _archive(handler)
    a.index_close(date(2026, 11, 27))
    a.industry_list()
    assert paths == [
        "/content/indices/ind_close_all_27112026.csv",
        "/content/indices/ind_niftytotalmarket_list.csv",
    ]


def test_bhavcopy_404_returns_none():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(404)

    assert _archive(handler).bhavcopy(date(2026, 11, 27)) is None
    assert len(calls) == 1


def test_503_three_times_raises():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(NseUnavailable):
        _archive(handler).bhavcopy(date(2026, 11, 27))
    assert len(calls) == 3


def test_retry_then_success_and_timeout():
    n = []

    def handler(req):
        n.append(1)
        if len(n) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, content=b"ok")

    assert _archive(handler).industry_list() == b"ok"
    assert len(n) == 2


def test_surveillance_default_url():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, content=b"a")

    assert _archive(handler).surveillance(date(2026, 11, 27)) == b"a"
    assert seen == ["/content/cm/REG_IND271126.csv"]


def test_surveillance_404_is_none():
    assert _archive(lambda req: httpx.Response(404)).surveillance(date(2026, 11, 27)) is None


def test_surveillance_override_template():
    def handler(req):
        assert str(req.url) == "https://example.com/x/REG_IND271126.csv"
        return httpx.Response(200, content=b"a")

    arch = _archive(handler, surveillance_url="https://example.com/x/REG_IND{ddmmyy}.csv")
    assert arch.surveillance(date(2026, 11, 27)) == b"a"


def test_parse_surveillance_fixture():
    assert parse_surveillance(_read("REG_IND271126_head.csv")) == {
        "21STCENMGM",  # ESM
        "AGSTRA",  # GSM (stage 0)
        "AAATECH",  # Long Term ASM
        "AGIIL",  # Short Term ASM
        "ABMINTLLTD",  # ESM
    }


def test_parse_surveillance_tolerates_whitespace_and_ragged_rows():
    data = b"Symbol , GSM , ESM \n a ,100,100,extra\nB, 3 ,100\nC,,\n"
    assert parse_surveillance(data) == {"B"}


def test_parse_surveillance_missing_columns_raises():
    with pytest.raises(ValueError):
        parse_surveillance(b"Symbol,Other\nA,1\n")


def test_probe_cli(monkeypatch):
    from mint import cli

    class Fake:
        def __init__(self, *a, **k):
            pass

        def bhavcopy(self, d):
            return _read("sec_bhavdata_full_27112026_head.csv")

        def index_close(self, d):
            return None

        def industry_list(self):
            return _read("ind_niftytotalmarket_list_head.csv")

        def surveillance(self, d):
            return _read("REG_IND271126_head.csv")

    monkeypatch.setattr(cli, "NseArchive", Fake)
    res = CliRunner().invoke(cli.main, ["probe", "--date", "2026-11-27"])
    assert res.exit_code == 0, res.output
    assert "bhavcopy 200" in res.output
    assert "index_close 404" in res.output
    assert "surveillance 200" in res.output
    assert res.output.strip().splitlines()[-1].endswith(" 5")

    class NoBhav(Fake):
        def bhavcopy(self, d):
            return None

    monkeypatch.setattr(cli, "NseArchive", NoBhav)
    assert CliRunner().invoke(cli.main, ["probe", "--date", "2026-11-27"]).exit_code == 2
