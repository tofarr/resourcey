"""Write-path guards: who may start a state-changing request, and with what body.

Cookie authentication makes every request the browser sends carry the caller's
identity, so a *write* the browser is tricked into sending is a write the victim
performs. ``SameSite`` is the browser's own defence and it is site-scoped, not
origin-scoped: a sibling subdomain of the same registrable domain is *same-site*
and therefore unaffected by ``SameSite=Lax``, while a form POST or a
``multipart/form-data`` upload is a CORS *simple request* that never preflights,
so a CORS allowlist never sees it either.

:class:`OriginGuardMiddleware` is the missing control. It rejects an unsafe
method whose ``Origin`` / ``Sec-Fetch-Site`` says the request was started by
another origin, so it covers the same-site neighbour, the simple request, and
``SameSite=None`` in one place. It acts only on a request that carries one of the
app's session cookies: a credential the browser attaches is the only thing
another origin can borrow, so a request without one has no borrowed authority to
abuse — a server-to-server call, a CLI, and a genuinely public route all keep
working.

The rules, in order:

* a safe method (``GET`` / ``HEAD`` / ``OPTIONS`` / ``TRACE``) always passes —
  reads are not the CSRF surface, and a preflight must reach the CORS middleware;
* a request carrying no session cookie passes: nothing ambient was attached;
* a request carrying neither ``Origin`` nor ``Sec-Fetch-Site`` passes: it was not
  started by a browser (a server, a CLI), so there is no ambient credential for
  an attacker to borrow;
* otherwise the request is trusted only when ``Origin`` names this host or an
  explicitly allowed origin (``"null"`` must be allowed by name, because a
  sandboxed iframe and a ``file://`` page both send it).

A rejection is logged with the offending ``Origin`` / ``Host`` pair, because the
cause is usually a deployment detail — a proxy that rewrites ``Host``, a front-end
that moved — and a bare ``403`` gives the operator nothing to go on.

:func:`require_json_body` is the second half: a generated write route accepts
``application/json`` and nothing else. It turns FastAPI's incidental refusal to
decode a ``text/plain`` body into a stated contract, so the invariant survives a
FastAPI upgrade or a hand-written route.

This module is part of ``resourcey.http``; it imports no code outside the
framework.
"""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from resourcey.core.errors import InvalidInputError

logger = logging.getLogger(__name__)

SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
"""Methods that must never change state, and so are never origin-guarded."""

_SAME_ORIGIN_FETCH_SITES: frozenset[str] = frozenset({"same-origin", "none"})
"""``Sec-Fetch-Site`` values that describe a request the user started on this site.

``none`` is a user-initiated navigation (address bar, bookmark); ``same-origin``
is this origin. ``same-site`` is deliberately *absent*: it is exactly the
sibling-subdomain case the guard exists to reject.
"""

_CSRF_REJECTION = "Cross-origin write rejected: state-changing requests must come from this origin"


class OriginGuardMiddleware:
    """Reject an unsafe method that another origin started with the session cookie.

    ``cookie_names`` is what makes the credential ambient — the names the app's
    authenticator actually reads, so the guard cannot disagree with authentication
    about which cookie carries authority. ``allowed_origins`` names the origins a
    legitimate cross-origin front-end uses (``"https://app.example.com"``);
    comparing against the request's own ``Host`` handles the common case without
    configuration.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        cookie_names: frozenset[str] = frozenset(),
        allowed_origins: frozenset[str] = frozenset(),
    ) -> None:
        self.app = app
        self.cookie_names = frozenset(cookie_names)
        self.allowed_origins = frozenset(_normalize_origin(origin) for origin in allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if not _carries_session_cookie(headers, self.cookie_names):
            await self.app(scope, receive, send)
            return
        if _write_is_trusted(headers, self.allowed_origins):
            await self.app(scope, receive, send)
            return
        logger.warning(
            "Rejected a cross-origin %s %s: Origin=%r Host=%r Sec-Fetch-Site=%r. "
            "Add the origin to csrf_allowed_origins, or check that the proxy "
            "preserves the Host header.",
            scope["method"],
            scope.get("path", ""),
            headers.get("origin"),
            headers.get("host"),
            headers.get("sec-fetch-site"),
        )
        response = JSONResponse(
            content={"error": {"code": "forbidden", "message": _CSRF_REJECTION}},
            status_code=403,
        )
        await response(scope, receive, send)


def _carries_session_cookie(headers: Headers, cookie_names: frozenset[str]) -> bool:
    """Whether the request carries one of ``cookie_names``.

    Presence, not validity: an expired or tampered cookie still means the browser
    attached an ambient credential to this request, and an invalid one fails
    authentication on its own. Checking presence keeps the guard off requests that
    have no borrowed authority to abuse.
    """
    if not cookie_names:
        return False
    raw = headers.get("cookie")
    if raw is None:
        return False
    return any(part.strip().partition("=")[0] in cookie_names for part in raw.split(";"))


def require_json_body(request: Request) -> None:
    """Reject a write whose body is not JSON (a FastAPI dependency).

    A ``multipart/form-data`` upload is the one deliberate exception, and it is
    mounted by hand in ``resourcey.filestore`` rather than generated here.
    """
    content_type = request.headers.get("content-type")
    if content_type is None or not _is_json_content_type(content_type):
        raise InvalidInputError(
            "This endpoint requires a JSON body with Content-Type: application/json"
        )


def _is_json_content_type(raw: str) -> bool:
    maintype, _, subtype = raw.partition(";")[0].strip().lower().partition("/")
    return maintype == "application" and (subtype == "json" or subtype.endswith("+json"))


def _write_is_trusted(headers: Headers, allowed_origins: frozenset[str]) -> bool:
    origin = headers.get("origin")
    fetch_site = headers.get("sec-fetch-site")
    if origin is None and fetch_site is None:
        return True
    if origin is not None:
        return _origin_is_trusted(origin, headers.get("host"), allowed_origins)
    return fetch_site is not None and fetch_site.lower() in _SAME_ORIGIN_FETCH_SITES


def _origin_is_trusted(origin: str, host: str | None, allowed_origins: frozenset[str]) -> bool:
    candidate = _normalize_origin(origin)
    if candidate == "null":
        return "null" in allowed_origins
    if host is not None and _origin_host(candidate) == host.strip().lower():
        return True
    return candidate in allowed_origins


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


def _origin_host(origin: str) -> str:
    """The ``host[:port]`` of an origin, or ``""`` when it is not ``scheme://host``.

    The scheme is deliberately ignored: a TLS-terminating proxy that is not
    configured to rewrite ``scope["scheme"]`` would otherwise make every
    same-origin write look cross-origin. ``Host`` survives that proxy hop, and
    the browser has already told us the request is same-origin via
    ``Sec-Fetch-Site`` where it matters.
    """
    _, separator, rest = origin.partition("://")
    return rest.split("/", 1)[0] if separator else ""
