"""Runtime configuration (Pydantic Settings, read from env / .env)."""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- required infrastructure ---
    DATABASE_URL: SecretStr  # Supabase Transaction Pooler URI (port 6543)
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- LLM / embeddings ---
    GEMINI_API_KEY: SecretStr | None = None
    OPENAI_API_KEY: SecretStr | None = None  # only if EMBEDDING_MODEL is text-embedding-3-small
    # Google retires model names for new accounts; set these in Railway to switch without a deploy.
    FLASH_MODEL: str = "gemini-3.5-flash-lite"   # high-volume extraction, intents, review mining, Rufus
    PRO_MODEL: str = "gemini-3.1-pro-preview"    # COSMO critic + constrained rewrite
    # Gemini 3.x: Google advises leaving temperature at its default; speed/cost is set with thinking_level.
    FLASH_THINKING: Literal["minimal", "low", "medium", "high"] = "low"
    PRO_THINKING: Literal["minimal", "low", "medium", "high"] = "medium"
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIM: int = 1536
    # SQL type the embedding parameter is cast to. Production: halfvec.
    EMBEDDING_SQL_TYPE: str = "extensions.halfvec"

    # --- Amazon SP-API ---
    SP_API_CLIENT_ID: SecretStr | None = None
    SP_API_CLIENT_SECRET: SecretStr | None = None
    SP_API_REFRESH_TOKEN: SecretStr | None = None
    SP_API_SELLER_ID: SecretStr | None = None  # Seller Central > Settings > Account Info > Merchant Token
    MARKETPLACE_ID: str = "ATVPDKIKX0DER"

    # --- modes ---
    # fixture: everything from app/fixtures, no network. live: real APIs.
    LLM_MODE: Literal["live", "fixture"] = "fixture"
    # sp_api: Listings Items API + SQP + Sales & Traffic reports (production)
    # manual: listing text your team submits via POST /asins/{asin}/listing (testing without SP-API)
    # fixture: test files only
    INGEST_MODE: Literal["sp_api", "manual", "fixture"] = "fixture"

    # --- tenancy / API ---
    TENANT_BRAND: str = "HippoToys"
    API_TOKEN: SecretStr | None = None  # existing internal bearer token
    CORE_GATEWAY_TOKEN: SecretStr | None = None  # dedicated server-to-server token for the Cloudflare Worker
    CRAWLBASE_TOKEN: SecretStr | None = None  # authorized SERP acquisition provider
    ENVIRONMENT: Literal["development", "production"] = "development"
    CORS_ORIGINS: list[str] = Field(default_factory=lambda: ["https://app.rankmyasin.com"])

    # --- pipeline tuning ---
    INTENT_CACHE_TTL_S: int = 24 * 3600
    TOP_SQP_QUERIES: int = 50
    PROTECTED_KEYWORD_COUNT: int = 10
    LLM_CONCURRENCY: int = 4
    LLM_RPM: int = 0  # client-side cap on Gemini requests/minute per worker process (0 = off; free tier: 12)
    LLM_TIMEOUT_S: int = 360  # per Gemini request; 3.8 Flash has taken 4.5 min on the COSMO step
    REWRITE_MAX_ATTEMPTS: int = 3
    # evaluation runner only (scripts/run_evals.py): total LLM spend allowed for one evaluation run
    EVAL_BUDGET_USD: float = 2.0
    RANKFORMER_MODEL_PATH: str | None = None

    # --- free tier (public catalog data, any ASIN) ---
    ANALYZER_VERSION: str = "v3.1"          # bump when prompts/rules change; invalidates the analysis cache
    FREE_CACHE_DAYS: int = 7                # reuse a per-ASIN analysis while the listing text is unchanged
    FREE_COMPETITORS: int = 5
    FREE_MAX_IMAGES: int = 7
    TITLE_MAX_CHARS: int = 75               # Amazon title policy from 27 Jul 2026 (non-media)
    ITEM_HIGHLIGHTS_MAX_CHARS: int = 125
    RUFUS_QUESTION_COUNT: int = 18

    # --- scheduler ---
    BEAT_TIMEZONE: str = "Asia/Kolkata"
    BEAT_HOUR: int = 8
    BEAT_MINUTE: int = 0

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_origins(cls, v):
        if isinstance(v, str) and not v.strip().startswith("["):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @property
    def sp_api_ready(self) -> bool:
        return all([self.SP_API_CLIENT_ID, self.SP_API_CLIENT_SECRET, self.SP_API_REFRESH_TOKEN,
                    self.SP_API_SELLER_ID])


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    if s.LLM_MODE == "live" and not s.GEMINI_API_KEY:
        raise RuntimeError("LLM_MODE=live requires GEMINI_API_KEY")
    if s.INGEST_MODE == "sp_api" and not s.sp_api_ready:
        raise RuntimeError("INGEST_MODE=sp_api requires SP_API_CLIENT_ID, SP_API_CLIENT_SECRET, "
                           "SP_API_REFRESH_TOKEN and SP_API_SELLER_ID")
    if s.ENVIRONMENT == "production" and not s.API_TOKEN:
        raise RuntimeError("ENVIRONMENT=production requires API_TOKEN")
    return s
