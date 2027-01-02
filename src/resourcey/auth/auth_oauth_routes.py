"""The interactive OAuth flow routes — login / callback / refresh (issue #151).

A companion mounted **after** ``create_app``. It owns the interactive flow, which
is not one of the eight ``Action`` members::

    GET  .../oauth/login      redirect to the provider's auth_url (state + PKCE)
    GET  .../oauth/callback   exchange the code, persist the token, mint our session
    POST .../oauth/refresh    the token service's locked refresh

**Session posture: BFF.** The callback mints **our own** session cookie; the
browser presents *our* cookie, never the provider's access token. The provider's
refresh token lives only, encrypted, in the token table.

**Expiry alignment.** Our session token's ``exp`` matches the IdP token's expiry,
and the browser cookie's ``Max-Age`` is clamped down to it.

**Ephemeral flow state.** ``state``, the PKCE verifier, and the authorization code
are seconds-lived and single-use, so they are carried in a short-TTL JWE cookie,
not a table.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import JSONResponse, RedirectResponse

from resourcey.auth.auth_config import SessionCookieConfig
from resourcey.auth.auth_oauth import OAuthAuthenticator
from resourcey.auth.auth_oauth_config import IdpConfig
from resourcey.auth.auth_oauth_provider import (
    OAuthCredentialProvider,
    TokenResponse,
    authorize_url,
)
from resourcey.auth.auth_oauth_token import OAuthTokenService, StoredToken
from resourcey.auth.auth_principal import Principal, PrincipalKind
from resourcey.auth.auth_role import roles_from_credential
from resourcey.auth.auth_session import (
    EXTERNAL_CLAIM,
    ROLES_CLAIM,
    SUB_CLAIM,
    SessionCookieMinter,
    SessionStore,
    live_session,
)
from resourcey.core.errors import InvalidInputError
from resourcey.core.resource import Resource
from resourcey.encryption.encryption_service import EncryptionService, get_encryption_service
from resourcey.http.dependency_builder import request_ctx

# The OIDC scope that makes a provider include an ID token in the token
# response. Requested in addition to the client's configured scopes on the
# interactive login route only — the outbound-only path requests none.
_OPENID_SCOPE = "openid"

# The flow-state JWE claim keys (carried in the short-TTL state cookie).
_STATE_CLAIM = "state"
_VERIFIER_CLAIM = "verifier"
_CLIENT_CLAIM = "client"
_REDIRECT_CLAIM = "redirect"

# The callback route's ``name`` (so ``request.url_for`` can build its URL).
_CALLBACK_NAME = "oauth_callback"

# The ``amr`` value a session minted by this flow records: the account-security
# screen can then tell an IdP login from a password one (#237).
_OAUTH_AMR = "oauth"


def register_oauth_routes(
    app_or_router: FastAPI | APIRouter,
    client_resource: Resource[Any, Any],
    *,
    token_resource: Resource[Any, Any] | None = None,
    identity_resource: Resource[Any, Any] | None = None,
    authenticator: OAuthAuthenticator | None = None,
    config: IdpConfig | None = None,
    session_config: SessionCookieConfig | None = None,
    encryption_service: EncryptionService | None = None,
    session_store: SessionStore | None = None,
    http_post: Callable[..., Any] | None = None,
    http_get: Callable[..., Any] | None = None,
    prefix: str = "",
) -> APIRouter:
    """Mount the interactive login / callback / refresh routes.

    ``token_resource`` and ``identity_resource`` are required for the callback /
    refresh. ``authenticator`` supplies the JWKS verification the callback reuses
    to verify the provider's ID token. ``http_post`` / ``http_get`` are
    injectable so tests touch no network.

    ``session_store`` opts into server-side sessions: the callback then creates a
    row through :class:`~resourcey.auth.auth_session.SessionCookieMinter`, so the
    session it mints is listable and revocable like any other, and the refresh
    route refuses a cookie whose row is gone. Without it the cookie is stateless,
    as before.
    """
    resolved = config if config is not None else IdpConfig.get_instance()
    session = session_config if session_config is not None else SessionCookieConfig.get_instance()
    encryption = encryption_service or get_encryption_service()
    minter = SessionCookieMinter(
        session, encryption_service=encryption, session_store=session_store
    )
    token_verifier = authenticator or OAuthAuthenticator(
        client_resource=client_resource,
        http_get=http_get,
        allowed_hosts=resolved.jwks_allowed_hosts,
    )

    router = APIRouter(tags=["OAuth"])

    _add_login_route(router, client_resource, resolved, session, encryption)
    if token_resource is not None and identity_resource is not None:
        _add_callback_route(
            router,
            client_resource,
            token_resource,
            identity_resource,
            token_verifier,
            resolved,
            minter,
            encryption,
            http_post,
        )
        _add_refresh_route(
            router,
            client_resource,
            token_resource,
            resolved,
            minter,
            http_post,
        )

    app_or_router.include_router(router, prefix="" if prefix == "/" else prefix)
    return router


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


def _add_login_route(
    router: APIRouter,
    client_resource: Resource[Any, Any],
    config: IdpConfig,
    session: SessionCookieConfig,
    encryption: EncryptionService,
) -> None:
    async def login(client: str, request: Request) -> Any:
        record = await _read_client(client_resource, client)
        redirect_uri = _redirect_uri(record, request)
        verifier = _code_verifier()
        state = secrets.token_urlsafe(32)
        url = authorize_url(
            record,
            state=state,
            redirect_uri=redirect_uri,
            code_challenge=_code_challenge(verifier),
            extra_scopes=(_OPENID_SCOPE,),
        )
        state_token = encryption.create_jwe_token(
            {
                _STATE_CLAIM: state,
                _VERIFIER_CLAIM: verifier,
                _CLIENT_CLAIM: client,
                _REDIRECT_CLAIM: redirect_uri,
            },
            expires_in=timedelta(seconds=config.oauth_flow_state_ttl_seconds),
        )
        response = RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
        _set_flow_cookie(response, config, session, state_token)
        return response

    login.__name__ = "oauth_login"
    _route(
        router,
        "/" + config.oauth_login_path.lstrip("/"),
        ["GET"],
        login,
        summary="Begin the OAuth login flow",
        description="Redirect the browser to the provider's authorization endpoint (state + PKCE).",
    )


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------


def _add_callback_route(
    router: APIRouter,
    client_resource: Resource[Any, Any],
    token_resource: Resource[Any, Any],
    identity_resource: Resource[Any, Any],
    authenticator: OAuthAuthenticator,
    config: IdpConfig,
    minter: SessionCookieMinter,
    encryption: EncryptionService,
    http_post: Callable[..., Any] | None,
) -> None:
    async def callback(request: Request, code: str | None = None, state: str | None = None) -> Any:
        flow = _read_flow_state(request, config, encryption)
        if flow is None:
            raise InvalidInputError("Missing or expired OAuth flow state")
        if not state or state != flow.get(_STATE_CLAIM):
            raise InvalidInputError("OAuth state mismatch")
        if not code:
            raise InvalidInputError("Missing authorization code")
        record = await _read_client(client_resource, str(flow.get(_CLIENT_CLAIM)))
        verifier = flow.get(_VERIFIER_CLAIM)

        token_service = await _token_service(token_resource)
        async with token_service:
            provider = OAuthCredentialProvider(token_service, http_post)
            exchanged = await provider.exchange_code(
                record,
                code=code,
                redirect_uri=str(flow.get(_REDIRECT_CLAIM)),
                code_verifier=str(verifier) if verifier else None,
            )
            principal = await _resolve_principal(
                identity_resource, record, exchanged, authenticator
            )
            stored = await token_service.store(
                principal_id=cast(UUID, principal.id),
                client_id=record.id,
                access_token=exchanged.access_token,
                refresh_token=exchanged.refresh_token,
                expires_at=exchanged.expires_at,
                refresh_expires_at=exchanged.refresh_expires_at,
                scope=exchanged.scope,
            )
        response = await _session_response(minter, principal, stored)
        # The flow state is single-use: clear the state cookie on consumption so
        # a replay within its TTL cannot re-exchange the same code.
        response.delete_cookie(
            config.oauth_state_cookie_name,
            path="/",
            secure=minter.config.session_cookie_secure,
        )
        return response

    callback.__name__ = _CALLBACK_NAME
    _route(
        router,
        "/" + config.oauth_callback_path.lstrip("/"),
        ["GET"],
        callback,
        summary="Complete the OAuth login flow",
        description="Exchange the code, persist the token, and mint our session cookie.",
    )


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


def _add_refresh_route(
    router: APIRouter,
    client_resource: Resource[Any, Any],
    token_resource: Resource[Any, Any],
    config: IdpConfig,
    minter: SessionCookieMinter,
    http_post: Callable[..., Any] | None,
) -> None:
    async def refresh(request: Request, client: str) -> Any:
        claims = minter.claims(request)
        principal = _principal_from_claims(claims)
        if claims is None or principal is None or principal.id is None:
            raise InvalidInputError("No active session to refresh")
        # Refresh mints a *new* session, so it asks the store the same question the
        # authenticator asks: a revoked (or pre-password-change, or ``sid``-less)
        # cookie must not renew into a live session, which would undo revocation.
        store = minter.session_store
        if store is not None and (
            await live_session(store, claims, owner_id=principal.id, ctx=request_ctx(request))
            is None
        ):
            raise InvalidInputError("No active session to refresh")
        record = await _read_client(client_resource, client)
        token_service = await _token_service(token_resource)
        async with token_service:
            provider = OAuthCredentialProvider(token_service, http_post)
            token = await token_service.refresh(
                principal_id=principal.id, client=record, provider=provider
            )
        # The refreshed session replaces the one the request carried, and that
        # one is revoked: a renewal must not leave the old id live.
        return await _session_response(minter, principal, token, rotate_from=claims)

    refresh.__name__ = "oauth_refresh"
    _route(
        router,
        "/" + config.oauth_refresh_path.lstrip("/"),
        ["POST"],
        refresh,
        summary="Refresh the session",
        description="Exchange the stored refresh token for a fresh session (locked refresh).",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _read_client(client_resource: Resource[Any, Any], client_id: str) -> Any:
    service = await client_resource.get_service({})
    async with service:
        return await service.read(client_id)


async def _token_service(token_resource: Resource[Any, Any]) -> OAuthTokenService:
    """Open the token resource's service, typed as :class:`OAuthTokenService`."""
    service = await token_resource.get_service({})
    return cast(OAuthTokenService, service)


