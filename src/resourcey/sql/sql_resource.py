"""The SQL backend: :class:`SqlResource` (issue #78, refactored #89).

The workflow is model-first: a developer defines the SQLAlchemy ORM model and
hands it to :class:`SqlResource`, which infers the DTO (and hence the REST
models) from it. There is **no** DTO-to-model generation: SQLAlchemy is the
schema of record, so migrations and foreign keys stay Alembic's concern and a
developer can always drop back to plain SQLAlchemy.

A column may override the inferred field projection by placing a
:class:`~resourcey.core.dto.DtoField` in its ``info`` under the ``dto_field``
key.

The action layer lives in :mod:`resourcey.sql.sql_service`.

This module imports no code outside the framework.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import BaseModel
from sqlalchemy import Column
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from resourcey.cache.cache_defaults import DefaultCacheStrategyMixin
from resourcey.core.dto import DTO, RestModels, secret_field_names, secret_fields_of_model
from resourcey.core.errors import InvalidInputError
from resourcey.core.resource import Resource
from resourcey.core.service import Action, Service, ServiceError, StorageKey, storage_key
from resourcey.encryption.encryption_service import get_encryption_service
from resourcey.sql.filter_converter import (
    DEFAULT_RULES,
    SqlFilterContext,
    SqlFilterConverter,
    SqlFilterRule,
)
from resourcey.sql.session_manager import SqlSessionManager, get_sql_session_manager
from resourcey.sql.sort_converter import SqlSortContext, SqlSortConverter
from resourcey.sql.sql_service import SqlService, sql_storage_identity
from resourcey.sql.sqlalchemy_2_dto import sqlalchemy_2_dto
from resourcey.util.naming import camel_to_kebab, pluralize
from resourcey.util.search_filter import SearchFilter, operators_for_annotation
from resourcey.util.sort_order import AttrSortOrder, SortOrder

if TYPE_CHECKING:
    from sqlalchemy import Table

    from resourcey.core.manifest import Manifest
    from resourcey.encryption.encryption_service import EncryptionService

T = TypeVar("T", bound=BaseModel)
K = TypeVar("K")


class SqlResource(DefaultCacheStrategyMixin, Resource[T, K]):
    """The SQL backend: an ORM model served by :class:`SqlService`.

    Args:
        model: The SQLAlchemy declarative model to serve. Its mapped columns
            become the DTO / REST models.
        session_factory: The async session maker the service opens sessions from.
            The escape hatch: when supplied it wins over ``session_manager``.
        session_manager: The manager the service resolves a session maker from
            (default: the process-wide :func:`get_sql_session_manager`). It must
            be entered (via the manifest) before the first service is built.
        name: The connection name to resolve from ``session_manager`` (default:
            the first configured connection).
        path: An explicit REST path segment (defaults to the model name, pluralized).
        encryption_service: The service used to encrypt/decrypt ``SecretStr``
            fields at rest and pagination cursors. Defaults to the process-wide
            :func:`~resourcey.encryption.encryption_service.get_encryption_service`
            (built from ``APP_ENCRYPTION_KEY_*``); pass one to override.
    """

    def __init__(
        self,
        model: type[Any],
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        session_manager: SqlSessionManager | None = None,
        name: str | None = None,
        path: str | None = None,
        encryption_service: EncryptionService | None = None,
    ) -> None:
        self._model = model
        self._dto = sqlalchemy_2_dto(model)
        self._path = path
        self._session_factory = session_factory
        self._session_manager = session_manager
        self._connection_name = name
        # Resolved eagerly so cursor pagination works out of the box.
        self._encryption_service = encryption_service or get_encryption_service()
        self._entered = False
        self._manifest: Manifest | None = None
        # The cache policy is resolved lazily by DefaultCacheStrategyMixin.
        self._column_for_attr = {
            prop.key: prop.columns[0].name for prop in model.__mapper__.column_attrs
        }
        self._attr_for_column = {col: attr for attr, col in self._column_for_attr.items()}

    # ------------------------------------------------------------------
    # DTO / schema surface
    # ------------------------------------------------------------------

    def get_dto_type(self) -> type[T]:
        """The DTO model inferred from the ORM model."""
        return cast("type[T]", self._dto.get_dto_type())

    def get_rest_models(self) -> RestModels:
        """The six REST models derived from the inferred DTO's ``in_*`` flags."""
        return self._dto.get_rest_models()

    def get_dto_declaration(self) -> type[DTO]:
        """The DTO declaration class this resource serves (the escape hatch)."""
        return self._dto

    def get_id_field(self) -> str:
        """The identifier field name (the model's primary-key attribute)."""
        return self._dto.id_field_name

    def get_resource_path(self) -> str:
        """The REST path segment: an explicit ``path`` else the model name, pluralized."""
        if self._path is not None:
            return self._path.lstrip("/")
        return pluralize(camel_to_kebab(self._dto.__name__).lower())

    # get_cache_strategy is inherited from DefaultCacheStrategyMixin: read-only
    # → optimistic, else last-modified when ``updated_at`` is readable, else
    # ETag. Override it here to change the policy for this resource.

    def get_encrypted_fields(self) -> frozenset[str]:
        """The DTO fields stored as ciphertext: every ``SecretStr`` field.

        Override to opt a field out when it is stored as a one-way digest
        instead (and so must stay equality-searchable by that digest).
        """
        return secret_field_names(self._dto)

    def get_queryable_fields(self) -> frozenset[str]:
        """Every non-secret field the read model exposes — the default query surface.

        Derived from ``read_response``, so a field projected away is not
        filterable and ``?secret__eq=`` cannot disclose it. A ``SecretStr``
        field is never queryable: it is encrypted at rest with a random nonce,
        so equality, ordering and range tests on it cannot be answered.
        """
        read_model = self.get_rest_models().read_response
        return frozenset(read_model.model_fields) - secret_fields_of_model(read_model)

    def get_filter_operators(self) -> Mapping[str, frozenset[str]]:
        """The derived filter surface: each queryable field's allowed operators.

        The operator set follows the field's Python type. Override to widen or
        narrow it.
        """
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
        """Every field the read model exposes — the default sort surface.

        Derived from ``read_response`` (the same gate as filtering), so a field
        projected away is not sortable. Override to narrow it.
        """
        return self.get_queryable_fields()

    def get_sort_order_type(self) -> type[SortOrder[Any]] | None:
        """A declared :class:`SortOrder` class, or ``None`` (derive the surface)."""
        return None

    def resolve_sort_order(self, sort: str | None, desc: bool) -> SortOrder[Any] | None:
        """Validate ``sort`` / ``desc`` into the ordering a search will use.

        With no ``sort`` the identifier order is used and ``desc`` is ignored.
        The field is checked against :meth:`get_sortable_fields` so a
        projected-away field cannot be sorted on.
        """
        if not sort:
            return None
        declared = self.get_sort_order_type()
        if isinstance(declared, type) and issubclass(declared, AttrSortOrder):
            if sort not in self.get_sortable_fields():
                raise InvalidInputError(f"Unknown or non-sortable sort field {sort!r}")
            # A declared class is the opt-in surface: its shape supplies the
            # default direction when the request does not name one.
            return declared(attribute=sort, descending=desc)
        if sort not in self.get_sortable_fields():
            raise InvalidInputError(f"Unknown or non-sortable sort field {sort!r}")
        return AttrSortOrder(attribute=sort, descending=desc)

    def get_column_name(self, attribute: str) -> str:
        """The table column name backing DTO attribute ``attribute``.

        The DTO field name is the mapper attribute name, which can differ from
        the underlying column name.
        """
        return cast("str", self._column_for_attr.get(attribute, attribute))

    # In-memory filter fallback, opt-in and reads-only: `search` / `count` may
    # scan and evaluate `matches` when a node has no rule, but `update` / `delete`
    # always raise. A write's condition is folded into the write statement, so
    # resolving ids in Python first would reopen a check-then-act window. Add a
    # rule to `get_filter_rules` to push a node down in both directions.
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

    def build_filter_context(self, session: AsyncSession | None = None) -> SqlFilterContext:
        """The conversion context: only *queryable* fields resolve to columns.

        That restriction is the security gate: a field projected away from the
        read model has no column here, so ``?secret__eq=`` raises rather than
        disclosing the value. ``table`` / ``id_column`` are handed over so a
        rule can build a correlated subquery (``EXISTS``) against this resource.
        """
        queryable = self.get_queryable_fields()
        columns = {
            attr: self.table.c[column_name]
            for attr, column_name in self._column_for_attr.items()
            if attr in queryable
        }
        return SqlFilterContext(
            columns=columns,
            session=session,
            table=self.table,
            id_column=self.id_column,
        )

    def get_filter_rules(self) -> tuple[SqlFilterRule, ...]:
        """The ordered conversion rules for this resource (default: the standard set).

        Override to prepend a rule for an app-defined node type. Order matters:
        the first rule whose ``handles`` returns true wins, so a custom rule
        must precede the standard rules that would otherwise match.
        """
        return DEFAULT_RULES

    def build_filter_converter(self, session: AsyncSession | None = None) -> SqlFilterConverter:
        """A converter over this resource's query surface and rule set."""
        return SqlFilterConverter(self.build_filter_context(session), self.get_filter_rules())

    # ------------------------------------------------------------------
    # Sort conversion seam
    # ------------------------------------------------------------------

    def build_sort_context(self) -> SqlSortContext:
        """The sort context: only *sortable* fields resolve to columns.

        The same security gate as filtering: a field projected away has no
        column here, so ``?sort=secret`` raises rather than leaking its relative
        order.
        """
        sortable = self.get_sortable_fields()
        columns = {
            attr: self.table.c[column_name]
            for attr, column_name in self._column_for_attr.items()
            if attr in sortable
        }
        return SqlSortContext(columns=columns, id_column=self.id_column)

    def build_sort_converter(self) -> SqlSortConverter:
        """A converter over this resource's sort surface."""
        return SqlSortConverter(self.build_sort_context())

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
        """Build a :class:`SqlService` over ``ctx`` and a session maker.

        An explicit ``session_factory`` wins; otherwise the session maker is
        resolved from ``session_manager`` by ``connection_name``, which makes
        this method async.
        """
        return self.make_service(ctx if ctx is not None else {}, await self._resolve_maker())

    async def get_storage_key(self) -> StorageKey:
        """The ctx key a service of this resource stores its session under.

        Lets an escape-hatch caller seed a session into a ctx, exactly where this
        resource's service will look for it. Async because resolving the session
        maker can be (the manager is entered before any service is built).
        """
        return storage_key("sql", sql_storage_identity(await self._resolve_maker()))

    async def _resolve_maker(self) -> async_sessionmaker[AsyncSession]:
        """The session maker this resource's service opens sessions from."""
        if self._session_factory is not None:
            return self._session_factory
        manager = self._session_manager or get_sql_session_manager()
        return await manager.get_session_maker(self._connection_name)

    def make_service(
        self, ctx: MutableMapping[Any, Any], session_factory: async_sessionmaker[AsyncSession]
    ) -> Service[T, K]:
        """Build the service for this resource — the subclass seam.

        A variant adding an extra method (e.g. the auth key resource's
        ``find_by_key``) overrides this rather than :meth:`get_service`.
        """
        return SqlService(self, ctx, session_factory)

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
        """Enter the resource's runtime lifecycle (guards against double entry)."""
        if self._entered:
            raise ServiceError(f"{type(self).__name__} is already entered")
        self._entered = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Exit the resource's runtime lifecycle."""
        self._entered = False

    # ------------------------------------------------------------------
    # Model / table surface (escape hatches to SQLAlchemy)
    # ------------------------------------------------------------------

    @property
    def model(self) -> type[Any]:
        """The ORM model this resource serves."""
        return self._model

    @property
    def table(self) -> Table:
        """The SQLAlchemy table the model maps to."""
        return cast("Table", self._model.__table__)

    @property
    def metadata(self) -> Any:
        """The metadata holding this resource's table."""
        return self.table.metadata

    @property
    def id_column(self) -> Column[Any]:
        """The table column backing the identifier.

        Resolved through the attribute→column map, since the DTO field name is
        the mapper attribute and can differ from the column name.
        """
        return cast("Column[Any]", self.table.c[self._column_for_attr[self.get_id_field()]])
