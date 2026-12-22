"""Case and tenancy store. MemoryStore backs tests and the text harness; a DynamoDB store with the
same methods comes with the deploy. All demo data is synthetic (awaab/data/synthetic.json)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib import resources
from typing import Any, Protocol

from awaab.triage import Category, Occupants, Severity


@dataclass(frozen=True)
class Tenancy:
    id: str
    first_name: str
    phone: str
    address: str
    postcode: str
    property_id: str
    tenure: str  # "social" | "private"
    household: Occupants

    @property
    def social(self) -> bool:
        return self.tenure == "social"


@dataclass(frozen=True)
class PastCase:
    id: str
    property_id: str
    category: Category
    opened: date
    closed: date | None
    outcome: str | None


@dataclass
class Case:
    reference: str
    call_sid: str
    tenancy_id: str | None
    property_id: str | None
    category: Category
    severity: Severity
    awaab_applies: bool
    human_review: bool
    summary: str
    reasons: list[str]
    aware_at: datetime
    deadlines: dict[str, str]
    sms: list[dict[str, Any]] = field(default_factory=list)
    appointment: dict[str, str] | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, str]] = field(default_factory=list)
    caller_name: str | None = None  # from the tenancy record, only when identified
    address_given: dict[str, Any] | None = None  # what an unidentified caller told us
    handoff: dict[str, Any] | None = None  # email to the repairs team
    handoff_note: str | None = None  # why the caller was put through to the on-call officer
    # Outbound follow-up call (awaab.followup): due_at, status, attempts, outcome, transcript.
    follow_up: dict[str, Any] | None = None


class Store(Protocol):
    landlord: str
    contractors: list[dict[str, Any]]

    def tenancy_by_phone(self, phone: str) -> Tenancy | None: ...
    def tenancy_by_address(self, postcode: str, house: str) -> Tenancy | None: ...
    def history(self, property_id: str) -> list[PastCase]: ...
    def case_for_call(self, call_sid: str) -> Case | None: ...
    def put_case(self, case: Case) -> Case: ...
    def recent_cases(self, limit: int) -> list[Case]: ...
    def save(self, case: Case) -> None: ...
    def callback_number(self, tenancy_id: str | None) -> str | None: ...
    def due_follow_ups(self, now: datetime) -> list[Case]: ...
    def claim_follow_up(self, case: Case) -> bool: ...


def _norm_postcode(value: str) -> str:
    return "".join(value.split()).upper()


def normalise_phone(raw: str) -> str:
    """E.164-ish form for matching: drop spaces and punctuation; 00 -> +; UK 0... -> +44...."""
    s = re.sub(r"[^\d+]", "", raw.strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    elif s.startswith("0"):
        s = "+44" + s[1:]
    elif s and not s.startswith("+"):
        s = "+" + s
    return s


class MemoryStore:
    def __init__(self, data: dict[str, Any], aliases: dict[str, str] | None = None) -> None:
        self.landlord: str = data["landlord"]
        self._tenancies = [
            Tenancy(
                id=t["id"],
                first_name=t["first_name"],
                phone=t["phone"],
                address=t["address"],
                postcode=t["postcode"],
                property_id=t["property_id"],
                tenure=t["tenure"],
                household=Occupants(**t["household"]),
            )
            for t in data["tenancies"]
        ]
        self._history = [
            PastCase(
                id=h["id"],
                property_id=h["property_id"],
                category=Category(h["category"]),
                opened=date.fromisoformat(h["opened"]),
                closed=date.fromisoformat(h["closed"]) if h["closed"] else None,
                outcome=h["outcome"],
            )
            for h in data["history"]
        ]
        self.contractors: list[dict[str, Any]] = data["contractors"]
        # Extra caller numbers mapped to a synthetic tenancy, for example the owner's own mobile
        # during the demo (DEMO_CALLER_ALIASES). Never committed.
        self._aliases = {normalise_phone(k): v.strip() for k, v in (aliases or {}).items()}
        self._cases: dict[str, Case] = {}

    @classmethod
    def synthetic(cls, aliases: dict[str, str] | None = None) -> MemoryStore:
        raw = resources.files("awaab").joinpath("data/synthetic.json").read_text()
        return cls(json.loads(raw), aliases)

    def tenancy_by_phone(self, phone: str) -> Tenancy | None:
        phone = normalise_phone(phone)
        wanted = self._aliases.get(phone)
        for t in self._tenancies:
            if normalise_phone(t.phone) == phone or t.id == wanted:
                return t
        return None

    def tenancy_by_address(self, postcode: str, house: str) -> Tenancy | None:
        pc, house = _norm_postcode(postcode), house.strip().lower()
        for t in self._tenancies:
            first_line = t.address.split(",")[0].lower()
            if _norm_postcode(t.postcode) == pc and house and house in first_line.split():
                return t
        return None

    def history(self, property_id: str) -> list[PastCase]:
        return [h for h in self._history if h.property_id == property_id]

    def case_for_call(self, call_sid: str) -> Case | None:
        return self._cases.get(call_sid)

    def put_case(self, case: Case) -> Case:
        # Idempotent per call: a reconnect or a repeated tool call returns the first case.
        return self._cases.setdefault(case.call_sid, case)

    def save(self, case: Case) -> None:
        """Persist changes to an existing case. In memory the object already is the record."""
        return None

    def recent_cases(self, limit: int) -> list[Case]:
        return sorted(self._cases.values(), key=lambda c: c.aware_at, reverse=True)[:limit]

    def callback_number(self, tenancy_id: str | None) -> str | None:
        """A number we may ring back for this tenancy: only a demo alias (the owner's own phone).
        Synthetic tenancies use Ofcom drama numbers that can't be called."""
        if tenancy_id is None:
            return None
        for phone, tid in self._aliases.items():
            if tid == tenancy_id:
                return phone
        return None

    def due_follow_ups(self, now: datetime) -> list[Case]:
        return [
            c
            for c in self._cases.values()
            if c.follow_up
            and c.follow_up.get("status") == "scheduled"
            and datetime.fromisoformat(c.follow_up["due_at"]) <= now
        ]

    def claim_follow_up(self, case: Case) -> bool:
        """Take a due follow-up exactly once (DynamoStore does this with a conditional write)."""
        if not case.follow_up or case.follow_up.get("status") != "scheduled":
            return False
        case.follow_up["status"] = "claimed"
        return True

    @property
    def cases(self) -> list[Case]:
        return list(self._cases.values())