async def _resolve_principal(
    identity_resource: Resource[Any, Any],
    record: Any,
    token: TokenResponse,
    authenticator: OAuthAuthenticator,
) -> Principal:
    """Resolve the internal principal for the exchanged token's ``(iss, sub)``.

    Identity on the interactive flow comes from the OIDC **ID token**, never the
    access token: the access token's format and contents are provider-defined
    (and frequently opaque — Google, Microsoft Entra ID, Okta/Auth0 default
    settings, Keycloak, GitHub, …), while the ID token is the JWT OIDC
    guarantees carries ``iss`` / ``sub`` / ``aud`` / ``exp``. It is verified
    through the same JWKS path :class:`~resourcey.auth.auth_oauth.OAuthAuthenticator`
    uses for the bearer-token path (signature, issuer, audience, expiry, and
    ``alg`` pinned to the client row's allowlist) — never an unverified decode,
    even though the exchange itself ran over a trusted back-channel to the
    provider's token endpoint. ``(iss, sub)`` is then resolved through the
    ``ExternalIdentity`` mapping; a first-seen pair is **fail-closed**.
    """
    if not token.id_token:
        raise InvalidInputError(
            "Provider returned no ID token; request the 'openid' scope for interactive login."
        )
    claims = await authenticator.verify_token(token.id_token, record)
    if claims is None:
        raise InvalidInputError("The provider's ID token failed verification")
    subject = claims.get("sub")
    issuer = claims.get("iss")
    if not isinstance(subject, str) or not subject:
        raise InvalidInputError("Provider ID token carries no subject")
    service: Any = await identity_resource.get_service({})
    async with service:
        mapping = await service.find_by_issuer_subject(str(issuer), subject)
    if mapping is None:
        raise InvalidInputError("No local user is linked to this external identity; fail-closed.")
    return Principal(
        id=_as_uuid(mapping.user_id),
        kind=PrincipalKind.USER,
        external_id=subject,
        roles=roles_from_credential(getattr(record, "roles", None)),
    )


