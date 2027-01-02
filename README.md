# resourcey

A resource-oriented Python web framework built on FastAPI, SQLAlchemy, and
Alembic — **progressive enhancement with escape hatches to the underlying
stack.**

## Installation

```bash
pip install resourcey
```

```bash
uv add resourcey
```

Optional extras pull in a driver for the parts you use:

| Extra | Adds | For |
|---|---|---|
| `resourcey[mongodb]` | `motor` | the Mongo backend |
| `resourcey[s3]` | `boto3` | the S3 file-store medium |
| `resourcey[redis]` | `redis` | `RedisTrigger` / `RedisChannel` |
| `resourcey[webhooks]` | `httpx` | `WebhookTrigger` |
| `resourcey[dev]` | pytest, ruff, mypy, test drivers | working on `resourcey` itself |

## Why?

Most web frameworks either hide the database entirely or make you wire every
layer by hand. `resourcey` takes a middle path: you declare a **resource**
with enough metadata to describe how it should be stored, validated, and
exposed, and the framework generates a service for you. When the abstraction
gets in the way, you drop back a rung — to FastAPI, SQLAlchemy, or Alembic —
and nothing breaks.

The guiding principles:

* **Resource-oriented.** A resource is the central unit. Define it once — for
  SQL, by declaring your SQLAlchemy model — and derive the DTO, the REST
  models, the service, and the permission checks from that single declaration.
* **Progressive enhancement.** Each layer is opt-in. Use the generated
  service, or write your own route that calls the repository directly, or
  query SQLAlchemy yourself. The layers compose; they don't trap you.
* **Escape hatches.** FastAPI, SQLAlchemy, and Alembic are first-class
  citizens, not implementation details. You can always reach them.

## What a resource gives you

Declaring a resource produces:

* **A REST service** exposing the standard actions:
  `create`, `read`, `update`, `delete`, `search`, `count`, `batch_read`, plus one
  app-level `POST /batch-edit` spanning every resource.
* **Pydantic models** for request/response validation, projected from the
  resource's DTO declaration — create / update / read / search shapes, never
  hand-written.
* **Persistence**, from whichever backend you declared it against. For SQL the
  workflow is **model-first**: your SQLAlchemy model is the schema of record and
  the DTO is inferred from it, so the mapping you already write stays
  authoritative (and Alembic autogenerates from that same metadata). The Mongo
  and list backends are DTO-first, since they have no schema of record.
* **Search filtering** — `search` and `count` accept `<field>__<op>` query
  params (`?title__contains=ali&id__gt=5`). A field is filterable exactly when
  the read model exposes it, so a hidden field is rejected `400`; a resource can
  declare a richer filter via `get_search_filter_type`. Filters lower to a
  storage-agnostic tree and are pushed down per backend. An unconvertible
  filter fails loudly rather than matching everything; a resource may opt into
  an in-memory fallback for reads (`allow_filter_iteration`), but writes refuse
  it because a write's condition must be evaluated by the write itself. The
  pushdown is an ordered list of rule converters, so a resource can add a node
  type of its own — including one that filters on a related table through
  `EXISTS` — by overriding `get_filter_rules`, which covers writes too.
* **Sorting and cursor paging** — `?sort=<field>&desc=true` over any sortable
  (i.e. readable) field, with opaque keyset cursors instead of `offset`.
* **Caching** — an `ETag` / `Last-Modified` strategy chosen from the resource's
  shape, marked `private` whenever a response is caller-scoped.
* **Authorization** — pluggable `Policy` rules reduce a principal to a
  per-action filter: API-key / cookie authentication, per-app roles, and a
  stored users / groups / roles RBAC store.

## Storage backends

A resource is declared against one of three backends; the action contract,
paging, sort, filters, and cache headers are identical across all three.

| Backend | Base class | Storage |
|---|---|---|
| SQL | `resourcey.sql.sql_resource.SqlResource` | SQLAlchemy 2 (async) table |
| Mongo | `resourcey.mongo.mongo_resource.MongoResource` | an async `motor` collection |
| List | `resourcey.list.list_resource.ListResource` | an in-process list of Pydantic objects |

(There are no `__init__.py` re-exports, so import from the module that defines
the class — `from resourcey.sql.sql_resource import SqlResource`.)

