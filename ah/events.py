"""Event calendar: explicit events + recurring rules + event->tag impact priors."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .config import Settings


@dataclass
class Event:
    id: str
    name: str
    kind: str
    start: dt.date
    end: dt.date
    confidence: str = "estimated"
    notes: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": self.kind, "start": self.start.isoformat(),
                "end": self.end.isoformat(), "confidence": self.confidence, "notes": self.notes}


@dataclass
class Impact:
    direction: str
    prior_pct: float
    lead_days: int
    lag_days: int


def _d(v) -> dt.date:
    return v if isinstance(v, dt.date) else dt.date.fromisoformat(str(v))


def _monday_after_first_saturday(year: int, month: int) -> dt.date:
    d = dt.date(year, month, 1)
    while d.weekday() != 5:
        d += dt.timedelta(days=1)
    return d + dt.timedelta(days=2)


RULES = {"monday_after_first_saturday": _monday_after_first_saturday}


def load_events(settings: Settings) -> list[Event]:
    raw = settings.events_raw
    events = [Event(e["id"], e["name"], e["kind"], _d(e["start"]), _d(e["end"]),
                    e.get("confidence", "estimated"), e.get("notes", "")) for e in raw.get("event", [])]
    for r in raw.get("recurring", []):
        fn = RULES[r["rule"]]
        cur, until = _d(r["from"]), _d(r["until"])
        y, m = cur.year, cur.month
        while dt.date(y, m, 1) <= until:
            start = fn(y, m)
            if cur <= start <= until and not any(
                    e.kind == r["kind"] and abs((e.start - start).days) <= 10 for e in events):
                events.append(Event(f"{r['kind']}-{start.isoformat()}", r["name"], r["kind"], start,
                                    start + dt.timedelta(days=r.get("duration_days", 7) - 1),
                                    r.get("confidence", "estimated")))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return sorted(events, key=lambda e: e.start)


def load_impacts(settings: Settings) -> dict[str, dict[str, Impact]]:
    out: dict[str, dict[str, Impact]] = {}
    for kind, tags in settings.events_raw.get("impact", {}).items():
        out[kind] = {t: Impact(p.get("direction", "up"), float(p.get("prior_pct", 0.1)),
                               int(p.get("lead_days", 7)), int(p.get("lag_days", 7))) for t, p in tags.items()}
    return out
