"""Configuration: packaged defaults with user YAML merged on top."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date
from importlib import resources
from typing import Any

import yaml

from mint.calendar import Calendar


@dataclass(frozen=True)
class UniverseConfig:
    series: tuple[str, ...]
    min_close: float
    min_avg_turnover_lacs: float
    min_history_days: int
    long_history_days: int


@dataclass(frozen=True)
class ScoringConfig:
    top_n_ideas: int
    top_n_report: int
    weights: dict[str, float]
    rsi_healthy: tuple[float, float]
    rsi_overbought: float
    breakout_lookbacks: tuple[int, ...]
    breakout_volume_multiple: float
    chase_gain_pct: float
    chase_penalty: float
    max_atr_pct: float
    atr_penalty: float
    stop_atr_multiple: float
    entry_atr_band: float
    target_risk_multiple: float


@dataclass(frozen=True)
class UnusualConfig:
    volume_multiple: float
    min_deliv_pct: float
    top_n: int


@dataclass(frozen=True)
class HoldingsConfig:
    trailing_atr_multiple: float
    initial_atr_multiple: float
    max_loss_pct: float
    trend_ema: int
    short_ema: int
    short_ema_min_days_above: int
    distribution_volume_multiple: float
    consecutive_down_days: int
    weak_vs_market_pts: float
    overextended_rsi: float
    overextended_above_ema20_pct: float


@dataclass(frozen=True)
class RunConfig:
    history_trading_days: int
    poll_interval_minutes: int
    poll_until_ist: str
    hard_deadline_ist: str
    surveillance_url: str | None
    http_timeout_s: float


@dataclass(frozen=True)
class HistoryConfig:
    min_factor_dev: float
    share_count_tolerance: float
    max_other_adjust_fraction: float
    index_max_stale_sessions: int


@dataclass(frozen=True)
class Config:
    universe: UniverseConfig
    scoring: ScoringConfig
    unusual: UnusualConfig
    holdings: HoldingsConfig
    run: RunConfig
    history: HistoryConfig
    holidays: frozenset[date]
    extra_sessions: frozenset[date]

    @property
    def calendar(self) -> Calendar:
        return Calendar(self.holidays, self.extra_sessions)


_SECTIONS: dict[str, type] = {
    "universe": UniverseConfig,
    "scoring": ScoringConfig,
    "unusual": UnusualConfig,
    "holdings": HoldingsConfig,
    "run": RunConfig,
    "history": HistoryConfig,
}
_DATE_LISTS = ("holidays", "extra_sessions")


def _load_yaml(text: str) -> dict[str, Any]:
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("config must be a YAML mapping")
    return data


def _merge(base: dict[str, Any], over: dict[str, Any], path: str = "") -> dict[str, Any]:
    """Merge ``over`` onto ``base``; keys absent from ``base`` are rejected with a dotted path."""
    out = dict(base)
    for key, val in over.items():
        dotted = f"{path}{key}"
        if key not in base:
            raise ValueError(f"unknown config key: {dotted}")
        if path == "" and key in _SECTIONS:
            if val is None:
                continue
            if not isinstance(val, dict):
                raise ValueError(f"config section {dotted} must be a mapping")
            out[key] = _merge(base[key], val, f"{dotted}.")
        elif isinstance(base[key], dict) and isinstance(val, dict):
            merged = dict(base[key])
            merged.update(val)  # free-form mapping (e.g. weights): merge keys
            out[key] = merged
        else:
            out[key] = val
    return out


def _to_date(v: Any) -> date:
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v))


def _build(raw: dict[str, Any]) -> Config:
    kwargs: dict[str, Any] = {}
    for name, cls in _SECTIONS.items():
        fields = {}
        for f in dataclasses.fields(cls):
            v = raw[name][f.name]
            fields[f.name] = tuple(v) if isinstance(v, list) else v
        kwargs[name] = cls(**fields)
    for name in _DATE_LISTS:
        kwargs[name] = frozenset(_to_date(v) for v in (raw[name] or []))
    run = kwargs["run"]
    if _hhmm(run.poll_until_ist, "run.poll_until_ist") >= _hhmm(
        run.hard_deadline_ist, "run.hard_deadline_ist"
    ):
        raise ValueError(
            f"run.poll_until_ist ({run.poll_until_ist}) must be earlier than "
            f"run.hard_deadline_ist ({run.hard_deadline_ist})"
        )
    return Config(**kwargs)


def _hhmm(v: Any, key: str) -> tuple[int, int]:
    try:
        h, m = str(v).split(":")
        hh, mm = int(h), int(m)
    except ValueError:
        raise ValueError(f"{key} must be HH:MM, got {v!r}") from None
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"{key} must be HH:MM, got {v!r}")
    return hh, mm


def _defaults_text() -> str:
    return resources.files("mint").joinpath("config.yaml").read_text(encoding="utf-8")


def load_config(text: str) -> Config:
    """Parse ``text`` (YAML) as overrides merged over the packaged defaults."""
    merged = _merge(_load_yaml(_defaults_text()), _load_yaml(text))
    return _build(merged)


def default_config() -> Config:
    return load_config("")
