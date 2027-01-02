"""Resolving a lazily-provided session source.

A store is often built before its engine connects (a
:class:`~resourcey.sql.session_manager.SqlSessionManager` only hands out makers
once it is entered), so every session-backed store accepts the same two shapes:
an ``async_sessionmaker``, or a zero-arg callable returning one — sync or async.
This module owns that resolution so the stores agree on it.
"""

from __future__ import annotations

import inspect
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def resolve_session_maker(
    source: async_sessionmaker[AsyncSession] | Any,
) -> async_sessionmaker[AsyncSession]:
    """``source`` as an ``async_sessionmaker``, awaiting a callable that returns one."""
    maker = source if isinstance(source, async_sessionmaker) else source()
    if inspect.isawaitable(maker):
        maker = await maker
    return cast(async_sessionmaker[AsyncSession], maker)
