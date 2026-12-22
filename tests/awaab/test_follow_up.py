"""Outbound follow-up calls, the text fallback and the demo clock."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awaab import agent as agent_mod
from awaab import deadlines as dl
from awaab.agent import AwaabCall, follow_up_opening
from awaab.aws import FOLLOW_UP_KEY, case_to_item
from awaab.dashboard import _public, add_dashboard_routes, snapshot, staff_cookie_value
from awaab.followup import DemoClock, FollowUps, RecordingDialer, plan
from awaab.server import add_follow_up_routes
from awaab.slots import Calendar
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import FOLLOW_UP_TOOL_SPECS, CallTools, ToolError
from relay_core import twiml
from relay_core.call import RelayCall
from relay_core.security import compute_signature
from relay_core.server import RelaySettings
from tests.awaab.fakes import FakeAgentClient, round_, text, tool
from tests.awaab.test_agent_and_harness import Wire
from tests.awaab.test_aws import FakeTable, dynamo

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
OWNER = "+447700900777"  # stands in for the owner's own mobile (a demo alias)
DAMP = {"category": "damp_mould", "description": "Mould on the bathroom ceiling"}


def store_with_alias() -> MemoryStore:
    return MemoryStore.synthetic({OWNER: "T-1003"})  # Priya: significant damp, no infants


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


async def open_case(store: MemoryStore, caller: str = OWNER, sid: str = "CAin") -> CallTools:
    t = CallTools(
        call_sid=sid,
        caller=caller,
        store=store,
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        aware_at=FRI,
        calendar=Calendar(store.contractors, dl.BankHolidays.bundled()),
    )
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    await t.run("create_case", {"summary": "Mould in the bathroom."})
    return t


def service(store: MemoryStore, clock: DemoClock) -> tuple[FollowUps, RecordingDialer, Any]:
    dialer, messenger = RecordingDialer(), RecordingMessenger()
    fu = FollowUps(
        store=store,
        dialer=dialer,
        messenger=messenger,
        calendar=Calendar(store.contractors, dl.BankHolidays.bundled()),
        clock=clock,
        relay=twiml.RelayOptions(url="wss://d1.example/relay"),
        handoff_url="https://d1.example/handoff",
        status_url=lambda sid: f"https://d1.example/followup/status?c={sid}",
    )
    return fu, dialer, messenger


async def test_new_case_schedules_a_follow_up_before_the_deadline() -> None:
    store = store_with_alias()
    t = await open_case(store)
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None
    assert case.follow_up["status"] == "scheduled"
    # Working day 9 at 10am London: Tue 5 Jan 2027 (skips Christmas, Boxing Day and New Year).
    assert case.follow_up["due_at"] == "2027-01-05T10:00:00+00:00"
    assert case.deadlines["investigate_by"].startswith("2027-01-06")
    # Synthetic tenancies have no callable number: recorded, but never rung.
    plain = await open_case(MemoryStore.synthetic(), caller="+447700900103", sid="CAsyn")
    other = plain.store.case_for_call("CAsyn")
    assert other is not None and other.follow_up is not None
    assert other.follow_up["status"] == "not_scheduled"
    assert t.store.callback_number("T-1003") == OWNER


def test_plan_emergency_checks_four_hours_before_make_safe() -> None:
    from awaab.store import Case
    from awaab.triage import Category, Severity

    case = Case(
        reference="AWB-1",
        call_sid="CA1",
        tenancy_id="T-1001",
        property_id="P",
        category=Category.DAMP_MOULD,
        severity=Severity.EMERGENCY,
        awaab_applies=True,
        human_review=False,
        summary="",
        reasons=[],
        aware_at=FRI,
        deadlines={"make_safe_by": (FRI + timedelta(hours=24)).isoformat()},
    )
    fu = plan(case, callable_number=True)
    assert fu is not None and fu["due_at"] == (FRI + timedelta(hours=20)).isoformat()
    assert plan(case.__class__(**{**case.__dict__, "deadlines": {}}), callable_number=True) is None


async def test_tick_rings_once_with_a_case_parameter_and_status_callback() -> None:
    store = store_with_alias()
    await open_case(store)
    clock = DemoClock(real=Clock(FRI))
    fu, dialer, _ = service(store, clock)
    assert await fu.tick() == 0  # not due yet
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None
    clock.jump_to(datetime.fromisoformat(case.follow_up["due_at"]))
    assert await fu.tick() == 1
    assert await fu.tick() == 0  # claimed: never rung twice
    to, doc, callback = dialer.placed[0]
    assert to == OWNER
    assert '<Parameter name="followup" value="CAin"' in doc
    assert 'action="https://d1.example/handoff"' in doc
    assert callback.endswith("?c=CAin")
    assert case.follow_up["status"] == "calling" and case.follow_up["attempts"] == 1


async def test_no_answer_rebooks_in_code_and_texts() -> None:
    store = store_with_alias()
    await open_case(store)
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None
    clock = DemoClock(real=Clock(FRI))
    fu, _, messenger = service(store, clock)
    assert fu.fast_forward(case.reference) is not None
    await fu.tick()
    await fu.call_finished("CAin", "no-answer")
    assert case.follow_up["status"] == "done"
    assert case.follow_up["outcome"] == "rebooked_by_text"
    assert case.appointment is not None
    assert case.appointment["end"] <= case.deadlines["investigate_by"]
    to, body = messenger.sent[-1]
    assert to == OWNER and "we tried to call you" in body and case.reference in body
    assert case.sms[-1]["kind"] == "follow_up" and OWNER not in json.dumps(case.sms)


async def test_answered_call_that_records_an_outcome_is_done() -> None:
    store = store_with_alias()
    await open_case(store)
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None
    fu, _, messenger = service(store, DemoClock(real=Clock(FRI)))
    case.follow_up.update({"status": "calling", "answered": True, "outcome": "visited"})
    await fu.call_finished("CAin", "completed")
    assert case.follow_up["status"] == "done" and not messenger.sent
    case.follow_up.update({"status": "calling", "outcome": None})
    case.follow_up.pop("outcome")
    await fu.call_finished("CAin", "completed")
    assert case.follow_up["outcome"] == "no_outcome_recorded" and case.human_review


def test_demo_clock_only_moves_forward_and_expires() -> None:
    real = Clock(FRI)
    clock = DemoClock(real=real)
    clock.jump_to(FRI - timedelta(days=1))
    assert clock.now() == FRI and clock.describe() is None
    clock.jump_to(FRI + timedelta(days=20))
    assert clock.now() == FRI + timedelta(days=20)
    assert clock.describe() == {"now": clock.now().isoformat(), "ahead_hours": 480}
    real.at = FRI + timedelta(minutes=31)
    assert clock.now() == real.at  # snapped back


async def test_follow_up_call_runs_the_narrow_tool_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_mod, "MAX_HANGUP_DELAY_S", 0.01)
    store = store_with_alias()
    await open_case(store)
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None and case.appointment is None
    later = datetime.fromisoformat(case.follow_up["due_at"])
    cal = Calendar(store.contractors, dl.BankHolidays.bundled())
    slot = cal.free_slots(case.category, case.severity, later, None)[0]
    client = FakeAgentClient(
        [
            round_(text("Let me look."), tool("find_contractor_slots", {}, "a")),
            round_(tool("book_appointment", {"slot_id": slot.id}, "b")),
            round_(tool("record_follow_up", {"outcome": "rebooked"}, "c")),
            round_(text("Thanks Priya, goodbye."), tool("end_call", {}, "d")),
            round_(text("")),
        ]
    )
    wire = Wire()
    h = AwaabCall(
        RelayCall("CAout1", wire, silence_timeout_s=None),
        client=client,
        store=store,
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        calendar=cal,
        follow_up_now=lambda: later,
    )
    await h.on_setup(
        {
            "from": "+16505550100",
            "to": OWNER,
            "direction": "outbound-api",
            "customParameters": {"followup": "CAin"},
        }
    )
    assert wire.sent[0]["token"] == follow_up_opening("Northmere Homes", "Priya")
    assert client.requests == []
    await h.on_prompt("Yes, it's Priya. Nobody came.")
    await asyncio.sleep(0.05)
    req = client.requests[0]
    assert [t["name"] for t in req["tools"]] == [t["name"] for t in FOLLOW_UP_TOOL_SPECS]
    assert "A W B" in str(req["system"]) and OWNER not in str(req["system"])
    assert case.appointment is not None and case.appointment["slot_id"] == slot.id
    assert case.follow_up["outcome"] == "rebooked" and case.follow_up["answered"]
    assert case.follow_up["transcript"][0]["who"] == "agent"
    assert case.sms[-1]["kind"] == "appointment"
    assert wire.sent[-1]["type"] == "end"


async def test_followup_parameter_is_ignored_on_inbound_calls() -> None:
    store = store_with_alias()
    await open_case(store)
    wire = Wire()
    h = AwaabCall(
        RelayCall("CAfake", wire, silence_timeout_s=None),
        client=FakeAgentClient([]),
        store=store,
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
    )
    await h.on_setup(
        {"from": "+447700900104", "direction": "inbound", "customParameters": {"followup": "CAin"}}
    )
    assert h.tools is not None and h.tools.follow_up_case is None
    assert h.tools.call_sid == "CAfake"


async def test_record_follow_up_rules() -> None:
    store = store_with_alias()
    t = await open_case(store)
    with pytest.raises(ToolError, match="isn't a follow-up"):
        await t.run("record_follow_up", {"outcome": "visited"})
    case = store.case_for_call("CAin")
    assert case is not None
    t.resume(case)
    with pytest.raises(ToolError, match="Book the new slot"):
        await t.run("record_follow_up", {"outcome": "rebooked"})
    out = await t.run("record_follow_up", {"outcome": "worse", "note": "Spreading"})
    assert "999" in out["say"] and case.human_review


async def test_dynamo_sparse_index_and_conditional_claim() -> None:
    table = FakeTable()
    store = dynamo(table)
    store._aliases = {OWNER: "T-1003"}
    await open_case(store)  # type: ignore[arg-type]
    item = table.items["CAin"]
    assert item["fu"] == FOLLOW_UP_KEY and item["fu_due"].startswith("2027-01-05T10:00")
    updates: list[dict[str, Any]] = []

    def update_item(**kw: Any) -> None:
        updates.append(kw)

    table.update_item = update_item  # type: ignore[attr-defined]
    case = store.case_for_call("CAin")
    assert case is not None
    assert store.claim_follow_up(case)
    assert updates[0]["ConditionExpression"] == "fu = :k"
    assert not store.claim_follow_up(case)  # already claimed in this task
    case.follow_up["status"] = "calling"  # type: ignore[index]
    assert "fu" not in case_to_item(case)


async def test_dashboard_hides_follow_up_transcript_and_gates_fast_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STAFF_TOKEN", "tok")
    store = store_with_alias()
    await open_case(store)
    case = store.case_for_call("CAin")
    assert case is not None and case.follow_up is not None
    case.follow_up["transcript"] = [{"who": "caller", "text": "Nobody came"}]
    public = _public(snapshot(store, {})[0])
    assert "transcript" not in public["follow_up"] and public["follow_up"]["status"]
    clock = DemoClock(real=Clock(FRI))
    fu, dialer, _ = service(store, clock)
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="tk", origin_verify_secret="s"
    )
    app = FastAPI()
    add_dashboard_routes(app, settings=settings, store=store, live={}, followups=fu, clock=clock)
    add_follow_up_routes(app, settings=settings, followups=fu)
    c = TestClient(app)
    h = {"x-origin-verify": "s"}
    body = {"reference": case.reference}
    assert c.post("/staff/demo/fast-forward", json=body, headers=h).status_code == 404
    c.cookies.set("awaab_staff", staff_cookie_value("tok"))
    r = c.post("/staff/demo/fast-forward", json=body, headers=h)
    assert r.status_code == 200 and r.json()["calls_started"] == 1
    assert case.appointment is None or case.appointment.get("status") == "missed"
    api = c.get("/dashboard/api", headers=h).json()
    assert api["follow_ups"] is True and api["demo_clock"]["ahead_hours"] > 0
    # Twilio's status callback is signed.
    assert c.post("/followup/status?c=CAin", data={}, headers=h).status_code == 403
    form = {"CallStatus": "no-answer"}
    sig = compute_signature("tk", "https://d1.example/followup/status?c=CAin", form)
    r = c.post("/followup/status?c=CAin", data=form, headers={**h, "x-twilio-signature": sig})
    assert r.status_code == 204 and case.follow_up["status"] == "done"
    assert len(dialer.placed) == 1
