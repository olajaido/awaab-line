"""Awaab Line web app: relay_core's Twilio routes plus the photo upload page.

    uvicorn --factory awaab.server:create

Environment: PUBLIC_BASE_URL, TWILIO_AUTH_TOKEN, ORIGIN_VERIFY_SECRET (relay_core);
ANTHROPIC_API_KEY; TWILIO_ACCOUNT_SID and TWILIO_SMS_FROM for real texts (otherwise texts are
only recorded); DEMO_CALLER_ALIASES="+447...=T-1001" to map a real phone to a demo tenancy.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET  # builds TwiML only; nothing untrusted is parsed
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from awaab import deadlines as dl
from awaab import postcodes
from awaab.agent import AwaabCall
from awaab.dashboard import add_dashboard_routes
from awaab.followup import DemoClock, Dialer, FollowUps, TwilioDialer
from awaab.mail import Mailer, ResendMailer
from awaab.photos import (
    MAX_BYTES,
    MemoryPhotoSink,
    PhotoLinks,
    PhotoSink,
    assess_photo,
    sniff_image,
)
from awaab.slots import Calendar
from awaab.sms import Messenger, RecordingMessenger, TwilioMessenger
from awaab.store import Case, MemoryStore, Store
from awaab.tools import apply_sms_status
from relay_core import security, twiml
from relay_core.call import RelayCall
from relay_core.server import ORIGIN_HEADER, RelaySettings, create_app

log = logging.getLogger("awaab.server")
_background: set[asyncio.Task[None]] = set()


def aliases_from_env(raw: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in re.split(r"[,;\n]", raw or ""):
        if "=" in pair:
            phone, tenancy = (x.strip() for x in pair.split("=", 1))
            out[phone] = tenancy
    return out


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>body{{font:18px/1.5 system-ui,sans-serif;max-width:32rem;margin:2rem auto;padding:0 1rem}}
button,input{{font-size:1.1rem}}button{{padding:.7rem 1.4rem;margin-top:1rem}}</style></head>
<body><h1>{html.escape(title)}</h1>{body}</body></html>"""
    return HTMLResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})


TRANSFER_TIMEOUT_S = 20


def _say(parent: ET.Element, text: str) -> None:
    ET.SubElement(parent, "Say", {"voice": "Polly.Amy", "language": "en-GB"}).text = text


def _xml_doc(root: ET.Element) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(root, encoding="unicode")


def transfer_twiml(form: dict[str, str], *, on_call: str | None, whisper_url: str) -> str:
    """What Twilio does when the relay session ends: hang up, or put the caller through."""
    try:
        data = json.loads(form.get("HandoffData") or "{}")
    except ValueError:
        data = {}
    root = ET.Element("Response")
    if data.get("reason") != "transfer" or not on_call:
        ET.SubElement(root, "Hangup")
        return _xml_doc(root)
    call_sid = str(data.get("call_sid", ""))
    dial = ET.SubElement(root, "Dial", {"timeout": str(TRANSFER_TIMEOUT_S)})
    number = ET.SubElement(dial, "Number", {"url": f"{whisper_url}?c={call_sid}"})
    number.text = on_call
    # Reached only if the officer doesn't answer.
    _say(
        root,
        "Sorry, the on-call officer couldn't take the call. Your case is logged as an "
        "emergency and the team has your reference. If anyone is in danger, call 999.",
    )
    ET.SubElement(root, "Hangup")
    return _xml_doc(root)


def whisper_text(case: Case | None) -> str:
    """Spoken to the officer before the caller is connected. Built in code from the case."""
    if case is None:
        return "Awaab Line transfer. The case record isn't available. Connecting you now."
    from awaab.tools import SEVERITY_WORDS, spell_reference

    who = case.caller_name or "an unidentified caller"
    parts = [
        f"Awaab Line transfer. {SEVERITY_WORDS[case.severity]} "
        f"{case.category.value.replace('_', ' ')} case, reference "
        f"{spell_reference(case.reference)}, from {who}.",
    ]
    if case.handoff_note:
        parts.append(f"Reason: {case.handoff_note}.")
    parts.append("The details are on the dashboard. Connecting you now.")
    return " ".join(parts)


def add_transfer_routes(app: FastAPI, *, settings: RelaySettings, store: Store) -> None:
    @app.post("/whisper")
    async def whisper(request: Request) -> Response:
        if not security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        ):
            return Response(status_code=404)
        form = {k: str(v) for k, v in (await request.form()).items()}
        if settings.validate_signatures:
            url = settings.https_url("/whisper") + "?" + request.url.query
            if not security.validate_signature(
                settings.twilio_auth_token, url, form, request.headers.get("x-twilio-signature")
            ):
                return Response(status_code=403)
        root = ET.Element("Response")
        _say(root, whisper_text(store.case_for_call(request.query_params.get("c", ""))))
        return Response(_xml_doc(root), media_type="application/xml")


