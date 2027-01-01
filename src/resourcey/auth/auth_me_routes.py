"""The ``me`` endpoint — the authenticated principal, OIDC-UserInfo shaped (issue #150).

A companion mounted **after** ``create_app`` (the ``06_filestore`` / ``07_oauth``
``register_*_routes`` pattern), answering "who am I?" for an authenticated
caller::

    GET  .../me     the authenticated principal, OIDC UserInfo shaped
    POST .../me     the same body (OIDC UserInfo MUST support GET and POST)

It reads the **same authenticator** the app already passes to ``create_app``, so
the route accepts every method the app configured with no extra wiring.

**Shape.** An OIDC UserInfo object: ``sub`` is REQUIRED and is our internal
``Principal.id`` (the local user id, not the provider's ``external_id``).
``external_id`` / ``kind`` / ``roles`` / ``scopes`` are the framework's extension
over the OIDC claim set. Profile claims are added **only** when a
``user_resource`` is supplied and its row carries a non-``None`` value — an
unavailable claim is **omitted**, never present as ``null``.

**Profile claims (issue #236).** ``email``, ``preferred_username``,
``given_name``, ``family_name``, ``name`` and ``updated_at`` map straight onto
the caller's own row columns (``email``, ``username``, ``first_name``,
``last_name``, ``display_name``, ``updated_at``), and ``email_verified`` is
``true`` when ``email_verified_at`` is set. ``name`` is the **stored**
``display_name``: the framework never derives "first + last, else username",
because that is a product rule the app applies when it writes the row.

``picture`` is the exception: OIDC requires an absolute URL and the framework has
no public base-URL concept, so ``register_me_routes`` takes an optional
``picture_url_for(row) -> str | None`` callable (sync or async). No callable, no
claim.

**Roles.** ``roles`` is the caller's **effective** roles. Under the
credential-carried (simple-roles) rung that is ``Principal.roles``, and passing
no ``role_resolver`` keeps exactly that. Under a store-backed rung the credential
carries no roles, so ``Principal.roles`` is structurally empty; a
``role_resolver`` (e.g. ``rbac_role_resolver(store)``) answers the question from
the store for one extra query, and its answer is unioned with the credential's
(issue #235). Reporting the empty claim would tell a client the caller holds no
roles — a security-relevant lie.

**Not gated by the ``users`` policy.** ``me`` reads the caller's **own** row
through the resource's own service (never an ``AuthorizedService``), so it works
even where the ``users`` surface is admin-only. This is not an escalation: the
route can only ever return the id the credential already proved.

**Strict credential.** The route uses ``required_principal``, not the builder's
posture-gated dependency: ``me`` has no anonymous meaning.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, status

from resourcey.auth.auth_principal import (
    Authenticator,
    Principal,
    required_principal,
)
from resourcey.auth.auth_role import RoleResolver
from resourcey.core.resource import Resource
from resourcey.core.service import NotFoundError
from resourcey.util.missing import MISSING

# The default path segment (``GET`` / ``POST /me``).
DEFAULT_ME_PATH = "me"

#: An app-supplied ``picture`` claim builder: the caller's own row -> absolute URL
#: (or ``None`` to omit the claim). May be sync or async — building a URL often
#: needs I/O (a presigned object URL), so both are supported.
PictureUrlFor = Callable[[Any], Awaitable[str | None] | str | None]

# Claim -> the column behind it. A claim whose column is absent from the row (or
# ``None``) is omitted. ``name`` is the *stored* ``display_name``: "first + last,
# else username" is a product rule, so the framework never derives it.
PROFILE_CLAIM_MAP: dict[str, str] = {
    "email": "email",
    "preferred_username": "username",
    "name": "display_name",
    "given_name": "first_name",
    "family_name": "last_name",
    "updated_at": "updated_at",
}

# Claims a timestamp asserts. OIDC's ``email_verified`` is a boolean while the
# store keeps *when* the address was verified, so the claim is emitted as ``True``
# when the column is set and omitted when it is not — never guessed as ``False``.
VERIFIED_AT_CLAIM_MAP: dict[str, str] = {"email_verified": "email_verified_at"}


def register_me_routes(
    app_or_router: FastAPI | APIRouter,
    *,
    authenticator: Authenticator,
    user_resource: Resource[Any, Any] | None = None,
    role_resolver: RoleResolver | None = None,
    picture_url_for: PictureUrlFor | None = None,
    path: str = DEFAULT_ME_PATH,
    prefix: str = "",
) -> APIRouter:
    """Mount the ``me`` route (``GET`` / ``POST``) on ``app_or_router``.

    ``user_resource`` is an optional principal store whose row enriches the body
    with profile claims; a missing row simply omits them. ``role_resolver`` is an
    optional :class:`~resourcey.auth.auth_role.RoleResolver` for a rung whose
    roles are **not** credential-carried: without it the body reports
    ``principal.roles`` (the simple-roles answer), with it the body reports the
    credential's roles unioned with the resolved ones, so a store-backed caller
    is not told it holds no roles.

    ``picture_url_for`` is the one claim the framework cannot build itself: an
    OIDC ``picture`` must be an **absolute** URL and the framework has no public
    base-URL concept. The callable receives the caller's own row (so it can read
    ``avatar_file_key``) and returns the URL, or ``None`` to omit the claim. It
    may be sync or async. With no callable the claim is never emitted — never
    guessed.
    """
    dependency = required_principal(authenticator)
    router = APIRouter(tags=["Auth"])

    async def me(principal: Principal = Depends(dependency)) -> dict[str, Any]:  # noqa: B008
        body = _principal_body(principal, await _effective_roles(principal, role_resolver))
        body.update(await _profile_claims(user_resource, principal, picture_url_for))
        return body

    me.__name__ = "me"
    for method in ("GET", "POST"):
        _route(router, "/" + path.strip("/"), method, me)

    app_or_router.include_router(router, prefix="" if prefix == "/" else prefix)
    return router


async def _effective_roles(
    principal: Principal, role_resolver: RoleResolver | None
) -> frozenset[str]:
    """The caller's roles as reported by ``me``.

    The credential's roles are the whole answer under the simple-roles rung, so
    ``role_resolver=None`` keeps that behaviour exactly. A resolver adds the roles
    the principal holds in its store; the union is what authorization will see,
    because both a ``RolePolicyResolver`` and a store-backed resolver contribute
    to the same decision.
    """
    if role_resolver is None:
        return principal.roles
    return principal.roles | await role_resolver.roles_for(principal)


def _principal_body(principal: Principal, roles: frozenset[str]) -> dict[str, Any]:
    """The always-present part of the body, straight off the ``Principal``."""
    body: dict[str, Any] = {
        "sub": str(principal.id),
        "kind": principal.kind.value,
        "roles": sorted(roles),
        "scopes": sorted(principal.scopes),
    }
    if principal.external_id is not None:
        body["external_id"] = principal.external_id
    return body


async def _profile_claims(
    user_resource: Resource[Any, Any] | None,
    principal: Principal,
    picture_url_for: PictureUrlFor | None = None,
) -> dict[str, Any]:
    """The caller's profile claims, read from its **own** row.

    The lookup opens the resource's own service directly (never an
    ``AuthorizedService``), so the ``users`` read grant does not gate ``me``.
    """
    if user_resource is None or principal.id is None:
        return {}
    service = await user_resource.get_service({})
    async with service:
        try:
            row = await service.read(principal.id)
        except NotFoundError:
            return {}
    claims: dict[str, Any] = {}
    for claim, attribute in PROFILE_CLAIM_MAP.items():
        value = getattr(row, attribute, MISSING)
        if value is MISSING or value is None:
            continue
        claims[claim] = value
    claims.update(_verified_claims(row))
    if picture_url_for is not None:
        url = picture_url_for(row)
        if inspect.isawaitable(url):
            url = await url
        if url is not None:
            claims["picture"] = url
    return claims


def _verified_claims(row: Any) -> dict[str, Any]:
    """The claims a stored timestamp asserts (``email_verified`` and friends)."""
    return {
        claim: True
        for claim, attribute in VERIFIED_AT_CLAIM_MAP.items()
        if getattr(row, attribute, None) is not None
    }


def _route(router: APIRouter, path: str, method: str, handler: Callable[..., Any]) -> None:
    """Add a route unless one already exists at that path + method (escape hatch)."""
    existing = {
        (getattr(route, "path", None), m)
        for route in router.routes
        for m in getattr(route, "methods", set())
    }
    if (path, method) in existing:
        return
    router.add_api_route(
        path,
        handler,
        methods=[method],
        summary="The authenticated principal (OIDC UserInfo shape)",
        description=(
            "Return the caller's own principal as an OIDC-UserInfo-shaped object. "
            "A credential is required; an absent or invalid one is 401."
        ),
        status_code=status.HTTP_200_OK,
        name=handler.__name__,
    )