async def _session_response(
    minter: SessionCookieMinter,
    principal: Principal,
    token: StoredToken,
    *,
    rotate_from: dict[str, Any] | None = None,
) -> Any:
    """Mint our session cookie, its ``exp`` matching the IdP token's expiry.

    The claim set and the browser flags come from
    :class:`~resourcey.auth.auth_session.SessionCookieMinter`, so this path cannot
    drift from any other first-party login. The remaining IdP lifetime is the
    session's hard end, so our session never outlives the provider's.
    """
    remaining = max(int((token.expires_at - datetime.now(UTC)).total_seconds()), 0)
    response = JSONResponse(content={"status": "ok"})
    await minter.mint(
        response,
        principal,
        ttl=timedelta(seconds=remaining),
        amr=(_OAUTH_AMR,),
        rotate_from=rotate_from,
    )
    return response


def _set_flow_cookie(
    response: Any, config: IdpConfig, session: SessionCookieConfig, token: str
) -> None:
    response.set_cookie(
        config.oauth_state_cookie_name,
        token,
        max_age=config.oauth_flow_state_ttl_seconds,
        httponly=True,
        secure=session.session_cookie_secure,
        samesite="lax",
    )


def _read_flow_state(
    request: Request, config: IdpConfig, encryption: EncryptionService
) -> dict[str, Any] | None:
    raw = request.cookies.get(config.oauth_state_cookie_name)
    if not raw:
        return None
    try:
        claims = encryption.decrypt_jwe_token(raw)
    except (ValueError, KeyError, TypeError):
        return None
    return claims if isinstance(claims, dict) else None


