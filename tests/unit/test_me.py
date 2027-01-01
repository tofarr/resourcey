"""Tests for the ``me`` endpoint (issue #150).

These drive the real code paths — a real config-list API-key authenticator, a
real ``ListResource`` principal store, and the real ``create_app`` transport with
the route mounted after it — with no mocks. Covered:

* ``GET`` / ``POST /me`` both return the OIDC-UserInfo-shaped body;
* ``sub`` is always present and is the internal principal id;
* an absent credential is a ``401`` even under ``Posture.OPTIONAL`` (the strict
  dependency), and an invalid one is a ``401``;
* ``external_id`` / ``kind`` / ``roles`` / ``scopes`` come off the ``Principal``;
* profile claims are included only when the caller's own row carries a
  non-``None`` value — an unavailable claim is omitted, not ``null``;
* ``given_name`` / ``family_name`` / ``name`` come from the stored
  ``first_name`` / ``last_name`` / ``display_name`` columns, and
  ``email_verified`` is the boolean a set ``email_verified_at`` asserts (#236);
* ``picture`` is emitted only when the app supplies ``picture_url_for`` (sync or
  async) and that callable answers a URL — never guessed, never ``null`` (#236);
* ``me`` reads only the caller's own row, independent of the ``users`` policy;
* the path is configurable and a pre-existing route wins.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, SecretStr

from resourcey.auth.auth_api_key import API_KEY_HEADER_NAME, ApiKeyAuthenticator
from resourcey.auth.auth_api_key_resource import config_api_key_resource
from resourcey.auth.auth_authorized_dependency import AuthorizedDependencyBuilder, Posture
from resourcey.auth.auth_config import ApiKeyConfig, ApiKeysConfig
from resourcey.auth.auth_me_routes import register_me_routes
from resourcey.auth.auth_policy import DenyAll, ReadOnly
from resourcey.auth.auth_principal import (
    Authenticator,
    AuthResult,
    Principal,
    PrincipalKind,
)
from resourcey.auth.auth_role import RolePolicyResolver
from resourcey.core.manifest import Manifest
from resourcey.http.app import create_app
from resourcey.list.list_resource import ListResource

USER_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_ID = UUID("22222222-2222-2222-2222-222222222222")
API_KEY = "me-secret"
API_KEY_HEADER = {API_KEY_HEADER_NAME: API_KEY}


class Profile(BaseModel):
    """The principal store model: the caller's own row, with optional profile fields.

    The field names mirror ``auth_rbac.User``'s profile columns, so what is
    exercised here is the claim mapping a real deployment gets (issue #236).
    """

    id: UUID
    email: str | None = None
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    display_name: str | None = None
    email_verified_at: datetime | None = None


def _keys() -> ApiKeysConfig:
    return ApiKeysConfig(
        api_keys=[
            ApiKeyConfig(
                id="k1",
                key=SecretStr(API_KEY),
                principal_id=str(USER_ID),
                roles=["ADMIN"],
            )
        ]
    )


def _authenticator() -> ApiKeyAuthenticator:
    return ApiKeyAuthenticator(key_resource=config_api_key_resource(_keys()))


def _manifest(users: list[Profile]) -> Manifest:
    return Manifest(resources=[ListResource(users, path="users")])


def _app(
    users: list[Profile],
    *,
    path: str = "me",
    user_resource: Any | None = None,
    authenticator: Authenticator | None = None,
    role_resolver: Any | None = None,
    picture_url_for: Any | None = None,
) -> FastAPI:
    resource = ListResource(users, path="users")
    manifest = _manifest(users)
    # The app runs OPTIONAL posture to prove `me` stays strict regardless — the
    # route's own strict dependency, not the builder's, is what guards it.
    builder = AuthorizedDependencyBuilder(
        authenticator=authenticator or _authenticator(),
        policy_resolver=RolePolicyResolver(
            role_policies={},
            resource_defaults={"users": [ReadOnly()]},
            default=[DenyAll()],
        ),
        posture=Posture.OPTIONAL,
    )
    app = create_app(manifest, dependency_builder=builder)
    register_me_routes(
        app,
        authenticator=authenticator or _authenticator(),
        user_resource=user_resource if user_resource is not None else resource,
        role_resolver=role_resolver,
        picture_url_for=picture_url_for,
        path=path,
    )
    return app


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    users = [
        Profile(
            id=USER_ID,
            email="a@example.com",
            username="alice",
            first_name="Ada",
            last_name="Lovelace",
            display_name="Ada Lovelace",
            email_verified_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
    ]
    app = _app(users)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_get_me_returns_oidc_shape(client: AsyncClient) -> None:
    resp = await client.get("/me", headers=API_KEY_HEADER)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sub"] == str(USER_ID)
    assert body["kind"] == "service"
    assert body["roles"] == ["ADMIN"]
    assert body["scopes"] == []
    # Profile claims come from the caller's own row, mapped from the stored
    # columns (`name` is the stored `display_name`, never derived here).
    assert body["email"] == "a@example.com"
    assert body["preferred_username"] == "alice"
    assert body["name"] == "Ada Lovelace"
    assert body["given_name"] == "Ada"
    assert body["family_name"] == "Lovelace"
    # OIDC's `email_verified` is a boolean; the store keeps when it was verified.
    assert body["email_verified"] is True
    # No external identity for a first-party credential: omitted, not null.
    assert "external_id" not in body


async def test_post_me_returns_the_same_body(client: AsyncClient) -> None:
    get_body = (await client.get("/me", headers=API_KEY_HEADER)).json()
    post_body = (await client.post("/me", headers=API_KEY_HEADER)).json()
    assert get_body == post_body


async def test_absent_credential_is_401_even_under_optional_posture(client: AsyncClient) -> None:
    resp = await client.get("/me")
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


async def test_invalid_credential_is_401(client: AsyncClient) -> None:
    resp = await client.get("/me", headers={API_KEY_HEADER_NAME: "wrong"})
    assert resp.status_code == 401


async def test_unavailable_profile_claim_is_omitted_not_null() -> None:
    # The caller's row carries no email / username / name, so those claims are
    # absent from the body entirely — never present as null.
    users = [Profile(id=USER_ID)]
    app = _app(users, user_resource=ListResource(users, path="users"))
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["sub"] == str(USER_ID)
    for claim in (
        "email",
        "preferred_username",
        "name",
        "given_name",
        "family_name",
        "email_verified",
        "updated_at",
        "picture",
    ):
        assert claim not in body


async def test_a_missing_store_row_still_returns_sub() -> None:
    # No row for the caller's id: profile claims are omitted, `sub` still served.
    users = [Profile(id=OTHER_ID, email="other@example.com")]
    app = _app(users, user_resource=ListResource(users, path="users"))
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["sub"] == str(USER_ID)
    assert "email" not in body


async def _body_with_picture(picture_url_for: Any | None) -> dict[str, Any]:
    """The served body for a caller whose row carries an avatar pointer."""
    users = [Profile(id=USER_ID, display_name="Ada Lovelace")]
    app = _app(users, picture_url_for=picture_url_for)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            return (await c.get("/me", headers=API_KEY_HEADER)).json()


async def test_picture_is_omitted_without_a_callable() -> None:
    """`picture` needs an absolute URL, and the framework has no base URL.

    Rather than guess one, the claim is simply absent — the caller's app opts in
    by passing ``picture_url_for``.
    """
    assert "picture" not in await _body_with_picture(None)


async def test_picture_is_omitted_when_the_callable_declines() -> None:
    """A callable that answers ``None`` omits the claim (no avatar uploaded)."""
    body = await _body_with_picture(lambda row: None)
    assert "picture" not in body
    assert body["name"] == "Ada Lovelace"


async def test_picture_is_the_callable_answer() -> None:
    """The callable sees the caller's own row and its answer is the claim."""
    seen: list[str | None] = []

    def picture_url_for(row: Any) -> str | None:
        seen.append(getattr(row, "avatar_file_key", None))
        return f"https://cdn.example.com/avatars/{row.id}"

    body = await _body_with_picture(picture_url_for)
    assert body["picture"] == f"https://cdn.example.com/avatars/{USER_ID}"
    # The row is handed over so the app can key off its own avatar pointer.
    assert seen == [None]


async def test_picture_from_an_async_callable_is_awaited_not_serialized() -> None:
    """An async callable is awaited, so the claim is the URL and not a coroutine.

    A presigned-URL implementation is I/O, so the natural ``picture`` builder is
    async; returning the coroutine would put an unserializable object in the body.
    """
    seen: list[Any] = []

    async def picture_url_for(row: Any) -> str | None:
        seen.append(row.id)
        return f"https://cdn.example.com/avatars/{row.id}"

    body = await _body_with_picture(picture_url_for)
    assert body["picture"] == f"https://cdn.example.com/avatars/{USER_ID}"
    assert seen == [USER_ID]


async def test_an_async_callable_that_declines_omits_the_picture() -> None:
    async def picture_url_for(row: Any) -> str | None:
        return None

    assert "picture" not in await _body_with_picture(picture_url_for)


async def test_the_name_claim_is_not_derived_from_the_parts() -> None:
    """`name` is the stored ``display_name``, never "first + last".

    Deriving it would make the claim un-editable (a user who wants "Ada L." could
    not have it) and would disagree with what the app renders, so the framework
    serves the column and the app computes the fallback when it writes the row.
    """
    users = [Profile(id=USER_ID, first_name="Ada", last_name="Lovelace")]
    app = _app(users, user_resource=ListResource(users, path="users"))
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["given_name"] == "Ada"
    assert body["family_name"] == "Lovelace"
    assert "name" not in body


async def test_no_user_resource_means_no_profile_claims() -> None:
    # The credential-only posture: no store to enrich from, so only the
    # principal is served (the shape examples 01-03 get).
    users = [Profile(id=USER_ID, email="a@example.com")]
    manifest = _manifest(users)
    app = create_app(manifest)
    register_me_routes(app, authenticator=_authenticator(), user_resource=None)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["sub"] == str(USER_ID)
    assert "email" not in body


async def test_me_is_not_gated_by_the_users_policy() -> None:
    # The `users` surface is admin-only (DENY for this un-roled service caller);
    # `me` still returns the caller's own profile because it reads the resource
    # directly rather than through the authorized service.
    users = [Profile(id=USER_ID, email="a@example.com")]
    resource = ListResource(users, path="users")
    manifest = _manifest(users)
    builder = AuthorizedDependencyBuilder(
        authenticator=_authenticator(),
        policy_resolver=RolePolicyResolver(
            role_policies={}, resource_defaults={"users": [DenyAll()]}, default=[DenyAll()]
        ),
        posture=Posture.OPTIONAL,
    )
    app = create_app(manifest, dependency_builder=builder)
    register_me_routes(app, authenticator=_authenticator(), user_resource=resource)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # The admin-only users collection is denied for this caller...
            assert (await c.get("/users", headers=API_KEY_HEADER)).json()["items"] == []
            # ...but the caller's own `me` still resolves.
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["sub"] == str(USER_ID)
    assert body["email"] == "a@example.com"


async def test_me_reads_only_the_callers_own_row() -> None:
    # Two rows; the caller's credential names USER_ID, so only that profile is
    # returned even though OTHER_ID's row exists in the same store.
    users = [
        Profile(id=USER_ID, email="a@example.com"),
        Profile(id=OTHER_ID, email="other@example.com"),
    ]
    app = _app(users)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["email"] == "a@example.com"


async def test_path_is_configurable() -> None:
    users = [Profile(id=USER_ID, email="a@example.com")]
    app = _app(users, path="userinfo")
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.get("/userinfo", headers=API_KEY_HEADER)).status_code == 200
            assert (await c.get("/me", headers=API_KEY_HEADER)).status_code == 404


