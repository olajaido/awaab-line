import json
from xml.etree import ElementTree as ET

import pytest
from twilio.request_validator import RequestValidator

from relay_core import protocol, security, twiml

TOKEN = "test-auth-token"  # noqa: S105 - fake value for offline tests


def test_parse_setup_prompt_interrupt_and_unknown():
    s = protocol.parse_inbound(
        json.dumps(
            {
                "type": "setup",
                "callSid": "CA1",
                "from": "+447700900123",
                "to": "+15550100",
                "customParameters": {"k": "v"},
                "connectionType": "reconnect",
                "reconnectAttempt": 1,
                "newFieldFromTwilio": True,
            }
        )
    )
    assert isinstance(s, protocol.Setup)
    assert (s.call_sid, s.from_, s.connection_type, s.reconnect_attempt) == (
        "CA1",
        "+447700900123",
        "reconnect",
        1,
    )
    p = protocol.parse_inbound('{"type":"prompt","voicePrompt":"hello","lang":"en-GB","last":true}')
    assert isinstance(p, protocol.Prompt) and p.voice_prompt == "hello" and p.last
    i = protocol.parse_inbound(
        '{"type":"interrupt","utteranceUntilInterrupt":"Your ref","durationUntilInterruptMs":900}'
    )
    assert isinstance(i, protocol.Interrupt) and i.duration_until_interrupt_ms == 900
    assert protocol.parse_inbound('{"type":"somethingNew"}').type == "somethingNew"
    with pytest.raises(ValueError):
        protocol.parse_inbound("[]")


def test_outbound_builders():
    assert protocol.text("Hi", last=True) == {
        "type": "text",
        "token": "Hi",
        "last": True,
        "interruptible": True,
        "preemptible": False,
    }
    assert protocol.end({"reason": "emergency"})["handoffData"] == '{"reason":"emergency"}'
    assert protocol.end() == {"type": "end"}
    assert protocol.set_voice(tts_language="en-GB", tts_provider="ElevenLabs", voice="v1") == {
        "type": "language",
        "ttsLanguage": "en-GB",
        "ttsProvider": "ElevenLabs",
        "voice": "v1",
    }
    with pytest.raises(ValueError):
        protocol.send_digits("12a")
    with pytest.raises(ValueError):
        protocol.language(voice="x")
    with pytest.raises(ValueError):
        protocol.config()


@pytest.mark.parametrize(
    "url,params",
    [
        ("https://d111.cloudfront.net/twiml", {"CallSid": "CA1", "From": "+447700900123"}),
        ("wss://d111.cloudfront.net/relay", {}),
        ("https://d111.cloudfront.net/handoff?x=1", {"HandoffData": '{"a":1}'}),
    ],
)
def test_signature_matches_twilio_library(url, params):
    expected = RequestValidator(TOKEN).compute_signature(url, params)
    assert security.compute_signature(TOKEN, url, params) == expected
    assert security.validate_signature(TOKEN, url, params, expected)
    assert not security.validate_signature(TOKEN, url, params, "wrong")
    assert not security.validate_signature("", url, params, expected)
    assert not security.validate_signature(TOKEN, url, params, None)


def test_signature_accepts_explicit_default_port():
    sig = security.compute_signature(TOKEN, "https://d111.cloudfront.net:443/twiml", {})
    assert security.validate_signature(TOKEN, "https://d111.cloudfront.net/twiml", {}, sig)


def test_public_url_and_origin_and_mask():
    assert security.public_url("https://d1.cloudfront.net/", "/relay", scheme="wss") == (
        "wss://d1.cloudfront.net/relay"
    )
    assert security.origin_secret_ok(None, None)
    assert security.origin_secret_ok("s3cret", "s3cret")
    assert not security.origin_secret_ok("s3cret", "nope")
    assert not security.origin_secret_ok("s3cret", None)
    assert security.mask_phone("+447700900123") == "**********123"


def test_twiml_connect_relay_escapes_and_sets_attributes():
    opts = twiml.RelayOptions(
        url="wss://d1.cloudfront.net/relay",
        welcome_greeting='Hello & welcome "caller"',
        voice="en-GB-x",
    )
    xml = twiml.connect_relay(
        opts, action_url="https://d1.cloudfront.net/handoff", parameters={"scenario": "a<b"}
    )
    root = ET.fromstring(xml.split("?>", 1)[1])
    connect = root.find("Connect")
    relay = connect.find("ConversationRelay")
    assert connect.get("action") == "https://d1.cloudfront.net/handoff"
    assert relay.get("applicationReconnect") == "true"
    assert relay.get("welcomeGreeting") == 'Hello & welcome "caller"'
    assert relay.get("language") == "en-GB"
    assert relay.find("Parameter").get("value") == "a<b"
    assert "ttsProvider" not in relay.attrib
