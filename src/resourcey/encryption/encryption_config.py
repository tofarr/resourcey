"""Encryption key configuration (issue #78).

``EncryptionKeysConfig`` parses the process-wide prefix: the single
``encryption_key`` (used for all new encryption) and a ``decryption_keys`` list
(every key that may decrypt existing data, enabling rotation). A *partially*
specified key is a hard error.

An absent key does **not** fall back to a published value. A predictable default
would let anyone who has read this source forge session cookies, cursors and
signed download URLs, and decrypt every secret field -- a full authentication
bypass behind a log line. The fallback is therefore a **random per-process
key**: unguessable, but unreadable by another worker and lost on restart, which
fails loudly instead of silently. An operator who wants a stable key in local
development opts in explicitly with ``APP_ALLOW_INSECURE_DEFAULT_KEY=true``,
which restores the documented ``changeme`` value and warns.

This module imports no code outside the framework.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any, Self

from pydantic import BaseModel, Field, SecretStr, field_serializer, model_validator

from resourcey.config.config_base import BaseConfig
from resourcey.core.errors import ResourceyConfigError

logger = logging.getLogger(__name__)

# The published key used only when the operator explicitly opts in. Anyone can
# read it, so it is safe for nothing but local development.
INSECURE_DEFAULT_KEY = "changeme"

# Entropy in the per-process fallback key; 32 bytes is the AES-256 key size the
# JWE registry pins.
_FALLBACK_KEY_BYTES = 32


def _warn_default_key(headline: str, consequence: str) -> None:
    """Log a warning naming the situation, the variable that fixes it, and why it matters."""
    logger.warning(
        "⚠️ %s. Set %s_ENCRYPTION_KEY_VALUE in a non dev environment. %s",
        headline,
        BaseConfig.get_prefix(),
        consequence,
    )


def _insecure_default_key() -> EncryptionKeyConfig:
    """The published dev key, returned only after an explicit opt-in."""
    _warn_default_key(
        "Using the insecure default encryption key",
        "The insecure 'changeme' key is in use: anyone can forge session cookies, "
        "cursors and download URLs, and decrypt stored secrets.",
    )
    return EncryptionKeyConfig(value=SecretStr(INSECURE_DEFAULT_KEY))


def _random_default_key() -> EncryptionKeyConfig:
    """A random per-process key: unguessable, but not stable across restarts."""
    _warn_default_key(
        "No encryption key configured; using a random per-process key",
        "Sessions, cursors, signed URLs and encrypted fields become unreadable "
        "when the process restarts, and other workers cannot read them.",
    )
    return EncryptionKeyConfig(value=SecretStr(secrets.token_urlsafe(_FALLBACK_KEY_BYTES)))


class EncryptionKeyConfig(BaseModel):
    """Configuration for a single encryption / decryption key.

    ``id`` is carried in the JWE ``kid`` header so the correct decryption key can
    be selected on read. ``value`` serializes as redacted unless an
    ``expose_secrets`` serialization context is set.
    """

    id: str = "default"
    value: SecretStr

    @field_serializer("value")
    def _serialize_value(self, value: SecretStr, info: Any) -> str:
        if info.context and info.context.get("expose_secrets"):
            return value.get_secret_value()
        return str(value)


class EncryptionKeysConfig(BaseConfig):
    """Root config block for the encryption keys.

    The key is resolved at validation time: an explicitly supplied
    ``encryption_key`` wins, otherwise a random per-process key is generated
    (or the published ``changeme`` key when ``allow_insecure_default_key`` is
    set). The encryption key is auto-included in ``decryption_keys`` when
    missing, so rotation works without breaking previously encrypted values.
    """

    encryption_key: EncryptionKeyConfig | None = None
    decryption_keys: list[EncryptionKeyConfig] = Field(default_factory=list)
    allow_insecure_default_key: bool = False
    """Opt in to the published ``changeme`` key (``APP_ALLOW_INSECURE_DEFAULT_KEY``).

    Local development only: anyone can forge a credential or decrypt data
    encrypted with it.
    """

    @model_validator(mode="after")
    def _resolve_keys(self) -> Self:
        """Fill the absent key, then make sure it is decryptable."""
        if self.encryption_key is None:
            self.encryption_key = (
                _insecure_default_key()
                if self.allow_insecure_default_key
                else _random_default_key()
            )
        enc_key_id = self.encryption_key.id
        if not any(k.id == enc_key_id for k in self.decryption_keys):
            self.decryption_keys = [self.encryption_key, *self.decryption_keys]
        return self

    @property
    def resolved_encryption_key(self) -> EncryptionKeyConfig:
        """The key used for new encryption (never ``None`` after validation)."""
        if self.encryption_key is None:  # pragma: no cover - the validator fills it
            raise ResourceyConfigError(
                "encryption_key was not resolved; construct the config first"
            )
        return self.encryption_key