class _ExternalAuthenticator(Authenticator):
    """A deterministic authenticator resolving an external-IdP principal.

    The OAuth authenticator only produces an ``external_id`` / ``scopes`` after
    a full JWKS + identity-map pipeline; this subclass exercises the route's
    handling of those fields directly (the ``Authenticator`` seam is the intended
    extension point, as the other auth tests use it).
    """

    async def authenticate(self, request: Any) -> AuthResult:
        return AuthResult.authenticated(
            Principal(
                id=USER_ID,
                kind=PrincipalKind.USER,
                external_id="auth0|abc",
                scopes=frozenset({"openid", "email"}),
            )
        )


async def test_external_identity_and_scopes_are_surfaced() -> None:
    users = [Profile(id=USER_ID, email="a@example.com")]
    app = _app(
        users,
        user_resource=ListResource(users, path="users"),
        authenticator=_ExternalAuthenticator(),
    )
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["sub"] == str(USER_ID)
    assert body["external_id"] == "auth0|abc"
    assert body["kind"] == "user"
    assert body["scopes"] == ["email", "openid"]


class _StoreRoles:
    """A ``RoleResolver`` over a fixed map — the seam, not a mocked route.

    The store-backed implementation (``RbacRoleResolver``) is exercised against
    real RBAC tables in ``test_rbac.py``; here the point is the route's handling
    of a resolver's answer.
    """

    def __init__(self, roles: dict[UUID, frozenset[str]]) -> None:
        self._roles = roles
        self.calls: list[UUID | None] = []

    async def roles_for(self, principal: Principal) -> frozenset[str]:
        self.calls.append(principal.id)
        return self._roles.get(principal.id, frozenset())  # type: ignore[arg-type]


async def test_a_role_resolver_adds_the_roles_the_credential_cannot_carry() -> None:
    """Issue #235: the store-backed rung's caller is not told it holds no roles.

    The credential's roles are still reported (a combined rung unions both
    sources), and the resolver is asked exactly once, for the caller's own id.
    """
    users = [Profile(id=USER_ID, email="a@example.com")]
    resolver = _StoreRoles({USER_ID: frozenset({"viewer", "author"})})
    app = _app(users, role_resolver=resolver)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    # The config key carries ADMIN; the store adds its two roles.
    assert body["roles"] == ["ADMIN", "author", "viewer"]
    assert resolver.calls == [USER_ID]


async def test_without_a_role_resolver_the_credential_roles_are_the_answer() -> None:
    """Backward compatible: no resolver means ``Principal.roles``, unchanged."""
    users = [Profile(id=USER_ID, email="a@example.com")]
    app = _app(users)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            body = (await c.get("/me", headers=API_KEY_HEADER)).json()
    assert body["roles"] == ["ADMIN"]
