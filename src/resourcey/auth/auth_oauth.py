"""``OAuthAuthenticator`` — inbound OAuth / OIDC verification (issue #151).

The inbound half of Part 4: an ``Authenticator`` whose credential is a bearer
token issued by an external identity provider. It composes with an API-key
authenticator through ``CompositeAuthenticator`` for "OAuth **or** API key".

Verification contract:

* Read the presented token, decode its **unverified** ``iss`` claim, and select
  the client row with ``find_by_issuer(iss)``.
* Validate the token against **that row's** JWKS: ``iss``, ``aud``, ``exp`` /
  ``nbf``, and **pin ``alg`` to the row's allowlist** (no ``none`` /
  HMAC-confusion). ``aud`` is skipped only when the client sets the explicit
  ``ANY_AUDIENCE`` (``"*"``) opt-out, for an issuer that issues no ``aud``.
* Map claims onto the ``Principal`` vocabulary: ``sub`` -> ``external_id``,
  ``scope`` / ``scp`` -> ``scopes``, a roles claim -> ``roles``, the rest ->
  ``claims`` (provenance only).
* Resolve ``(iss, sub)`` through the ``ExternalIdentity`` mapping to our internal
  ``user_id``, then reuse the shared store check so a valid external credential
  for a **missing or disabled local user** is rejected. A first-seen ``(iss,
  sub)`` is **fail-closed**.

The ``jwks_uri`` from a row is an SSRF vector and the fetch is **cached**: the
server issues that request, and whoever writes the row steers where it points.
The host allowlist is therefore **closed** by default — only the hosts the
operator declared through config are fetched, unless a deployment opts out.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from base64 import urlsafe_b64decode
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import timedelta
from typing import Annotated, Any, cast
from urllib.parse import urlparse
from uuid import UUID

from fastapi import Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from pydantic import ConfigDict, PrivateAttr

from resourcey.auth.auth_oauth_config import ANY_AUDIENCE, effective_audience
from resourcey.auth.auth_principal import (
    Authenticator,
    AuthResult,
    Principal,
    PrincipalKind,
    principal_is_active,
    resolve_auth_result,
)
from resourcey.auth.auth_role import roles_from_credential

logger = logging.getLogger(__name__)

# Client ids already warned about the ``audience="*"`` opt-out, so the
# per-request check logs once rather than on every token.
_any_audience_warned: set[str] = set()

# The default challenge realm, so a 401 names the scheme.
OAUTH_CHALLENGE = "Bearer"

# The default roles / scopes claim names. A provider varies (Auth0 uses a
# namespaced roles claim; a scoped OAuth token uses ``scope`` or ``scp``).
DEFAULT_ROLES_CLAIM = "roles"
DEFAULT_SCOPE_CLAIMS: tuple[str, ...] = ("scope", "scp")

# The explicit opt-out from the JWKS host allowlist: fetch from any host a client
# row names. Only for a dev box whose rows are entirely operator-written.
ANY_JWKS_HOST = "*"

# The JWT claims always dropped from ``Principal.claims``: ``sub`` is surfaced on
# ``external_id``, the scope / roles claims on ``scopes`` / ``roles`` — all
# decision inputs or the identity itself, not provenance.
_STRUCTURAL_CLAIMS = frozenset({"sub", "iss", "aud", "exp", "nbf", "iat", "jti"})

_bearer_scheme = HTTPBearer(
    scheme_name="OAuthBearer",
    auto_error=False,
    description="OIDC access / ID token sent as `Authorization: Bearer <token>`.",
)


class OAuthAuthenticator(Authenticator):
    """Verify an externally-issued bearer token against its issuer's client row.

    ``client_resource`` is the **inner** client resource whose service exposes
    ``find_by_issuer``; ``None`` fails closed. ``identity_resource`` is the
    ``ExternalIdentity`` resource; ``None`` keeps a credential-only posture.
    ``http_get`` is injectable so tests touch no network.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client_resource: Any = None
    identity_resource: Any = None
    user_resource: Any = None
    jwks_cache_ttl: timedelta | None = timedelta(seconds=300)
    # Hosts a ``jwks_uri`` may name. Empty by default: the URI comes from a row,
    # and fetching it is a server-side request the caller partially steers.
    # ``ANY_JWKS_HOST`` is the explicit "trust every row" opt-out (dev only).
    allowed_hosts: list[str] | None = None
    roles_claim: str = DEFAULT_ROLES_CLAIM
    scope_claims: tuple[str, ...] = DEFAULT_SCOPE_CLAIMS
    http_get: Callable[[str], Awaitable[Mapping[str, Any]]] | None = None
    clock: Callable[[], float] = time.monotonic

    _jwks_cache: dict[str, tuple[KeySet, float]] = PrivateAttr(default_factory=dict)

    async def authenticate(self, request: Request) -> AuthResult:
        """Verify the request's bearer token into an :class:`AuthResult`."""
        token = _presented_token(request)
        if not token:
            return AuthResult.absent()
        issuer = _unverified_issuer(token)
        if issuer is None:
            return AuthResult.invalid()
        client = await self._find_client(issuer)
        if client is None:
            return AuthResult.invalid()
        claims = await self._verify(token, client)
        if claims is None:
            return AuthResult.invalid()
        principal = await self._principal(claims, client)
        if principal is None:
            return AuthResult.invalid()
        if not await principal_is_active(self.user_resource, principal):
            return AuthResult.invalid()
        return AuthResult.authenticated(principal)

    def dependency(self) -> Callable[..., Any]:
        """A FastAPI dependency declaring the ``Bearer`` scheme and returning the result."""

        async def dependency(
            request: Request,
            bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)] = None,
        ) -> AuthResult:
            return await resolve_auth_result(request, self)

        dependency.__name__ = "oauth_authenticator_dependency"
        return dependency

    def challenge(self) -> str:
        """The ``Bearer`` challenge, so a 401 names the scheme."""
        return OAUTH_CHALLENGE

    async def verify_token(self, token: str, client: Any) -> dict[str, Any] | None:
        """Verify an arbitrary token against ``client``'s JWKS; ``None`` on failure.

        The public seam for a token the request-time bearer path never sees —
        e.g. the login callback's OIDC ID token.
        """
        return await self._verify(token, client)

    # ------------------------------------------------------------------
    # Verification
    # ------------------------------------------------------------------

    async def _find_client(self, issuer: str) -> Any | None:
        """The client row / config entry whose ``issuer`` equals ``issuer``."""
        if self.client_resource is None:
            return None
        service = await self.client_resource.get_service({})
        async with service:
            find = getattr(service, "find_by_issuer", None)
            if find is None:  # pragma: no cover - validated upstream
                return None
            return await find(issuer)

    async def _verify(self, token: str, client: Any) -> dict[str, Any] | None:
        """Verify the token's signature, algorithm, and registered claims.

        The algorithm allowlist comes from the client row, never the token header,
        so an ``alg``-confusion attack is rejected before any signature is trusted.
        """
        jwks_uri = getattr(client, "jwks_uri", None)
        if not jwks_uri:
            return None
        if not self._host_allowed(jwks_uri):
            return None
        keyset = await self._keyset(jwks_uri)
        if keyset is None:
            return None
        algorithms = list(getattr(client, "algorithms", None) or ["RS256"])
        try:
            decoded = jwt.decode(token, keyset, algorithms=algorithms)
        except (JoseError, ValueError, KeyError, TypeError):
            return None
        claims = dict(decoded.claims)
        if not _claims_valid(claims, client):
            return None
        return claims

    async def _keyset(self, jwks_uri: str) -> KeySet | None:
        """The (cached) JWKS for ``jwks_uri``; ``None`` when it cannot be fetched."""
        cached = self._cached(jwks_uri)
        if cached is not None:
            return cached
        try:
            document = self.http_get or _default_jwks_get
            payload: Any = document(jwks_uri)
            if inspect.isawaitable(payload):
                payload = await payload
            keyset = KeySet.import_key_set(cast(Any, dict(payload)))
        except Exception:
            return None
        self._cache(jwks_uri, keyset)
        return keyset

    def _host_allowed(self, url: str) -> bool:
        """Whether ``url``'s host may be fetched; no allowlist means no host.

        A ``jwks_uri`` is attacker-influenced whenever a row's writer is not the
        operator, so an unset allowlist must not mean "anywhere": an unfetched
        JWKS fails the token closed, which is the safe default.
        """
        if self.allowed_hosts and ANY_JWKS_HOST in self.allowed_hosts:
            return True
        host = urlparse(url).hostname
        return host is not None and host in (self.allowed_hosts or ())

    # ------------------------------------------------------------------
    # Claims -> principal
    # ------------------------------------------------------------------

    async def _principal(self, claims: dict[str, Any], client: Any) -> Principal | None:
        """Map verified claims onto a principal, resolving the local user id."""
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            return None
        issuer = str(claims.get("iss"))
        user_id = await self._resolve_user_id(issuer, subject)
        if user_id is None and self.identity_resource is not None:
            # A configured mapping with no entry is fail-closed.
            return None
        roles = roles_from_credential(claims.get(self.roles_claim)) | roles_from_credential(
            getattr(client, "roles", None)
        )
        scopes = _scopes_from(claims, self.scope_claims)
        kind = PrincipalKind.USER if user_id is not None else PrincipalKind.SERVICE
        return Principal(
            id=user_id,
            kind=kind,
            external_id=subject,
            roles=roles,
            scopes=scopes,
            claims=_provenance_claims(claims, self.roles_claim, self.scope_claims),
        )

    async def _resolve_user_id(self, issuer: str, subject: str) -> UUID | None:
        """Map ``(issuer, subject)`` to our internal user id, or ``None``."""
        if self.identity_resource is None:
            return None
        service = await self.identity_resource.get_service({})
        async with service:
            find = getattr(service, "find_by_issuer_subject", None)
            if find is None:  # pragma: no cover - validated upstream
                return None
            mapping = await find(issuer, subject)
        if mapping is None:
            return None
        raw = getattr(mapping, "user_id", None)
        if isinstance(raw, UUID):
            return raw
        try:
            return UUID(str(raw))
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # JWKS cache
    # ------------------------------------------------------------------

    def _cached(self, jwks_uri: str) -> KeySet | None:
        if self.jwks_cache_ttl is None:
            return None
        entry = self._jwks_cache.get(jwks_uri)
        if entry is None:
            return None
        keyset, expiry = entry
        if self.clock() >= expiry:
            del self._jwks_cache[jwks_uri]
            return None
        return keyset

    def _cache(self, jwks_uri: str, keyset: KeySet) -> None:
        if self.jwks_cache_ttl is None:
            return
        self._jwks_cache[jwks_uri] = (
            keyset,
            self.clock() + self.jwks_cache_ttl.total_seconds(),
        )


