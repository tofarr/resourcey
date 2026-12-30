"""``MongoResource`` — the Mongo backend (issue #80).

Mongo has no schema of record, so — unlike the model-first SQL path — the
developer **declares the DTO** and the resource serves it::

    class Thread(DTO):
        id: UUID
        title: str

    manifest = Manifest(resources=[MongoResource(Thread, name="main")])

The DTO declaration drives the six REST models, the identifier, the query surface
(the read model *is* the filter / sort surface — the same security gate
``SqlResource`` uses), and the resource path.

The session source mirrors ``SqlResource``'s escape hatches: an explicit
``client=`` (or a client pre-seeded on ``ctx``) wins; otherwise the collection is
resolved from ``client_manager`` by ``name``, which makes :meth:`get_service`
async.

Indexes are opt-in (:meth:`get_indexes` / :meth:`ensure_indexes`, run from
:meth:`__aenter__`), and :meth:`migrate_document` is the manual
migration-on-read hook (default no-op).

The action layer lives in :mod:`resourcey.mongo.mongo_service`.

This module imports no code outside the framework.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import BaseModel

from resourcey.cache.cache_defaults import DefaultCacheStrategyMixin
from resourcey.core.dto import DTO, RestModels, secret_field_names, secret_fields_of_model
from resourcey.core.errors import InvalidInputError
from resourcey.core.resource import Resource
from resourcey.core.service import Action, Service, ServiceError, StorageKey, storage_key
from resourcey.encryption.encryption_service import get_encryption_service
from resourcey.mongo.mongo_client import (
    DEFAULT_MONGO_DATABASE,
    MongoClientManager,
    get_mongo_client_manager,
)
from resourcey.mongo.mongo_filter_converter import (
    DEFAULT_RULES,
    MongoFilterContext,
    MongoFilterConverter,
    MongoFilterRule,
)
from resourcey.mongo.mongo_service import MongoService
from resourcey.mongo.mongo_sort_converter import MongoSortContext, MongoSortConverter
from resourcey.util.naming import camel_to_kebab, camel_to_snake, pluralize
from resourcey.util.search_filter import SearchFilter, operators_for_annotation
from resourcey.util.sort_order import AttrSortOrder, SortOrder

if TYPE_CHECKING:
    from resourcey.core.manifest import Manifest
    from resourcey.encryption.encryption_service import EncryptionService

T = TypeVar("T", bound=BaseModel)
K = TypeVar("K")

# The Mongo primary-key field: the DTO identifier is stored under it.
MONGO_ID_FIELD = "_id"


class MongoResource(DefaultCacheStrategyMixin, Resource[T, K]):
    """The Mongo backend: a DTO declaration served by :class:`MongoService`.

    Args:
        dto: The :class:`~resourcey.core.dto.DTO` declaration to serve.
        client_manager: The manager the collection's client is resolved from
            (default: the process-wide :func:`get_mongo_client_manager`). It must
            be entered (via the manifest) before the first service is built.
        name: The connection name to resolve from ``client_manager``.
        path: An explicit REST path segment (defaults to the DTO name, pluralized).
        encryption_service: The service used to encrypt ``SecretStr`` fields at
            rest and pagination cursors.
        client: An explicit client (the escape hatch) — wins over ``client_manager``.
        database_name: The database to select on ``client``.
        collection_name: An explicit collection name (defaults to the DTO name,
            pluralized / snake-cased).
    """

    def __init__(
        self,
        dto: type[DTO],
        *,
        client_manager: MongoClientManager | None = None,
        name: str | None = None,
        path: str | None = None,
        encryption_service: EncryptionService | None = None,
        client: Any = None,
        database_name: str | None = None,
        collection_name: str | None = None,
    ) -> None:
        self._dto = dto
        self._path = path
        self._client_manager = client_manager
        self._connection_name = name
        self._client = client
        self._database_name = database_name
        self._collection_name = collection_name
        # Resolved eagerly so cursor pagination works out of the box.
        self._encryption_service = encryption_service or get_encryption_service()
        self._collection: Any = None
        self._entered = False
        self._manifest: Manifest | None = None

    # ------------------------------------------------------------------
    # DTO / schema surface
    # ------------------------------------------------------------------

    def get_dto_type(self) -> type[T]:
        """The DTO model (the declaration's generated Pydantic model)."""
        return cast("type[T]", self._dto.get_dto_type())

    def get_dto_declaration(self) -> type[DTO]:
        """The DTO declaration class this resource serves (the escape hatch)."""
        return self._dto

    def get_rest_models(self) -> RestModels:
        """The six REST models derived from the DTO declaration's ``in_*`` flags."""
        return self._dto.get_rest_models()

    def get_id_field(self) -> str:
        """The identifier field name (``id`` unless the DTO declares another)."""
        return self._dto.id_field_name

    def get_resource_path(self) -> str:
        """The REST path segment: an explicit ``path`` else the DTO name, pluralized."""
        if self._path is not None:
            return self._path.lstrip("/")
        return pluralize(camel_to_kebab(self._dto.__name__)).lower()

    # get_cache_strategy is inherited from DefaultCacheStrategyMixin: read-only
    # → optimistic, else last-modified when ``updated_at`` is readable, else ETag.

    def get_encrypted_fields(self) -> frozenset[str]:
        """The DTO fields stored as ciphertext: every ``SecretStr`` field.

        Override to opt a field out when it is stored as a one-way digest
        instead (and so must stay equality-searchable by that digest).
        """
        return secret_field_names(self._dto)

    def get_queryable_fields(self) -> frozenset[str]:
        """Every non-secret field the read model exposes — the default query surface.

        Derived from ``read_response``, so a field projected away is not
        filterable. A ``SecretStr`` field is never queryable: it is encrypted at
        rest with a random nonce, so equality, ordering and range tests on it
        cannot be answered.
        """
        read_model = self.get_rest_models().read_response
        return frozenset(read_model.model_fields) - secret_fields_of_model(read_model)

    def get_filter_operators(self) -> Mapping[str, frozenset[str]]:
        """The derived filter surface: each queryable field's allowed operators."""
        fields = self.get_rest_models().read_response.model_fields
        queryable = self.get_queryable_fields()
        return {
            name: operators_for_annotation(field.annotation)
            for name, field in fields.items()
            if name in queryable
        }

    def get_search_filter_type(self) -> type[SearchFilter[Any]] | None:
        """A declared object-filter class, or ``None`` (derive from the read model)."""
        return None

    def get_sortable_fields(self) -> frozenset[str]:
        """Every field the read model exposes — the default sort surface."""
        return self.get_queryable_fields()

    def get_sort_order_type(self) -> type[SortOrder[Any]] | None:
        """A declared :class:`SortOrder` class, or ``None`` (derive the surface)."""
        return None

    def resolve_sort_order(self, sort: str | None, desc: bool) -> SortOrder[Any] | None:
        """Validate ``sort`` / ``desc`` into the ordering a search will use.

        With no ``sort`` the identifier order is used and ``desc`` is ignored.
        """
        if not sort:
            return None
        declared = self.get_sort_order_type()
        if isinstance(declared, type) and issubclass(declared, AttrSortOrder):
            if sort not in self.get_sortable_fields():
                raise InvalidInputError(f"Unknown or non-sortable sort field {sort!r}")
            return declared(attribute=sort, descending=desc)
        if sort not in self.get_sortable_fields():
            raise InvalidInputError(f"Unknown or non-sortable sort field {sort!r}")
        return AttrSortOrder(attribute=sort, descending=desc)

    def mongo_field_for(self, attribute: str) -> str:
        """The Mongo document field backing DTO attribute ``attribute``.

        The identifier maps to Mongo's ``_id``; every other field keeps its name.
        """
        if attribute == self.get_id_field():
            return MONGO_ID_FIELD
        return attribute

    # In-memory filter fallback, opt-in and reads-only: `search` may scan and
    # evaluate `matches` when a node has no rule, but `update` / `delete` always
    # raise, because a write's condition is folded into the write query itself.
    allow_filter_iteration: bool = False

    # A ceiling on that fallback: it materialises rows, so an unbounded scan
    # behind a public GET is a memory-exhaustion DoS. Exceeding it raises rather
    # than returning a partial page or count, which would be silently wrong.
    max_iterated_documents: int = 10_000

    # Whether a field's stored value may be read as plaintext when it is not
    # ciphertext. Off by default: a value nobody authenticated is not a secret you
    # decrypted, it is data that bypassed encryption -- a row written before
    # encryption was enabled, or a write that skipped the service. Turn it on only
    # to read such a backlog.
    allow_plaintext_secrets: bool = False

    # ------------------------------------------------------------------
    # Filter conversion seam
    # ------------------------------------------------------------------

    def build_filter_context(self) -> MongoFilterContext:
        """The conversion context: only *queryable* fields resolve to Mongo fields.

        That restriction is the security gate: a field projected away from the
        read model has no field here, so ``?secret__eq=`` raises.
        """
        queryable = self.get_queryable_fields()
        fields = {attr: self.mongo_field_for(attr) for attr in queryable}
        return MongoFilterContext(fields=fields, id_field=self.get_id_field())

    def get_filter_rules(self) -> tuple[MongoFilterRule, ...]:
        """The ordered conversion rules for this resource (default: the standard set).

        Override to prepend a rule for an app-defined node type. Order matters:
        the first rule whose ``handles`` returns true wins.
        """
        return DEFAULT_RULES

    def build_filter_converter(self) -> MongoFilterConverter:
        """A converter over this resource's query surface and rule set."""
        return MongoFilterConverter(self.build_filter_context(), self.get_filter_rules())

    # ------------------------------------------------------------------
    # Sort conversion seam
    # ------------------------------------------------------------------

    def build_sort_context(self) -> MongoSortContext:
        """The sort context: only *sortable* fields resolve to Mongo fields.

        The same security gate as filtering: a field projected away has no field
        here, so ``?sort=secret`` raises.
        """
        sortable = self.get_sortable_fields()
        fields = {attr: self.mongo_field_for(attr) for attr in sortable}
        return MongoSortContext(fields=fields, id_field=self.get_id_field())

    def build_sort_converter(self) -> MongoSortConverter:
        """A converter over this resource's sort surface."""
        return MongoSortConverter(self.build_sort_context())

    # ------------------------------------------------------------------
    # Actions / exposure
    # ------------------------------------------------------------------

    def get_supported_actions(self) -> frozenset[Action]:
        """Every :class:`Action`; a subclass narrows by overriding."""
        return frozenset(Action)

    def get_exposed_resource(self) -> Resource[T, K] | None:
        """The resource the outside world sees (default: ``self``)."""
        return self

    # ------------------------------------------------------------------
    # Service seam
    # ------------------------------------------------------------------

    async def get_service(self, ctx: MutableMapping[Any, Any] | None = None) -> Service[T, K]:
        """Build a :class:`MongoService` over ``ctx`` and a collection.

        A collection seeded on ``ctx`` under *this* resource's storage key wins;
        one seeded for another connection or collection name is not adopted, so
        two resources in one ctx never read each other's documents. An explicit
        ``client`` wins over the manager.
        """
        mapping = ctx if ctx is not None else {}
        key = await self.get_storage_key()
        seeded = mapping.get(key)
        collection = seeded if seeded is not None else await self._resolve_collection()
        return MongoService(self, mapping, collection, key)

    async def get_storage_key(self) -> StorageKey:
        """The ctx key a service of this resource stores its collection under.

        Names the *connection* (manager or explicit client, connection name,
        database, collection), so it is computable without opening the client —
        which is what lets an escape-hatch caller seed a collection.
        """
        if self._client is not None:
            # An explicit client resolves no connection, so the database is the
            # configured one or the default -- name it exactly as the resolver does.
            return storage_key(
                "mongo",
                self._client,
                self._database_name or DEFAULT_MONGO_DATABASE,
                self._collection_name_or_default(),
            )
        manager = self._client_manager or get_mongo_client_manager()
        return storage_key(
            "mongo",
            manager,
            self._connection_name,
            self._database_name,
            self._collection_name_or_default(),
        )

    def _collection_name_or_default(self) -> str:
        return self._collection_name or self.get_collection_name()

    async def _resolve_collection(self) -> Any:
        """The collection this resource serves, resolved lazily and cached."""
        if self._collection is not None:
            return self._collection
        client, database_name = self._client, self._database_name
        if client is None:
            manager = self._client_manager or get_mongo_client_manager()
            client, resolved_name = await manager.get_client(self._connection_name)
            database_name = database_name or resolved_name
        name = self._collection_name_or_default()
        self._collection = client[database_name or DEFAULT_MONGO_DATABASE][name]
        return self._collection

    def get_collection_name(self) -> str:
        """The collection name: the DTO name, snake-cased, pluralized, lowercased."""
        return pluralize(camel_to_snake(self._dto.__name__)).lower()

    @property
    def collection(self) -> Any:
        """The resolved collection, or ``None`` before the first service is built.

        The escape hatch back to ``motor``.
        """
        return self._collection

    # ------------------------------------------------------------------
    # Registration / lifecycle
    # ------------------------------------------------------------------

    def on_register(self, manifest: Manifest) -> None:
        """Record the manifest that owns this resource."""
        self._manifest = manifest

    def get_manifest(self) -> Manifest | None:
        """The manifest that registered this resource, or ``None``."""
        return self._manifest

    async def __aenter__(self) -> Resource[T, K]:
        """Enter the lifecycle: resolve the collection, then run :meth:`ensure_indexes`."""
        if self._entered:
            raise ServiceError(f"{type(self).__name__} is already entered")
        await self._resolve_collection()
        await self.ensure_indexes()
        self._entered = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Exit the lifecycle, dropping the resolved collection.

        The manager closes its clients on exit, so the cached collection would
        reference a closed client on the next entry.
        """
        self._collection = None
        self._entered = False

    # ------------------------------------------------------------------
    # Indexes (opt-in, application-driven — no DDL / migration step)
    # ------------------------------------------------------------------

    def get_indexes(self) -> list[dict[str, Any]]:
        """Index specifications for :meth:`ensure_indexes`.

        Each spec is ``{"key": [(field, direction)], "name": str | None,
        "options": dict}``. The default is empty (only the ``_id`` index exists).
        """
        return []

    async def ensure_indexes(self) -> None:
        """Create the indexes declared by :meth:`get_indexes` on the collection."""
        indexes = self.get_indexes()
        if not indexes:
            return
        collection = self._collection
        for spec in indexes:
            await collection.create_index(
                spec["key"], name=spec.get("name"), **spec.get("options", {})
            )

    # ------------------------------------------------------------------
    # Manual migration on read (opt-in, application-defined)
    # ------------------------------------------------------------------

    def migrate_document(self, document: dict[str, Any]) -> dict[str, Any]:
        """Upgrade a stored document to the current shape before it is read.

        Default no-op. Override to lazily migrate a document on every read path;
        the versioning scheme is application-defined.
        """
        return document
