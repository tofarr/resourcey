"""Full-RBAC example app entry point (issue #133, Part 3 of the auth roadmap).

Builds on the simple-roles example (04) and replaces its **app-level, credential-
carried** role vocabulary with a **store**: real ``users`` / ``groups`` /
``group_users`` / ``roles`` / ``group_roles`` / ``user_roles`` /
``role_permissions`` tables, and a
:class:`~resourcey.auth.auth_rbac_resolver.RbacPolicyResolver` that resolves a
request's principal through **role → permission** *per request* — where a role
reaches the user through a group it is in, or granted to it directly.

The credential (an API key) carries only the principal's ``user_id``; the roles,
groups and permissions all live in the store, so a membership change takes effect
without re-issuing the credential (bounded by the resolver's optional
``cache_ttl`` / the credential's validation threshold).

The keys are store-backed too (``api_keys``, digest only), seeded alongside the
users they name, and the authenticator is given a ``user_resource`` so a key
pointing at a user that does not exist is a ``401`` rather than a credential that
validly resolves to no permission at all.

The board has the same asymmetry as example 04:

* ``threads`` — a shared board: ``viewer`` reads it, ``admin`` reads/writes.
* ``messages`` — owned by ``author_id``: ``admin`` full access, ``viewer``
  read-all, ``author`` own-rows-only. A principal holding **two roles** unions
  their grants: read all of ``messages`` but update / delete only its own rows.

``RolePermission`` rows are the core RBAC unit — a ``resource`` name plus a
serialized :class:`~resourcey.auth.auth_policy.Policy`. Multiple matching
policies are OR-combined (the union model — a ``DenyAll`` never overrides a
grant; an empty set is fail-closed).

Run with::

    uvicorn full_rbac.app:app --env-file .env

Note the ``--env-file``: the framework does no ``.env`` loading of its own.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import FastAPI

from full_rbac.message import MessageResource
from full_rbac.models import Message, Thread
from resourcey.auth.auth_api_key import ApiKeyAuthenticator
from resourcey.auth.auth_api_key_resource import (
    stored_api_key_resource,
    stored_api_key_view,
)
from resourcey.auth.auth_authorized_dependency import AuthorizedDependencyBuilder
from resourcey.auth.auth_me_routes import register_me_routes
from resourcey.auth.auth_policy import AllowAll, Owner, ReadOnly
from resourcey.auth.auth_rbac import User, rbac_resource_paths, rbac_resources
from resourcey.auth.auth_rbac_resolver import RbacPolicyResolver, rbac_role_resolver
from resourcey.auth.auth_rbac_store import SqlRbacStore
from resourcey.core.manifest import Manifest
from resourcey.core.resource import Resource
from resourcey.http.app import create_app
from resourcey.sql.session_manager import SqlSessionManager
from resourcey.sql.sql_config import SqlConfig
from resourcey.sql.sql_resource import SqlResource

# The stored role names. Stored as plain strings (the ``roles`` table's ``name``
# column), unlike example 04's per-app ``StrEnum`` — a store is server-authoritative,
# so the vocabulary lives in the data, not in the app code.
ADMIN = "admin"
VIEWER = "viewer"
AUTHOR = "author"
DENIED = "denied"

# The REST paths the RBAC resource set is served at, derived from the same
# ``rbac_resources`` builder so a grant can never drift from the served surface.
RBAC_RESOURCE_PATHS: tuple[str, ...] = rbac_resource_paths()

# The API-key resource's path. It is not part of ``rbac_resources`` (the key
# table is its own model set), so the admin grant names it explicitly. Pinned
# against ``stored_api_key_resource``'s default by a smoke test rather than
# derived here, because building a resource resolves the encryption service.
API_KEY_PATH = "api-keys"

# The permission rules, as (role, resource) -> policy. Seeding writes these into
# ``role_permissions``; the resolver reads them back per request.
#
# Note the resource-scoping: each rule names ONE resource, so a role's grant on
# ``threads`` says nothing about ``messages``.
ROLE_PERMISSIONS: dict[tuple[str, str], Any] = {
    (ADMIN, "threads"): AllowAll(),
    (ADMIN, "messages"): AllowAll(),
    # The admin also administers the RBAC tables themselves. ``rbac_resources``
    # serves each table under its own path, so an admin grant names each one.
    **{(ADMIN, path): AllowAll() for path in RBAC_RESOURCE_PATHS},
    # The key table is a **privilege-assignment surface** (a writable ``roles``
    # field grants access), so only the admin may touch it.
    (ADMIN, API_KEY_PATH): AllowAll(),
    (VIEWER, "threads"): ReadOnly(),
    (VIEWER, "messages"): ReadOnly(),
    (AUTHOR, "threads"): ReadOnly(),
    (AUTHOR, "messages"): Owner(owner_field="author_id"),
}


def build_auth(
    session_manager: SqlSessionManager,
    *,
    cache_ttl_seconds: float | None = None,
) -> tuple[AuthorizedDependencyBuilder, Resource[Any, Any], SqlRbacStore]:
    """The store-backed RBAC builder, the exposed key view, and the store.

    The builder authenticates with a **stored** API key (bound to its ``user_id``)
    and resolves policies through
    :class:`~resourcey.auth.auth_rbac_resolver.RbacPolicyResolver`, backed by the
    same database the board uses.

    The authenticator is given a ``user_resource``, so a key whose user row is
    missing or disabled is a ``401``. Without it a key bound to a nonexistent
    user would authenticate and then resolve to no policies at all — a valid
    credential that silently sees nothing.

    ``cache_ttl_seconds`` is the explicit freshness knob: ``None`` (the default)
    resolves the store on **every** request, so a membership change is immediate;
    a positive value bounds staleness (a change is honoured within that window).

    The store is returned because the ``me`` endpoint asks it a second question —
    which roles the caller holds — that the credential cannot answer here.
    """
    key_inner: Resource[Any, Any] = stored_api_key_resource(session_manager=session_manager)
    user_resource = SqlResource(User, session_manager=session_manager)
    store = SqlRbacStore(manager_session_source(session_manager))
    resolver_kwargs: dict[str, Any] = {"store": store}
    if cache_ttl_seconds is not None:
        resolver_kwargs["cache_ttl"] = timedelta(seconds=cache_ttl_seconds)
    resolver = RbacPolicyResolver(**resolver_kwargs)
    builder = AuthorizedDependencyBuilder(
        authenticator=ApiKeyAuthenticator(key_resource=key_inner, user_resource=user_resource),
        policy_resolver=resolver,
    )
    return builder, stored_api_key_view(key_inner), store


def manager_session_source(manager: SqlSessionManager) -> Any:
    """A session source that resolves the manager's maker on each use.

    ``SqlSessionManager`` builds engines lazily and only hands out makers once
    entered (via the manifest lifecycle), so the store cannot hold a maker at
    construction time. Returning the *coroutine* per use lets the store await it,
    and the manager's own caching makes that a cheap lookup after the first.
    """

    async def source() -> Any:
        return await manager.get_session_maker()

    return source


APP_TITLE = "Resourcey Example 05 — Full RBAC"
APP_DESCRIPTION = """\
The message board secured by stored RBAC: users, groups, roles, and permissions
are tables, and each request's grant is resolved through role → permission — a
role held through a group or granted directly to the user. API keys live in the
store too (digest only), so revoking one is a row change.

