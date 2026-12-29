"""Tests for the ``encryption`` package (issue #78, config #111).

Covers the migrated ``EncryptionService`` (value + JWE-token paths), the key
config (including the ``encryption_key`` / ``decryption_keys`` rotation model
and the ``kid`` header), the ``dir`` + ``A256GCM``-only registry, construction
from an injected config instance, the ``BaseConfig`` env surface with its dev
default, and the process-wide lookup.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from resourcey.config.config_base import _reset_config_prefix
from resourcey.core.errors import ResourceyConfigError
from resourcey.encryption import encryption_config as encryption_config_module
from resourcey.encryption.encryption_config import (
    EncryptionKeyConfig,
    EncryptionKeysConfig,
)
from resourcey.encryption.encryption_service import (
    EncryptionService,
    clear_encryption_service_cache,
    get_encryption_service,
    utc_now,
)
from resourcey.sql.sql_config import SqlConfig


@pytest.fixture(autouse=True)
def _clean() -> None:
    """Reset the prefix latch and the process-wide service between cases."""
    _reset_config_prefix()
    clear_encryption_service_cache()
    EncryptionKeysConfig.clear_instance_cache()
    yield
    clear_encryption_service_cache()
    EncryptionKeysConfig.clear_instance_cache()
    _reset_config_prefix()


def _service(
    key_id: str = "test", secret: str = "test-secret-key-for-cursors"
) -> EncryptionService:
    return EncryptionService(
        EncryptionKeysConfig(encryption_key=EncryptionKeyConfig(id=key_id, value=secret))
    )


# ---------------------------------------------------------------------------
# Key config
# ---------------------------------------------------------------------------


def test_encryption_key_is_auto_included_in_decryption_keys():
    config = EncryptionKeysConfig(
        encryption_key=EncryptionKeyConfig(id="primary", value="s"),
        decryption_keys=[EncryptionKeyConfig(id="old", value="o")],
    )
    assert [k.id for k in config.decryption_keys] == ["primary", "old"]


def test_existing_encryption_key_is_not_duplicated():
    enc = EncryptionKeyConfig(id="primary", value="s")
    config = EncryptionKeysConfig(encryption_key=enc, decryption_keys=[enc])
    assert len(config.decryption_keys) == 1


def test_key_serialization_redacts_by_default():
    config = EncryptionKeysConfig(encryption_key=EncryptionKeyConfig(id="k", value="super-secret"))
    dumped = config.model_dump()
    assert "super-secret" not in str(dumped)


def test_key_serialization_exposes_secrets_with_context():
    config = EncryptionKeysConfig(encryption_key=EncryptionKeyConfig(id="k", value="super-secret"))
    dumped = config.model_dump(context={"expose_secrets": True})
    assert dumped["encryption_key"]["value"] == "super-secret"


# ---------------------------------------------------------------------------
# BaseConfig env surface + dev default (issue #111)
# ---------------------------------------------------------------------------


def test_absent_key_generates_a_random_key_and_warns(monkeypatch, caplog):
    monkeypatch.delenv("APP_ENCRYPTION_KEY_ID", raising=False)
    monkeypatch.delenv("APP_ENCRYPTION_KEY_VALUE", raising=False)
    monkeypatch.delenv("APP_ALLOW_INSECURE_DEFAULT_KEY", raising=False)
    with caplog.at_level(logging.WARNING, logger="resourcey.encryption.encryption_config"):
        config = EncryptionKeysConfig.get_instance()
    value = config.resolved_encryption_key.value.get_secret_value()
    assert value != "changeme"
    assert len(value) >= 32
    assert "No encryption key configured" in caplog.text
    assert "random per-process key" in caplog.text
    assert "APP_ENCRYPTION_KEY_VALUE" in caplog.text
    # The random fallback is registered for decryption like any other key.
    assert [k.id for k in config.decryption_keys] == [config.resolved_encryption_key.id]


def test_default_keys_are_not_shared_between_configs():
    """An absent key must not be a constant: two configs get different keys."""
    first = EncryptionKeysConfig()
    second = EncryptionKeysConfig()
    assert (
        first.resolved_encryption_key.value.get_secret_value()
        != second.resolved_encryption_key.value.get_secret_value()
    )
    token = EncryptionService(first).encrypt_value("hi")
    assert EncryptionService(first).decrypt_value(token) == "hi"
    with pytest.raises(ValueError):
        EncryptionService(second).decrypt_value(token)


def test_insecure_default_key_is_opt_in(monkeypatch, caplog):
    """The published key is available only when the operator asks for it."""
    monkeypatch.delenv("APP_ENCRYPTION_KEY_ID", raising=False)
    monkeypatch.delenv("APP_ENCRYPTION_KEY_VALUE", raising=False)
    monkeypatch.setenv("APP_ALLOW_INSECURE_DEFAULT_KEY", "true")
    with caplog.at_level(logging.WARNING, logger="resourcey.encryption.encryption_config"):
        config = EncryptionKeysConfig.get_instance()
    assert config.resolved_encryption_key.value.get_secret_value() == "changeme"
    assert "insecure default encryption key" in caplog.text
    assert "anyone can forge" in caplog.text


def test_present_key_suppresses_the_warning(monkeypatch, caplog):
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "prod")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "s3cret")
    with caplog.at_level(logging.WARNING, logger="resourcey.encryption.encryption_config"):
        config = EncryptionKeysConfig.get_instance()
    assert config.resolved_encryption_key.id == "prod"
    assert config.resolved_encryption_key.value.get_secret_value() == "s3cret"
    assert "No encryption key configured" not in caplog.text
    assert "insecure default encryption key" not in caplog.text


def test_parses_decryption_keys_from_env(monkeypatch):
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "prod")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "s3cret")
    monkeypatch.setenv("APP_DECRYPTION_KEYS_0_ID", "old")
    monkeypatch.setenv("APP_DECRYPTION_KEYS_0_VALUE", "oldsecret")
    config = EncryptionKeysConfig.get_instance()
    # The encryption key is auto-included ahead of the rotated-out keys.
    assert [k.id for k in config.decryption_keys] == ["prod", "old"]


def test_default_key_is_generated_per_construction_not_at_class_definition(monkeypatch):
    """The fallback key is generated when a config is built, not at import."""
    calls: list[int] = []
    original = encryption_config_module._random_default_key

    def spy() -> EncryptionKeyConfig:
        calls.append(1)
        return original()

    monkeypatch.setattr(encryption_config_module, "_random_default_key", spy)
    assert calls == []  # importing / declaring the class did not generate a key
    EncryptionKeysConfig()
    assert len(calls) == 1
    EncryptionKeysConfig()
    assert len(calls) == 2


def test_partial_key_is_a_hard_error_naming_the_field(monkeypatch):
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "prod")
    monkeypatch.delenv("APP_ENCRYPTION_KEY_VALUE", raising=False)
    with pytest.raises(ResourceyConfigError, match=r"encryption_key\.value"):
        EncryptionKeysConfig.get_instance()


def test_direct_construction_still_works():
    service = EncryptionService(
        EncryptionKeysConfig(encryption_key=EncryptionKeyConfig(id="dev", value="changeme"))
    )
    assert service.decrypt_value(service.encrypt_value("hi")) == "hi"


# ---------------------------------------------------------------------------
# Process-wide lookup
# ---------------------------------------------------------------------------


def test_get_encryption_service_is_cached(monkeypatch):
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "test")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "test-secret-key-for-cursors")
    first = get_encryption_service()
    assert get_encryption_service() is first
    assert isinstance(first, EncryptionService)


def test_clear_encryption_service_cache_rebuilds(monkeypatch):
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "test")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "test-secret-key-for-cursors")
    first = get_encryption_service()
    clear_encryption_service_cache()
    EncryptionKeysConfig.clear_instance_cache()
    assert get_encryption_service() is not first


# ---------------------------------------------------------------------------
# Composing an app config from the framework blocks (issue #111)
# ---------------------------------------------------------------------------


class AppConfig(SqlConfig, EncryptionKeysConfig):
    """The app's single config object, composed from the framework blocks."""


