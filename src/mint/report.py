"""Daily report: subject line, HTML (Jinja2) and plain-text rendering."""

from __future__ import annotations

import math
from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from jinja2 import Environment, PackageLoader, select_autoescape

from mint.models import DailyResult, HoldingVerdict

FOOTER = "Advisory only — for personal use. You make every decision."
VERDICT_ORDER = ["EXIT", "CHECK", "WATCH", "NO DATA", "BOOK PARTIAL", "HOLD"]
SUBJECT_VERDICTS = ["EXIT", "CHECK", "WATCH", "NO DATA"]
STOP_IN_SUMMARY = {"EXIT", "WATCH", "CHECK"}
ISSUES_SHOWN = 3
# verdict -> (background, text colour)
VERDICT_COLOURS = {
    "EXIT": ("#b3261e", "#ffffff"),
    "CHECK": ("#6d4c9f", "#ffffff"),
    "WATCH": ("#f2b01e", "#2b2100"),
    "NO DATA": ("#6b7280", "#ffffff"),
    "BOOK PARTIAL": ("#1f6fb2", "#ffffff"),
    "HOLD": ("#2e7d32", "#ffffff"),
}
SUMMARY_IDEAS = 5
TOP_SETUPS = 20


def _missing(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def inr(x) -> str:
    """Format with Indian digit grouping and 2 decimals: 115130 -> ₹1,15,130.00."""
    if _missing(x):
        return "n/a"
    d = Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    neg = d < 0
    whole, frac = f"{abs(d):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join([*parts, tail])
    return f"{'-' if neg else ''}₹{whole}.{frac}"


def pct(x, signed: bool = True) -> str:
    if _missing(x):
        return "n/a"
    return f"{x:+.1f}%" if signed else f"{x:.1f}%"


def _day(d: date) -> str:
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def sorted_holdings(holdings: list[HoldingVerdict]) -> list[HoldingVerdict]:
    rank = {v: i for i, v in enumerate(VERDICT_ORDER)}
    return sorted(holdings, key=lambda h: (rank.get(h.verdict, len(rank)), h.symbol))


def subject_line(r: DailyResult) -> str:
    parts = ["Mint", _day(r.as_of)]
    counts = Counter(h.verdict for h in r.holdings)
    for v in SUBJECT_VERDICTS:
        if counts[v]:
            parts.append(f"{counts[v]} {v}")
    k = len(r.input_issues)
    if k:
        parts.append(f"{k} input issue{'s' if k != 1 else ''}")
    n = len(r.buy_ideas)
    if n:
        parts.append(f"{n} buy idea{'s' if n != 1 else ''}")
    if len(parts) == 2:
        parts.append("no actions")
    return " · ".join(parts)


def input_issue_lines(r: DailyResult) -> list[str]:
    """One top-of-report line per input file: how many rows were ignored, first few why."""
    by_file: dict[str, list] = {}
    for i in r.input_issues:
        by_file.setdefault(i.file, []).append(i)
    out = []
    for file, issues in by_file.items():
        shown = "; ".join(f"line {i.line}: {i.message}" for i in issues[:ISSUES_SHOWN])
        more = "; …" if len(issues) > ISSUES_SHOWN else ""
        out.append(f"{file}: {len(issues)} row(s) ignored — {shown}{more}")
    return out


def _summary_stop(h: HoldingVerdict) -> str:
    """``stop ₹x`` for the action verdicts' summary line, else empty."""
    if h.verdict in STOP_IN_SUMMARY and not _missing(h.stop):
        return f"stop {inr(h.stop)}"
    return ""


def _history_line(r: DailyResult) -> str:
    d = r.history_start
    if d is None:
        return ""
    return (
        f"Price history from {d.day} {d.strftime('%b %Y')} — for a split/bonus before this "
        "date, enter post-action buy price and quantity in holdings.csv."
    )


def _first_reason(h: HoldingVerdict) -> str:
    return h.signals[0].reason if h.signals else ""


def _was(h: HoldingVerdict) -> str:
    if h.previous_verdict and h.previous_verdict != h.verdict:
        return f"was {h.previous_verdict}"
    return ""


def _market_line(r: DailyResult) -> str:
    m = r.market
    nifty = (
        f"Nifty {m.nifty_close:,.2f} ({pct(m.nifty_pct)})"
        if not _missing(m.nifty_close)
        else "Nifty n/a"
    )
    line = f"{nifty} · {m.advances} up / {m.declines} down"
    if m.strong_industries:
        line += " · strong: " + ", ".join(m.strong_industries)
    if m.weak_industries:
        line += " · weak: " + ", ".join(m.weak_industries)
    return line


_env = Environment(
    loader=PackageLoader("mint", "templates"),
    autoescape=select_autoescape(["html", "j2"]),
    trim_blocks=True,
    lstrip_blocks=True,
)
_env.globals.update(inr=inr, pct=pct, colours=VERDICT_COLOURS)


def render_text(r: DailyResult, subject: str) -> str:
    holdings = sorted_holdings(r.holdings)
    out = [subject, "", _market_line(r)]
    top = [*input_issue_lines(r), *r.warnings]
    if top:
        out += ["", *[f"! {w}" for w in top]]
    out += ["", "YOUR HOLDINGS"]
    if not holdings:
        out.append("(none)")
    for h in holdings:
        was = f" ({_was(h)})" if _was(h) else ""
        stop = f" {_summary_stop(h)}" if _summary_stop(h) else ""
        reason = f" - {_first_reason(h)}" if _first_reason(h) else ""
        out.append(f"{h.verdict} {h.symbol} {pct(h.pnl_pct)}{was}{stop}{reason}")
    out += ["", "BUY IDEAS"]
    if not r.buy_ideas:
        out.append("(none)")
    for i in r.buy_ideas[:SUMMARY_IDEAS]:
        why = f" - {i.reasons[0]}" if i.reasons else ""
        out.append(
            f"{i.symbol} entry {inr(i.entry_low)}-{inr(i.entry_high)} "
            f"SL {inr(i.stop)} target {inr(i.target)}{why}"
        )
    out += ["", "=" * 30, "FULL REPORT", "", "HOLDINGS DETAIL"]
    for h in holdings:
        out.append(
            f"{h.verdict} {h.symbol} {_was(h)} close {inr(h.close)} P&L {pct(h.pnl_pct)} "
            f"stop {inr(h.stop)} qty {h.quantity} avg {inr(h.avg_price)}"
        )
        out += [f"  - [{s.strength}] {s.reason}" for s in h.signals]
    out += ["", f"TOP {TOP_SETUPS} SETUPS"]
    for i in r.top_setups[:TOP_SETUPS]:
        out.append(
            f"{i.symbol} ({i.industry}) score {i.score:.0f} close {inr(i.close)} "
            f"entry {inr(i.entry_low)}-{inr(i.entry_high)} SL {inr(i.stop)} "
            f"target {inr(i.target)}: {'; '.join(i.reasons)}"
        )
    out += ["", "UNUSUAL ACTIVITY"]
    for u in r.unusual:
        out.append(
            f"{u.symbol} ({u.industry}) volume {u.volume_multiple:.1f}x "
            f"delivery {u.deliv_pct:.0f}% change {pct(u.pct_change)}"
        )
    if r.input_issues:
        out += ["", "INPUT ISSUES"]
        out += [f"{i.file}:{i.line} {i.message}" for i in r.input_issues]
    out += [""]
    if _history_line(r):
        out.append(_history_line(r))
    out.append(FOOTER)
    return "\n".join(out) + "\n"


def render(r: DailyResult) -> tuple[str, str, str]:
    subject = subject_line(r)
    holdings = sorted_holdings(r.holdings)
    html = _env.get_template("report.html.j2").render(
        r=r,
        subject=subject,
        day=_day(r.as_of),
        market_line=_market_line(r),
        holdings=holdings,
        was={h.symbol: _was(h) for h in holdings},
        first_reason={h.symbol: _first_reason(h) for h in holdings},
        summary_stop={h.symbol: _summary_stop(h) for h in holdings},
        issue_lines=input_issue_lines(r),
        history_line=_history_line(r),
        summary_ideas=r.buy_ideas[:SUMMARY_IDEAS],
        setups=r.top_setups[:TOP_SETUPS],
        footer=FOOTER,
    )
    return subject, html, render_text(r, subject)
