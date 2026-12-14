from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awaab import deadlines as dl
from awaab.agent import AwaabCall
from awaab.photos import (
    MemoryPhotoSink,
    PhotoAssessment,
    PhotoLinks,
    assess_photo,
    sniff_image,
)
from awaab.server import add_photo_routes, aliases_from_env
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import CallTools, ToolError
from awaab.triage import Severity
from relay_core.call import RelayCall
from relay_core.server import RelaySettings
from tests.awaab.fakes import FakeAgentClient, round_, text

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PRIYA, US = "+447700900103", "+15005550006"
DAMP = {"category": "damp_mould", "description": "Damp patch on the ceiling"}


def tools(caller: str = PRIYA, link: Any = None) -> CallTools:
    return CallTools(
        call_sid="CAph",
        caller=caller,
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        aware_at=FRI,
        photo_link=link,
    )


def test_links_are_single_use_and_expire() -> None:
    clock = [FRI]
    links = PhotoLinks(now=lambda: clock[0])
    tok = links.issue("CA1")
    assert links.peek(tok) == "CA1"
    assert links.redeem(tok) == "CA1"
    assert links.redeem(tok) is None
    tok2 = links.issue("CA2")
    clock[0] = FRI + timedelta(minutes=16)
    assert links.peek(tok2) is None
    assert links.peek("nope") is None


def test_sniff_image_by_bytes() -> None:
    assert sniff_image(JPEG) == "image/jpeg"
    assert sniff_image(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image(b"<svg xmlns=") is None
    assert sniff_image(b"%PDF-1.7") is None


class FakeVision:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload, self.requests = payload, []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **req: Any) -> SimpleNamespace:
        self.requests.append(req)
        return SimpleNamespace(content=[text(json.dumps(self.payload))])


MOULD = {
    "usable": True,
    "hazards": ["black mould"],
    "evidence": "Black mould behind the cot, about a metre wide.",
    "severity": "emergency",
}


async def test_assess_photo_uses_high_effort_and_structured_output() -> None:
    vision = FakeVision(MOULD)
    a = await assess_photo(vision, JPEG, "image/jpeg", report="mould", household=["under_5"])
    assert a.severity is Severity.EMERGENCY and a.usable
    req = vision.requests[0]
    assert req["output_config"]["effort"] == "high"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert req["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"


async def test_unusable_photo_never_raises() -> None:
    a = await assess_photo(
        FakeVision({**MOULD, "usable": False}), JPEG, "image/jpeg", report="", household=[]
    )
    assert a.severity is Severity.ROUTINE


async def test_photo_raises_case_and_deadline_after_case_exists() -> None:
    t = tools()
    await t.run("record_hazard_facts", DAMP)
    await t.run("create_case", {"summary": "Ceiling damp."})
    out = t.apply_photo(MOULD, Severity.EMERGENCY)
    assert out["raised"] and out["severity_now"] == "emergency"
    assert out["say_deadline"] == "We'll make your home safe by 2pm tomorrow."
    case = t.store.case_for_call("CAph")
    assert case is not None and case.severity is Severity.EMERGENCY
    assert "make_safe_by" in case.deadlines
    assert t.trace[-1]["tool"] == "assess_photo"


async def test_photo_never_lowers() -> None:
    t = tools()
    await t.run("record_hazard_facts", {**DAMP, "model_severity": "emergency"})
    out = t.apply_photo({**MOULD, "severity": "routine"}, Severity.ROUTINE)
    assert not out["raised"] and out["severity_now"] == "emergency"


async def test_send_photo_link() -> None:
    with pytest.raises(ToolError):
        await tools().run("send_photo_link", {})
    t = tools(link=lambda sid: f"https://x.example/p/{sid}")
    assert (await t.run("send_photo_link", {})) == {"sent": True}
    assert isinstance(t.messenger, RecordingMessenger)
    assert "https://x.example/p/CAph" in t.messenger.sent[0][1]
    assert (await tools(US, link=lambda s: "u").run("send_photo_link", {}))["sent"] is False
    await t.run("record_hazard_facts", DAMP)
    await t.run("create_case", {"summary": "x"})
    case = t.store.case_for_call("CAph")
    assert case is not None and [m["kind"] for m in case.sms] == ["photo_link", "confirmation"]


def test_aliases_from_env() -> None:
    assert aliases_from_env(" +447700900555=T-1001 ,bad, +4477=T-2") == {
        "+447700900555": "T-1001",
        "+4477": "T-2",
    }
    assert aliases_from_env(None) == {}


class StubHandler:
    def __init__(self) -> None:
        self.tools = tools()
        self.call = SimpleNamespace(call_sid="CAph")
        self.got: list[PhotoAssessment] = []

    def photo_arrived(self, a: PhotoAssessment) -> None:
        self.got.append(a)


def photo_app() -> tuple[TestClient, PhotoLinks, MemoryPhotoSink, StubHandler]:
    app = FastAPI()
    links, sink, stub = PhotoLinks(), MemoryPhotoSink(), StubHandler()
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="t", origin_verify_secret="sec"
    )
    add_photo_routes(
        app,
        settings=settings,
        links=links,
        sink=sink,
        client=FakeVision(MOULD),
        live={"CAph": stub},  # type: ignore[dict-item]
        landlord="Northmere Homes",
    )
    return TestClient(app, headers={"x-origin-verify": "sec"}), links, sink, stub