def _presented_token(request: Request) -> str | None:
    """The bearer token from the ``Authorization`` header, or ``None``."""
    authorization = request.headers.get("Authorization")
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[len("bearer ") :].strip() or None
    return None


def _unverified_issuer(token: str) -> str | None:
    """Decode the token's ``iss`` claim **without verifying** (for row selection).

    The value is used only to *select* which keys to verify against; the
    signature and ``iss`` are re-checked against that row's JWKS afterwards.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    try:
        padded = segment + "=" * (-len(segment) % 4)
        payload = json.loads(urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        return None
    issuer = payload.get("iss") if isinstance(payload, dict) else None
    return issuer if isinstance(issuer, str) and issuer else None


def _claims_valid(claims: dict[str, Any], client: Any) -> bool:
    """Validate ``iss`` / ``aud`` / ``exp`` / ``nbf`` against the client row.

    ``decode`` does **not** enforce the registered claims, so they are checked
    here with joserfc's registry.
    """
    now = int(time.time())
    kwargs: dict[str, Any] = {}
    issuer = getattr(client, "issuer", None)
    if issuer:
        kwargs["iss"] = {"essential": True, "value": issuer}
    audience = effective_audience(client)
    if audience is None:
        # Fail closed even for a row inserted straight into the database: an
        # omitted ``aud`` check accepts a token minted for any other app of the
        # same issuer. The config model rejects this case at startup.
        logger.warning(
            "OAuth client %r has no audience or client_id; refusing its tokens",
            getattr(client, "id", None),
        )
        return False
    if audience == ANY_AUDIENCE:
        # The explicit opt-out: the issuer is dedicated to this app and issues no
        # usable ``aud``. ``iss`` / ``exp`` / ``alg`` are still checked below.
        _warn_any_audience_once(client)
    else:
        kwargs["aud"] = {"essential": True, "value": audience}
    try:
        jwt.JWTClaimsRegistry(now=now, **kwargs).validate(claims)
    except (JoseError, ValueError, TypeError):
        return False
    return True


def _warn_any_audience_once(client: Any) -> None:
    """Log the ``audience="*"`` opt-out once per client, not on every token."""
    key = str(getattr(client, "id", None))
    if key in _any_audience_warned:
        return
    _any_audience_warned.add(key)
    logger.warning(
        "OAuth client %r disables the audience check (audience=%r): tokens from "
        "its issuer are accepted for any application. Only safe when that issuer "
        "is dedicated to this one app.",
        key,
        ANY_AUDIENCE,
    )


def _scopes_from(claims: dict[str, Any], scope_claims: Iterable[str]) -> frozenset[str]:
    """The granted scopes from a space-delimited string or a list claim."""
    for name in scope_claims:
        raw = claims.get(name)
        if isinstance(raw, str):
            return frozenset(part for part in raw.split() if part)
        if isinstance(raw, (list, tuple)):
            return frozenset(str(part) for part in raw if str(part))
    return frozenset()


def _provenance_claims(
    claims: dict[str, Any], roles_claim: str, scope_claims: Iterable[str]
) -> dict[str, str]:
    """The remaining scalar claims, for provenance only.

    Structural claims and the roles / scopes claims are dropped — they are
    surfaced on the principal's dedicated fields, which are decision inputs.
    """
    excluded = _STRUCTURAL_CLAIMS | {roles_claim} | set(scope_claims)
    return {
        key: value
        for key, value in claims.items()
        if key not in excluded and isinstance(value, str)
    }


async def _default_jwks_get(url: str) -> Mapping[str, Any]:
    """Fetch a JWKS document over HTTP (production default)."""
    import httpx  # imported lazily so the package imports without a client

    async with httpx.AsyncClient() as client:
        response = await client.get(url)
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        return payload
