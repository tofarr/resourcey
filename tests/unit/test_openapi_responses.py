"""Generated routes document their success bodies, not ``any``.

The REST models are derived per resource and used at runtime for projection, so
the only way they reach OpenAPI is a route's ``response_model``. An empty schema
(``{}``) is what a client reads as ``any``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy import Integer, String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.core.manifest import Manifest
from resourcey.http.app import create_app
from resourcey.list.list_resource import ListResource
from resourcey.sql.sql_resource import SqlResource


class Base(DeclarativeBase):
    pass


class Thread(Base):
    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(50))


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(String(100))


@pytest_asyncio.fixture
async def spec() -> AsyncIterator[dict[str, Any]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    manifest = Manifest(
        resources=[
            SqlResource(Thread, session_factory=maker),
            SqlResource(Message, session_factory=maker),
        ]
    )
    yield create_app(manifest).openapi()
    await engine.dispose()


def _success_schema(operation: dict[str, Any]) -> dict[str, Any]:
    """The JSON schema of an operation's success response."""
    responses = operation["responses"]
    response = responses.get("201") or responses["200"]
    return response["content"]["application/json"]["schema"]


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def test_every_generated_success_response_has_a_schema(spec: dict[str, Any]) -> None:
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            if method == "delete":
                # A delete is 204 with no body; a schema would be a lie.
                assert "content" not in operation["responses"]["204"]
                continue
            assert _success_schema(operation), f"{method.upper()} {path} documents no body"


def test_each_action_references_its_rest_model(spec: dict[str, Any]) -> None:
    paths = spec["paths"]
    assert _success_schema(paths["/threads"]["get"]) == _ref("ThreadSearchPage")
    assert _success_schema(paths["/threads"]["post"]) == _ref("ThreadCreateResponse")
    assert _success_schema(paths["/threads/{id}"]["get"]) == _ref("ThreadReadResponse")
    assert _success_schema(paths["/threads/{id}"]["patch"]) == _ref("ThreadUpdateResponse")
    assert _success_schema(paths["/threads/count"]["get"])["type"] == "integer"
    batch_read = _success_schema(paths["/threads/batch-read"]["get"])
    assert batch_read["type"] == "array"
    assert batch_read["items"] == _ref("ThreadSearchResponse")


def test_search_documents_the_page_envelope(spec: dict[str, Any]) -> None:
    page = spec["components"]["schemas"]["ThreadSearchPage"]
    assert page["properties"]["items"]["type"] == "array"
    assert page["properties"]["items"]["items"] == _ref("ThreadSearchResponse")
    assert page["properties"]["limit"]["type"] == "integer"
    assert page["properties"]["next_cursor"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert set(page["required"]) == {"items", "limit"}


def test_batch_edit_documents_each_resource_and_kind(spec: dict[str, Any]) -> None:
    schema = _success_schema(spec["paths"]["/batch-edit"]["post"])
    assert schema["type"] == "array"
    assert {member["$ref"] for member in schema["items"]["anyOf"]} == {
        "#/components/schemas/Threads_CreateResult",
        "#/components/schemas/Threads_UpdateResult",
        "#/components/schemas/Threads_DeleteResult",
        "#/components/schemas/Messages_CreateResult",
        "#/components/schemas/Messages_UpdateResult",
        "#/components/schemas/Messages_DeleteResult",
    }
    create = spec["components"]["schemas"]["Threads_CreateResult"]
    assert create["properties"]["resource"]["const"] == "threads"
    assert create["properties"]["kind"]["const"] == "Create"
    assert create["properties"]["result"] == _ref("ThreadCreateResponse")
    delete = spec["components"]["schemas"]["Threads_DeleteResult"]
    assert delete["properties"]["result"]["type"] == "null"


def test_a_read_only_resource_documents_its_own_page() -> None:
    class Widget(BaseModel):
        id: str
        name: str

    app = create_app(Manifest(resources=[ListResource([Widget(id="a", name="A")], path="widgets")]))
    spec = app.openapi()

    page = _success_schema(spec["paths"]["/widgets"]["get"])
    assert page == _ref("WidgetSearchPage")
    assert spec["components"]["schemas"]["WidgetSearchPage"]["properties"]["items"][
        "items"
    ] == _ref("WidgetSearchResponse")
