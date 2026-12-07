"""PRD FR-4 acceptance criteria 4.2 to 4.5."""

from datetime import UTC, date, datetime

import pytest

from awaab import deadlines as d

H = d.BankHolidays.bundled()
L = d.LONDON


def at(y, m, day, hh=12, mm=0, tz=L):
    return datetime(y, m, day, hh, mm, tzinfo=tz)


@pytest.mark.parametrize(
    "aware_at,expected",
    [
        # Monday call: day 1 is Tuesday 8 Dec, day 10 is Monday 21 Dec.
        (at(2026, 12, 7, 14, 0), date(2026, 12, 21)),
        # Friday 23:59: day 1 Mon 14 Dec; 25 and 28 Dec are bank holidays.
        (at(2026, 12, 11, 23, 59), date(2026, 12, 29)),
        # Christmas Eve: next working day is Tue 29 Dec, then 1 Jan is skipped.
        (at(2026, 12, 24, 9, 0), date(2027, 1, 12)),
        # A call on a bank holiday (Christmas Day) counts from the next working day.
        (at(2026, 12, 25, 10, 0), date(2027, 1, 12)),
        # New Year's Eve: 1 Jan 2027 is a bank holiday.
        (at(2026, 12, 31, 16, 0), date(2027, 1, 15)),
        # Weekend call.
        (at(2027, 1, 9, 11, 0), date(2027, 1, 22)),
        # Easter 2027: Good Friday 26 Mar and Easter Monday 29 Mar.
        (at(2027, 3, 24, 11, 0), date(2027, 4, 9)),
    ],
)
def test_significant_investigation_deadline(aware_at, expected):
    dl = d.significant(aware_at, H)
    assert dl.investigate_by.date() == expected
    assert dl.investigate_by.tzinfo == L


def test_london_date_decides_day_one_not_utc():
    # 23:30 UTC on Sat 30 May 2026 is 00:30 BST on Sunday 31 May.
    sat_utc = datetime(2026, 5, 30, 23, 30, tzinfo=UTC)
    assert d.london_date(sat_utc) == date(2026, 5, 31)
    # Day 1 after Sunday 31 May is Mon 1 June; day 10 is Fri 12 June.
    assert d.significant(sat_utc, H).investigate_by.date() == date(2026, 6, 12)


def test_follow_up_is_morning_of_working_day_nine():
    dl = d.significant(at(2026, 12, 7), H)
    assert dl.follow_up_at == datetime(2026, 12, 18, 10, 0, tzinfo=L)


def test_emergency_is_24_hours_from_awareness_even_over_weekends_and_dst():
    fri = at(2026, 12, 25, 15, 40)
    assert d.emergency(fri).make_safe_by == at(2026, 12, 26, 15, 40)
    # Clocks go forward 29 Mar 2026: 24 real hours later is 13:00 BST, not 12:00.
    before = at(2026, 3, 28, 12, 0)
    assert d.emergency(before).make_safe_by.astimezone(L).hour == 13


def test_after_investigation_deadlines():
    p = d.after_investigation(date(2026, 12, 21), H)
    assert p.written_summary_by.date() == date(2026, 12, 24)
    assert p.safety_work_by.date() == date(2026, 12, 30)
    assert p.preventative_start_by.date() == date(2026, 12, 30)
    assert p.preventative_longstop.date() == date(2027, 3, 15)


def test_naive_timestamps_rejected():
    with pytest.raises(ValueError):
        d.significant(datetime(2026, 12, 7, 12, 0), H)
    with pytest.raises(ValueError):
        d.add_working_days(date(2026, 12, 7), 0, H)


@pytest.mark.parametrize(
    "day,spoken",
    [
        (date(2026, 12, 21), "Monday the 21st of December"),
        (date(2026, 12, 22), "Tuesday the 22nd of December"),
        (date(2026, 12, 23), "Wednesday the 23rd of December"),
        (date(2027, 1, 11), "Monday the 11th of January"),
        (date(2027, 1, 12), "Tuesday the 12th of January"),
        (date(2027, 1, 13), "Wednesday the 13th of January"),
        (date(2027, 1, 1), "Friday the 1st of January"),
    ],
)
def test_spoken_date(day, spoken):
    assert d.spoken_date(day) == spoken


def test_spoken_time():
    now = at(2026, 12, 7, 15, 40)
    assert d.spoken_time(at(2026, 12, 8, 15, 40), now) == "by 3:40pm tomorrow"
    assert d.spoken_time(at(2026, 12, 7, 21, 0), now) == "by 9pm today"
    assert d.spoken_time(at(2026, 12, 10, 9, 0), now) == "by 9am on Thursday the 10th of December"


def test_govuk_payload_parsing_and_unknown_years_warn(caplog):
    h = d.BankHolidays.from_govuk_json(
        {"england-and-wales": {"division": "x", "events": [{"date": "2026-12-25"}]}}
    )
    assert date(2026, 12, 25) in h
    with caplog.at_level("WARNING"):
        assert date(2031, 1, 1) not in d.BankHolidays.bundled()
    assert "no bank holiday data" in caplog.text
