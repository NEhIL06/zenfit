"""Configuration module for ZenFit AI Engine.
Pydantic v2 settings with fail-closed production secret validation.
"""

from typing import List, Optional, Any
import os
import sys
import tempfile
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for ZenFit AI Engine."""

    # Server Info
    PROJECT_NAME: str = "ZenFit AI Engine"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/v1"
    PORT: int = Field(default=8000, alias="PORT")
    ENVIRONMENT: str = Field(default="development", alias="ENVIRONMENT")
    NODE_ENV: str = Field(default="development", alias="NODE_ENV")
    LOG_LEVEL: str = Field(default="INFO", alias="LOG_LEVEL")
    LOG_FORMAT: str = Field(default="auto", alias="LOG_FORMAT")
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://localhost:3100",
        "http://localhost:8080",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3100",
        "http://127.0.0.1:8080",
    ]
    INTERNAL_SHARED_SECRET: str = Field(default="zenfit_internal_secret_key_change_in_prod", alias="INTERNAL_SHARED_SECRET")

    # AI Model Providers
    MISTRAL_API_KEY: Optional[str] = Field(default=None, alias="MISTRAL_API_KEY")
    MISTRAL_MODEL: str = Field(default="mistral-small-latest", alias="MISTRAL_MODEL")
    GEMINI_API_KEY: Optional[str] = Field(default=None, alias="GEMINI_API_KEY")
    GEMINI_MODEL: str = Field(default="gemini-3.8-flash", alias="GEMINI_MODEL")
    GEMINI_EMBEDDING_MODEL: str = Field(default="gemini-embedding-001", alias="GEMINI_EMBEDDING_MODEL")
    EMBEDDING_PROVIDER: str = Field(default="auto", alias="EMBEDDING_PROVIDER")
    FASTEMBED_MODEL: str = Field(default="BAAI/bge-base-en-v1.5", alias="FASTEMBED_MODEL")
    NANOBANANA_API_KEY: Optional[str] = Field(default=None, alias="NANOBANANA_API_KEY")
    POLLINATIONS_API_KEY: Optional[str] = Field(default=None, alias="POLLINATIONS_API_KEY")
    POLLINATIONS_IMAGE_MODEL: str = Field(default="turbo", alias="POLLINATIONS_IMAGE_MODEL")

    # Infrastructure & Databases
    REDIS_URL: str = Field(default="redis://localhost:6379", alias="REDIS_URL")
    REDIS_PASSWORD: Optional[str] = Field(default=None, alias="REDIS_PASSWORD")
    RABBITMQ_URL: str = Field(default="amqp://guest:guest@localhost:5672/", alias="RABBITMQ_URL")
    MONGODB_URI: str = Field(default="mongodb://localhost:27017/zenfit", alias="MONGODB_URI")
    MONGODB_DB_NAME: str = Field(default="zenfit", alias="MONGODB_DB_NAME")

    # ChromaDB Vector Store
    CHROMA_SERVER_URL: Optional[str] = Field(default=None, alias="CHROMA_SERVER_URL")
    CHROMA_HOST: str = Field(default="localhost", alias="CHROMA_HOST")
    CHROMA_PORT: int = Field(default=8000, alias="CHROMA_PORT")
    CHROMA_AUTH_TOKEN: Optional[str] = Field(default=None, alias="CHROMA_SERVER_AUTH_CREDENTIALS")
    CHROMA_TENANT: str = Field(default="default_tenant", alias="CHROMA_TENANT")
    CHROMA_DATABASE: str = Field(default="default_database", alias="CHROMA_DATABASE")
    CHROMA_GLOBAL_COLLECTION: str = "fitness_global_knowledge"

    # Redis VSS Semantic Retrieval Cache
    REDIS_VSS_INDEX: str = "idx:rag_cache"
    REDIS_VSS_DIM: int = 768
    # Empirically calibrated on gemini-embedding-001 (paraphrase dist ~0.15 vs unrelated ~0.53)
    REDIS_VSS_DISTANCE_THRESHOLD: float = 0.18
    REDIS_VSS_TTL_SEC: int = 604800  # 7 days

    # FlashRank Multilingual Cross-Encoder
    FLASHRANK_MODEL: str = "ms-marco-MultiBERT-L-12"
    FLASHRANK_CONFIDENCE_THRESHOLD: float = 0.65
    FLASHRANK_MAX_LENGTH: int = 128
    FLASHRANK_CACHE_DIR: str = "/tmp/models"

    # Latency & Retrieval SLA
    RETRIEVAL_SLA_TIMEOUT_SEC: float = 0.220  # 220ms hard timeout

    # Go Speech Service
    SPEECH_SERVICE_URL: str = Field(default="http://localhost:8081", alias="SPEECH_SERVICE_URL")

    # Queue & Worker Configurations
    PLAN_QUEUE: str = "q.plans"
    PLAN_DLQ: str = "q.plans.dlq"
    PLAN_EXCHANGE: str = "zenfit.exchange"
    PREFETCH_COUNT: int = Field(default=5, alias="PREFETCH_COUNT")
    MAX_RETRIES: int = Field(default=5, alias="MAX_RETRIES")
    IDEMPOTENCY_FAIL_CLOSED: bool = Field(default=False, alias="IDEMPOTENCY_FAIL_CLOSED")
    WORKER_HEARTBEAT_PATH: str = Field(
        default_factory=lambda: os.path.join(tempfile.gettempdir(), "zenfit_worker_heartbeat"),
        alias="WORKER_HEARTBEAT_PATH",
    )
    WORKER_HEARTBEAT_MAX_AGE_SEC: int = Field(default=60, alias="WORKER_HEARTBEAT_MAX_AGE_SEC")

    # Circuit Breaker Configuration
    CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = 5
    CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SEC: float = 60.0

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env", "../../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def normalize_env(cls, v: str) -> str:
        return (v or "development").lower()

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Any) -> List[str]:
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production" or self.NODE_ENV == "production"

    def validate_production_secrets(self) -> None:
        """Enforces fail-closed production startup validation for secrets and infra URLs."""
        if not self.is_production:
            return

        errors: List[str] = []
        if not self.MISTRAL_API_KEY:
            errors.append("MISTRAL_API_KEY")
        if not self.MONGODB_URI or "localhost" in self.MONGODB_URI or "127.0.0.1" in self.MONGODB_URI:
            errors.append("MONGODB_URI (must be non-empty and not localhost)")
        if (
            not self.INTERNAL_SHARED_SECRET
            or self.INTERNAL_SHARED_SECRET == "zenfit_internal_secret_key_change_in_prod"
            or len(self.INTERNAL_SHARED_SECRET) < 16
        ):
            errors.append("INTERNAL_SHARED_SECRET (must be >= 16 chars and non-default)")
        if (
            not self.REDIS_URL
            or not self.REDIS_URL.startswith(("redis://", "rediss://"))
            or "localhost" in self.REDIS_URL
            or "127.0.0.1" in self.REDIS_URL
        ):
            errors.append("REDIS_URL (must be non-localhost redis:// or rediss:// URL)")
        if (
            not self.RABBITMQ_URL
            or not self.RABBITMQ_URL.startswith(("amqp://", "amqps://"))
            or "localhost" in self.RABBITMQ_URL
            or "127.0.0.1" in self.RABBITMQ_URL
        ):
            errors.append("RABBITMQ_URL (must be non-localhost amqp:// or amqps:// URL)")

        if errors:
            sys.stderr.write(
                f"FATAL: Production mode validation failed: {', '.join(errors)}\n"
            )
            raise RuntimeError(f"Invalid or missing production configuration: {errors}")


# Singleton instance
settings = Settings()