A **list-backed** resource is read-only: it narrows its actions to
`read` / `search` / `count` / `batch_read` and serves data already modelled as
Pydantic objects (country codes, feature flags, catalog entries) without
copying it into a table. Because the objects already exist as Pydantic models,
there is no schema generation — the model is projected onto the DTO the REST
shapes derive from, and (being read-only) there is no create/update model and
no columns. The list *is* the storage, so there is no table and no migration.

```python
from pydantic import BaseModel

from resourcey.core.manifest import Manifest
from resourcey.list.list_resource import ListResource


class Country(BaseModel):
    id: str
    name: str
    iso3: str


countries = [
    Country(id="us", name="United States", iso3="USA"),
    Country(id="ca", name="Canada", iso3="CAN"),
]
resource = ListResource(countries, path="countries")

manifest = Manifest(resources=(resource,))
```

That manifest serves `GET /countries` (search), `GET /countries/count`,
`GET /countries/batch-read`, and `GET /countries/{id}` — and nothing else: a
write route is never mounted, so a `POST` is a `405`.

`defensive=True` is the default: every object the resource outputs is a deep
copy of the stored object, so a caller cannot mutate the served collection
through a result. Pass `defensive=False` to serve the stored objects directly.

## The `core` package — DTO, Resource, Service, Manifest

`src/resourcey/core/` is a deliberately minimal package that states the
architecture in terms of a **DTO**, a **Resource**, a **Service**, and a
**Manifest**. It is the foundation every backend and transport layer is built
on.

The split separates **the DTO** (the data object you work with internally) from
**the six REST models** (the wire shapes), which the older code entangled, and
does away with six hand-written models per resource — those are now *derived*.

Here is a whole manifest against the SQL backend — the ORM models are the only
declarations:

```python
from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from resourcey.core.manifest import Manifest
from resourcey.sql.sql_resource import SqlResource


class Base(DeclarativeBase):
    pass


class Thread(Base):
    __tablename__ = "threads"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("threads.id"))
    body: Mapped[str]


manifest = Manifest(resources=(SqlResource(Thread), SqlResource(Message)))
```

From those two classes `create_app(manifest)` serves `POST /threads` and
`GET /threads` (search), `GET|PATCH|DELETE /threads/{id}`, `GET /threads/count`,
and `GET /threads/batch-read` — and the same set for `messages` — plus
`POST /batch-edit`, which spans both resources, and the OpenAPI docs.

`POST /batch-edit` takes one ordered list of `create` / `update` / `delete`
nodes, each naming its target resource, and answers with a positionally aligned
list. Nodes apply in the order given, so a later node sees an earlier node's
write. The first failure aborts the batch; rollback is best effort, holding
wherever the backend provides a shared transaction (SQL resources on one
session factory roll back together). It is mounted by default — pass
`create_app(manifest, batch_edit=False)` to turn it off, or
`batch_edit_path="/ops/edits"` to move it. The node count is capped by
`batch_edit_max_edits`, which defaults to `RequestLimitsConfig.max_batch_edits`
(`APP_MAX_BATCH_EDITS`, 100). A resource opts out by declaring no write action,
and a hidden resource is never reachable through it. It is the **only** batch
write surface: there is no per-resource `/batch-edit`, and each node is
authorized against its own singular action.

SQLAlchemy is the schema of record: the DTO and the six REST models are
inferred from the ORM model, so a developer keeps the mapping they already
write. The Mongo backend is DTO-first instead (there is no schema of record);
see its section below.

The five files:

