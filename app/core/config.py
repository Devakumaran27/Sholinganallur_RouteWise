import os
import re
from typing import Any, Dict, List, Optional, Union
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Application configuration settings loaded from environment variables
    or a .env file using Pydantic Settings.
    """

    # Project metadata
    PROJECT_NAME: str = "Sholinganallur_RouteWise"
    API_V1_PREFIX: str = "/api/v1"

    # Server & Environment
    ENVIRONMENT: str = "development"
    DEBUG: bool = True
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    LOG_LEVEL: str = "INFO"

    GEMINI_API_KEY: Optional[str] = None
    DATABASE_URL: Optional[str] = None

    # Supabase Auth Configuration
    SUPABASE_URL: Optional[str] = None
    SUPABASE_PUBLISHABLE_KEY: Optional[str] = None

    # Database Connection Pool Settings
    DB_POOL_MIN_SIZE: int = 2
    DB_POOL_MAX_SIZE: int = 10
    DB_POOL_TIMEOUT: float = 30.0
    DB_POOL_MAX_IDLE: float = 300.0

    # CORS Allowed Origins
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://192.168.56.1:5173",
        "http://192.168.88.11:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

    # Generative AI & Vector Embeddings Specification
    EMBEDDING_MODEL: str = "gemini-embedding-001"
    EMBEDDING_DIMENSIONS: int = 768
    EMBEDDING_TASK_TYPE: str = "RETRIEVAL_DOCUMENT"
    EMBEDDING_BATCH_SIZE: int = 20
    MAX_DAILY_REQUEST_BUDGET: int = 200
    MAX_TPM_SAFETY_LIMIT: int = 24000
    MAX_RETRY_ATTEMPTS: int = 3

    # Gemini Chat & Grounded Question Answering Specification
    GEMINI_CHAT_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_CHAT_TEMPERATURE: float = 0.2
    GEMINI_CHAT_MAX_TOKENS: int = 2048
    GEMINI_CHAT_TIMEOUT_MS: int = 30000
    GEMINI_GITHUB_TIMEOUT_MS: int = 45000

    @field_validator("GEMINI_CHAT_TIMEOUT_MS", "GEMINI_GITHUB_TIMEOUT_MS")
    @classmethod
    def validate_positive_timeout_ms(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("Gemini HTTP timeout_ms must be a positive integer.")
        return v

    # Crowd Advisor & Multi-LLM Provider Configuration (Phase 8)
    CROWD_CACHE_TTL_SECONDS: int = 86400
    CROWD_RETRY_ATTEMPTS: int = 3
    CALENDARIFIC_API_KEY: Optional[str] = None
    PRIMARY_LLM_PROVIDER: str = "gemini"
    FALLBACK_LLM_PROVIDERS: str = "groq,nvidia"
    # Crowd Advisor-specific LLM provider configuration (NVIDIA primary with Groq/Gemini fallbacks)
    CROWD_ADVISOR_PRIMARY_PROVIDER: str = "nvidia"
    CROWD_ADVISOR_FALLBACK_PROVIDERS: str = "groq,gemini"
    # Groq configuration
    GROQ_API_KEY: Optional[str] = None
    GROQ_CHAT_MODEL: str = "openai/gpt-oss-20b"
    GROQ_BASE_URL: Optional[str] = None
    GROQ_TIMEOUT_SECONDS: int = 30
    # NVIDIA configuration
    NVIDIA_API_KEY: Optional[str] = None
    NVIDIA_CHAT_MODEL: str = "nvidia/nemotron-3.5-bolt-e4b"
    NVIDIA_BASE_URL: Optional[str] = None
    NVIDIA_TIMEOUT_SECONDS: int = 30

    # Dedicated RouteWise Model Context Protocol (MCP) Access Token
    ROUTEWISE_MCP_ACCESS_TOKEN: Optional[str] = None

    # GitHub App Integration & Plugin Configuration (Phase 7)
    GITHUB_APP_ID: Optional[str] = None
    GITHUB_APP_SLUG: Optional[str] = None
    GITHUB_CLIENT_ID: Optional[str] = None
    GITHUB_CLIENT_SECRET: Optional[str] = None
    GITHUB_PRIVATE_KEY: Optional[str] = None
    GITHUB_CALLBACK_URL: Optional[str] = "http://localhost:8000/api/v1/plugins/github/callback"
    GITHUB_WEBHOOK_SECRET: Optional[str] = None
    GITHUB_TOKEN_ENCRYPTION_KEY: Optional[str] = None
    GITHUB_OAUTH_STATE_SECRET: Optional[str] = None
    FRONTEND_URL: str = "http://localhost:5173"

    # Backwards-compatibility alias
    @property
    def EMBEDDING_MAX_RETRIES(self) -> int:
        return self.MAX_RETRY_ATTEMPTS

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @field_validator("EMBEDDING_MODEL", mode="before")
    @classmethod
    def validate_embedding_model(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"EMBEDDING_MODEL must be a string, got {type(v).__name__}")
        cleaned = v.strip()
        # Normalize "models/gemini-embedding-001" to "gemini-embedding-001"
        if cleaned.startswith("models/"):
            cleaned = cleaned[len("models/"):]
        allowed_models = {"gemini-embedding-001"}
        if cleaned not in allowed_models:
            raise ValueError(
                f"Invalid EMBEDDING_MODEL '{v}'. Allowed models: {sorted(allowed_models)}. "
                "Note: 'text-embedding-004' was shut down on January 14, 2026 and is not supported."
            )
        return cleaned

    @field_validator("GEMINI_CHAT_MODEL", mode="before")
    @classmethod
    def validate_chat_model(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"GEMINI_CHAT_MODEL must be a string, got {type(v).__name__}")
        cleaned = v.strip()
        if cleaned.startswith("models/"):
            cleaned = cleaned[len("models/"):]
        return cleaned

    @field_validator("EMBEDDING_DIMENSIONS")
    @classmethod
    def validate_embedding_dimensions(cls, v: int) -> int:
        if v != 768:
            raise ValueError(
                f"Invalid EMBEDDING_DIMENSIONS '{v}'. Must be exactly 768 for the RouteWise "
                "pgvector vector space."
            )
        return v

    @field_validator("EMBEDDING_TASK_TYPE")
    @classmethod
    def validate_embedding_task_type(cls, v: str) -> str:
        allowed_tasks = {
            "RETRIEVAL_DOCUMENT",
            "RETRIEVAL_QUERY",
            "SEMANTIC_SIMILARITY",
            "CLASSIFICATION",
            "CLUSTERING",
        }
        if v not in allowed_tasks:
            raise ValueError(
                f"Invalid EMBEDDING_TASK_TYPE '{v}'. Allowed task types: {sorted(allowed_tasks)}."
            )
        return v

    @field_validator("EMBEDDING_BATCH_SIZE")
    @classmethod
    def validate_batch_size(cls, v: int) -> int:
        if not (1 <= v <= 50):
            raise ValueError(
                f"EMBEDDING_BATCH_SIZE must be between 1 and 50 chunks, got {v}."
            )
        return v

    @field_validator("MAX_DAILY_REQUEST_BUDGET")
    @classmethod
    def validate_daily_budget(cls, v: int) -> int:
        if not (1 <= v <= 1000):
            raise ValueError(
                f"MAX_DAILY_REQUEST_BUDGET must be between 1 and 1000 requests (Google AI Studio "
                f"Free Tier limit), got {v}."
            )
        return v

    @field_validator("MAX_TPM_SAFETY_LIMIT")
    @classmethod
    def validate_tpm_limit(cls, v: int) -> int:
        if not (1000 <= v <= 30000):
            raise ValueError(
                f"MAX_TPM_SAFETY_LIMIT must be between 1,000 and 30,000 TPM (Google AI Studio "
                f"Free Tier limit), got {v}."
            )
        return v

    @field_validator("MAX_RETRY_ATTEMPTS")
    @classmethod
    def validate_max_retries(cls, v: int) -> int:
        if not (0 <= v <= 10):
            raise ValueError(
                f"MAX_RETRY_ATTEMPTS must be between 0 and 10 attempts, got {v}."
            )
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> List[str]:
        if isinstance(v, str):
            v_clean = v.strip()
            if v_clean.startswith("[") and v_clean.endswith("]"):
                import json
                try:
                    return json.loads(v_clean)
                except Exception:
                    pass
            return [i.strip() for i in v_clean.split(",") if i.strip()]
        elif isinstance(v, (list, set, tuple)):
            return [str(i).strip() for i in v if str(i).strip()]
        return [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://192.168.56.1:5173",
            "http://192.168.88.11:5173",
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]

    @field_validator("DB_POOL_MIN_SIZE")
    @classmethod
    def validate_pool_min_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"DB_POOL_MIN_SIZE must be >= 1, got {v}")
        return v

    @field_validator("DB_POOL_MAX_SIZE")
    @classmethod
    def validate_pool_max_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"DB_POOL_MAX_SIZE must be >= 1, got {v}")
        return v

    @field_validator("SUPABASE_URL", mode="before")
    @classmethod
    def validate_supabase_url(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            cleaned = v.strip()
            return cleaned.rstrip("/") if cleaned else None
        return v

    @field_validator("SUPABASE_PUBLISHABLE_KEY", mode="before")
    @classmethod
    def validate_supabase_publishable_key(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            cleaned = v.strip()
            return cleaned if cleaned else None
        return v

    @field_validator("ENVIRONMENT", mode="before")
    @classmethod
    def validate_environment(cls, v: Any) -> str:
        if isinstance(v, str):
            return v.strip().lower()
        return "development"

    @model_validator(mode="after")
    def enforce_production_safety(self) -> "Settings":
        env = (self.ENVIRONMENT or "").strip().lower()
        if env == "production":
            # Force DEBUG to False in production regardless of input
            self.DEBUG = False
            # Default HOST to 0.0.0.0 in production to accept container traffic
            if self.HOST == "127.0.0.1":
                self.HOST = "0.0.0.0"

            # 1. DATABASE_URL must be configured with valid credentials
            db_url = (self.DATABASE_URL or "").strip()
            if not db_url or any(ph in db_url for ph in ("your_password", "your_project_ref", "example.com")):
                raise ValueError("DATABASE_URL must be configured with valid production credentials.")

            # 2. GITHUB_TOKEN_ENCRYPTION_KEY must be a valid 32-byte Fernet key
            enc_key = (self.GITHUB_TOKEN_ENCRYPTION_KEY or "").strip()
            if not enc_key or enc_key == "your_token_encryption_key_here":
                raise ValueError("GITHUB_TOKEN_ENCRYPTION_KEY must be configured with a valid 32-byte Fernet key in production.")
            try:
                from cryptography.fernet import Fernet
                Fernet(enc_key.encode("utf-8") if isinstance(enc_key, str) else enc_key)
            except Exception as exc:
                raise ValueError(
                    "Invalid GITHUB_TOKEN_ENCRYPTION_KEY in production: must be a valid 32-byte url-safe base64-encoded Fernet key."
                ) from exc

            # 3. GITHUB_OAUTH_STATE_SECRET must be configured and >= 16 characters
            state_secret = (self.GITHUB_OAUTH_STATE_SECRET or "").strip()
            if not state_secret or state_secret in ("your_oauth_state_secret_here", "mock_oauth_state_secret") or len(state_secret) < 16:
                raise ValueError("GITHUB_OAUTH_STATE_SECRET must be configured with at least 16 characters in production.")

            # 4. GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET when GitHub integration is enabled
            github_enabled = bool(
                self.GITHUB_APP_ID
                or self.GITHUB_APP_SLUG
                or self.GITHUB_CLIENT_ID
                or self.GITHUB_CLIENT_SECRET
            )
            if github_enabled:
                cid = (self.GITHUB_CLIENT_ID or "").strip()
                csecret = (self.GITHUB_CLIENT_SECRET or "").strip()
                if not cid or cid in ("mock_github_client_id", "your_github_client_id_here") or \
                   not csecret or csecret in ("mock_github_client_secret", "your_github_client_secret_here"):
                    raise ValueError("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must be configured with valid credentials when GitHub integration is enabled.")

            # 5. GEMINI_API_KEY when Gemini is an active required LLM provider
            active_providers = {self.PRIMARY_LLM_PROVIDER.lower()}
            if self.FALLBACK_LLM_PROVIDERS:
                active_providers.update(p.strip().lower() for p in self.FALLBACK_LLM_PROVIDERS.split(",") if p.strip())
            if self.CROWD_ADVISOR_PRIMARY_PROVIDER:
                active_providers.add(self.CROWD_ADVISOR_PRIMARY_PROVIDER.lower())
            if self.CROWD_ADVISOR_FALLBACK_PROVIDERS:
                active_providers.update(p.strip().lower() for p in self.CROWD_ADVISOR_FALLBACK_PROVIDERS.split(",") if p.strip())

            if "gemini" in active_providers:
                gemini_key = (self.GEMINI_API_KEY or "").strip()
                if not gemini_key or gemini_key in ("your_gemini_api_key_here", "your_api_key_here"):
                    raise ValueError("GEMINI_API_KEY is required in production when Gemini is configured as an active LLM provider.")

            # 6. ROUTEWISE_MCP_ACCESS_TOKEN must be configured with >= 32 chars
            mcp_token = (self.ROUTEWISE_MCP_ACCESS_TOKEN or "").strip()
            if not mcp_token or mcp_token in ("rtw_mcp_your_token_here", "your_token_here") or len(mcp_token) < 32:
                raise ValueError("ROUTEWISE_MCP_ACCESS_TOKEN must be configured with at least 32 characters in production.")

        return self

    def __repr__(self) -> str:
        """
        Custom representation that masks all sensitive credentials (API keys, URLs, tokens).
        """
        masked_dict = {}
        secret_patterns = re.compile(r"(KEY|SECRET|PASSWORD|TOKEN|URL)", re.IGNORECASE)
        for key, val in self.__dict__.items():
            if secret_patterns.search(key) and val is not None:
                masked_dict[key] = "***REDACTED***"
            else:
                masked_dict[key] = val
        return f"Settings({masked_dict})"

    def __str__(self) -> str:
        return self.__repr__()


# Instantiate singleton settings instance
settings = Settings()
