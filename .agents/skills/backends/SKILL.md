---
name: backends
description: The storage backends — SqlResource (model-first), MongoResource (DTO-first), the read-only ListResource, and the narrowing ResourceView — plus filter/sort conversion, keyset paging, and migration hooks. Load when defining or modifying a resource, a projection, or a backend.
version: "2.0.0"
---

# Storage backends

Three backends plus one wrapper. The action contract, paging, sort, filters, and
cache headers are identical across all of them — a new backend subclasses
`Resource` / `Service` and implements only its data access, never a copy of the
shared cursor or sort-validation code.

| Backend | Base | Storage | Workflow |
|---|---|---|---|
| SQL | `resourcey.sql.SqlResource` | SQLAlchemy 2 async table | **model-first** |
| Mongo | `resourcey.mongo.MongoResource` | async `motor` collection | **DTO-first** |
| List | `resourcey.list.ListResource` | in-process list | read-only, DTO projected from a Pydantic model |
| View | `resourcey.view.ResourceView` | wraps any of the above | narrowing projection |

## SQL — model-first

```python
SqlResource(
    Thread,                       # the SQLAlchemy model you already have
    *,
    session_factory=...,          # escape hatch, wins
    session_manager=..., name=...,# else the process-wide manager + connection
    path=None,                    # default: pluralized kebab DTO name
    encryption_service=None,        # SecretStr at rest + cursors
)
```

SQLAlchemy is the schema of record. The DTO is inferred from the model by
`sqlalchemy_2_dto`: column types map back to annotations, the primary key
becomes `id_field_name`, nullability becomes `ann | None`, client-side
`default` / `onupdate` become the create / update defaults with
`in_create_request=False`, and a server-side default or autoincrement key drops
from create with no default. A nullable column with no default gets
`default_for_create=None`. A column may override the inference by placing a
`DtoField` in its `info` under `DTO_FIELD_INFO_KEY`.

An owner-named column (`user_id`, `author_id`, `owner_id`) is kept out of both
the create and update requests, so a request body cannot choose it. An explicit
`DtoField` opts back in (e.g. `in_update_request=True` for reassignment).

The trap: a **join / grant table whose natural key includes an owner-named
column** (`user_roles(user_id, role_id)`) becomes impossible to create over REST
— the field is silently dropped from the create body and the insert then fails
its `NOT NULL` constraint, which surfaces as a 409 and looks like a duplicate-key
rejection. Declare the field explicitly when it is the point of the row.

**Plain columns only.** A FK column is a plain scalar field; `relationship()`s
are not projected (a known limitation — nested projection is its own future
issue). A column typed with `ModelType` keeps the bound model as the field's
annotation, so the request models carry that model's own schema (for a
`DiscriminatedUnionMixin`, the discriminated union of its kinds).

`ModelType(model, *, impl=JSON)` is a `TypeDecorator`: binding serializes with
`model_dump(mode="json")`, reading validates back. `impl` defaults to `JSON`, so
an existing `JSON` column adopts it with no migration. It gives a model-typed
field **no** filter / sort operators.

`SqlResource` exposes `model` / `table` / `metadata` / `id_column` /
`get_column_name` as escape hatches. There is no DTO→model generation and no
declarative base to manage.

`SqlService` implements the eight actions. `search` does keyset cursor
pagination ordered by the identifier, or by a validated sort field with the
identifier as a stable tie-breaker. `_apply_filters` pushes the filter into the
`WHERE`; `_apply_condition` pushes a write's condition there too and **refuses**
the in-memory fallback (see the `services` skill). `apply_edits` refuses a node
whose action the resource does not declare.

## Mongo — DTO-first

```python
MongoResource(
    ThreadDTO,
    *,
    client=None, database_name=..., collection_name=...,  # escape hatch
    client_manager=..., name=...,                          # else process-wide
    path=None, encryption_service=None,
)
```

Mongo has no schema of record, so the DTO drives everything: the six REST
models, the identifier, and the query surface. A bare `id: UUID` gets a
server-side `uuid4` create default from the `core` conventions.
`migrate_document(doc) -> doc` is the manual migration-on-read hook (default
no-op) invoked on every read path; `get_indexes()` / `ensure_indexes()` are
opt-in and run from `__aenter__`.

`MongoService` works against a duck-typed async collection (`insert_one`,
`find_one`, `find`, `find_one_and_update`, `delete_one`, `count_documents`,
`create_index`) so `mongomock` substitutes for `motor`. A UUID is stored as its
string under `_id`. A duplicate key becomes `ConflictError` — the
storage-neutral 409 — so the transport needs no driver import. A write's
condition is `$and`-merged with the `_id` match by `_write_query`, and the
in-memory fallback is refused there for the same TOCTOU reason as SQL.

`MongoClientManager` mirrors `SqlSessionManager`. `MongoConfig` parses
`APP_MONGO_CONNECTIONS_<n>_NAME` / `_URL` / `_PASSWORD` (field
`mongo_connections`, with `connections` as a read-only alias, because the env
parser derives the variable from the field name). `embedded://<db>` (and the
bare `embedded` marker) builds the in-process `AsyncEmbeddedClient` over
`mongomock`; `mongodb://` builds a real `motor` client with the password passed
as a client kwarg **only when set** (`password=None` would clear a
URL-embedded password).

