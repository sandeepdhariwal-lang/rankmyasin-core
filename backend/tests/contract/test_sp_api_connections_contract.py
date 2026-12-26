from __future__ import annotations

from types import SimpleNamespace
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.sp_api_connections import (
    MARKETPLACE_CONFIG,
    decrypt_refresh_token,
    encrypt_refresh_token,
    load_sp_api_connection,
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



class _Mappings:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row


class _Result:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return _Mappings(self.row)


class _Connection:
    def __init__(self, row):
        self.row = row

    async def execute(self, *_args, **_kwargs):
        return _Result(self.row)


class _Engine:
    def __init__(self, row):
        self.row = row

    @asynccontextmanager
    async def begin(self):
        yield _Connection(self.row)


@pytest.mark.asyncio
async def test_revoked_registry_connection_does_not_fall_back_to_legacy_us() -> None:
    tenant_id = uuid4()
    marketplace_id = MARKETPLACE_CONFIG["US"][0]
    settings = SimpleNamespace(
        SP_API_TOKEN_ENCRYPTION_KEY=_settings().SP_API_TOKEN_ENCRYPTION_KEY,
        sp_api_ready=True,
        SP_API_SELLER_ID=SecretStr("legacy-seller"),
        SP_API_REFRESH_TOKEN=SecretStr("legacy-refresh-token"),
    )
    row = {
        "marketplace_code": "US",
        "marketplace_id": marketplace_id,
        "region": "na",
        "seller_id": "revoked-seller",
        "refresh_token_ciphertext": encrypt_refresh_token("revoked-refresh-token", settings, tenant_id, marketplace_id),
        "status": "revoked",
    }
    with pytest.raises(LookupError, match="is revoked"):
        await load_sp_api_connection(_Engine(row), settings, tenant_id, marketplace_id)


@pytest.mark.asyncio
async def test_active_registry_connection_is_used_instead_of_legacy_us() -> None:
    tenant_id = uuid4()
    marketplace_id = MARKETPLACE_CONFIG["US"][0]
    settings = SimpleNamespace(
        SP_API_TOKEN_ENCRYPTION_KEY=_settings().SP_API_TOKEN_ENCRYPTION_KEY,
        sp_api_ready=True,
        SP_API_SELLER_ID=SecretStr("legacy-seller"),
        SP_API_REFRESH_TOKEN=SecretStr("legacy-refresh-token"),
    )
    row = {
        "marketplace_code": "US",
        "marketplace_id": marketplace_id,
        "region": "na",
        "seller_id": "registry-seller",
        "refresh_token_ciphertext": encrypt_refresh_token("registry-refresh-token", settings, tenant_id, marketplace_id),
        "status": "active",
    }
    connection = await load_sp_api_connection(_Engine(row), settings, tenant_id, marketplace_id)
    assert connection.seller_id == "registry-seller"
    assert connection.refresh_token == "registry-refresh-token"
