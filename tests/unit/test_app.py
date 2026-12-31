"""End-to-end tests for the HTTP transport (issue #87).

``core`` deliberately excludes HTTP concerns, so this test drives the real
:func:`~resourcey.http.app.create_app` /
:func:`~resourcey.http.app.add_to_app` free functions — which wire a manifest
of DTO-derived resources onto FastAPI: per-action routes with the derived REST
models, the error envelope, and optional CORS. The manifest is
:func:`create_app`'s lifespan.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from fastapi import APIRouter, Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field
from sqlalchemy import Integer, String
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.core.dto import DtoField
from resourcey.core.errors import InvalidInputError, UnsupportedFilterError
from resourcey.core.manifest import Manifest
from resourcey.core.resource import Resource
from resourcey.core.service import Action, NotFoundError, ServiceError, Update
from resourcey.http.app import DEFAULT_APP_TITLE, DEFAULT_APP_VERSION, add_to_app, create_app
from resourcey.http.dependency_builder import (
    DependencyBuilder,
    OpenDependencyBuilder,
    request_ctx,
)
from resourcey.http.routes import register_error_handlers, register_routes
from resourcey.sql.sql_resource import SqlResource


class AppBase(DeclarativeBase):
    pass


class Thread(AppBase):
    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(100))


class Message(AppBase):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(String(200))


class StoredKey(AppBase):
    """A one-time-reveal model: ``secret`` is in the create response and nowhere else."""

    __tablename__ = "stored_keys"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(50))
    secret: Mapped[str] = mapped_column(
        String(50),
        info={
            "dto_field": DtoField(
                in_read_response=False,
                in_update_response=False,
                in_search_response=False,
                in_update_request=False,
            )
        },
    )


class Hidden(AppBase):
    __tablename__ = "hidden"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    value: Mapped[str] = mapped_column(String(50))


class HiddenResource(SqlResource[Any, Any]):
    """A resource the outside world never sees (``get_exposed_resource() is None``)."""

    def get_exposed_resource(self) -> None:
        return None


def _dummy_maker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(create_async_engine("sqlite+aiosqlite:///:memory:"))


async def _make_client(manifest: Manifest, app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    messages = SqlResource(Message, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads, messages])
    async for c in _make_client(manifest, create_app(manifest)):
        yield c
    await engine.dispose()


async def test_create_read_update_delete_over_http(client: AsyncClient):
    created = await client.post("/threads", json={"title": "hello"})
    assert created.status_code == 201
    body = created.json()
    assert body["title"] == "hello"
    thread_id = body["id"]

    fetched = await client.get(f"/threads/{thread_id}")
    assert fetched.status_code == 200
    assert fetched.json()["title"] == "hello"

    updated = await client.patch(f"/threads/{thread_id}", json={"title": "bye"})
    assert updated.status_code == 200
    assert updated.json()["title"] == "bye"

    deleted = await client.delete(f"/threads/{thread_id}")
    assert deleted.status_code == 204

    missing = await client.get(f"/threads/{thread_id}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


async def test_search_and_count_over_http(client: AsyncClient):
    await client.post("/threads", json={"title": "a"})
    await client.post("/threads", json={"title": "b"})

    counted = await client.get("/threads/count")
    assert counted.status_code == 200
    assert counted.json() == 2

    page = await client.get("/threads")
    assert page.status_code == 200
    titles = {item["title"] for item in page.json()["items"]}
    assert titles == {"a", "b"}


async def test_batch_read_and_cross_resource_edit_over_http(client: AsyncClient):
    created = (await client.post("/threads", json={"title": "t"})).json()

    read = await client.get("/threads/batch-read", params={"id": [created["id"], 999]})
    assert read.status_code == 200
    assert read.json() == [{"id": created["id"], "title": "t"}, None]

    edited = await client.post(
        "/batch-edit",
        json=[
            {
                "resource": "threads",
                "kind": "Update",
                "item": {"id": created["id"], "title": "edited"},
            },
            {"resource": "threads", "kind": "Update", "item": {"id": 999, "title": "nope"}},
            {"resource": "threads", "kind": "Create", "item": {"title": "created"}},
            {"resource": "threads", "kind": "Delete", "id": created["id"]},
        ],
    )
    assert edited.status_code == 200
    body = [item["result"] for item in edited.json()]
    assert body[0] == {"id": created["id"], "title": "edited"}
    assert body[1] is None
    assert body[2]["title"] == "created"
    assert body[3] is None


async def test_apply_edits_honours_a_condition(client: AsyncClient):
    """A batch item's optional ``condition`` gates the write; a miss is ``None``."""
    created = (await client.post("/threads", json={"title": "t"})).json()
    holds = {
        "kind": "AttrFilter",
        "attribute": "title",
        "filter": {"kind": "EqFilter", "value": "t"},
    }
    fails = {
        "kind": "AttrFilter",
        "attribute": "title",
        "filter": {"kind": "EqFilter", "value": "x"},
    }

    edited = await client.post(
        "/batch-edit",
        json=[
            # Condition holds -> applies.
            {
                "resource": "threads",
                "kind": "Update",
                "item": {"id": created["id"], "title": "edited"},
                "condition": holds,
            },
            # Condition fails -> None, row untouched.
            {
                "resource": "threads",
                "kind": "Update",
                "item": {"id": created["id"], "title": "hacked"},
                "condition": fails,
            },
            # Delete condition fails -> None.
            {"resource": "threads", "kind": "Delete", "id": created["id"], "condition": fails},
        ],
    )
    assert edited.status_code == 200
    body = [item["result"] for item in edited.json()]
    assert body[0] == {"id": created["id"], "title": "edited"}
    assert body[1] is None
    assert body[2] is None

    # The condition-failed update did not touch the row.
    assert (await client.get(f"/threads/{created['id']}")).json()["title"] == "edited"

    # A delete whose condition now holds removes it.
    deleted = await client.post(
        "/batch-edit",
        json=[
            {
                "resource": "threads",
                "kind": "Delete",
                "id": created["id"],
                "condition": {
                    "kind": "AttrFilter",
                    "attribute": "title",
                    "filter": {"kind": "EqFilter", "value": "edited"},
                },
            }
        ],
    )
    assert deleted.status_code == 200
    assert [item["result"] for item in deleted.json()] == [None]
    assert (await client.get(f"/threads/{created['id']}")).status_code == 404


