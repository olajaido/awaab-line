"""Awaab's Law phase 2 deadlines, computed in code (never by the model).

Source: gov.uk "Awaab's Law: guidance for social landlords" (phase 2, in force 30 Nov 2026).
- Emergency hazard: investigate and make safe within 24 hours of becoming aware.
- Significant hazard: investigate within 10 working days of becoming aware; written summary within
  3 working days of the investigation concluding; relevant safety work within 5 working days of the
  investigation concluding; supplementary preventative work begun within 5 working days (or as soon
  as reasonably practicable and within 12 weeks).
- Day 1 is normally the day after the triggering event (except the 24-hour emergency clock).
Working days exclude weekends and England and Wales bank holidays.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from importlib import resources
from zoneinfo import ZoneInfo

log = logging.getLogger("awaab.deadlines")

LONDON = ZoneInfo("Europe/London")
GOV_UK_URL = "https://www.gov.uk/bank-holidays.json"
INVESTIGATION_WORKING_DAYS = 10
SUMMARY_WORKING_DAYS = 3
SAFETY_WORK_WORKING_DAYS = 5
PREVENTATIVE_START_WORKING_DAYS = 5
PREVENTATIVE_LONGSTOP = timedelta(weeks=12)
EMERGENCY_WINDOW = timedelta(hours=24)
FOLLOW_UP_WORKING_DAY = 9  # chase the landlord the day before the investigation deadline
FOLLOW_UP_LOCAL_TIME = time(10, 0)


class BankHolidays:
    def __init__(self, dates: Iterable[date]) -> None:
        self._dates = frozenset(dates)
        self.last_known = max(self._dates) if self._dates else date.min

    def __contains__(self, day: date) -> bool:
        if day > self.last_known:
            log.warning("no bank holiday data for %s; treating it as a normal day", day)
        return day in self._dates

    @classmethod
    def from_govuk_json(cls, payload: dict) -> BankHolidays:
        events = payload.get("england-and-wales", payload)["events"]
        return cls(date.fromisoformat(e["date"]) for e in events)

    @classmethod
    def bundled(cls) -> BankHolidays:
        raw = resources.files("awaab.data").joinpath("bank_holidays_england_and_wales.json")
        return cls.from_govuk_json(json.loads(raw.read_text()))


def is_working_day(day: date, holidays: BankHolidays) -> bool:
    return day.weekday() < 5 and day not in holidays


def add_working_days(trigger: date, n: int, holidays: BankHolidays) -> date:
    """The nth working day after `trigger` (day 1 is the first working day after it)."""
    if n < 1:
        raise ValueError("n must be at least 1")
    day, count = trigger, 0
    while count < n:
        day += timedelta(days=1)
        if is_working_day(day, holidays):
            count += 1
    return day


def end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=LONDON)


def london_date(moment: datetime) -> date:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(LONDON).date()


@dataclass(frozen=True)
class EmergencyDeadlines:
    aware_at: datetime
    make_safe_by: datetime


@dataclass(frozen=True)
class SignificantDeadlines:
    aware_at: datetime
    investigate_by: datetime
    follow_up_at: datetime


@dataclass(frozen=True)
class PostInvestigationDeadlines:
    investigated_on: date
    written_summary_by: datetime
    safety_work_by: datetime
    preventative_start_by: datetime
    preventative_longstop: datetime


def emergency(aware_at: datetime) -> EmergencyDeadlines:
    london_date(aware_at)  # validates tz
    # Add real elapsed time in UTC: same-zone datetime arithmetic is wall-clock and would be an
    # hour out across a clock change.
    due = (aware_at.astimezone(UTC) + EMERGENCY_WINDOW).astimezone(LONDON)
    return EmergencyDeadlines(aware_at, due)


def significant(aware_at: datetime, holidays: BankHolidays) -> SignificantDeadlines:
    trigger = london_date(aware_at)
    due = add_working_days(trigger, INVESTIGATION_WORKING_DAYS, holidays)
    follow = add_working_days(trigger, FOLLOW_UP_WORKING_DAY, holidays)
    return SignificantDeadlines(
        aware_at=aware_at,
        investigate_by=end_of_day(due),
        follow_up_at=datetime.combine(follow, FOLLOW_UP_LOCAL_TIME, tzinfo=LONDON),
    )


def after_investigation(
    investigated_on: date, holidays: BankHolidays
) -> PostInvestigationDeadlines:
    return PostInvestigationDeadlines(
        investigated_on=investigated_on,
        written_summary_by=end_of_day(
            add_working_days(investigated_on, SUMMARY_WORKING_DAYS, holidays)
        ),
        safety_work_by=end_of_day(
            add_working_days(investigated_on, SAFETY_WORK_WORKING_DAYS, holidays)
        ),
        preventative_start_by=end_of_day(
            add_working_days(investigated_on, PREVENTATIVE_START_WORKING_DAYS, holidays)
        ),
        preventative_longstop=end_of_day(investigated_on + PREVENTATIVE_LONGSTOP),
    )


# ---- speaking dates ---------------------------------------------------------------------------


def _ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def spoken_date(day: date) -> str:
    """'Monday the 21st of December' (British style, read naturally by TTS)."""
    return f"{day:%A} the {_ordinal(day.day)} of {day:%B}"


def spoken_time(moment: datetime, now: datetime | None = None) -> str:
    """'by 3:40pm tomorrow' or 'by 9am on Tuesday the 8th of December', in UK time."""
    local = moment.astimezone(LONDON)
    clock = local.strftime("%I:%M%p").lstrip("0").replace(":00", "").lower()
    if now is not None:
        delta = (local.date() - now.astimezone(LONDON).date()).days
        if delta == 0:
            return f"by {clock} today"
        if delta == 1:
            return f"by {clock} tomorrow"
    return f"by {clock} on {spoken_date(local.date())}"


def utc_now() -> datetime:
    return datetime.now(UTC)
