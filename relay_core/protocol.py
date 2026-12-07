"""Twilio Conversation Relay WebSocket message shapes.

Reference: https://www.twilio.com/docs/voice/conversationrelay/websocket-messages
Inbound messages are parsed leniently (unknown fields kept, unknown types tolerated) because
Twilio adds fields over time. Outbound messages are built by small functions so the exact wire
shape lives in one place.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Inbound(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    type: str


class Setup(_Inbound):
    type: Literal["setup"]
    session_id: str = Field(default="", alias="sessionId")
    call_sid: str = Field(default="", alias="callSid")
    account_sid: str = Field(default="", alias="accountSid")
    from_: str = Field(default="", alias="from")
    to: str = ""
    direction: str = ""
    custom_parameters: dict[str, str] = Field(default_factory=dict, alias="customParameters")
    connection_type: str = Field(default="initial", alias="connectionType")
    reconnect_attempt: int | None = Field(default=None, alias="reconnectAttempt")


class Prompt(_Inbound):
    type: Literal["prompt"]
    voice_prompt: str = Field(default="", alias="voicePrompt")
    lang: str | None = None
    last: bool = True


class Interrupt(_Inbound):
    type: Literal["interrupt"]
    utterance_until_interrupt: str = Field(default="", alias="utteranceUntilInterrupt")
    duration_until_interrupt_ms: int = Field(default=0, alias="durationUntilInterruptMs")


class Dtmf(_Inbound):
    type: Literal["dtmf"]
    digit: str = ""


class Error(_Inbound):
    type: Literal["error"]
    description: str = ""


class Info(_Inbound):
    type: Literal["info"]


InboundMessage = Setup | Prompt | Interrupt | Dtmf | Error | Info

_BY_TYPE: dict[str, type[_Inbound]] = {
    "setup": Setup,
    "prompt": Prompt,
    "interrupt": Interrupt,
    "dtmf": Dtmf,
    "error": Error,
    "info": Info,
}


class UnknownMessage(_Inbound):
    """A message type this core does not know yet. Logged and ignored."""


def parse_inbound(raw: str | bytes) -> _Inbound:
    data = json.loads(raw)
    if not isinstance(data, dict) or "type" not in data:
        raise ValueError("Conversation Relay message without a type")
    cls = _BY_TYPE.get(str(data["type"]), UnknownMessage)
    return cls.model_validate(data)


# ---- outbound ---------------------------------------------------------------------------------


def text(
    token: str,
    *,
    last: bool,
    interruptible: bool = True,
    preemptible: bool = False,
    lang: str | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "type": "text",
        "token": token,
        "last": last,
        "interruptible": interruptible,
        "preemptible": preemptible,
    }
    if lang:
        msg["lang"] = lang
    return msg


def play(
    source: str, *, loop: int = 1, interruptible: bool = True, preemptible: bool = False
) -> dict[str, Any]:
    return {
        "type": "play",
        "source": source,
        "loop": loop,
        "interruptible": interruptible,
        "preemptible": preemptible,
    }


_DTMF_OK = set("0123456789w#*")


def send_digits(digits: str) -> dict[str, Any]:
    if not digits or set(digits) - _DTMF_OK:
        raise ValueError("digits must be non-empty and use only 0-9, w, # and *")
    return {"type": "sendDigits", "digits": digits}


def config(
    *,
    language: dict[str, Any] | list[dict[str, Any]] | None = None,
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if language is None and session is None:
        raise ValueError("config needs language and/or session")
    msg: dict[str, Any] = {"type": "config"}
    if language is not None:
        msg["language"] = language
    if session is not None:
        msg["session"] = session
    return msg


def language(
    *,
    tts_language: str | None = None,
    transcription_language: str | None = None,
    tts_provider: str | None = None,
    voice: str | None = None,
    transcription_provider: str | None = None,
    speech_model: str | None = None,
    hints: str | None = None,
) -> dict[str, Any]:
    """A `language` message (shorthand for a `config` message)."""
    if not tts_language and not transcription_language:
        raise ValueError("language needs tts_language and/or transcription_language")
    if (tts_provider or voice) and not tts_language:
        raise ValueError("tts_provider and voice need tts_language")
    if (transcription_provider or speech_model or hints) and not transcription_language:
        raise ValueError("transcription settings need transcription_language")
    fields = {
        "ttsLanguage": tts_language,
        "transcriptionLanguage": transcription_language,
        "ttsProvider": tts_provider,
        "voice": voice,
        "transcriptionProvider": transcription_provider,
        "speechModel": speech_model,
        "hints": hints,
    }
    return {"type": "language", **{k: v for k, v in fields.items() if v is not None}}


def set_voice(*, tts_language: str, tts_provider: str, voice: str) -> dict[str, Any]:
    """Switch the TTS voice (for example attacker to coach) without changing transcription."""
    return language(tts_language=tts_language, tts_provider=tts_provider, voice=voice)


def end(handoff: dict[str, Any] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"type": "end"}
    if handoff is not None:
        msg["handoffData"] = json.dumps(handoff, separators=(",", ":"))
    return msg
