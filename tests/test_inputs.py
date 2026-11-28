from datetime import date

import httpx

from mint.history import Adjustment
from mint.inputs import GithubFiles, adjust_lots, aggregate, fetch_input, parse_holdings
from mint.models import Lot
from mint.store import LocalStore

HDR = "symbol,buy_date,buy_price,quantity,stop_loss,notes\n"
TODAY = date(2026, 11, 28)


def lot(sym="ABC", d=date(2026, 10, 1), p=1000.0, q=10, stop=900.0, notes=""):
    return Lot(sym, d, p, q, stop, notes)


def test_parse_phone_edited_file():
    text = (
        "﻿symbol,buy_date,buy_price,quantity,stop_loss,notes\r\n"
        " tatapower ,2026-11-20,410.5,50,,results play\r\n\r\n"
    )
    lots, issues = parse_holdings(text, {"TATAPOWER"}, today=TODAY)
    assert issues == []
    assert lots == [Lot("TATAPOWER", date(2026, 11, 20), 410.5, 50, None, "results play")]


def test_parse_header_only():
    assert parse_holdings(HDR, {"X"}, today=TODAY) == ([], [])


def test_parse_reports_bad_rows():
    text = (
        HDR
        + "TATAPOWR,2026-11-20,410,5,,\n"
        + "TATAPOWER,2026-11-20,abc,5,,\n"
        + "TATAPOWER,2026-11-20,410,0,,\n"
        + "TATAPOWER,2026-11-20,410,7,,ok\n"
    )
    lots, issues = parse_holdings(text, {"TATAPOWER"}, today=TODAY)
    assert [i.line for i in issues] == [2, 3, 4]
    assert all(i.file == "holdings.csv" for i in issues)
    assert len(lots) == 1 and lots[0].quantity == 7


def test_parse_rejects_fractional_qty_future_date_bad_date():
    text = (
        HDR
        + "A,2026-11-20,10,10.5,,\n"
        + "A,2026-12-20,10,5,,\n"
        + "A,20-11-2026,10,5,,\n"
        + "A,2026-11-20,10,5,x,\n"
    )
    lots, issues = parse_holdings(text, {"A"}, today=TODAY)
    assert lots == []
    assert [i.line for i in issues] == [2, 3, 4, 5]


def test_adjust_lots_after_split():
    adj = [Adjustment("ABC", date(2026, 11, 1), 0.5, "share_count")]
    out, check = adjust_lots([lot()], adj, TODAY)
    assert (out[0].buy_price, out[0].stop_loss, out[0].quantity) == (500.0, 450.0, 20)
    assert check == set()


def test_adjust_lots_before_buy_and_future_unchanged():
    adj = [
        Adjustment("ABC", date(2026, 9, 1), 0.5, "share_count"),
        Adjustment("ABC", date(2026, 12, 1), 0.5, "share_count"),
    ]
    out, _ = adjust_lots([lot()], adj, TODAY)
    assert out == [lot()]


def test_adjust_lots_other_kind_check_only_on_as_of():
    adj = [Adjustment("ABC", TODAY, 0.9, "other")]
    out, check = adjust_lots([lot()], adj, TODAY)
    assert out == [lot()] and check == {"ABC"}
    older = [Adjustment("ABC", date(2026, 11, 1), 0.9, "other")]
    assert adjust_lots([lot()], older, TODAY)[1] == set()
    before_buy = [Adjustment("ABC", TODAY, 0.9, "other")]
    assert adjust_lots([lot(d=date(2026, 11, 28))], before_buy, TODAY)[1] == set()


def test_aggregate_tightest_owner_stop():
    ps = aggregate([lot(stop=380.0), lot(stop=395.0), lot(stop=None)])
    assert ps[0].stop_loss == 395.0


def test_aggregate_two_lots():
    a = lot(d=date(2026, 10, 5), p=100.0, q=10, stop=None, notes="a")
    b = lot(d=date(2026, 9, 1), p=200.0, q=30, stop=None, notes="b")
    (p,) = aggregate([a, b])
    assert (p.quantity, p.avg_price, p.first_buy_date) == (40, 175.0, date(2026, 9, 1))
    assert p.latest_buy_date == date(2026, 10, 5)
    assert p.stop_loss is None and p.notes == "a; b"
    assert p.lot_identities == {(date(2026, 10, 5), 100.0): 10, (date(2026, 9, 1), 200.0): 30}


def _gh(handler):
    c = httpx.Client(transport=httpx.MockTransport(handler))
    return GithubFiles("o/r", "main", "tok", client=c)


def test_github_get():
    seen = {}

    def h(req):
        seen["url"] = str(req.url)
        seen["accept"] = req.headers["accept"]
        return httpx.Response(200, text="hello")

    assert _gh(h).get("holdings.csv") == "hello"
    assert seen["url"] == "https://api.github.com/repos/o/r/contents/holdings.csv?ref=main"
    assert seen["accept"] == "application/vnd.github.raw"


def test_fetch_input_falls_back_to_cache(tmp_path):
    store = LocalStore(tmp_path)
    store.write_bytes("inputs/holdings.csv", b"cached")
    gh = _gh(lambda r: httpx.Response(500))
    assert fetch_input("holdings.csv", gh, store, None) == ("cached", "cache")
    gh404 = _gh(lambda r: httpx.Response(404))
    assert fetch_input("holdings.csv", gh404, store, None) == ("cached", "cache")

    def boom(r):
        raise httpx.ConnectError("x")

    assert fetch_input("holdings.csv", _gh(boom), store, None) == ("cached", "cache")
    assert fetch_input("other.csv", gh, store, None) == (None, "missing")


