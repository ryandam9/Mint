import json
from datetime import date

import pandas as pd

from mint.calendar import Calendar
from mint.history import (
    Adjustment,
    append_day,
    backfill,
    fill_gaps,
    gap_symbols_for,
    load_adjustments,
    load_history,
    load_index_history,
    merge_adjustments,
    nifty_return,
    save_adjustments,
)
from mint.runs import write_backfill_snapshot
from mint.store import LocalStore

CAL = Calendar(frozenset(), frozenset())
MON, TUE, WED, THU = date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)


def day_df(d, rows):
    """rows: {symbol: (prev_close, close)} (+ optional series)."""
    recs = []
    for sym, v in rows.items():
        prev, close = v[0], v[1]
        series = v[2] if len(v) > 2 else "EQ"
        recs.append(
            dict(
                symbol=sym,
                series=series,
                date=pd.Timestamp(d),
                prev_close=prev,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=100.0,
                turnover_lacs=1.0,
                trades=10.0,
                deliv_qty=50.0,
                deliv_pct=50.0,
            )
        )
    return pd.DataFrame(recs)


def build(*days):
    out = None
    for d, rows in days:
        df = day_df(d, rows)
        out = df if out is None else pd.concat([out, df], ignore_index=True)
    return out


def test_append_day_adds_rows():
    h = build((MON, {"AAA": (99, 100)}), (TUE, {"AAA": (100, 101)}))
    h, adj, issues = append_day(h, day_df(WED, {"AAA": (101, 102)}), 400, set())
    assert len(h) == 3 and adj == [] and issues == []
    assert list(h.sort_values(["symbol", "date"]).index) == list(h.index)


def test_append_day_idempotent():
    h = build((MON, {"AAA": (99, 100)}))
    h, _, _ = append_day(h, day_df(TUE, {"AAA": (100, 101)}), 400, set())
    h, _, _ = append_day(h, day_df(TUE, {"AAA": (100, 105)}), 400, set())
    assert len(h) == 2
    assert h[h.date == pd.Timestamp(TUE)].close.iloc[0] == 105


def test_drops_other_series():
    h = build((MON, {"AAA": (99, 100)}))
    h, _, _ = append_day(h, day_df(TUE, {"AAA": (100, 101), "BBB": (5, 5, "N1")}), 400, set())
    assert set(h.symbol) == {"AAA"}


def test_split_adjusts_history():
    h = build((MON, {"AAA": (1000, 1000)}), (TUE, {"AAA": (1000, 1010)}))
    h, adj, issues = append_day(h, day_df(WED, {"AAA": (505, 510)}), 400, set())
    a = h[h.symbol == "AAA"].sort_values("date")
    assert list(a.close[:2]) == [500, 505]
    assert list(a.volume[:2]) == [200, 200]
    assert list(a.deliv_qty[:2]) == [100, 100]
    assert adj == [Adjustment("AAA", WED, 0.5, "share_count")]
    assert issues == []


def test_small_gap_not_adjusted():
    h = build((MON, {"AAA": (1000, 1010)}))
    h, adj, _ = append_day(h, day_df(TUE, {"AAA": (1005, 1006)}), 400, set())
    assert adj == [] and h.close.iloc[0] == 1010


def test_missing_session_no_inference():
    h = build((MON, {"AAA": (1000, 1000)}), (TUE, {"AAA": (1000, 1000)}))
    h, adj, issues = append_day(h, day_df(THU, {"AAA": (1120, 1125)}), 400, {"AAA"})
    assert adj == []
    assert len(issues) == 1 and issues[0].symbol == "AAA" and issues[0].day == THU
    assert "missing session" in issues[0].message
    assert list(h[h.date < pd.Timestamp(THU)].close) == [1000, 1000]


def test_gap_symbols_for():
    h = build((MON, {"AAA": (1, 1), "BBB": (1, 1)}), (TUE, {"AAA": (1, 1)}))
    # Wed unfetchable: AAA last stored Tue (<Wed<Thu) spans it, BBB last stored Mon spans it too
    assert gap_symbols_for(h, THU, [WED]) == {"AAA", "BBB"}
    # gap before everything stored for AAA but after BBB's last date
    assert gap_symbols_for(h, THU, [TUE]) == {"BBB"}
    assert gap_symbols_for(h, THU, []) == set()


