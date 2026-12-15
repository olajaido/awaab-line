"""Postcode check, staff view, text delivery status and the repairs-team email."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awaab import deadlines as dl
from awaab import postcodes
from awaab.dashboard import add_dashboard_routes
from awaab.mail import RecordingMailer
from awaab.server import add_sms_status_route
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import CallTools
from relay_core.security import compute_signature
from relay_core.server import RelaySettings

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
UNKNOWN = "+447700900999"
HOLS = dl.BankHolidays.bundled()
DAMP = {"category": "damp_mould", "description": "Mould on the walls"}


async def fake_lookup(pc: str) -> dict[str, Any]:
    tidy = postcodes.tidy(pc)
    if tidy == "M11 3NH":
        return {"checked": True, "valid": True, "postcode": tidy, "district": "Manchester"}
    return {"checked": True, "valid": False, "postcode": tidy, "district": None}


def tools(store: MemoryStore, mailer: RecordingMailer | None = None) -> CallTools:
    return CallTools(
        call_sid="CAstaff",
        caller=UNKNOWN,
        store=store,
        messenger=RecordingMessenger(),
        holidays=HOLS,
        now=lambda: FRI,
        aware_at=FRI,
        postcode_lookup=fake_lookup,
        mailer=mailer,
        staff_url="https://d1.example/dashboard",
        sms_status_url=lambda sid: f"https://d1.example/sms/status?c={sid}",
    )


def test_tidy_postcode() -> None:
    assert postcodes.tidy("m113nh") == "M11 3NH"
    assert postcodes.tidy(" SW1A-1AA ") == "SW1A 1AA"


async def test_postcodes_io_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/M11%203NH") or req.url.path.endswith("/M11 3NH"):
            return httpx.Response(
                200, json={"result": {"postcode": "M11 3NH", "admin_district": "Manchester"}}
            )
        return httpx.Response(404, json={"error": "Postcode not found"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        postcodes.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))
    )
    assert (await postcodes.lookup("m11 3nh"))["district"] == "Manchester"
    assert (await postcodes.lookup("ZZ9 9ZZ"))["valid"] is False
    assert (await postcodes.lookup("not a postcode"))["valid"] is False


async def test_unknown_caller_address_is_checked_and_kept_on_the_case() -> None:
    store = MemoryStore.synthetic()
    t = tools(store)
    bad = await t.run("identify_caller", {"postcode": "M11 3NX", "house": "23"})
    assert bad["found"] is False and "confirm" in bad["next"]
    ok = await t.run("identify_caller", {"postcode": "m113nh", "house": "23", "street": "Amex St"})
    assert ok["postcode_check"] == "real postcode in Manchester"
    await t.run("record_hazard_facts", DAMP)
    await t.run("compute_deadlines", {})
    await t.run("create_case", {"summary": "Mould in the bedroom."})
    case = store.case_for_call("CAstaff")
    assert case is not None and case.caller_name is None
    assert case.address_given is not None
    assert case.address_given["house"] == "23" and case.address_given["district"] == "Manchester"


async def test_handoff_email_once_with_unverified_address() -> None:
    store, mailer = MemoryStore.synthetic(), RecordingMailer()
    t = tools(store, mailer)
    await t.run("identify_caller", {"postcode": "M11 3NH", "house": "23"})
    await t.run("record_hazard_facts", DAMP)
    await t.run("compute_deadlines", {})
    await t.run("create_case", {"summary": "Mould in the bedroom."})
    first = await t.handoff()
    again = await t.handoff()
    assert first is not None and first["status"] == "sent" and again is None
    subject, body = mailer.sent[0]
    assert "AWB-" in subject
    assert "Unidentified caller" in body and "not verified" in body and "Manchester" in body
    assert "Needs human review: YES" in body and "Mould in the bedroom." in body
    assert UNKNOWN not in body


def test_sms_status_callback_marks_delivery_and_needs_signature() -> None:
    store = MemoryStore.synthetic()
    from awaab.store import Case
    from awaab.triage import Category, Severity

    case = Case(
        reference="AWB-1",
        call_sid="CAx",
        tenancy_id=None,
        property_id=None,
        category=Category("damp_mould"),
        severity=Severity.EMERGENCY,
        awaab_applies=True,
        human_review=True,
        summary="s",
        reasons=[],
        aware_at=FRI,
        deadlines={},
        sms=[{"kind": "confirmation", "sid": "SM1", "status": "sent"}],
    )
    store.put_case(case)
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="tok", origin_verify_secret="sec"
    )
    app = FastAPI()
    add_sms_status_route(app, settings=settings, store=store, live={})
    c = TestClient(app)
    form = {"MessageSid": "SM1", "MessageStatus": "undelivered", "ErrorCode": "30007"}
    url = "https://d1.example/sms/status?c=CAx"
    h = {"x-origin-verify": "sec"}
    assert c.post("/sms/status?c=CAx", data=form, headers=h).status_code == 403
    sig = compute_signature("tok", url, form)
    r = c.post("/sms/status?c=CAx", data=form, headers={**h, "x-twilio-signature": sig})
    assert r.status_code == 204
    assert case.sms[0]["delivery"] == "undelivered" and case.sms[0]["error_code"] == "30007"


async def test_staff_cookie_unlocks_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_TOKEN", "letmein")
    store = MemoryStore.synthetic()
    t = tools(store)
    await t.run("identify_caller", {"postcode": "M11 3NH", "house": "23"})
    await t.run("record_hazard_facts", DAMP)
    await t.run("compute_deadlines", {})
    await t.run("create_case", {"summary": "Private summary."})
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="t", origin_verify_secret="sec"
    )
    app = FastAPI()
    add_dashboard_routes(app, settings=settings, store=store, live={})
    c = TestClient(app, base_url="https://testserver")
    h = {"x-origin-verify": "sec"}
    assert c.get("/staff?key=wrong", headers=h).status_code == 404
    pub = c.get("/dashboard/api", headers=h).json()
    assert pub["staff"] is False
    call = pub["calls"][0]
    assert "summary" not in call and "transcript" not in call
    assert all("body" not in t for t in call["texts"]) and call["texts"]
    ident = next(e for e in call["trace"] if e["tool"] == "identify_caller")
    assert ident["args"]["postcode"] == "(staff only)" and "M11" not in str(call["trace"])
    assert pub["calls"][0]["address_given"] == {"district": "Manchester", "valid": True}
    r = c.get("/staff?key=letmein", headers=h, follow_redirects=False)
    assert r.status_code == 303 and "awaab_staff" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"]
    staff = c.get("/dashboard/api", headers=h).json()
    assert staff["staff"] is True and staff["calls"][0]["summary"] == "Private summary."
    assert staff["calls"][0]["address_given"]["house"] == "23"
    assert "transcript" in staff["calls"][0] and staff["calls"][0]["texts"][0]["body"]
