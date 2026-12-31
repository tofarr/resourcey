"""The write-path guards: an origin check on unsafe methods, and a JSON body contract.

A cookie authenticator makes the credential ambient, so a write another origin
talks the browser into sending is a write the victim performs. ``SameSite`` does
not separate two subdomains of one registrable domain, and a CORS allowlist never
sees a simple request (a form POST, a ``multipart`` upload), so the transport
itself has to decide. These tests drive the real ``create_app`` path over SQLite,
so every assertion is on behaviour a browser would see.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.auth.auth_api_key import ApiKeyAuthenticator
from resourcey.auth.auth_authorized_dependency import AuthorizedDependencyBuilder, Posture
from resourcey.auth.auth_cookie import CookieAuthenticator
from resourcey.auth.auth_policy import AllowAllResolver
from resourcey.auth.auth_principal import Authenticator, CompositeAuthenticator
from resourcey.core.manifest import Manifest
from resourcey.core.service import Action
from resourcey.http.app import create_app
from resourcey.http.dependency_builder import DependencyBuilder
from resourcey.http.routes import ACTION_METHODS, register_routes
from resourcey.http.write_guard import SAFE_METHODS, OriginGuardMiddleware
from resourcey.sql.sql_resource import SqlResource
from resourcey.triggers.triggered_dependency_builder import TriggeredDependencyBuilder


class GuardBase(DeclarativeBase):
    pass


class Widget(GuardBase):
    __tablename__ = "widgets"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(50))


WRITE_PATH = "/widgets"


def _dummy_maker() -> async_sessionmaker[AsyncSession]:
    """A session factory for a resource that is only inspected, never queried."""
    return async_sessionmaker(create_async_engine("sqlite+aiosqlite:///:memory:"))


def _builder(
    authenticator: Authenticator | None = None, **kwargs: Any
) -> AuthorizedDependencyBuilder:
    """A builder whose policies allow everything, so only the guard can refuse.

    ``Posture.OPTIONAL`` means an absent credential writes as anonymous: the
    guard's decision is then the only thing standing between the request and a
    committed row, which is what these tests are about.
    """
    return AuthorizedDependencyBuilder(
        authenticator=authenticator if authenticator is not None else CookieAuthenticator(),
        policy_resolver=AllowAllResolver(),
        posture=Posture.OPTIONAL,
        **kwargs,
    )


@asynccontextmanager
async def _client(builder: DependencyBuilder) -> AsyncIterator[AsyncClient]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    widget = SqlResource(Widget, session_factory=maker)
    manifest = Manifest(resources=[widget])
    app = create_app(manifest, dependency_builder=builder)
    async with engine.begin() as conn:
        await conn.run_sync(GuardBase.metadata.create_all)
    try:
        async with (
            manifest,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            yield client
    finally:
        await engine.dispose()


def _cross_site(origin: str = "https://evil.example", site: str = "cross-site") -> dict[str, str]:
    return {"Origin": origin, "Sec-Fetch-Site": site}


async def _names(client: AsyncClient) -> list[str]:
    page = (await client.get(WRITE_PATH)).json()
    return [item["name"] for item in page["items"]]


# ---------------------------------------------------------------------------
# The origin guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_non_browser_write_is_allowed():
    async with _client(_builder()) as client:
        response = await client.post(WRITE_PATH, json={"name": "cli"})
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_same_origin_write_is_allowed():
    async with _client(_builder()) as client:
        response = await client.post(
            WRITE_PATH, json={"name": "page"}, headers=_cross_site("http://test", "same-origin")
        )
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_a_cross_site_write_is_rejected_and_does_not_write():
    async with _client(_builder()) as client:
        response = await client.post(WRITE_PATH, json={"name": "csrf"}, headers=_cross_site())
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"
        assert await _names(client) == []


@pytest.mark.asyncio
async def test_a_same_site_neighbour_is_rejected():
    """Two subdomains of one registrable domain are same-site, so ``SameSite`` is silent."""
    async with _client(_builder()) as client:
        response = await client.post(
            WRITE_PATH,
            json={"name": "neighbour"},
            headers=_cross_site("https://other.example.com", "same-site"),
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_an_origin_without_fetch_metadata_is_checked():
    """Older browsers send ``Origin`` but no ``Sec-Fetch-Site``."""
    async with _client(_builder()) as client:
        response = await client.post(
            WRITE_PATH, json={"name": "old"}, headers={"Origin": "https://evil.example"}
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_fetch_metadata_alone_is_enough():
    """A request with no ``Origin`` still declares where it came from."""
    async with _client(_builder()) as client:
        trusted = await client.post(
            WRITE_PATH, json={"name": "same"}, headers={"Sec-Fetch-Site": "same-origin"}
        )
        rejected = await client.post(
            WRITE_PATH, json={"name": "cross"}, headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert (trusted.status_code, rejected.status_code) == (201, 403)
        assert await _names(client) == ["same"]


@pytest.mark.asyncio
async def test_an_origin_without_a_scheme_is_not_assumed_trusted():
    """A malformed ``Origin`` falls through to the allowlist rather than matching."""
    async with _client(_builder()) as client:
        rejected = await client.post(WRITE_PATH, json={"name": "bare"}, headers={"Origin": "test"})
        assert rejected.status_code == 403


@pytest.mark.asyncio
async def test_an_allowlisted_origin_without_a_scheme_matches_exactly():
    builder = _builder(csrf_allowed_origins=["Test"])
    async with _client(builder) as client:
        response = await client.post(WRITE_PATH, json={"name": "bare"}, headers={"Origin": "test"})
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_an_opaque_origin_is_rejected():
    async with _client(_builder()) as client:
        response = await client.post(WRITE_PATH, json={"name": "null"}, headers={"Origin": "null"})
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_an_allowlisted_origin_may_write():
    builder = _builder(csrf_allowed_origins=["https://app.example"])
    async with _client(builder) as client:
        response = await client.post(
            WRITE_PATH,
            json={"name": "spa"},
            headers=_cross_site("https://app.example", "cross-site"),
        )
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_a_cross_site_read_is_still_allowed():
    async with _client(_builder()) as client:
        response = await client.get(WRITE_PATH, headers=_cross_site())
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_every_unsafe_method_is_guarded():
    async with _client(_builder()) as client:
        created = await client.post(WRITE_PATH, json={"name": "keep"})
        widget_id = created.json()["id"]
        patch = await client.patch(
            f"{WRITE_PATH}/{widget_id}", json={"name": "changed"}, headers=_cross_site()
        )
        delete = await client.delete(f"{WRITE_PATH}/{widget_id}", headers=_cross_site())
        assert (patch.status_code, delete.status_code) == (403, 403)
        assert await _names(client) == ["keep"]


@pytest.mark.asyncio
async def test_a_cookie_inside_a_composite_is_guarded():
    builder = _builder(
        CompositeAuthenticator(authenticators=[CookieAuthenticator(), ApiKeyAuthenticator()])
    )
    async with _client(builder) as client:
        response = await client.post(WRITE_PATH, json={"name": "csrf"}, headers=_cross_site())
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_an_api_key_app_keeps_its_cross_origin_clients():
    """A caller-chosen credential is not ambient, so there is nothing to steal."""
    builder = _builder(ApiKeyAuthenticator())
    async with _client(builder) as client:
        response = await client.post(WRITE_PATH, json={"name": "machine"}, headers=_cross_site())
        assert response.status_code == 201


def test_the_guard_is_only_asked_for_by_cookie_builders():
    assert _builder(ApiKeyAuthenticator()).get_write_origin_guard() is None
    assert _builder().get_write_origin_guard() is not None


def test_the_triggered_builder_does_not_shadow_the_guard():
    """Wrapping a cookie builder in triggers must not silently drop its CSRF guard."""
    wrapped = TriggeredDependencyBuilder(inner=_builder())
    assert wrapped.get_write_origin_guard() is not None


@pytest.mark.asyncio
async def test_non_http_scopes_pass_through():
    """The middleware guards HTTP requests; a lifespan / websocket scope is not one."""
    seen: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    middleware = OriginGuardMiddleware(app, allowed_origins=frozenset())
    await middleware({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]


# ---------------------------------------------------------------------------
# The JSON body contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_create_body_must_be_json():
    async with _client(_builder()) as client:
        for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
            headers = {"Content-Type": content_type} if content_type else {}
            response = await client.post(WRITE_PATH, content='{"name":"form"}', headers=headers)
            assert response.status_code == 400, content_type
        assert await _names(client) == []


@pytest.mark.asyncio
async def test_an_update_body_must_be_json():
    async with _client(_builder()) as client:
        widget_id = (await client.post(WRITE_PATH, json={"name": "keep"})).json()["id"]
        response = await client.patch(
            f"{WRITE_PATH}/{widget_id}",
            content='{"name":"form"}',
            headers={"Content-Type": "text/plain"},
        )
        assert response.status_code == 400
        assert await _names(client) == ["keep"]


@pytest.mark.asyncio
async def test_a_batch_edit_body_must_be_json():
    async with _client(_builder()) as client:
        response = await client.post(
            "/batch-edit", content="[]", headers={"Content-Type": "text/plain"}
        )
        assert response.status_code == 400


@pytest.mark.asyncio
async def test_a_vendor_json_media_type_is_accepted():
    async with _client(_builder()) as client:
        response = await client.post(
            WRITE_PATH,
            content='{"name":"vendor"}',
            headers={"Content-Type": "application/vnd.api+json"},
        )
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_a_delete_needs_no_body():
    async with _client(_builder()) as client:
        widget_id = (await client.post(WRITE_PATH, json={"name": "gone"})).json()["id"]
        response = await client.delete(f"{WRITE_PATH}/{widget_id}")
        assert response.status_code == 204


# ---------------------------------------------------------------------------
# The no-mutating-GET invariant
# ---------------------------------------------------------------------------


def test_every_action_declares_a_method():
    assert set(ACTION_METHODS) == set(Action)


def test_write_actions_never_use_a_safe_method():
    for action in (Action.CREATE, Action.UPDATE, Action.DELETE):
        assert ACTION_METHODS[action] not in SAFE_METHODS


def test_read_actions_use_a_safe_method():
    for action in (Action.READ, Action.SEARCH, Action.COUNT, Action.BATCH_READ):
        assert ACTION_METHODS[action] in SAFE_METHODS


def _generated_routes(path: str = WRITE_PATH) -> set[tuple[str, frozenset[str]]]:
    """The routes ``register_routes`` builds for one fully-supported resource.

    Read off the returned router rather than the app: FastAPI appends an
    ``include_router`` as a lazy wrapper, so ``app.routes`` is not the flat list
    until the app serves its first request.
    """
    resource = SqlResource(Widget, session_factory=_dummy_maker)
    router = register_routes(APIRouter(), resource, dependency_builder=_builder())
    return {
        (route.path, frozenset(route.methods or ()))
        for route in router.routes
        if getattr(route, "path", "").startswith(path)
    }


def test_generated_routes_mount_writes_only_on_unsafe_methods():
    """The whole generated surface for one resource: reads on GET, writes elsewhere."""
    expected = {
        (WRITE_PATH, frozenset({"GET"})),
        (f"{WRITE_PATH}/count", frozenset({"GET"})),
        (f"{WRITE_PATH}/batch-read", frozenset({"GET"})),
        (WRITE_PATH, frozenset({"POST"})),
        (f"{WRITE_PATH}/{{id}}", frozenset({"GET"})),
        (f"{WRITE_PATH}/{{id}}", frozenset({"PATCH"})),
        (f"{WRITE_PATH}/{{id}}", frozenset({"DELETE"})),
    }
    assert _generated_routes() == expected


def test_no_generated_get_route_is_a_write():
    """Every safe-method route must be one of the read actions' paths.

    The exact set above pins the mapping; this states the property that matters
    to a cookie-authenticated app: a link (a top-level GET) can never reach a
    write. A hand-written route is the app's own to keep out of that set.
    """
    read_paths = {
        WRITE_PATH,
        f"{WRITE_PATH}/count",
        f"{WRITE_PATH}/batch-read",
        f"{WRITE_PATH}/{{id}}",
    }
    for path, methods in _generated_routes():
        if methods & SAFE_METHODS:
            assert path in read_paths, path


@pytest.mark.asyncio
async def test_the_reads_do_not_mutate():
    async with _client(_builder()) as client:
        await client.get(WRITE_PATH)
        await client.get(f"{WRITE_PATH}/count")
        await client.get(f"{WRITE_PATH}/batch-read")
        assert await _names(client) == []
