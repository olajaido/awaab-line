"""SMS wording and sending. Every word a tenant receives is fixed here, never written by the model.

Real texts go to UK mobiles only (+447...): US A2P 10DLC needs a US business. Every message,
sent or not, is kept on the case so the dashboard can show it to judges.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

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
    return f"{head} {body} Please quote your reference if you contact us."


class Messenger(Protocol):
    async def send(self, to: str, body: str) -> str:
        """Send a text and return a provider id. Raise on failure."""
        ...


@dataclass
class RecordingMessenger:
    """Test and harness double: records texts instead of sending them."""

    sent: list[tuple[str, str]] = field(default_factory=list)

    async def send(self, to: str, body: str) -> str:
        self.sent.append((to, body))
        return f"SMfake{len(self.sent):04d}"