`motor` is required only by the `mongodb` extra: `mongo` is import-safe without
it, and building a real client without it fails with an actionable
`ImportError` naming `resourcey[mongodb]`. `mongomock` / `pymongo` are
dev-only.

## List — read-only

```python
ListResource(models, *, model=None, dto=None, path=None, defensive=True)
```

For in-process reference data (country codes, feature flags, catalog entries)
served over the same REST surface with no table and no migration. The served
Pydantic model is projected onto a DTO via `pydantic_2_dto`; an explicit `dto=`
wins. It narrows `get_supported_actions()` to exactly
`{read, search, count, batch_read}`, so **no write route is mounted** — a write
is a `405`, not an unimplemented handler.

`defensive=True` (the default) deep-copies every output, so a caller cannot
mutate the served collection through a result. `ListService` mirrors the SQL
`keyset_predicate` in memory (NULLs first ascending / last descending) and
rejects a cursor reused under a different `(sort_field, ascending)`.

## View — the narrowing wrapper

```python
ResourceView(
    resource=secrets,
    exposed_field_overrides={"value": {"in_read_response": False, ...}},
    exposed_request_type_overrides={"status": CLIENT_STATUS_TYPE},
    exposed_actions=frozenset(Action) - {Action.UPDATE},
    path=None,
    cache_strategy=None,
)
```

The general-purpose least-privilege tool: declare a resource once with its full
storage truth, then narrow the public surface without touching the storage
class. "Delegate everything except `get_exposed_resource`" is *almost* right —
field overrides force the whole exposed surface to be recomputed:

* **Field projection** re-derives the DTO via `derive_dto`, so the `DTO`
  conventions do not re-run (a bare `id` keeps its `uuid4` factory). An unknown
  field, an override of the identifier, or an override that turns an
  inner-`False` flag back on is rejected at construction.
* **Query / sort surface** is recomputed from the view's read model.
  Load-bearing: delegating it to the inner would let `?secret__eq=` /
  `?sort=secret` pass the transport's validation and reach the inner service,
  leaking the hidden value or its relative order. Hiding fields while the inner
  declares an object filter is refused at construction.
* **Cache policy** is recomputed when the view narrows, so a view that becomes
  read-only selects the optimistic, `private` strategy rather than inheriting a
  writable inner's shared-cacheable validator. `cache_strategy=` is the escape
  hatch.
* **Actions** are normalized and must be a subset of the inner's: a view
  **narrows**, never widens.

`ViewService` re-asserts the view's actions on `apply_edits` — defense in depth,
since the inner service consults the inner (wider) action set. `__aenter__` /
`__aexit__` / `on_register` delegate to the inner so its lifecycle still runs.
Register the **view**, not the inner (registering both double-enters the inner
and mounts duplicate routes).

See `specs/exposure.qnt`.

## Filtering and sorting

Both are two-level. The storage-agnostic half is in `util`:

* `SearchFilter[T]` — a frozen `DiscriminatedUnionMixin` with `matches(value)`.
  Nodes: `AllFilter`, `NoMatchFilter`, `AndFilter`, `OrFilter`, `NotFilter`,
  `AttrFilter[ObjT, ValT]`, and the leaves `EqFilter` / `GtFilter` / `GeFilter`
  / `LtFilter` / `LeFilter` / `ContainsFilter` / `InFilter`. Normalisation
  (NoMatch annihilates an `And`, All is dropped, nesting flattens, double
  negation unwraps) lives in the factories `and_` / `or_` / `not_` / `attr`,
  not in `__init__` (a frozen model cannot return a different type). Children
  are tuples so the tree stays hashable. `InFilter.values` is capped at
  `MAX_IN_VALUES = 500`.
* `SortOrder[T]` — a frozen `DiscriminatedUnionMixin` with
  `compare(a, b) -> CompareResult`. The one standard node is
  `AttrSortOrder(attribute, descending)`. `None` sorts first so the order is
  total on a nullable attribute. The identifier tie-breaker that makes *paging*
  total is the backend's job, not the node's.
* `BaseObjectFilter` — declares `<attribute>__<op>` fields and lowers to a
  standard tree via `to_standard()`, cached in a `PrivateAttr`.
* `operators_for_annotation(annotation)` — the derived op set by field type:
  bool → `eq`/`in`; containers and Pydantic models → none; orderable types
  (int/float/Decimal/datetime/date/time) → `eq`/`in`/`gt`/`ge`/`lt`/`le`;
  strings and UUID → those plus `contains`; anything else → `eq`/`in`.

The SQL half (`sql/filter_converter.py`, `sql/sort_converter.py`) and the Mongo
half (`mongo_filter_converter.py`, `mongo_sort_converter.py`) are the only
framework files importing their driver for these concerns.

