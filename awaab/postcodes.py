"""Real postcode check through postcodes.io (open data, no key).

Only the postcode is checked, never the house number: postcodes.io has no address-level data, and
full address lookup (Royal Mail PAF) needs a paid licence. The result tells staff whether the
postcode the caller gave exists and which council area it is in.
"""

from __future__ import annotations

import os
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

API = os.environ.get("POSTCODES_API", "https://api.postcodes.io")
TIMEOUT_S = 2.0  # a live call is waiting
_SHAPE = re.compile(r"^[A-Z]{1,2}[0-9][A-Z0-9]? ?[0-9][A-Z]{2}$")

PostcodeLookup = Callable[[str], Awaitable[dict[str, Any]]]


def tidy(postcode: str) -> str:
    """'m113nh' -> 'M11 3NH' (inward code is always the last three characters)."""
    s = re.sub(r"[^A-Za-z0-9]", "", postcode).upper()
    return f"{s[:-3]} {s[-3:]}" if len(s) > 3 else s


async def lookup(postcode: str) -> dict[str, Any]:
    """{"checked": bool, "valid": bool, "postcode": str, "district": str | None}."""
    pc = tidy(postcode)
    if not _SHAPE.match(pc):
        return {"checked": True, "valid": False, "postcode": pc, "district": None}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            resp = await client.get(f"{API}/postcodes/{quote(pc)}")
    except httpx.HTTPError:
        return {"checked": False, "valid": None, "postcode": pc, "district": None}
    if resp.status_code == 404:
        return {"checked": True, "valid": False, "postcode": pc, "district": None}
    if resp.status_code != 200:
        return {"checked": False, "valid": None, "postcode": pc, "district": None}
    result = resp.json().get("result") or {}
    return {
        "checked": True,
        "valid": True,
        "postcode": result.get("postcode", pc),
        "district": result.get("admin_district"),
    }
