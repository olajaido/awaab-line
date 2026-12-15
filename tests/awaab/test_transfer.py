"""Warm transfer to the on-call officer."""

from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from awaab import agent as agent_mod
from awaab import deadlines as dl
from awaab.agent import AwaabCall
from awaab.server import add_transfer_routes, transfer_twiml, whisper_text
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import ToolError
from relay_core.call import RelayCall
from relay_core.security import compute_signature
from relay_core.server import RelaySettings
from tests.awaab.fakes import FakeAgentClient, round_, text, tool
from tests.awaab.test_agent_and_harness import FRI, Wire
from tests.awaab.test_tools import AMINA, DAMP, tools

ON_CALL = "+447700900555"


async def emergency_case(sid: str = "CAtx", enabled: bool = True) -> Any:
    t = tools(AMINA, sid=sid)
    t.transfer_enabled = enabled
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    return t


async def test_transfer_needs_case_emergency_and_a_number() -> None:
    t = await emergency_case()
    with pytest.raises(ToolError, match="Create the case"):
        await t.run("transfer_to_officer", {"reason": "Wants a person"})
    await t.run("create_case", {"summary": "Mould in baby's room."})
    out = await t.run("transfer_to_officer", {"reason": "Wants a person"})
    assert out["transferring"] is True and t.ending
    assert t.transfer == {"reason": "transfer", "call_sid": "CAtx", "why": "Wants a person"}
    off = await emergency_case("CAoff", enabled=False)
    await off.run("create_case", {"summary": "x"})
    with pytest.raises(ToolError, match="No on-call"):
        await off.run("transfer_to_officer", {"reason": "x"})


def test_handoff_twiml_dials_officer_with_whisper_or_hangs_up() -> None:
    form = {"HandoffData": json.dumps({"reason": "transfer", "call_sid": "CAtx"})}
    xml = transfer_twiml(form, on_call=ON_CALL, whisper_url="https://d1.example/whisper")
    root = ET.fromstring(xml.split("?>", 1)[1])
    number = root.find("Dial/Number")
    assert number is not None and number.text == ON_CALL
    assert number.get("url") == "https://d1.example/whisper?c=CAtx"
    assert root.find("Hangup") is not None  # after an unanswered dial
    done = transfer_twiml(
        {"HandoffData": '{"reason":"completed"}'}, on_call=ON_CALL, whisper_url="x"
    )
    assert "<Dial" not in done and "<Hangup" in done
    assert "<Dial" not in transfer_twiml(form, on_call=None, whisper_url="x")


async def test_whisper_is_signed_and_reads_the_case() -> None:
    t = await emergency_case()
    await t.run("create_case", {"summary": "Mould."})
    await t.run("transfer_to_officer", {"reason": "Caller is distressed"})
    said = whisper_text(t.store.case_for_call("CAtx"))
    assert "Amina" in said and "Caller is distressed" in said and AMINA not in said
    settings = RelaySettings(
        public_base_url="https://d1.example", twilio_auth_token="tok", origin_verify_secret="s"
    )
    app = FastAPI()
    add_transfer_routes(app, settings=settings, store=t.store)
    c = TestClient(app)
    h = {"x-origin-verify": "s"}
    assert c.post("/whisper?c=CAtx", data={}, headers=h).status_code == 403
    sig = compute_signature("tok", "https://d1.example/whisper?c=CAtx", {})
    r = c.post("/whisper?c=CAtx", data={}, headers={**h, "x-twilio-signature": sig})
    assert r.status_code == 200 and "Amina" in r.text


async def test_handler_ends_relay_with_transfer_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_mod, "MAX_HANGUP_DELAY_S", 0.01)
    wire = Wire()
    client = FakeAgentClient(
        [
            round_(
                text("Let me check."),
                tool("identify_caller", {}, "a"),
                tool("record_hazard_facts", DAMP, "b"),
            ),
            round_(tool("create_case", {"summary": "Mould."}, "c")),
            round_(
                text("Putting you through."), tool("transfer_to_officer", {"reason": "asked"}, "d")
            ),
        ]
    )
    h = AwaabCall(
        RelayCall("CAh", wire, silence_timeout_s=None),
        client=client,
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        extras={"transfer_enabled": True},
    )
    await h.on_setup({"from": AMINA})
    await h.on_prompt("Mould in the baby's room, I want a person.")
    await asyncio.sleep(0.05)
    end = wire.sent[-1]
    assert end["type"] == "end"
    assert json.loads(end["handoffData"])["reason"] == "transfer"
