"""Amazon Ads OAuth security and token-at-rest tests."""
from __future__ import annotations

import base64

import pytest
from fastapi import HTTPException
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.ads_api import OAUTH_SCOPES, TOKEN_AAD, decrypt_refresh_token, encrypt_refresh_token


def test_refresh_token_is_encrypted_and_authenticated():
    key = bytes(range(32))
    encoded_key = base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")
    token = "Atzr|example-refresh-token"
    stored = encrypt_refresh_token(token, encoded_key)

    assert stored.startswith("v1:")
    assert token not in stored

    packed = base64.urlsafe_b64decode(stored[3:] + "=" * (-len(stored[3:]) % 4))
    nonce, ciphertext = packed[:12], packed[12:]
    assert AESGCM(key).decrypt(nonce, ciphertext, TOKEN_AAD).decode("utf-8") == token


def test_encryption_rejects_wrong_key_length():
    with pytest.raises(HTTPException) as exc:
        encrypt_refresh_token("Atzr|example", base64.urlsafe_b64encode(b"short").decode("ascii"))
    assert exc.value.status_code == 503


def test_encryption_uses_a_fresh_nonce():
    key = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii").rstrip("=")
    first = encrypt_refresh_token("Atzr|same-token", key)
    second = encrypt_refresh_token("Atzr|same-token", key)
    assert first != second

def test_refresh_token_round_trips_through_versioned_ciphertext():
    key = base64.urlsafe_b64encode(bytes(reversed(range(32)))).decode("ascii").rstrip("=")
    token = "Atzr|refresh-token-roundtrip"
    ciphertext = encrypt_refresh_token(token, key)
    assert decrypt_refresh_token(ciphertext, key) == token


def test_refresh_token_ciphertext_rejects_tampering():
    key = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii").rstrip("=")
    ciphertext = encrypt_refresh_token("Atzr|secret", key)
    changed = ciphertext[:-1] + ("A" if ciphertext[-1] != "A" else "B")
    with pytest.raises(Exception):
        decrypt_refresh_token(changed, key)


def test_uvicorn_access_log_redacts_oauth_callback_query():
    import logging
    from app.main import _RedactAdsOAuthCallbackQuery

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s %s" %s',
        ("127.0.0.1", "GET", "/ads/oauth/callback?code=one-time&state=csrf", "HTTP/1.1", 200),
        None,
    )
    assert _RedactAdsOAuthCallbackQuery().filter(record)
    assert record.args[2] == "/ads/oauth/callback"


def test_oauth_requests_ads_management_and_minimal_user_identity_scopes():
    assert OAUTH_SCOPES.split() == ["advertising::campaign_management", "profile:user_id"]