async def test_openapi_schema_builds_with_a_condition_field(client: AsyncClient):
    """The condition field's JSON-schema override keeps OpenAPI generation working."""
    schema = (await client.get("/openapi.json")).json()
    assert schema["paths"]["/batch-edit"]["post"] is not None
    body_ref = schema["paths"]["/batch-edit"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    assert body_ref  # a concrete schema was produced


async def test_apply_edits_rejects_an_unknown_kind(client: AsyncClient):
    rejected = await client.post(
        "/batch-edit",
        json=[{"resource": "threads", "kind": "Frobnicate", "id": 1}],
    )
    assert rejected.status_code == 422

    # ``kind`` is required, so an untagged item is rejected too.
    untagged = await client.post(
        "/batch-edit", json=[{"resource": "threads", "item": {"title": "x"}}]
    )
    assert untagged.status_code == 422


def test_apply_edits_body_refuses_an_empty_union():
    """The defensive guard fires if the body builder is handed no write kinds.

    ``_batch_targets`` skips a resource with no write action, so this is
    unreachable through the transport; the guard keeps a future direct caller
    from building an empty ``kind`` union.
    """
    from resourcey.http.batch_routes import _resource_edit_body

    models = SqlResource(Thread, session_factory=_dummy_maker()).get_rest_models()
    with pytest.raises(ServiceError, match="no members"):
        _resource_edit_body(
            models.create_request,
            models.update_request,
            "id",
            int,
            allow_create=False,
            allow_update=False,
            allow_delete=False,
        )


async def test_apply_edits_rejects_update_when_update_is_not_declared():
    """A resource hiding ``update`` cannot update through the batch route.

    The ``Update`` kind is gated on ``Action.UPDATE`` (like create / delete), so
    a resource that does not declare it is not admitted through ``/batch-edit``.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    class CreateOnlyThread(SqlResource[Any, Any]):
        def get_supported_actions(self) -> frozenset[Action]:
            return frozenset({Action.CREATE, Action.READ, Action.SEARCH, Action.COUNT})

    threads = CreateOnlyThread(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads])
    async for c in _make_client(manifest, create_app(manifest)):
        created = (await c.post("/threads", json={"title": "t"})).json()
        # The update route is correctly not mounted...
        assert (await c.patch(f"/threads/{created['id']}", json={"title": "x"})).status_code == 405
        # ...and the Update kind is not admitted through /batch-edit.
        rejected = await c.post(
            "/batch-edit",
            json=[
                {
                    "resource": "threads",
                    "kind": "Update",
                    "item": {"id": created["id"], "title": "x"},
                }
            ],
        )
        assert rejected.status_code == 422
        # Create still works through /batch-edit.
        ok = await c.post(
            "/batch-edit", json=[{"resource": "threads", "kind": "Create", "item": {"title": "u"}}]
        )
        assert ok.status_code == 200
    await engine.dispose()


async def test_apply_edits_rejects_update_at_the_service_level():
    """The backend's own guard refuses an ``Update`` when the resource hides it."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    class CreateOnlyThread(SqlResource[Any, Any]):
        def get_supported_actions(self) -> frozenset[Action]:
            return frozenset({Action.CREATE, Action.READ})

    threads = CreateOnlyThread(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)

    async with threads, await threads.get_service() as service:
        dto = threads.get_dto_type().model_validate({"title": "t"})
        with pytest.raises(InvalidInputError, match="update is not supported"):
            await service.apply_edits([Update(item=dto)])
    await engine.dispose()


async def test_apply_edits_narrows_to_declared_actions():
    """A resource that exposes no create / delete cannot reach them via batch-edit."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    class UpdateOnlyThread(SqlResource[Any, Any]):
        def get_supported_actions(self) -> frozenset[Action]:
            return frozenset(
                {
                    Action.READ,
                    Action.UPDATE,
                    Action.SEARCH,
                    Action.COUNT,
                    Action.BATCH_READ,
                }
            )

    threads = UpdateOnlyThread(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(AppBase.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads])
    async for c in _make_client(manifest, create_app(manifest)):
        # The create / delete routes are correctly not mounted...
        assert (await c.post("/threads", json={"title": "t"})).status_code == 405
        # ...and neither kind is accepted through /batch-edit.
        assert (
            await c.post(
                "/batch-edit",
                json=[{"resource": "threads", "kind": "Create", "item": {"title": "x"}}],
            )
        ).status_code == 422
        assert (
            await c.post("/batch-edit", json=[{"resource": "threads", "kind": "Delete", "id": 1}])
        ).status_code == 422
        # An update of a missing id is a no-op (never a write), so nothing was
        # created and nothing exists.
        assert [
            item["result"]
            for item in (
                await c.post(
                    "/batch-edit",
                    json=[
                        {
                            "resource": "threads",
                            "kind": "Update",
                            "item": {"id": 1, "title": "u"},
                        }
                    ],
                )
            ).json()
        ] == [None]
        assert (await c.get("/threads/count")).json() == 0
    await engine.dispose()


async def test_second_resource_serves_its_own_derived_models(client: AsyncClient):
    thread = (await client.post("/threads", json={"title": "t"})).json()
    message = await client.post("/messages", json={"thread_id": thread["id"], "body": "hi"})
    assert message.status_code == 201
    assert message.json() == {
        "id": message.json()["id"],
        "thread_id": thread["id"],
        "body": "hi",
    }

    assert (await client.get("/messages")).status_code == 200


async def test_read_response_uses_the_read_model_projections(client: AsyncClient):
    created = (await client.post("/threads", json={"title": "x"})).json()
    read = (await client.get(f"/threads/{created['id']}")).json()
    assert set(read) == {"id", "title"}


async def test_create_response_carries_a_one_time_reveal_field():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    keys = SqlResource(StoredKey, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(keys.metadata.create_all)

    manifest: Manifest = Manifest(resources=[keys])
    async for client in _make_client(manifest, create_app(manifest)):
        created = await client.post("/stored-keys", json={"name": "k", "secret": "s3cr3t"})
        assert created.status_code == 201
        # The create response reveals the secret...
        assert created.json() == {"id": created.json()["id"], "name": "k", "secret": "s3cr3t"}
        # ...but read/search never do (the field is not in those read models).
        read = await client.get(f"/stored-keys/{created.json()['id']}")
        assert read.json() == {"id": created.json()["id"], "name": "k"}
        page = await client.get("/stored-keys")
        assert page.json()["items"] == [{"id": created.json()["id"], "name": "k"}]
    await engine.dispose()


async def test_hidden_resource_mounts_no_routes():
    hidden = HiddenResource(Hidden, session_factory=_dummy_maker())
    manifest: Manifest = Manifest(resources=[hidden])
    async for client in _make_client(manifest, create_app(manifest)):
        assert (await client.get("/hiddens")).status_code == 404
        assert (await client.post("/hiddens", json={"value": "v"})).status_code == 404


class Country(AppBase):
    __tablename__ = "countries"

    code: Mapped[str] = mapped_column(String(2), primary_key=True)
    name: Mapped[str] = mapped_column(String(50))


@pytest_asyncio.fixture
async def code_client() -> AsyncIterator[AsyncClient]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    countries = SqlResource(Country, session_factory=maker, path="/countries")
    async with engine.begin() as conn:
        await conn.run_sync(countries.metadata.create_all)

    manifest: Manifest = Manifest(resources=[countries])
    async for c in _make_client(manifest, create_app(manifest)):
        yield c
    await engine.dispose()


async def test_custom_identifier_over_http(code_client: AsyncClient):
    # The identifier is client-supplied (not a create-request field, no autoincrement).
    created = await code_client.post("/countries", json={"code": "US", "name": "United States"})
    assert created.status_code == 201
    assert created.json() == {"code": "US", "name": "United States"}

    fetched = await code_client.get("/countries/US")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "United States"

    updated = await code_client.patch("/countries/US", json={"name": "USA"})
    assert updated.status_code == 200
    assert updated.json() == {"code": "US", "name": "USA"}

    assert (await code_client.delete("/countries/US")).status_code == 204
    assert (await code_client.get("/countries/US")).status_code == 404


class Article(AppBase):
    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(100))
    summary: Mapped[str | None] = mapped_column(String(200), nullable=True)


@pytest_asyncio.fixture
async def article_client() -> AsyncIterator[AsyncClient]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    articles = SqlResource(Article, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(articles.metadata.create_all)

    manifest: Manifest = Manifest(resources=[articles])
    async for c in _make_client(manifest, create_app(manifest)):
        yield c
    await engine.dispose()


async def test_patch_omission_preserves_and_explicit_null_clears(article_client: AsyncClient):
    created = (await article_client.post("/articles", json={"title": "t", "summary": "s"})).json()
    assert created["summary"] == "s"

    # Omitting summary leaves the stored value alone...
    preserved = await article_client.patch(f"/articles/{created['id']}", json={"title": "t2"})
    assert preserved.status_code == 200
    assert preserved.json()["summary"] == "s"

    # ...while an explicit null clears it.
    cleared = await article_client.patch(f"/articles/{created['id']}", json={"summary": None})
    assert cleared.status_code == 200
    assert cleared.json()["summary"] is None


async def test_add_to_app_mounts_prefix_without_wiring_lifespan():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads])
    app = FastAPI()
    add_to_app(manifest, app, prefix="/api/v1")
    # add_to_app must not install the manifest as the app's lifespan: running the
    # app's lifespan leaves the manifest un-entered.
    async with app.router.lifespan_context(app):
        assert not manifest.entered

    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post("/api/v1/threads", json={"title": "t"})).status_code == 201
        assert (await client.get("/threads")).status_code == 404
    await engine.dispose()


def _route_pairs(app_or_router: Any) -> set[tuple[str, str]]:
    return {
        (getattr(route, "path", ""), next(iter(getattr(route, "methods", set()))))
        for route in app_or_router.routes
        if getattr(route, "methods", None)
    }


async def test_register_routes_registers_every_action_and_tags_the_router():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)

    app = FastAPI()
    router = register_routes(app, threads)
    paths = _route_pairs(router)
    assert ("/threads", "POST") in paths
    assert ("/threads", "GET") in paths
    assert ("/threads/count", "GET") in paths
    assert ("/threads/batch-read", "GET") in paths
    # No per-resource batch write: the app-level ``/batch-edit`` is the only one.
    assert ("/threads/batch-edit", "POST") not in paths
    assert ("/threads/{id}", "GET") in paths
    assert ("/threads/{id}", "PATCH") in paths
    assert ("/threads/{id}", "DELETE") in paths
    # The tag is the resource path humanized, so a model-first resource groups
    # by resource rather than by the framework class that happens to implement
    # it.
    assert router.tags == ["Threads"]

    await engine.dispose()


async def test_register_routes_explicit_prefix_and_tags():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)

    app = FastAPI()
    router = register_routes(app, threads, prefix="/x", tags=["custom"])
    assert router.tags == ["custom"]
    await engine.dispose()


async def test_register_routes_accepts_an_api_router():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    target = APIRouter()
    register_routes(target, threads)
    app = FastAPI()
    app.include_router(target)
    register_error_handlers(app)

    manifest: Manifest = Manifest(resources=[threads])
    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post("/threads", json={"title": "t"})).status_code == 201
    await engine.dispose()


async def test_register_routes_hidden_resource_returns_an_empty_router():
    hidden = HiddenResource(Hidden, session_factory=_dummy_maker())
    app = FastAPI()
    router = register_routes(app, hidden)
    assert router.routes == []
    assert router.tags == ["HiddenResource"]


async def test_generated_routes_group_by_resource_not_framework_class():
    """Two bare ``SqlResource`` instances land in distinct OpenAPI groups.

    The regression this guards: tagging by ``type(exposed).__name__`` put every
    model-first resource in the one ``"SqlResource"`` bucket.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    messages = SqlResource(Message, session_factory=maker)

    app = FastAPI()
    register_routes(app, threads)
    register_routes(app, messages)

    spec = app.openapi()
    tags_by_path = {
        path: {tag for op in ops.values() for tag in op.get("tags", [])}
        for path, ops in spec["paths"].items()
    }
    assert tags_by_path["/threads"] == {"Threads"}
    assert tags_by_path["/messages"] == {"Messages"}
    await engine.dispose()


async def test_create_app_tags_override_applies_to_every_resource():
    """``create_app(tags=...)`` overrides the per-resource default on every route."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    messages = SqlResource(Message, session_factory=maker)

    manifest: Manifest = Manifest(resources=[threads, messages])
    app = create_app(manifest, tags=["everything"])

    spec = app.openapi()
    tags = {tag for ops in spec["paths"].values() for op in ops.values() for tag in op["tags"]}
    assert tags == {"everything"}
    await engine.dispose()


def test_create_app_names_and_describes_the_app_in_openapi():
    """The ``info`` block comes from ``create_app``, not FastAPI's own default."""
    threads = SqlResource(Thread, session_factory=_dummy_maker())
    app = create_app(
        Manifest(resources=[threads]),
        title="Example Board",
        description="A board for tests.",
        version="2.0.0",
    )

    info = app.openapi()["info"]
    assert info["title"] == "Example Board"
    assert info["description"] == "A board for tests."
    assert info["version"] == "2.0.0"


def test_create_app_defaults_the_openapi_title_to_the_framework():
    """An app that sets no metadata is not left labelled ``FastAPI``."""
    threads = SqlResource(Thread, session_factory=_dummy_maker())
    info = create_app(Manifest(resources=[threads])).openapi()["info"]
    assert info["title"] == DEFAULT_APP_TITLE
    assert info["version"] == DEFAULT_APP_VERSION
    assert not info.get("description")


async def test_register_routes_narrows_to_supported_actions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    class ReadOnlyThread(SqlResource[Any, Any]):
        def get_supported_actions(self) -> frozenset[Action]:
            return frozenset({Action.READ, Action.SEARCH, Action.COUNT})

    resource = ReadOnlyThread(Thread, session_factory=maker)
    app = FastAPI()
    router = register_routes(app, resource)
    paths = _route_pairs(router)
    assert ("/threads/{id}", "GET") in paths
    assert ("/threads", "GET") in paths
    assert ("/threads/count", "GET") in paths
    assert ("/threads/{id}", "PATCH") not in paths
    assert ("/threads", "POST") not in paths
    await engine.dispose()


async def test_every_operation_has_a_summary_and_description():
    """Each generated operation is labelled — not the ``handler`` fallback."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)

    manifest: Manifest = Manifest(resources=[threads])
    app = create_app(manifest)
    spec = app.openapi()
    # The app-level batch route spans every resource, so it has no single
    # resource to name; the per-resource operations are what this pins.
    operations = [
        op
        for path, methods in spec["paths"].items()
        if path != "/batch-edit"
        for op in methods.values()
    ]

    assert operations  # sanity: the resource mounted its routes
    for operation in operations:
        summary = operation["summary"]
        description = operation.get("description")
        assert summary and summary != "Handler"
        assert description
        # The summary names the action and the resource, so operations on one
        # resource are distinguishable in the docs.
        assert "Thread" in summary
    await engine.dispose()


async def test_read_only_operations_describe_only_the_read_subset():
    """A narrowed resource documents exactly the routes it mounts."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    class ReadOnlyThread(SqlResource[Any, Any]):
        def get_supported_actions(self) -> frozenset[Action]:
            return frozenset({Action.READ, Action.SEARCH, Action.COUNT})

    resource = ReadOnlyThread(Thread, session_factory=maker)
    app = create_app(Manifest(resources=[resource]))
    spec = app.openapi()

    summaries = {op["summary"] for methods in spec["paths"].values() for op in methods.values()}
    assert summaries == {"Search Thread", "Count Thread", "Read Thread"}
    await engine.dispose()


async def test_operation_summary_strips_a_dto_name_suffix():
    """A DTO-first resource (``WidgetDTO``) reads as ``Widget`` in the docs."""
    from resourcey.list.list_resource import ListResource

    class WidgetDTO(BaseModel):
        id: str
        name: str

    resource = ListResource([WidgetDTO(id="a", name="A")], path="widgets")
    app = create_app(Manifest(resources=[resource]))
    spec = app.openapi()

    summaries = {op["summary"] for methods in spec["paths"].values() for op in methods.values()}
    assert summaries == {"Search Widget", "Count Widget", "Read Widget", "Batch read Widget"}


async def test_route_escape_hatch_preserves_a_developer_route():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads])
    app = FastAPI()
    custom = APIRouter()

    @custom.get("/threads")
    async def custom_search() -> dict[str, bool]:
        return {"custom": True}

    app.include_router(custom)
    add_to_app(manifest, app)

    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.get("/threads")
        assert response.json() == {"custom": True}
    await engine.dispose()


