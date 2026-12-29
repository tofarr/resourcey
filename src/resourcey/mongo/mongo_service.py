"""``MongoService`` — the action layer of the Mongo backend (issue #80).

Implements the eight standard actions against a duck-typed async collection, so
``mongomock`` substitutes for ``motor`` in tests. A document is the DTO's fields,
with the identifier stored under Mongo's ``_id``; ``UUID`` values are stored as
their string form and coerced back by Pydantic on read.

``search`` implements keyset cursor pagination ordered by the identifier by
default, or by a validated ``sort`` field with ``_id`` appended as a stable
tie-breaker. The cursor is the shared, tamper-proof codec, so a cursor reused
under a different sort is rejected.

This module imports no code outside the framework.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import UUID

from pydantic import BaseModel

from resourcey.core.dto import apply_operation_defaults
from resourcey.core.errors import ConflictError, InvalidInputError, UnsupportedFilterError
from resourcey.core.service import (
    DEFAULT_LIMIT,
    Action,
    Create,
    Delete,
    NotFoundError,
    Page,
    Service,
    ServiceError,
    StorageKey,
    Update,
)
from resourcey.encryption.encryption_fields import decrypt_fields, encrypt_fields, unwrap_secret
from resourcey.util.cursor import decode_cursor, encode_cursor
from resourcey.util.missing import MISSING
from resourcey.util.search_filter import AndFilter, SearchFilter
from resourcey.util.sort_order import SortOrder

if TYPE_CHECKING:
    from resourcey.encryption.encryption_service import EncryptionService
    from resourcey.mongo.mongo_resource import MongoResource

T = TypeVar("T", bound=BaseModel)
K = TypeVar("K")

# A Mongo query dict (``None`` = no restriction) and sort spec, both as ``motor`` expects.
Query = dict[str, Any] | None
SortSpec = list[tuple[str, int]]


def _is_duplicate_key_error(exc: Exception) -> bool:
    """Whether ``exc`` is pymongo's ``DuplicateKeyError``.

    Imported lazily: ``pymongo`` ships with the ``mongodb`` extra and the dev
    extra, but this module stays import-safe (like ``mongo_client``) when only
    a bare install is present.
    """
    try:
        from pymongo.errors import DuplicateKeyError
    except ImportError:  # pragma: no cover - the driver is absent
        return False
    return isinstance(exc, DuplicateKeyError)


def _encode_value(value: Any) -> Any:
    """Encode a value for storage / querying (``UUID`` -> string, datetimes to UTC)."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC)
    return value


