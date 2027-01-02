"""Tests for server-side sessions — minting, storage, revocation (issue #237).

These drive the real code paths: a real ``auth_sessions`` / ``users`` schema on
in-memory SQLite, the real ``SessionCookieMinter``, the real
``CookieAuthenticator`` over ``create_app``, and the real session routes over
``httpx``. Covered:

* one minting path — the cookie's claims, the row it creates, the clamped
  ``Max-Age``, and rotation of a replaced session;
* the opt-in store on ``CookieAuthenticator``: revocation, expiry, a
  password-change cutoff, and ``last_seen_at`` written at most once per interval;
* the stateless compatibility case (no store, no ``sid``) and the fail-closed one
  (a store, no ``sid``);
* the caller-scoped routes: list / revoke one / revoke all, and "not yours" not
  leaking existence;
* the store borrowing a session already in the request's ``ctx``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from resourcey.auth.auth_api_key import API_KEY_HEADER_NAME, ApiKeyAuthenticator
from resourcey.auth.auth_api_key_resource import config_api_key_resource
from resourcey.auth.auth_authorized_dependency import AuthorizedDependencyBuilder
from resourcey.auth.auth_config import ApiKeyConfig, ApiKeysConfig, SessionCookieConfig
from resourcey.auth.auth_cookie import CookieAuthenticator
from resourcey.auth.auth_policy import AllowAllResolver
from resourcey.auth.auth_principal import Principal
from resourcey.auth.auth_rbac import AuthSession, RbacBase, User
from resourcey.auth.auth_session import (
    SID_CLAIM,
    SessionCookieMinter,
    SqlSessionStore,
    register_session_routes,
    session_id_from_claims,
)
from resourcey.core.manifest import Manifest
from resourcey.core.service import storage_key
from resourcey.encryption.encryption_config import EncryptionKeyConfig, EncryptionKeysConfig
from resourcey.encryption.encryption_service import EncryptionService
from resourcey.http.app import create_app
from resourcey.list.list_resource import ListResource
from resourcey.sql.sql_service import sql_storage_identity

USER_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_ID = UUID("22222222-2222-2222-2222-222222222222")


class Widget(BaseModel):
    """A served resource, so an authenticated request has somewhere to land."""

    id: int
    label: str


def _encryption() -> EncryptionService:
    """A real encryption service over a fixed key (no env, no dev-default warning)."""
    return EncryptionService(
        EncryptionKeysConfig(
            encryption_key=EncryptionKeyConfig(id="test", value=SecretStr("test-secret")),
        )
    )


def _cookie_from(response: Any) -> str:
    """The session cookie a minted ``Response`` set (starlette keeps it in a header)."""
    header = next(v for k, v in response.headers.items() if k.lower() == "set-cookie")
    return str(header.split(";", 1)[0].split("=", 1)[1])


def _claims_from(response: Any) -> dict[str, Any]:
    return _encryption().decrypt_jwe_token(_cookie_from(response))


def _config(**overrides: Any) -> SessionCookieConfig:
    base: dict[str, Any] = {
        "session_cookie_name": "sid",
        "session_cookie_secure": False,
        "session_cookie_ttl_seconds": 3600,
    }
    base.update(overrides)
    return SessionCookieConfig(**base)


async def _seed_user(maker: async_sessionmaker[AsyncSession], user_id: UUID, **values: Any) -> None:
    """Insert a ``users`` row, so a session's foreign key names a real account."""
    async with maker() as session:
        session.add(
            User(
                id=user_id,
                email=f"{user_id}@example.com",
                username=f"user-{user_id}",
                **values,
            )
        )
        await session.commit()


async def _set_session(maker: async_sessionmaker[AsyncSession], sid: UUID, **values: Any) -> None:
    """Rewrite columns on one session row (the app / the clock doing its job)."""
    async with maker() as session:
        await session.execute(update(AuthSession).where(AuthSession.id == sid).values(**values))
        await session.commit()


async def _get_session(maker: async_sessionmaker[AsyncSession], sid: UUID) -> AuthSession | None:
    async with maker() as session:
        return (await session.scalars(select(AuthSession).where(AuthSession.id == sid))).first()