def add_sms_status_route(
    app: FastAPI, *, settings: RelaySettings, store: Store, live: dict[str, AwaabCall]
) -> None:
    """Twilio message status callbacks: shows delivered / undelivered and the error code."""

    @app.post("/sms/status")
    async def sms_status(request: Request) -> Response:
        if not security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        ):
            return Response(status_code=404)
        form = {k: str(v) for k, v in (await request.form()).items()}
        if settings.validate_signatures:
            url = settings.https_url("/sms/status") + "?" + request.url.query
            if not security.validate_signature(
                settings.twilio_auth_token, url, form, request.headers.get("x-twilio-signature")
            ):
                return Response(status_code=403)
        call_sid = request.query_params.get("c", "")
        sid, status = form.get("MessageSid", ""), form.get("MessageStatus", "")
        error = form.get("ErrorCode") or None
        handler = live.get(call_sid)
        if handler is not None and handler.tools is not None:
            handler.tools.sms_status(sid, status, error)
            case = store.case_for_call(call_sid)
            if case is not None:
                store.save(case)
        else:
            case = store.case_for_call(call_sid)
            if case is not None and apply_sms_status(case.sms, sid, status, error):
                store.save(case)
        if error:
            log.warning("text %s for call %s: %s error %s", sid, call_sid[-6:], status, error)
        return Response(status_code=204)


def add_follow_up_routes(app: FastAPI, *, settings: RelaySettings, followups: FollowUps) -> None:
    """Twilio's StatusCallback for outbound follow-up calls (answered or not)."""

    @app.post("/followup/status")
    async def follow_up_status(request: Request) -> Response:
        if not security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        ):
            return Response(status_code=404)
        form = {k: str(v) for k, v in (await request.form()).items()}
        if settings.validate_signatures:
            url = settings.https_url("/followup/status") + "?" + request.url.query
            if not security.validate_signature(
                settings.twilio_auth_token, url, form, request.headers.get("x-twilio-signature")
            ):
                return Response(status_code=403)
        await followups.call_finished(request.query_params.get("c", ""), form.get("CallStatus", ""))
        return Response(status_code=204)


def _run_alongside(app: FastAPI, followups: FollowUps) -> None:
    """Run the follow-up scheduler for the life of the app."""
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Any) -> AsyncIterator[Any]:
        followups.start()
        try:
            async with inner(a) as state:
                yield state
        finally:
            await followups.stop()

    app.router.lifespan_context = lifespan


def add_photo_routes(
    app: FastAPI,
    *,
    settings: RelaySettings,
    links: PhotoLinks,
    sink: PhotoSink,
    client: object,
    live: dict[str, AwaabCall],
    landlord: str,
) -> None:
    def origin_ok(request: Request) -> bool:
        return security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        )

    @app.get("/p/{token}")
    async def photo_form(token: str, request: Request) -> HTMLResponse:
        if not origin_ok(request):
            return _page("Not found", "", 404)
        if links.peek(token) is None:
            return _page(
                "This link has expired", "<p>Please ask on the call for a new one.</p>", 410
            )
        return _page(
            f"Send a photo to {landlord}",
            """<p>Take or choose one photo of the problem. Stay on the line while it sends.</p>
<form method="post" enctype="multipart/form-data">
<label for="photo">Photo</label><br>
<input id="photo" name="photo" type="file" accept="image/jpeg,image/png,image/webp" required>
<br><button type="submit">Send photo</button></form>""",
        )

    @app.post("/p/{token}")
    async def photo_upload(token: str, request: Request, photo: UploadFile) -> HTMLResponse:
        if not origin_ok(request):
            return _page("Not found", "", 404)
        if links.peek(token) is None:
            return _page(
                "This link has expired", "<p>Please ask on the call for a new one.</p>", 410
            )
        data = await photo.read(MAX_BYTES + 1)
        media_type = sniff_image(data)
        if len(data) > MAX_BYTES or media_type is None:
            return _page(
                "That file didn't work",
                "<p>Please send a JPEG, PNG or WebP photo under 10 MB.</p>",
                400,
            )
        call_sid = links.redeem(token)
        if call_sid is None:  # used or expired between peek and redeem
            return _page("This link has expired", "", 410)
        await sink.save(call_sid, data, media_type)
        handler = live.get(call_sid)
        if handler is not None:
            task = asyncio.create_task(_assess_and_tell(client, handler, data, media_type))
            _background.add(task)
            task.add_done_callback(_background.discard)
        return _page("Thanks, we've got it", "<p>You can go back to your call now.</p>")