def test_fetch_input_github_success_writes_cache(tmp_path):
    store = LocalStore(tmp_path)
    gh = _gh(lambda r: httpx.Response(200, text="fresh"))
    assert fetch_input("holdings.csv", gh, store, None) == ("fresh", "github")
    assert store.read_bytes("inputs/holdings.csv") == b"fresh"


def test_fetch_input_no_write_cache(tmp_path):
    store = LocalStore(tmp_path)
    gh = _gh(lambda r: httpx.Response(200, text="fresh"))
    assert fetch_input("holdings.csv", gh, store, None, write_cache=False)[1] == "github"
    assert store.read_bytes("inputs/holdings.csv") is None


def test_fetch_input_local_precedence(tmp_path):
    store = LocalStore(tmp_path / "s")
    (tmp_path / "holdings.csv").write_text("local")
    gh = _gh(lambda r: httpx.Response(200, text="fresh"))
    assert fetch_input("holdings.csv", gh, store, tmp_path) == ("local", "local")
    assert store.read_bytes("inputs/holdings.csv") is None


def test_fetch_input_non_utf8_never_raises(tmp_path):
    store = LocalStore(tmp_path / "s")
    store.write_bytes("inputs/holdings.csv", "notes,caf\xe9".encode("cp1252"))
    text, src = fetch_input("holdings.csv", None, store, None)
    assert src == "cache" and text.startswith("notes,caf")
    (tmp_path / "holdings.csv").write_bytes("a,b\r\n".encode("utf-16"))
    assert fetch_input("holdings.csv", None, store, tmp_path) == ("a,b\r\n", "local")
    (tmp_path / "holdings.csv").write_bytes("caf\xe9".encode("cp1252"))
    assert fetch_input("holdings.csv", None, store, tmp_path)[1] == "local"
    gh = _gh(lambda r: httpx.Response(200, content="x,caf\xe9".encode("cp1252")))
    assert fetch_input("holdings.csv", gh, store, None)[1] == "github"


def test_fetch_input_cache_write_failure_still_returns_text():
    class Bad:
        def read_bytes(self, key):
            return None

        def write_bytes(self, key, data, content_type=""):
            raise OSError("disk")

    gh = _gh(lambda r: httpx.Response(200, text="fresh"))
    assert fetch_input("holdings.csv", gh, Bad(), None) == ("fresh", "github")


def test_adjust_ex_date_equals_buy_date_not_adjusted():
    adj = [Adjustment("ABC", date(2026, 10, 1), 0.5, "share_count")]
    assert adjust_lots([lot()], adj, TODAY)[0] == [lot()]


def test_adjust_cumulative_splits():
    adj = [
        Adjustment("ABC", date(2026, 11, 1), 0.5, "share_count"),
        Adjustment("ABC", date(2026, 11, 10), 0.5, "share_count"),
    ]
    (out,), _ = adjust_lots([lot()], adj, TODAY)
    assert (out.buy_price, out.stop_loss, out.quantity) == (250.0, 225.0, 40)


def test_adjust_ignores_nonpositive_factor_and_quantity_rounding():
    bad = [Adjustment("ABC", date(2026, 11, 1), 0.0, "share_count")]
    assert adjust_lots([lot()], bad, TODAY)[0] == [lot()]
    third = [Adjustment("ABC", date(2026, 11, 1), 1 / 3, "share_count")]
    assert adjust_lots([lot(q=10)], third, TODAY)[0][0].quantity == 30
    two_thirds = [Adjustment("ABC", date(2026, 11, 1), 2 / 3, "share_count")]
    assert adjust_lots([lot(q=5)], two_thirds, TODAY)[0][0].quantity == 8  # 7.5 -> half-even 8


def test_adjust_ex_date_after_as_of_not_applied():
    adj = [Adjustment("ABC", date(2026, 11, 29), 0.5, "share_count")]
    assert adjust_lots([lot()], adj, TODAY)[0] == [lot()]


def test_parse_empty_and_missing_columns():
    assert parse_holdings("", {"A"}, today=TODAY) == ([], [])
    lots, issues = parse_holdings("symbol,qty\nA,1\n", {"A"}, today=TODAY)
    assert lots == [] and len(issues) == 1 and issues[0].line == 1


def test_parse_ignores_comment_lines_and_keeps_line_numbers():
    text = (
        '# Enter buy price and quantity exactly as on your contract note, "before" splits\n'
        "  # indented comment, with, commas\n"
        + HDR
        + "# a comment between rows\n"
        + "NOPE,2026-11-20,410,5,,\n"
        + "TATAPOWER,2026-11-20,410,7,,#not a comment: notes may contain a hash\n"
    )
    lots, issues = parse_holdings(text, {"TATAPOWER"}, today=TODAY)
    assert [(i.line, i.message) for i in issues] == [(5, "unknown symbol 'NOPE'")]
    assert len(lots) == 1 and lots[0].notes == "#not a comment: notes may contain a hash"


def test_repo_holdings_template_parses_clean():
    from pathlib import Path

    text = (Path(__file__).parent.parent / "holdings.csv").read_text()
    assert text.startswith("#")
    assert parse_holdings(text, set(), today=TODAY) == ([], [])
