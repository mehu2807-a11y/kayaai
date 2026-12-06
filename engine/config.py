"""
Configuration management using Pydantic Settings.

Reads from environment variables and .env file.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore"
    )

    # LLM Models - defaults for tests, production must set via env
    strong_model: str = Field(default="claude-opus-5-5", description="Model for complex reasoning")
    fast_model: str = Field(default="claude-sonnet-5-5", description="Model for fast classification")
    vision_model: str = Field(default="claude-sonnet-5-5", description="Model for vision tasks")

    # API Key (optional - falls back to ant auth)
    api_key: Optional[str] = Field(default=None, description="Anthropic API key")

    # Database
    database_path: str = Field(default="./data/unattended_week.db", description="SQLite database path")

    # Mock mail server
    mock_mail_host: str = Field(default="localhost", description="Mock mail server host")
    mock_mail_port: int = Field(default=8025, description="Mock mail server port")
    mock_mail_data_dir: str = Field(default="./data/mail", description="Mock mail data directory")

    # Simulated time
    initial_sim_day: int = Field(default=0, description="Initial simulated day")

    # Logging
    log_level: str = Field(default="INFO", description="Logging level")

    # Chaos testing
    chaos_seed: int = Field(default=42, description="Seed for chaos testing")
    chaos_runs: int = Field(default=200, description="Number of chaos runs")

    # Resource limits for improvement cycles
    max_improvement_iterations: int = Field(default=10, description="Max improvement iterations")
    max_improvement_cost_usd: float = Field(default=5.0, description="Max cost per improvement cycle")
    max_improvement_latency_seconds: int = Field(default=300, description="Max latency per cycle")

    # Feature flags
    auto_approve_in_tests: bool = Field(default=False, description="Allow auto-approval in tests only")
    enable_chaos_harness: bool = Field(default=False, description="Enable chaos harness")
    use_fake_llm: bool = Field(
        default=True,
        description="Use the deterministic reply classifier. Set false only with API_KEY.",
    )

    @property
    def database_url(self) -> str:
        """Get database URL."""
        return f"sqlite:///{self.database_path}"

    def get_model_for_task(self, task_type: str) -> str:
        """Get the appropriate model for a task type."""
        task_map = {
            "classify": self.fast_model,
            "extract": self.fast_model,
            "reason": self.strong_model,
            "draft": self.strong_model,
            "vision": self.vision_model,
        }
        return task_map.get(task_type, self.strong_model)


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()