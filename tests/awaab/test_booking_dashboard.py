from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awaab import deadlines as dl
from awaab.dashboard import add_dashboard_routes, snapshot
from awaab.slots import Calendar
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import CallTools, ToolError
from awaab.triage import Category, Severity
from relay_core.server import RelaySettings

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
AMINA, PRIYA = "+447700900101", "+447700900103"
DAMP = {"category": "damp_mould", "description": "Mould"}
HOLS = dl.BankHolidays.bundled()


def tools(caller: str = PRIYA, sid: str = "CAbk", cal: Calendar | None = None) -> CallTools:
    store = MemoryStore.synthetic()
    return CallTools(
        call_sid=sid,
        caller=caller,
        store=store,
        messenger=RecordingMessenger(),
        holidays=HOLS,
        now=lambda: FRI,
        aware_at=FRI,
        calendar=cal or Calendar(store.contractors, HOLS),
    )


def test_calendar_is_deterministic_and_respects_deadline() -> None:
    cal = Calendar(MemoryStore.synthetic().contractors, HOLS)
    by = datetime(2027, 1, 6, 23, 59, tzinfo=dl.LONDON)
    a = cal.free_slots(Category.DAMP_MOULD, Severity.SIGNIFICANT, FRI, by)
    b = cal.free_slots(Category.DAMP_MOULD, Severity.SIGNIFICANT, FRI, by)
    assert a == b and a
    assert all(s.end <= by for s in a)
    assert all(s.start.date() not in (datetime(2026, 12, 25).date(),) for s in a)
    assert all(s.start.weekday() < 5 for s in a)
    emergency = cal.free_slots(
        Category.DAMP_MOULD, Severity.EMERGENCY, FRI, FRI + timedelta(hours=24)
    )
    assert emergency and all(s.emergency and s.end <= FRI + timedelta(hours=24) for s in emergency)
    assert cal.free_slots(Category.GAS, Severity.EXTERNAL_EMERGENCY, FRI, None) == []


async def test_find_and_book_before_case_goes_into_confirmation() -> None:
    t = tools()
    await t.run("record_hazard_facts", DAMP)
    found = await t.run("find_contractor_slots", {})
    assert 1 <= len(found["slots"]) <= 3
    first = found["slots"][0]
    booked = await t.run("book_appointment", {"slot_id": first["slot_id"]})
    assert booked == {"booked": True, "say": f"That's booked for {first['say']}."}
    await t.run("create_case", {"summary": "Damp."})
    case = t.store.case_for_call("CAbk")
    assert case is not None and case.appointment and case.appointment["slot_id"] == first["slot_id"]
    assert "A repair visit is booked" in case.sms[-1]["body"]


async def test_booking_after_case_texts_appointment() -> None:
    t = tools(AMINA)
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    await t.run("create_case", {"summary": "Mould by cot."})
    slot = (await t.run("find_contractor_slots", {}))["slots"][0]
    assert slot["say"].startswith(("today", "tomorrow"))  # emergency: within 24 hours
    await t.run("book_appointment", {"slot_id": slot["slot_id"]})
    assert [m["kind"] for m in t.texts] == ["confirmation", "appointment"]


async def test_double_booking_is_refused() -> None:
    store = MemoryStore.synthetic()
    cal = Calendar(store.contractors, HOLS)
    a, b = tools(sid="CA-a", cal=cal), tools(sid="CA-b", cal=cal)
    for t in (a, b):
        await t.run("record_hazard_facts", DAMP)
    sa = (await a.run("find_contractor_slots", {}))["slots"][0]["slot_id"]
    sb = (await b.run("find_contractor_slots", {}))["slots"][0]["slot_id"]
    assert sa == sb
    assert (await a.run("book_appointment", {"slot_id": sa}))["booked"] is True
    assert (await b.run("book_appointment", {"slot_id": sb}))["booked"] is False
    with pytest.raises(ToolError):
        await b.run("book_appointment", {"slot_id": "made-up"})


async def test_slots_need_facts() -> None:
    with pytest.raises(ToolError):
        await tools().run("find_contractor_slots", {})


class StubHandler:
    def __init__(self, t: CallTools) -> None:
        self.tools = t


async def test_dashboard_snapshot_masks_numbers_and_merges_live() -> None:
    t = tools(AMINA, sid="CAdash01")
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    t.say("caller", "There's mould behind the cot.")
    await t.run("create_case", {"summary": "Mould."})
    rows = snapshot(t.store, {"CAdash01": StubHandler(t)})  # type: ignore[dict-item]
    assert len(rows) == 1
    row = rows[0]
    assert row["live"] and row["tenant"] == "Amina" and row["severity"] == "emergency"
    assert row["reference"] and row["deadlines"]["make_safe_by"]
    text = str(row)
    assert "+44" not in text and "900101" not in text
    after = snapshot(t.store, {})
    assert after[0]["live"] is False and after[0]["transcript"][0]["who"] == "caller"


def test_dashboard_routes_need_origin_header() -> None:
    app = FastAPI()
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="t", origin_verify_secret="sec"
    )
    add_dashboard_routes(app, settings=settings, store=MemoryStore.synthetic(), live={})
    c = TestClient(app)
    assert c.get("/dashboard").status_code == 404
    page = c.get("/dashboard", headers={"x-origin-verify": "sec"})
    assert page.status_code == 200 and "/dashboard/api" in page.text
    api: Any = c.get("/dashboard/api", headers={"x-origin-verify": "sec"}).json()
    assert api == {
        "landlord": "Northmere Homes",
        "staff": False,
        "follow_ups": False,
        "demo_clock": None,
        "calls": [],
    }
