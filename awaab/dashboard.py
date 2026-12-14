"""Read-only demo dashboard: live calls, the tool trace, deadlines, bookings and texts.

Public by design for judges, so it shows synthetic tenancies only, masks phone numbers, keeps
the latest calls only, and has no write routes. CloudFront and WAF sit in front; the origin
header check applies as on every other route.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from awaab.store import Case, Store
from awaab.tools import SEVERITY_WORDS, CallTools
from relay_core import security
from relay_core.security import mask_phone
from relay_core.server import ORIGIN_HEADER, RelaySettings

if TYPE_CHECKING:
    from awaab.agent import AwaabCall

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
        "texts": _scrub(c.sms),
        "trace": _scrub(c.trace),
        "transcript": c.transcript,
    }


def snapshot(store: Store, live: dict[str, AwaabCall]) -> list[dict[str, Any]]:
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
    app: FastAPI, *, settings: RelaySettings, store: Store, live: dict[str, AwaabCall]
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

    @app.get("/dashboard/api")
    async def dashboard_api(request: Request) -> JSONResponse:
        if not origin_ok(request):
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(
            {"landlord": store.landlord, "calls": snapshot(store, live)},
            headers={"Cache-Control": "no-store"},
        )
