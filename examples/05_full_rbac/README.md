# Example 05 — Full RBAC (store-backed users, groups, roles & permissions)

A message board secured by **stored, server-authoritative RBAC**, demonstrating
Part 3 of the authentication roadmap (#133): real `users` / `groups` /
`group_users` / `roles` / `group_roles` / `user_roles` / `role_permissions`
tables, resolved **per request** through role → permission, where a role reaches
a user through a group or directly.

It builds on [example 04](../04_simple_roles): where 04 carried roles on the
credential, 05 keeps only the principal's `user_id` on the credential and reads
everything else from the store — including the API key itself, which lives in an
`api_keys` row (digest only) seeded alongside the user it names.

## The idea

The credential (an API key) names a **user**. That user's **groups** carry
**roles** — or a role is granted **directly** to the user (`user_roles`) — and
each role has **permissions**: a `resource` name plus a
[`Policy`](../../src/resourcey/auth/auth_policy.py). The resolver unions the
roles from both routes and OR-combines their matching policies.

The key is **stored**, not configured. `api_keys` holds the SHA-256 digest of
each key bound to its `user_id`, and the seed writes both in one transaction, so
a key and the principal it resolves to cannot drift. The plaintexts
(`admin-key` / `viewer-key` / `author-key` / `auditor-key`) exist only in
[`full_rbac/seed.py`](full_rbac/seed.py) — the one place a committed dev
credential is acceptable — and never in the database or `.env`.

An **unseeded** store therefore rejects every key with a `401`. That is the
point: a key bound to a user that does not exist is not a valid credential that
silently resolves to no permissions, it is simply not a credential.

Seeded roles:

| Role | `threads` | `messages` |
| --- | --- | --- |
| `admin` | full access | full access |
| `viewer` | read-only | read-only |
| `author` | — | **own rows only** (`Owner(owner_field="author_id")`) |
| `denied` | — | `DenyAll` |

A principal holding **two roles** unions their filters: `viewer` ∪ `author`
reads *all* of `threads` and *all* of `messages`, but may update / delete only
its own messages. `denied`'s `DenyAll` never suppresses another role's grant
(the union model — there is no deny-wins override).

## Roles on the user, and roles on a group

Both routes are supported, and the store **unions** them (issue #236):

| Route | Table | Use it when |
| --- | --- | --- |
| through a group | `group_users` → `group_roles` | the role belongs to a set of people (all moderators) |
| directly on the user | `user_roles` | the role belongs to one person |

Storing a role on the user needs no group whose only member is that user — which
would pollute the group namespace and make `groups_for()` return meaningless
sets. Both are strictly **additive** (there is no deny), so a direct grant and a
group role can never conflict.

The seed gives the **auditor** its `viewer` role directly, with no group at all:

```bash
curl -H 'X-API-Key: auditor-key' localhost:8085/me
# {"sub":"00000000-...-0000000000e0","kind":"user","roles":["viewer"],"scopes":[],
#  "email":"auditor@example.com","preferred_username":"auditor",
#  "name":"Ada Lovelace","given_name":"Ada","family_name":"Lovelace",
#  "updated_at":"2026-01-02T03:04:05.006789"}
# `user_roles` is served and gated like every other table: the auditor's `viewer`
# role grants nothing on it, so the page is empty rather than a 403.
curl -H 'X-API-Key: auditor-key' localhost:8085/user-roles
# {"items":[],"limit":20,"next_cursor":null}
curl -H 'X-API-Key: admin-key' localhost:8085/user-roles
# {"items":[{"id":"...","user_id":"00000000-...-0000000000e0",
#            "role_id":"00000000-...-000000000002","granted_at":"...",
#            "granted_by":null}],"limit":20,"next_cursor":null}
```

`user_roles` is part of `rbac_resources()`, so it is an ordinary REST resource —
served, searchable, filterable, and gated by the same policy seam as every other
table (in this example only the `admin` role may read it). Its natural key
`(user_id, role_id)` is a **unique constraint**, so re-granting the same role
answers `409` rather than duplicating the row.

```bash
# Grant `viewer` to the author directly — the subject (`user_id`) and the role
# *are* the body. Repeating it answers 409, so a re-run is safe.
curl -H 'X-API-Key: admin-key' -H 'Content-Type: application/json' \
  -X POST localhost:8085/user-roles \
  -d '{"user_id":"00000000-0000-0000-0000-0000000000c0",
       "role_id":"00000000-0000-0000-0000-000000000002"}'
# → 201, and `granted_by` is null: that column is an audit trail the app stamps,
#    never something a request body can claim.
```

## Resolution, scaling, and freshness

`RbacPolicyResolver` (in
[`auth_rbac_resolver.py`](../../src/resourcey/auth/auth_rbac_resolver.py))
resolves, per request:

1. the principal's groups (`group_users`),
2. the roles those groups carry (`group_roles`) **unioned** with the roles granted
   to the principal directly (`user_roles`),
3. the permissions those roles hold **for the target resource**
   (`role_permissions`, filtered by `resource`),

then binds group membership onto any `GroupMember` policy and returns the
policies; `AuthorizedService` OR-combines their reductions.

The result is **complete** for `(principal, resource)` — a disjunction cannot be
evaluated from a partial view. To scale, the resolution **collapses at the
store**: the principal's role ids are one `UNION` (direct grants plus group
roles), the permissions are filtered to the target resource, a `SELECT DISTINCT`
collapses roles that share a policy, and many grants still collapse under the
union (k read grants become `AllFilter`, same-attribute ACLs become one `IN` set
via the set-valued leaf).

For a genuinely unbounded per-object grant set, the documented escape hatch is
the **materialized ACL**: enumerate object ids in `resource_acls` keyed by
`(principal_id, resource_name)` and evaluate the permission as a join /
subquery (`WHERE id IN (SELECT resource_id FROM resource_acls WHERE ...)`), so
the grants never enter Python. That table is derived data — a second cache to
invalidate on write — so prefer a broad rule like `Owner` ("everything I own").
The enumeration path is capped at `ACL_MAX_IDS` (100).

**Freshness.** The credential's validation / refresh threshold bounds how long a
resolved decision may be reused. The resolver makes that explicit via its
`cache_ttl`: `None` (the default, and what an API key uses) resolves the store on
every request, so a membership change is immediate; a positive value bounds
staleness to that window.

## Ownership scoping and the 404-vs-403 rule

A single-item read / update / delete of a row the principal cannot touch is a
**404**, not a 403 — existence does not leak. A denied **create** is a **403**,
and a denied collection read is **emptied** (never an error). This is the same
matrix as #127.

## Run it

```bash
uv sync --extra test
uv run --env-file .env alembic upgrade head
uv run --env-file .env python -m full_rbac.seed          # seed users/groups/roles/keys
uv run --env-file .env uvicorn full_rbac.app:app --port 8085
```

the framework does no `.env` loading of its own, so the `--env-file` flag (uvicorn's, or
`uv run --env-file`) populates the process environment.

Skipping the seed is not fatal but it is unhelpful: the migration creates empty
tables, so `GET /users` with `admin-key` answers `401` rather than an empty page.
The seed is idempotent, so running it again is always safe.

One migration in this history is not about the board: `auth_sessions` (and
`users.password_changed_at`) is the framework's server-side session table
(issue #237). This example authenticates by API key and does not use it, but
the example drives Alembic against `Base.metadata`, which folds in `RbacBase` —
so the schema stays complete and `alembic check` stays clean. See the
[root README](../../README.md#sessions--minting-revocation-and-the-session-store)
for the session store itself.

## Try it

```bash
# the admin can create and read anything
curl -H 'X-API-Key: admin-key' -X POST localhost:8085/threads \
     -H 'Content-Type: application/json' -d '{"title":"Hello"}'

# a viewer reads every message, but cannot write
curl -H 'X-API-Key: viewer-key' localhost:8085/messages

# an author reads every message but updates only its own
curl -H 'X-API-Key: author-key' localhost:8085/messages

# who am I? — the caller's own stored row, OIDC UserInfo shaped
curl -H 'X-API-Key: viewer-key' localhost:8085/me
# {"sub":"00000000-...-0000000000b0","kind":"user","roles":["viewer"],"scopes":[],
#  "email":"viewer@example.com","preferred_username":"viewer"}
```

## The `me` endpoint (who am I?)

`register_me_routes` mounts `GET` / `POST /me` **after** `create_app`, reading
the same authenticator the builder uses. The body is an
[OIDC UserInfo](https://openid.net/specs/openid-connect-core-1_0.html#UserInfo)
object: `sub` is the caller's internal principal id, plus `kind` / `roles` /
`scopes` and — via the caller's own `users` row — `email` / `preferred_username`,
plus the profile claims `given_name` / `family_name` / `name` (the stored
`first_name` / `last_name` / `display_name`) and `email_verified` when
`email_verified_at` is set. A `picture` claim is emitted only if the app passes
`picture_url_for`, because it needs an absolute URL the framework cannot invent.
The row is read through the resource's own service, **not** the `users` policy,
so it resolves even though the served `users` table is admin-gated. An absent or
invalid credential is a `401`. `kind` is `user` for a stored key, because the
authenticator resolves the key's `user_id` rather than a service principal.

`roles` needs one extra step here (issue #235). A stored API key carries no
roles — they live in `group_users` / `group_roles` or in `user_roles` — so
`principal.roles` is empty and the route would report `"roles": []` for a caller
that has roles. The app passes `role_resolver=rbac_role_resolver(store)` (see
`build_app`), which asks the store which roles the caller holds, per request:
`viewer-key` reports `["viewer"]`, and a user added to a group sees the role
immediately. `me` is the only caller of that lookup — the policy path resolves
what authorization needs and never asks for the role *names*.

## Tests

```bash
uv run pytest
```

The suite runs against an isolated SQLite database (schema applied by the
committed Alembic migration) through the full request → auth → resolve → service
→ SQLAlchemy stack.
