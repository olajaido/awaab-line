"""TwiML for <Connect><ConversationRelay>, built with ElementTree so values are always escaped."""

from __future__ import annotations

from dataclasses import dataclass, field
from xml.etree import ElementTree as ET


@dataclass(frozen=True)
class RelayOptions:
    """Attributes of <ConversationRelay>. Names map to Twilio's camelCase attributes."""

    url: str
    welcome_greeting: str | None = None
    welcome_greeting_interruptible: str = "any"
    language: str = "en-GB"
    tts_provider: str | None = None
    voice: str | None = None
    transcription_provider: str | None = None
    speech_model: str | None = None
    interruptible: str = "any"
    dtmf_detection: bool = True
    application_reconnect: bool = True
    report_input_during_agent_speech: str | None = None
    hints: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def attributes(self) -> dict[str, str]:
        attrs: dict[str, str | None] = {
            "url": self.url,
            "welcomeGreeting": self.welcome_greeting,
            "welcomeGreetingInterruptible": (
                self.welcome_greeting_interruptible if self.welcome_greeting else None
            ),
            "language": self.language,
            "ttsProvider": self.tts_provider,
            "voice": self.voice,
            "transcriptionProvider": self.transcription_provider,
            "speechModel": self.speech_model,
            "interruptible": self.interruptible,
            "dtmfDetection": "true" if self.dtmf_detection else "false",
            "applicationReconnect": "true" if self.application_reconnect else "false",
            "reportInputDuringAgentSpeech": self.report_input_during_agent_speech,
            "hints": self.hints,
            **self.extra,
        }
        return {k: v for k, v in attrs.items() if v is not None}


def connect_relay(
    options: RelayOptions,
    *,
    action_url: str | None = None,
    parameters: dict[str, str] | None = None,
) -> str:
    """<Response><Connect action=...><ConversationRelay ...><Parameter/>...</Connect></Response>.

    `action_url` receives Twilio's callback when the session ends, including `HandoffData`
    sent with the `end` message; it returns the next TwiML (for example a <Dial>).
    `parameters` arrive in the setup message as customParameters. Never put secrets here.
    """
    response = ET.Element("Response")
    connect = ET.SubElement(response, "Connect")
    if action_url:
        connect.set("action", action_url)
    relay = ET.SubElement(connect, "ConversationRelay", options.attributes())
    for name, value in (parameters or {}).items():
        ET.SubElement(relay, "Parameter", {"name": name, "value": value})
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(response, encoding="unicode")


def say_and_hangup(message: str, *, language: str = "en-GB") -> str:
    """Fallback TwiML when the agent cannot run (for example signature or config failure)."""
    response = ET.Element("Response")
    say = ET.SubElement(response, "Say", {"language": language})
    say.text = message
    ET.SubElement(response, "Hangup")
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(response, encoding="unicode")