class MongoService(Service[T, K]):
    """The standard actions over a Mongo collection, with keyset cursor pagination.

    Motor manages its own connection pool, so — unlike the SQL service — there is
    no per-request session to commit or close: each operation is atomic at the
    document level.
    """

    def __init__(
        self,
        resource: MongoResource[T, K],
        ctx: MutableMapping[Any, Any],
        collection: Any,
        storage_key: StorageKey,
    ) -> None:
        super().__init__()
        self._resource = resource
        self._ctx = ctx
        self._collection = collection
        self._storage_key = storage_key
        self._encrypted_fields = resource.get_encrypted_fields()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def __aenter__(self) -> MongoService[T, K]:
        await super().__aenter__()
        self._ctx.setdefault(self._storage_key, self._collection)
        return self

    # ------------------------------------------------------------------
    # Standard actions
    # ------------------------------------------------------------------

    async def create(self, payload: T) -> T:
        """Insert a DTO, filling omitted fields from create defaults; return the DTO.

        A duplicate key is translated from pymongo's ``DuplicateKeyError`` to
        :class:`ConflictError`, so the transport's ``409`` mapping does not need
        to know the driver.
        """
        data = apply_operation_defaults(
            self._resource.get_dto_declaration(), _payload_values(payload), "create"
        )
        document = self._to_document(data)
        try:
            result = await self._collection.insert_one(document)
        except Exception as exc:
            if _is_duplicate_key_error(exc):
                # The driver's message names the database, collection, index and the
                # duplicated value -- another row's data, handed to this caller. The
                # original is kept as ``__cause__`` for the server-side log.
                raise ConflictError(
                    f"{type(self._resource).__name__} write conflicted with an existing record"
                ) from exc
            raise
        document.setdefault("_id", getattr(result, "inserted_id", None))
        return self._from_document(document)

    async def read(self, id: K) -> T:  # noqa: A002
        """Fetch one DTO by id; raise :class:`NotFoundError` if absent."""
        document = await self._collection.find_one({"_id": _encode_value(id)})
        if document is None:
            raise NotFoundError(id)
        return self._from_document(document)

    async def update(self, payload: T, *, condition: SearchFilter[Any] | None = None) -> T | None:
        """Apply an update DTO (whose id field names the document); return the DTO or ``None``.

        Supplied fields are written; an omitted field with no update default is
        left unchanged (PATCH semantics). The id is never written.

        ``condition`` is ``$and``-merged into the update's query filter, so the
        check and the write are one atomic document operation. ``None`` means no
        document was written — an absent id or a failed condition.
        """
        id_field = self._resource.get_id_field()
        values = _payload_values(payload)
        id_value = values.get(id_field)
        if id_value is MISSING or id_value is None:
            raise ServiceError("update requires the identifier on the payload")
        data = {k: v for k, v in values.items() if k != id_field}
        data = apply_operation_defaults(self._resource.get_dto_declaration(), data, "update")
        updates = self._to_document(data)
        query = await self._write_query(id_value, condition)
        if updates:
            document = await self._collection.find_one_and_update(
                query, {"$set": updates}, return_document=True
            )
        else:
            document = await self._collection.find_one(query)
        if document is None:
            return None
        return self._from_document(document)

    async def delete(self, id: K, *, condition: SearchFilter[Any] | None = None) -> bool:  # noqa: A002
        """Delete by id; return whether a document was deleted.

        ``False`` means no document was deleted — an absent id or a failed
        ``condition``.
        """
        query = await self._write_query(id, condition)
        deleted = await self._collection.find_one_and_delete(query)
        return deleted is not None

    async def search(
        self,
        search_filter: SearchFilter[T] | None = None,
        sort_order: SortOrder[T] | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> Page[T]:
        """Return up to ``limit`` documents, with keyset pagination via ``cursor``.

        The filter is pushed into the query before the page is taken, and the
        next cursor is derived from the *same* ``sort_order`` the page was
        ordered and sought by.
        """
        query = await self._filter_query(search_filter)
        if query is _UNCONVERTIBLE:
            return await self._search_by_iteration(search_filter, sort_order, cursor, limit)
        predicate = self._cursor_predicate(cursor, sort_order)
        query = _merge_query(cast("Query", query), predicate)
        result = self._collection.find(query)
        sort_spec = self._sort_spec(sort_order)
        if sort_spec:
            result = result.sort(sort_spec)
        documents: list[dict[str, Any]] = await result.to_list(length=limit + 1)
        has_more = len(documents) > limit
        page_documents = documents[:limit]
        next_cursor = (
            self._next_cursor(page_documents[-1], sort_order)
            if has_more and page_documents
            else None
        )
        return Page(
            items=[self._from_document(doc) for doc in page_documents],
            limit=limit,
            next_cursor=next_cursor,
        )

    async def count(self, search_filter: SearchFilter[T] | None = None) -> int:
        """Return the number of documents matching ``search_filter`` (all when ``None``)."""
        query = await self._filter_query(search_filter)
        if query is _UNCONVERTIBLE:
            return len(await self._iterated_documents(search_filter))
        return int(await self._collection.count_documents(cast("Query", query) or {}))

    async def batch_read(self, ids: list[K]) -> list[T | None]:
        """Return DTOs positionally aligned with ``ids`` (``None`` for absent)."""
        if not ids:
            return []
        unique = list(dict.fromkeys(ids))
        encoded = [_encode_value(i) for i in unique]
        result = self._collection.find({"_id": {"$in": encoded}})
        documents: list[dict[str, Any]] = await result.to_list(length=len(unique))
        by_id = {doc["_id"]: self._from_document(doc) for doc in documents}
        return [by_id.get(_encode_value(i)) for i in ids]

    async def apply_edits(self, edits: list[Create[T] | Update[T] | Delete[K]]) -> list[T | None]:
        """Apply each :class:`Edit`; results align positionally with ``edits``.

        A create / update yields the resulting DTO; a delete or a miss yields
        ``None``. A node is refused unless the resource *declares* the matching
        action.
        """
        supported = self._resource.get_supported_actions()
        results: list[T | None] = []
        for edit in edits:
            if isinstance(edit, Create):
                if Action.CREATE not in supported:
                    raise InvalidInputError("a batch cannot create: create is not supported")
                results.append(await self.create(edit.item))
            elif isinstance(edit, Update):
                if Action.UPDATE not in supported:
                    raise InvalidInputError("a batch cannot update: update is not supported")
                results.append(await self.update(edit.item, condition=edit.condition))
            else:
                if Action.DELETE not in supported:
                    raise InvalidInputError("a batch cannot delete: delete is not supported")
                await self.delete(edit.id, condition=edit.condition)
                results.append(None)
        return results

    # ------------------------------------------------------------------
    # Filter pushdown
    # ------------------------------------------------------------------

    async def _filter_query(self, search_filter: SearchFilter[Any] | None) -> Any:
        """Translate ``search_filter`` into a Mongo query (all-or-nothing).

        Returns ``None`` for no restriction, a query dict, or the
        :data:`_UNCONVERTIBLE` sentinel when the resource opted into the in-memory
        fallback. Without that opt-in an unconvertible filter raises, since
        silently scanning every document behind a public ``GET`` is a DoS.
        """
        if search_filter is None:
            return None
        converter = self._resource.build_filter_converter()
        try:
            return await converter.apply(search_filter)
        except UnsupportedFilterError:
            if not self._resource.allow_filter_iteration:
                raise
            return _UNCONVERTIBLE

    async def _write_query(self, id_value: Any, condition: SearchFilter[Any] | None) -> Query:
        """The query for a conditional write: the id, ``$and``-merged with ``condition``.

        The in-memory fallback is **refused** here even when the resource opted
        into it: materialising ids and then writing would open a TOCTOU window.
        """
        query: Query = {"_id": _encode_value(id_value)}
        if condition is None:
            return query
        condition_query = await self._condition_query(condition)
        return _merge_query(query, cast("Query", condition_query))

    async def _condition_query(self, condition: SearchFilter[Any] | None) -> Any:
        """``condition`` as a query, or raise naming why the fallback is unusable.

        A write's condition is folded into the write statement itself, so it must
        be pushed down; the in-memory fallback would materialise ids and then
        write, which is a TOCTOU window.
        """
        if condition is None:
            return None
        try:
            converted = await self._filter_query(condition)
        except UnsupportedFilterError as exc:
            raise self._unconvertible_condition(condition) from exc
        if converted is _UNCONVERTIBLE:
            raise self._unconvertible_condition(condition)
        return converted

    def _unconvertible_condition(self, condition: SearchFilter[Any]) -> UnsupportedFilterError:
        return UnsupportedFilterError(
            f"A write's condition must be convertible to a Mongo query: the "
            f"in-memory iteration fallback is read-only, so it is never used here. "
            f"{type(condition).__name__} has no rule; add one to "
            f"{type(self._resource).__name__}.get_filter_rules() to push it down."
        )

    async def _iterated_documents(self, search_filter: SearchFilter[Any] | None) -> list[Any]:
        """The opt-in fallback: every document matching ``search_filter`` in memory."""
        dto_type = self._resource.get_dto_type()
        cap = self._resource.max_iterated_documents
        # Push the conjuncts that convert on their own into the scan so the cap
        # bounds the scoped candidate set, not the whole collection; the full
        # filter is still evaluated in memory below.
        base = await self._pushed_query(search_filter)
        result = self._collection.find(base)
        documents: list[dict[str, Any]] = await result.to_list(length=cap + 1)
        if len(documents) > cap:
            raise UnsupportedFilterError(
                f"The in-memory filter fallback would scan more than {cap} documents of "
                f"{type(self._resource).__name__}; add a rule to get_filter_rules() to "
                "push the filter down, or raise max_iterated_documents."
            )
        if search_filter is None:
            return documents
        return [
            doc
            for doc in documents
            if search_filter.matches(dto_type.model_validate(self._raw_dto(doc)))
        ]

    async def _pushed_query(self, search_filter: SearchFilter[Any] | None) -> Query:
        """The convertible conjuncts of a top-level AND, merged into one query.

        ``_iterated_documents`` evaluates the full filter in memory, so a pushed
        subset only narrows the scan. A non-AND tree is not split: pushing one
        arm of an OR would over-restrict the scan and drop rows.
        """
        if not isinstance(search_filter, AndFilter):
            return None
        converter = self._resource.build_filter_converter()
        query: Query = None
        for child in search_filter.filters:
            if not isinstance(child, SearchFilter):
                continue
            try:
                part = await converter.condition(child)
            except UnsupportedFilterError:
                continue
            if part:
                query = _merge_query(query, part)
        return query

    async def _search_by_iteration(
        self,
        search_filter: SearchFilter[Any] | None,
        sort_order: SortOrder[Any] | None,
        cursor: str | None,
        limit: int,
    ) -> Page[T]:
        """The opt-in fallback: materialise matching ids, then page within them."""
        matching = await self._iterated_documents(search_filter)
        ids = [doc["_id"] for doc in matching]
        predicate = self._cursor_predicate(cursor, sort_order)
        query: Query = {"_id": {"$in": ids}}
        query = _merge_query(query, predicate)
        result = self._collection.find(query)
        sort_spec = self._sort_spec(sort_order)
        if sort_spec:
            result = result.sort(sort_spec)
        documents: list[dict[str, Any]] = await result.to_list(length=limit + 1)
        has_more = len(documents) > limit
        page_documents = documents[:limit]
        next_cursor = (
            self._next_cursor(page_documents[-1], sort_order)
            if has_more and page_documents
            else None
        )
        return Page(
            items=[self._from_document(doc) for doc in page_documents],
            limit=limit,
            next_cursor=next_cursor,
        )

    # ------------------------------------------------------------------
    # Cursor + sort helpers
    # ------------------------------------------------------------------

    def _encryption(self) -> EncryptionService:
        return self._resource._encryption_service

    def _sort_spec(self, sort_order: SortOrder[Any] | None) -> SortSpec:
        """The Mongo sort spec (``_id`` ascending is the default order)."""
        if sort_order is None:
            return [("_id", 1)]
        return self._resource.build_sort_converter().apply(sort_order)

    def _cursor_predicate(self, cursor: str | None, sort_order: SortOrder[Any] | None) -> Query:
        """The keyset query for ``cursor``, bound to the request's sort.

        A cursor built for a different ``(sort field, direction)`` is rejected
        rather than applied against the wrong field.
        """
        if cursor is None:
            return None
        cursor_field, cursor_ascending, sort_key, id_value = self._decode(cursor)
        attribute = getattr(sort_order, "attribute", None)
        expected_ascending = not bool(getattr(sort_order, "descending", False))
        if cursor_field != attribute or cursor_ascending != expected_ascending:
            raise InvalidInputError(
                "Cursor was built for a different sort than the current request; "
                "start a new search without a cursor when changing sort."
            )
        if sort_order is None:
            return {"_id": {"$gt": _encode_value(id_value)}}
        field = self._resource.mongo_field_for(cast("str", attribute))
        return _keyset_query(
            field, _encode_value(sort_key), _encode_value(id_value), cursor_ascending
        )

    def _decode(self, cursor: str) -> tuple[str | None, bool, Any, Any]:
        """Decrypt and validate a cursor, mapping malformed input to a 400."""
        try:
            return decode_cursor(self._encryption(), cursor)
        except (ValueError, KeyError, TypeError) as exc:
            raise InvalidInputError(f"Invalid or tampered cursor: {exc}") from exc

    def _next_cursor(self, document: dict[str, Any], sort_order: SortOrder[Any] | None) -> str:
        """Encode the cursor pointing past ``document`` under the resolved ``sort_order``."""
        id_value = document["_id"]
        attribute = getattr(sort_order, "attribute", None)
        sort_field = attribute if attribute is not None else None
        ascending = not bool(getattr(sort_order, "descending", False))
        if attribute is None:
            sort_key = id_value
        else:
            sort_key = document.get(self._resource.mongo_field_for(attribute))
        return encode_cursor(
            self._encryption(),
            sort_field=sort_field,
            ascending=ascending,
            sort_key=sort_key,
            id_value=id_value,
        )

    # ------------------------------------------------------------------
    # Document <-> DTO projection
    # ------------------------------------------------------------------

    def _to_document(self, data: dict[str, Any]) -> dict[str, Any]:
        """Rename DTO field keys to Mongo field names, encrypting and encoding their values."""
        data = encrypt_fields(self._encryption(), data, self._encrypted_fields)
        return {
            self._resource.mongo_field_for(name): _encode_value(unwrap_secret(value))
            for name, value in data.items()
        }

    def _raw_dto(self, document: dict[str, Any]) -> dict[str, Any]:
        """A document's fields keyed by DTO attribute name (secrets decrypted, others left encoded)."""
        id_field = self._resource.get_id_field()
        values: dict[str, Any] = {}
        for name in self._resource.get_dto_declaration().__dto_fields__:
            mongo_field = self._resource.mongo_field_for(name)
            if mongo_field in document:
                values[name] = document[mongo_field]
        if "_id" in document:
            values[id_field] = document["_id"]
        return decrypt_fields(
            self._encryption(),
            values,
            self._encrypted_fields,
            allow_plaintext=self._resource.allow_plaintext_secrets,
        )

    def _from_document(self, document: dict[str, Any]) -> T:
        """Project a Mongo document into a DTO, running the migration-on-read hook."""
        migrated = self._resource.migrate_document(dict(document))
        return self._resource.get_dto_type().model_validate(self._raw_dto(migrated))


def _payload_values(payload: Any) -> dict[str, Any]:
    """The explicitly supplied (non-``MISSING``) fields of a DTO instance."""
    return {name: value for name, value in payload.__dict__.items() if value is not MISSING}


def _merge_query(base: Query, extra: Query) -> Query:
    """Merge two Mongo query dicts, preserving both as an ``$and``."""
    if base is None:
        return extra
    if extra is None:
        return base
    return {"$and": [base, extra]}


def _keyset_query(field: str, cursor_key: Any, cursor_id: Any, ascending: bool) -> Query:
    """Build the Mongo query that seeks past the cursor document.

    Ordering is ``(sort_key, _id)`` with the sort key in the requested direction
    and ``_id`` *always ascending*. Only the sort-key comparison mirrors for
    descending, never the tie-breaker.

    Mongo places ``null`` first ascending and last descending, so a ``None``
    cursor key sits in the null block and is seeked past within that block.
    """
    if ascending:
        if cursor_key is None:
            return {"$or": [{field: {"$ne": None}}, {field: None, "_id": {"$gt": cursor_id}}]}
        return {
            "$or": [
                {field: {"$gt": cursor_key}},
                {field: cursor_key, "_id": {"$gt": cursor_id}},
            ]
        }
    if cursor_key is None:
        return {field: None, "_id": {"$gt": cursor_id}}
    return {
        "$or": [
            {field: {"$lt": cursor_key}},
            {field: cursor_key, "_id": {"$gt": cursor_id}},
            {field: None},
        ]
    }


# Sentinel returned by ``_filter_query`` when a filter is unconvertible and the
# resource opted into the in-memory iteration fallback (a query dict is never
# this object, so it is unambiguous).
_UNCONVERTIBLE: Any = object()