def test_upload_page_flow() -> None:
    client, links, sink, stub = photo_app()
    tok = links.issue("CAph")
    assert client.get(f"/p/{tok}").status_code == 200
    assert client.get(f"/p/{tok}", headers={"x-origin-verify": "wrong"}).status_code == 404
    bad = client.post(f"/p/{tok}", files={"photo": ("a.jpg", b"<svg/>", "image/jpeg")})
    assert bad.status_code == 400
    ok = client.post(f"/p/{tok}", files={"photo": ("a.jpg", JPEG, "image/jpeg")})
    assert ok.status_code == 200 and "go back to your call" in ok.text
    assert list(sink.saved) == ["photos/CAph/1"]
    for _ in range(50):
        if stub.got:
            break
        time.sleep(0.02)
    assert stub.got and stub.got[0].severity is Severity.EMERGENCY
    again = client.post(f"/p/{tok}", files={"photo": ("a.jpg", JPEG, "image/jpeg")})
    assert again.status_code == 410


class Wire:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, msg: dict[str, Any]) -> None:
        self.sent.append(msg)


async def test_photo_turn_speaks_with_note_after_user_turn() -> None:
    wire = Wire()
    client = FakeAgentClient([round_(text("Thanks. I can see black mould behind the cot."))])
    h = AwaabCall(
        RelayCall("CAph", wire, silence_timeout_s=None),
        client=client,
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        registry={},
    )
    await h.on_setup({"from": PRIYA})
    assert h.registry["CAph"] is h
    await h._photo_turn(PhotoAssessment(Severity.EMERGENCY, ["mould"], "Mould.", True))
    msgs = client.requests[0]["messages"]
    assert [m["role"] for m in msgs][:3] == ["user", "system", "assistant"]
    assert "Photo assessment" in msgs[1]["content"]
    assert any(m.get("token") == "Thanks. I can see black mould behind the cot." for m in wire.sent)
    await h.on_close()
    assert "CAph" not in h.registry


def test_create_wires_relay_and_photo_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    from awaab.server import create
    from awaab.sms import TwilioMessenger

    for var in ("TWILIO_ACCOUNT_SID", "TWILIO_SMS_FROM"):
        monkeypatch.delenv(var, raising=False)
    assert TwilioMessenger.from_env() is None
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="t", origin_verify_secret=None
    )
    app = create(settings=settings, client=FakeVision(MOULD))
    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/healthz", "/twiml", "/relay", "/p/{token}"} <= paths
    assert TestClient(app).get("/p/unknown").status_code == 410


async def test_twilio_messenger_posts_form(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    from awaab.sms import TwilioMessenger

    seen: dict[str, Any] = {}

    def handle(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"] = str(req.url), req.content.decode()
        return httpx.Response(201, json={"sid": "SM123"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw)
    )
    sid = await TwilioMessenger("AC1", "tok", "MG9").send("+447700900101", "Hi")
    assert sid == "SM123" and seen["url"].endswith("/Accounts/AC1/Messages.json")
    assert "MessagingServiceSid=MG9" in seen["body"]
