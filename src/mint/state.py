"""Run state carried between daily runs (stored inside the run snapshot)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date

STATE_VERSION = 1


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
    # First session of the earliest price history Mint has held: corporate actions from
    # here on are in the (permanent) adjustment record and applied to lots automatically.
    actions_since: date | None = None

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
            "version": STATE_VERSION,
            "actions_since": None if self.actions_since is None else self.actions_since.isoformat(),
            "as_of": self.as_of.isoformat(),
            "verdicts": dict(sorted(self.verdicts.items())),
            "stops": stops,
        }
        return json.dumps(payload, indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> HoldingState:
        raw = json.loads(text)
        version = raw.get("version", 1)  # files written before versioning are v1
        if version != STATE_VERSION:
            raise ValueError(
                f"holding_state.json version {version} is not supported "
                f"(this Mint reads version {STATE_VERSION}); upgrade Mint"
            )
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
        since = raw.get("actions_since")
        return cls(
            date.fromisoformat(raw["as_of"]),
            dict(raw["verdicts"]),
            stops,
            None if since is None else date.fromisoformat(since),
        )
