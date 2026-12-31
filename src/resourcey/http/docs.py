"""Serve the Swagger UI page so it can be themed.

Swagger UI 5 carries a finished dark palette keyed off ``html.dark-mode``, but
the only code that ever sets that class ships in
``swagger-ui-standalone-preset.js``, which FastAPI does not load — under
FastAPI's default assets the palette is dead weight. Owning the route is also
the only way to add styles at all: Swagger UI's ``customCss`` hook must be a
function, and a function cannot travel through ``swagger_ui_parameters``, which
is serialised into the page.
"""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, Request
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from starlette.responses import HTMLResponse

DocsTheme = Literal["light", "dark", "auto"]
DOCS_THEMES: tuple[str, ...] = ("light", "dark", "auto")

_ADD_DARK_CLASS = "document.documentElement.classList.add('dark-mode')"

# Swagger UI sets its chrome between 11px and 24px with a 36px title. Taking
# roughly a fifth off each keeps the hierarchy while making a long generated
# surface read as one dense page instead of a document.
THEME_CSS = """\
.swagger-ui .info .title{font-size:28px}
.swagger-ui .info .title small{font-size:9px}
.swagger-ui .opblock-tag{font-size:19px}
.swagger-ui .opblock-tag small{font-size:13px}
.swagger-ui .opblock .opblock-summary-method{font-size:12px}
.swagger-ui .opblock .opblock-summary-operation-id,
.swagger-ui .opblock .opblock-summary-path,
.swagger-ui .opblock .opblock-summary-path__deprecated{font-size:13px}
.swagger-ui .opblock .opblock-section-header h4{font-size:13px}
.swagger-ui .opblock .opblock-section-header>label{font-size:11px}
.swagger-ui .model-title{font-size:14px}
.swagger-ui .btn{font-size:12px}
.swagger-ui .tab li{font-size:11px}
.swagger-ui .response-col_status{font-size:13px}
.swagger-ui table thead tr td,
.swagger-ui table thead tr th{font-size:11px}
.swagger-ui .info li,
.swagger-ui .info p,
.swagger-ui .info pre,
.swagger-ui .info .markdown p{font-size:13px}
"""


def _theme_script(theme: DocsTheme) -> str:
    if theme == "light":
        return ""
    if theme == "dark":
        return f"<script>{_ADD_DARK_CLASS}</script>"
    return (
        "<script>if(window.matchMedia('(prefers-color-scheme: dark)').matches)"
        f"{{{_ADD_DARK_CLASS}}}</script>"
    )


def _head_html(theme: DocsTheme, css: str | None) -> str:
    return f"{_theme_script(theme)}<style>{THEME_CSS}{css or ''}</style>"


def register_docs(app: FastAPI, *, docs_url: str, theme: DocsTheme, css: str | None = None) -> None:
    """Replace FastAPI's Swagger UI page with a themed one.

    The caller must build ``app`` with ``docs_url=None`` so FastAPI does not
    register its own page first; this then owns both that route and the OAuth2
    redirect, which FastAPI only registers alongside its own docs page.
    """
    head = _head_html(theme, css)
    oauth2_redirect_url = app.swagger_ui_oauth2_redirect_url

    async def docs_page(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        html = bytes(
            get_swagger_ui_html(
                openapi_url=root_path + (app.openapi_url or ""),
                title=f"{app.title} - Swagger UI",
                oauth2_redirect_url=(
                    root_path + oauth2_redirect_url if oauth2_redirect_url else None
                ),
                init_oauth=app.swagger_ui_init_oauth,
                swagger_ui_parameters=app.swagger_ui_parameters,
            ).body
        ).decode()
        return HTMLResponse(html.replace("</head>", f"{head}</head>"))

    app.add_api_route(docs_url, docs_page, include_in_schema=False, name="swagger_ui_html")

    if oauth2_redirect_url:

        async def oauth2_redirect(request: Request) -> HTMLResponse:
            return get_swagger_ui_oauth2_redirect_html()

        app.add_api_route(
            oauth2_redirect_url,
            oauth2_redirect,
            include_in_schema=False,
            name="swagger_ui_redirect",
        )