def _principal_from_claims(claims: dict[str, Any] | None) -> Principal | None:
    """The principal a session cookie names, if the session is still valid.

    An expired session is refused: renewal must not extend a session past the
    bound ``CookieAuthenticator`` enforces, or expiry means nothing. A session
    with no ``exp`` is refused for the same reason: ``allow_no_expiry`` lets such
    a cookie *authenticate*, but renewal has no bound to extend, so
    ``/oauth/refresh`` is deliberately stricter than the authenticator.
    """
    if claims is None:
        return None
    try:
        user_id = _as_uuid(claims.get(SUB_CLAIM))
    except (ValueError, TypeError):
        return None
    return Principal(
        id=user_id,
        kind=PrincipalKind.USER,
        external_id=claims.get(EXTERNAL_CLAIM),
        roles=roles_from_credential(claims.get(ROLES_CLAIM)),
    )


def _redirect_uri(record: Any, request: Request) -> str:
    configured = getattr(record, "redirect_uri", None)
    if configured:
        return str(configured)
    return str(request.url_for(_CALLBACK_NAME))


def _code_verifier() -> str:
    return secrets.token_urlsafe(64)


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _as_uuid(value: Any) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _route(
    router: APIRouter,
    path: str,
    methods: list[str],
    handler: Callable[..., Any],
    *,
    summary: str,
    description: str | None = None,
) -> None:
    """Add a route unless one already exists at that path + method (escape hatch)."""
    existing = {
        (getattr(route, "path", None), m)
        for route in router.routes
        for m in getattr(route, "methods", set())
    }
    for method in methods:
        if (path, method) in existing:
            continue
        router.add_api_route(
            path,
            handler,
            methods=[method],
            summary=summary,
            description=description,
            status_code=status.HTTP_200_OK,
            name=handler.__name__,
        )