def test_app_config_exposes_both_blocks(monkeypatch):
    monkeypatch.setenv("APP_SQL_CONNECTIONS_0_NAME", "main")
    monkeypatch.setenv("APP_SQL_CONNECTIONS_0_URL", "sqlite+aiosqlite:///main.db")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "prod")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "s3cret")
    AppConfig.clear_instance_cache()
    config = AppConfig.get_instance()
    assert [c.name for c in config.sql_connections] == ["main"]
    assert config.resolved_encryption_key.id == "prod"
    # Per-class caches are independent, though the values agree.
    assert AppConfig.get_instance() is not SqlConfig.get_instance()


def test_app_config_env_template_covers_both_blocks(monkeypatch):
    monkeypatch.setenv("APP_SQL_CONNECTIONS_0_NAME", "main")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_ID", "prod")
    monkeypatch.setenv("APP_ENCRYPTION_KEY_VALUE", "s3cret")
    AppConfig.clear_instance_cache()
    template = AppConfig.get_instance().generate_env_template()
    assert "APP_SQL_CONNECTIONS_0_NAME=main" in template
    assert "APP_ENCRYPTION_KEY_VALUE=" in template


# ---------------------------------------------------------------------------
# Value encryption
# ---------------------------------------------------------------------------


def test_value_round_trips():
    service = _service()
    assert service.decrypt_value(service.encrypt_value("hello")) == "hello"


