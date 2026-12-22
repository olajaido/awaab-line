"""Read-only demo dashboard: live calls, the tool trace, deadlines, bookings and texts.

Public by design for judges, so it shows synthetic tenancies only, masks phone numbers, keeps
the latest calls only, and has no write routes. CloudFront and WAF sit in front; the origin
header check applies as on every other route. Staff who open /staff?key=<STAFF_TOKEN> get a
cookie that also shows the call summary and any address an unidentified caller gave.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from awaab.store import Case, Store
from awaab.tools import SEVERITY_WORDS, CallTools
from relay_core import security
from relay_core.security import mask_phone
from relay_core.server import ORIGIN_HEADER, RelaySettings

if TYPE_CHECKING:
    from awaab.agent import AwaabCall
    from awaab.followup import DemoClock, FollowUps

MAX_CALLS = 10
_PAGE = Path(__file__).with_name("dashboard.html")
_PHONE_KEYS = {"to", "from", "caller", "phone"}


def _scrub(value: Any) -> Any:
    """Mask anything that looks like a phone number field before it leaves the service."""
    if isinstance(value, dict):
        return {
            k: mask_phone(v) if k in _PHONE_KEYS and isinstance(v, str) else _scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _from_tools(t: CallTools, live: bool) -> dict[str, Any]:
    case = t.store.case_for_call(t.call_sid)
    out = _from_case(case) if case else {"reference": None}
    sev = t.result.severity if t.result else None
    return {
        **out,
        "call": t.call_sid[-6:],
        "live": live,
        "tenant": t.tenancy.first_name if t.tenancy else None,
        "address_given": out.get("address_given") or t.address_given,
        "caller": mask_phone(t.caller),
        "severity": out.get("severity") or (SEVERITY_WORDS[sev] if sev is not None else None),
        "category": out.get("category") or (t.result.category.value if t.result else None),
        "trace": _scrub(t.trace),
        "transcript": t.transcript,
        "texts": _scrub(t.texts),
    }


def _from_case(c: Case) -> dict[str, Any]:
    return {
        "reference": c.reference,
        "call": c.call_sid[-6:],
        "live": False,
        "aware_at": c.aware_at.isoformat(),
        "severity": SEVERITY_WORDS[c.severity],
        "category": c.category.value,
        "awaab_applies": c.awaab_applies,
        "human_review": c.human_review,
        "deadlines": c.deadlines,
        "appointment": c.appointment,
        "reasons": c.reasons,
        "summary": c.summary,
        "caller_name": c.caller_name,
        "address_given": c.address_given,
        "handoff": c.handoff,
        "transferred": c.handoff_note is not None,
        "follow_up": c.follow_up,
        "texts": _scrub(c.sms),
        "trace": _scrub(c.trace),
        "transcript": c.transcript,
    }


STAFF_COOKIE = "awaab_staff"


_STAFF_ONLY = {"summary", "transcript", "texts"}
# Tool inputs that carry what the caller said, by tool. Results stay: they come from code.
_PRIVATE_ARGS = {"identify_caller": {"postcode", "house", "street"}, "create_case": {"summary"}}


def _public_trace(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for entry in trace:
        hidden = _PRIVATE_ARGS.get(str(entry.get("tool")), set())
        args = entry.get("args")
        if hidden and isinstance(args, dict):
            entry = {
                **entry,
                "args": {k: ("(staff only)" if k in hidden else v) for k, v in args.items()},
            }
        out.append(entry)
    return out


def _public(call: dict[str, Any]) -> dict[str, Any]:
    """The open dashboard: tool calls, deadline and booking stay; what the caller said, the
    texts sent to them, the summary and any address they gave are staff only."""
    out = {k: v for k, v in call.items() if k not in _STAFF_ONLY}
    out["trace"] = _public_trace(call.get("trace") or [])
    out["texts"] = [
        {"kind": t.get("kind"), "status": t.get("status"), "delivery": t.get("delivery")}
        for t in call.get("texts") or []
    ]
    fu = call.get("follow_up")
    if fu:
        out["follow_up"] = {k: v for k, v in fu.items() if k not in {"transcript", "note"}}
    a = call.get("address_given")
    if a:
        out["address_given"] = {"district": a.get("district"), "valid": a.get("valid")}
    return out


def staff_cookie_value(token: str) -> str:
    return hashlib.sha256(f"awaab-staff:{token}".encode()).hexdigest()


def snapshot(
    store: Store, live: dict[str, AwaabCall], *, staff: bool = True
) -> list[dict[str, Any]]:
    return [c if staff else _public(c) for c in _snapshot(store, live)]


def _snapshot(store: Store, live: dict[str, AwaabCall]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    calls: list[dict[str, Any]] = []
    for handler in list(live.values()):
        if handler.tools is not None:
            calls.append(_from_tools(handler.tools, live=True))
            seen.add(handler.tools.call_sid)
    for case in store.recent_cases(MAX_CALLS):
        if case.call_sid not in seen:
            calls.append(_from_case(case))
    return calls[:MAX_CALLS]


def add_dashboard_routes(
    app: FastAPI,
    *,
    settings: RelaySettings,
    store: Store,
    live: dict[str, AwaabCall],
    followups: FollowUps | None = None,
    clock: DemoClock | None = None,
) -> None:
    def origin_ok(request: Request) -> bool:
        return security.origin_secret_ok(
            settings.origin_verify_secret, request.headers.get(ORIGIN_HEADER)
        )

    @app.get("/dashboard")
    async def dashboard(request: Request) -> HTMLResponse:
        if not origin_ok(request):
            return HTMLResponse("Not found", status_code=404)
        return HTMLResponse(_PAGE.read_text(), headers={"Cache-Control": "no-store"})

    token = os.environ.get("STAFF_TOKEN", "")

    def is_staff(request: Request) -> bool:
        got = request.cookies.get(STAFF_COOKIE, "")
        return bool(token) and hmac.compare_digest(got, staff_cookie_value(token))

    @app.get("/staff")
    async def staff_login(request: Request, key: str = "") -> Response:
        if not origin_ok(request) or not token or not hmac.compare_digest(key, token):
            return HTMLResponse("Not found", status_code=404)
        resp = RedirectResponse("/dashboard", status_code=303)
        resp.set_cookie(
            STAFF_COOKIE,
            staff_cookie_value(token),
            max_age=12 * 3600,
            httponly=True,
            secure=True,
            samesite="strict",
        )
        return resp

    @app.get("/dashboard/api")
    async def dashboard_api(request: Request) -> JSONResponse:
        if not origin_ok(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        staff = is_staff(request)
        return JSONResponse(
            {
                "landlord": store.landlord,
                "staff": staff,
                "follow_ups": followups is not None,
                "demo_clock": clock.describe() if clock is not None else None,
                "calls": snapshot(store, live, staff=staff),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/staff/demo/fast-forward")
    async def fast_forward(request: Request) -> JSONResponse:
        """Demo only: jump the follow-up clock to a case's check time, mark its visit missed,
        and ring the tenant now. Staff cookie (SameSite=Strict) required."""
        if not origin_ok(request) or not is_staff(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        if followups is None:
            return JSONResponse({"error": "follow-up calls are off"}, status_code=409)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        reference = str(body.get("reference", ""))[:20] if isinstance(body, dict) else ""
        case = followups.fast_forward(reference)
        if case is None:
            return JSONResponse({"error": "no follow-up waiting for that case"}, status_code=404)
        started = await followups.tick()
        return JSONResponse({"reference": case.reference, "calls_started": started})

    @app.post("/staff/demo/reset")
    async def reset_clock(request: Request) -> JSONResponse:
        if not origin_ok(request) or not is_staff(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        if clock is not None:
            clock.reset()
        return JSONResponse({"reset": True})
