"""Encrypt / decrypt the secret fields of a record at the storage boundary (issue #202).

Both storage backends call these with a record keyed by DTO field name, so the
at-rest behaviour (what is encrypted, how ``None`` and legacy values are
treated) is defined once.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any

from pydantic import SecretStr

from resourcey.core.service import ServiceError
from resourcey.encryption.encryption_service import EncryptionService

logger = logging.getLogger(__name__)


def unwrap_secret(value: Any) -> Any:
    """A :class:`~pydantic.SecretStr` as its plaintext; anything else unchanged."""
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def encrypt_fields(
    encryption: EncryptionService, record: dict[str, Any], names: Collection[str]
) -> dict[str, Any]:
    """A copy of ``record`` with each ``names`` field encrypted (``None`` stays ``None``)."""
    result = dict(record)
    for name in names:
        value = unwrap_secret(result.get(name))
        if value is not None:
            result[name] = encryption.encrypt_value(str(value))
    return result


def decrypt_fields(
    encryption: EncryptionService,
    record: dict[str, Any],
    names: Collection[str],
    *,
    allow_plaintext: bool = False,
) -> dict[str, Any]:
    """A copy of ``record`` with each ``names`` field decrypted.

    A value that is not ciphertext is a row whose field was never encrypted. That
    is refused by default: an unauthenticated value is not a secret this service
    decrypted, it is data that bypassed the storage boundary -- a row written
    before encryption was enabled, or a write that went around the service. Reading
    it back as plaintext would launder it into a field the application trusts as
    encrypted. ``allow_plaintext=True`` is the explicit, per-resource opt-in for
    draining such a backlog.

    Ciphertext that fails authentication or names an unknown key raises either
    way, so a wrong or rotated-away key is never read as plaintext.
    """
    result = dict(record)
    for name in names:
        value = unwrap_secret(result.get(name))
        if not isinstance(value, str):
            continue
        if encryption.is_ciphertext(value):
            result[name] = encryption.decrypt_value(value)
        elif not allow_plaintext:
            logger.warning(
                "%r is stored as plaintext, not ciphertext; set the resource's "
                "allow_plaintext_secrets=True to read a pre-encryption backlog",
                name,
            )
            raise ServiceError(
                "A stored secret could not be read; the resource is misconfigured"
            )
    return result