Filtering dispatches through an **ordered rule list**, not a registry or a
subclass scan. A `SqlFilterRule` / `MongoFilterRule` is a frozen dataclass with
`handles(node)` (a pure type test) and an async `convert(node, converter, *,
column=..., negated=...)`. `DEFAULT_RULES` is the explicit standard set;
`SqlResource.get_filter_rules()` returns it and is the extension seam — prepend
a rule for an app-defined node and it wins, since the first match wins. That is
the supported answer to "filter on a related table": a rule builds a correlated
`exists()` (never a `join`, which duplicates rows, inflates `count()`, and has no
equivalent on `update` / `delete`).

`convert` is a coroutine so a rule can run a query before it builds its
criterion, and `ctx.meta` is a mutable dict shared across one conversion so a
rule can cache a resolved value for a sibling. Children convert sequentially,
because a rule may share the session. Only the resource's *queryable* fields are
in `ctx.columns`, and a missing one raises — that is the security gate.

Negation is resolved at the leaf, not by wrapping the result in `NOT`: the
logical rules push `negated` down (De Morgan for `And` / `Or`, flip for `Not`)
and every value operator supplies its own NULL-safe complement (`IS DISTINCT
FROM` for equality, `col IS NULL OR <complement>` otherwise, Mongo `$nor` of the
positive). A naive `NOT` would drop NULL rows from both branches. Empty nodes
have a polarity-dependent identity: an empty `And` is TRUE (its complement
matches nothing) and an empty `Or` is FALSE (its complement matches everything).
A condition that reduces to `true()` is dropped rather than emitted as a bare
`WHERE true`; Mongo's "no restriction" is `None`.

Pushdown is **all-or-nothing** for a read: an unconvertible node raises
`UnsupportedFilterError` unless the resource sets `allow_filter_iteration =
True`, which scans and evaluates `matches` in memory. An unindexed scan behind
a public `GET` is a denial-of-service risk, and silently ignoring a filter
would be worse — a filter that fails open is not a filter. There is no
"unsupported" sentinel a rule can return for the same reason: a rule that
handles a node must convert it, or raise.

Mongo's leaf rules also reject a **non-scalar** value. The driver reads a
document where an operand belongs as an operator expression, so a leaf carrying
`{"$ne": None}` or `{"$regex": ".*"}` would let its producer pick the
comparison rather than supply a value. A mapping (or a nested list inside `in`)
raises `UnsupportedFilterError`; enum leaves are encoded to the member's value,
which is what the document stores.

The fallback is bounded by `max_iterated_documents` (default 10 000). Exceeding
it raises `UnsupportedFilterError` rather than returning a partial page or a
partial count: a silently truncated count is a wrong answer, and a truncated
page hides rows a scope was supposed to include.

The fallback is **reads only**, and the asymmetry is the trap. `update` /
`delete` refuse it even on an opted-in resource, so a node with no rule works
on `search` and hard-fails on every write:

| node has a rule | `search` / `count` | `update` / `delete` condition |
|---|---|---|
| yes | pushed down | pushed down |
| no, `allow_filter_iteration = True` | in-memory scan | **raises** |
| no, `allow_filter_iteration = False` | **raises** | **raises** |

The refusal is correct, not a gap: a write's condition is folded into the write
statement, which is what makes a denied row indistinguishable from an absent
one. Whatever the condition needs — a related table, a resolved id set — must
run as part of that statement. So the fix for a node that must gate writes is a
rule (a correlated `EXISTS`, say), never id materialisation. The write-path
error names `get_filter_rules` for exactly this reason.

The security gate is the same everywhere: the filter and sort surfaces derive
from `read_response`, so a field projected away is neither filterable nor
sortable.

See `specs/filtering.qnt` and `specs/sorting.qnt`; the extension pattern is
pinned by `tests/unit/test_custom_filter_nodes.py`.

## Keyset paging

`encode_cursor(..., sort_field, ascending, sort_key, id_value)` /
`decode_cursor` live in `util/cursor.py` — the tamper-proof JWE codec shared by
every backend. `keyset_predicate` stays in `sql/cursor.py` because it imports
SQLAlchemy, and that module re-exports the codec so existing importers keep
working; Mongo builds its own query.

The predicate is `(sort_key, id) > (cursor_key, cursor_id)` ascending and the
mirrored `<` descending — but it mirrors **only** the sort-key comparison, never
the identifier tie-breaker (`ORDER BY key DESC, id ASC`), so equal keys step to
a *greater* id instead of skipping the row. A `None` cursor key uses explicit
NULL tests (NULLs sort first ascending, last descending). The predicate
collapses to a single id comparison when the sort column *is* the id column.

A cursor is accepted only under the `(sort_field, ascending)` it was built for;
a mismatch is `InvalidInputError` (400) rather than applying the key against the
wrong column. A malformed or tampered cursor is also 400, never 500.

## Migrations

There is no `resourcey migrate` wrapper and no `sql/migration.py`: SQLAlchemy is
the schema of record, so Alembic diffs against the app's `Base.metadata` (or a
framework base such as `ApiKeyBase` / `RbacBase` / `JobsBase` / `FileBlobBase`).
See the `migrations` skill.
