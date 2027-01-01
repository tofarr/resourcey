"""The cross-origin write guard.

A session cookie is an **ambient** credential: the browser attaches it to any
request it is told to send, including one another origin talks it into sending.
So a state-changing request started by an attacker's page would run with the
victim's identity, their roles, and past every policy the framework has.

The two controls people assume cover this do not:

* ``SameSite`` is **site**-scoped, not origin-scoped. The default ``Lax`` stops a
  cross-site form POST, but ``evil.example.com`` and ``app.example.com`` are
  same-site, so a sibling subdomain is unaffected; an app on ``SameSite=None``
  (some OAuth flows need it) loses even the site scope.
* A CORS allowlist never sees the request. A form POST or a
  ``multipart/form-data`` upload is a CORS *simple* request: no preflight, so the
  browser sends it, the server executes it, and CORS only decides whether the
  attacker's JavaScript may read the reply. The write has already landed.

So the decision is made here, from ``Origin`` / ``Sec-Fetch-Site``, before the
handler runs. It is a transport middleware rather than a route dependency so it
covers the generated routes, the hand-written ``files`` upload and
``POST /batch-edit`` uniformly.

Two conditions gate it, and both are explicit below:

1. **Unsafe method only.** ``GET`` / ``HEAD`` / ``OPTIONS`` / ``TRACE`` pass
   straight through: reads are not this control's surface, and a CORS preflight
   must reach ``CORSMiddleware`` to be answered. That is only correct while no
   write is mounted on a safe method — see ``routes.ACTION_METHODS``.
2. **The request must carry the app's session cookie** — presence, not validity.
   An expired or tampered cookie still means the browser attached an ambient
   credential, and an invalid one fails authentication on its own. A request with
   no session cookie has no borrowed authority to abuse, so a machine client, a
   webhook, and a genuinely public route all keep working.

The per-request decision:

| Request | Verdict |
|---|---|
| safe method | pass |
| no session cookie | pass |
| neither ``Origin`` nor ``Sec-Fetch-Site`` | pass — a server or CLI, not a browser |
| ``Sec-Fetch-Site: same-origin`` / ``none`` | pass |
| ``Origin`` host == ``Host`` | pass — the scheme is ignored, so a TLS-terminating proxy does not make every write look cross-origin |
| ``Origin`` in the allowlist | pass — the explicit cross-origin opt-in |
| ``Origin: null`` | reject, unless ``"null"`` is allowed |
| ``Sec-Fetch-Site: same-site`` / ``cross-site`` | reject |

Deliberately out of scope: **reads and exfiltration**. An attacker's page can
still make the victim's browser ``GET`` a resource and leak the response through
a side channel. This guard covers unsafe methods only.

This module is part of ``resourcey.http``; it imports only lower framework layers.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi import Request, status
from starlette.types import ASGIApp, Receive, Scope, Send

from resourcey.http.dependency_builder import WriteOriginPolicy
from resourcey.http.routes import _error_response

logger = logging.getLogger(__name__)

# The methods RFC 9110 defines as safe. A request on one is not this control's
# surface: ``SameSite=Lax`` sends the cookie on a cross-site top-level
# navigation, so a write mounted on a safe method would be CSRF-able by a plain
# link — hence the invariant in ``routes.ACTION_METHODS``.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

# ``Sec-Fetch-Site`` values that already say "same origin", which is the one case
# that needs no further check.
SAME_ORIGIN_FETCH_SITES = frozenset({"same-origin", "none"})

# The opaque origin a sandboxed frame or a ``data:`` URL sends.
OPAQUE_ORIGIN = "null"

_CROSS_ORIGIN_WRITE_MESSAGE = (
    "Cross-origin write refused: this request carried the session cookie from an "
    "origin that is not this host. If a front-end on another origin makes these "
    "requests legitimately, name it in csrf_allowed_origins."
)


def rejects_write(
    *,
    origin: str | None,
    host: str | None,
    sec_fetch_site: str | None,
    allowed_origins: frozenset[str],
) -> bool:
    """Whether a cookie-bearing unsafe request was started by another origin.

    Pure, and covers every row of the decision table below the two gates the
    caller applies (an unsafe method, and the session cookie being present).
    """
    if sec_fetch_site is not None and sec_fetch_site.strip().lower() in SAME_ORIGIN_FETCH_SITES:
        return False
    if origin is not None:
        normalized = _normalize_origin(origin)
        if normalized in {_normalize_origin(allowed) for allowed in allowed_origins}:
            return False
        if normalized == OPAQUE_ORIGIN:
            return True
        origin_host = _origin_host(origin)
        # A missing ``Host`` is as untrustworthy as a mismatched one, so both reject.
        return origin_host is None or origin_host != _normalize_host(host)
    # Only a browser sets ``Sec-Fetch-Site``, so any value it carries means
    # another origin; absent means a server or CLI, which has no origin to forge.
    return sec_fetch_site is not None


class OriginGuardMiddleware:
    """Refuse a cross-origin unsafe request that carries the app's session cookie.

    Mounted by the app assembly only when the dependency builder's
    :meth:`~resourcey.http.dependency_builder.DependencyBuilder.get_write_origin_policy`
    names a cookie, so an API-key-only or bearer-only app is untouched.
    """

    def __init__(self, app: ASGIApp, policy: WriteOriginPolicy) -> None:
        self.app = app
        self.policy = policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self._refuses(scope):
            rejection = _error_response(
                "forbidden", _CROSS_ORIGIN_WRITE_MESSAGE, status.HTTP_403_FORBIDDEN
            )
            await rejection(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refuses(self, scope: Scope) -> bool:
        """Whether this request is refused; logs the inputs when it is."""
        if scope["method"] in SAFE_METHODS:
            return False
        request = Request(scope)
        # The same parser ``CookieAuthenticator`` reads, so the guard and
        # authentication cannot disagree about which cookie is present.
        cookies = request.cookies
        if not any(name in cookies for name in self.policy.cookie_names):
            return False
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        sec_fetch_site = request.headers.get("sec-fetch-site")
        if not rejects_write(
            origin=origin,
            host=host,
            sec_fetch_site=sec_fetch_site,
            allowed_origins=self.policy.allowed_origins,
        ):
            return False
        # A bare 403 leaves an operator guessing, and the usual cause is a
        # deployment detail: a proxy that rewrites ``Host``, or a front-end that
        # moved to a new host.
        logger.warning(
            "Refused a cross-origin %s %s: Origin=%r Host=%r Sec-Fetch-Site=%r.",
            scope["method"],
            scope.get("path"),
            origin,
            host,
            sec_fetch_site,
        )
        return True


def _normalize_origin(origin: str) -> str:
    """An origin in comparable form: trimmed, without a trailing slash, lowercased.

    Scheme and host are case-insensitive, and a configured origin with a stray
    trailing slash would otherwise silently never match.
    """
    return origin.strip().rstrip("/").lower()


def _normalize_host(host: str | None) -> str:
    """The ``Host`` header in comparable form (empty when absent)."""
    return (host or "").strip().lower()


def _origin_host(origin: str) -> str | None:
    """The ``host[:port]`` an ``Origin`` names, or ``None`` when it names no host.

    The scheme is dropped on purpose: a TLS-terminating proxy forwards plain
    HTTP, so comparing schemes would make every write look cross-origin.
    """
    return urlsplit(origin.strip()).netloc.lower() or None
