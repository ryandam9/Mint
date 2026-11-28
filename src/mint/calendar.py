"""NSE trading calendar: weekdays minus holidays, plus special sessions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mint.config import Config


@dataclass(frozen=True)
class Calendar:
    holidays: frozenset[date]
    extra_sessions: frozenset[date]

    @classmethod
    def from_config(cls, cfg: Config) -> Calendar:
        return cls(cfg.holidays, cfg.extra_sessions)

    def is_session(self, d: date) -> bool:
        if d in self.extra_sessions:
            return True
        return d.weekday() < 5 and d not in self.holidays

    def previous_session(self, d: date) -> date:
        """Latest session strictly before ``d``."""
        cur = d - timedelta(days=1)
        # Bounded loop: a calendar with every day a holiday would otherwise never end.
        for _ in range(3660):
            if self.is_session(cur):
                return cur
            cur -= timedelta(days=1)
        raise ValueError(f"no session found before {d}")

    def sessions_between(self, start: date, end: date) -> list[date]:
        """Sessions in the inclusive range [start, end]."""
        out = []
        cur = start
        while cur <= end:
            if self.is_session(cur):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    def has_year(self, y: int) -> bool:
        return any(h.year == y for h in self.holidays)

    def to_json(self) -> str:
        return json.dumps(
            {
                "holidays": sorted(h.isoformat() for h in self.holidays),
                "extra_sessions": sorted(s.isoformat() for s in self.extra_sessions),
            }
        )
