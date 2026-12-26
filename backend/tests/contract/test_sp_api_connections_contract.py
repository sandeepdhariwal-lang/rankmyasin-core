from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.sp_api_connections import (
    MARKETPLACE_CONFIG,
    decrypt_refresh_token,
    encrypt_refresh_token,
)


def _settings() -> SimpleNamespace:
    # 32-byte test key; never use this value outside tests.
    return SimpleNamespace(SP_API_TOKEN_ENCRYPTION_KEY=SecretStr(
        "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY"
    ))


def test_refresh_token_round_trip() -> None:
    tenant_id = uuid4()
    marketplace_id = MARKETPLACE_CONFIG["UK"][0]
    ciphertext = encrypt_refresh_token("refresh-token-for-tests", _settings(), tenant_id, marketplace_id)
    assert "refresh-token-for-tests" not in ciphertext
    assert decrypt_refresh_token(ciphertext, _settings(), tenant_id, marketplace_id) == "refresh-token-for-tests"


def test_refresh_token_ciphertext_is_bound_to_tenant_and_marketplace() -> None:
    tenant_id = uuid4()
    marketplace_id = MARKETPLACE_CONFIG["DE"][0]
    ciphertext = encrypt_refresh_token("refresh-token-for-tests", _settings(), tenant_id, marketplace_id)
    with pytest.raises(Exception):
        decrypt_refresh_token(ciphertext, _settings(), uuid4(), marketplace_id)
    with pytest.raises(Exception):
        decrypt_refresh_token(ciphertext, _settings(), tenant_id, MARKETPLACE_CONFIG["UK"][0])


def test_marketplace_region_map_is_correct() -> None:
    assert MARKETPLACE_CONFIG == {
        "US": ("ATVPDKIKX0DER", "na"),
        "UK": ("A1F83G8C2ARO7P", "eu"),
        "DE": ("A1PA6795UKMFR9", "eu"),
        "AU": ("A39IBJ37TRP1C6", "fe"),
    }