def test_symbol_absent_some_sessions_is_not_a_gap():
    h = build((MON, {"AAA": (1000, 1000), "BBB": (50, 50)}))
    # Tue: BBB doesn't trade. Wed: BBB prev_close = last traded close (Mon's) -> no change
    h, _, _ = append_day(h, day_df(TUE, {"AAA": (1000, 1000)}), 400, set())
    h, adj, issues = append_day(h, day_df(WED, {"AAA": (1000, 1000), "BBB": (50, 51)}), 400, set())
    assert adj == [] and issues == []


class FakeArchive:
    def __init__(self, days, index=None):
        self.days = days  # date -> DataFrame
        self.index = index or {}
        self.calls = []

    def bhavcopy(self, d):
        self.calls.append(d)
        if d not in self.days:
            return None
        return _bhav_bytes(self.days[d])

    def index_close(self, d):
        if d not in self.index:
            return None
        return _index_bytes(d, self.index[d])


def _bhav_bytes(df):
    out = pd.DataFrame(
        {
            "SYMBOL": df.symbol,
            " SERIES": df.series,
            "DATE1": df.date.dt.strftime("%d-%b-%Y"),
            "PREV_CLOSE": df.prev_close,
            "OPEN_PRICE": df.open,
            "HIGH_PRICE": df.high,
            "LOW_PRICE": df.low,
            "CLOSE_PRICE": df.close,
            "TTL_TRD_QNTY": df.volume,
            "TURNOVER_LACS": df.turnover_lacs,
            "NO_OF_TRADES": df.trades,
            "DELIV_QTY": df.deliv_qty,
            "DELIV_PER": df.deliv_pct,
        }
    )
    return out.to_csv(index=False).encode()


def _index_bytes(d, close):
    rows = [
        ("Nifty 50", close),
        ("Nifty Bank", close * 2),
    ]
    lines = ["Index Name,Index Date,Closing Index Value,Change(%)"]
    for n, c in rows:
        lines.append(f"{n},{d:%d-%m-%Y},{c},0.1")
    return "\n".join(lines).encode()


def test_fill_gaps_fetches_missing():
    h = build((MON, {"AAA": (99, 100)}), (TUE, {"AAA": (100, 101)}))
    arch = FakeArchive({WED: day_df(WED, {"AAA": (101, 102)})})
    r = fill_gaps(h, arch, CAL, WED, 400)
    h2, adj, issues, gaps = r.history, r.adjustments, r.issues, r.gaps
    assert gaps == [] and issues == [] and adj == []
    assert sorted(h2.date.unique()) == [pd.Timestamp(d) for d in (MON, TUE, WED)]
    # then appending Thu has no issue
    h3, adj, issues = append_day(
        h2, day_df(THU, {"AAA": (102, 103)}), 400, gap_symbols_for(h2, THU, gaps)
    )
    assert issues == [] and adj == []


def test_fill_gaps_records_unfetchable():
    h = build((MON, {"AAA": (99, 100)}))
    arch = FakeArchive({WED: day_df(WED, {"AAA": (120, 121)})})  # Tue missing
    r = fill_gaps(h, arch, CAL, WED, 400)
    h2, adj, issues, gaps = r.history, r.adjustments, r.issues, r.gaps
    assert gaps == [TUE]
    assert adj == [] and len(issues) == 1  # AAA 100 -> prev 120 spans the missing Tue
    assert len(h2) == 2


def test_cash_dividend_no_change():
    h = build((MON, {"AAA": (1000, 1000)}))
    h, adj, issues = append_day(h, day_df(TUE, {"AAA": (1000, 990)}), 400, set())
    assert adj == [] and issues == []


def test_non_ratio_adjustment_is_other():
    others = {f"S{i}": (50, 50) for i in range(40)}
    h = build((MON, {"AAA": (1000, 1000), **others}))
    h, adj, _ = append_day(h, day_df(TUE, {"AAA": (930, 931), **others}), 400, set())
    assert adj == [Adjustment("AAA", TUE, 0.93, "other")]
    assert abs(h[h.date == pd.Timestamp(MON)].close.iloc[0] - 930) < 1e-9


def test_rerun_after_split_idempotent():
    h0 = build((MON, {"AAA": (1000, 1000)}), (TUE, {"AAA": (1000, 1010)}))
    d3 = day_df(WED, {"AAA": (505, 510)})
    h, adj1, _ = append_day(h0, d3, 400, set())
    # replay on the already-adjusted history: nothing new is inferred
    h, adj2, _ = append_day(h, d3, 400, set())
    assert adj2 == []
    a = h[h.symbol == "AAA"].sort_values("date")
    assert list(a.close) == [500, 505, 510]
    # replay on the original pre-split history (e.g. a crashed run): same result, one record
    h_again, adj3, _ = append_day(h0, d3, 400, set())
    assert merge_adjustments(adj1, adj3) == adj1
    assert h_again.equals(h)


