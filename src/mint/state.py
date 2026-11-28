"""Run state carried between daily runs (stored inside the run snapshot)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class StopState:
    stop: float
    anchor_date: date
    lots_key: frozenset[tuple[date, float, int]]


@dataclass(frozen=True)
class HoldingState:
    as_of: date
    verdicts: dict[str, str] = field(default_factory=dict)
    stops: dict[str, StopState] = field(default_factory=dict)

    def to_json(self) -> str:
        stops = {
            sym: {
                "stop": st.stop,
                "anchor_date": st.anchor_date.isoformat(),
                "lots_key": [[d.isoformat(), p, q] for d, p, q in sorted(st.lots_key)],
            }
            for sym, st in sorted(self.stops.items())
        }
        payload = {
            "as_of": self.as_of.isoformat(),
            "verdicts": dict(sorted(self.verdicts.items())),
            "stops": stops,
        }
        return json.dumps(payload, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> HoldingState:
        raw = json.loads(text)
        stops = {
            sym: StopState(
                stop=float(s["stop"]),
                anchor_date=date.fromisoformat(s["anchor_date"]),
                lots_key=frozenset(
                    (date.fromisoformat(d), float(p), int(q)) for d, p, q in s["lots_key"]
                ),
            )
            for sym, s in raw["stops"].items()
        }
        return cls(date.fromisoformat(raw["as_of"]), dict(raw["verdicts"]), stops)
