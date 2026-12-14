from __future__ import annotations

from datetime import UTC, datetime

import pytest

from awaab import deadlines as dl
from awaab.sms import RecordingMessenger, confirmation, is_uk_mobile
from awaab.store import MemoryStore
from awaab.tools import TOOL_SPECS, CallTools, ToolError, reference_for, spell_reference
from awaab.triage import Severity

# Friday 18 Dec 2026, 14:00 UK time (GMT).
FRI = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)
AMINA = "+447700900101"  # synthetic, under-5 on record, two damp cases this year
PRIYA = "+447700900103"  # synthetic, nothing on record
DANIEL = "+447700900104"  # synthetic, private tenant


def tools(caller: str = PRIYA, sid: str = "CA1", store: MemoryStore | None = None) -> CallTools:
    return CallTools(
        call_sid=sid,
        caller=caller,
        store=store or MemoryStore.synthetic(),
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=lambda: FRI,
        aware_at=FRI,
    )


DAMP = {"category": "damp_mould", "description": "Black mould on the bedroom wall"}


def test_specs_are_valid_tool_definitions() -> None:
    names = [t["name"] for t in TOOL_SPECS]
    assert len(names) == len(set(names))
    for t in TOOL_SPECS:
        assert t["input_schema"]["type"] == "object"
        assert "$ref" not in str(t["input_schema"])
        assert t["description"]


async def test_identify_by_caller_number_and_pattern() -> None:
    t = tools(AMINA)
    who = await t.run("identify_caller", {})
    assert who["found"] and who["first_name"] == "Amina"
    assert who["household_on_record"] == ["under_5"]
    hist = await t.run("get_repair_history", {})
    assert hist["repeat_in_last_12_months"] == ["damp_mould"]
    assert hist["cases"][0]["reference"] == "AWB-318820"  # newest first


async def test_identify_by_address_when_number_unknown() -> None:
    t = tools("+447700900999")
    assert (await t.run("identify_caller", {}))["found"] is False
    who = await t.run("identify_caller", {"postcode": "zz2 9ml", "house": "9"})
    assert who["found"] and who["matched_by"] == "postcode and house"


async def test_alias_maps_demo_phone_to_tenancy() -> None:
    store = MemoryStore.synthetic(aliases={"+447700900555": "T-1001"})
    who = await tools("+447700900555", store=store).run("identify_caller", {})
    assert who["first_name"] == "Amina"


async def test_history_works_in_parallel_with_identify() -> None:
    assert (await tools(AMINA).run("get_repair_history", {}))["repeat_in_last_12_months"]
    unknown = await tools("+447700900999").run("get_repair_history", {})
    assert unknown["cases"] == [] and unknown["note"]


async def test_end_call_sets_flag() -> None:
    t = tools()
    await t.run("end_call", {})
    assert t.ending


async def test_household_on_record_raises_damp_to_emergency_without_asking() -> None:
    t = tools(AMINA)
    await t.run("identify_caller", {})
    out = await t.run("record_hazard_facts", DAMP)
    assert out["severity"] == "emergency"
    assert out["ask_next"] == []


async def test_questions_capped_at_two_for_the_call() -> None:
    t = tools(PRIYA)
    await t.run("identify_caller", {})
    first = await t.run("record_hazard_facts", DAMP)
    assert first["severity"] == "significant" and len(first["ask_next"]) == 2
    again = await t.run("record_hazard_facts", DAMP)
    assert again["ask_next"] == []


async def test_severity_never_goes_down() -> None:
    t = tools(PRIYA)
    await t.run("record_hazard_facts", {**DAMP, "model_severity": "emergency"})
    later = await t.run("record_hazard_facts", DAMP)
    assert later["severity"] == "emergency"


async def test_vulnerability_raises_existing_report() -> None:
    t = tools(PRIYA)
    assert (await t.run("record_hazard_facts", DAMP))["severity"] == "significant"
    out = await t.run("check_vulnerability", {"pregnant": True})
    assert out["severity"] == "emergency"


async def test_gas_tells_caller_to_ring_emergency_line() -> None:
    out = await tools().run(
        "record_hazard_facts", {"category": "gas", "description": "Smell of gas", "gas_smell": True}
    )
    assert out["severity"] == "external_emergency"
    assert "0800 111 999" in out["say_now"]