* **`dto.py`** — a `DTO` is a plain declaration class (not a Pydantic model).
  Fields carry ordinary Pydantic annotations plus a `DtoField` describing how
  each projects into the six REST shapes via six `in_*` flags
  (`in_create_request`, `in_create_response`, `in_update_request`,
  `in_update_response`, `in_read_response`, `in_search_response` — all default
  `True`, superseding the older `creatable` / `updatable` / `readable` triple).
  Tag a field with `Annotated[T, DtoField(...)]` — the canonical Pydantic
  mechanism; it keeps the real field type (the assignment form
  `key: str = DtoField(...)` is a type error under `mypy --strict`), and no
  explicit `| Missing` is needed because the generator widens every field
  itself:

  ```python
  class MyStoredKey(DTO):
      id: Annotated[
          UUID,
          DtoField(
              in_create_request=False, in_update_request=False, default_factory_for_create=uuid4
          ),
      ]
      key: Annotated[str, DtoField(in_read_response=False)]
      description: Annotated[str | None, DtoField(default_for_create=None)]
      created_at: Annotated[
          datetime,
          DtoField(
              in_create_request=False, in_update_request=False, default_factory_for_create=utc_now
          ),
      ]
      updated_at: Annotated[
          datetime,
          DtoField(
              in_create_request=False,
              in_update_request=False,
              default_factory_for_create=utc_now,
              default_factory_for_update=utc_now,
          ),
      ]
  ```

  `DtoField` carries **operation-scoped** defaults (`default_for_create` /
  `default_factory_for_create` and `default_for_update` /
  `default_factory_for_update`), whose precedence is *client value → default
  for that operation → `MISSING`*. Create and update do not want the same
  default: an omitted update field with no update default is *left unchanged*
  (PATCH semantics), while an `in_update_request=False` field is always omitted
  and so always takes its update default (the "always overwrite" case — how
  `updated_at` is re-set on every update while `created_at` is written once).
  Optionality is never inferred from the annotation: a nullable field with no
  create default is required on create. `DTO.__init_subclass__` applies the
  `id` / timestamp conventions and wraps every field as `ann | Missing`
  defaulting to `MISSING`, so an omitted field is distinguishable from an
  explicit `None`. The create request carries concrete defaults; the update
  request keeps the `MISSING` sentinel on the wire boundary so an omitted field
  is distinguishable from an explicit `null`, and the route converts a request
  into a DTO through the single sanctioned hop (`request_to_dto`, i.e.
  `model_dump(exclude_unset=True)` + `model_validate`).
  `Missing` is a usable annotation type (it carries a Pydantic core schema and
  serializes to `null`), so `UUID | Missing` validates. The six REST models are
  field-selection projections of the DTO — never hand-written — and the
  one-time-reveal case (`key` in the create response only) is expressible.
  Both `DTO` and `DtoField` carry a free-form `metadata: dict[str, Any]`, a
  general-purpose store for extra data that `core` never reads. A DTO's
  metadata is inherited and merged down the MRO and is not a field; a
  `DtoField`'s metadata is per-field and excluded from equality/hash, so
  differing metadata never churns the derived models.
  `DTO.id_field_name` selects the identifier — `id` by default, overridable
  with the `id_field_name=` class keyword to make another declared field the
  identifier (a natural key). It is validated at declaration time: a name with
  no matching field raises `TypeError`. The identifier is always immutable
  (never in an update request); the conventional `id` is also server-generated
  in the SQL backend and so excluded from create requests, while a custom
  identifier stays client-supplied on create, e.g.
  `class Country(DTO, id_field_name="code")` with a `code: str` field.

* **`resource.py`** — `Resource` is a genuine ABC: every method is abstract, so
  `core` holds no backend behaviour and a backend supplies the whole contract.
  It is generic over the DTO and the identifier type (`Resource[T, K]`).
  `get_service(ctx)` is **async** and takes an optional call-scoped
  `MutableMapping`; awaiting it builds the service (a backend may resolve a
  connection first) and the returned `Service` is the async context manager that
  owns the storage, so the call site is
  `async with await resource.get_service(ctx)`. `get_supported_actions()` is the
  single action declaration (there is no `actions` property), and
  `get_exposed_resource()` composes on top of it — the exposed resource's
  declaration wins outright.
* **`service.py`** — `Service` is generic over the DTO, declares the eight
  actions, and *is* the async context manager; a call before `__aenter__`
  raises clearly. `Action` is the action enum, `Edit` the
  create/update/delete union, and `ForbiddenError` / `NotFoundError` /
  `ServiceError` live here.
* **`errors.py`** — the framework error base `ResourceyError` and the
  storage-neutral errors a backend raises and the transport maps:
  `ResourceyConfigError`, `InvalidInputError`, `UnsupportedFilterError`,
  `ConflictError`.
* **`manifest.py`** — the `Manifest` owns the resource set and its lifecycle
  (it may also own app-lifecycle managers, e.g. a `SqlSessionManager`, entered
  before the resources and exited after them),
  and asserts at construction that every resource's supported actions name only
  real `Action` members (a typo would otherwise silently drop a route).

Storage ownership follows one rule, letting session-per-service and
session-per-operation both live:

> Whoever opens the storage owns its commit and close. A resource that finds
> storage already in `ctx` reuses it and neither commits nor closes it.