async def _assess_and_tell(
    client: object, handler: AwaabCall, data: bytes, media_type: str
) -> None:
    tools = handler.tools
    if tools is None:
        return
    report = tools.facts.description if tools.facts else ""
    household = [k for k, v in tools.occupants.model_dump().items() if v]
    try:
        assessment = await assess_photo(
            client, data, media_type, report=report, household=household
        )
    except Exception:
        log.exception("photo assessment failed for %s", handler.call.call_sid)
        return
    handler.photo_arrived(assessment)


def create(
    *,
    settings: RelaySettings | None = None,
    client: object | None = None,
    store: Store | None = None,
    messenger: Messenger | None = None,
    sink: PhotoSink | None = None,
    mailer: Mailer | None = None,
    dialer: Dialer | None = None,
    clock: DemoClock | None = None,
) -> FastAPI:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = settings or RelaySettings()
    if client is None:
        import anthropic

        client = anthropic.AsyncAnthropic()
    aliases = aliases_from_env(os.environ.get("DEMO_CALLER_ALIASES"))
    # Count only: the numbers are the owner's and never logged.
    log.info("demo caller aliases loaded: %d", len(aliases))
    if store is None:
        table = os.environ.get("CASES_TABLE")
        if table:
            from awaab.aws import DynamoStore

            store = DynamoStore.from_env(table, aliases)
        else:
            store = MemoryStore.synthetic(aliases)
    if messenger is None:
        messenger = TwilioMessenger.from_env()
        if messenger is None:
            log.warning("TWILIO_ACCOUNT_SID or TWILIO_SMS_FROM missing: texts are recorded only")
            messenger = RecordingMessenger()
    if sink is None:
        bucket = os.environ.get("PHOTO_BUCKET")
        if bucket:
            from awaab.aws import S3PhotoSink

            sink = S3PhotoSink(bucket)
        else:
            sink = MemoryPhotoSink()
    if mailer is None:
        mailer = ResendMailer.from_env()
    log.info("repairs-team email: %s", "on" if mailer else "off")
    holidays = dl.BankHolidays.bundled()
    links = PhotoLinks()
    extras = {
        "postcode_lookup": postcodes.lookup,
        "mailer": mailer,
        "sms_status_url": lambda sid: settings.https_url(f"/sms/status?c={sid}"),
        "staff_url": settings.https_url("/dashboard") if settings.public_base_url else None,
        "transfer_enabled": bool(os.environ.get("ON_CALL_NUMBER")),
    }
    calendar = Calendar(store.contractors, holidays)
    live: dict[str, AwaabCall] = {}
    clock = clock or DemoClock()
    if dialer is None and os.environ.get("FOLLOWUP_ENABLED", "").lower() == "true":
        dialer = TwilioDialer.from_env(dict(os.environ))
        if dialer is None:
            log.warning("FOLLOWUP_ENABLED but TWILIO_ACCOUNT_SID or TWILIO_VOICE_FROM missing")
    followups = None
    if dialer is not None:
        followups = FollowUps(
            store=store,
            dialer=dialer,
            messenger=messenger,
            calendar=calendar,
            clock=clock,
            relay=twiml.RelayOptions(url=settings.wss_url(), **settings.relay_options),
            handoff_url=settings.https_url(settings.handoff_path),
            status_url=lambda sid: settings.https_url(f"/followup/status?c={sid}"),
            sms_status_url=lambda sid: settings.https_url(f"/sms/status?c={sid}"),
        )
    log.info("follow-up calls: %s", "on" if followups else "off")

    def factory(call: RelayCall) -> AwaabCall:
        return AwaabCall(
            call,
            client=client,
            store=store,
            messenger=messenger,
            holidays=holidays,
            photo_link=lambda sid: settings.https_url(f"/p/{links.issue(sid)}"),
            registry=live,
            calendar=calendar,
            extras=extras,
            follow_up_now=clock.now,
        )

    on_call = os.environ.get("ON_CALL_NUMBER") or None
    log.info("warm transfer: %s", "on" if on_call else "off")
    whisper_url = settings.https_url("/whisper")

    app = create_app(
        factory,
        settings,
        handoff_handler=lambda form: transfer_twiml(form, on_call=on_call, whisper_url=whisper_url),
    )
    add_transfer_routes(app, settings=settings, store=store)
    add_sms_status_route(app, settings=settings, store=store, live=live)
    add_photo_routes(
        app,
        settings=settings,
        links=links,
        sink=sink,
        client=client,
        live=live,
        landlord=store.landlord,
    )
    add_dashboard_routes(
        app, settings=settings, store=store, live=live, followups=followups, clock=clock
    )
    if followups is not None:
        add_follow_up_routes(app, settings=settings, followups=followups)
        _run_alongside(app, followups)
    app.state.awaab_live = live
    app.state.awaab_followups = followups
    return app
