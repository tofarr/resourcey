"""The policy-enforcing service wrapper (issue #127).

:class:`AuthorizedService` wraps a resource's own service and enforces a set of
:class:`~resourcey.auth.auth_policy.Policy` objects on every action before
delegating. Its filter for an action is the **OR-combination** of every policy's
reduction (the union model), so a ``DenyAll`` contributes nothing; an empty set
is fail-closed.

Per-action enforcement:

* **create** — a denied policy raises :class:`ForbiddenError` (403). An
  owner-defining policy's :meth:`~resourcey.auth.auth_policy.Policy.create_stamp`
  is forced onto the payload, overriding anything the caller supplied.
* **read** — an out-of-scope row raises :class:`NotFoundError` (404) rather than
  403, so a non-permitted id does not leak its existence.
* **update** / **delete** — the policy filter is folded into the write's own
  ``condition`` (AND) and pushed to the backend, so scope is enforced atomically
  with the write (no read-then-write race).
* **search** / **count** — the policy's filter is ``and_``-combined with the
  caller's request filter and pushed down, so a denied policy yields an empty page
  / a count of 0 rather than an error.
* **batch_read** / **apply_edits** — out-of-scope positions write nothing and are
  ``None``, positionally aligned with the input.
* **custom actions** — :meth:`AuthorizedService.authorize` checks one specific
  row for a capability the resource declares outside the standard seven, and
  raises ``404`` for an out-of-scope or absent row. No route is generated for
  it: a hand-written route calls ``authorize`` and proceeds.

The wrapper enters its inner service and delegates
:meth:`serialization_context` to it, so a one-time secret reveal survives
wrapping.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, Generic, TypeVar, cast

from pydantic import TypeAdapter, ValidationError

from resourcey.auth.auth_policy import Policy
from resourcey.core.errors import ResourceyConfigError
from resourcey.core.service import (
    DEFAULT_LIMIT,
    Action,
    Create,
    Delete,
    ForbiddenError,
    NotFoundError,
    Page,
    Service,
    Update,
)
from resourcey.util.missing import MISSING
from resourcey.util.search_filter import NoMatchFilter, SearchFilter, and_, or_
from resourcey.util.sort_order import SortOrder

T = TypeVar("T")
K = TypeVar("K")


class AuthorizedService(Service[T, K], Generic[T, K]):
    """A service proxy that enforces a :class:`Policy` before delegating.

    The DTO type is nominal — the inner service returns DTOs and the transport
    projects them onto the resource's REST models. ``user_id`` is passed to
    every policy reduction so a scoping policy can narrow rows.
    """

    def __init__(
        self,
        inner: Service[T, K],
        *,
        policies: Policy | Sequence[Policy],
        id_field: str,
        resource_name: str,
        user_id: uuid.UUID | None = None,
        response_private: bool = False,
        custom_actions: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__()
        self._inner = inner
        # Accept a bare ``Policy`` for ergonomics.
        self._policies: list[Policy] = (
            [policies] if isinstance(policies, Policy) else list(policies)
        )
        self._id_field = id_field
        self._resource_name = resource_name
        self._user_id = user_id
        # The custom actions the resource declares. Empty by default, so
        # ``authorize`` refuses every name on a resource that declares none.
        self._custom_actions = frozenset(str(a) for a in custom_actions)
        self._owns_inner = False
        self.set_response_private(response_private)

    # ------------------------------------------------------------------
    # Cache privacy
    # ------------------------------------------------------------------

    def response_is_private(self) -> bool:
        """Whether this service's responses are caller-scoped.

        The wrapper's own flag (set from the resolved policies) is the important
        one: an ``Owner`` policy narrows rows even though the inner storage is
        principal-agnostic.
        """
        return self._response_private or self._inner.response_is_private()

    # ------------------------------------------------------------------
    # Lifecycle (delegated to the inner service)
    # ------------------------------------------------------------------

    async def __aenter__(self) -> AuthorizedService[T, K]:
        await super().__aenter__()
        # An inner already entered stays owned by whoever opened it.
        if not self._inner.entered:
            await self._inner.__aenter__()
            self._owns_inner = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._owns_inner and self._inner.entered:
            await self._inner.__aexit__(*exc)
            self._owns_inner = False
        await super().__aexit__(*exc)

    # ------------------------------------------------------------------
    # Serialization context (delegated to the inner service)
    # ------------------------------------------------------------------

    def serialization_context(self) -> dict[str, Any] | None:
        """The inner service's serialization context.

        Delegated, not the wrapper's own: the inner service decides a response's
        context (e.g. a one-time secret reveal).
        """
        return self._inner.serialization_context()

    # ------------------------------------------------------------------
    # Permission filter resolution
    # ------------------------------------------------------------------

    async def _permission_filter(self, action: Action | str) -> SearchFilter[Any]:
        """The OR-combination of every policy's filter for ``action``.

        An empty list yields a ``NoMatchFilter`` (fail-closed). A ``NoMatchFilter``
        child is the identity of the union, so a ``DenyAll`` never suppresses
        another policy's grant.
        """
        reductions = [
            await policy.to_search_filter(self._user_id, action) for policy in self._policies
        ]
        return or_(*reductions)

    # ------------------------------------------------------------------
    # Standard actions
    # ------------------------------------------------------------------

    async def create(self, payload: T) -> T:
        filt = await self._permission_filter(Action.CREATE)
        if isinstance(filt, NoMatchFilter):
            raise ForbiddenError(self._resource_name, Action.CREATE.value)
        return await self._inner.create(self._stamp_owner(payload))

    async def read(self, id: K) -> T:  # noqa: A002
        result = await self._inner.read(id)
        filt = await self._permission_filter(Action.READ)
        if result is None or not filt.matches(result):
            raise NotFoundError(id)
        return result

    async def update(self, payload: T, *, condition: SearchFilter[Any] | None = None) -> T | None:
        """Apply an in-scope update, folding the policy filter into the write.

        A miss — absent, out of scope, or a failed caller condition — is a 404, so
        a denied row is indistinguishable from an absent one.
        """
        filt = await self._permission_filter(Action.UPDATE)
        result = await self._inner.update(payload, condition=_combine(filt, condition))
        if result is None:
            raise NotFoundError(self._payload_id(payload))
        return result

    async def delete(self, id: K, *, condition: SearchFilter[Any] | None = None) -> bool:  # noqa: A002
        """Delete an in-scope row, folding the policy filter into the write.

        As :meth:`update`, so a denied row (and an absent one) is a 404.
        """
        filt = await self._permission_filter(Action.DELETE)
        deleted = await self._inner.delete(id, condition=_combine(filt, condition))
        if not deleted:
            raise NotFoundError(id)
        return deleted

    async def search(
        self,
        search_filter: SearchFilter[T] | None = None,
        sort_order: SortOrder[T] | None = None,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> Page[T]:
        perm = await self._permission_filter(Action.SEARCH)
        combined = and_(perm, search_filter) if search_filter is not None else perm
        return await self._inner.search(combined, sort_order, cursor, limit)

    async def count(self, search_filter: SearchFilter[T] | None = None) -> int:
        perm = await self._permission_filter(Action.COUNT)
        combined = and_(perm, search_filter) if search_filter is not None else perm
        return await self._inner.count(combined)

    async def batch_read(self, ids: list[K]) -> list[T | None]:
        results = await self._inner.batch_read(ids)
        filt = await self._permission_filter(Action.BATCH_READ)
        return [item if item is not None and filt.matches(item) else None for item in results]

    # ------------------------------------------------------------------
    # Custom actions
    # ------------------------------------------------------------------

    async def authorize(self, action: str, id: K) -> T:  # noqa: A002
        """Return the row if the principal may perform ``action`` on it.

        The enforcement seam for a capability that is not one of the standard
        seven — a streaming proxy, a secret reveal, a websocket upgrade. Such a
        route is hand-written (a generated ``POST /{resource}/{id}/{action}``
        returning a row would be the wrong shape for all three), so it calls
        this and proceeds; the framework supplies no route for it.

        Raises :class:`NotFoundError` when the row is absent **or** out of
        scope, so a non-permitted id does not leak its existence — the same
        posture as :meth:`read`. Raises :class:`ResourceyConfigError` when the
        resource does not declare ``action``, which is a programming error
        rather than a request error.

        Note that this is a check, not a grant of the standard actions: holding
        ``read`` does not imply any custom action, and vice versa.

        The returned row is **unprojected**: it is the inner resource's DTO, so
        it still carries every field the resource stores — including fields a
        :class:`~resourcey.view.resource_view.ResourceView` hides from its read
        response. Projection is a transport concern that only the generated
        routes apply. A hand-written route that serialises this row must project
        it through ``resource.get_rest_models().read_response`` itself, or it
        will serve hidden fields.
        """
        declared = {str(a) for a in self._custom_actions}
        if str(action) not in declared:
            raise ResourceyConfigError(
                f"{self._resource_name} does not declare the custom action {str(action)!r}; "
                f"declared: {sorted(declared)}. Add it to get_custom_actions()."
            )
        result = await self._inner.read(id)
        filt = await self._permission_filter(action)
        if result is None or not filt.matches(result):
            raise NotFoundError(id)
        return result

    async def apply_edits(self, edits: list[Create[T] | Update[T] | Delete[K]]) -> list[T | None]:
        """Apply only in-scope edits; other positions are ``None``.

        Each kind is gated on **its own** action — a ``Create`` on ``CREATE``, an
        ``Update`` on ``UPDATE``, a ``Delete`` on ``DELETE`` — so a policy that
        grants one write while denying another is enforced per node. Gating a
        create on a shared write action would let a caller who may update but
        not create insert rows through a batch. The policy filter for an update /
        delete is folded into that node's own condition, so the backend enforces
        scope atomically with the write.
        """
        filters: dict[Action | str, SearchFilter[Any]] = {}
        flags: list[bool] = []
        permitted: list[Create[T] | Update[T] | Delete[K]] = []
        for edit in edits:
            if isinstance(edit, Create):
                allowed = not isinstance(
                    await self._action_filter(filters, Action.CREATE), NoMatchFilter
                )
                flags.append(allowed)
                if allowed:
                    permitted.append(Create(item=self._stamp_owner(edit.item)))
                continue
            # An update / delete with no identifier cannot be scoped, so it is a miss.
            target = edit.id if isinstance(edit, Delete) else self._payload_id(edit.item)
            if target is MISSING or target is None:
                flags.append(False)
                continue
            flags.append(True)
            action = Action.UPDATE if isinstance(edit, Update) else Action.DELETE
            filt = await self._action_filter(filters, action)
            if isinstance(edit, Update):
                permitted.append(Update(item=edit.item, condition=_combine(filt, edit.condition)))
            else:
                permitted.append(Delete(id=edit.id, condition=_combine(filt, edit.condition)))
        if not permitted:
            return [None] * len(edits)
        edited = iter(await self._inner.apply_edits(permitted))
        return [next(edited) if allowed else None for allowed in flags]

    async def _action_filter(
        self, cache: dict[Action | str, SearchFilter[Any]], action: Action | str
    ) -> SearchFilter[Any]:
        """The permission filter for ``action``, resolved at most once per call.

        A batch usually touches one or two kinds, so resolving lazily avoids
        asking every policy about an action the batch never uses.
        """
        if action not in cache:
            cache[action] = await self._permission_filter(action)
        return cache[action]

    def _stamp_owner(self, payload: T) -> T:
        """Force every owner field a policy declares, whatever the caller sent.

        A create is unscoped — there is no row to scope yet — so ownership would
        otherwise be whatever the request body says. Only fields the payload
        model actually declares are stamped: an owner column that is not
        client-writable is filled by the resource itself.
        """
        stamp: dict[str, Any] = {}
        for policy in self._policies:
            stamp.update(policy.create_stamp(self._user_id))
        if not stamp:
            return payload
        fields = getattr(type(payload), "model_fields", None)
        if fields is None:
            return payload
        applied: dict[str, Any] = {}
        for name, value in stamp.items():
            if name not in fields:
                continue
            coerced = self._coerce_stamp(name, fields[name].annotation, value)
            if getattr(payload, name, MISSING) != coerced:
                applied[name] = coerced
        if not applied:
            return payload
        pydantic_payload = cast("Any", payload)
        return cast("T", pydantic_payload.model_copy(update=applied))

    def _coerce_stamp(self, name: str, annotation: Any, value: Any) -> Any:
        """Validate a policy's stamp against the field's declared type.

        ``model_copy(update=...)`` does not validate, so a UUID principal id
        stamped onto a ``str`` owner column would be stored as-is. Validate, and
        fall back to ``str`` for string-shaped fields; a genuinely incompatible
        policy is a config error, not a silently mistyped row.
        """
        try:
            return TypeAdapter(annotation).validate_python(value)
        except ValidationError as exc:
            if value is not None:
                try:
                    return TypeAdapter(annotation).validate_python(str(value))
                except ValidationError:
                    pass
            raise ResourceyConfigError(
                f"{self._resource_name}: a policy stamped {name!r} with "
                f"{type(value).__name__}, which does not fit the field type"
            ) from exc

    def _payload_id(self, payload: T) -> Any:
        """The identifier carried on an update payload (``MISSING`` if absent)."""
        return getattr(payload, self._id_field, MISSING)


def _combine(
    policy_filter: SearchFilter[Any], condition: SearchFilter[Any] | None
) -> SearchFilter[Any]:
    """Fold the caller's ``condition`` under ``policy_filter`` (AND).

    ``and_`` normalisation means an ``AllFilter`` policy drops out and a
    ``NoMatchFilter`` policy annihilates the condition, so a denied write misses
    (``None`` / ``False``) rather than raising a distinguishable error.
    """
    if condition is None:
        return policy_filter
    return and_(policy_filter, condition)