`ctx` is a plain `MutableMapping` keyed by module-level sentinels, so a caller
can pre-seed storage (the escape hatch) and every resource in the call adopts
it. `AppContext` (app-scoped) stays a separate concept. HTTP construction
(`create_app`) is deliberately **not** part of `core` — it belongs to the
transport layer, where the per-request service dependency is built through a
configurable `DependencyBuilder` (its default, `OpenDependencyBuilder`, opens
the resource's own service over the request-scoped `ctx` and applies no
authentication). `util` is the bottom layer: an isolation test pins the layer
ranks `util < core < {sql, mongo, list, view, filestore, http, config, cache,
encryption, auth, jobs, tasks, triggers, realtime}`, so no module imports a
higher layer at runtime.

### Configuration — env-driven edges

`core` stays config-free (a service is built from the objects it is handed),
while each env-driven *edge* is a `BaseConfig` block living with what it
configures: `SqlConfig` in `sql/`, `EncryptionKeysConfig` in `encryption/`,
`FileStoreConfig` in `filestore/`, `RealtimeConfig` in `realtime/`,
`ApiKeysConfig` / `IdpConfig` / `SessionCookieConfig` in `auth/`,
`BackgroundTasksConfig` in `tasks/`, `JobsConfig` in `jobs/`. All read the one
process-wide prefix, `APP` by default, so connection `n` is
`APP_SQL_CONNECTIONS_<n>_NAME` / `_URL` / `_PASSWORD` and the key is
`APP_ENCRYPTION_KEY_ID` / `_VALUE` (plus `APP_DECRYPTION_KEYS_<n>_*` for
rotation). An absent encryption key does **not** fall back to a published
value: the framework generates a random per-process key and warns, so sessions,
cursors and encrypted fields do not survive a restart and other workers cannot
read them. `APP_ALLOW_INSECURE_DEFAULT_KEY=true` opts in to the published
`changeme` key for local development only. A partially specified key is a hard
`ResourceyConfigError`.

An app composes the blocks by inheritance and calls the composed config once at
its entry point:

```python
from resourcey.encryption.encryption_config import EncryptionKeysConfig
from resourcey.sql.sql_config import SqlConfig


class AppConfig(SqlConfig, EncryptionKeysConfig):
    """The app's single config object, composed from the framework blocks."""


config = AppConfig.get_instance()  # reads APP_* from os.environ
print(config.generate_env_template())  # a commented .env skeleton, secrets redacted
```

`get_instance()` caches **per class**, so `AppConfig.get_instance()` and
`SqlConfig.get_instance()` are distinct instances whose values agree (both read
the same env namespace). Framework internals resolve their own block;
`SqlResource` uses `get_encryption_service()` / `get_sql_session_manager()` by
default and accepts an explicit `encryption_service=` / `session_factory=` to
override. The framework does no `.env` loading — use `uvicorn --env-file` or a
wrapper script to populate the environment. A pluggable medium or channel is
chosen by name with a `LazyField` (`APP_MEDIUM_CLASS`, `APP_CHANNEL_CLASS`), so
swapping the implementation needs no code change.

### Secrets at rest

A `SecretStr` field is encrypted by the SQL and Mongo backends when written and
decrypted when read, using the process-wide `EncryptionService`. The DTO keeps
the plaintext in a `SecretStr`; a `SELECT *` or a database dump shows only JWE
ciphertext. Three consequences:

* **Not searchable.** Encryption uses a random nonce, so a `SecretStr` field is
  not filterable or sortable (`?api_secret__eq=` and `?sort=api_secret` are
  `400`). *Hash* a value you only need to verify (API keys do this) and *encrypt*
  one you need back later.
* **Size the column.** Ciphertext is about 4/3 of the plaintext plus ~150
  characters.
* **Existing rows.** A stored value that is not ciphertext reads back unchanged
  and is encrypted the next time that field is written. Rotate keys by adding the
  old key to `APP_DECRYPTION_KEYS_<n>_*`.

A resource whose field holds a digest overrides `get_encrypted_fields()` to
exclude it. `ListResource` stores nothing and does not encrypt.

## Stack

| Concern | Tool |
|---|---|
| HTTP | FastAPI |
| Validation | Pydantic v2 |
| ORM | SQLAlchemy 2 (async) |
| Migrations | Alembic |
| Package management | uv |
| Formal specs | Quint |
| Tests | pytest (≥90% coverage enforced) |

