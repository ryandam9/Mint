import json
from datetime import date

from mint.calendar import Calendar
from mint.config import load_config


def cal(holidays=(), extra=()):
    return Calendar(frozenset(holidays), frozenset(extra))


def test_sessions():
    assert not cal().is_session(date(2026, 11, 28))
    assert cal().is_session(date(2026, 11, 27))
    c = cal(holidays=[date(2026, 11, 27)])
    assert not c.is_session(date(2026, 11, 27))
    assert c.previous_session(date(2026, 11, 30)) == date(2026, 11, 26)
    c = cal(extra=[date(2026, 11, 28)])
    assert c.is_session(date(2026, 11, 28))
    assert c.previous_session(date(2026, 11, 30)) == date(2026, 11, 28)


def test_sessions_between_inclusive():
    c = cal(holidays=[date(2026, 11, 27)])
    assert c.sessions_between(date(2026, 11, 25), date(2026, 11, 30)) == [
        date(2026, 11, 25),
        date(2026, 11, 26),
        date(2026, 11, 30),
    ]


def test_has_year():
    assert cal(holidays=[date(2026, 1, 26)]).has_year(2026) is True
    assert cal(holidays=[date(2026, 1, 26)]).has_year(2027) is False


def test_to_json_roundtrip():
    c = cal(holidays=[date(2026, 12, 25), date(2026, 1, 26)], extra=[date(2026, 11, 8)])
    data = json.loads(c.to_json())
    assert data == {"holidays": ["2026-01-26", "2026-12-25"], "extra_sessions": ["2026-11-08"]}


def test_from_config():
    cfg = load_config("holidays: [2026-12-25]\nextra_sessions: [2026-11-08]\n")
    c = Calendar.from_config(cfg)
    assert not c.is_session(date(2026, 12, 25))
    assert c.is_session(date(2026, 11, 8))
    assert cfg.calendar == c