async def test_private_tenant_keeps_severity_but_no_awaab_clock() -> None:
    t = tools(DANIEL)
    await t.run("identify_caller", {})
    out = await t.run("record_hazard_facts", DAMP)
    assert out["severity"] == "significant" and out["awaab_law_applies"] is False
    d = await t.run("compute_deadlines", {})
    assert d["kind"] == "none"


async def test_significant_deadline_skips_christmas() -> None:
    t = tools(PRIYA)
    await t.run("record_hazard_facts", DAMP)
    d = await t.run("compute_deadlines", {})
    assert d["kind"] == "significant"
    assert "Wednesday the 6th of January" in d["say"]


async def test_emergency_deadline_is_24_hours() -> None:
    t = tools(AMINA)
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    d = await t.run("compute_deadlines", {})
    assert d == {
        "kind": "emergency",
        "say": "We'll make your home safe by 2pm tomorrow.",
        "words": "by 2pm tomorrow",
    }


async def test_create_case_texts_fixed_wording_and_is_idempotent() -> None:
    t = tools(AMINA, sid="CAdemo")
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    first = await t.run("create_case", {"summary": "Mould in baby's room."})
    second = await t.run("create_case", {"summary": "Different words."})
    assert first == second
    assert first["reference"] == reference_for("CAdemo")
    assert first["text_message"] == "sent"
    assert isinstance(t.messenger, RecordingMessenger)
    [(to, body)] = t.messenger.sent
    assert to == AMINA
    assert "make your home safe by 2pm tomorrow" in body
    case = t.store.case_for_call("CAdemo")
    assert case is not None and case.severity is Severity.EMERGENCY
    assert case.sms[0]["to"].endswith("101") and "+44" not in case.sms[0]["to"]


async def test_non_uk_caller_gets_no_text_but_case_keeps_it() -> None:
    t = tools("+15005550006", sid="CAus")
    await t.run("record_hazard_facts", DAMP)
    out = await t.run("create_case", {"summary": "Mould."})
    assert out["text_message"] == "not sent" and out["human_review"] is True
    case = t.store.case_for_call("CAus")
    assert case is not None and case.sms[0]["status"] == "not_sent_non_uk"


async def test_text_failure_does_not_break_the_call() -> None:
    class Broken:
        async def send(self, to: str, body: str, status_callback: str | None = None) -> str:
            raise RuntimeError("twilio down")

    t = tools(AMINA, sid="CAx")
    t.messenger = Broken()
    await t.run("record_hazard_facts", DAMP)
    out = await t.run("create_case", {"summary": "Mould."})
    assert out["text_message"] == "not sent"


async def test_case_needs_facts_and_bad_input_is_reported() -> None:
    t = tools()
    with pytest.raises(ToolError):
        await t.run("create_case", {"summary": "x"})
    with pytest.raises(ToolError):
        await t.run("record_hazard_facts", {"category": "damp_mould", "description": "x", "x": 1})
    with pytest.raises(ToolError):
        await t.run("no_such_tool", {})
    assert [e["tool"] for e in t.trace] == ["create_case", "record_hazard_facts"]
    assert all("error" in e for e in t.trace)


async def test_trace_records_each_call() -> None:
    t = tools(AMINA)
    await t.run("identify_caller", {})
    await t.run("record_hazard_facts", DAMP)
    assert [e["tool"] for e in t.trace] == ["identify_caller", "record_hazard_facts"]
    assert "result" in t.trace[1] and t.trace[1]["ms"] >= 0


def test_reference_helpers() -> None:
    assert reference_for("CA1") == reference_for("CA1") != reference_for("CA2")
    assert spell_reference("AWB-472109") == "A W B, 4 7 2, 1 0 9"
    assert is_uk_mobile("+447700900101") and not is_uk_mobile("+15005550006")


def test_routine_confirmation_wording() -> None:
    body = confirmation(
        landlord="Northmere Homes",
        reference="AWB-000001",
        severity=Severity.ROUTINE,
        awaab_applies=False,
        deadline_words=None,
    )
    assert body.startswith("Northmere Homes: we've logged your report, reference AWB-000001.")
