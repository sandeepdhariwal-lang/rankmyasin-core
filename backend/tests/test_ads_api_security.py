"""Amazon Ads OAuth security and token-at-rest tests."""
from __future__ import annotations

import base64

import pytest
from fastapi import HTTPException
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.ads_api import TOKEN_AAD, encrypt_refresh_token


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