async def test_search_ignores_unknown_query_params():
    """There is no sort / filter surface yet (#79), so extra params are ignored."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    manifest: Manifest = Manifest(resources=[threads])
    async for client in _make_client(manifest, create_app(manifest)):
        await client.post("/threads", json={"title": "a"})
        page = await client.get("/threads", params={"limit": 1, "bogus": "x"})
        assert page.status_code == 200
        assert len(page.json()["items"]) == 1
    await engine.dispose()


# ---------------------------------------------------------------------------
# Error envelope
# ---------------------------------------------------------------------------


def _error_app() -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/not-found")
    async def _not_found() -> None:
        raise NotFoundError(42)

    @app.get("/service-error")
    async def _service_error() -> None:
        raise ServiceError("boom")

    @app.get("/conflict")
    async def _conflict() -> None:
        raise IntegrityError("stmt", {}, Exception("duplicate"))

    @app.get("/unsupported-filter")
    async def _unsupported_filter() -> None:
        raise UnsupportedFilterError("Attribute 'secret' is not a queryable field; known: id, name")

    @app.get("/validate")
    async def _validate(count: int) -> dict[str, int]:
        return {"count": count}

    return app


@pytest_asyncio.fixture
async def error_client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=_error_app()), base_url="http://test"
    ) as client:
        yield client


async def test_not_found_error_envelope(error_client: AsyncClient):
    response = await error_client.get("/not-found")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_service_error_envelope(error_client: AsyncClient, caplog):
    with caplog.at_level(logging.ERROR):
        response = await error_client.get("/service-error")
    assert response.status_code == 500
    assert response.json()["error"] == {
        "code": "internal_error",
        "message": "Internal server error.",
    }
    # The detail is for the operator's log, not the client.
    assert "boom" in caplog.text
    assert "boom" not in response.text


async def test_integrity_error_envelope(error_client: AsyncClient, caplog):
    with caplog.at_level(logging.WARNING):
        response = await error_client.get("/conflict")
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "conflict",
        "message": "The request conflicts with existing data.",
    }
    # Driver text (constraint / table / column names) stays in the log.
    assert "duplicate" in caplog.text
    assert "duplicate" not in response.text


async def test_unsupported_filter_envelope(error_client: AsyncClient, caplog):
    with caplog.at_level(logging.INFO):
        response = await error_client.get("/unsupported-filter")
    assert response.status_code == 501
    assert response.json()["error"] == {
        "code": "unsupported_filter",
        "message": "This filter is not supported by this resource.",
    }
    # The queryable-field list is schema detail; keep it out of the response.
    assert "secret" in caplog.text
    assert "secret" not in response.text


async def test_pydantic_validation_keeps_422(error_client: AsyncClient):
    response = await error_client.get("/validate", params={"count": "not-an-int"})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------


def _cors_middleware_present(app: FastAPI) -> bool:
    names = {getattr(m.cls, "__name__", "") for m in app.user_middleware}
    return "CORSMiddleware" in names


def test_create_app_adds_cors_when_origins_configured():
    app = create_app(Manifest(resources=[]), cors_origins=["https://example.com"])
    assert _cors_middleware_present(app)


def test_create_app_no_cors_by_default():
    app = create_app(Manifest(resources=[]))
    assert not _cors_middleware_present(app)


def test_create_app_wildcard_origin_disables_credentials():
    app = create_app(Manifest(resources=[]), cors_origins=["*"])
    middleware = next(
        m for m in app.user_middleware if getattr(m.cls, "__name__", "") == "CORSMiddleware"
    )
    assert middleware.kwargs["allow_origins"] == ["*"]
    assert middleware.kwargs["allow_credentials"] is False


async def test_create_app_cors_preflight_allows_origin():
    app = create_app(Manifest(resources=[]), cors_origins=["https://example.com"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.options(
            "/threads",
            headers={"Origin": "https://example.com", "Access-Control-Request-Method": "GET"},
        )
        assert response.headers["access-control-allow-origin"] == "https://example.com"


# ---------------------------------------------------------------------------
# The dependency-builder seam (issue #86)
# ---------------------------------------------------------------------------


class WrappedService:
    """A trivial service decorator: delegates everything to the wrapped service."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class RecordingBuilder(DependencyBuilder):
    """Records the resources it is asked about and wraps the service it yields."""

    seen: list[Any] = Field(default_factory=list)

    def get_service_dependency(self, resource: Resource[Any, Any]) -> Any:
        self.seen.append(resource)
        inner_dependency = OpenDependencyBuilder().get_service_dependency(resource)

        async def dependency(request: Request) -> Any:
            async for service in inner_dependency(request):
                yield WrappedService(service)

        return dependency


