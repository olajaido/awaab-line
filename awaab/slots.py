"""Synthetic contractor calendar: deterministic free slots, and booking with a conditional write.

Slots are generated from the date, so the demo calendar looks the same every run. A real
deployment would swap this for the landlord's scheduling system behind the same methods.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from awaab import deadlines as dl
from awaab.triage import Category, Severity

PERIODS = (("morning", time(8), time(12)), ("afternoon", time(12), time(16)))
EMERGENCY_WINDOW = timedelta(hours=4)
# Emergency visits are offered between these London times only. The legal clock still runs
# overnight; slots that end after the deadline are filtered out as before.
EMERGENCY_DAY = (time(7), time(22))
EMERGENCY_SLOTS = 5
HORIZON_WORKING_DAYS = 15


@dataclass(frozen=True)
class Slot:
    id: str
    contractor: str
    start: datetime
    end: datetime
    emergency: bool

    def spoken(self, now: datetime) -> str:
        start, end = self.start.astimezone(dl.LONDON), self.end.astimezone(dl.LONDON)
        span = f"between {_clock(start)} and {_clock(end)}"
        delta = (start.date() - now.astimezone(dl.LONDON).date()).days
        when = {0: "today", 1: "tomorrow"}.get(delta, f"on {dl.spoken_date(start.date())}")
        return f"{when}, {span}"


def _clock(t: datetime) -> str:
    return t.strftime("%I:%M%p").lstrip("0").replace(":00", "").lower()


def _taken(contractor: str, start: datetime) -> bool:
    """About a third of slots are already booked, the same ones every run."""
    digest = hashlib.sha256(f"{contractor}{start.isoformat()}".encode()).digest()
    return digest[0] % 3 == 0


class Calendar:
    def __init__(self, contractors: list[dict[str, object]], holidays: dl.BankHolidays) -> None:
        self.contractors = contractors
        self.holidays = holidays
        self.booked: dict[str, str] = {}  # slot id -> call sid

    def team_for(self, category: Category) -> dict[str, object] | None:
        for c in self.contractors:
            if category.value in c["trades"]:  # type: ignore[operator]
                return c
        return None

    def free_slots(
        self, category: Category, severity: Severity, now: datetime, by: datetime | None
    ) -> list[Slot]:
        team = self.team_for(category)
        if team is None:
            return []
        cid = str(team["id"])
        out = (
            self._emergency(cid, now) if severity >= Severity.EMERGENCY else self._routine(cid, now)
        )
        return [
            s
            for s in out
            if s.id not in self.booked and not _taken(cid, s.start) and (by is None or s.end <= by)
        ]

    def _emergency(self, cid: str, now: datetime) -> list[Slot]:
        open_at, close_at = EMERGENCY_DAY
        start = now.astimezone(dl.LONDON).replace(minute=0, second=0, microsecond=0)
        start += timedelta(hours=2)
        slots: list[Slot] = []
        while len(slots) < EMERGENCY_SLOTS:
            day_open = datetime.combine(start.date(), open_at, tzinfo=dl.LONDON)
            day_close = datetime.combine(start.date(), close_at, tzinfo=dl.LONDON)
            if start < day_open:
                start = day_open
            if start + EMERGENCY_WINDOW > day_close:
                start = day_open + timedelta(days=1)
                continue
            slots.append(
                Slot(f"{cid}-E-{start:%Y%m%d%H}", cid, start, start + EMERGENCY_WINDOW, True)
            )
            start += EMERGENCY_WINDOW
        return slots

    def _routine(self, cid: str, now: datetime) -> list[Slot]:
        day: date = dl.london_date(now)
        slots = []
        for _ in range(HORIZON_WORKING_DAYS):
            day = dl.add_working_days(day, 1, self.holidays)
            for name, a, b in PERIODS:
                s = datetime.combine(day, a, tzinfo=dl.LONDON)
                e = datetime.combine(day, b, tzinfo=dl.LONDON)
                slots.append(Slot(f"{cid}-{day:%Y%m%d}-{name[:2]}", cid, s, e, False))
        return slots

    def book(self, slot: Slot, call_sid: str) -> bool:
        """Conditional write: fails if another call holds the slot (attribute_not_exists)."""
        holder = self.booked.setdefault(slot.id, call_sid)
        return holder == call_sid