def test_nifty_return():
    dates = CAL.sessions_between(date(2026, 10, 1), date(2026, 11, 20))[:22]
    closes = [100.0] * 21 + [110.0]
    ih = pd.DataFrame({"date": pd.to_datetime(dates), "close": closes})
    assert abs(nifty_return(ih, dates[-1]) - 0.10) < 1e-9
    assert nifty_return(ih, dates[-1], calendar=CAL) is not None
    stale = dates[-1]
    # 3 sessions later -> stale
    later = CAL.sessions_between(stale, date(2026, 12, 31))[3]
    assert nifty_return(ih, later, calendar=CAL) is None
    assert nifty_return(ih.iloc[:5], dates[4]) is None


def test_keep_days_trims():
    days = [date(2026, 11, 16) + pd.Timedelta(days=i).to_pytimedelta() for i in range(5)]
    h = None
    for d in days:
        h, _, _ = append_day(
            h if h is not None else load_history_empty(), day_df(d, {"AAA": (10, 10)}), 3, set()
        )
    assert sorted(h.date.unique()) == [pd.Timestamp(d) for d in days[-3:]]


def load_history_empty():
    from mint.history import empty_history

    return empty_history()


def test_backfill_skips_404s():
    sessions = CAL.sessions_between(date(2026, 11, 16), date(2026, 11, 27))  # 10 sessions
    skip = sessions[4]
    days, index = {}, {}
    for i, d in enumerate(sessions):
        if d == skip:
            continue
        days[d] = day_df(d, {"AAA": (100 + i - 1, 100 + i)})
        index[d] = 20000 + i
    arch = FakeArchive(days, index)
    h, adj, ih = backfill(arch, sessions[-1], 10, CAL)
    assert len(h) == 9 and adj == []
    assert list(ih.columns) == ["date", "close"] and len(ih) == 9


def test_backfill_detects_split_and_snapshot(tmp_path):
    sessions = CAL.sessions_between(date(2026, 11, 23), date(2026, 11, 27))
    days = {
        sessions[0]: day_df(sessions[0], {"AAA": (1000, 1000)}),
        sessions[1]: day_df(sessions[1], {"AAA": (1000, 1000)}),
        sessions[2]: day_df(sessions[2], {"AAA": (500, 505)}),
    }
    arch = FakeArchive(days, {d: 1.0 for d in days})
    h, adj, ih = backfill(arch, sessions[2], 3, CAL)
    assert adj == [Adjustment("AAA", sessions[2], 0.5, "share_count")]
    assert list(h.sort_values("date").close) == [500, 500, 505]
    store = LocalStore(tmp_path)
    write_backfill_snapshot(store, sessions[2], h, adj, ih)
    cur = json.loads(store.read_bytes("current.json"))
    assert cur == {
        "date": "2026-11-25",
        "prefix": "snapshots/2026-11-25/backfill/",
        "previous_date": None,
        "previous_prefix": None,
    }
    assert len(load_history(store, cur["prefix"])) == 3
    assert load_adjustments(store, cur["prefix"]) == adj
    assert len(load_index_history(store, cur["prefix"])) == 3


def test_roundtrip_empty(tmp_path):
    s = LocalStore(tmp_path)
    assert load_history(s, "p/").empty and "symbol" in load_history(s, "p/").columns
    assert load_adjustments(s, "p/") == []
    assert load_index_history(s, "p/").empty
    save_adjustments(s, "p/", [Adjustment("X", MON, 0.5, "other")])
    assert load_adjustments(s, "p/") == [Adjustment("X", MON, 0.5, "other")]


def test_split_with_integer_columns():
    # Real bhavcopy parses volume/trades as int64; adjusting must not fail on dtype.
    d1 = day_df(MON, {"AAA": (1000, 1000)})
    for c in ("volume", "deliv_qty", "trades"):
        d1[c] = 7
        d1[c] = d1[c].astype("int64")
    assert d1["volume"].dtype == "int64"
    h, _, _ = append_day(load_history_empty(), d1, 400, set())
    h, adj, _ = append_day(h, day_df(TUE, {"AAA": (667, 668)}), 400, set())
    assert len(adj) == 1 and abs(h[h.date == pd.Timestamp(MON)].volume.iloc[0] - 7 / 0.667) < 1e-6


