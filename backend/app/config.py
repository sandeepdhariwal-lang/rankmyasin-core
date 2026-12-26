"""Runtime configuration (Pydantic Settings, read from env / .env)."""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- required infrastructure ---
    DATABASE_URL: SecretStr
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- LLM / embeddings ---
    GEMINI_API_KEY: SecretStr | None = None
    OPENAI_API_KEY: SecretStr | None = None
    FLASH_MODEL: str = "gemini-3.5-flash-lite"
    PRO_MODEL: str = "gemini-3.1-pro-preview"
    FLASH_THINKING: Literal["minimal", "low", "medium", "high"] = "low"
    PRO_THINKING: Literal["minimal", "low", "medium", "high"] = "medium"
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIM: int = 1536
    EMBEDDING_SQL_TYPE: str = "extensions.halfvec"

    # --- Amazon SP-API ---
    SP_API_CLIENT_ID: SecretStr | None = None
    SP_API_CLIENT_SECRET: SecretStr | None = None
    SP_API_REFRESH_TOKEN: SecretStr | None = None
    SP_API_SELLER_ID: SecretStr | None = None
    SP_API_TOKEN_ENCRYPTION_KEY: SecretStr | None = None  # base64url-encoded AES-256-GCM key
    MARKETPLACE_ID: str = "ATVPDKIKX0DER"

    # --- Amazon Ads API (separate LWA app from SP-API) ---
    ADS_API_CLIENT_ID: SecretStr | None = None
    ADS_API_CLIENT_SECRET: SecretStr | None = None
    ADS_API_REDIRECT_URI: str = "https://rankmyasin-core-production.up.railway.app/ads/oauth/callback"
    ADS_TOKEN_ENCRYPTION_KEY: SecretStr | None = None

    # --- modes ---
    LLM_MODE: Literal["live", "fixture"] = "fixture"
    INGEST_MODE: Literal["sp_api", "manual", "fixture"] = "fixture"

    # --- tenancy / API ---
    TENANT_BRAND: str = "HippoToys"
    API_TOKEN: SecretStr | None = None
    MCP_API_TOKEN: SecretStr | None = None  # dedicated bearer secret for read-only MCP only
    CORE_GATEWAY_TOKEN: SecretStr | None = None
    CRAWLBASE_TOKEN: SecretStr | None = None
    ENVIRONMENT: Literal["development", "production"] = "development"
    SERVICE_ROLE: Literal["web", "worker", "beat", "tracker"] = "web"
    CORS_ORIGINS: list[str] = Field(default_factory=lambda: ["https://app.rankmyasin.com"])

    # --- pipeline tuning ---
    INTENT_CACHE_TTL_S: int = 24 * 3600
    TOP_SQP_QUERIES: int = 50
    PROTECTED_KEYWORD_COUNT: int = 10
    LLM_CONCURRENCY: int = 4
    LLM_RPM: int = 0
    LLM_TIMEOUT_S: int = 360
    REWRITE_MAX_ATTEMPTS: int = 3
    EVAL_BUDGET_USD: float = 2.0
    RANKFORMER_MODEL_PATH: str | None = None

    # --- free tier ---
    ANALYZER_VERSION: str = "v3.1"
    FREE_CACHE_DAYS: int = 7
    FREE_COMPETITORS: int = 5
    FREE_MAX_IMAGES: int = 7
    TITLE_MAX_CHARS: int = 75
    ITEM_HIGHLIGHTS_MAX_CHARS: int = 125
    RUFUS_QUESTION_COUNT: int = 18

    # --- tracker service: daily test crawl (SERVICE_ROLE=tracker only) ---
    # One ASIN and one keyword, collected once a day at DAILY_CRAWL_TIME in BEAT_TIMEZONE.
    # The ASIN and keyword must already be tracked by DAILY_CRAWL_EMAIL. Each page is one
    # Crawlbase request and yields both organic and sponsored ranks.
    DAILY_CRAWL_ENABLED: bool = False
    DAILY_CRAWL_EMAIL: str | None = None
    DAILY_CRAWL_ASIN: str | None = None
    DAILY_CRAWL_KEYWORD: str | None = None
    DAILY_CRAWL_MARKETPLACE: Literal["US", "UK", "DE", "AU"] = "US"
    DAILY_CRAWL_PAGES: int = Field(default=1, ge=1, le=2)
    DAILY_CRAWL_TIME: str = Field(default="09:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    # 24: one official daily reading. 12: a rank sample every 12 hours (DAILY_CRAWL_TIME and
    # 12 hours later) stored in public.rank_samples; the first sample of each day also
    # becomes that day's official reading, so the daily history needs no extra request.
    DAILY_CRAWL_EVERY_HOURS: Literal[12, 24] = 12

    # --- scheduler ---
    BEAT_TIMEZONE: str = "Asia/Kolkata"
    BEAT_DAY: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] = "wed"
    BEAT_HOUR: int = 8
    BEAT_MINUTE: int = 0

    # --- learning loop ---
    LEARNING_ENABLED: bool = True
    LEARNING_HOUR: int = 11
    LEARNING_BATCH_SIZE: int = 20
    LEARNING_BUDGET_USD: float = 0.25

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

    @property
    def sp_api_app_ready(self) -> bool:
        return bool(self.SP_API_CLIENT_ID and self.SP_API_CLIENT_SECRET)

    def sp_api_credentials_present(self) -> list[str]:
        return [name for name in SP_API_CREDENTIAL_VARS
                if (v := getattr(self, name)) is not None and v.get_secret_value().strip()]

    @property
    def crawler_configured(self) -> bool:
        return bool(self.CRAWLBASE_TOKEN and self.CRAWLBASE_TOKEN.get_secret_value().strip())


