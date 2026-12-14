"""Case handoff email to the repairs team through Resend (https://resend.com/docs/api-reference).

Off unless RESEND_API_KEY, EMAIL_FROM and REPAIRS_EMAIL are all set. Without a verified domain,
Resend only delivers from onboarding@resend.dev to the account owner's own address.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

API = "https://api.resend.com/emails"


class Mailer(Protocol):
    async def send(self, subject: str, text: str) -> str:
        """Send to the repairs team and return a provider id. Raise on failure."""
        ...


@dataclass
class RecordingMailer:
    sent: list[tuple[str, str]] = field(default_factory=list)

    async def send(self, subject: str, text: str) -> str:
        self.sent.append((subject, text))
        return f"email-fake-{len(self.sent)}"


@dataclass
class ResendMailer:
    api_key: str = field(repr=False)
    sender: str
    to: str
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls) -> ResendMailer | None:
        key, sender = os.environ.get("RESEND_API_KEY"), os.environ.get("EMAIL_FROM")
        to = os.environ.get("REPAIRS_EMAIL")
        if not (key and sender and to):
            return None
        return cls(key, sender, to)

    async def send(self, subject: str, text: str) -> str:
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(
                API,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"from": self.sender, "to": [self.to], "subject": subject, "text": text},
            )
        resp.raise_for_status()
        return str(resp.json().get("id", ""))


def case_email(case: Any, *, landlord: str, staff_url: str | None) -> tuple[str, str]:
    """Subject and plain-text body for the repairs team. Wording comes from code and the case."""
    from awaab.tools import SEVERITY_WORDS

    sev = SEVERITY_WORDS[case.severity]
    who = case.caller_name or "Unidentified caller"
    lines = [
        f"{landlord} repairs line: new {sev} case {case.reference}",
        "",
        f"Caller: {who}",
    ]
    if case.address_given:
        a = case.address_given
        addr = ", ".join(x for x in (a.get("house"), a.get("street"), a.get("postcode")) if x)
        check = {True: "real postcode", False: "postcode NOT found"}.get(
            a.get("valid"), "unchecked"
        )
        district = f", {a['district']}" if a.get("district") else ""
        lines.append(f"Address given (not verified): {addr} ({check}{district})")
    lines += [
        f"Category: {case.category.value.replace('_', ' ')}",
        f"Awaab's Law applies: {'yes' if case.awaab_applies else 'no'}",
    ]
    for name, when in case.deadlines.items():
        lines.append(f"Deadline {name.replace('_', ' ')}: {when}")
    if case.appointment:
        lines.append(
            f"Visit booked: {case.appointment['start']} to {case.appointment['end']} "
            f"({case.appointment['contractor']})"
        )
    else:
        lines.append("Visit: not booked")
    lines.append(f"Needs human review: {'YES' if case.human_review else 'no'}")
    lines += ["", "Why this priority:", *[f"- {r}" for r in case.reasons]]
    lines += ["", "Summary from the call:", case.summary or "(none)"]
    if staff_url:
        lines += ["", f"Full record: {staff_url}"]
    subject = f"[{sev.upper()}] {case.reference} {case.category.value.replace('_', ' ')}"
    return subject, "\n".join(lines)
