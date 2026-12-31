"""The docs page can use Swagger UI's own dark palette and a denser type scale.

FastAPI's page cannot: the palette is keyed off ``html.dark-mode``, which only
``swagger-ui-standalone-preset.js`` ever sets, and that file is not among the
assets FastAPI loads. So asking for a theme hands ``/docs`` to
:mod:`resourcey.http.docs`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from resourcey.core.manifest import Manifest
from resourcey.http.app import create_app
from resourcey.http.docs import THEME_CSS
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


async def _docs(**kwargs: object) -> str:
    manifest = _manifest()
    app = create_app(manifest, **kwargs)  # type: ignore[arg-type]
    async with _client(app, manifest) as client:
        response = await client.get("/docs")

    assert response.status_code == 200
    return response.text


async def test_the_page_follows_the_operating_system_by_default() -> None:
    html = await _docs()

    assert "prefers-color-scheme: dark" in html
    assert "classList.add('dark-mode')" in html


async def test_passing_none_leaves_fastapi_s_own_page_alone() -> None:
    html = await _docs(swagger_docs_theme=None)

    assert "dark-mode" not in html
    assert ".swagger-ui .info .title" not in html


async def test_a_dark_theme_forces_the_palette_on() -> None:
    html = await _docs(swagger_docs_theme="dark")

    assert "classList.add('dark-mode')" in html
    assert "prefers-color-scheme" not in html
    assert THEME_CSS.splitlines()[0] in html


async def test_an_auto_theme_follows_the_operating_system() -> None:
    html = await _docs(swagger_docs_theme="auto")

    assert "prefers-color-scheme: dark" in html
    assert "classList.add('dark-mode')" in html


async def test_a_light_theme_keeps_the_light_palette() -> None:
    html = await _docs(swagger_docs_theme="light")

    assert "dark-mode" not in html
    assert THEME_CSS.splitlines()[0] in html


async def test_the_type_scale_is_smaller_than_swagger_ui_s_own() -> None:
    # Swagger UI ships a 36px title; the theme takes it to 28px.
    html = await _docs(swagger_docs_theme="light")

    assert ".swagger-ui .info .title{font-size:28px}" in html


async def test_custom_css_is_appended_after_the_theme() -> None:
    html = await _docs(swagger_docs_theme="light", swagger_css=".swagger-ui .btn{border:0}")

    assert ".swagger-ui .btn{border:0}" in html
    assert html.index(THEME_CSS.splitlines()[0]) < html.index(".swagger-ui .btn{border:0}")


async def test_custom_css_alone_still_hands_over_the_page() -> None:
    html = await _docs(swagger_css=".swagger-ui .btn{border:0}")

    assert ".swagger-ui .btn{border:0}" in html


async def test_an_unknown_theme_is_rejected() -> None:
    with pytest.raises(ValueError, match="swagger_docs_theme"):
        create_app(_manifest(), swagger_docs_theme="solarized")  # type: ignore[arg-type]


async def test_the_swagger_parameters_survive_the_takeover() -> None:
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_theme="dark")
    async with _client(app, manifest) as client:
        html = (await client.get("/docs")).text

    assert '"docExpansion": "none"' in html
    assert '"tryItOutEnabled": true' in html


async def test_the_oauth2_redirect_route_still_exists() -> None:
    # FastAPI only registers this alongside its own docs page, so replacing that
    # page would otherwise take OAuth2 logins down with it.
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_theme="dark")
    async with _client(app, manifest) as client:
        response = await client.get("/docs/oauth2-redirect")

    assert response.status_code == 200
    assert "OAuth2 Redirect" in response.text


async def test_docs_url_still_reports_the_page() -> None:
    app = create_app(_manifest(), swagger_docs_theme="dark")

    assert app.docs_url == "/docs"


async def test_the_openapi_document_is_unaffected() -> None:
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_theme="dark")
    async with _client(app, manifest) as client:
        response = await client.get("/openapi.json")

    assert response.status_code == 200
    assert response.json()["info"]["title"]


def _with_schemes(app: FastAPI, schemes: dict[str, dict[str, str]]) -> FastAPI:
    # Generate first: FastAPI discards a schema that was assigned before its
    # route version was recorded, so the document is mutated after generation.
    spec = app.openapi()
    spec.setdefault("components", {})["securitySchemes"] = schemes
    return app


async def test_query_auth_is_off_by_default() -> None:
    html = await _docs()

    assert "apikey" not in html


async def test_query_auth_authorizes_every_key_scheme() -> None:
    manifest = _manifest()
    app = _with_schemes(
        create_app(manifest, swagger_docs_query_auth=True),
        {
            "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
            "ApiKeyBearer": {"type": "http", "scheme": "bearer"},
            "Oidc": {"type": "openIdConnect", "openIdConnectUrl": "https://x"},
            "Oauth": {"type": "oauth2", "flows": {}},
            "Basic": {"type": "http", "scheme": "basic"},
        },
    )
    async with _client(app, manifest) as client:
        html = (await client.get("/docs")).text

    assert '"ApiKeyHeader"' in html
    assert '"ApiKeyBearer"' in html
    assert '"Basic"' in html
    # OAuth2 and OIDC need a redirect flow, not a value to preauthorize.
    assert '"Oauth"' not in html
    assert '"Oidc"' not in html


async def test_query_auth_strips_the_key_from_the_url() -> None:
    # The address bar and the back/forward entry lose the key even though the
    # server's access log keeps it.
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_query_auth=True)
    async with _client(app, manifest) as client:
        html = (await client.get("/docs")).text

    assert "params.delete('apikey')" in html
    assert "history.replaceState" in html


async def test_query_auth_needs_the_page_we_control() -> None:
    with pytest.raises(ValueError, match="swagger_docs_query_auth"):
        create_app(_manifest(), swagger_docs_theme=None, swagger_docs_query_auth=True)


async def test_prefill_is_off_by_default() -> None:
    assert "data-param-name" not in await _docs()


async def test_prefill_normalizes_the_url_before_the_bundle_runs() -> None:
    # Swagger's router cannot match an operation id containing '?', so the
    # rewrite has to happen in <head>: after the bundle it would be a race.
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_prefill=True)
    async with _client(app, manifest) as client:
        html = (await client.get("/docs")).text

    assert "history.replaceState" in html
    assert html.index("decodeURIComponent") < html.index("</head>")


async def test_prefill_fills_parameters_by_name() -> None:
    manifest = _manifest()
    app = create_app(manifest, swagger_docs_prefill=True)
    async with _client(app, manifest) as client:
        html = (await client.get("/docs")).text

    # The row attribute is what ties a URL parameter to a form field, and the
    # native setter is what reaches React's state rather than only the DOM.
    assert 'tr[data-param-name="' in html
    assert "getOwnPropertyDescriptor" in html
    assert html.index("data-param-name") > html.index("</head>")


async def test_prefill_needs_the_page_we_control() -> None:
    with pytest.raises(ValueError, match="swagger_docs_prefill"):
        create_app(_manifest(), swagger_docs_theme=None, swagger_docs_prefill=True)
