"""Outbound follow-up calls before a deadline slips, and the demo clock that shows them.

Code decides when to call (from the statutory deadlines), whom to call (a number on file, never
model input) and what the fallback text says. The model only runs the conversation, with a
narrow tool set: find a slot, book it, record the outcome, hang up.

The scheduler runs inside the service: every TICK_S it asks the store for follow-ups that are
due (a DynamoDB query on a sparse index, no scans), claims each one with a conditional write so
two tasks can't both ring the tenant, and asks Twilio to place the call. The call comes back
into the same agent through Conversation Relay, marked as a follow-up by a TwiML <Parameter>
that only this code sets. If nobody answers, code rebooks the first free slot before the
deadline and texts it.

The demo clock moves "now" forward for the scheduler and follow-up calls only (inbound calls
always use real time), so the video can jump to the day before an investigation deadline.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from awaab import deadlines as dl
from awaab.slots import Calendar
from awaab.sms import Messenger, follow_up_no_slot, follow_up_rebooked, is_uk_mobile
from awaab.store import Case, Store
from awaab.triage import Severity
from relay_core import twiml
from relay_core.security import mask_phone

log = logging.getLogger("awaab.followup")

EMERGENCY_CHECK_BEFORE = timedelta(hours=4)  # ring 20h in: is the home safe yet?
TICK_S = 30.0
RING_TIMEOUT_S = 25
MAX_ATTEMPTS = 1  # one call, then the text fallback; never pester a tenant
DEMO_CLOCK_MAX = timedelta(minutes=30)  # the demo clock snaps back to real time after this
PARAM = "followup"  # TwiML <Parameter> name carrying the case's call SID
UNANSWERED = {"no-answer", "busy", "failed", "canceled"}


def plan(case: Case, *, callable_number: bool) -> dict[str, Any] | None:
    """When to follow up on a new case, from its statutory deadlines. None if there's no
    deadline to protect."""
    if case.severity >= Severity.EMERGENCY and "make_safe_by" in case.deadlines:
        due = datetime.fromisoformat(case.deadlines["make_safe_by"]) - EMERGENCY_CHECK_BEFORE
        why = "check the home was made safe before the 24-hour deadline"
    elif "follow_up_at" in case.deadlines:
        due = datetime.fromisoformat(case.deadlines["follow_up_at"])
        why = "check the visit happened before the investigation deadline"
    else:
        return None
    fu: dict[str, Any] = {"due_at": due.isoformat(), "why": why, "attempts": 0}
    if callable_number:
        fu["status"] = "scheduled"
    else:
        fu["status"] = "not_scheduled"
        fu["reason"] = "no number on file that we can call"
    return fu


@dataclass
class DemoClock:
    """Real time plus an offset that staff set from the dashboard. Expires on its own."""

    real: Callable[[], datetime] = dl.utc_now
    offset: timedelta = timedelta(0)
    set_at: datetime | None = None

    def now(self) -> datetime:
        if self.set_at is not None and self.real() - self.set_at > DEMO_CLOCK_MAX:
            self.reset()
        return self.real() + self.offset

    def jump_to(self, moment: datetime) -> None:
        real = self.real()
        self.offset = max(moment - real, timedelta(0))  # forward only
        self.set_at = real

    def reset(self) -> None:
        self.offset, self.set_at = timedelta(0), None

    def describe(self) -> dict[str, Any] | None:
        if self.offset <= timedelta(0):
            return None
        return {
            "now": self.now().isoformat(),
            "ahead_hours": round(self.offset / timedelta(hours=1)),
        }


class Dialer(Protocol):
    async def place(self, to: str, twiml_doc: str, status_callback: str) -> str:
        """Start an outbound call and return its CallSid. Raise on failure."""
        ...


@dataclass
class RecordingDialer:
    placed: list[tuple[str, str, str]] = field(default_factory=list)

    async def place(self, to: str, twiml_doc: str, status_callback: str) -> str:
        self.placed.append((to, twiml_doc, status_callback))
        return f"CAout{len(self.placed):04d}"


@dataclass
class TwilioDialer:
    """Twilio Calls API with inline TwiML, so the call needs no extra webhook round trip."""

    account_sid: str
    auth_token: str = field(repr=False)
    caller_id: str  # the Twilio voice number calls come from
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls, env: dict[str, str]) -> TwilioDialer | None:
        sid, token = env.get("TWILIO_ACCOUNT_SID"), env.get("TWILIO_AUTH_TOKEN")
        caller_id = env.get("TWILIO_VOICE_FROM")
        if not (sid and token and caller_id):
            return None
        return cls(sid, token, caller_id)

    async def place(self, to: str, twiml_doc: str, status_callback: str) -> str:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Calls.json"
        data = {
            "To": to,
            "From": self.caller_id,
            "Twiml": twiml_doc,
            "Timeout": str(RING_TIMEOUT_S),
            "StatusCallback": status_callback,
            "StatusCallbackEvent": "completed",
        }
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(url, data=data, auth=(self.account_sid, self.auth_token))
        resp.raise_for_status()
        return str(resp.json()["sid"])


class FollowUps:
    def __init__(
        self,
        *,
        store: Store,
        dialer: Dialer,
        messenger: Messenger,
        calendar: Calendar,
        clock: DemoClock,
        relay: twiml.RelayOptions,
        handoff_url: str,
        status_url: Callable[[str], str],
        sms_status_url: Callable[[str], str] | None = None,
    ) -> None:
        self.store, self.dialer, self.messenger = store, dialer, messenger
        self.calendar, self.clock = calendar, clock
        self.relay, self.handoff_url = relay, handoff_url
        self.status_url, self.sms_status_url = status_url, sms_status_url
        self._task: asyncio.Task[None] | None = None

    # -- scheduling ---------------------------------------------------------------------------

    async def tick(self) -> int:
        """Place every follow-up that is due now. Returns how many calls were started."""
        started = 0
        for case in self.store.due_follow_ups(self.clock.now()):
            if not self.store.claim_follow_up(case):
                continue
            if await self._ring(case):
                started += 1
        return started

    async def _ring(self, case: Case) -> bool:
        fu = case.follow_up
        assert fu is not None
        number = self.store.callback_number(case.tenancy_id)
        if number is None:
            fu["status"] = "not_scheduled"
            fu["reason"] = "no number on file that we can call"
            self.store.save(case)
            return False
        doc = twiml.connect_relay(
            self.relay, action_url=self.handoff_url, parameters={PARAM: case.call_sid}
        )
        fu["attempts"] = int(fu.get("attempts", 0)) + 1
        fu["placed_at"] = self.clock.now().isoformat()
        try:
            fu["call_sid"] = await self.dialer.place(number, doc, self.status_url(case.call_sid))
            fu["status"] = "calling"
            log.info("follow-up call for %s to %s", case.reference, mask_phone(number))
        except Exception as exc:  # noqa: BLE001 - fall back to a text, never crash the loop
            log.warning("follow-up call failed for %s: %s", case.reference, type(exc).__name__)
            fu["error"] = type(exc).__name__
            await self._fallback(case, number)
            return False
        finally:
            self.store.save(case)
        return True

    async def call_finished(self, case_sid: str, call_status: str) -> None:
        """Twilio's StatusCallback for the outbound call."""
        case = self.store.case_for_call(case_sid)
        if case is None or not case.follow_up:
            return
        fu = case.follow_up
        fu["call_status"] = call_status
        if fu.get("outcome"):  # the tenant answered and the agent recorded what happened
            fu["status"] = "done"
        elif call_status in UNANSWERED or not fu.get("answered"):
            number = self.store.callback_number(case.tenancy_id)
            if number is not None:
                await self._fallback(case, number)
        else:
            fu["status"] = "done"
            fu["outcome"] = "no_outcome_recorded"
            case.human_review = True
        self.store.save(case)

    async def _fallback(self, case: Case, number: str) -> None:
        """Nobody answered: rebook the first free slot before the deadline, in code, and text."""
        fu = case.follow_up
        assert fu is not None
        now = self.clock.now()
        due = case.deadlines.get("make_safe_by") or case.deadlines.get("investigate_by")
        by = datetime.fromisoformat(due) if due else None
        slots = self.calendar.free_slots(case.category, case.severity, now, by)
        landlord = self.store.landlord
        if slots and self.calendar.book(slots[0], case.call_sid):
            slot = slots[0]
            case.appointment = {
                "slot_id": slot.id,
                "start": slot.start.isoformat(),
                "end": slot.end.isoformat(),
                "contractor": slot.contractor,
                "rebooked_by": "follow-up text",
            }
            body = follow_up_rebooked(
                landlord=landlord, reference=case.reference, appointment_words=slot.spoken(now)
            )
            fu["outcome"] = "rebooked_by_text"
        else:
            body = follow_up_no_slot(landlord=landlord, reference=case.reference)
            fu["outcome"] = "team_to_call"
            case.human_review = True
        fu["status"] = "done"
        record: dict[str, Any] = {"kind": "follow_up", "to": mask_phone(number), "body": body}
        if is_uk_mobile(number):
            try:
                callback = self.sms_status_url(case.call_sid) if self.sms_status_url else None
                record["sid"] = await self.messenger.send(number, body, callback)
                record["status"] = "sent"
            except Exception as exc:  # noqa: BLE001
                record["status"] = f"failed: {type(exc).__name__}"
        else:
            record["status"] = "not_sent_non_uk"
        case.sms.append(record)

    # -- demo clock ---------------------------------------------------------------------------

    def fast_forward(self, reference: str, *, missed: bool = True) -> Case | None:
        """Jump the demo clock to a case's follow-up time and, for the demo, mark its visit as
        missed. Staff only. Returns the case, or None if there's nothing to jump to."""
        case = next(
            (c for c in self.store.recent_cases(50) if c.reference == reference.strip()), None
        )
        if case is not None:
            case = self.store.case_for_call(case.call_sid) or case  # the cached, live copy
        if case is None or not case.follow_up or case.follow_up.get("status") != "scheduled":
            return None
        self.clock.jump_to(datetime.fromisoformat(case.follow_up["due_at"]))
        if missed and case.appointment:
            case.appointment["status"] = "missed"
        self.store.save(case)
        return case

    # -- background loop ----------------------------------------------------------------------

    def start(self, interval: float = TICK_S) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(interval))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self, interval: float) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Logged with a fixed phrase that the CloudWatch metric filter counts.
                log.exception("follow-up scheduler tick failed")
            await asyncio.sleep(interval)
