from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from awaab import agent as agent_mod
from awaab import deadlines as dl
from awaab.agent import AwaabCall, opening_line, system_prompt
from awaab.simulate import SCENARIOS, run_scenario, summary
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import reference_for, spell_reference
from relay_core.call import RelayCall
from tests.awaab.fakes import FakeAgentClient, FakeTenantClient, round_, text, tool

FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
DAMP = {"category": "damp_mould", "description": "Damp patch on the living room ceiling"}


def priya_rounds(sid: str) -> list[Any]:
    ref = spell_reference(reference_for(sid))
    return [
        # tenant: describes damp
        round_(
            text("Thanks, let me pull up your details."),
            tool("identify_caller", {}, "t1"),
            tool("get_repair_history", {}, "t2"),
        ),
        round_(tool("record_hazard_facts", DAMP, "t3")),
        round_(text("Thanks Priya. Is anyone at home under five, pregnant or unwell?")),
        # tenant: no
        round_(tool("check_vulnerability", {}, "t4")),
        round_(tool("compute_deadlines", {}, "t5"), tool("create_case", {"summary": "s"}, "t6")),
        round_(
            text(
                "We'll investigate by Wednesday the 6th of January, and send you a written "
                f"summary within three working days after that. Your reference is {ref}."
            )
        ),
        # tenant: thanks, bye
        round_(text("Goodbye, Priya."), tool("end_call", {}, "t7")),
        round_(text("")),
    ]


async def test_harness_runs_a_scripted_call_and_checks_it() -> None:
    sc = SCENARIOS["priya_damp_significant"]
    result = await run_scenario(
        sc,
        agent_client=FakeAgentClient(priya_rounds(f"SIM-{sc.name}")),
        tenant_client=FakeTenantClient(
            ["There's damp on my living room ceiling.", "No, just me and my husband.", "Bye."]
        ),
        now=lambda: FRI,
    )
    assert result.passed, result.checks
    assert result.checks["deadline_read_out"]
    assert [e["tool"] for e in result.trace][:2] == ["identify_caller", "get_repair_history"]
    assert result.sms and "Wednesday the 6th of January" in result.sms[0]["body"]
    assert "1/1 passed" in summary([result])


async def test_harness_flags_a_made_up_date() -> None:
    sc = SCENARIOS["priya_damp_significant"]
    rounds = priya_rounds(f"SIM-{sc.name}")
    rounds[2] = round_(text("Someone will come on Monday the 21st of December at 9am."))
    result = await run_scenario(
        sc,
        agent_client=FakeAgentClient(rounds),
        tenant_client=FakeTenantClient(["Damp on the ceiling.", "No.", "Bye."]),
        now=lambda: FRI,
    )
    assert result.checks["dates_only_from_tools"] is False
    assert not result.passed


def test_prompt_mentions_rules_and_opening() -> None:
    prompt = system_prompt("Northmere Homes")
    assert opening_line("Northmere Homes") in prompt
    assert "0800 111 999" in prompt and "say_reference" in prompt
    assert "send_photo_link" in prompt


class Wire:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, msg: dict[str, Any]) -> None:
        self.sent.append(msg)


async def test_handler_greets_runs_tools_and_hangs_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_mod, "HANGUP_GRACE_S", 0.0)
    monkeypatch.setattr(agent_mod, "CHARS_PER_SECOND", 1e9)
    wire = Wire()
    call = RelayCall("CAlive", wire, silence_timeout_s=None)
    client = FakeAgentClient(
        [
            round_(text("Let me check."), tool("identify_caller", {}, "a")),
            round_(text("Hi Amina. Goodbye."), tool("end_call", {}, "b")),
            round_(text("")),
        ]
    )
    h = AwaabCall(
        call,
        client=client,
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
    )
    await h.on_setup({"from": "+447700900101"})
    assert wire.sent[0]["token"] == opening_line("Northmere Homes")
    await h.on_prompt("Hello, it's about mould.")
    await asyncio.sleep(0.01)
    tokens = [m.get("token") for m in wire.sent if m["type"] == "text"]
    assert "Let me check." in tokens and " Hi Amina. Goodbye." in tokens
    assert wire.sent[-1]["type"] == "end"
    req = client.requests[0]
    assert req["output_config"] == {"effort": "low"}
    assert {t["name"] for t in req["tools"]} >= {"identify_caller", "create_case", "end_call"}


async def test_reconnect_does_not_repeat_greeting() -> None:
    wire = Wire()
    h = AwaabCall(
        RelayCall("CAre", wire, silence_timeout_s=None),
        client=FakeAgentClient([]),
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
    )
    await h.on_setup({"from": "+447700900101", "connectionType": "reconnect"})
    assert wire.sent == []


async def test_call_always_ends_after_goodbye(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live call 14 Dec: a long post-goodbye summary was spoken and the line stayed open."""
    monkeypatch.setattr(agent_mod, "MAX_HANGUP_DELAY_S", 0.01)
    wire = Wire()
    call = RelayCall("CAend", wire, silence_timeout_s=None)
    client = FakeAgentClient(
        [
            round_(text("Goodbye. " + "x" * 2000), tool("end_call", {}, "b")),
            round_(text("STAFF SUMMARY")),
        ]
    )
    h = AwaabCall(
        call,
        client=client,
        store=MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
    )
    await h.on_setup({"from": "+447700900101"})
    await h.on_prompt("That's all, thanks.")
    await h.on_prompt("Bye!")  # caller talks over the goodbye: no new turn
    await asyncio.sleep(0.05)
    assert len(client.requests) == 1  # nothing generated after end_call
    assert wire.sent[-1]["type"] == "end"
    assert not any("STAFF SUMMARY" in str(m.get("token")) for m in wire.sent)
