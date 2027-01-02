"""Sessions: one minting path, a server-side record, and its routes (issue #237).

:class:`~resourcey.auth.auth_cookie.CookieAuthenticator` (#131) already read a
JWE cookie into a ``Principal``, but *nothing minted that cookie except the OAuth
callback*, and the cookie was trusted until ``exp``: "log out everywhere",
"revoke this device" and "invalidate sessions on a password change" were
inexpressible. This module supplies the three missing pieces.

:class:`SessionCookieMinter`
    The **one** place a session cookie is built. A password login (#238), a magic
    link, or an admin "sign in as" mints the same claims as the OAuth callback, so
    the two can never drift. Built from a
    :class:`~resourcey.auth.auth_config.SessionCookieConfig` (the browser-cookie
    flags) and an :class:`~resourcey.encryption.encryption_service.EncryptionService`
    (the JWE key). With a ``session_store`` it also creates the row and puts its id
    in the ``sid`` claim.

:class:`SessionStore` / :class:`SqlSessionStore`
    The server-side session record over ``auth_sessions``. The row is the
    **revocation source of truth**; the cookie's ``exp`` stays the hard cap, so a
    row can only end a session *earlier* than the cookie would. A session also
    dies when its ``created_at`` predates the user's ``password_changed_at`` — one
    comparison instead of a bulk revoke, and it survives a lost write.

:func:`live_session`
    The one liveness predicate. Both paths that could act on a cookie ask it:
    the authenticator ("may this request act?") and the OAuth refresh route ("may
    this session be renewed?"). Sharing it is what stops a renewal from undoing a
    revocation.

:func:`register_session_routes`
    ``GET .../auth/sessions``, ``DELETE .../auth/sessions/{id}`` and
    ``POST .../auth/sessions/revoke-all``, each scoped to the **acting**
    principal. A session is deliberately not one of the eight ``Action`` members:
    "revoke this row" is a capability of a session, and the caller may only ever
    see or kill its own.

Deliberate non-goals
--------------------
The OAuth **flow-state** cookie (``state`` / PKCE / client) is not a session: it
carries no principal, lives for seconds, and must not be listed or revoked, so
``auth_oauth_routes`` keeps setting it directly (reusing only the session
config's ``Secure`` flag, which is a browser requirement rather than a session
one).

Everything here fails **closed**: with a store configured, a cookie with no
``sid`` — minted before this change, or by a stateless minter — is *invalid*
rather than merely unrevokable. Upgrading therefore signs everyone in again,
which is the safe direction.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, MutableMapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, or_, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from resourcey.auth.auth_config import SessionCookieConfig
from resourcey.auth.auth_principal import Authenticator, Principal, required_principal
from resourcey.auth.auth_rbac import AuthSession, User
from resourcey.core.service import ForbiddenError, NotFoundError, storage_key
from resourcey.encryption.encryption_service import EncryptionService, get_encryption_service
from resourcey.http.dependency_builder import request_ctx
from resourcey.sql.sql_service import sql_storage_identity
from resourcey.util.session_source import resolve_session_maker

logger = logging.getLogger(__name__)

# The session cookie's JWE claim keys. ``sid`` is additive: a cookie minted
# before this change carries no session id and still authenticates whenever no
# ``SessionStore`` is configured.
SUB_CLAIM = "sub"
EXP_CLAIM = "exp"
ROLES_CLAIM = "roles"
SID_CLAIM = "sid"
EXTERNAL_CLAIM = "ext"

# The default REST path the session routes mount under.
DEFAULT_SESSIONS_PATH = "auth/sessions"

#: How often ``CookieAuthenticator`` is willing to rewrite ``last_seen_at`` for
#: one session. A write per request is load for no information gain.
DEFAULT_TOUCH_INTERVAL = timedelta(seconds=60)


def utc_now() -> datetime:
    """The current time, UTC and aware (the store's one clock)."""
    return datetime.now(UTC)


def token_is_expired(claims: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Whether the JWE's ``exp`` has passed.

    A missing or malformed ``exp`` counts as expired: a credential with no
    expiry is a credential with no bound.
    """
    exp = claims.get(EXP_CLAIM)
    if exp is None:
        return True
    try:
        expires_at = datetime.fromtimestamp(float(exp), tz=UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        return True
    return (now if now is not None else utc_now()) >= expires_at


def session_id_from_claims(claims: Mapping[str, Any]) -> UUID | None:
    """The cookie's ``sid`` claim, or ``None`` when it is absent or malformed."""
    raw = claims.get(SID_CLAIM)
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except ValueError:
        return None


async def live_session(
    store: SessionStore,
    claims: Mapping[str, Any],
    *,
    owner_id: UUID | None = None,
    ctx: MutableMapping[Any, Any] | None = None,
) -> StoredSession | None:
    """The session ``claims`` name, if ``store`` still considers it live and theirs.

    The **one** liveness predicate, shared by the two paths that ask the question:
    ``CookieAuthenticator`` (may this request act?) and the OAuth refresh route
    (may this session be renewed?). Renewal mints a fresh session from an old
    cookie, so it must apply the same rules — a refresh that skipped the store
    would resurrect exactly what ``revoke`` killed, and would rotate a dead
    session into a live one.
    """
    sid = session_id_from_claims(claims)
    if sid is None:
        return None
    session = await store.get(sid, ctx=ctx)
    if session is None or (owner_id is not None and session.user_id != owner_id):
        return None
    return session


class StoredSession(BaseModel):
    """One server-side session row, as the store hands it back."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    user_id: UUID
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    amr: tuple[str, ...] = ()
    user_agent: str | None = None
    ip: str | None = None


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------


class SessionCookieMinter:
    """Mint (and clear) the session cookie — the single cookie format.

    ``session_store`` is opt-in. Without it the cookie is **stateless**: valid
    until ``exp``, revocable only by rotating the encryption key (exactly the
    pre-#237 behaviour). With it, minting also creates the row and stamps its id
    into the cookie, so the session can be listed, touched and revoked.
    """

    def __init__(
        self,
        config: SessionCookieConfig | None = None,
        *,
        encryption_service: EncryptionService | None = None,
        session_store: SessionStore | None = None,
    ) -> None:
        self._config = config if config is not None else SessionCookieConfig.get_instance()
        self._encryption = encryption_service or get_encryption_service()
        self._store = session_store

    @property
    def config(self) -> SessionCookieConfig:
        """The browser-cookie flags this minter applies."""
        return self._config

    @property
    def cookie_name(self) -> str:
        """The configured session-cookie name."""
        return self._config.session_cookie_name

    @property
    def session_store(self) -> SessionStore | None:
        """The store this minter records sessions in (``None`` when stateless)."""
        return self._store

    async def mint(
        self,
        response: Response,
        principal: Principal,
        *,
        ttl: timedelta | None = None,
        amr: Sequence[str] = (),
        max_age: int | None = None,
        user_agent: str | None = None,
        ip: str | None = None,
        rotate_from: Mapping[str, Any] | None = None,
    ) -> UUID | None:
        """Set the session cookie for ``principal``; return its session id.

        ``ttl`` is the session's **hard end** (the JWE ``exp``); it defaults to
        the configured TTL. The browser's ``Max-Age`` is clamped down to ``ttl``
        so it never outlives the token it carries, and can be set explicitly when
        a caller has a shorter bound (an IdP token's remaining life).

        ``rotate_from`` is the **previous** cookie's claims: the session it named
        is revoked once the replacement is minted, so re-minting (an OAuth
        refresh, a re-login after a privilege change) cannot leave a working
        cookie behind at the old id.

        The returned id is ``None`` for a stateless cookie (no store configured):
        nothing server-side names the session.
        """
        if principal.id is None:
            raise ValueError("Cannot mint a session cookie for an anonymous principal")
        expires_in = _session_ttl(ttl, self._config.session_cookie_ttl_seconds)
        session_id = await self._record_session(principal.id, expires_in, amr, user_agent, ip)
        response.set_cookie(
            self._config.session_cookie_name,
            self._token(principal, expires_in, session_id),
            max_age=_browser_max_age(max_age, expires_in, self._config.session_cookie_ttl_seconds),
            httponly=True,
            secure=self._config.session_cookie_secure,
            samesite=self._config.session_cookie_samesite,
            domain=self._config.session_cookie_domain,
            path=self._config.session_cookie_path,
        )
        await self._revoke_previous(principal, session_id, rotate_from)
        return session_id

    def clear(self, response: Response) -> None:
        """Remove the session cookie from the browser.

        The row is the store's business: revoke it with
        :meth:`SessionStore.revoke` when the intent is "log out" rather than
        "forget this browser".
        """
        response.delete_cookie(
            self._config.session_cookie_name,
            path=self._config.session_cookie_path,
            domain=self._config.session_cookie_domain,
            secure=self._config.session_cookie_secure,
            httponly=True,
            samesite=self._config.session_cookie_samesite,
        )

    def claims(self, request: Request) -> dict[str, Any] | None:
        """The cookie's claims when it decrypts and has not reached ``exp``."""
        raw = request.cookies.get(self._config.session_cookie_name)
        if not raw:
            return None
        try:
            claims = self._encryption.decrypt_jwe_token(raw)
        except Exception:
            # An undecryptable / tampered cookie is a bad credential, not a 500.
            return None
        if not isinstance(claims, dict) or token_is_expired(claims):
            return None
        return claims

    async def _record_session(
        self,
        user_id: UUID,
        expires_in: timedelta,
        amr: Sequence[str],
        user_agent: str | None,
        ip: str | None,
    ) -> UUID | None:
        """Create the server-side row for a new session (``None`` without a store)."""
        if self._store is None:
            return None
        record = await self._store.create(
            user_id,
            expires_at=utc_now() + expires_in,
            amr=amr,
            user_agent=user_agent,
            ip=ip,
        )
        return record.id

    async def _revoke_previous(
        self, principal: Principal, session_id: UUID | None, rotate_from: Mapping[str, Any] | None
    ) -> None:
        """Kill the session ``rotate_from`` named, unless it *is* the new one."""
        if self._store is None or rotate_from is None:
            return
        previous = session_id_from_claims(rotate_from)
        if previous is None or previous == session_id:
            return
        await self._store.revoke(previous, user_id=principal.id)

    def _token(self, principal: Principal, expires_in: timedelta, session_id: UUID | None) -> str:
        """The JWE: the one claim set every minting path produces."""
        claims: dict[str, Any] = {
            SUB_CLAIM: str(principal.id),
            ROLES_CLAIM: sorted(principal.roles),
        }
        if session_id is not None:
            claims[SID_CLAIM] = str(session_id)
        if principal.external_id is not None:
            claims[EXTERNAL_CLAIM] = principal.external_id
        return self._encryption.create_jwe_token(claims, expires_in=expires_in)


def _session_ttl(ttl: timedelta | None, default_seconds: int) -> timedelta:
    """The session's hard lifetime: the caller's ``ttl``, else the configured one."""
    if ttl is None:
        return timedelta(seconds=default_seconds)
    return max(ttl, timedelta(0))


def _browser_max_age(max_age: int | None, expires_in: timedelta, default_seconds: int) -> int:
    """The browser's ``Max-Age``: never past ``exp``, never past the configured TTL.

    An explicit ``max_age`` can only shorten it: letting a caller set a browser
    lifetime beyond ``exp`` is precisely what this function exists to prevent.
    """
    cap = max(min(default_seconds, int(expires_in.total_seconds())), 0)
    return cap if max_age is None else max(min(max_age, cap), 0)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class SessionStore(ABC):
    """The server-side session record: the revocation source of truth.

    A store is asked one question per authenticated request (:meth:`get`), so its
    implementation is on the request path: keep it to a single indexed lookup.
    What "live" means is the store's answer — not revoked, not expired, and (when
    the principal table carries the column) not predating its
    ``password_changed_at``. :func:`live_session` is the one place that question
    is asked, so authentication and renewal cannot disagree.

    ``ctx`` is the **request's** call-scoped mapping. A store may borrow the
    session already registered there for its own storage (one connection, one
    transaction) and must otherwise open and close its own, so a session check
    never costs a second connection to a storage another service already holds.
    """

    @abstractmethod
    async def create(
        self,
        user_id: UUID,
        *,
        expires_at: datetime,
        amr: Sequence[str] = (),
        user_agent: str | None = None,
        ip: str | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> StoredSession:
        """Insert a session row and return it (``expires_at`` is required)."""
        raise NotImplementedError

    @abstractmethod
    async def get(
        self, sid: UUID, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> StoredSession | None:
        """The **live** session named by ``sid``, or ``None`` (missing, revoked, expired)."""
        raise NotImplementedError

    @abstractmethod
    async def touch(
        self, sid: UUID, seen_at: datetime, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> None:
        """Record that ``sid`` was just used."""
        raise NotImplementedError

    @abstractmethod
    async def list_for_user(
        self, user_id: UUID, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> list[StoredSession]:
        """The principal's **live** sessions, newest first (the security screen)."""
        raise NotImplementedError

    @abstractmethod
    async def revoke(
        self,
        sid: UUID,
        *,
        user_id: UUID | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> bool:
        """Revoke one session; ``user_id`` scopes it to that principal's own rows.

        Returns whether a live row was revoked, so a caller cannot distinguish
        "not yours" from "not there" — both are ``False``.
        """
        raise NotImplementedError

    @abstractmethod
    async def revoke_all(
        self,
        user_id: UUID,
        *,
        except_sid: UUID | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> int:
        """Revoke every live session of ``user_id`` except ``except_sid``; return the count.

        ``except_sid`` is the acting session, so "log out everywhere" does not
        also log out the caller mid-request (a password change, or the
        ``revoke-all`` route).
        """
        raise NotImplementedError


class SqlSessionStore(SessionStore):
    """The ``auth_sessions`` table as a :class:`SessionStore`.

    Args:
        session_factory: an ``async_sessionmaker`` or a zero-arg callable
            returning one (sync or async), so a store can be built before the app
            lifecycle is entered — the same session source shape
            :class:`~resourcey.auth.auth_rbac_store.SqlRbacStore` takes.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | Any) -> None:
        self._session_factory = session_factory
        # Probed on first query and cached: construction cannot check a schema
        # that may not be connected yet.
        self._password_cutoff: bool | None = None

    async def create(
        self,
        user_id: UUID,
        *,
        expires_at: datetime,
        amr: Sequence[str] = (),
        user_agent: str | None = None,
        ip: str | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> StoredSession:
        """Insert the row: ``created_at`` and ``last_seen_at`` are the same instant."""
        now = utc_now()
        row = AuthSession(
            user_id=user_id,
            amr=list(amr),
            user_agent=user_agent,
            ip=ip,
            created_at=now,
            last_seen_at=now,
            expires_at=expires_at,
        )
        async with self._session(ctx) as session:
            session.add(row)
            await session.flush()
            return _record(row)

    async def get(
        self, sid: UUID, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> StoredSession | None:
        """The live session, in one lookup: not revoked, not expired, not pre-password-change."""
        async with self._session(ctx) as session:
            stmt = (await self._live(session)).where(AuthSession.id == sid)
            row = (await session.scalars(stmt)).first()
            # Recorded inside the scope: a committed-and-closed row is detached,
            # and ``expire_on_commit=True`` (the default) would raise on read.
            return None if row is None else _record(row)

    async def touch(
        self, sid: UUID, seen_at: datetime, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> None:
        """Move ``last_seen_at`` forward. The caller decides how often (see the interval)."""
        stmt = update(AuthSession).where(AuthSession.id == sid).values(last_seen_at=seen_at)
        async with self._session(ctx) as session:
            await session.execute(stmt)

    async def list_for_user(
        self, user_id: UUID, *, ctx: MutableMapping[Any, Any] | None = None
    ) -> list[StoredSession]:
        """The principal's live sessions, newest first.

        Dead rows are omitted: the point of the screen is "what can act right
        now", and a revoked row is not a session any more.
        """
        async with self._session(ctx) as session:
            stmt = (await self._live(session)).where(AuthSession.user_id == user_id)
            rows = (await session.scalars(stmt.order_by(AuthSession.created_at.desc()))).all()
            # Inside the scope: ``_record`` touches every column, which a detached
            # row refuses once the session is closed.
            return [_record(row) for row in rows]

    async def _live(self, session: AsyncSession) -> Select[tuple[AuthSession]]:
        """The predicate a **usable** session satisfies.

        Not revoked, not expired, and — when the principal table carries the
        column — not minted before the user's last password change. The password
        comparison is an outer join, so a session whose user row has gone (a
        deleted account) is still evaluated on its own columns; the missing row is
        ``principal_is_active``'s problem, not this one's.
        """
        now = utc_now()
        if not await self._has_password_cutoff(session):
            return select(AuthSession).where(
                AuthSession.revoked_at.is_(None), AuthSession.expires_at > now
            )
        return (
            select(AuthSession)
            .outerjoin(User, User.id == AuthSession.user_id)
            .where(
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
                or_(
                    User.password_changed_at.is_(None),
                    AuthSession.created_at >= User.password_changed_at,
                ),
            )
        )

    async def _has_password_cutoff(self, session: AsyncSession) -> bool:
        """Whether the principal table carries ``password_changed_at``, probed once.

        An app whose principal table predates the column (or is not named
        ``users``) must still authenticate: the store degrades to the two
        conditions it can evaluate instead of raising on every request. The
        password-change rule then simply does not apply — say so at startup, so it
        is a known gap rather than a silent one.
        """
        if self._password_cutoff is None:
            self._password_cutoff = await _column_exists(
                session, User.__tablename__, "password_changed_at"
            )
            if not self._password_cutoff:
                logger.warning(
                    "The %s table has no password_changed_at column: sessions minted "
                    "before a password change will not be rejected",
                    User.__tablename__,
                )
        return self._password_cutoff

    async def revoke(
        self,
        sid: UUID,
        *,
        user_id: UUID | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> bool:
        """Revoke one live row, optionally only if ``user_id`` owns it.

        Filters on ``revoked_at`` alone, deliberately: revoking a row that has
        already expired still reports ``True`` (the intent — "stop this session" —
        is satisfied), even though :meth:`list_for_user` no longer shows it. The
        alternative, a ``404`` for an expired session, would be a stranger answer
        to the same request.
        """
        stmt = update(AuthSession).where(AuthSession.id == sid, AuthSession.revoked_at.is_(None))
        if user_id is not None:
            stmt = stmt.where(AuthSession.user_id == user_id)
        async with self._session(ctx) as session:
            result = await session.execute(stmt.values(revoked_at=utc_now()))
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def revoke_all(
        self,
        user_id: UUID,
        *,
        except_sid: UUID | None = None,
        ctx: MutableMapping[Any, Any] | None = None,
    ) -> int:
        """Revoke every live row of ``user_id`` but ``except_sid``, in one statement."""
        stmt = update(AuthSession).where(
            AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)
        )
        if except_sid is not None:
            stmt = stmt.where(AuthSession.id != except_sid)
        async with self._session(ctx) as session:
            result = await session.execute(stmt.values(revoked_at=utc_now()))
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Storage plumbing
    # ------------------------------------------------------------------

    async def _maker(self) -> async_sessionmaker[AsyncSession]:
        """Resolve the session source, which may only be callable after startup."""
        return await resolve_session_maker(self._session_factory)

    @asynccontextmanager
    async def _session(self, ctx: MutableMapping[Any, Any] | None) -> AsyncIterator[AsyncSession]:
        """A session for this storage: one already in ``ctx``, else one we own.

        ``storage_key`` names the storage per *connection*, so a session in
        ``ctx`` is adopted only when it addresses the same storage — the rule
        every backend service follows, which is what keeps a request from opening
        a second connection to a database it already holds.
        """
        maker = await self._maker()
        key = storage_key("sql", sql_storage_identity(maker))
        borrowed = ctx.get(key) if ctx is not None else None
        if borrowed is not None:
            yield cast(AsyncSession, borrowed)
            return
        session = maker()
        if ctx is not None:
            ctx[key] = session
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
        finally:
            await session.close()
            if ctx is not None:
                ctx.pop(key, None)


async def _column_exists(session: AsyncSession, table: str, column: str) -> bool:
    """Whether ``table.column`` exists in the connected database (``False`` on doubt)."""

    def _probe(connection: Any) -> bool:
        inspector = sa_inspect(connection)
        if not inspector.has_table(table):
            return False
        return any(col["name"] == column for col in inspector.get_columns(table))

    try:
        return await (await session.connection()).run_sync(_probe)
    except Exception:
        # A catalog that cannot answer (an exotic dialect, a permission gap) must
        # not deny every request: degrade to the conditions we know.
        return False


def _record(row: AuthSession) -> StoredSession:
    """A row as the backend-neutral record (SQLite hands back naive datetimes)."""
    return StoredSession(
        id=row.id,
        user_id=row.user_id,
        created_at=_as_utc(row.created_at),
        last_seen_at=_as_utc(row.last_seen_at),
        expires_at=_as_utc(row.expires_at),
        revoked_at=_as_utc(row.revoked_at) if row.revoked_at is not None else None,
        amr=tuple(row.amr or ()),
        user_agent=row.user_agent,
        ip=row.ip,
    )


def _as_utc(value: datetime) -> datetime:
    """Interpret a naive datetime (a SQLite round-trip) as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def register_session_routes(
    app_or_router: FastAPI | APIRouter,
    *,
    authenticator: Authenticator,
    session_store: SessionStore,
    path: str = DEFAULT_SESSIONS_PATH,
    prefix: str = "",
) -> APIRouter:
    """Mount the caller-scoped session routes on ``app_or_router``.

    ``GET`` lists the acting principal's live sessions (the current one flagged),
    ``DELETE`` revokes one, and ``POST .../revoke-all`` kills the rest. Every route
    reads the principal from the **credential** and only ever touches rows it
    owns, so a client-named user id is not part of the surface. Mounted after
    ``create_app``, like ``me``: a session is not one of the eight ``Action``
    members.
    """
    dependency = required_principal(authenticator)
    router = APIRouter(tags=["Auth"])
    base = "/" + path.strip("/")

    async def list_sessions(
        request: Request,
        principal: Principal = Depends(dependency),  # noqa: B008
    ) -> dict[str, Any]:
        ctx = request_ctx(request)
        current = session_id_from_claims(principal.claims)
        rows = await session_store.list_for_user(_acting_id(principal, "list"), ctx=ctx)
        return {"sessions": [_session_body(row, current) for row in rows]}

    async def revoke_all_sessions(
        request: Request,
        principal: Principal = Depends(dependency),  # noqa: B008
    ) -> dict[str, Any]:
        revoked = await session_store.revoke_all(
            _acting_id(principal, "revoke_all"),
            except_sid=session_id_from_claims(principal.claims),
            ctx=request_ctx(request),
        )
        return {"revoked": revoked}

    async def revoke_session(
        session_id: UUID,
        request: Request,
        principal: Principal = Depends(dependency),  # noqa: B008
    ) -> dict[str, Any]:
        owner = _acting_id(principal, "revoke")
        if not await session_store.revoke(session_id, user_id=owner, ctx=request_ctx(request)):
            # "Not yours" and "not there" are the same answer: existence must not leak.
            raise NotFoundError(session_id)
        return {"id": str(session_id), "revoked": True}

    list_sessions.__name__ = "list_sessions"
    revoke_all_sessions.__name__ = "revoke_all_sessions"
    revoke_session.__name__ = "revoke_session"

    _route(
        router,
        base,
        "GET",
        list_sessions,
        summary="List the caller's sessions",
        description="The acting principal's live sessions, newest first, with the current one flagged.",
    )
    _route(
        router,
        base + "/revoke-all",
        "POST",
        revoke_all_sessions,
        summary="Revoke the caller's other sessions",
        description=(
            "Revoke every live session of the acting principal except the one making "
            "this request. Returns how many were revoked."
        ),
    )
    _route(
        router,
        base + "/{session_id}",
        "DELETE",
        revoke_session,
        summary="Revoke one of the caller's sessions",
        description="Revoke one session the acting principal owns (its own is allowed).",
    )

    app_or_router.include_router(router, prefix="" if prefix == "/" else prefix)
    return router


def _acting_id(principal: Principal, action: str) -> UUID:
    """The acting principal's id, or a ``403`` for a principal that has none."""
    if principal.id is None:
        raise ForbiddenError("sessions", action)
    return principal.id


def _session_body(row: StoredSession, current: UUID | None) -> dict[str, Any]:
    """One session as the route reports it (``amr`` is a list on the wire)."""
    return {
        "id": str(row.id),
        "created_at": row.created_at,
        "last_seen_at": row.last_seen_at,
        "expires_at": row.expires_at,
        "amr": list(row.amr),
        "user_agent": row.user_agent,
        "ip": row.ip,
        "current": row.id == current,
    }


def _route(
    router: APIRouter,
    path: str,
    method: str,
    handler: Any,
    *,
    summary: str,
    description: str,
) -> None:
    """Add a route unless one already exists at that path + method (escape hatch)."""
    existing = {
        (getattr(route, "path", None), m)
        for route in router.routes
        for m in getattr(route, "methods", set())
    }
    if (path, method) in existing:
        return
    router.add_api_route(
        path,
        handler,
        methods=[method],
        summary=summary,
        description=description,
        status_code=status.HTTP_200_OK,
        name=handler.__name__,
    )
