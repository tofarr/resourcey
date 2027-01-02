"""Cookie / session authentication (issue #131).

:class:`CookieAuthenticator` is an
:class:`~resourcey.auth.auth_principal.Authenticator` whose credential is a
signed, encrypted cookie carrying a JWE with at least ``sub`` and ``exp``.

Two expiry notions, deliberately:

* the **JWT ``exp``** is the session's hard end, enforced here rather than left
  to the browser's ``Max-Age``. At or past it the cookie is **invalid** (401),
  so a captured cookie stops working and a caller must re-authenticate. The
  browser-side ``Max-Age`` is a convenience, not the control: a client can keep
  presenting an expired cookie for ever otherwise.
* ``refresh_after`` is an optional early-refresh margin *before* ``exp``. A
  cookie inside that window still authenticates and sets
  :attr:`AuthResult.refresh_recommended`, which gives the client a chance to
  renew before the session lapses.

A cookie that cannot be decrypted, names no ``sub``, is structurally bad, or has
no ``exp`` (no expiry is no bound) is *invalid*; ``allow_no_expiry`` opts into
unbounded cookies for callers that manage revocation elsewhere.

When ``user_resource`` is set, a cookie is only as good as the principal it
names: a disabled or deleted user authenticates as *invalid*, so disabling an
account takes effect immediately instead of when the cookie lapses.

When ``session_store`` is set (issue #237), the cookie is also only as good as
the **server-side session** its ``sid`` claim names: a missing, revoked or
expired row is *invalid*, and ``last_seen_at`` is refreshed at most once per
``touch_interval``. With no store the cookie stays stateless — valid until
``exp`` — exactly as before, so the store is opt-in.

That refresh is a **write on the read path** — an authenticated request may
update ``auth_sessions`` — and it is deliberately best-effort: ``last_seen_at``
is telemetry, so a read-only replica or one transient failure logs and
continues rather than turning every authenticated request into a 500.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from pydantic import ConfigDict, Field

from resourcey.auth.auth_principal import (
    Authenticator,
    AuthResult,
    Principal,
    PrincipalKind,
    principal_is_active,
)
from resourcey.auth.auth_role import roles_from_credential
from resourcey.auth.auth_session import (
    DEFAULT_TOUCH_INTERVAL,
    EXP_CLAIM,
    ROLES_CLAIM,
    SUB_CLAIM,
    SessionStore,
    StoredSession,
    live_session,
    token_is_expired,
)
from resourcey.encryption.encryption_service import EncryptionService
from resourcey.http.dependency_builder import request_ctx

logger = logging.getLogger(__name__)


class CookieAuthenticator(Authenticator):
    """Authenticate a request from an encrypted session cookie.

    ``encryption_service`` defaults to the process-wide one. ``refresh_after`` is
    an optional extra margin before ``exp``, so a caller can refresh early.
    ``user_resource`` (optional) re-checks that the named principal still exists
    and is enabled. ``allow_no_expiry`` accepts a cookie without ``exp``; off by
    default, because such a cookie never lapses. ``session_store`` (optional)
    makes the cookie's ``sid`` authoritative: the row must exist and be live, so
    a revoked session stops working before its ``exp``.
    """

    cookie_name: str = "session"
    encryption_service: EncryptionService | None = None
    refresh_after: timedelta | None = None
    user_resource: Any = None
    allow_no_expiry: bool = False
    session_store: SessionStore | None = None
    touch_interval: timedelta = Field(default=DEFAULT_TOUCH_INTERVAL)
    """How stale ``last_seen_at`` may get before a request rewrites it."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def _service(self) -> EncryptionService:
        if self.encryption_service is not None:
            return self.encryption_service
        from resourcey.encryption.encryption_service import get_encryption_service

        return get_encryption_service()

    async def authenticate(self, request: Request) -> AuthResult:
        """Decrypt the cookie's JWE into an :class:`AuthResult`.

        Absent cookie -> *absent*; undecryptable / no ``sub`` / expired / dead
        session / disabled principal -> *invalid*; otherwise *authenticated*,
        with ``refresh_recommended`` when inside the early-refresh window.
        """
        raw = request.cookies.get(self.cookie_name)
        if not raw:
            return AuthResult.absent()
        claims = self._decrypt(raw)
        if claims is None:
            return AuthResult.invalid()
        if self._expired(claims):
            return AuthResult.invalid()
        principal = self._principal_from(claims)
        if principal is None:
            return AuthResult.invalid()
        if not await self._session_is_live(claims, principal, request):
            return AuthResult.invalid()
        if not await principal_is_active(self.user_resource, principal):
            return AuthResult.invalid()
        return AuthResult(
            principal=principal,
            credential_present=True,
            credential_valid=True,
            refresh_recommended=self._is_stale(claims),
        )

    async def _session_is_live(
        self, claims: dict[str, Any], principal: Principal, request: Request
    ) -> bool:
        """Whether the cookie's ``sid`` names a live, server-side session.

        Without a store the cookie is the whole credential, so this is a no-op.
        With one, a cookie carrying **no** ``sid`` is *invalid*: nothing could
        revoke it, and the row is the revocation source of truth. The predicate
        itself is :func:`~resourcey.auth.auth_session.live_session`, shared with
        the OAuth refresh route so renewal cannot resurrect a revoked session.
        """
        store = self.session_store
        if store is None:
            return True
        ctx = request_ctx(request)
        session = await live_session(store, claims, owner_id=principal.id, ctx=ctx)
        if session is None:
            return False
        await self._touch(store, session, ctx)
        return True

    async def _touch(
        self,
        store: SessionStore,
        session: StoredSession,
        ctx: MutableMapping[Any, Any],
    ) -> None:
        """Refresh ``last_seen_at``, at most once per ``touch_interval``.

        Best-effort by design: the *read* decided authentication, and a failed
        telemetry write (a read-only replica, a transient error) must not deny a
        request that the row already authorised.
        """
        now = datetime.now(UTC)
        if now - session.last_seen_at < self.touch_interval:
            return
        try:
            await store.touch(session.id, now, ctx=ctx)
        except Exception:
            logger.warning("Could not refresh session %s last_seen_at", session.id, exc_info=True)

    def _decrypt(self, raw: str) -> dict[str, Any] | None:
        try:
            claims = self._service().decrypt_jwe_token(raw)
        except Exception:
            # An undecryptable / tampered cookie is a bad credential, not a 500.
            return None
        return claims if isinstance(claims, dict) else None

    def _principal_from(self, claims: dict[str, Any]) -> Principal | None:
        raw_sub = claims.get(SUB_CLAIM)
        if raw_sub is None:
            return None
        try:
            subject = UUID(str(raw_sub))
        except ValueError:
            # ``sub`` must be the principal's UUID; anything else is a bad cookie.
            return None
        return Principal(
            id=subject,
            kind=PrincipalKind.USER,
            roles=roles_from_credential(claims.get(ROLES_CLAIM)),
            claims=_string_claims(claims),
        )

    def _expired(self, claims: dict[str, Any]) -> bool:
        """Whether the session has reached its hard ``exp`` boundary."""
        if claims.get(EXP_CLAIM) is None:
            return not self.allow_no_expiry
        return token_is_expired(claims)

    def _is_stale(self, claims: dict[str, Any]) -> bool:
        """Whether the cookie is inside its early-refresh window.

        The threshold is ``exp - refresh_after`` when configured, otherwise
        ``exp`` itself. Expired cookies never reach this point; an ``exp``-less
        cookie (``allow_no_expiry``) has no window and is never stale.
        """
        exp = claims.get(EXP_CLAIM)
        if exp is None:
            return False
        try:
            expires_at = datetime.fromtimestamp(float(exp), tz=UTC)
        except (TypeError, ValueError, OSError, OverflowError):
            return False
        threshold = (
            expires_at - self.refresh_after if self.refresh_after is not None else expires_at
        )
        return datetime.now(UTC) >= threshold

    def dependency(self) -> Callable[..., Any]:
        async def dependency(request: Request) -> AuthResult:
            return await self.authenticate(request)

        dependency.__name__ = "cookie_authenticator_dependency"
        return dependency

    def get_ambient_cookie_names(self) -> frozenset[str]:
        """The configured cookie name: the browser attaches it, not the caller."""
        return frozenset({self.cookie_name})


def _string_claims(claims: dict[str, Any]) -> dict[str, str]:
    """The claims as a ``str -> str`` mapping for :attr:`Principal.claims`.

    Non-scalar claims are dropped: ``claims`` is provenance, not a place to carry
    arbitrary structures.
    """
    return {key: value for key, value in claims.items() if isinstance(value, str)}
