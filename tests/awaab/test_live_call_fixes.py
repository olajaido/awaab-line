"""Fixes from the first live call on AWS (14 Dec 2026)."""

from __future__ import annotations

from datetime import UTC, datetime

from awaab import deadlines as dl
from awaab.server import aliases_from_env
from awaab.slots import Calendar
from awaab.store import MemoryStore, normalise_phone
from awaab.triage import Category, Severity
from relay_core.claude import ClaudeConversation
from tests.awaab.fakes import FakeAgentClient, round_, text, tool

HOLS = dl.BankHolidays.bundled()


def test_phone_numbers_normalise_to_e164() -> None:
    for raw in ("+44 7700 900999", "07700 900999", "0044-7700-900999", "447700900999"):
        assert normalise_phone(raw) == "+447700900999"


def test_alias_matches_whatever_format_the_owner_typed() -> None:
    aliases = aliases_from_env(" 07700 900999 = T-1001 \n+447700900998=T-1002")
    store = MemoryStore.synthetic(aliases)
    amina = store.tenancy_by_phone("+447700900999")
    assert amina is not None and amina.id == "T-1001"
    george = store.tenancy_by_phone("+447700900998")
    assert george is not None and george.id == "T-1002"


def test_emergency_slots_are_daytime_only() -> None:
    store = MemoryStore.synthetic()
    cal = Calendar(store.contractors, HOLS)
    evening = datetime(2026, 12, 14, 19, 36, tzinfo=UTC)  # 19:36 London
    slots = cal._emergency("C-01", evening)
    assert len(slots) == 5
    for s in slots:
        start, end = s.start.astimezone(dl.LONDON), s.end.astimezone(dl.LONDON)
        assert start.hour >= 7 and (end.hour, end.minute) <= (22, 0) and start.date() == end.date()
    assert slots[0].start.astimezone(dl.LONDON).hour == 7  # next morning, not 9pm-1am
    free = cal.free_slots(Category("damp_mould"), Severity.EMERGENCY, evening, None)
    assert all(s.start.astimezone(dl.LONDON).hour >= 7 for s in free)


async def test_rounds_keep_a_space_and_nothing_is_said_after_end_call() -> None:
    client = FakeAgentClient(
        [
            round_(text("Let me note it down."), tool("end_call", {}, "t1")),
            round_(text("STAFF SUMMARY: should never be generated")),
        ]
    )
    conv = ClaudeConversation(client, system="s", model="m", tools=[])
    conv.add_user("bye")
    heard: list[str] = []

    async def on_text(t: str) -> None:
        heard.append(t)

    async def run(name: str, args: dict[str, object]) -> dict[str, bool]:
        return {"ending": True}

    result = await conv.stream_turn(
        effort="low", on_text=on_text, tool_runner=run, stop_after_tools=lambda: True
    )
    assert result.text == "Let me note it down."
    assert "STAFF SUMMARY" not in "".join(heard)
    assert len(client.requests) == 1 and len(client.rounds) == 1


async def test_text_across_tool_rounds_gets_a_space() -> None:
    client = FakeAgentClient(
        [round_(text("Thanks."), tool("x", {}, "t1")), round_(text("We'll fix it."))]
    )
    conv = ClaudeConversation(client, system="s", model="m", tools=[])
    conv.add_user("hi")

    async def on_text(t: str) -> None:
        return None

    async def run(name: str, args: dict[str, object]) -> dict[str, bool]:
        return {"ok": True}

    result = await conv.stream_turn(effort="low", on_text=on_text, tool_runner=run)
    assert result.text == "Thanks. We'll fix it."
