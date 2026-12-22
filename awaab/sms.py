"""SMS wording and sending. Every word a tenant receives is fixed here, never written by the model.

Real texts go to UK mobiles only (+447...): US A2P 10DLC needs a US business. Every message,
sent or not, is kept on the case so the dashboard can show it to judges.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from awaab.triage import Severity

UK_MOBILE_PREFIX = "+447"
UK_MOBILE_LENGTH = 13  # +44 7xxx xxxxxx


def is_uk_mobile(number: str) -> bool:
    return number.startswith(UK_MOBILE_PREFIX) and len(number) == UK_MOBILE_LENGTH


def confirmation(
    *,
    landlord: str,
    reference: str,
    severity: Severity,
    awaab_applies: bool,
    deadline_words: str | None,
    appointment_words: str | None = None,
) -> str:
    head = f"{landlord}: we've logged your report, reference {reference}."
    if severity >= Severity.EXTERNAL_EMERGENCY:
        body = (
            "If anyone is in danger, call 999. For a gas smell, call 0800 111 999. "
            "Our emergency team has your details."
        )
    elif severity is Severity.EMERGENCY:
        body = f"It's an emergency. We'll make your home safe {deadline_words}."
    elif severity is Severity.SIGNIFICANT and awaab_applies:
        body = (
            f"We'll investigate {deadline_words} and send you a written summary within "
            "3 working days of that."
        )
    else:
        body = "We'll contact you to arrange the repair."
    visit = f" A repair visit is booked {appointment_words}." if appointment_words else ""
    return f"{head} {body}{visit} Please quote your reference if you contact us."


def appointment(*, landlord: str, reference: str, appointment_words: str) -> str:
    return (
        f"{landlord}: for reference {reference}, a repair visit is booked "
        f"{appointment_words}. Please make sure someone is home."
    )


def follow_up_rebooked(*, landlord: str, reference: str, appointment_words: str) -> str:
    """Sent when we couldn't reach the tenant on the follow-up call and code rebooked the visit."""
    return (
        f"{landlord}: we tried to call you about reference {reference}. We're sorry the repair "
        f"visit didn't go ahead. We've rebooked it {appointment_words}. If that doesn't suit, "
        "please call the repairs line and quote your reference."
    )


def follow_up_no_slot(*, landlord: str, reference: str) -> str:
    return (
        f"{landlord}: we tried to call you about reference {reference}. We're sorry the repair "
        "visit didn't go ahead. Our team will call you today to rebook it."
    )


def photo_request(*, landlord: str, link: str) -> str:
    return (
        f"{landlord}: to send us a photo of the problem, open {link} "
        "and stay on the line. The link works for 15 minutes."
    )


class Messenger(Protocol):
    async def send(self, to: str, body: str, status_callback: str | None = None) -> str:
        """Send a text and return a provider id. Raise on failure."""
        ...


@dataclass
class RecordingMessenger:
    """Test and harness double: records texts instead of sending them."""

    sent: list[tuple[str, str]] = field(default_factory=list)

    async def send(self, to: str, body: str, status_callback: str | None = None) -> str:
        self.sent.append((to, body))
        return f"SMfake{len(self.sent):04d}"


@dataclass
class TwilioMessenger:
    """Twilio Messages API over HTTPS. The auth token comes from SSM via the task environment."""

    account_sid: str
    auth_token: str = field(repr=False)
    sender: str  # a UK-capable number or a Messaging Service SID (MG...)
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls) -> TwilioMessenger | None:
        sid, token = os.environ.get("TWILIO_ACCOUNT_SID"), os.environ.get("TWILIO_AUTH_TOKEN")
        sender = os.environ.get("TWILIO_SMS_FROM")
        if not (sid and token and sender):
            return None
        return cls(sid, token, sender)

    async def send(self, to: str, body: str, status_callback: str | None = None) -> str:
        key = "MessagingServiceSid" if self.sender.startswith("MG") else "From"
        data = {"To": to, key: self.sender, "Body": body}
        if status_callback:
            data["StatusCallback"] = status_callback  # delivered / undelivered + ErrorCode
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            resp = await client.post(
                url,
                data=data,
                auth=(self.account_sid, self.auth_token),
            )
        resp.raise_for_status()
        return str(resp.json()["sid"])
