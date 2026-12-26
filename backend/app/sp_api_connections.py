"""Tenant-scoped SP-API credential loading and encryption.

Ciphertext is stored in public.sp_api_connections. The AES-256-GCM key is supplied
only through SP_API_TOKEN_ENCRYPTION_KEY and must never be stored in the database.
"""
from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text


@dataclass(frozen=True)
class SPAPIConnection:
    marketplace_code: str
    marketplace_id: str
    region: str
    seller_id: str
    refresh_token: str


MARKETPLACE_CONFIG = {
    "US": ("ATVPDKIKX0DER", "na"),
    "UK": ("A1F83G8C2ARO7P", "eu"),
    "DE": ("A1PA6795UKMFR9", "eu"),
    "AU": ("A39IBJ37TRP1C6", "fe"),
}


def _encryption_key(settings) -> bytes:
    secret = settings.SP_API_TOKEN_ENCRYPTION_KEY
    if not secret:
        raise RuntimeError("SP_API_TOKEN_ENCRYPTION_KEY is required for marketplace SP-API connections")
    raw = secret.get_secret_value().strip()
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception as exc:
        raise RuntimeError("SP_API_TOKEN_ENCRYPTION_KEY must be base64url-encoded 32-byte key") from exc
    if len(key) != 32:
        raise RuntimeError("SP_API_TOKEN_ENCRYPTION_KEY must decode to exactly 32 bytes")
    return key


def encrypt_refresh_token(refresh_token: str, settings, tenant_id: UUID, marketplace_id: str) -> str:
    nonce = os.urandom(12)
    aad = f"rankmyasin:sp-api:{tenant_id}:{marketplace_id}:v1".encode()
    encrypted = AESGCM(_encryption_key(settings)).encrypt(nonce, refresh_token.encode(), aad)
    return base64.urlsafe_b64encode(nonce + encrypted).decode()


def decrypt_refresh_token(ciphertext: str, settings, tenant_id: UUID, marketplace_id: str) -> str:
    packed = base64.urlsafe_b64decode(ciphertext.encode())
    if len(packed) < 29:
        raise ValueError("invalid encrypted SP-API refresh token")
    nonce, encrypted = packed[:12], packed[12:]
    aad = f"rankmyasin:sp-api:{tenant_id}:{marketplace_id}:v1".encode()
    return AESGCM(_encryption_key(settings)).decrypt(nonce, encrypted, aad).decode()


async def load_sp_api_connection(engine, settings, tenant_id: UUID, marketplace_id: str) -> SPAPIConnection:
    async with engine.begin() as conn:
        row = (await conn.execute(text("""
            SELECT marketplace_code, marketplace_id, region, seller_id, refresh_token_ciphertext, status
            FROM public.sp_api_connections
            WHERE tenant_id = :tenant_id AND marketplace_id = :marketplace_id
        """), {"tenant_id": tenant_id, "marketplace_id": marketplace_id})).mappings().first()
    if row and row["status"] != "active":
        raise LookupError(f"SP-API connection for marketplace {marketplace_id} is {row['status']}")
    if row:
        token = decrypt_refresh_token(row["refresh_token_ciphertext"], settings, tenant_id, marketplace_id)
        return SPAPIConnection(row["marketplace_code"], row["marketplace_id"], row["region"],
                               row["seller_id"], token)

    # Backward compatibility: only the legacy US tenant connection may fall back.
    if marketplace_id == MARKETPLACE_CONFIG["US"][0] and settings.sp_api_ready:
        return SPAPIConnection("US", marketplace_id, "na",
                               settings.SP_API_SELLER_ID.get_secret_value(),
                               settings.SP_API_REFRESH_TOKEN.get_secret_value())
    raise LookupError(f"No active SP-API connection for marketplace {marketplace_id}")