def test_value_ciphertext_is_opaque_and_kid_tagged():
    service = _service(key_id="rotated")
    ciphertext = service.encrypt_value("hello")
    assert "hello" not in ciphertext
    assert ciphertext.count(".") == 4  # JWE compact serialization
    assert service.encryption_key_id == "rotated"


def test_value_uses_the_a256gcm_registry_only():
    service = _service()
    import base64
    import json

    header_b64 = service.encrypt_value("x").split(".")[0]
    padded = header_b64 + "=" * (-len(header_b64) % 4)
    header = json.loads(base64.urlsafe_b64decode(padded))
    assert header["alg"] == "dir"
    assert header["enc"] == "A256GCM"


def test_decryption_selects_the_key_from_the_kid_header():
    # A value encrypted under an old key still decrypts after rotation.
    old = EncryptionKeysConfig(encryption_key=EncryptionKeyConfig(id="old", value="old-secret"))
    old_ciphertext = EncryptionService(old).encrypt_value("legacy")

    rotated = EncryptionKeysConfig(
        encryption_key=EncryptionKeyConfig(id="new", value="new-secret"),
        decryption_keys=[old.resolved_encryption_key],
    )
    service = EncryptionService(rotated)
    assert service.decryption_key_ids == ["new", "old"]
    assert service.decrypt_value(old_ciphertext) == "legacy"
    assert service.decrypt_value(service.encrypt_value("fresh")) == "fresh"


def test_unknown_kid_raises():
    service = _service(key_id="known")
    ciphertext = service.encrypt_value("x")
    other = _service(key_id="other")
    with pytest.raises(ValueError, match="not found"):
        other.decrypt_value(ciphertext)


def test_tampered_ciphertext_is_rejected():
    service = _service()
    ciphertext = service.encrypt_value("hello")
    segments = ciphertext.split(".")
    segments[3] = ("A" if segments[3][0] != "A" else "B") + segments[3][1:]
    with pytest.raises(ValueError, match="decryption failed"):
        service.decrypt_value(".".join(segments))


def test_malformed_ciphertext_is_rejected():
    service = _service()
    with pytest.raises(ValueError, match="Invalid JWE token format"):
        service.decrypt_value("not-a-jwe")


def test_token_without_kid_is_rejected():
    import base64
    import json

    service = _service()
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "dir", "enc": "A256GCM"}).encode()
    ).decode()
    token = ".".join([header.rstrip("="), "", "", "", ""])
    with pytest.raises(ValueError, match="kid"):
        service.decrypt_value(token)


# ---------------------------------------------------------------------------
# JWE token encryption (auth path)
# ---------------------------------------------------------------------------


def test_jwe_token_round_trips_claims():
    service = _service()
    token = service.create_jwe_token({"sub": "user-1", "ttyp": "access"})
    claims = service.decrypt_jwe_token(token)
    assert claims["sub"] == "user-1"
    assert claims["ttyp"] == "access"
    assert "iat" in claims


def test_jwe_token_expiry_claim():
    service = _service()
    token = service.create_jwe_token({"sub": "u"}, expires_in=timedelta(minutes=5))
    claims = service.decrypt_jwe_token(token)
    assert claims["exp"] > claims["iat"]


def test_jwe_token_unknown_kid_raises():
    token = _service(key_id="a").create_jwe_token({"sub": "u"})
    with pytest.raises(ValueError, match="not found"):
        _service(key_id="b").decrypt_jwe_token(token)


def test_utc_now_is_timezone_aware():
    assert utc_now().tzinfo is not None
