"""Request authentication: Twilio signatures and the CloudFront origin secret.

Behind CloudFront and an ALB the URL the app sees is not the URL Twilio signed, so signatures are
always checked against the configured public base URL plus the request path and query.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit


def compute_signature(auth_token: str, url: str, params: Mapping[str, str] | None = None) -> str:
    """Twilio's scheme: HMAC-SHA1 over the URL followed by sorted POST params (key + value)."""
    payload = url + "".join(f"{k}{v}" for k, v in sorted((params or {}).items()))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _variants(url: str) -> list[str]:
    """Twilio may sign with or without an explicit default port; accept both forms."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    default = {"https": 443, "wss": 443, "http": 80, "ws": 80}.get(parts.scheme)
    out = [url]
    if parts.port is None and default:
        out.append(urlunsplit(parts._replace(netloc=f"{host}:{default}")))
    elif parts.port == default:
        out.append(urlunsplit(parts._replace(netloc=host)))
    return out


def validate_signature(
    auth_token: str, url: str, params: Mapping[str, str] | None, signature: str | None
) -> bool:
    if not auth_token or not signature:
        return False
    return any(
        hmac.compare_digest(compute_signature(auth_token, candidate, params), signature)
        for candidate in _variants(url)
    )


def public_url(base_url: str, path: str, query: str = "", *, scheme: str | None = None) -> str:
    """Rebuild the URL Twilio called from the configured public base URL."""
    parts = urlsplit(base_url.rstrip("/"))
    new_scheme = scheme or parts.scheme
    return urlunsplit((new_scheme, parts.netloc, parts.path + path, query, ""))


def origin_secret_ok(expected: str | None, received: str | None) -> bool:
    """CloudFront adds a secret header; the ALB is reachable only from CloudFront's prefix list,
    and this check stops anyone who finds the ALB name from bypassing WAF."""
    if not expected:
        return True
    return received is not None and hmac.compare_digest(expected, received)


def mask_phone(number: str | None) -> str:
    if not number:
        return ""
    return "*" * max(len(number) - 3, 0) + number[-3:]
