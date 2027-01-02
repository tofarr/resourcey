---
name: auth-rbac
description: Authentication and authorization — the Principal pipeline, authenticators (API key, cookie, OAuth/OIDC), the Policy vocabulary and resolvers, simple roles, stored RBAC, and the me endpoint. Load when working on auth, permissions, or identity.
version: "2.1.0"
---

# Auth & RBAC

`src/resourcey/auth/` holds both halves. It imports only lower framework layers,
and `http` must not import it (the app supplies the builder), so no cycle
exists. `auth` must never import code outside the framework at runtime (pinned
by the isolation test).

Two independent seams, composed by `AuthorizedDependencyBuilder`:

* an **`Authenticator`** — credential → `Principal`;
* a **`PolicyResolver`** — `(resource, principal)` → `list[Policy]`.

Then `AuthorizedService` enforces the resolved policies on every action.

## The principal pipeline

* **`Principal`** (frozen) — `id` (`None` = anonymous), `kind`
  (`USER` / `SERVICE` / `ANONYMOUS`), `external_id`, `roles`, `scopes`,
  `claims`. The three collections are distinct layers and must not be
  conflated: `claims` is what the *credential says* (provenance only, never a
  decision input), `scopes` is a ceiling on *this credential*, and `roles` is
  what the *principal is part of* (sourced into a policy). `roles` is populated
  only by the credential-carried (simple-roles) rung; stored RBAC leaves it
  empty and resolves per request from `id`. Anything that *reports* roles
  (`me`) must therefore take a `RoleResolver`, not read `principal.roles`.
* **`AuthResult`** — one attempt's outcome, keeping **absent** (no credential)
  and **invalid** (presented but rejected) distinguishable, plus
  `refresh_recommended` for a cookie inside its early-refresh window. A cookie
  at or past its `exp` is *invalid*, not merely stale.
* **`Authenticator`** — `authenticate(request) -> AuthResult`,
  `dependency()` (the request-cached FastAPI dependency), `challenge()` (the
  `WWW-Authenticate` value), and `get_ambient_cookie_names()` — the cookies
  whose *presence* makes the credential ambient (see below).
* `optional_principal(authenticator)` / `required_principal(authenticator)`
  derive the **lenient** (anonymous on absent, 401 on invalid) and **strict**
  (401 unless authenticated) dependencies from the one `AuthResult`, both
  sending the authenticator's challenge.
* **`CompositeAuthenticator`** — an ordered chain (first authenticated wins; a
  seen-but-unauthenticated credential ⇒ invalid; else absent). Its dependency
  synthesises one `Depends(child.dependency())` parameter per child so every
  child's security scheme stays visible, and it reports the **union** of its
  children's ambient cookie names — a composite is ambient if any method is.
* `PRINCIPAL_CTX_KEY` is the ctx key the builder publishes the authenticated
  principal under, so a resource service can read it (e.g. an `Owner`-scoped
  resource stamping the owner on a create row). It is a plain string so `core`
  need not import `auth`.
* `principal_is_active(user_resource, principal)` is the shared store check
  used by **both** the API-key and OAuth authenticators: a principal resolving
  to no live, `enabled` row is invalid, so the local store stays authoritative
  over any credential.

## Authenticators

### `ApiKeyAuthenticator`

Reads `X-API-Key` or `Authorization: Bearer`. The key is a `SecretStr` stored
**only as a SHA-256 digest**; a presented key is hashed and the digest looked up
(`find_by_key`) on the inner key resource — never through the public query
surface, so a guess-confirmation oracle is unreachable. The raw key is
disclosed exactly once, in the `201` create response, via
`serialization_context() == {"expose_secrets": True}`.

A matched row resolves to a `Principal`: the row's owner (`user_id`) wins, else
its own `principal_id` (a `SERVICE` principal), else the authenticator's fixed
`principal_id`. A present-but-unparseable id degrades to anonymous rather than
adopting the shared fixed principal. The row's `roles` are populated with no
extra lookup.

`user_resource=` makes the principal id a **stored** one: a key resolving to no
live, `enabled` row is invalid. The check is applied on both the builder path
and the standalone `api_key_dependency`, so a custom router secured by the
reusable dependency cannot accept a disabled principal. A row lacking an
`enabled` attribute counts as enabled (identity-only store); a missing row is a
rejection.

Two key resources, one declaration of storage truth:

* `StoredApiKeyResource` (built by `stored_api_key_resource(...)`) — DB-backed
  `ApiKey` ORM (mintable / revocable at runtime), `ApiKeyBase` for Alembic.
