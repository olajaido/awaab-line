"""Photos sent during a call: single-use upload links, image checks, and Claude's assessment.

The tenant gets a texted link, opens a plain upload page and sends a photo while staying on the
line. The image is checked by its bytes (not its name or header), stored, and assessed by Claude
at high effort. The assessment can only raise severity, never lower it.
"""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from awaab import deadlines as dl
from awaab.tools import SEVERITY_WORDS, WORDS_SEVERITY
from awaab.triage import Severity

LINK_TTL = timedelta(minutes=15)
MAX_BYTES = 10 * 1024 * 1024
ASSESS_MODEL = "claude-opus-5-5"
ASSESS_EFFORT = "high"


# ---- single-use links ---------------------------------------------------------------------------


@dataclass
class _Link:
    call_sid: str
    expires: datetime
    used: bool = False


@dataclass
class PhotoLinks:
    """In-memory and per task, like call state. Fine with one task; see relay_core Limits."""

    now: Callable[[], datetime] = dl.utc_now
    _links: dict[str, _Link] = field(default_factory=dict)

    def issue(self, call_sid: str) -> str:
        token = secrets.token_urlsafe(16)
        self._links[token] = _Link(call_sid, self.now() + LINK_TTL)
        return token

    def peek(self, token: str) -> str | None:
        link = self._links.get(token)
        if link is None or link.used or self.now() > link.expires:
            return None
        return link.call_sid

    def redeem(self, token: str) -> str | None:
        call_sid = self.peek(token)
        if call_sid is not None:
            self._links[token].used = True
        return call_sid


# ---- image checks and storage -------------------------------------------------------------------


def sniff_image(data: bytes) -> str | None:
    """Media type from magic bytes, for the formats Claude accepts; None for anything else."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


class PhotoSink(Protocol):
    async def save(self, call_sid: str, data: bytes, media_type: str) -> str: ...


@dataclass
class MemoryPhotoSink:
    saved: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    async def save(self, call_sid: str, data: bytes, media_type: str) -> str:
        key = f"photos/{call_sid}/{len(self.saved) + 1}"
        self.saved[key] = (data, media_type)
        return key


# ---- assessment ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class PhotoAssessment:
    severity: Severity
    hazards: list[str]
    evidence: str
    usable: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "severity": SEVERITY_WORDS[self.severity],
            "hazards": self.hazards,
            "evidence": self.evidence,
            "usable": self.usable,
        }


ASSESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "usable": {
            "type": "boolean",
            "description": "False if the photo is unclear or doesn't show a part of a home.",
        },
        "hazards": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "evidence": {
            "type": "string",
            "description": "One or two plain sentences on what is visible, said to the tenant.",
        },
        "severity": {"type": "string", "enum": list(WORDS_SEVERITY)},
    },
    "required": ["usable", "hazards", "evidence", "severity"],
    "additionalProperties": False,
}

ASSESS_PROMPT = """\
You are assessing a tenant's photo for a social landlord in England, under Awaab's Law. The \
tenant reported: {report}. Household: {household}.

Describe only what is visible. Do not guess at causes you cannot see. Grade severity:
- emergency: visible risk of significant harm soon, e.g. extensive black mould where someone \
sleeps, especially near a cot or bed; exposed or scorched wiring; water on electrics; a sagging \
or collapsing ceiling; sewage inside.
- significant: a real hazard that needs investigation, e.g. a smaller area of mould or damp, \
condensation damage, a broken fitting.
- routine: cosmetic or minor.
- external_emergency: only for visible fire, smoke or an obvious gas or immediate danger.
If the photo is unclear or not of a home, set usable to false and severity to routine.
The evidence is read to the tenant on the phone: plain, calm, no jargon, no blame.\
"""


async def assess_photo(
    client: Any, data: bytes, media_type: str, *, report: str, household: list[str]
) -> PhotoAssessment:
    resp = await client.messages.create(
        model=ASSESS_MODEL,
        max_tokens=2000,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.b64encode(data).decode(),
                        },
                    },
                    {
                        "type": "text",
                        "text": ASSESS_PROMPT.format(
                            report=report or "not yet described",
                            household=", ".join(household) or "nothing recorded",
                        ),
                    },
                ],
            }
        ],
        output_config={
            "effort": ASSESS_EFFORT,
            "format": {"type": "json_schema", "schema": ASSESS_SCHEMA},
        },
    )
    raw = json.loads(next(b.text for b in resp.content if b.type == "text"))
    severity = WORDS_SEVERITY[raw["severity"]] if raw["usable"] else Severity.ROUTINE
    return PhotoAssessment(severity, list(raw["hazards"]), str(raw["evidence"]), raw["usable"])
