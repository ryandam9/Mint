from dataclasses import asdict
from datetime import date

import pytest

from mint.config import default_config, load_config


def test_default_config_loads():
    cfg = default_config()
    assert cfg.universe.min_avg_turnover_lacs == 200
    assert cfg.scoring.weights["trend"] == 30
    assert sum(cfg.scoring.weights.values()) == 100


def test_override_partial():
    base = asdict(default_config())
    cfg = load_config("holdings:\n  max_loss_pct: 5\n")
    assert cfg.holdings.max_loss_pct == 5
    got = asdict(cfg)
    got["holdings"]["max_loss_pct"] = base["holdings"]["max_loss_pct"]
    assert got == base


def test_empty_and_comment_only_yield_defaults():
    assert load_config("") == default_config()
    assert load_config("# just a comment\n") == default_config()


def test_unknown_key_rejected():
    with pytest.raises(ValueError, match=r"holdings\.max_loss"):
        load_config("holdings:\n  max_loss: 5\n")


def test_unknown_top_level_rejected():
    with pytest.raises(ValueError, match="bogus"):
        load_config("bogus: 1\n")


def test_holidays_parsed():
    cfg = load_config("holidays: [2026-12-25]\n")
    assert date(2026, 12, 25) in cfg.holidays


def test_extra_sessions_parsed_from_strings():
    cfg = load_config('extra_sessions: ["2026-11-28"]\n')
    assert date(2026, 11, 28) in cfg.extra_sessions


def test_repo_root_owner_override_yields_defaults():
    from pathlib import Path

    text = (Path(__file__).parent.parent / "config.yaml").read_text()
    assert load_config(text) == default_config()


def test_history_section_defaults_and_override():
    h = default_config().history
    assert (h.min_factor_dev, h.share_count_tolerance) == (0.02, 0.01)
    assert (h.max_other_adjust_fraction, h.index_max_stale_sessions) == (0.05, 2)
    assert load_config("history:\n  min_factor_dev: 0.03\n").history.min_factor_dev == 0.03


def test_poll_until_must_precede_hard_deadline():
    with pytest.raises(ValueError, match="poll_until_ist.*hard_deadline_ist"):
        load_config("run:\n  poll_until_ist: '23:30'\n  hard_deadline_ist: '23:00'\n")
    assert load_config("run:\n  poll_until_ist: '21:00'\n").run.poll_until_ist == "21:00"