async def test_decorating_builder_is_consulted_once_at_registration_with_the_exposed_resource():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    builder = RecordingBuilder()
    manifest: Manifest = Manifest(resources=[threads])
    app = create_app(manifest, dependency_builder=builder)
    # Consulted once at registration, before any request.
    assert builder.seen == [threads]

    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post("/threads", json={"title": "t"})
        assert created.status_code == 201
        # The wrapped service is what the handler used: the write landed.
        assert (await client.get("/threads/count")).json() == 1
    # Still exactly one consultation (registration); the returned callable runs
    # per request without re-consulting the builder.
    assert builder.seen == [threads]
    await engine.dispose()


async def test_builder_dependency_may_declare_arbitrary_fastapi_parameters():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    threads = SqlResource(Thread, session_factory=maker)
    async with engine.begin() as conn:
        await conn.run_sync(threads.metadata.create_all)

    calls: list[str] = []

    async def auth() -> str:
        calls.append("auth")
        return "principal"

    class AuthComposingBuilder(DependencyBuilder):
        def get_service_dependency(self, resource: Resource[Any, Any]) -> Any:
            inner = OpenDependencyBuilder().get_service_dependency(resource)

            async def dependency(request: Request, principal: str = Depends(auth)) -> Any:
                assert principal == "principal"
                async for service in inner(request):  # type: ignore[attr-defined]
                    yield service

            return dependency

    manifest: Manifest = Manifest(resources=[threads])
    app = create_app(manifest, dependency_builder=AuthComposingBuilder())

    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.post("/threads", json={"title": "t"})).status_code == 201
    # The auth dependency ran (FastAPI wired it from the builder's signature).
    assert calls == ["auth"]
    await engine.dispose()


