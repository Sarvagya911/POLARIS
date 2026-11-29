"""Configuration management for POLARIS."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseModel):
    """Application settings loaded from environment variables."""

    app_name: str = "POLARIS — Polar Expedition Logistics & Asset Management Agent"
    project_code: str = "SIH26062 (CSE476 Q40)"
    llm_provider: str = Field(default_factory=lambda: os.getenv("LLM_PROVIDER", "groq").lower())
    llm_api_key: str = Field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_model: str = Field(default_factory=lambda: os.getenv("LLM_MODEL", "llama-3.3-70b-versatile"))
    llm_base_url: str = Field(default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1"))
    secret_key: str = Field(default_factory=lambda: os.getenv("POLARIS_SECRET_KEY", "polaris-dev-secret-2026"))
    polaris_env: str = Field(default_factory=lambda: os.getenv("POLARIS_ENV", "development").lower())
    demo_mode: bool = Field(
        default_factory=lambda: os.getenv(
            "DEMO_MODE",
            "false" if os.getenv("POLARIS_ENV", "development").lower() == "production" else "true",
        ).lower()
        in ("1", "true", "yes")
    )
    db_path: str = Field(default_factory=lambda: os.getenv("POLARIS_DB_PATH", str(BASE_DIR / "polaris_state.db")))
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    def validate_production_secrets(self) -> None:
        """Fail startup if running in production with a default/weak secret key or demo mode enabled."""
        if self.polaris_env == "production":
            weak = {"polaris-dev-secret-2026", "change-this-in-production-polar-secret-2026", ""}
            if self.secret_key in weak or len(self.secret_key) < 24:
                raise RuntimeError(
                    "POLARIS_SECRET_KEY must be a strong (>=24 char) environment secret in production."
                )
            if self.demo_mode:
                raise RuntimeError(
                    "DEMO_MODE cannot be enabled in production (POLARIS_ENV=production)."
                )

    @property
    def is_live_llm_enabled(self) -> bool:
        """Return True when a live LLM provider is configured with credentials (or local Ollama)."""
        if self.llm_provider == "offline":
            return False
        if self.llm_provider == "ollama":
            return True
        return bool(self.llm_api_key.strip())


settings = Settings()