class _CountingStore(SqlSessionStore):
    """The real store, recording touches — the interval is the behaviour under test."""

    def __init__(self, session_factory: Any) -> None:
        super().__init__(session_factory)
        self.touches: list[tuple[UUID, datetime]] = []

    async def touch(
        self, sid: UUID, seen_at: datetime, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> None:
        self.touches.append((sid, seen_at))
        await super().touch(sid, seen_at, ctx=ctx)


@pytest_asyncio.fixture
async def maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(RbacBase.metadata.create_all)
    await _seed_user(maker, USER_ID)
    await _seed_user(maker, OTHER_ID)
    try:
        yield maker
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def store(maker: async_sessionmaker[AsyncSession]) -> SqlSessionStore:
    return SqlSessionStore(session_factory=maker)


@pytest_asyncio.fixture
async def minter(store: SqlSessionStore) -> SessionCookieMinter:
    return SessionCookieMinter(_config(), encryption_service=_encryption(), session_store=store)


class SessionApp:
    """The app under test plus the pieces a test needs to poke at it."""

    def __init__(self, client: AsyncClient, authenticator: CookieAuthenticator) -> None:
        self.client = client
        self.authenticator = authenticator

    async def login(self, user_id: UUID = USER_ID) -> str:
        """Sign ``user_id`` in through the app's one minting path; return the cookie."""
        response = await self.client.post("/login", params={"user_id": str(user_id)})
        assert response.status_code == 200, response.text
        cookie = response.cookies["sid"]
        # The jar is emptied so a test can drive several cookies from one client.
        self.client.cookies.clear()
        return cookie

    async def raw(self, method: str, path: str, cookie: str | None = None) -> Any:
        """A request presenting exactly ``cookie`` (or no credential at all)."""
        headers = {} if cookie is None else {"cookie": f"sid={cookie}"}
        return await self.client.request(method, path, headers=headers)

    async def get(self, cookie: str, path: str = "/widgets") -> Any:
        return await self.raw("GET", path, cookie)


@pytest_asyncio.fixture
async def app(store: SqlSessionStore, minter: SessionCookieMinter) -> AsyncIterator[SessionApp]:
    """A cookie-authenticated app with a store and the session routes mounted."""
    widgets = ListResource([Widget(id=1, label="a")], path="widgets")
    authenticator = CookieAuthenticator(
        cookie_name="sid", encryption_service=_encryption(), session_store=store
    )
    manifest = Manifest(resources=[widgets])
    app = create_app(
        manifest,
        dependency_builder=AuthorizedDependencyBuilder(
            authenticator=authenticator, policy_resolver=AllowAllResolver()
        ),
    )

    @app.post("/login")
    async def login(user_id: UUID) -> Any:
        response = JSONResponse({"status": "ok"})
        await minter.mint(response, Principal.user(user_id), amr=("pwd",))
        return response

    register_session_routes(app, authenticator=authenticator, session_store=store)

    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield SessionApp(client, authenticator)


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------


async def test_mint_creates_the_row_and_stamps_its_id_into_the_cookie(
    app: SessionApp, maker: async_sessionmaker[AsyncSession]
) -> None:
    cookie = await app.login()
    claims = _encryption().decrypt_jwe_token(cookie)
    sid = session_id_from_claims(claims)
    assert sid is not None
    row = await _get_session(maker, sid)
    assert row is not None
    assert row.user_id == USER_ID
    assert row.amr == ["pwd"]
    assert row.revoked_at is None


async def test_mint_clamps_the_browser_max_age_to_the_ttl(minter: SessionCookieMinter) -> None:
    """The cookie expires in the browser no later than the token it carries."""
    response = JSONResponse({"status": "ok"})
    await minter.mint(response, Principal.user(USER_ID), ttl=timedelta(seconds=120))
    header = response.headers["set-cookie"]
    assert "Max-Age=120" in header
    assert "HttpOnly" in header


async def test_mint_refuses_an_anonymous_principal(minter: SessionCookieMinter) -> None:
    with pytest.raises(ValueError, match="anonymous"):
        await minter.mint(JSONResponse({}), Principal.anonymous())


async def test_clear_removes_the_cookie(minter: SessionCookieMinter) -> None:
    response = JSONResponse({})
    minter.clear(response)
    header = response.headers["set-cookie"]
    assert header.startswith("sid=")
    assert "Max-Age=0" in header or "expires=" in header.lower()


async def test_rotation_revokes_the_session_it_replaces(
    minter: SessionCookieMinter, maker: async_sessionmaker[AsyncSession]
) -> None:
    """A re-minted cookie must not leave the previous id live."""
    first = JSONResponse({})
    previous_sid = await minter.mint(first, Principal.user(USER_ID))

    second = JSONResponse({})
    rotated_sid = await minter.mint(
        second, Principal.user(USER_ID), rotate_from=_claims_from(first)
    )

    assert previous_sid is not None and rotated_sid is not None
    assert rotated_sid != previous_sid
    assert (await _get_session(maker, previous_sid)).revoked_at is not None  # type: ignore[union-attr]
    assert (await _get_session(maker, rotated_sid)).revoked_at is None  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Authentication through the store
# ---------------------------------------------------------------------------


async def test_a_valid_session_cookie_authenticates(app: SessionApp) -> None:
    cookie = await app.login()
    assert (await app.get(cookie)).status_code == 200


async def test_a_cookie_without_a_sid_is_invalid_once_a_store_is_configured(
    app: SessionApp,
) -> None:
    """Nothing could revoke a cookie with no row, so it is fail-closed."""
    legacy = _encryption().create_jwe_token(
        {
            "sub": str(USER_ID),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        }
    )
    assert (await app.get(legacy)).status_code == 401


async def test_a_cookie_without_a_sid_still_authenticates_without_a_store() -> None:
    """The stateless posture is unchanged: the cookie is the whole credential."""
    widgets = ListResource([Widget(id=1, label="a")], path="widgets")
    authenticator = CookieAuthenticator(cookie_name="sid", encryption_service=_encryption())
    assert authenticator.session_store is None
    manifest = Manifest(resources=[widgets])
    app = create_app(
        manifest,
        dependency_builder=AuthorizedDependencyBuilder(
            authenticator=authenticator, policy_resolver=AllowAllResolver()
        ),
    )
    legacy = _encryption().create_jwe_token(
        {
            "sub": str(USER_ID),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        }
    )
    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/widgets", headers={"cookie": f"sid={legacy}"})
    assert response.status_code == 200


async def test_a_malformed_sid_is_invalid(app: SessionApp) -> None:
    anonymous_session = _encryption().create_jwe_token(
        {
            "sub": str(USER_ID),
            SID_CLAIM: "not-a-uuid",
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        }
    )
    assert (await app.get(anonymous_session)).status_code == 401


async def test_a_session_owned_by_another_principal_is_invalid(
    app: SessionApp, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The row's owner must match the cookie's ``sub``, not just exist."""
    cookie = await app.login()
    sid = session_id_from_claims(_encryption().decrypt_jwe_token(cookie))
    assert sid is not None
    await _set_session(maker, sid, user_id=OTHER_ID)
    assert (await app.get(cookie)).status_code == 401


async def test_a_revoked_session_makes_the_next_request_a_401(app: SessionApp) -> None:
    cookie = await app.login()
    assert (await app.get(cookie)).status_code == 200

    sid = session_id_from_claims(_encryption().decrypt_jwe_token(cookie))
    revoked = await app.raw("DELETE", f"/auth/sessions/{sid}", cookie)
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] is True
    assert (await app.get(cookie)).status_code == 401


async def test_an_expired_row_ends_the_session_before_the_cookie(
    app: SessionApp, maker: async_sessionmaker[AsyncSession]
) -> None:
    """The row can only shorten a session; the cookie's ``exp`` is the hard cap."""
    cookie = await app.login()
    sid = session_id_from_claims(_encryption().decrypt_jwe_token(cookie))
    assert sid is not None
    await _set_session(maker, sid, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert (await app.get(cookie)).status_code == 401


async def test_a_password_change_invalidates_earlier_sessions(
    app: SessionApp, maker: async_sessionmaker[AsyncSession]
) -> None:
    """One comparison instead of a bulk revoke — and it survives a lost write."""
    cookie = await app.login()
    sid = session_id_from_claims(_encryption().decrypt_jwe_token(cookie))
    assert sid is not None
    await _set_session(maker, sid, created_at=datetime.now(UTC) - timedelta(hours=1))
    async with maker() as session:
        await session.execute(
            update(User).where(User.id == USER_ID).values(password_changed_at=datetime.now(UTC))
        )
        await session.commit()

    assert (await app.get(cookie)).status_code == 401

    # A session minted after the change still works.
    fresh = await app.login()
    assert (await app.get(fresh)).status_code == 200


async def test_last_seen_at_is_written_at_most_once_per_interval(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    counting = _CountingStore(maker)
    widgets = ListResource([Widget(id=1, label="a")], path="widgets")
    authenticator = CookieAuthenticator(
        cookie_name="sid",
        encryption_service=_encryption(),
        session_store=counting,
    )
    minter = SessionCookieMinter(
        _config(), encryption_service=_encryption(), session_store=counting
    )
    manifest = Manifest(resources=[widgets])
    app = create_app(
        manifest,
        dependency_builder=AuthorizedDependencyBuilder(
            authenticator=authenticator, policy_resolver=AllowAllResolver()
        ),
    )
    response = JSONResponse({})
    sid = await minter.mint(response, Principal.user(USER_ID))
    assert sid is not None
    token = _cookie_from(response)

    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"cookie": f"sid={token}"}
            assert (await client.get("/widgets", headers=headers)).status_code == 200
            # A freshly minted row is inside its interval, so nothing was written.
            assert counting.touches == []

            await _set_session(maker, sid, last_seen_at=datetime.now(UTC) - timedelta(hours=1))
            assert (await client.get("/widgets", headers=headers)).status_code == 200
            assert len(counting.touches) == 1

            # The touch refreshed ``last_seen_at``, so the next request is quiet again.
            assert (await client.get("/widgets", headers=headers)).status_code == 200
            assert len(counting.touches) == 1


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


async def test_session_routes_require_a_credential(app: SessionApp) -> None:
    assert (await app.client.get("/auth/sessions")).status_code == 401
    assert (await app.client.delete(f"/auth/sessions/{uuid4()}")).status_code == 401
    assert (await app.client.post("/auth/sessions/revoke-all")).status_code == 401


async def test_list_reports_the_callers_sessions_and_flags_the_current(
    app: SessionApp,
) -> None:
    first = await app.login()
    second = await app.login()
    listed = await app.raw("GET", "/auth/sessions", second)
    assert listed.status_code == 200
    sessions = listed.json()["sessions"]
    assert len(sessions) == 2
    current = [s for s in sessions if s["current"]]
    assert len(current) == 1
    assert current[0]["id"] == str(session_id_from_claims(_encryption().decrypt_jwe_token(second)))
    assert current[0]["amr"] == ["pwd"]
    assert current[0]["expires_at"]
    assert first  # the other session is listed but not current
    assert len([s for s in sessions if not s["current"]]) == 1


async def test_revoking_another_principals_session_is_a_404(
    app: SessionApp, minter: SessionCookieMinter
) -> None:
    """Existence must not leak: "not yours" and "not there" look the same."""
    mine = await app.login(USER_ID)
    theirs_response = JSONResponse({})
    theirs = await minter.mint(theirs_response, Principal.user(OTHER_ID))
    assert theirs is not None

    response = await app.raw("DELETE", f"/auth/sessions/{theirs}", mine)
    assert response.status_code == 404

    missing = await app.raw("DELETE", f"/auth/sessions/{uuid4()}", mine)
    assert missing.status_code == 404


async def test_revoke_all_keeps_the_acting_session_alive(app: SessionApp) -> None:
    acting = await app.login()
    other = await app.login()

    revoked = await app.raw("POST", "/auth/sessions/revoke-all", acting)
    assert revoked.status_code == 200
    # The acting session's other session is gone; the actor survives.
    assert revoked.json()["revoked"] == 1
    assert (await app.get(acting)).status_code == 200
    assert (await app.get(other)).status_code == 401


async def test_revoke_all_does_not_touch_other_principals(
    app: SessionApp, minter: SessionCookieMinter
) -> None:
    acting = await app.login(USER_ID)
    theirs_response = JSONResponse({})
    assert await minter.mint(theirs_response, Principal.user(OTHER_ID)) is not None

    await app.raw("POST", "/auth/sessions/revoke-all", acting)
    # The other principal's session still authenticates.
    assert (await app.get(_cookie_from(theirs_response))).status_code == 200


async def test_a_principal_with_no_id_cannot_use_the_session_routes(
    store: SqlSessionStore,
) -> None:
    """A machine credential has no "my sessions": the routes answer 403."""
    keys = config_api_key_resource(
        ApiKeysConfig(api_keys=[ApiKeyConfig(id="k1", key=SecretStr("secret-one"))])
    )
    authenticator = ApiKeyAuthenticator(key_resource=keys)
    widgets = ListResource([Widget(id=1, label="a")], path="widgets")
    manifest = Manifest(resources=[widgets])
    app = create_app(
        manifest,
        dependency_builder=AuthorizedDependencyBuilder(
            authenticator=authenticator, policy_resolver=AllowAllResolver()
        ),
    )
    register_session_routes(app, authenticator=authenticator, session_store=store)
    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                "/auth/sessions", headers={API_KEY_HEADER_NAME: "secret-one"}
            )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Storage plumbing
# ---------------------------------------------------------------------------


async def test_the_store_borrows_a_session_already_in_the_ctx(
    store: SqlSessionStore, maker: async_sessionmaker[AsyncSession]
) -> None:
    """One connection per request: the store adopts the storage ``ctx`` holds."""
    ctx: dict[Any, Any] = {}
    key = storage_key("sql", sql_storage_identity(maker))
    async with maker() as session:
        ctx[key] = session
        created = await store.create(
            USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1), ctx=ctx
        )
        # The insert went through the borrowed session, not a second connection.
        borrowed = await session.get(AuthSession, created.id)
        assert borrowed is not None
        assert borrowed.revoked_at is None
    assert ctx[key] is session


async def test_the_store_owns_and_cleans_up_its_own_session(
    store: SqlSessionStore, maker: async_sessionmaker[AsyncSession]
) -> None:
    ctx: dict[Any, Any] = {}
    created = await store.create(
        USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1), ctx=ctx
    )
    # Committed and released: nothing of ours is left in the request's ctx.
    assert ctx == {}
    assert await _get_session(maker, created.id) is not None


