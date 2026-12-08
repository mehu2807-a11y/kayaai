"""
Configuration management using Pydantic Settings.

Reads from environment variables and .env file.
"""

from __future__ import annotations

from functools import lru_cache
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
    is_server_runtime: bool = Field(
        default=False,
        description="True when launched as the production MCP server; blocks test auto-approval.",
    )

    # Policy and risk hyperparameters
    lateness_threshold_days: int = Field(default=7, description="Minimum days late (> threshold) before PO chase")
    submittal_lateness_threshold_days: int = Field(default=7, description="Minimum days late (> threshold) before submittal chase")
    chase_cooldown_days: int = Field(default=3, description="Minimum simulated days between consecutive chases")
    max_unanswered_chases: int = Field(default=2, description="Unanswered chases before human escalation")
    inferred_confidence: float = Field(default=0.6, ge=0.0, le=1.0, description="Confidence when slip is inferred without vendor date")
    injection_seen_threshold: float = Field(default=0.55, ge=0.0, le=1.0, description="Injection detector score threshold (tuned 1.0 F1)")
    max_input_chars: int = Field(default=65536, ge=256, description="Max character scan length before flagging truncation")

    # Audit, policy, and caller auth
    audit_hmac_key: Optional[str] = Field(default=None, description="HMAC key for tamper-evident audit chains")
    policy_dir: str = Field(default="./policies", description="Directory for declarative YAML policy bundles")
    mock_mail_mode: str = Field(default="sqlite", description="Mock mail transport: sqlite or http")
    enable_auth: bool = Field(default=False, description="Enable caller bearer/JWT authentication")
    auth_tokens_json: Optional[str] = Field(default=None, description="Optional JSON map of agent_id -> bearer token")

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