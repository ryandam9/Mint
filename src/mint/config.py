"""Configuration: packaged defaults with user YAML merged on top."""

from __future__ import annotations

import dataclasses
import math
import types
import typing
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
WEIGHT_KEYS = frozenset({"trend", "momentum", "relative_strength", "breakout", "accumulation"})
WEIGHTS_TOTAL = 100.0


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


def _to_date(v: Any, key: str) -> date:
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    raise ValueError(f"{key} must be a date YYYY-MM-DD, got {v!r}")


def _type_name(tp: Any) -> str:
    return getattr(tp, "__name__", str(tp))


def _check(v: Any, tp: Any, key: str) -> Any:
    """``v`` validated against the annotation ``tp`` (and normalised); ValueError names ``key``.

    int is accepted for float (never bool); lists become tuples; a mapping's values are
    checked; ``X | None`` accepts null.
    """
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin in (types.UnionType, typing.Union):
        if v is None and type(None) in args:
            return None
        (inner,) = [a for a in args if a is not type(None)]
        return _check(v, inner, key)
    if tp is float:
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
            raise ValueError(f"{key} must be a number, got {v!r}")
        return float(v)
    if tp is int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"{key} must be a whole number, got {v!r}")
        return v
    if tp is str:
        if not isinstance(v, str):
            raise ValueError(f"{key} must be a (quoted) string, got {v!r}")
        return v
    if origin is tuple:
        if not isinstance(v, list | tuple):
            raise ValueError(f"{key} must be a list, got {v!r}")
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_check(x, args[0], f"{key}[{i}]") for i, x in enumerate(v))
        if len(v) != len(args):
            raise ValueError(f"{key} must be a list of {len(args)} values, got {v!r}")
        return tuple(
            _check(x, a, f"{key}[{i}]") for i, (x, a) in enumerate(zip(v, args, strict=True))
        )
    if origin is dict:
        if not isinstance(v, dict):
            raise ValueError(f"{key} must be a mapping, got {v!r}")
        return {str(k): _check(x, args[1], f"{key}.{k}") for k, x in v.items()}
    raise TypeError(f"unsupported config type {_type_name(tp)} for {key}")


def _check_weights(weights: dict[str, float]) -> None:
    for k in weights:
        if k not in WEIGHT_KEYS:
            raise ValueError(
                f"unknown config key: scoring.weights.{k} "
                f"(expected {', '.join(sorted(WEIGHT_KEYS))})"
            )
    total = sum(weights.values())
    if abs(total - WEIGHTS_TOTAL) > 1e-6:
        raise ValueError(f"scoring.weights must sum to {WEIGHTS_TOTAL:g}, got {total:g}")


def _build(raw: dict[str, Any]) -> Config:
    kwargs: dict[str, Any] = {}
    for name, cls in _SECTIONS.items():
        hints = typing.get_type_hints(cls)
        fields = {
            f.name: _check(raw[name][f.name], hints[f.name], f"{name}.{f.name}")
            for f in dataclasses.fields(cls)
        }
        kwargs[name] = cls(**fields)
    _check_weights(kwargs["scoring"].weights)
    for name in _DATE_LISTS:
        vals = raw[name] if raw[name] is not None else []
        if not isinstance(vals, list):
            raise ValueError(f"{name} must be a list of dates, got {vals!r}")
        kwargs[name] = frozenset(_to_date(v, f"{name}[{i}]") for i, v in enumerate(vals))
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