async def test_list_for_user_omits_revoked_and_expired_rows(
    store: SqlSessionStore, maker: async_sessionmaker[AsyncSession]
) -> None:
    live = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    revoked = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    expired = await store.create(USER_ID, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await store.revoke(revoked.id)

    listed = [row.id for row in await store.list_for_user(USER_ID)]
    assert listed == [live.id]
    assert await store.get(revoked.id) is None
    assert await store.get(expired.id) is None


async def test_revoke_all_counts_only_live_rows(store: SqlSessionStore) -> None:
    first = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    second = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    acting = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))

    assert await store.revoke_all(USER_ID, except_sid=acting.id) == 2
    # Idempotent: the rows are already revoked.
    assert await store.revoke_all(USER_ID, except_sid=acting.id) == 0
    assert await store.get(acting.id) is not None
    assert await store.get(first.id) is None
    assert await store.get(second.id) is None


async def test_a_foreign_session_is_not_revocable_by_id(
    store: SqlSessionStore,
) -> None:
    theirs = await store.create(OTHER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert await store.revoke(theirs.id, user_id=USER_ID) is False
    assert await store.get(theirs.id) is not None


# ---------------------------------------------------------------------------
# The store over a hand-rolled session source
# ---------------------------------------------------------------------------


async def test_list_for_user_reads_rows_on_a_default_sessionmaker() -> None:
    """A store over a plain ``async_sessionmaker`` must not read detached rows.

    ``expire_on_commit`` defaults to ``True``, so a record built after the
    store's session closes would raise on its first attribute access — the shape
    an app following the README's hand-rolled maker gets.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine)  # expire_on_commit=True, the default
    async with engine.begin() as conn:
        await conn.run_sync(RbacBase.metadata.create_all)
    try:
        await _seed_user(maker, USER_ID)
        store = SqlSessionStore(session_factory=maker)
        created = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))

        assert (await store.get(created.id)) is not None
        listed = await store.list_for_user(USER_ID)
        assert [row.id for row in listed] == [created.id]
        assert listed[0].amr == ()
        assert await store.revoke(created.id) is True
        assert await store.list_for_user(USER_ID) == []
    finally:
        await engine.dispose()


async def test_the_store_degrades_when_the_principal_table_has_no_password_column() -> None:
    """A principal table that cannot answer the cutoff must not 500 every request.

    A database created before ``password_changed_at`` (or an app's own ``users``
    table) has no such column. The store probes once, then evaluates the two
    conditions it can — so a session still authenticates, minus that one rule.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(RbacBase.metadata.create_all)
        await conn.execute(text("ALTER TABLE users DROP COLUMN password_changed_at"))
    try:
        # Raw SQL: the ORM model still names the column this schema has lost.
        async with maker() as session:
            await session.execute(
                text(
                    "INSERT INTO users (id, email, username, enabled, created_at, updated_at) "
                    "VALUES (:id, :email, :username, 1, :now, :now)"
                ),
                {
                    "id": USER_ID.hex,
                    "email": "user@example.com",
                    "username": "user",
                    "now": "2027-01-01 00:00:00.000000",
                },
            )
            await session.commit()
        store = SqlSessionStore(session_factory=maker)
        created = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))

        assert (await store.get(created.id)) is not None
        assert [row.id for row in await store.list_for_user(USER_ID)] == [created.id]
        # The probe is cached: a second query does not ask the catalog again.
        assert store._password_cutoff is False
        assert (await store.get(created.id)) is not None
    finally:
        await engine.dispose()


