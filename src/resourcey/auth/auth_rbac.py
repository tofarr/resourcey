"""The stored RBAC resource set and its ORM models (issue #133, Part 3 of the auth roadmap).

Parts 1 (#131) and 2 (#132) made the principal and the role vocabulary exist and
centralized ``Principal -> Policy``. This is the **store-backed** rung: real,
server-authoritative ``User`` / ``Group`` / ``GroupUser`` / ``Role`` /
``GroupRole`` / ``RolePermission`` rows, resolved per request by
:class:`~resourcey.auth.auth_rbac_resolver.RbacPolicyResolver`.

The workflow is **model-first**, like every SQL resource: the ORM models here are
the schema of record and the framework infers the DTO from them.

Tables
------
* ``users`` — the local account, with an optional profile (names, avatar
  pointer, verified-at).
* ``groups`` / ``group_users`` — a named grouping and its membership.
* ``roles`` / ``group_roles`` — a named role and its assignment to a group.
* ``user_roles`` — a role granted **directly** to a user, with no group in
  between (issue #236). The store unions both routes.
* ``role_permissions`` — the core RBAC unit: a ``resource`` name + a serialized
  :class:`~resourcey.auth.auth_policy.Policy` stored as JSON.
* ``resource_acls`` — the **materialized ACL** escape hatch for a genuinely
  unbounded set of per-object grants. Prefer a broad role rule; this table decays
  and is invalidation-sensitive.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.auth.auth_policy import Policy
from resourcey.core.dto import DtoField
from resourcey.core.resource import Resource
from resourcey.sql.sql_resource import SqlResource


def policy_to_json(policy: Policy) -> dict[str, Any]:
    """A stored policy as a JSON-safe dict for the ``role_permissions`` column.

    A policy's ``UUID`` fields must become strings; pydantic coerces them back
    on the read path.
    """
    return cast(dict[str, Any], json.loads(policy.model_dump_json()))


def utc_now() -> datetime:
    """Default factory for the RBAC timestamp columns."""
    return datetime.now(UTC)


# ``user_roles.user_id`` is the grant's *subject*, which the owner-name
# convention would drop from the create request — and then a grant could not be
# POSTed at all. Opting back in is safe here: creating a grant is itself an
# admin permission, so the caller may already choose whose roles to write. The
# subject is immutable once written.
USER_ID_FIELD = DtoField(in_update_request=False)

# ``user_roles.granted_by`` is an audit trail, so it never comes from the client.
GRANTED_BY_FIELD = DtoField(in_create_request=False, in_update_request=False)


class RbacBase(DeclarativeBase):
    """The declarative base owning the RBAC tables (an app points Alembic at it)."""


class User(RbacBase):
    """A local account. The principal a credential's ``user_id`` / ``sub`` names.

    The profile columns are all optional: a deployment that needs only an
    identity leaves them ``NULL``, and ``/me`` **omits** a claim whose column is
    ``NULL`` rather than emitting ``null``.

    ``display_name`` is stored, never derived — "first + last, else username" is
    a product rule, so the app computes the fallback when it writes the row.
    ``avatar_file_key`` is a **pointer**, not bytes, so the auth layer grows no
    filestore dependency: the app owns the upload and the route.

    Subclass it to add columns; the resolver depends only on ``id``.
    """

    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    first_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Left unindexed on purpose: whether a profile is searched by name is the
    # app's call, and it can add an index in its own migration.
    display_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    avatar_file_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    avatar_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Read by ``principal_is_active`` when a service is built with
    # ``user_resource=``, so a disabled account is rejected.
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Set by the app when the credential changes. A server-side session created
    # before it is dead (``SqlSessionStore``), so one comparison beats a bulk
    # revoke and survives a write that was lost (issue #237).
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Group(RbacBase):
    """A named grouping of users."""

    __tablename__ = "groups"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class GroupUser(RbacBase):
    """Group membership: ``user_id`` is a member of ``group_id``."""

    __tablename__ = "group_users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Role(RbacBase):
    """A named role — the stored counterpart of Part 2's app-level role strings."""

    __tablename__ = "roles"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class GroupRole(RbacBase):
    """Role assignment: ``role_id`` is granted to ``group_id``."""

    __tablename__ = "group_roles"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    role_id: Mapped[UUID] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class UserRole(RbacBase):
    """A role granted **directly** to a user.

    Roles reach a principal two ways and the store unions them: through a group
    (``group_users`` → ``group_roles``) and through this table. Storing a role on
    the user is the common shape — it needs no group whose only member is that
    user, which would pollute the group namespace and make ``groups_for()`` return
    meaningless sets.

    Both routes are strictly **additive**: there is no deny, so a direct grant and
    a group role can never conflict.

    The natural key is ``(user_id, role_id)``, enforced as a unique constraint
    rather than a composite primary key: the REST surface addresses a row by one
    identifier (``GET`` / ``PATCH`` / ``DELETE`` by id), so a composite key would
    make ``user_id`` that identifier — deleting one grant would then delete every
    direct grant the user holds. The unique constraint mirrors
    ``ExternalIdentity``.
    """

    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", name="uq_user_role"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # No index of its own: ``uq_user_role`` already indexes ``user_id`` as its
    # leading column, which is the lookup ``held_role_ids`` performs.
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        info={"dto_field": USER_ID_FIELD},
    )
    role_id: Mapped[UUID] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), index=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Who granted it: an audit trail, so it is never taken from the request — the
    # app stamps it when it writes the row. Nullable, so a seeded / system grant
    # names no granting principal.
    granted_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        info={"dto_field": GRANTED_BY_FIELD},
    )