def test_stale_file_on_holiday_is_skipped_not_a_gap():
    class Stale(FakeArchive):
        def bhavcopy(self, d):
            return super().bhavcopy(d if d in self.days else MON)

    h = build((MON, {"AAA": (99, 100)}))
    arch = Stale({MON: day_df(MON, {"AAA": (99, 100)}), WED: day_df(WED, {"AAA": (100, 101)})})
    r = fill_gaps(h, arch, CAL, WED, 400)  # Tue serves Mon's file again
    assert r.gaps == [] and r.adjustments == [] and len(r.history) == 2
    assert r.stale == [TUE]
    assert len(backfill(arch, WED, 2, CAL)[0]) == 2


def test_upto_stale_reported_unavailable():
    class Stale(FakeArchive):
        def bhavcopy(self, d):
            return super().bhavcopy(d if d in self.days else TUE)

    h = build((MON, {"AAA": (99, 100)}), (TUE, {"AAA": (100, 101)}))
    arch = Stale({TUE: day_df(TUE, {"AAA": (100, 101)})})
    r = fill_gaps(h, arch, CAL, WED, 400)
    assert r.stale == [WED] and len(r.history) == 2  # upto not published yet


SAT, SUN = date(2026, 11, 28), date(2026, 11, 29)
FRI, MON2 = date(2026, 11, 27), date(2026, 11, 30)


def _weekend_archive():
    """Fri, unlisted Sunday (Muhurat-like), Mon. Other days (Sat) serve Fri's file again."""

    class A(FakeArchive):
        def bhavcopy(self, d):
            return super().bhavcopy(d if d in self.days else FRI)

    rows = {f"S{i}": (100, 100) for i in range(20)}
    return A(
        {
            FRI: day_df(FRI, {k: (v[0], 100) for k, v in rows.items()}),
            SUN: day_df(SUN, {k: (100, 103) for k in rows}),
            MON2: day_df(MON2, {k: (103, 104) for k in rows}),
        },
        {FRI: 1.0, SUN: 2.0, MON2: 3.0},
    )


def test_fill_gaps_discovers_unlisted_sunday():
    arch = _weekend_archive()
    h = build((date(2026, 11, 26), {f"S{i}": (100, 100) for i in range(20)}))
    r = fill_gaps(h, arch, CAL, MON2, 400)
    assert r.unlisted == [SUN] and r.adjustments == [] and r.issues == []
    assert r.stale == [] and r.gaps == []
    assert pd.Timestamp(SUN) in set(r.history.date)


def test_backfill_discovers_unlisted_sunday_and_counts_accepted():
    notices: list[str] = []
    h, adj, ih = backfill(_weekend_archive(), MON2, 3, CAL, notices=notices)
    assert adj == [] and h.date.nunique() == 3
    assert notices == [f"unlisted session found: {SUN} - add to extra_sessions"]
    assert len(ih) == 3  # index fetched for the unlisted session too


def test_market_wide_mismatch_suppresses_other_adjustments():
    rows = {f"S{i}": (100, 100) for i in range(10)}
    h = build((MON, rows))
    day = {k: ((103, 103) if i < 6 else (100, 100)) for i, k in enumerate(rows)}
    h2, adj, issues = append_day(h, day_df(TUE, day), 400, set())
    assert adj == []
    assert sum(1 for i in issues if i.symbol != "*") == 6
    assert sum(1 for i in issues if i.symbol == "*") == 1
    assert list(h2[h2.date == pd.Timestamp(MON)].close) == [100] * 10  # history untouched


def test_market_wide_still_applies_clean_split():
    rows = {f"S{i}": (100, 100) for i in range(10)}
    h = build((MON, rows))
    day = {k: ((103, 103) if i < 6 else (100, 100)) for i, k in enumerate(rows)}
    day["S9"] = (50, 50)  # clean 1:2 split
    _, adj, _ = append_day(h, day_df(TUE, day), 400, set())
    assert adj == [Adjustment("S9", TUE, 0.5, "share_count")]


def test_backfill_fetches_index_when_bhavcopy_404():
    sessions = CAL.sessions_between(date(2026, 11, 16), date(2026, 11, 20))
    days = {d: day_df(d, {"AAA": (100, 100)}) for d in sessions if d != sessions[2]}
    arch = FakeArchive(days, {d: 1.0 for d in sessions})
    h, _, ih = backfill(arch, sessions[-1], 5, CAL)
    assert h.date.nunique() == 4 and len(ih) == 5