## Authorization (users, groups, roles)

`resourcey.auth` secures a resource through two composable seams: an
`Authenticator` (API-key, cookie, and OAuth / OIDC authenticators) that produces
a `Principal`, and a `PolicyResolver` that maps that principal to `Policy` rules.
The built-ins are `AllowAll` / `DenyAll` / `ReadOnly` / `Owner`, with a
per-app role vocabulary (`RolePolicyResolver`) and a store-backed RBAC resolver
(`RbacPolicyResolver`) over `users` / `groups` / `group_users` / `roles` /
`group_roles` / `user_roles` / `role_permissions` / `resource_acls` tables — with
`RbacRoleResolver` answering the narrower "which roles does this principal hold?"
for `me`. An `AuthorizedService` enforces the reduced filter per action: a
denied create is `403`, an out-of-scope read/update/delete is `404`, and a
denied search/count yields an empty page / `0`.

A role reaches a principal **two ways**, and the store unions them: through a
group it is in (`group_users` → `group_roles`), or granted to it directly
(`user_roles`, issue #236). Storing a role on a user needs no group whose only
member is that user. Both routes are strictly additive — there is no deny, so a
direct grant and a group role can never conflict — and `user_roles` is served as
an ordinary REST resource like the rest of the set, with `(user_id, role_id)`
unique.

### Who am I — the `me` endpoint

`register_me_routes(app, authenticator=..., user_resource=..., role_resolver=...)`
(issue #150) mounts `GET` / `POST /me` **after** `create_app`, reading the same
`Authenticator` the app's builder uses, so it works uniformly across the API-key,
cookie, and OAuth methods. The response is an [OIDC UserInfo](https://openid.net/specs/openid-connect-core-1_0.html#UserInfo)
object: `sub` (the caller's internal principal id — always present), plus the
framework's `kind` / `roles` / `scopes` and, for an external-IdP caller,
`external_id`. When a `user_resource` is supplied, the caller's **own** row adds
profile claims — `email`, `preferred_username`, `given_name`, `family_name`,
`name` (the stored `display_name`), `updated_at`, and `email_verified` when
`email_verified_at` is set; an unavailable claim is omitted, never `null`. The
framework never derives a display name, and `picture` is emitted only when the app
passes `picture_url_for(row) -> str | None`, because an OIDC `picture` must be an
absolute URL and the framework has no public base-URL concept.

The route reads that row directly (not through the `users` policy) and can only
ever return the id the credential already proved, so an admin-only `users`
surface does not block a caller from seeing its own `me`.
It is guarded by the **strict** principal dependency: an absent or invalid
credential is a `401` regardless of the builder's posture. See
[`examples/04_simple_roles`](https://github.com/tofarr/resourcey/tree/main/examples/04_simple_roles) / [`07_oauth`](https://github.com/tofarr/resourcey/tree/main/examples/07_oauth).

`roles` is the caller's **effective** roles, which the credential cannot always
answer on its own (issue #235). A credential-carried rung (`RolePolicyResolver`,
the simple-roles examples) puts the roles in the credential, and omitting
`role_resolver` reports exactly those. The store-backed rung's credential — an
API key, a session cookie — carries **none**: the roles live in `groups` /
`role_permissions`, so `me` would report `"roles": []` for a caller that has
roles. Wire the store's companion resolver to answer it:

```python
from resourcey.auth.auth_me_routes import register_me_routes
from resourcey.auth.auth_rbac_resolver import rbac_role_resolver

register_me_routes(
    app,
    authenticator=builder.authenticator,
    user_resource=SqlResource(User, session_manager=manager),
    role_resolver=rbac_role_resolver(store),  # RbacRoleResolver
)
```

The reported set is the credential's roles unioned with the resolver's — both
feed the same authorization decision — resolved per request with no cache, so a
membership change is visible immediately.

### OAuth / OIDC (external identity providers)

The OAuth method (issue #151) federates to an external IdP. `OAuthAuthenticator`
verifies an `Authorization: Bearer` token — issuer-keyed client lookup, JWKS
signature check, and `alg` pinned to the client row's allowlist (no algorithm
confusion) — maps `(iss, sub)` through an `ExternalIdentity` table to a local
user, and validates that user against the local store (a missing / disabled user
is rejected: the local store stays authoritative over the IdP). Provider
configuration and tokens are **resources**, so they live in the environment
(`APP_OAUTH_CLIENTS_<n>_*`) or the database; the refresh token lives only,
encrypted at rest, in an `oauth_tokens` table, and refresh is serialized across
processes with a lease / compare-and-swap column. `configure_oauth(...)` wires
the whole subsystem in one call and `register_oauth_routes` mounts the
interactive login / callback / refresh flow (BFF session, PKCE). See
[`examples/07_oauth`](https://github.com/tofarr/resourcey/tree/main/examples/07_oauth).

### Sessions — minting, revocation, and the session store

A session cookie is authenticated by `CookieAuthenticator` (issue #131), but
*who mints it* was the OAuth callback's private business: a password login, a
magic link, or an admin "sign in as" had to re-implement the claim set (issue
#237). `SessionCookieMinter` is now the one place a session cookie is built, and
it takes an **optional** server-side store:

```python
from resourcey.auth.auth_cookie import CookieAuthenticator
from resourcey.auth.auth_session import (
    SessionCookieMinter,
    SqlSessionStore,
    register_session_routes,
)

# A maker, or a zero-arg callable returning one (sync or async).
store = SqlSessionStore(session_factory=manager.get_session_maker)
minter = SessionCookieMinter(session_store=store)

# Any first-party login: the same claims the OAuth callback produces.
@app.post("/login")
async def login(...) -> Response:
    response = JSONResponse({"status": "ok"})
    await minter.mint(response, principal, amr=("pwd",), ttl=timedelta(hours=12))
    return response

builder = AuthorizedDependencyBuilder(
    authenticator=CookieAuthenticator(session_store=store),
    policy_resolver=...,
)
register_session_routes(app, authenticator=builder.authenticator, session_store=store)
```

The cookie carries `sub` / `roles` / `exp` and — when a store is configured — a
`sid` naming its row in `auth_sessions`. The row is the **revocation source of
truth**; the cookie's `exp` stays the hard cap, so a row can only end a session
*earlier* than the cookie would:

| route | meaning |
|---|---|
| `GET /auth/sessions` | the caller's live sessions, newest first, the current one flagged `current` |
| `DELETE /auth/sessions/{id}` | revoke one of the caller's sessions (`404` for "not yours" and "not there" alike) |
| `POST /auth/sessions/revoke-all` | revoke every other session of the caller; the acting one survives |

The routes are caller-scoped by construction — the principal comes from the
credential, so a client-named user id is not part of the surface, and they are
mounted after `create_app` like `me`. A session is deliberately **not** one of
the eight `Action` members: "revoke this row" is a capability of a session, not
a resource permission.

**Renewal asks the same question.** `/oauth/refresh` mints a new session, so it
applies the same liveness predicate (`live_session`) the authenticator does: a
revoked, expired, pre-password-change, or `sid`-less cookie renews into nothing
(`400`) instead of rotating a dead id into a live one. Otherwise "log out
everywhere" would hold only until the next renewal.

Two behaviours worth knowing:

* A session also dies when its `created_at` predates the user's
  `password_changed_at` — one comparison instead of a bulk revoke, and it
  survives a lost write. Set that column when the password changes. It is on
  `RbacBase`'s `User`; an app with its **own** `users` table needs the nullable
  `password_changed_at` column too (and `auth_sessions`' FK points at that
  table by name).
* The store is **fail-closed**: with one configured, a cookie with no `sid`
  (minted before this change, or by a stateless minter) is *invalid*, not merely
  unrevokable. Upgrading signs everyone in again, which is the safe direction.
  Without a store the cookie stays stateless — valid until `exp` — exactly as
  before, so the store is a rung you climb, not a migration you are forced into.

`last_seen_at` is refreshed at most once per `touch_interval` (default 60s).
That refresh is a **write on the read path** — an authenticated read may update
`auth_sessions` — and it is best-effort: a failed telemetry write logs and
continues, so a read-only replica cannot lock every caller out.

`auth_sessions` ships in the framework's `RbacBase`, so one Alembic diff covers
it alongside `users`. The store probes the principal table once for
`password_changed_at` and degrades to the two conditions it can evaluate (with a
warning) if the column is absent, rather than failing every request. Semantics
are pinned by `specs/session.qnt` and `tests/unit/test_session.py`.

### Cross-origin write protection

A session cookie is an **ambient** credential: the browser attaches it to any
request it is told to send, so a page on another origin can make the victim's
browser perform a state-changing request with the victim's identity. Two
controls people assume cover this do not. `SameSite` is **site**-scoped, not
origin-scoped — the default `Lax` stops a cross-site form POST, but
`evil.example.com` and `app.example.com` are same-site, and an app on
`SameSite=None` (some OAuth flows need it) loses even that. And a CORS allowlist
never sees the request: a form POST or a `multipart/form-data` upload is a CORS
*simple* request, so the browser sends it, the server executes it, and CORS only
decides whether the attacker's JavaScript may read the reply.

`OriginGuardMiddleware` (mounted by `create_app` / `add_to_app`) therefore refuses
an unsafe request (`POST` / `PATCH` / `DELETE`) that carries the app's session
cookie and was started by another origin, with the standard error envelope and a
`403 forbidden`, before any handler runs. Same-origin needs no configuration; a
front-end on another origin opts in with
`AuthorizedDependencyBuilder(csrf_allowed_origins=["https://app.example.com"])`.
It is mounted only when the authenticator names an ambient cookie
(`Authenticator.get_ambient_cookie_names()`), so an API-key-only or bearer-only
app is untouched, and a request with no session cookie passes — a machine client,
a webhook, and a public route all keep working.

The decision, per request:

| Request | Verdict |
|---|---|
| safe method (`GET` / `HEAD` / `OPTIONS` / `TRACE`) | pass |
| no session cookie on the request | pass |
| neither `Origin` nor `Sec-Fetch-Site` | pass — a server or CLI, not a browser |
| `Sec-Fetch-Site: same-origin` / `none` | pass |
| `Origin` host == `Host` | pass — the scheme is ignored, so a TLS-terminating proxy does not make every write look cross-origin |
| `Origin` in `csrf_allowed_origins` | pass — the explicit cross-origin opt-in |
| `Origin: null` | reject, unless `"null"` is named in the allowlist |
| `Sec-Fetch-Site: same-site` / `cross-site` | reject |

A refusal logs `Origin`, `Host` and `Sec-Fetch-Site`: the usual cause is a
deployment detail — a proxy that rewrites `Host`, or a front-end that moved to a
new host. `SameSite` keeps its `Lax` default and the CORS configuration is
unchanged; this guard is the control, not a replacement for either.

Reads are out of scope: an attacker's page can still make the victim's browser
`GET` a resource and leak the response through a side channel. This covers
state-changing requests only.

### Custom policies

Subclassing `Policy` is a supported extension point; no framework change is
needed. Define the class in app code, give it its own fields, and implement
`to_search_filter(user_id, action)`:

```python
class TenantScoped(Policy):
    tenant_id: str

    async def to_search_filter(self, user_id, action):
        return attr("tenant_id", EqFilter(value=self.tenant_id))
```

* **Discovery is by loaded subclass.** Nothing is registered, so the module that
  defines the class must be imported before a stored policy is read back. An
  unknown `kind` is skipped (and logged once per kind) by the RBAC store rather
  than crashing.
* **`kind` is the class name.** A stored row holds it, so renaming or moving a
  policy class orphans every row that names it. Treat the name as schema.
* **It composes.** `GroupMember(on_match=TenantScoped(...), on_mismatch=DenyAll())`
  round-trips with both kinds intact; a built-in does not need to know about
  yours. `RolePermission.permission` is JSON and `resource` a plain string, so a
  new policy kind or custom action name is data, not a migration.
* **`group_ids` is inherited.** Every policy dumps a `group_ids` list because
  the store and resolver bind membership uniformly. A policy that is not
  membership-aware ignores it.
* **`scopes_to_caller` defaults to `True`.** It says whether the reduction
  depends on who is asking, and drives the `Cache-Control: private` the
  transport emits. A policy that narrows rows must keep the default, or a shared
  cache could serve one caller's slice to another. Set it to `False` only for a
  principal-agnostic policy, as `AllowAll` / `DenyAll` / `ReadOnly` do.
* **The return value must be a `SearchFilter`.** `to_search_filter` is `async`
  and may compute anything, but it returns a predicate over the row's own
  columns, and it gets no session or context. A rule that needs a fact the row
  does not carry resolves it in the app's `PolicyResolver` and holds it as a
  policy field. A rule that must ask a question the row cannot answer returns a
  custom filter node (below).

#### Beyond column predicates

Two rungs, in order of preference. Neither needs a framework API.

1. **Custom node and converter rule.** The policy returns an app-defined
   `SearchFilter` node that carries only data (say a `user_id`), and a rule
   added through `SqlResource.get_filter_rules()` turns it into a correlated
   `EXISTS`. It also works on a conditional write, because the `EXISTS` is
   evaluated atomically with the write. See `tests/unit/test_custom_filter_nodes.py`.
2. **Custom node and custom service**, for a predicate no backend can express
   (an external service). The node's `matches` does the check. A service
   returned from `Resource.get_service()` (override `make_service` on a
   `SqlResource`) wraps the SQL service: `search` splits the node out of the
   filter, pushes the rest down, and applies the node itself. `AuthorizedService`
   wraps it like any other `Service`. Paging needs no custom cursor: each round
   asks the inner service for `limit - len(found)` rows and checks them, so a
   round never overshoots and, when the loop stops, the inner `next_cursor`
   already points past the last row examined. Stop when the page is full or the
   inner results run out, and cap the number of rounds, returning a short page
   *with* its cursor if the cap is hit. The worked example is
   `tests/unit/test_custom_node_service.py`.

Rules for rung 2:

* **Keep `allow_filter_iteration` off on the inner resource.** If it is on and
  the node leaks through, the fallback calls `matches` on every row: one
  external call per row of the table.
* **Let errors propagate; never return `False` on a failed check.** A
  `NotFilter` around the node would turn the failure into `True` (fail-open).
* **`matches` runs on the event loop.** `AuthorizedService.read`, `batch_read`
  and `authorize`, and the realtime path, call `filt.matches` directly, so it
  must be quick. If it cannot be, have the service enforce the node itself
  (calling blocking code through `asyncio.to_thread`) instead of putting the node
  in a policy.
* **Only split top-level `AND` conjuncts.** A node under an `OR` or `NOT` must
  make the service raise (`UnsupportedFilterError`), not guess.
* **Refuse a write whose condition carries the node.** The inner service already
  raises `UnsupportedFilterError`; keep it that way, and do not intercept the
  write to evaluate the node in Python (that reopens the check-then-write race).
* **Cache and count.** The resource's cache strategy must be `None` or private,
  because the external state is not in the DTO. `count()` either scans or
  raises; the service decides, and should say which in its error.
* **Wire exposure.** A wire condition resolves any registered `SearchFilter`
  subclass by `kind`, so a client can name your node in a `POST /batch-edit`
  `condition`. Every built-in backend refuses a node it has no conversion for
  before any check runs (`501`), so today this is inert. A custom service that
  evaluates a write condition itself would make a node that does I/O
  client-triggerable; restrict it.
* **Query surface.** A declared filter class
  (`get_search_filter_type`) names the `<field>__<op>` *surface* only; the
  request is lowered to standard nodes by the transport, not through the
  declared class. A declared `is_damned__eq` therefore cannot emit your node. Use
  a hand-written route that builds the node and calls the service.

## Configuration

A typed environment-variable parser is bundled in `resourcey.util.env_parser`
(vendored from the
[OpenHands Software Agent SDK](https://github.com/OpenHands/software-agent-sdk/blob/28e8ed273617992e9556410804f54937cc059878/openhands-agent-server/openhands/agent_server/env_parser.py),
written by the same author). It supports complex nested types and polymorphism
that `pydantic-settings` cannot express. There is **no runtime dependency** on
the SDK.

A `DiscriminatedUnionMixin` is also bundled in `resourcey.util.models` for
polymorphic models keyed by a `kind` discriminator — likewise vendored from
the SDK with no dependency.

## Migrations

Database revisions are generated with [Alembic](https://alembic.sqlalchemy.org/)
from the current resource models. There is no `resourcey migrate` wrapper:
SQLAlchemy is the schema of record, so Alembic is driven directly against
`Base.metadata` (see the examples' `migrations/` directories):

```bash
alembic revision --autogenerate -m "add widget table"
alembic upgrade head                # apply
alembic downgrade -1                # one step back
```

**Generated revisions are drafts.** Alembic's autogeneration cannot detect
table or column *renames* — a rename looks like a drop followed by a create,
which loses data. Review every generated revision before applying it.

## Status

Early-stage. The roadmap is tracked in
[GitHub issues](https://github.com/tofarr/resourcey/issues). See `AGENTS.md`
for contributor rules and `specs/` for the formal Quint specifications.

## License

MIT
