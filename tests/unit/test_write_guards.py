"""Cross-origin write-guard tests (issue #131 follow-up).

A session cookie is an ambient credential, so a state-changing request another
origin talks the victim's browser into sending would run with the victim's
identity. These tests drive the real :func:`~resourcey.http.app.create_app` over
an in-process ASGI transport — no mocks — with a **real** session JWE minted by
the encryption service, and they assert on what was *written*, not only on the
status code: a `403` that still created a row would not be a fix.

The negative cases carry the same weight as the attack cases: same-origin,
cookieless, API-key, and non-browser clients must keep working untouched.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.auth.auth_api_key import API_KEY_HEADER_NAME, ApiKeyAuthenticator
from resourcey.auth.auth_api_key_resource import config_api_key_resource, config_api_key_view
from resourcey.auth.auth_authorized_dependency import AuthorizedDependencyBuilder, Posture
from resourcey.auth.auth_config import ApiKeyConfig, ApiKeysConfig
from resourcey.auth.auth_cookie import CookieAuthenticator
from resourcey.auth.auth_policy import AllowAllResolver
from resourcey.auth.auth_principal import CompositeAuthenticator
from resourcey.core.manifest import Manifest
from resourcey.core.service import WRITE_ACTIONS, Action
from resourcey.encryption.encryption_config import EncryptionKeyConfig, EncryptionKeysConfig
from resourcey.encryption.encryption_service import EncryptionService
from resourcey.filestore.file_resource import FileResource
from resourcey.filestore.file_routes import register_file_routes
from resourcey.filestore.local_file_store import LocalFileStore
from resourcey.http.app import create_app
from resourcey.http.dependency_builder import (
    DependencyBuilder,
    OpenDependencyBuilder,
    WriteOriginPolicy,
)
from resourcey.http.routes import ACTION_METHODS
from resourcey.http.write_guard import SAFE_METHODS, OriginGuardMiddleware, rejects_write
from resourcey.sql.sql_resource import SqlResource
from resourcey.triggers.triggered_dependency_builder import TriggeredDependencyBuilder

# ``base_url`` supplies the ``Host`` header, so this app is served from foo.com.
HOST = "https://foo.com"
SAME_ORIGIN = "https://foo.com"
# Same-*site* but another origin: ``SameSite=Lax`` does not stop this, which is
# the whole reason the guard exists.
NEIGHBOUR_ORIGIN = "https://evil.foo.com"
CROSS_SITE_ORIGIN = "https://attacker.test"


class GuardBase(DeclarativeBase):
    pass


class Thread(GuardBase):
    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(100))


def _encryption() -> EncryptionService:
    """A real encryption service over a fixed key (no env, no dev-default warning)."""
    return EncryptionService(
        EncryptionKeysConfig(
            encryption_key=EncryptionKeyConfig(id="test", value=SecretStr("test-secret")),
        )
    )


ENCRYPTION = _encryption()


def _cookie(*, exp_in: int | None = 3600, name: str = "session") -> dict[str, str]:
    """A ``Cookie`` header carrying a real session JWE (an expired one when negative)."""
    payload: dict[str, Any] = {"sub": str(uuid.uuid4())}
    if exp_in is not None:
        payload["exp"] = int((datetime.now(UTC) + timedelta(seconds=exp_in)).timestamp())
    token = ENCRYPTION.create_jwe_token(payload)
    return {"Cookie": f"{name}={token}"}


def _builder(
    *,
    posture: Posture = Posture.OPTIONAL,
    allowed_origins: frozenset[str] = frozenset(),
    authenticator: Any = None,
) -> AuthorizedDependencyBuilder:
    return AuthorizedDependencyBuilder(
        authenticator=(
            authenticator
            if authenticator is not None
            else CookieAuthenticator(cookie_name="session", encryption_service=ENCRYPTION)
        ),
        policy_resolver=AllowAllResolver(),
        posture=posture,
        csrf_allowed_origins=allowed_origins,
    )


@asynccontextmanager
async def _app_client(
    builder: DependencyBuilder,
    maker: async_sessionmaker[AsyncSession],
    *,
    files_root: Path | None = None,
    cors_origins: list[str] | None = None,
) -> AsyncIterator[tuple[AsyncClient, Any, LocalFileStore | None]]:
    """A real app over ``threads`` (plus ``files`` when ``files_root`` is given)."""
    threads = SqlResource(Thread, session_factory=maker, path="threads")
    managers: list[Any] = []
    store: LocalFileStore | None = None
    files: FileResource | None = None
    if files_root is not None:
        store = LocalFileStore(root=files_root)
        files = FileResource(store, path="files")
        managers.append(store)
    manifest = Manifest(resources=[threads], managers=managers)
    app = create_app(manifest, dependency_builder=builder, cors_origins=cors_origins)
    if store is not None and files is not None:
        register_file_routes(app, store, resource=files, dependency_builder=builder)
    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url=HOST) as client:
            yield client, app, store


@pytest_asyncio.fixture
async def maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(GuardBase.metadata.create_all)
    yield session_maker
    await engine.dispose()


@pytest_asyncio.fixture
async def files_root(tmp_path: Path) -> AsyncIterator[Path]:
    root = tmp_path / "files"
    yield root


async def _count(client: AsyncClient) -> int:
    """How many ``threads`` rows exist, read through a safe method."""
    response = await client.get("/threads/count")
    assert response.status_code == 200
    return response.json()


def _stored_files(root: Path) -> list[Path]:
    return sorted(root.iterdir()) if root.exists() else []


# ---------------------------------------------------------------------------
# The decision table, directly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "host", "sec_fetch_site", "allowed", "rejected"),
    [
        # Neither header: a server or CLI, not a browser.
        (None, "foo.com", None, frozenset(), False),
        # ``Sec-Fetch-Site`` already says same-origin.
        (None, "foo.com", "same-origin", frozenset(), False),
        (None, "foo.com", "none", frozenset(), False),
        # The scheme is ignored, so a TLS-terminating proxy is not cross-origin.
        ("https://foo.com", "foo.com", None, frozenset(), False),
        ("http://foo.com", "foo.com", None, frozenset(), False),
        ("https://foo.com:8443", "foo.com:8443", None, frozenset(), False),
        # The explicit cross-origin opt-in.
        (CROSS_SITE_ORIGIN, "foo.com", "cross-site", frozenset({CROSS_SITE_ORIGIN}), False),
        ("null", "foo.com", None, frozenset({"null"}), False),
        # A sibling subdomain: same site, different origin.
        (NEIGHBOUR_ORIGIN, "foo.com", None, frozenset(), True),
        (NEIGHBOUR_ORIGIN, "foo.com", "same-site", frozenset(), True),
        (CROSS_SITE_ORIGIN, "foo.com", "cross-site", frozenset(), True),
        # Only ``Sec-Fetch-Site``, no ``Origin``.
        (None, "foo.com", "same-site", frozenset(), True),
        (None, "foo.com", "cross-site", frozenset(), True),
        # An opaque origin is never this app's own.
        ("null", "foo.com", None, frozenset(), True),
        # A rewritten ``Host`` or an unparsable origin must not look same-origin.
        ("https://foo.com", "internal:8080", None, frozenset(), True),
        (NEIGHBOUR_ORIGIN, None, None, frozenset(), True),
    ],
)
def test_the_decision_table(
    origin: str | None,
    host: str | None,
    sec_fetch_site: str | None,
    allowed: frozenset[str],
    rejected: bool,
) -> None:
    assert (
        rejects_write(
            origin=origin,
            host=host,
            sec_fetch_site=sec_fetch_site,
            allowed_origins=allowed,
        )
        is rejected
    )


def test_a_configured_origin_tolerates_case_and_a_trailing_slash() -> None:
    assert not rejects_write(
        origin="https://app.foo.com",
        host="foo.com",
        sec_fetch_site="cross-site",
        allowed_origins=frozenset({"https://APP.foo.com/"}),
    )


# ---------------------------------------------------------------------------
# The attack: a cross-origin unsafe request carrying the session cookie
# ---------------------------------------------------------------------------


async def test_the_reproduction_upload_is_refused_and_stores_nothing(
    maker: async_sessionmaker[AsyncSession], files_root: Path
) -> None:
    """The reproduction from the issue: a same-site sibling uploads as the victim."""
    async with _app_client(_builder(), maker, files_root=files_root) as (client, _, _):
        response = await client.post(
            "/files",
            files={"file": ("evil.txt", b"pwn", "text/plain")},
            headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
        )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert _stored_files(files_root) == []


async def test_a_cross_site_create_is_refused_and_writes_nothing(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(), "Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_an_origin_alone_is_enough_to_refuse(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """An older browser sends ``Origin`` on a form POST but no ``Sec-Fetch-Site``."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads", json={"title": "forged"}, headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN}
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_sec_fetch_site_alone_is_enough_to_refuse(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(), "Sec-Fetch-Site": "same-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_an_opaque_origin_is_refused(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads", json={"title": "forged"}, headers={**_cookie(), "Origin": "null"}
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_an_opaque_origin_passes_when_the_allowlist_names_it(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    builder = _builder(allowed_origins=frozenset({"null"}))
    async with _app_client(builder, maker) as (client, _, _):
        response = await client.post(
            "/threads", json={"title": "allowed"}, headers={**_cookie(), "Origin": "null"}
        )
    assert response.status_code == 201


async def test_a_cross_origin_update_and_delete_are_refused(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        created = (await client.post("/threads", json={"title": "mine"})).json()
        forged = {**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"}

        updated = await client.patch(
            f"/threads/{created['id']}", json={"title": "x"}, headers=forged
        )
        deleted = await client.delete(f"/threads/{created['id']}", headers=forged)

        assert updated.status_code == 403
        assert deleted.status_code == 403
        still_there = await client.get(f"/threads/{created['id']}")
        assert still_there.json()["title"] == "mine"
        assert await _count(client) == 1


async def test_the_cross_resource_batch_edit_is_refused(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/batch-edit",
            json=[{"resource": "threads", "kind": "Create", "item": {"title": "forged"}}],
            headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_a_tampered_cookie_is_still_guarded(maker: async_sessionmaker[AsyncSession]) -> None:
    """Presence, not validity: the browser attached a cookie, so the write is refused."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={"Cookie": "session=not-a-jwe", "Origin": NEIGHBOUR_ORIGIN},
        )
    # 403 (the guard) rather than 401 (an invalid credential), so the write never ran.
    assert response.status_code == 403


async def test_an_expired_cookie_is_still_guarded(maker: async_sessionmaker[AsyncSession]) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(exp_in=-60), "Origin": NEIGHBOUR_ORIGIN},
        )
    assert response.status_code == 403


async def test_the_refusal_is_logged_with_the_decision_inputs(
    maker: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    """A bare 403 leaves an operator guessing: the usual cause is a proxy or a moved host."""
    async with _app_client(_builder(), maker) as (client, _, _):
        with caplog.at_level(logging.WARNING, logger="resourcey.http.write_guard"):
            response = await client.post(
                "/threads",
                json={"title": "forged"},
                headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
            )
    assert response.status_code == 403
    record = caplog.records[-1]
    assert NEIGHBOUR_ORIGIN in record.getMessage()
    assert "foo.com" in record.getMessage()
    assert "same-site" in record.getMessage()


async def test_the_refusal_names_the_setting_that_would_allow_it(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads", json={"title": "forged"}, headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN}
        )
    assert response.status_code == 403
    assert "csrf_allowed_origins" in response.json()["error"]["message"]


# ---------------------------------------------------------------------------
# Must not break: the legitimate clients
# ---------------------------------------------------------------------------


async def test_a_same_origin_write_passes_with_no_configuration(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "hello"},
            headers={**_cookie(), "Origin": SAME_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        )
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_a_same_origin_multipart_upload_passes(
    maker: async_sessionmaker[AsyncSession], files_root: Path
) -> None:
    """The browser's own upload: a CORS *simple* request, so CORS never vets it."""
    async with _app_client(_builder(), maker, files_root=files_root) as (client, _, _):
        response = await client.post(
            "/files",
            files={"file": ("mine.txt", b"hello", "text/plain")},
            headers={**_cookie(), "Origin": SAME_ORIGIN, "Sec-Fetch-Site": "same-origin"},
        )
    assert response.status_code == 201
    # The bytes and their metadata sidecar.
    assert len(_stored_files(files_root)) == 2


async def test_the_origin_scheme_is_ignored(maker: async_sessionmaker[AsyncSession]) -> None:
    """A TLS-terminating proxy forwards plain HTTP, so comparing schemes would break every write."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads", json={"title": "hello"}, headers={**_cookie(), "Origin": "http://foo.com"}
        )
    assert response.status_code == 201


async def test_a_non_browser_client_passes(maker: async_sessionmaker[AsyncSession]) -> None:
    """A server or CLI sends neither header, and has no origin to forge."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post("/threads", json={"title": "hello"}, headers=_cookie())
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_a_cookieless_cross_origin_write_to_a_public_route_passes(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """No session cookie means no borrowed authority, so a public route keeps working."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "public"},
            headers={"Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        )
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_a_cookie_that_is_not_the_session_cookie_does_not_arm_the_guard(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Only the authenticator's cookie is ambient; a theme cookie borrows nothing."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "public"},
            headers={"Cookie": "theme=dark", "Origin": CROSS_SITE_ORIGIN},
        )
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_an_app_with_no_authenticator_is_not_guarded(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """No authenticator means no ambient credential, so there is nothing to protect."""
    async with _app_client(OpenDependencyBuilder(), maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "public"},
            headers={**_cookie(), "Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        )
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_a_cross_origin_read_passes(maker: async_sessionmaker[AsyncSession]) -> None:
    """Reads are not this control's surface (exfiltration is a separate gap)."""
    async with _app_client(_builder(), maker) as (client, _, _):
        response = await client.get(
            "/threads",
            headers={**_cookie(), "Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        )
    assert response.status_code == 200


async def test_a_cors_preflight_reaches_the_cors_middleware(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A preflight is ``OPTIONS``, so the guard must let it through to be answered."""
    builder = _builder(allowed_origins=frozenset({CROSS_SITE_ORIGIN}))
    async with _app_client(builder, maker, cors_origins=[CROSS_SITE_ORIGIN]) as (client, _, _):
        response = await client.options(
            "/threads",
            headers={
                "Origin": CROSS_SITE_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Sec-Fetch-Site": "cross-site",
            },
        )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == CROSS_SITE_ORIGIN


async def test_an_allowlisted_front_end_can_write(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    builder = _builder(allowed_origins=frozenset({CROSS_SITE_ORIGIN}))
    async with _app_client(builder, maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "from the front-end"},
            headers={**_cookie(), "Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
        )
        assert await _count(client) == 1
    assert response.status_code == 201


async def test_an_allowlisted_origin_does_not_admit_its_neighbours(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    builder = _builder(allowed_origins=frozenset({CROSS_SITE_ORIGIN}))
    async with _app_client(builder, maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


async def test_an_api_key_app_gets_no_guard_at_all(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A caller-chosen credential is not ambient, so blocking those clients is a false positive."""
    cfg = ApiKeysConfig(api_keys=[ApiKeyConfig(id="k1", key=SecretStr("secret-one"))])
    inner = config_api_key_resource(cfg)
    builder = AuthorizedDependencyBuilder(
        authenticator=ApiKeyAuthenticator(key_resource=inner),
        policy_resolver=AllowAllResolver(),
    )
    threads = SqlResource(Thread, session_factory=maker, path="threads")
    manifest = Manifest(resources=[threads, config_api_key_view(inner)])
    app = create_app(manifest, dependency_builder=builder)
    assert not any(m.cls is OriginGuardMiddleware for m in app.user_middleware)

    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url=HOST) as client:
            keyed = {API_KEY_HEADER_NAME: "secret-one"}
            response = await client.post(
                "/threads",
                json={"title": "from a server"},
                headers={**keyed, "Origin": CROSS_SITE_ORIGIN, "Sec-Fetch-Site": "cross-site"},
            )
            counted = await client.get("/threads/count", headers=keyed)
            assert counted.json() == 1
    assert response.status_code == 201


def test_a_bearer_only_app_gets_no_guard() -> None:
    policy = AuthorizedDependencyBuilder(
        authenticator=ApiKeyAuthenticator(), policy_resolver=AllowAllResolver()
    ).get_write_origin_policy()
    assert policy == WriteOriginPolicy()
    assert policy.enabled is False


def test_the_open_builder_gets_no_guard() -> None:
    assert OpenDependencyBuilder().get_write_origin_policy().enabled is False


# ---------------------------------------------------------------------------
# The triggered wrapper must not shadow the policy
# ---------------------------------------------------------------------------


def test_the_triggered_builder_delegates_the_policy() -> None:
    inner = _builder(allowed_origins=frozenset({CROSS_SITE_ORIGIN}))
    triggered = TriggeredDependencyBuilder(inner=inner)
    assert triggered.get_write_origin_policy() == inner.get_write_origin_policy()


def test_the_triggered_builder_over_an_open_inner_gets_no_guard() -> None:
    assert TriggeredDependencyBuilder().get_write_origin_policy().enabled is False


async def test_a_triggered_app_is_guarded_end_to_end(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A wrapper that shadowed the policy would silently drop protection here."""
    builder = TriggeredDependencyBuilder(inner=_builder())
    async with _app_client(builder, maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# A composite authenticator is ambient if any of its children is
# ---------------------------------------------------------------------------


def test_a_composite_reports_the_union_of_its_children() -> None:
    composite = CompositeAuthenticator(
        authenticators=[
            CookieAuthenticator(cookie_name="session"),
            ApiKeyAuthenticator(),
        ]
    )
    assert composite.get_ambient_cookie_names() == frozenset({"session"})


def test_a_composite_of_caller_chosen_credentials_is_not_ambient() -> None:
    composite = CompositeAuthenticator(authenticators=[ApiKeyAuthenticator()])
    assert composite.get_ambient_cookie_names() == frozenset()


async def test_a_composite_cookie_app_is_guarded(maker: async_sessionmaker[AsyncSession]) -> None:
    """The shape ``examples/07_oauth`` uses: a cookie *or* a provider bearer token."""
    composite = CompositeAuthenticator(
        authenticators=[
            CookieAuthenticator(cookie_name="session", encryption_service=ENCRYPTION),
            ApiKeyAuthenticator(),
        ]
    )
    builder = _builder(authenticator=composite)
    assert builder.get_write_origin_policy().cookie_names == frozenset({"session"})
    async with _app_client(builder, maker) as (client, _, _):
        response = await client.post(
            "/threads",
            json={"title": "forged"},
            headers={**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"},
        )
        assert await _count(client) == 0
    assert response.status_code == 403


def test_a_renamed_cookie_is_guarded_under_its_new_name() -> None:
    """The cookie names come from the authenticator, so a rename cannot silently unguard it."""
    builder = _builder(authenticator=CookieAuthenticator(cookie_name="__Host-sid"))
    assert builder.get_write_origin_policy().cookie_names == frozenset({"__Host-sid"})


# ---------------------------------------------------------------------------
# The safe-method invariant
# ---------------------------------------------------------------------------


def test_every_action_has_a_method() -> None:
    assert set(ACTION_METHODS) == set(Action)


def test_no_write_action_is_mounted_on_a_safe_method() -> None:
    """The guard passes safe methods, so no write may be mounted on one."""
    for action in WRITE_ACTIONS:
        assert not set(ACTION_METHODS[action]) & SAFE_METHODS, action


def test_every_read_action_stays_on_a_safe_method() -> None:
    for action in set(Action) - WRITE_ACTIONS:
        assert set(ACTION_METHODS[action]) <= SAFE_METHODS, action


async def test_safe_methods_never_write(maker: async_sessionmaker[AsyncSession]) -> None:
    """A mutating ``GET`` would be CSRF-able by a plain link, so pin it behaviourally."""
    async with _app_client(_builder(), maker) as (client, _, _):
        created = (await client.post("/threads", json={"title": "kept"})).json()
        forged = {**_cookie(), "Origin": NEIGHBOUR_ORIGIN, "Sec-Fetch-Site": "same-site"}
        before = await _count(client)

        for path in (
            "/threads",
            f"/threads/{created['id']}",
            "/threads/count",
            f"/threads/batch-read?id={created['id']}",
        ):
            assert (await client.get(path, headers=forged)).status_code == 200

        assert await _count(client) == before
        assert (await client.get(f"/threads/{created['id']}")).json()["title"] == "kept"
