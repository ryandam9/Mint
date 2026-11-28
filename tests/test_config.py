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


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ('holdings:\n  max_loss_pct: "8%"\n', "holdings.max_loss_pct"),
        ('universe:\n  min_close: "20"\n', "universe.min_close"),
        ("universe:\n  min_close: true\n", "universe.min_close"),
        ("universe:\n  min_history_days: 60.5\n", "universe.min_history_days"),
        ("universe:\n  series: EQ\n", "universe.series"),
        ("universe:\n  series: [EQ, 5]\n", r"universe.series\[1\]"),
        ("scoring:\n  rsi_healthy: [50]\n", "scoring.rsi_healthy"),
        ("scoring:\n  rsi_healthy: [50, high]\n", r"scoring.rsi_healthy\[1\]"),
        ("scoring:\n  top_n_ideas: null\n", "scoring.top_n_ideas"),
        ("run:\n  poll_until_ist: 21:30\n", "run.poll_until_ist"),
        ("run:\n  surveillance_url: 5\n", "run.surveillance_url"),
        ("scoring:\n  weights: {trend: abc}\n", "scoring.weights.trend"),
        ("holidays: 2026-12-25\n", "holidays"),
        ("holidays: [2026-12-25, christmas]\n", r"holidays\[1\]"),
        ("extra_sessions: [5]\n", r"extra_sessions\[0\]"),
    ],
)
def test_wrong_types_rejected_with_dotted_key(text, key):
    with pytest.raises(ValueError, match=key):
        load_config(text)


def test_int_accepted_for_float_and_coerced():
    cfg = load_config("holdings:\n  max_loss_pct: 5\n  trailing_atr_multiple: 3\n")
    assert cfg.holdings.max_loss_pct == 5.0 and isinstance(cfg.holdings.max_loss_pct, float)
    assert load_config("run:\n  surveillance_url: null\n").run.surveillance_url is None


def test_unknown_weight_rejected():
    with pytest.raises(ValueError, match=r"scoring\.weights\.trnd"):
        load_config("scoring:\n  weights: {trnd: 30}\n")


def test_weights_must_sum_to_100():
    with pytest.raises(ValueError, match=r"scoring\.weights.*100"):
        load_config("scoring:\n  weights: {trend: 40}\n")
    w = "{trend: 40, momentum: 5, relative_strength: 25, breakout: 20, accumulation: 10}"
    assert load_config(f"scoring:\n  weights: {w}\n").scoring.weights["trend"] == 40


def test_breakout_lookbacks_removed():
    with pytest.raises(ValueError, match="scoring.breakout_lookbacks"):
        load_config("scoring:\n  breakout_lookbacks: [20, 55]\n")
