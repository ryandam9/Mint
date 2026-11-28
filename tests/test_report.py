from datetime import date

import pytest

from mint.models import (
    BuyIdea,
    DailyResult,
    HoldingVerdict,
    InputIssue,
    MarketOverview,
    Signal,
    UnusualActivity,
)
from mint.report import inr, render, subject_line


def hv(symbol, verdict, prev=None, pnl=5.0, reason="below stop"):
    return HoldingVerdict(
        symbol=symbol,
        verdict=verdict,
        signals=[Signal("s1", "exit", reason), Signal("s2", "warning", "second reason")],
        close=1151.3,
        pnl_pct=pnl,
        stop=1100.0,
        quantity=10,
        avg_price=1000.0,
        previous_verdict=prev,
    )


def idea(sym="ABC"):
    return BuyIdea(sym, 80.0, 100.0, 99.0, 101.0, 94.0, 115.0, ["breakout", "volume"], "IT")


def result(holdings=(), ideas=(), warnings=(), issues=()):
    return DailyResult(
        as_of=date(2026, 11, 27),
        market=MarketOverview(date(2026, 11, 27), 24000.5, 0.8, 1200, 800, ["IT"], ["Metals"]),
        holdings=list(holdings),
        buy_ideas=list(ideas),
        top_setups=list(ideas),
        unusual=[UnusualActivity("XYZ", 4.2, 71.0, 3.5, "Auto")],
        warnings=list(warnings),
        input_issues=list(issues),
    )


def test_subject_counts():
    r = result([hv("A", "EXIT"), hv("B", "WATCH"), hv("C", "HOLD")], [idea(), idea("D"), idea("E")])
    assert subject_line(r) == "Mint · Fri 27 Nov · 1 EXIT · 1 WATCH · 3 buy ideas"


def test_subject_check_and_single_idea():
    r = result([hv("A", "CHECK")], [idea()])
    assert subject_line(r) == "Mint · Fri 27 Nov · 1 CHECK · 1 buy idea"


def test_subject_no_actions():
    assert subject_line(result([hv("C", "HOLD")])) == "Mint · Fri 27 Nov · no actions"


def test_html_summary_order():
    r = result([hv("HOLDSYM", "HOLD"), hv("BPSYM", "BOOK PARTIAL"), hv("EXITSYM", "EXIT")])
    _, html, text = render(r)
    assert html.index("EXITSYM") < html.index("BPSYM") < html.index("HOLDSYM")
    assert text.index("EXITSYM") < text.index("HOLDSYM")


def test_verdict_change_shown():
    _, html, text = render(result([hv("A", "EXIT", prev="WATCH")]))
    assert "was WATCH" in html
    assert "was WATCH" in text


def test_input_issues_rendered():
    r = result(issues=[InputIssue("holdings.csv", 7, "bad <price>")])
    _, html, text = render(r)
    assert "7" in html and "bad &lt;price&gt;" in html
    assert "holdings.csv" in text and "bad <price>" in text and "7" in text


def test_warnings_before_buy_ideas():
    r = result(ideas=[idea("IDEASYM")], warnings=["surveillance lists not checked"])
    _, html, text = render(r)
    assert html.index("surveillance lists") < html.index("IDEASYM")
    assert text.index("surveillance lists") < text.index("IDEASYM")


def test_footer_and_no_script():
    _, html, text = render(result())
    assert "Advisory only — for personal use. You make every decision." in html
    assert "Advisory only — for personal use. You make every decision." in text


def test_escaping():
    r = result([hv("A<b>", "EXIT")])
    _, html, _ = render(r)
    assert "A<b>" not in html


def test_nan_close_renders_na():
    h = HoldingVerdict("N", "NO DATA", [], None, None, None, 5, 100.0, None)
    _, html, text = render(result([h]))
    assert "n/a" in html and "n/a" in text


@pytest.mark.parametrize(
    "x,exp",
    [
        (115130, "₹1,15,130.00"),
        (1151.3, "₹1,151.30"),
        (-1151.3, "-₹1,151.30"),
        (0, "₹0.00"),
        (12345678.9, "₹1,23,45,678.90"),
        (None, "n/a"),
        (float("nan"), "n/a"),
    ],
)
def test_inr_format(x, exp):
    assert inr(x) == exp