SP_API_CREDENTIAL_VARS = ("SP_API_CLIENT_ID", "SP_API_CLIENT_SECRET", "SP_API_REFRESH_TOKEN", "SP_API_SELLER_ID")
SP_API_LIBRARY_ENV_VARS = ("LWA_APP_ID", "LWA_CLIENT_SECRET", "SP_API_ACCESS_KEY", "SP_API_SECRET_KEY",
                           "SP_API_ROLE_ARN")


def check_settings(s: Settings) -> None:
    if s.SERVICE_ROLE == "tracker":
        present = s.sp_api_credentials_present() + [
            name for name in SP_API_LIBRARY_ENV_VARS if os.environ.get(name, "").strip()]
        present += [name for name in ("SP_API_TOKEN_ENCRYPTION_KEY", "MCP_API_TOKEN")
                    if getattr(s, name) is not None and getattr(s, name).get_secret_value().strip()]
        if present:
            raise RuntimeError("SERVICE_ROLE=tracker must not have SP-API credentials or web-only secrets (D-016); "
                               "remove these variables from the tracker service: " + ", ".join(present))
        if s.INGEST_MODE == "sp_api":
            raise RuntimeError("SERVICE_ROLE=tracker cannot use INGEST_MODE=sp_api (D-016)")
        if s.ENVIRONMENT == "production" and not (s.CORE_GATEWAY_TOKEN and s.CORE_GATEWAY_TOKEN.get_secret_value().strip()):
            raise RuntimeError("ENVIRONMENT=production requires CORE_GATEWAY_TOKEN on the tracker service")
        return
    if s.LLM_MODE == "live" and not s.GEMINI_API_KEY:
        raise RuntimeError("LLM_MODE=live requires GEMINI_API_KEY")
    if s.INGEST_MODE == "sp_api" and not s.sp_api_app_ready:
        raise RuntimeError("INGEST_MODE=sp_api requires SP_API_CLIENT_ID and SP_API_CLIENT_SECRET")
    if s.INGEST_MODE == "sp_api" and not s.sp_api_ready and not s.SP_API_TOKEN_ENCRYPTION_KEY:
        raise RuntimeError("INGEST_MODE=sp_api requires either the legacy US credentials or "
                           "SP_API_TOKEN_ENCRYPTION_KEY for marketplace connections")
    if s.ENVIRONMENT == "production" and not s.API_TOKEN:
        raise RuntimeError("ENVIRONMENT=production requires API_TOKEN")


@lru_cache
def get_settings() -> Settings:
    s = Settings()  # type: ignore[call-arg]
    check_settings(s)
    return s
