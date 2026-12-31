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

import json
from typing import Any, Literal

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


def _head_html(theme: DocsTheme, css: str | None, prefill: bool) -> str:
    route = _prefill_route_script() if prefill else ""
    return f"{_theme_script(theme)}{route}<style>{THEME_CSS}{css or ''}</style>"


def _key_schemes(app: FastAPI) -> list[str]:
    """Scheme names ``preauthorizeApiKey`` accepts: API keys and bearer/basic.

    OAuth2 is left out on purpose — it needs a redirect flow, not a value.
    """
    schemes: dict[str, Any] = app.openapi().get("components", {}).get("securitySchemes", {})
    return [
        name
        for name, scheme in schemes.items()
        if scheme.get("type") == "apiKey"
        or (scheme.get("type") == "http" and scheme.get("scheme") in {"bearer", "basic"})
    ]


def _query_auth_script(schemes: list[str]) -> str:
    """Authorize every key scheme from ``?apikey=``, then drop it from the URL.

    Authorizing is a no-op until Swagger UI has fetched the document that
    declares the schemes, so this waits for the spec rather than the instance.
    ``replaceState`` keeps the key out of the address bar and out of the
    back/forward entry, but it is still in the server's access log, which no
    client script can undo.
    """
    return f"""<script>
(function () {{
  var params = new URLSearchParams(location.search);
  var key = params.get('apikey');
  if (!key) return;
  var names = {json.dumps(schemes)};
  var loaded = function () {{
    if (typeof ui === 'undefined' || !ui.specSelectors) return false;
    var spec = ui.specSelectors.specJson();
    return !!spec && spec.size > 0;
  }};
  var apply = function () {{
    if (!loaded()) {{ setTimeout(apply, 50); return; }}
    names.forEach(function (name) {{ ui.preauthorizeApiKey(name, key); }});
    params.delete('apikey');
    var rest = params.toString();
    history.replaceState(null, '', location.pathname + (rest ? '?' + rest : '') + location.hash);
  }};
  apply();
}})();
</script>"""


def _prefill_route_script() -> str:
    """Move ``#/Tag/operation?name=value`` parameters into the search string.

    Swagger's router matches the hash against operation ids, so a query inside
    it never resolves and the operation stays collapsed. This runs in ``<head>``,
    before the bundle initialises: by the time it reads the hash it is already
    the bare path, so the deep link expands as it normally would. Doing this
    after the bundle instead would mean racing its router.
    """
    return """<script>
(function () {
  var hash = location.hash.replace(/^#/, '');
  var decoded = hash;
  try { decoded = decodeURIComponent(hash); } catch (e) {}
  var cut = decoded.indexOf('?');
  if (cut < 0) return;
  var search = location.search.replace(/^\\?/, '');
  var merged = new URLSearchParams(
    [search, decoded.slice(cut + 1)].filter(Boolean).join('&'));
  history.replaceState(
    null, '', location.pathname + '?' + merged.toString() + '#' + decoded.slice(0, cut));
})();
</script>"""


def _prefill_fill_script() -> str:
    """Fill the expanded operation's fields from the parameters in the URL.

    The rows do not exist until the document has loaded and the operation has
    expanded, so this polls rather than assuming an order.
    """
    return """<script>
(function () {
  var params = new URLSearchParams(location.search.replace(/^\\?/, ''));
  if (!params.toString()) return;

  var setValue = function (el, value) {
    var proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype
      : el.tagName === 'SELECT' ? window.HTMLSelectElement.prototype
      : window.HTMLInputElement.prototype;
    // React ignores a plain assignment; the native setter plus an input event
    // is what reaches its state.
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };

  var pending = [];
  params.forEach(function (value, name) { pending.push(name); });
  var deadline = Date.now() + 15000;
  var fill = function () {
    pending = pending.filter(function (name) {
      var row = document.querySelector('tr[data-param-name="' + name + '"]');
      var field = row && row.querySelector('input, textarea, select');
      if (!field) return true;
      setValue(field, params.get(name));
      return false;
    });
    if (pending.length && Date.now() < deadline) setTimeout(fill, 100);
  };
  setTimeout(fill, 100);
})();
</script>"""


def register_docs(
    app: FastAPI,
    *,
    docs_url: str,
    theme: DocsTheme,
    css: str | None = None,
    query_auth: bool = False,
    prefill: bool = False,
) -> None:
    """Replace FastAPI's Swagger UI page with a themed one.

    The caller must build ``app`` with ``docs_url=None`` so FastAPI does not
    register its own page first; this then owns both that route and the OAuth2
    redirect, which FastAPI only registers alongside its own docs page.
    """
    head = _head_html(theme, css, prefill)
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
        # The bundle's `const ui` is declared in its last body script, so
        # anything calling into it has to follow that.
        body = ""
        if query_auth:
            body += _query_auth_script(_key_schemes(app))
        if prefill:
            body += _prefill_fill_script()
        return HTMLResponse(
            html.replace("</head>", f"{head}</head>").replace("</body>", f"{body}</body>")
        )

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
