"""The tools the Awaab Line agent calls during a call.

The model chooses which tool to call and what to ask. Code decides everything with legal weight:
who the caller is (from the Twilio session, never from tool input), severity (raise-only),
deadlines, the case reference and every word of the SMS.

Each call gets one CallTools; `run(name, args)` matches relay_core's ToolRunner signature and
records an audit trace that the dashboard shows live.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from awaab import deadlines as dl
from awaab import followup
from awaab.mail import Mailer, case_email
from awaab.postcodes import PostcodeLookup, tidy
from awaab.slots import Calendar, Slot
from awaab.sms import Messenger, appointment, confirmation, is_uk_mobile, photo_request
from awaab.store import Case, Store, Tenancy
from awaab.triage import Category, Facts, Occupants, Severity, TriageResult, triage
from relay_core.security import mask_phone

MAX_QUESTIONS = 2
PATTERN_WINDOW_DAYS = 365

SEVERITY_WORDS = {
    Severity.ROUTINE: "routine",
    Severity.SIGNIFICANT: "significant",
    Severity.EMERGENCY: "emergency",
    Severity.EXTERNAL_EMERGENCY: "external_emergency",
}
WORDS_SEVERITY = {v: k for k, v in SEVERITY_WORDS.items()}


class ToolError(ValueError):
    """A problem the model can fix (shown to it as an error tool result)."""


# ---- tool definitions for the Messages API ------------------------------------------------------


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(deepcopy(defs[node["$ref"].split("/")[-1]]))
            return {k: walk(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    out: dict[str, Any] = walk(schema)
    return out


def _facts_schema() -> dict[str, Any]:
    schema = _inline_refs(Facts.model_json_schema())
    props = schema["properties"]
    props["model_severity"] = {
        "type": "string",
        "enum": list(WORDS_SEVERITY),
        "description": "Your own view of severity. It can only raise the rules' result.",
    }
    props["uncertain"]["description"] = (
        "True if the report is unclear or contradictory. Treated as an emergency pending review."
    )
    props["tenure_social"]["description"] = (
        "False if the caller rents privately or owns the home; null if they are unsure."
    )
    return schema


_OCCUPANT_FIELDS = _inline_refs(Occupants.model_json_schema())

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "identify_caller",
        "description": (
            "Find the caller's tenancy. Call it first with no input: it uses the number they "
            "called from. If that finds nothing, ask for their postcode and house or flat number "
            "and call again with them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "postcode": {"type": "string", "maxLength": 10},
                "house": {"type": "string", "maxLength": 20, "description": "House or flat no."},
                "street": {"type": "string", "maxLength": 60, "description": "If they say it."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_repair_history",
        "description": (
            "Past and open repairs at the caller's home. Call it together with identify_caller "
            "at the start of the call. A repeat problem in the last 12 months is flagged as a "
            "pattern; mention it to the caller."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "record_hazard_facts",
        "description": (
            "Record what the caller has described, as structured facts, and get the severity. "
            "Call again whenever you learn more; severity never goes down. Ask only the "
            "questions it returns, at most two in the whole call, and none once it is an "
            "emergency."
        ),
        "input_schema": _facts_schema(),
    },
    {
        "name": "check_vulnerability",
        "description": (
            "Record who lives in the home when the caller mentions a baby, pregnancy, older "
            "person, or a breathing, immune or disability need. It can only raise priority."
        ),
        "input_schema": _OCCUPANT_FIELDS,
    },
    {
        "name": "compute_deadlines",
        "description": (
            "The legal deadlines under Awaab's Law for this report, worked out in code. Read the "
            "spoken words to the caller exactly; never work out or change a date yourself."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "create_case",
        "description": (
            "Open the case once you have the facts. Returns the reference to read out and texts "
            "the caller a confirmation. Safe to call twice; the second call returns the same "
            "case."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Two or three plain sentences for the repairs team.",
                }
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_photo_link",
        "description": (
            "Text the caller a link to send a photo of the problem while they stay on the line. "
            "Offer it for anything visible (mould, damp, leaks, damage, wiring), but not for gas "
            "or fire. Keep talking while they take it; the result arrives on its own."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "find_contractor_slots",
        "description": (
            "Free visit slots from the right repair team that finish before the legal deadline. "
            "Call after record_hazard_facts. Offer the caller up to three, using each say text."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "book_appointment",
        "description": (
            "Book the slot the caller chose, by its slot_id from find_contractor_slots. If it "
            "has just gone, offer another."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"slot_id": {"type": "string", "maxLength": 40}},
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "transfer_to_officer",
        "description": (
            "Put the caller through to the on-call housing officer. Only for emergencies, after "
            "create_case, when the caller asks for a person or is distressed, or the hazard is "
            "getting worse. Say the say text, then stop talking: the line transfers."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string", "maxLength": 200}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "end_call",
        "description": (
            "Hang up after you have said goodbye, once the caller has nothing else to report."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}

FOLLOW_UP_TOOL_SPECS: list[dict[str, Any]] = [
    _BY_NAME["find_contractor_slots"],
    _BY_NAME["book_appointment"],
    {
        "name": "record_follow_up",
        "description": (
            "Record what the tenant told you on this follow-up call: whether the repair visit "
            "happened, and whether they rebooked. Call it before you say goodbye."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": ["visited", "rebooked", "declined", "wrong_person", "worse"],
                    "description": (
                        "visited: the contractor came; rebooked: a new slot is booked; declined: "
                        "they don't want a new slot; wrong_person: not the tenant; worse: the "
                        "problem has got worse."
                    ),
                },
                "note": {"type": "string", "maxLength": 300},
            },
            "required": ["outcome"],
            "additionalProperties": False,
        },
    },
    _BY_NAME["end_call"],
]


# ---- per-call state and tool runner ----------------------------------------------------------


@dataclass
class CallTools:
    call_sid: str
    caller: str  # E.164, from the Twilio setup message
    store: Store
    messenger: Messenger
    holidays: dl.BankHolidays
    now: Callable[[], datetime] = dl.utc_now
    aware_at: datetime = field(default_factory=dl.utc_now)
    tenancy: Tenancy | None = None
    facts: Facts | None = None
    occupants: Occupants = field(default_factory=Occupants)
    result: TriageResult | None = None
    severity_floor: Severity = Severity.ROUTINE
    asked: set[str] = field(default_factory=set)
    questions_asked: int = 0
    ending: bool = False
    photo_link: Callable[[str], str] | None = None  # call_sid -> upload URL
    calendar: Calendar | None = None
    offered: dict[str, Slot] = field(default_factory=dict)
    booked: Slot | None = None
    texts: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, str]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    postcode_lookup: PostcodeLookup | None = None  # postcodes.io in production
    address_given: dict[str, Any] | None = None
    sms_status_url: Callable[[str], str] | None = None  # call_sid -> Twilio StatusCallback URL
    mailer: Mailer | None = None  # repairs-team handoff email (Resend); None = off
    transfer_enabled: bool = False  # an on-call number is configured
    transfer: dict[str, Any] | None = None  # set when the call should go to the officer
    staff_url: str | None = None
    follow_up_case: Case | None = None  # set on an outbound follow-up call

    def resume(self, case: Case) -> None:
        """Pick up an existing case on a follow-up call. The case keeps its own triage result:
        nothing on this call can lower it."""
        self.follow_up_case = case
        self.aware_at = case.aware_at
        self.severity_floor = case.severity
        self.result = TriageResult(
            category=case.category,
            severity=case.severity,
            awaab_applies=case.awaab_applies,
            human_review=case.human_review,
            reasons=case.reasons,
            sources={},
            questions=[],
        )
        self.texts = case.sms  # texts sent on this call show on the case
        fu = case.follow_up if case.follow_up is not None else {}
        self.transcript = fu.setdefault("transcript", [])
        self.trace = case.trace

    async def run(self, name: str, args: dict[str, Any]) -> Any:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            raise ToolError(f"Unknown tool {name}.")
        started = time.perf_counter()
        entry: dict[str, Any] = {"at": self.now().isoformat(), "tool": name, "args": args}
        try:
            out = await handler(**args)
        except ValidationError as exc:
            entry["error"] = exc.errors(include_url=False, include_input=False)
            self.trace.append(entry)
            raise ToolError(f"Invalid input: {entry['error']}") from exc
        except (ToolError, TypeError) as exc:
            entry["error"] = str(exc)
            self.trace.append(entry)
            raise ToolError(str(exc)) from exc
        entry["result"] = out
        entry["ms"] = round((time.perf_counter() - started) * 1000, 1)
        self.trace.append(entry)
        self._persist()
        return out

    def _persist(self) -> None:
        case = self.store.case_for_call(self.call_sid)
        if case is not None:
            self.store.save(case)

    # -- identity ---------------------------------------------------------------------------

    async def _tool_identify_caller(
        self, postcode: str | None = None, house: str | None = None, street: str | None = None
    ) -> dict[str, Any]:
        found, how = self.store.tenancy_by_phone(self.caller), "caller number"
        check: dict[str, Any] | None = None
        if found is None and postcode:
            check = await self._check_postcode(postcode)
            self.address_given = {
                "house": (house or "").strip() or None,
                "street": (street or "").strip() or None,
                **check,
            }
            if house:
                found, how = self.store.tenancy_by_address(postcode, house), "postcode and house"
        if found is None:
            out: dict[str, Any] = {"found": False}
            if not postcode:
                out["next"] = "Ask for their postcode and house or flat number."
            elif check and check.get("valid") is False:
                out["postcode_check"] = "not a real UK postcode"
                out["next"] = "Read the postcode back and ask them to confirm or correct it."
            else:
                if check and check.get("valid"):
                    out["postcode_check"] = f"real postcode in {check.get('district') or 'the UK'}"
                out["next"] = (
                    "Not one of our tenancies. Carry on; the case will go to human review "
                    "with the address they gave."
                )
            return out
        self.tenancy = found
        self.occupants = _merge(self.occupants, found.household)
        if found.household.any:
            self.asked.add("occupants")  # already on record: don't ask again
        return {
            "found": True,
            "matched_by": how,
            "first_name": found.first_name,
            "address": found.address,
            "landlord": self.store.landlord,
            "tenure": found.tenure,
            "household_on_record": [k for k, v in found.household.model_dump().items() if v],
        }

    async def _check_postcode(self, postcode: str) -> dict[str, Any]:
        if self.postcode_lookup is None:
            return {"checked": False, "valid": None, "postcode": tidy(postcode), "district": None}
        try:
            return await self.postcode_lookup(postcode)
        except Exception:  # noqa: BLE001 - a lookup failure must not break the call
            return {"checked": False, "valid": None, "postcode": tidy(postcode), "district": None}

    async def _tool_get_repair_history(self) -> dict[str, Any]:
        if self.tenancy is None:
            self.tenancy = self.store.tenancy_by_phone(self.caller)
        if self.tenancy is None:
            return {"cases": [], "repeat_in_last_12_months": [], "note": "Caller not identified."}
        today = dl.london_date(self.now())
        past = self.store.history(self.tenancy.property_id)
        recent: dict[Category, int] = {}
        for c in past:
            if (today - c.opened).days <= PATTERN_WINDOW_DAYS:
                recent[c.category] = recent.get(c.category, 0) + 1
        return {
            "cases": [
                {
                    "reference": c.id,
                    "category": c.category.value,
                    "opened": c.opened.isoformat(),
                    "status": "open" if c.closed is None else "closed",
                    "outcome": c.outcome,
                }
                for c in sorted(past, key=lambda c: c.opened, reverse=True)
            ],
            "repeat_in_last_12_months": [k.value for k, n in recent.items() if n >= 2],
        }

    # -- triage -------------------------------------------------------------------------------

    async def _tool_record_hazard_facts(self, **raw: Any) -> dict[str, Any]:
        view = raw.pop("model_severity", None)
        if view is not None:
            if view not in WORDS_SEVERITY:
                raise ToolError(f"model_severity must be one of {list(WORDS_SEVERITY)}.")
            raw["model_severity"] = WORDS_SEVERITY[view]
        facts = Facts.model_validate(raw)
        if self.tenancy is not None and not self.tenancy.social:
            facts = facts.model_copy(update={"tenure_social": False})
        self.occupants = _merge(self.occupants, facts.occupants)
        self.facts = facts
        return self._triage()

    async def _tool_check_vulnerability(self, **flags: bool) -> dict[str, Any]:
        stated = Occupants.model_validate(flags)
        self.occupants = _merge(self.occupants, stated)
        self.asked.add("occupants")
        if self.facts is None:
            return {"recorded": [k for k, v in self.occupants.model_dump().items() if v]}
        return self._triage()

    def _triage(self) -> dict[str, Any]:
        assert self.facts is not None
        facts = self.facts.model_copy(update={"occupants": self.occupants})
        result = triage(facts, today=dl.london_date(self.now()), asked=self.asked)
        severity = max(result.severity, self.severity_floor)
        self.severity_floor = severity
        room = max(MAX_QUESTIONS - self.questions_asked, 0)
        pairs = list(zip(result.question_keys, result.questions, strict=True))
        pairs = pairs[:room] if severity < Severity.EMERGENCY else []
        questions = [q for _, q in pairs]
        self.asked.update(key for key, _ in pairs)
        self.questions_asked += len(pairs)
        self.result = result.model_copy(update={"severity": severity, "questions": questions})
        out: dict[str, Any] = {
            "severity": SEVERITY_WORDS[severity],
            "awaab_law_applies": result.awaab_applies,
            "human_review": result.human_review,
            "reasons": result.reasons,
            "ask_next": questions,
        }
        if severity is Severity.EXTERNAL_EMERGENCY:
            out["say_now"] = (
                "Tell the caller to call 999 now if anyone is in danger, or 0800 111 999 for a "
                "gas smell, then open the case."
            )
        return out

    # -- deadlines and case ---------------------------------------------------------------------

    async def _tool_compute_deadlines(self) -> dict[str, Any]:
        return self._deadlines()[1]

    def _deadlines(self) -> tuple[dict[str, str], dict[str, Any]]:
        if self.result is None:
            raise ToolError("Record the hazard facts first.")
        now, sev = self.now(), self.result.severity
        if sev >= Severity.EMERGENCY:
            e = dl.emergency(self.aware_at)
            words = dl.spoken_time(e.make_safe_by, now)
            return (
                {"make_safe_by": e.make_safe_by.isoformat()},
                {"kind": "emergency", "say": f"We'll make your home safe {words}.", "words": words},
            )
        if sev is Severity.SIGNIFICANT and self.result.awaab_applies:
            s = dl.significant(self.aware_at, self.holidays)
            day = dl.spoken_date(s.investigate_by.date())
            return (
                {
                    "investigate_by": s.investigate_by.isoformat(),
                    "follow_up_at": s.follow_up_at.isoformat(),
                },
                {
                    "kind": "significant",
                    "say": (
                        f"We'll investigate by {day}, and send you a written summary within "
                        "three working days after that."
                    ),
                    "words": f"by {day}",
                },
            )
        return (
            {},
            {
                "kind": "none",
                "say": "There's no Awaab's Law deadline for this one; we'll arrange the repair.",
            },
        )

    async def _tool_create_case(self, summary: str) -> dict[str, Any]:
        existing = self.store.case_for_call(self.call_sid)
        if existing is not None:
            return self._case_reply(existing)
        if self.result is None:
            raise ToolError("Record the hazard facts first.")
        stored, spoken = self._deadlines()
        result = self.result
        case = Case(
            reference=reference_for(self.call_sid),
            call_sid=self.call_sid,
            tenancy_id=self.tenancy.id if self.tenancy else None,
            property_id=self.tenancy.property_id if self.tenancy else None,
            category=result.category,
            severity=result.severity,
            awaab_applies=result.awaab_applies,
            human_review=result.human_review or self.tenancy is None,
            summary=summary.strip(),
            reasons=result.reasons,
            aware_at=self.aware_at,
            deadlines=stored,
            trace=self.trace,
            transcript=self.transcript,
            caller_name=self.tenancy.first_name if self.tenancy else None,
            address_given=None if self.tenancy else self.address_given,
        )
        case = self.store.put_case(case)
        if case.follow_up is None:
            reachable = self.store.callback_number(case.tenancy_id) is not None
            case.follow_up = followup.plan(case, callable_number=reachable)
        if self.booked is not None:
            case.appointment = self._appointment_record(self.booked)
        body = confirmation(
            landlord=self.store.landlord,
            reference=case.reference,
            severity=case.severity,
            awaab_applies=case.awaab_applies,
            deadline_words=spoken.get("words"),
            appointment_words=self.booked.spoken(self.now()) if self.booked else None,
        )
        case.sms = self.texts  # the same list: later texts show on the case too
        await self._text(body, kind="confirmation")
        return self._case_reply(case)

    async def _text(self, body: str, *, kind: str) -> str:
        record: dict[str, Any] = {"kind": kind, "to": mask_phone(self.caller), "body": body}
        if is_uk_mobile(self.caller):
            try:
                callback = self.sms_status_url(self.call_sid) if self.sms_status_url else None
                record["sid"] = await self.messenger.send(self.caller, body, callback)
                record["status"] = "sent"
            except Exception as exc:  # noqa: BLE001 - a failed text must not end the call
                record["status"] = f"failed: {type(exc).__name__}"
        else:
            record["status"] = "not_sent_non_uk"  # shown on the dashboard instead
        self.texts.append(record)
        return str(record["status"])

    async def _tool_send_photo_link(self) -> dict[str, Any]:
        if self.photo_link is None:
            raise ToolError("Photo upload isn't available on this line; carry on without it.")
        if not is_uk_mobile(self.caller):
            return {"sent": False, "say": "I can't text this number, so we'll carry on without."}
        link = self.photo_link(self.call_sid)
        status = await self._text(
            photo_request(landlord=self.store.landlord, link=link), kind="photo_link"
        )
        return {"sent": status == "sent"}

    def apply_photo(self, assessment: dict[str, Any], severity: Severity) -> dict[str, Any]:
        """Fold a photo assessment into the call. Severity can only go up."""
        before = self.severity_floor
        after = max(before, severity)
        self.severity_floor = after
        out: dict[str, Any] = {
            **assessment,
            "severity_before": SEVERITY_WORDS[before],
            "severity_now": SEVERITY_WORDS[after],
            "raised": after > before,
        }
        if self.result is not None and after > self.result.severity:
            reasons = [*self.result.reasons, f"Photo: {assessment.get('evidence', '')}".strip()]
            sources = {**self.result.sources, "photo": severity}
            self.result = self.result.model_copy(
                update={"severity": after, "reasons": reasons, "sources": sources}
            )
            case = self.store.case_for_call(self.call_sid)
            stored, spoken = self._deadlines()
            if case is not None:
                case.severity, case.reasons, case.deadlines = after, reasons, stored
            out["say_deadline"] = spoken["say"]
        self.trace.append({"at": self.now().isoformat(), "tool": "assess_photo", "result": out})
        self._persist()
        return out

    async def _tool_find_contractor_slots(self) -> dict[str, Any]:
        if self.result is None:
            raise ToolError("Record the hazard facts first.")
        if self.calendar is None:
            raise ToolError("Booking isn't available on this line; the team will call back.")
        stored, _ = self._deadlines()
        due = stored.get("make_safe_by") or stored.get("investigate_by")
        by = datetime.fromisoformat(due) if due else None
        slots = self.calendar.free_slots(
            self.result.category, self.result.severity, self.now(), by
        )[:3]
        self.offered = {s.id: s for s in slots}
        if not slots:
            return {
                "slots": [],
                "say": "I can't see a visit before the deadline, so the team will call you today "
                "to arrange it.",
            }
        return {"slots": [{"slot_id": s.id, "say": s.spoken(self.now())} for s in slots]}

    async def _tool_book_appointment(self, slot_id: str) -> dict[str, Any]:
        if self.calendar is None:
            raise ToolError("Booking isn't available on this line.")
        slot = self.offered.get(slot_id)
        if slot is None:
            raise ToolError("Use a slot_id from the latest find_contractor_slots result.")
        if not self.calendar.book(slot, self.call_sid):
            self.offered.pop(slot_id)
            return {"booked": False, "say": "Sorry, that slot has just been taken."}
        self.booked = slot
        words = slot.spoken(self.now())
        case = self.store.case_for_call(self.call_sid)
        if case is not None:
            case.appointment = self._appointment_record(slot)
            if self.follow_up_case is not None and case.follow_up is not None:
                case.follow_up["outcome"] = "rebooked"
            await self._text(
                appointment(
                    landlord=self.store.landlord,
                    reference=case.reference,
                    appointment_words=words,
                ),
                kind="appointment",
            )
        return {"booked": True, "say": f"That's booked for {words}."}

    def say(self, who: str, text: str) -> None:
        """Keep the transcript for the dashboard (synthetic tenancies; numbers never stored)."""
        if text.strip():
            self.transcript.append({"at": self.now().isoformat(), "who": who, "text": text})
            self._persist()

    def _appointment_record(self, slot: Slot) -> dict[str, str]:
        return {
            "slot_id": slot.id,
            "start": slot.start.isoformat(),
            "end": slot.end.isoformat(),
            "contractor": slot.contractor,
        }

    async def handoff(self) -> dict[str, Any] | None:
        """Email the case to the repairs team once, after the call. Never raises."""
        case = self.store.case_for_call(self.call_sid)
        if case is None or self.mailer is None or case.handoff is not None:
            return None
        case.handoff = {"status": "sending"}
        subject, body = case_email(case, landlord=self.store.landlord, staff_url=self.staff_url)
        try:
            case.handoff = {"status": "sent", "id": await self.mailer.send(subject, body)}
        except Exception as exc:  # noqa: BLE001 - email failure must not affect the caller
            case.handoff = {"status": f"failed: {type(exc).__name__}"}
        self.store.save(case)
        return case.handoff

    def sms_status(self, sid: str, status: str, error: str | None) -> bool:
        """Apply a Twilio delivery callback to the matching text. True if one matched."""
        return apply_sms_status(self.texts, sid, status, error)

    async def _tool_transfer_to_officer(self, reason: str) -> dict[str, Any]:
        if not self.transfer_enabled:
            raise ToolError("No on-call officer line is set up. Carry on and close the call.")
        case = self.store.case_for_call(self.call_sid)
        if case is None:
            raise ToolError("Create the case first, so the officer has the reference.")
        if case.severity < Severity.EMERGENCY:
            raise ToolError("Transfers are for emergencies only. Carry on and close the call.")
        self.transfer = {"reason": "transfer", "call_sid": self.call_sid, "why": reason[:200]}
        self.ending = True
        case.handoff_note = reason[:200]
        self.store.save(case)
        return {
            "transferring": True,
            "say": "I'm putting you through to our on-call officer now. Please stay on the line.",
        }

    async def _tool_record_follow_up(self, outcome: str, note: str = "") -> dict[str, Any]:
        case = self.follow_up_case
        if case is None or case.follow_up is None:
            raise ToolError("This isn't a follow-up call.")
        allowed = {"visited", "rebooked", "declined", "wrong_person", "worse"}
        if outcome not in allowed:
            raise ToolError(f"outcome must be one of {sorted(allowed)}.")
        if outcome == "rebooked" and case.follow_up.get("outcome") != "rebooked":
            raise ToolError("Book the new slot with book_appointment first.")
        case.follow_up["outcome"] = outcome
        if note.strip():
            case.follow_up["note"] = note.strip()[:300]
        if outcome in {"declined", "wrong_person", "worse"}:
            case.human_review = True  # a person picks it up; nothing here lowers priority
        if outcome == "visited" and case.appointment:
            case.appointment["status"] = "attended"
        self.store.save(case)
        out: dict[str, Any] = {"recorded": outcome}
        if outcome == "worse":
            out["say"] = (
                "Thanks for telling me. I've flagged this for our team to call you today. If "
                "anyone is in danger, call 999."
            )
        return out

    async def _tool_end_call(self) -> dict[str, Any]:
        self.ending = True
        return {"ending": True}

    def _case_reply(self, case: Case) -> dict[str, Any]:
        confirmations = [t for t in case.sms if t.get("kind") == "confirmation"]
        status = confirmations[0]["status"] if confirmations else "none"
        return {
            "reference": case.reference,
            "say_reference": spell_reference(case.reference),
            "severity": SEVERITY_WORDS[case.severity],
            "text_message": "sent" if status == "sent" else "not sent",
            "human_review": case.human_review,
        }


# ---- helpers ------------------------------------------------------------------------------------


def _merge(a: Occupants, b: Occupants) -> Occupants:
    """Union of two households: a flag once set stays set."""
    x, y = a.model_dump(), b.model_dump()
    return Occupants(**{k: x[k] or y[k] for k in x})


def reference_for(call_sid: str) -> str:
    """Stable per call, so a reconnect or retry can never make a second case."""
    digest = int(hashlib.sha256(call_sid.encode()).hexdigest(), 16)
    return f"AWB-{digest % 1_000_000:06d}"


def spell_reference(reference: str) -> str:
    """'AWB-472109' -> 'A W B, 4 7 2, 1 0 9' so text-to-speech reads it clearly."""
    letters, digits = reference.split("-")
    return f"{' '.join(letters)}, {' '.join(digits[:3])}, {' '.join(digits[3:])}"


def apply_sms_status(texts: list[dict[str, Any]], sid: str, status: str, error: str | None) -> bool:
    for t in texts:
        if t.get("sid") == sid:
            t["delivery"] = status
            if error:
                t["error_code"] = error
            return True
    return False