Use the "Authorize" button with an admin, author, viewer, or ungranted key from
the seed to see the same board through different grants.
"""


def build_app(
    *,
    session_manager: SqlSessionManager | None = None,
    cache_ttl_seconds: float | None = None,
) -> tuple[Manifest, FastAPI]:
    """Build the manifest + FastAPI app.

    A factory so tests can inject their own ``session_manager`` (isolated
    database) or ``cache_ttl_seconds``. The store-backed RBAC builder is always
    wired here, so every app this factory returns is authenticated and resolved
    against the store — including its API keys.
    """
    manager = session_manager or SqlSessionManager(SqlConfig.get_instance())
    builder, key_view, store = build_auth(manager, cache_ttl_seconds=cache_ttl_seconds)

    resources: list[Resource[Any, Any]] = [
        SqlResource(Thread, session_manager=manager),
        MessageResource(Message, session_manager=manager),
        key_view,
    ]
    # The full RBAC resource set (model-first over the RBAC tables), served over
    # the ordinary surface. Access is itself governed by the resolver, so an
    # app-wide admin grant is seeded for the admin role.
    resources.extend(rbac_resources(session_manager=manager))

    manifest = Manifest(resources=resources, managers=[manager])
    app = create_app(
        manifest,
        title=APP_TITLE,
        description=APP_DESCRIPTION,
        dependency_builder=builder,
    )
    # The `me` endpoint (issue #150) exposes the authenticated principal in the
    # OIDC UserInfo shape. It reads the caller's own `users` row directly (not
    # through the `users` policy, whose surface here is admin-only), enriching
    # the body with the stored email / username. The credential carries no roles
    # under this rung, so the store-backed role resolver supplies them (issue
    # #235) — otherwise `me` would report `roles: []` for a user who has roles.
    me_user_resource = SqlResource(User, session_manager=manager)
    register_me_routes(
        app,
        authenticator=builder.authenticator,
        user_resource=me_user_resource,
        role_resolver=rbac_role_resolver(store),
    )
    return manifest, app


manifest, app = build_app()
