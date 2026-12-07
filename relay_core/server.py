"""FastAPI app: TwiML webhook, Conversation Relay WebSocket, handoff callback, health check."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from . import protocol, security, twiml
from .call import Handler, RelayCall

log = logging.getLogger("relay_core.server")

ORIGIN_HEADER = "x-origin-verify"
TwimlBuilder = Callable[[dict[str, str], "RelaySettings"], str | Awaitable[str]]
HandoffHandler = Callable[[dict[str, str]], str | Awaitable[str]]
Factory = Callable[[RelayCall], Handler | Awaitable[Handler]]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class RelaySettings:
    """Everything comes from the environment; secrets are injected from SSM by ECS."""

    public_base_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_BASE_URL", ""))
    twilio_auth_token: str = field(
        default_factory=lambda: os.environ.get("TWILIO_AUTH_TOKEN", ""), repr=False
    )
    origin_verify_secret: str | None = field(
        default_factory=lambda: os.environ.get("ORIGIN_VERIFY_SECRET") or None, repr=False
    )
    validate_signatures: bool = field(
        default_factory=lambda: _env_bool("VALIDATE_TWILIO_SIGNATURES", True)
    )
    ws_path: str = "/relay"
    twiml_path: str = "/twiml"
    handoff_path: str = "/handoff"
    reconnect_grace_s: float = 15.0
    silence_timeout_s: float | None = 8.0
    relay_options: dict[str, Any] = field(default_factory=dict)
    fallback_line: str = "Sorry, I had a problem there. Could you say that again?"
    unavailable_line: str = "Sorry, this line is not available right now. Please try again later."

    def wss_url(self) -> str:
        return security.public_url(self.public_base_url, self.ws_path, scheme="wss")

    def https_url(self, path: str) -> str:
        return security.public_url(self.public_base_url, path)


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def default_twiml(form: dict[str, str], settings: RelaySettings) -> str:
    options = twiml.RelayOptions(url=settings.wss_url(), **settings.relay_options)
    return twiml.connect_relay(options, action_url=settings.https_url(settings.handoff_path))


def default_handoff(form: dict[str, str]) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def create_app(
    factory: Factory,
    settings: RelaySettings | None = None,
    *,
    twiml_builder: TwimlBuilder = default_twiml,
    handoff_handler: HandoffHandler = default_handoff,
    app: FastAPI | None = None,
) -> FastAPI:
    settings = settings or RelaySettings()
    if settings.validate_signatures and not settings.twilio_auth_token:
        raise RuntimeError("TWILIO_AUTH_TOKEN is required when signature validation is on")
    app = app or FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    calls: dict[str, RelayCall] = {}
    reapers: dict[str, asyncio.Task[None]] = {}
    app.state.relay_calls = calls
    app.state.relay_settings = settings

    def _xml(body: str, status: int = 200) -> Response:
        return Response(body, status_code=status, media_type="application/xml")

    async def _verified_form(request: Request, path: str) -> dict[str, str] | None:
        if not security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        ):
            return None
        form = {k: str(v) for k, v in (await request.form()).items()}
        if settings.validate_signatures:
            url = settings.https_url(path)
            if request.url.query:
                url += "?" + request.url.query
            if not security.validate_signature(
                settings.twilio_auth_token, url, form, request.headers.get("x-twilio-signature")
            ):
                return None
        return form

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(settings.twiml_path)
    async def twiml_webhook(request: Request) -> Response:
        form = await _verified_form(request, settings.twiml_path)
        if form is None:
            log.warning("rejected TwiML request: bad signature or origin")
            return Response(status_code=403)
        try:
            return _xml(await _maybe_await(twiml_builder(form, settings)))
        except Exception:
            log.exception("TwiML builder failed")
            return _xml(twiml.say_and_hangup(settings.unavailable_line))

    @app.post(settings.handoff_path)
    async def handoff(request: Request) -> Response:
        form = await _verified_form(request, settings.handoff_path)
        if form is None:
            return Response(status_code=403)
        try:
            return _xml(await _maybe_await(handoff_handler(form)))
        except Exception:
            log.exception("handoff handler failed")
            return _xml(twiml.say_and_hangup(settings.unavailable_line))

    @app.websocket(settings.ws_path)
    async def relay(ws: WebSocket) -> None:
        if not security.origin_secret_ok(
            settings.origin_verify_secret, ws.headers.get(ORIGIN_HEADER)
        ):
            await ws.close(code=1008)
            return
        if settings.validate_signatures:
            url = settings.wss_url() + (f"?{ws.url.query}" if ws.url.query else "")
            if not security.validate_signature(
                settings.twilio_auth_token, url, None, ws.headers.get("x-twilio-signature")
            ):
                log.warning("rejected WebSocket: bad signature")
                await ws.close(code=1008)
                return
        await ws.accept()

        async def sender(message: dict[str, Any]) -> None:
            await ws.send_text(json.dumps(message, separators=(",", ":")))

        call: RelayCall | None = None
        bad = 0
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = protocol.parse_inbound(raw)
                except (ValueError, json.JSONDecodeError):
                    bad += 1
                    log.warning("unparseable relay message (%d)", bad)
                    if bad >= 10:
                        break
                    continue
                if isinstance(msg, protocol.Setup):
                    call = await _on_setup(msg, sender)
                elif call is not None:
                    await call.dispatch(msg)
        except WebSocketDisconnect:
            pass
        finally:
            if call is not None:
                call.detach()
                _schedule_close(call)

    async def _on_setup(msg: protocol.Setup, sender: Any) -> RelayCall:
        existing = calls.get(msg.call_sid)
        if existing is not None and msg.connection_type == "reconnect":
            reaper = reapers.pop(msg.call_sid, None)
            if reaper is not None:
                reaper.cancel()
            existing.attach(sender)
            log.info("call %s reconnected (attempt %s)", msg.call_sid, msg.reconnect_attempt)
            return existing
        call = RelayCall(
            msg.call_sid,
            sender,
            silence_timeout_s=settings.silence_timeout_s,
            fallback_line=settings.fallback_line,
        )
        call.setup = msg
        call.handler = await _maybe_await(factory(call))
        calls[msg.call_sid] = call
        log.info("call %s started from %s", msg.call_sid, security.mask_phone(msg.from_))
        await call._guard(call.handler.on_setup, msg.model_dump(by_alias=True))
        return call

    def _schedule_close(call: RelayCall) -> None:
        grace = 0.0 if call.ended else settings.reconnect_grace_s

        async def reap() -> None:
            await asyncio.sleep(grace)
            reapers.pop(call.call_sid, None)
            if calls.get(call.call_sid) is call:
                del calls[call.call_sid]
                await call.close()
                log.info("call %s closed", call.call_sid)

        reapers[call.call_sid] = asyncio.ensure_future(reap())

    return app