def test_builder_that_raises_fails_at_registration():
    class ExplodingBuilder(DependencyBuilder):
        def get_service_dependency(self, resource: Resource[Any, Any]) -> Any:
            raise RuntimeError("misconfigured")

    threads = SqlResource(Thread, session_factory=_dummy_maker())
    with pytest.raises(RuntimeError, match="misconfigured"):
        register_routes(FastAPI(), threads, dependency_builder=ExplodingBuilder())


def test_builder_returning_a_non_callable_fails_at_registration():
    class BadBuilder(DependencyBuilder):
        def get_service_dependency(self, resource: Resource[Any, Any]) -> Any:
            return None

    threads = SqlResource(Thread, session_factory=_dummy_maker())
    with pytest.raises(TypeError, match="non-callable"):
        register_routes(FastAPI(), threads, dependency_builder=BadBuilder())


def test_builder_cannot_change_the_route_set():
    threads = SqlResource(Thread, session_factory=_dummy_maker())
    plain = FastAPI()
    register_routes(plain, threads)
    wrapped = FastAPI()
    register_routes(wrapped, threads, dependency_builder=RecordingBuilder())
    assert _route_pairs(plain) == _route_pairs(wrapped)

    # A hidden resource still mounts no routes, whatever the builder.
    hidden = HiddenResource(Hidden, session_factory=_dummy_maker())
    router = register_routes(FastAPI(), hidden, dependency_builder=RecordingBuilder())
    assert router.routes == []


class ExposingResource(SqlResource[Any, Any]):
    """Exposes another resource (a projection): the inner drives the routes."""

    def __init__(self, *, model: Any, session_factory: Any, exposed_resource: Any) -> None:
        super().__init__(model, session_factory=session_factory)
        self._exposed = exposed_resource

    def get_exposed_resource(self) -> Any:
        return self._exposed


def test_builder_sees_the_exposed_resource_for_a_projection():
    inner = SqlResource(Thread, session_factory=_dummy_maker())
    outer = ExposingResource(model=Message, session_factory=_dummy_maker(), exposed_resource=inner)

    builder = RecordingBuilder()
    register_routes(FastAPI(), outer, dependency_builder=builder)
    # The builder is resolved on the exposed resource, not the outer wrapper.
    assert builder.seen == [inner]


def test_request_ctx_shares_one_mapping_per_request():
    class FakeRequest:
        def __init__(self) -> None:
            self.state = type("State", (), {})()

    request = FakeRequest()
    first = request_ctx(request)  # type: ignore[arg-type]
    second = request_ctx(request)  # type: ignore[arg-type]
    assert first is second
