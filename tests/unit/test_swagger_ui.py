"""Swagger UI is tuned for a generated surface rather than left on its defaults.

Every resource contributes a tag and several operations, so Swagger UI's
out-of-the-box expansion makes ``/docs`` a long scroll. ``create_app`` collapses
each tag, adds the operation filter, and hides the schemas section; a caller can
override any of it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from resourcey.core.manifest import Manifest
from resourcey.http.app import (
    DEFAULT_SWAGGER_UI_PARAMETERS,
    add_to_app,
    create_app,
)
from resourcey.list.list_resource import ListResource


class Widget(BaseModel):
    id: str
    name: str


def _manifest() -> Manifest:
    return Manifest(resources=[ListResource([Widget(id="a", name="A")], path="widgets")])


@asynccontextmanager
async def _client(app: FastAPI, manifest: Manifest) -> AsyncIterator[AsyncClient]:
    async with (
        manifest,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


def test_the_navigation_defaults_are_applied() -> None:
    app = create_app(_manifest())

    assert app.swagger_ui_parameters == {
        "filter": True,
        "docExpansion": "none",
        "defaultModelsExpandDepth": -1,
        "tryItOutEnabled": True,
    }


def test_operations_open_with_their_fields_editable() -> None:
    # Without this, Swagger UI gates the request editor behind a "Try it out" click.
    app = create_app(_manifest())

    assert app.swagger_ui_parameters["tryItOutEnabled"] is True


def test_a_caller_overrides_one_key_and_keeps_the_rest() -> None:
    app = create_app(_manifest(), swagger_ui_parameters={"docExpansion": "full"})

    assert app.swagger_ui_parameters == {
        **DEFAULT_SWAGGER_UI_PARAMETERS,
        "docExpansion": "full",
    }


def test_a_caller_can_opt_out_of_the_defaults() -> None:
    app = create_app(
        _manifest(),
        swagger_ui_parameters={
            "filter": False,
            "docExpansion": "list",
            "defaultModelsExpandDepth": 2,
            "tryItOutEnabled": False,
        },
    )

    assert app.swagger_ui_parameters == {
        "filter": False,
        "docExpansion": "list",
        "defaultModelsExpandDepth": 2,
        "tryItOutEnabled": False,
    }


def test_add_to_app_leaves_a_user_apps_parameters_alone() -> None:
    # A caller who builds their own app cannot be retuned from underneath them.
    app = FastAPI(swagger_ui_parameters={"filter": False})

    add_to_app(_manifest(), app)

    assert app.swagger_ui_parameters == {"filter": False}


async def test_the_docs_page_still_serves() -> None:
    manifest = _manifest()
    app = create_app(manifest)
    async with _client(app, manifest) as client:
        response = await client.get("/docs")

    assert response.status_code == 200
    assert "swagger-ui" in response.text
