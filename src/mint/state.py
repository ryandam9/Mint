"""Run state carried between daily runs (stored inside the run snapshot)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date


@dataclass(frozen=True)
class StopState:
    computed_stop: float  # ratcheted computed stop only; never the owner's stop
    anchor_date: date
    lot_identities: dict[tuple[date, float], int]  # raw (buy_date, buy_price) -> raw quantity
    as_of: date


@dataclass(frozen=True)
class HoldingState:
    as_of: date
    verdicts: dict[str, str] = field(default_factory=dict)
    stops: dict[str, StopState] = field(default_factory=dict)

    def to_json(self) -> str:
        stops = {
            sym: {
                "computed_stop": st.computed_stop,
                "anchor_date": st.anchor_date.isoformat(),
                "as_of": st.as_of.isoformat(),
                "lot_identities": [
                    [d.isoformat(), p, q] for (d, p), q in sorted(st.lot_identities.items())
                ],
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
                computed_stop=float(s["computed_stop"]),
                anchor_date=date.fromisoformat(s["anchor_date"]),
                lot_identities={
                    (date.fromisoformat(d), float(p)): int(q) for d, p, q in s["lot_identities"]
                },
                as_of=date.fromisoformat(s["as_of"]),
            )
            for sym, s in raw["stops"].items()
        }
        return cls(date.fromisoformat(raw["as_of"]), dict(raw["verdicts"]), stops)