class RolePermission(RbacBase):
    """The core RBAC unit: a ``resource`` name + a serialized ``Policy``.

    At request time the resolver fetches every row matching the principal's
    roles *and the target resource*, deserializes each policy, and OR-combines
    them (the union model — no deny-wins override; an empty set is fail-closed).
    """

    __tablename__ = "role_permissions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    role_id: Mapped[UUID] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"), index=True)
    resource: Mapped[str] = mapped_column(String(128), index=True)
    # ``JSONB`` on PostgreSQL because ``SELECT DISTINCT permission`` needs an
    # equality operator plain ``json`` does not have.
    permission: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class ResourceAcl(RbacBase):
    """A materialized per-object grant, keyed by ``(principal_id, resource_name)``.

    The escape hatch for a genuinely unbounded set of per-object grants, where
    the permission is evaluated as a join / subquery so the grants never enter
    Python. This table is derived data: a second cache to maintain on write, and
    it inherits the credential-threshold staleness. Prefer a broad role rule
    ("everything I own") whenever possible.
    """

    __tablename__ = "resource_acls"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    principal_id: Mapped[UUID] = mapped_column(index=True)
    resource_name: Mapped[str] = mapped_column(String(128), index=True)
    resource_id: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AuthSession(RbacBase):
    """A server-side session: the revocation source of truth (issue #237).

    ``CookieAuthenticator`` used to trust its JWE until ``exp``, so "log out
    everywhere", "revoke this device" and "invalidate sessions on password
    change" were inexpressible. Each minted session now has a row here, keyed by
    the ``sid`` claim in the cookie; :class:`~resourcey.auth.auth_session.SqlSessionStore`
    is the only place that reads or writes it. The cookie's ``exp`` stays the
    hard cap — this row can only end a session earlier.

    It lives on :class:`RbacBase` so an app's single Alembic history (and
    ``RbacBase.metadata``) picks it up; it is **not** in :data:`RBAC_MODELS`,
    because a session is served by ``register_session_routes`` scoped to the
    acting principal, never as a general REST collection.

    ``password_changed_at`` on :class:`User` is the one-comparison alternative to
    a bulk revoke: a session whose ``created_at`` predates it is dead without
    anything having to be written here.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    amr: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    """The authentication methods that produced this session (``pwd``, ``oauth`` …).

    Reported on the account-security screen; never a decision input.
    """
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    """Written at most once per interval, not on every request (see ``touch``)."""
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Public aliases so a caller imports the model by its resource name.
RBAC_MODELS: tuple[type[Any], ...] = (
    User,
    Group,
    GroupUser,
    Role,
    GroupRole,
    UserRole,
    RolePermission,
    ResourceAcl,
)


def rbac_resources(
    *,
    session_factory: Any = None,
    session_manager: Any = None,
    name: str | None = None,
) -> list[Resource[Any, Any]]:
    """The full RBAC resource set, wired to one session source.

    Each model is served by a plain ``SqlResource``, so the whole set can be
    seeded / administered over REST. An app that hides an internal table
    registers a narrowing ``ResourceView`` instead.
    """
    return [
        SqlResource(
            model,
            session_factory=session_factory,
            session_manager=session_manager,
            name=name,
        )
        for model in RBAC_MODELS
    ]


def rbac_resource_paths() -> tuple[str, ...]:
    """The REST paths :func:`rbac_resources` serves, in the same order.

    A role grant that names every path stays in sync with the served surface.
    """
    return tuple(SqlResource(model).get_resource_path() for model in RBAC_MODELS)
