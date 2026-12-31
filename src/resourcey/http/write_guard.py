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
``SameSite=None`` in one place. It is deliberately credential-agnostic: the
builder decides whether an app needs it (see
:meth:`~resourcey.http.dependency_builder.DependencyBuilder.get_write_origin_guard`),
because only the caller knows whether its credential is ambient.

The rules, in order:

* a safe method (``GET`` / ``HEAD`` / ``OPTIONS`` / ``TRACE``) always passes —
  reads are not the CSRF surface, and a preflight must reach the CORS middleware;
* a request carrying neither ``Origin`` nor ``Sec-Fetch-Site`` passes: it was not
  started by a browser (a server, a CLI), so there is no ambient credential for
  an attacker to borrow;
* otherwise the request is trusted only when ``Origin`` names this host or an
  explicitly allowed origin (``"null"`` must be allowed by name, because a
  sandboxed iframe and a ``file://`` page both send it).

:func:`require_json_body` is the second half: a generated write route accepts
``application/json`` and nothing else. It turns FastAPI's incidental refusal to
decode a ``text/plain`` body into a stated contract, so the invariant survives a
FastAPI upgrade or a hand-written route.

This module is part of ``resourcey.http``; it imports no code outside the
framework.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from resourcey.core.errors import InvalidInputError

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
    """Reject an unsafe method whose ``Origin`` / ``Sec-Fetch-Site`` is another origin.

    ``allowed_origins`` names the origins a legitimate cross-origin front-end
    uses (``"https://app.example.com"``). Comparing against the request's own
    ``Host`` handles the common case without configuration; the allowlist is for
    a front-end that genuinely lives on another site.
    """

    def __init__(self, app: ASGIApp, *, allowed_origins: frozenset[str] = frozenset()) -> None:
        self.app = app
        self.allowed_origins = frozenset(_normalize_origin(origin) for origin in allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if _write_is_trusted(headers, self.allowed_origins):
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            content={"error": {"code": "forbidden", "message": _CSRF_REJECTION}},
            status_code=403,
        )
        await response(scope, receive, send)


@dataclass(frozen=True)
class WriteOriginGuard:
    """The write-origin policy a builder hands to the transport.

    ``allowed_origins`` is empty by default: same-origin only. An app with a
    cross-origin front-end names that front-end explicitly rather than widening
    the cookie's ``SameSite``, which would also expose every simple request.
    """

    allowed_origins: frozenset[str] = frozenset()

    def install(self, app: Starlette) -> None:
        """Mount the middleware on ``app``. Must run before the app starts serving."""
        app.add_middleware(OriginGuardMiddleware, allowed_origins=self.allowed_origins)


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