* `ConfigApiKeyResource` (built by `config_api_key_resource(config)`) — a
  read-only `ListResource` over `ApiKeysConfig`
  (`APP_API_KEYS_<n>_ID` / `_NAME` / `_KEY` / `_PRINCIPAL_ID` / `_ROLES_<m>`).
* `stored_api_key_view(inner)` / `config_api_key_view(inner)` wrap either in the
  exposed `ResourceView`; the config view hides `key`, `principal_id`, and
  `roles` from read / search.

The DB-backed key surface is a **privilege-assignment surface** (a writable
`roles` field grants access), so restrict it to administrators.

### `CookieAuthenticator` and sessions

Validates a JWE session cookie whose `sub` is the principal id and whose
`roles` claim carries the simple-roles vocabulary. The cookie's `exp` is the
**internal validation threshold** (when to re-check the principal), distinct
from the browser cookie's `Max-Age`; `refresh_after` is an optional margin
before it. `SessionCookieConfig` holds the env-driven settings
(`APP_SESSION_COOKIE_*`).

**Minting is not this class's job.** `SessionCookieMinter`
(`auth_session.py`, issue #237) is the one place a session cookie is built —
claims (`sub` / `roles` / `exp`, plus `sid` and `ext`), browser flags, the
clamped `Max-Age`, and `rotate_from` (revoke the session a re-mint replaces).
The OAuth callback calls it, and so must any new first-party login (a password
login, a magic link, "sign in as"); hand-building the JWE re-creates the drift
this replaced.

**`session_store` is the opt-in second rung.** `CookieAuthenticator` takes one,
as does `SessionCookieMinter`:

| | no store (default) | store configured |
|---|---|---|
| what the cookie is | the whole credential | a pointer to an `auth_sessions` row |
| revocation | rotate the encryption key | `SessionStore.revoke` / `revoke_all`, effective on the next request |
| cookie with no `sid` | authenticates (pre-#237 cookies) | **invalid** (fail-closed: nothing could revoke it) |
| `last_seen_at` | n/a | written at most once per `touch_interval` (default 60s), best-effort |
| `/oauth/refresh` | renews | renews only a **live** row — a revoked cookie cannot mint a new session |

`SqlSessionStore` implements `SessionStore` over the framework's `AuthSession`
row (`auth_sessions`, in `RbacBase`, FK to `users` with `ON DELETE CASCADE`).
"Live" means not revoked, not expired, and not predating the user's
`password_changed_at` — that last comparison is why a password change needs no
bulk revoke. It joins by table *name*, so an app serving its own `users` table
must carry a nullable `password_changed_at` column for the store to work. The
store probes for the column once and degrades to "not revoked, not expired"
(with a warning) if it is absent, so a pre-existing schema cannot 500 every
authenticated request.

The **liveness predicate lives in one place** — `live_session(store, claims,
owner_id=..., ctx=...)` — and both callers use it: `CookieAuthenticator` (may this
request act?) and the OAuth refresh route (may this session be renewed?). Sharing
it is the point: refresh *mints* a session, so a refresh that skipped the store
would resurrect a revoked cookie and rotate a dead id into a live one.

`touch` is a **write on the read path**, and the authenticator treats it as
telemetry: a failure is logged, never surfaced as a 500.

`session_factory` takes an `async_sessionmaker` *or* a callable returning one
(sync or async), so a store can be built before the app lifecycle is entered
(`manager.get_session_maker` is the manager idiom); the resolution is shared with
`SqlRbacStore` via `resourcey.util.session_source`. The store borrows a session
already in the request `ctx` under the same `storage_key` rule the backend
services use; otherwise it opens, commits, and closes its own.

`register_session_routes(app, authenticator=..., session_store=...)` mounts
`GET .../auth/sessions`, `DELETE .../auth/sessions/{id}` and
`POST .../auth/sessions/revoke-all`, each scoped to the **acting** principal
from the credential (never a client-named user id) and refusing a principal with
no id with a `403`. A session is not an `Action` member — "revoke this row" is a
capability of a session, not a resource permission — so these are hand-written
routes mounted after `create_app`, like `me`. Pinned by `specs/session.qnt` and
`tests/unit/test_session.py`.

### Ambient cookies and the cross-origin write guard

A session cookie is an **ambient** credential: the browser attaches it to any
request it is told to send, so another origin can borrow the caller's authority
with a state-changing request. `Authenticator.get_ambient_cookie_names()` reports
the cookies that make a credential ambient — empty for a caller-chosen credential
(an API key, a bearer token), the configured cookie for `CookieAuthenticator`, the
union of its children for `CompositeAuthenticator`.

`AuthorizedDependencyBuilder.get_write_origin_policy()` forwards those names to
the transport, which mounts `OriginGuardMiddleware` for them (see the
`transport` skill). The names are computed **from the authenticator** on purpose:
a separately configured cookie-name string would silently stop guarding the day
someone renamed the cookie. Presence is what matters, not validity — an expired
or tampered cookie still means the browser attached one.

`AuthorizedDependencyBuilder.csrf_allowed_origins` is the opt-in for a front-end
served from another origin (empty = same-origin only). Nothing here changes the
`SameSite` default (`Lax`) or the CORS configuration: `SameSite` is site-scoped,
so it does not separate a sibling subdomain, and CORS never vets a simple request
— it only decides whether the attacker's JavaScript may read the reply.

### `OAuthAuthenticator` (external IdP)

Reads `Authorization: Bearer`, decodes the **unverified** `iss` (used only to
*select* the row), looks the client up with `find_by_issuer`, and verifies
against **that row's** JWKS: signature, `iss` / `aud` / `exp` / `nbf`, and
**`alg` pinned to the row's allowlist** — the header's `alg` is never trusted
(no `none` / HMAC confusion). Claims map onto the `Principal` vocabulary
(`sub` → `external_id`, `scope` / `scp` → `scopes`, a roles claim → `roles`, the
rest → `claims`).

`(iss, sub)` resolves through the `ExternalIdentity` table to our internal
`user_id` — a first-seen pair is **fail-closed** — and the resolved id is
checked with `principal_is_active`, so a valid external credential for a
missing / disabled local user is rejected: **the local user store stays
authoritative over the IdP**. A client row's own `roles` are unioned onto the
principal's.

The JWKS fetch is cached (`jwks_cache_ttl`) and host-allowlisted
(`allowed_hosts`), because `jwks_uri` from a row is an SSRF vector and
`authenticate` runs per request. The allowlist is **closed by default**: unset,
it is the set of hosts the config-rung clients name, so a `jwks_uri` written to
the `oauth_clients` table is fetched only if its host is listed in
`APP_OAUTH_JWKS_ALLOWED_HOSTS`. `ANY_JWKS_HOST` (`"*"`) is the explicit dev-only
opt-out.

`audience` binds a token to *this* application: without it the check accepts a
token the same issuer minted for a sibling app. An OIDC ID token's `aud` is the
`client_id`, so a verifying client that names a `client_id` derives its audience
from it and need not repeat it; a client whose tokens carry a different audience
(an API identifier for a resource server) states it explicitly. A verifying
client with neither is rejected at startup, and a client row with neither is
refused at runtime (fail-closed). A flow-only client (`jwks_uri` unset) never
verifies a token, so it may omit both.

A client whose issuer genuinely issues no `aud` (a non-conformant JWT access
token, or an issuer dedicated to this one app) opts out with `audience = "*"`
(`ANY_AUDIENCE`). That skips only the `aud` check — `iss`, `exp` and `alg` are
still enforced — and logs a warning. It is only safe when the issuer cannot mint
tokens for a sibling application; otherwise it reopens the cross-app hole.

Supporting modules: `auth_oauth_config.py` (`OAuthClientConfig`, `IdpConfig` —
the *verification* fields are `issuer` / `jwks_uri` / `audience` / `algorithms`;
the *flow* fields are `auth_url` / `token_url` / `refresh_url` /
`client_secret` / `redirect_uri` / `scopes`), `auth_oauth_client.py` (the dual
config/DB client resources, `ExternalIdentity`, `oauth_client_view` hiding
`client_secret`), `auth_oauth_service.py` (`find_by_issuer`,
`find_by_issuer_subject`, `link`), `auth_oauth_token.py` (the encrypted
`OAuthToken` table and its lease-based refresh — at most one refresher per
`(principal, client)`, never `SELECT … FOR UPDATE`), `auth_oauth_provider.py`
(the outbound `CredentialProvider`), `auth_oauth_routes.py` (login / callback /
refresh, BFF posture, state + PKCE in a short-TTL JWE cookie, session `exp`
clamped to the IdP token's by `SessionCookieMinter.mint(ttl=...)`), and
`auth_oauth_setup.py` (`configure_oauth(...)`, which builds the whole set in one
call and takes an optional `session_store=`, so the callback's cookie names a
revocable row).

The cookie's flags are validated where they are declared: `SameSite=None`
without `Secure` and a `__Host-` / `__Secure-` name that breaks its prefix
contract are config errors, because the browser would otherwise drop the
cookie silently (a login loop with no error).

`refresh_url` (the provider's token endpoint) is unrelated to
`CookieAuthenticator.refresh_after` (the framework's own early-refresh margin
*before* `exp`). `exp` itself is enforced by `CookieAuthenticator`, and
`/oauth/refresh` refuses an expired session (and one without `exp`, even when
`CookieAuthenticator.allow_no_expiry` accepts it), so renewal cannot outlive a
bound. A refresh **rotates**: it re-mints from the old cookie's claims and
revokes the session it replaces, so a renewal never leaves the old id live.

See `specs/oauth.qnt`.

## Policies

`Policy` (a `DiscriminatedUnionMixin`) reduces itself to a `SearchFilter` via
`async to_search_filter(user_id, action)`. The principal is an argument, not
state, so a policy stays storable.

Built-ins:

| Policy | Grants |
|---|---|
| `AllowAll` | everything, every row |
| `DenyAll` | nothing |
| `ReadOnly` | read / search / count / batch_read |
| `Owner(owner_field="user_id")` | own rows for read-like and by-id writes; `AllFilter` for **create** (a new row has no owner yet — the resource stamps it, and an owner-named field is not client-writable by default); `NoMatchFilter` for an anonymous caller |
| `GroupMember(...)` | outcome selected by the principal's group membership; the resolver pre-binds `group_ids`; unbound / empty is fail-closed |
| `Acl(ids=...)` | `AttrFilter(id_field, InFilter(values=...))` — one `IN` predicate |

The built-in reductions use the unparameterized `AllFilter()` /
`NoMatchFilter()` leaves; the pydantic parameterization `AllFilter[Any](...)`
is a distinct class the SQL / Mongo registries do not know.

`PolicyResolver` (a `DiscriminatedUnionMixin`) declares
`async resolve(resource, principal) -> list[Policy]`, with `DenyAllResolver`
(the builder's default — an app that states no policy grants nothing) and
`AllowAllResolver` (an explicit "any valid credential may do anything").

`Policy.scopes_to_caller` (a `ClassVar`, default `True` = safe) marks whether a
policy's reduction depends on *who* is asking. `AllowAll` / `DenyAll` /
`ReadOnly` declare `False`. `AuthorizedService` combines it into
`response_is_private()`, which the transport uses to force `private` onto the
cache header.

### Custom policies (supported extension point)

An app subclasses `Policy` in its own code; there is no registration. Pinned by
`tests/unit/test_authorization.py` (`LabelPolicy`) and documented in the README
("Custom policies").

* Discovery is by **loaded subclass**: the defining module must be imported
  before a stored row is read (else `policy_from_rows` logs and skips the kind).
  `kind` is the **class name**, so a rename orphans stored rows.
* A custom policy nests inside a built-in (`GroupMember(on_match=Mine(...))`) and
  round-trips both kinds. Policy kinds and custom action names are data, not
  schema (`RolePermission.permission` is JSON).
* `group_ids` is inherited bookkeeping, in every dump, ignored unless the policy
  is membership-aware.
* `scopes_to_caller` defaults to `True`; a row-narrowing policy must keep it or a
  shared cache can replay one caller's slice to another.
* `to_search_filter` must return a `SearchFilter` (a predicate over the row's own
  columns) and gets no session. Facts the row lacks are resolved in the
  `PolicyResolver` and carried as policy fields (#193 was closed as unnecessary).
* A rule the row cannot answer returns a **custom filter node**: either with a
  converter rule via `get_filter_rules()` (an `EXISTS`, which also works on a
  conditional write), or with a custom service from `make_service` that splits
  the node out of the top-level `AND`, pushes the rest down, and applies the node
  itself (`tests/unit/test_custom_node_service.py`). For the service rung: keep
  `allow_filter_iteration` off on the inner resource; let check errors propagate
  (never `False`, a `NotFilter` would invert it to fail-open); `matches` runs on
  the event loop; raise for a node under `OR` / `NOT`; refuse a write whose
  condition carries the node; cache `None` or private; `count()` scans or raises.
  A declared filter class does not lower the query, so a query param cannot emit
  a custom node.

### Enforcement

`AuthorizedService` wraps a resource's own service and enforces the reduced
filter per action:

* a denied **create** raises `ForbiddenError` (403);
* an out-of-scope **read** / **update** / **delete** raises `NotFoundError`
  (404), so existence is not leaked;
* a denied **search** / **count** `and_`-pushes the filter down and yields an
  empty page / `0` (never an error);
* **batch_read** / **apply_edits** positions are `None`;
* each write node of an **apply_edits** batch is authorized against **its own**
  singular action — a `Create` node asks `Action.CREATE`, never a shared write
  action — so a policy that refuses create refuses the batch create too;
* for **update** / **delete** (and each write node of a batch) the
  action's filter is folded into the write's own **condition** as an additional
  (AND) constraint — scope is enforced by the *same* atomic write, and a row the
  policy does not grant is a condition miss.

It OR-combines the resolved policies (**union model**): a `DenyAll` from one
role never overrides another's grant. An empty list is deny / fail-closed.

`ForbiddenError` and the singular `normalize_action` live in `core/service.py`.

### `AuthorizedDependencyBuilder`

Composes the two seams plus a third knob:

```python
AuthorizedDependencyBuilder(
    authenticator=ApiKeyAuthenticator(key_resource=...),  # default: fail-closed
    policy_resolver=RolePolicyResolver(...),  # default: DenyAllResolver
    posture=Posture.REQUIRED,  # or Posture.OPTIONAL
)
```

`Posture.OPTIONAL` lets an **absent** credential through as anonymous (a
*presented but invalid* one is still a 401), which is what makes "anonymous
reads, authenticated writes" expressible. `with_posture(...)` is the one-line
override. `get_principal_dependency()` returns the strict / lenient dependency
the transport adds to every route.

## Simple roles (credential-carried)

`auth_role.py` is the single place an app expresses its `role -> policy` rules.
Roles are **per-app, never global** — there is deliberately no process-wide role
registry — and the credential carries the **plain string**, so the framework
never imports app code to interpret a credential.

```python
class Role(AppRole):
    ADMIN = "ADMIN"
    USER = "USER"


resolver = RolePolicyResolver(
    role_policies={Role.ADMIN: [AllowAll()]},
    resource_role_policies={"messages": {Role.USER: [ReadOnly(), Owner("author_id")]}},
    default=[],  # explicit, fail-closed
    resource_defaults={"threads": [ReadOnly()]},
)
```

`role_key` / `role_keys` / `roles_from_credential` are the string conversion
seam. An unknown role grants nothing. The static mapping is this rung; the
store-backed resolver is the next one.

See `specs/roles.qnt`.

## Stored RBAC

Three modules, all model-first:

* `auth_rbac.py` — the ORM models on a local `RbacBase`: `User` (with an
  optional profile: `first_name` / `last_name` / `display_name` /
  `avatar_file_key` / `avatar_updated_at` / `email_verified_at`), `Group`,
  `GroupUser` (membership), `Role`, `GroupRole` (assignment to a group),
  `UserRole` (assignment **directly to a user**), `RolePermission` (a `resource`
  name + a JSON-serialized `Policy`), and `ResourceAcl` (the materialized
  per-object grant, keyed by `(principal_id, resource_name)`). `RBAC_MODELS` and
  `rbac_resources(...)` expose the whole set as ordinary `SqlResource`s so it can
  be seeded / administered over REST. `UserRole` declares an explicit `DtoField`
  on `user_id` (the owner-name convention would otherwise drop the grant's
  *subject* from the create request, making a grant impossible to POST) and
  keeps `granted_by` out of both requests — it is an audit trail the app stamps
  (see the `backends` skill on owner-named columns).
* `auth_rbac_store.py` — `RbacStore` (the read seam: `policies_for`,
  `groups_for`, `roles_for`, `acl_ids`, `acl_id_subquery`) and `SqlRbacStore`.
  **Two grant routes, one union** (`held_role_ids`): a role reaches a user
  through `group_users → group_roles` *or* through `user_roles` directly, and
  every resolution sees both — a query reading one route only would silently drop
  the other's grants. `held_role_ids` is a `UNION` (not `UNION ALL`), so a role
  held both ways appears once and the callers need no `DISTINCT` of their own.
  `roles_for` answers "which roles does this user hold?" over that union; it is
  resource-independent, because a role's *permissions* are resource-scoped but
  its membership is not. Resolution
  **collapses at the store**: the role ids are one `UNION`, the permissions are
  filtered to the target resource, and `SELECT DISTINCT` so roles sharing a
  policy collapse. The session source is an `async_sessionmaker` or a zero-arg
  callable returning one (sync or async), so a store can be built before the app
  lifecycle. `ACL_MAX_IDS = 100` caps the enumeration path; beyond it the join /
  subquery flavour is the answer. `policy_from_rows(rows, resource=...)` skips a
  row it cannot deserialize rather than crashing or over-denying, but never
  silently: an unknown `kind` (an app forgot to import the module defining its
  policy class) is logged once per kind per process, naming the kind and the
  resource, and a malformed row is logged once per failure signature. Only
  `pydantic.ValidationError` is treated as data — an error from a policy's own
  code propagates, so a programming bug is not mistaken for corruption.
* `auth_rbac_resolver.py` — `RbacPolicyResolver(store, cache_ttl=None)`.
  Per request it takes the principal, asks the store for its groups and the
  resource-scoped policies, binds membership onto any `GroupMember` policy, and
  returns them. An anonymous principal resolves to `[]`.
  `materialized_acl(...)` is the portable bridge. **Freshness is explicit**:
  `cache_ttl=None` resolves every request, so a membership change is immediate;
  a positive value bounds staleness to (at most) the credential's own
  validation threshold.
  `RbacRoleResolver(store)` / `rbac_role_resolver(store)` is the narrow
  companion: it answers only "which roles does this principal hold?" (the
  `RoleResolver` protocol in `auth_role.py`), with no policy vocabulary and no
  cache, for the one caller that *reports* a principal rather than deciding for
  it — `me`. Do not put this lookup on the policy path; `RbacPolicyResolver`
  already resolves what authorization needs.

See `specs/rbac.qnt`.

## The `me` endpoint

`register_me_routes(app, *, authenticator, user_resource=None,
role_resolver=None, path="me", prefix="")` — mounted **after** `create_app` (a
"who am I" response is not one of the eight standard actions, and the app owns
the authenticator the route must agree with). It works uniformly across API-key,
cookie, and OAuth with no method-specific code.

The body is **OIDC UserInfo**-shaped: `sub` (the internal principal id as a
string, **always present**), plus the framework's `kind` / `roles` / `scopes`,
`external_id` for an external-IdP caller, and profile claims (`email`,
`preferred_username`, `given_name`, `family_name`, `name`, `email_verified`,
`updated_at`) read from the caller's **own** row of `user_resource`. An
unavailable claim is **omitted**, never `null`.

`PROFILE_CLAIM_MAP` maps each claim to its column, so `name` is the **stored**
`display_name` and `given_name` / `family_name` are `first_name` / `last_name`.
The framework never derives a display name ("first + last, else username" is a
product rule the app applies when it writes the row). `email_verified` is the
boolean a set `email_verified_at` asserts (`VERIFIED_AT_CLAIM_MAP`). `picture` is
the one claim that cannot be built here — it must be an **absolute** URL and the
framework has no public base-URL concept — so `register_me_routes` takes an
optional `picture_url_for(row) -> str | None` (sync or async, because a presigned
URL is I/O); no callable, no claim.

`roles` is the caller's **effective** roles, which is not always
`principal.roles` (issue #235). A credential-carried rung puts the roles in the
credential, so `role_resolver=None` reports exactly those. A store-backed rung's
credential (API key, session cookie) carries **none**, so `me` would report
`"roles": []` for a caller that has roles; pass
`role_resolver=rbac_role_resolver(store)` and the body reports the credential's
roles **unioned** with the resolver's answer — both feed the same authorization
decision. Resolve per request; a membership change should be visible at once.

Authorization is the crux: the route reads the row through the resource's **own**
service, not an `AuthorizedService`, so an admin-only `users` surface does not
block a caller from seeing its own `me`; and it reads only the caller's own id,
never a client-named one, so it can only return the identity the credential
already proved (a missing row yields `sub` alone, not a 404). It depends on the
**strict** principal dependency, so an absent or invalid credential is a 401
regardless of the builder's posture.

See `specs/me.qnt`.

## Related specs

`specs/auth.qnt`, `specs/api_key.qnt`, `specs/principal_store.qnt`,
`specs/permissions.qnt`, `specs/roles.qnt`, `specs/rbac.qnt`,
`specs/oauth.qnt`, `specs/me.qnt`.

## Runnable examples

`examples/03_api_key_auth` (API key), `04_simple_roles` (roles on the
credential), `05_full_rbac` (stored RBAC), `07_oauth` (OIDC federation + BFF
session). Each README is the walkthrough.