async def test_a_failed_touch_does_not_deny_an_otherwise_valid_session(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """``last_seen_at`` is telemetry: a read-only replica cannot lock the app out.

    Authentication is decided by the *read*; a failed telemetry write logs and
    continues instead of surfacing as a 500.
    """

    class _ReadOnlyTouch(SqlSessionStore):
        async def touch(
            self, sid: UUID, seen_at: datetime, *, ctx: MutableMapping[Any, Any] | None = None
        ) -> None:
            raise OperationalError("touch", {}, Exception("attempt to write a readonly database"))

    store = _ReadOnlyTouch(maker)
    widgets = ListResource([Widget(id=1, label="a")], path="widgets")
    authenticator = CookieAuthenticator(
        cookie_name="sid", encryption_service=_encryption(), session_store=store
    )
    minter = SessionCookieMinter(_config(), encryption_service=_encryption(), session_store=store)
    manifest = Manifest(resources=[widgets])
    app = create_app(
        manifest,
        dependency_builder=AuthorizedDependencyBuilder(
            authenticator=authenticator, policy_resolver=AllowAllResolver()
        ),
    )
    response = JSONResponse({})
    sid = await minter.mint(response, Principal.user(USER_ID))
    assert sid is not None
    await _set_session(maker, sid, last_seen_at=datetime.now(UTC) - timedelta(hours=1))

    async with manifest:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"cookie": f"sid={_cookie_from(response)}"}
            assert (await client.get("/widgets", headers=headers)).status_code == 200


async def test_an_explicit_max_age_can_only_shorten_the_cookie(
    minter: SessionCookieMinter,
) -> None:
    """``Max-Age`` never outlives ``exp``, whichever way it is supplied."""
    response = JSONResponse({})
    await minter.mint(
        response, Principal.user(USER_ID), ttl=timedelta(seconds=120), max_age=999_999
    )
    set_cookie = next(v for k, v in response.headers.items() if k.lower() == "set-cookie")
    assert "Max-Age=120" in set_cookie

    shorter = JSONResponse({})
    await minter.mint(shorter, Principal.user(USER_ID), ttl=timedelta(seconds=120), max_age=30)
    header = next(v for k, v in shorter.headers.items() if k.lower() == "set-cookie")
    assert "Max-Age=30" in header


async def test_the_store_accepts_an_async_session_source(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """A manager hands out makers only once entered, so its idiom is an async callable."""

    async def source() -> async_sessionmaker[AsyncSession]:
        return maker

    store = SqlSessionStore(session_factory=source)
    created = await store.create(USER_ID, expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert (await store.get(created.id)) is not None
    assert [row.id for row in await store.list_for_user(USER_ID)] == [created.id]
