"""Simulated Twilio: signed webhooks and a Conversation Relay WebSocket session."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from relay_core import BaseHandler, RelaySettings, create_app, security

TOKEN = "test-auth-token"  # noqa: S105 - fake value for offline tests
BASE = "https://d111.cloudfront.net"
CALL = "CA0000000000000000000000000000001"


class Recorder(BaseHandler):
    instances: list["Recorder"] = []

    def __init__(self, call):
        super().__init__(call)
        self.events: list[tuple] = []
        self.cut = asyncio.Event()
        Recorder.instances.append(self)

    async def on_setup(self, setup):
        self.events.append(("setup", setup["callSid"], setup["from"]))

    async def on_prompt(self, text):
        self.events.append(("prompt", text))
        if text == "boom":
            raise RuntimeError("handler bug")
        if text == "transfer":
            await self.call.end({"reason": "emergency", "case": "AWL-1"})
            return
        if text == "voice":
            await self.call.set_voice("en-GB", "ElevenLabs", "coach")
            return
        if text == "long":
            await self.call.send_text("First part. ", last=False)
            await asyncio.wait_for(self.cut.wait(), 2)
            await self.call.send_text("SHOULD NOT BE SPOKEN", last=True)
            return
        await self.call.send_text("You said ", last=False)
        await self.call.send_text(text, last=True)

    async def on_interrupt(self, heard, duration_ms):
        self.events.append(("interrupt", heard, duration_ms))
        self.cut.set()

    async def on_dtmf(self, digit):
        self.events.append(("dtmf", digit))
        await self.call.say(f"digit {digit}")

    async def on_silence(self):
        self.events.append(("silence",))
        await self.call.say("Are you still there?")

    async def on_error(self, description):
        self.events.append(("error", description))

    async def on_close(self):
        self.events.append(("close",))


def settings(**kw):
    base = dict(
        public_base_url=BASE,
        twilio_auth_token=TOKEN,
        origin_verify_secret=None,
        validate_signatures=True,
        silence_timeout_s=None,
        reconnect_grace_s=0.2,
    )
    base.update(kw)
    return RelaySettings(**base)


@pytest.fixture
def client():
    Recorder.instances.clear()
    app = create_app(Recorder, settings())
    with TestClient(app) as c:
        yield c


def ws_headers(query: str = "", token: str = TOKEN) -> dict[str, str]:
    url = f"wss://d111.cloudfront.net/relay{'?' + query if query else ''}"
    return {"X-Twilio-Signature": security.compute_signature(token, url, {})}


def setup_msg(kind="initial", attempt=None):
    msg = {
        "type": "setup",
        "callSid": CALL,
        "from": "+447700900123",
        "to": "+15550100000",
        "sessionId": "VX1",
        "connectionType": kind,
    }
    if attempt:
        msg["reconnectAttempt"] = attempt
    return msg


def prompt(text, last=True):
    return {"type": "prompt", "voicePrompt": text, "lang": "en-GB", "last": last}


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_twiml_requires_valid_signature(client):
    form = {"CallSid": CALL, "From": "+447700900123"}
    assert client.post("/twiml", data=form).status_code == 403
    bad = {"X-Twilio-Signature": security.compute_signature("other", f"{BASE}/twiml", form)}
    assert client.post("/twiml", data=form, headers=bad).status_code == 403
    good = {"X-Twilio-Signature": security.compute_signature(TOKEN, f"{BASE}/twiml", form)}
    r = client.post("/twiml", data=form, headers=good)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/xml")
    assert 'url="wss://d111.cloudfront.net/relay"' in r.text
    assert 'action="https://d111.cloudfront.net/handoff"' in r.text
    assert 'applicationReconnect="true"' in r.text


def test_handoff_callback_uses_custom_handler():
    seen = {}

    def handoff(form):
        seen.update(json.loads(form["HandoffData"]))
        return "<Response><Dial>+447700900999</Dial></Response>"

    app = create_app(Recorder, settings(), handoff_handler=handoff)
    form = {"CallSid": CALL, "HandoffData": '{"reason":"emergency"}'}
    sig = security.compute_signature(TOKEN, f"{BASE}/handoff", form)
    with TestClient(app) as c:
        r = c.post("/handoff", data=form, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 200 and "<Dial>" in r.text
    assert seen == {"reason": "emergency"}


def test_websocket_rejects_bad_signature(client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/relay", headers=ws_headers(token="wrong")) as ws:
            ws.receive_text()
    assert exc.value.code == 1008


def test_origin_secret_enforced():
    app = create_app(Recorder, settings(origin_verify_secret="s3cret"))
    with TestClient(app) as c:
        form = {"CallSid": CALL}
        sig = {"X-Twilio-Signature": security.compute_signature(TOKEN, f"{BASE}/twiml", form)}
        assert c.post("/twiml", data=form, headers=sig).status_code == 403
        assert (
            c.post("/twiml", data=form, headers={**sig, "X-Origin-Verify": "s3cret"}).status_code
            == 200
        )
        assert c.get("/healthz").status_code == 200  # ALB health check bypasses CloudFront
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/relay", headers=ws_headers()) as ws:
                ws.receive_text()


def test_settings_refuse_missing_token():
    with pytest.raises(RuntimeError):
        create_app(Recorder, settings(twilio_auth_token=""))


def test_full_call_flow(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_json(prompt("hel", last=False))  # partial prompts are ignored
        ws.send_json(prompt("there's mould in the bedroom"))
        assert ws.receive_json()["token"] == "You said "
        last = ws.receive_json()
        assert last == {
            "type": "text",
            "token": "there's mould in the bedroom",
            "last": True,
            "interruptible": True,
            "preemptible": False,
        }
        ws.send_json({"type": "dtmf", "digit": "1"})
        assert ws.receive_json()["token"] == "digit 1"
        ws.send_json(prompt("voice"))
        assert ws.receive_json() == {
            "type": "language",
            "ttsLanguage": "en-GB",
            "ttsProvider": "ElevenLabs",
            "voice": "coach",
        }
        ws.send_json({"type": "error", "description": "64107 bad message"})
        ws.send_json(prompt("transfer"))
        end = ws.receive_json()
        assert end["type"] == "end"
        assert json.loads(end["handoffData"]) == {"reason": "emergency", "case": "AWL-1"}
    time.sleep(0.1)
    events = Recorder.instances[0].events
    assert events[0] == ("setup", CALL, "+447700900123")
    assert ("prompt", "hel") not in events
    assert ("error", "64107 bad message") in events
    assert events[-1] == ("close",)  # ended calls close without waiting for a reconnect


def test_interrupt_drops_rest_of_turn(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_json(prompt("long"))
        assert ws.receive_json()["token"] == "First part. "
        ws.send_json(
            {
                "type": "interrupt",
                "utteranceUntilInterrupt": "First",
                "durationUntilInterruptMs": 400,
            }
        )
        ws.send_json(prompt("next"))
        assert ws.receive_json()["token"] == "You said "  # the dropped token never arrives
        assert ws.receive_json()["token"] == "next"
    assert ("interrupt", "First", 400) in Recorder.instances[0].events


def test_handler_exception_speaks_fallback_and_call_continues(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_json(prompt("boom"))
        msg = ws.receive_json()
        assert msg["last"] and "problem" in msg["token"]
        ws.send_json(prompt("still here"))
        assert ws.receive_json()["token"] == "You said "


def test_garbage_messages_do_not_kill_the_call(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_text("not json")
        ws.send_text('{"no":"type"}')
        ws.send_json(prompt("ok"))
        assert ws.receive_json()["token"] == "You said "


def test_reconnect_reuses_handler(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_json(prompt("one"))
        ws.receive_json(), ws.receive_json()
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg("reconnect", attempt=1))
        ws.send_json(prompt("two"))
        ws.receive_json()
        assert ws.receive_json()["token"] == "two"
    assert len(Recorder.instances) == 1
    time.sleep(0.4)
    assert Recorder.instances[0].events[-1] == ("close",)


def test_call_closes_after_grace_without_reconnect(client):
    with client.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
    time.sleep(0.4)
    assert Recorder.instances[0].events[-1] == ("close",)
    assert client.app.state.relay_calls == {}


def test_silence_timer_fires_after_speech():
    Recorder.instances.clear()
    app = create_app(Recorder, settings(silence_timeout_s=0.1))
    with TestClient(app) as c, c.websocket_connect("/relay", headers=ws_headers()) as ws:
        ws.send_json(setup_msg())
        ws.send_json(prompt("hi"))
        ws.receive_json(), ws.receive_json()
        assert ws.receive_json()["token"] == "Are you still there?"
    assert ("silence",) in Recorder.instances[0].events
