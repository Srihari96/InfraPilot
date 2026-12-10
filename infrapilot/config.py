"""Only process-wide settings belong here; application details live in Postgres."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


PROJECT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
ENV_FILE = PROJECT_ENV_FILE if PROJECT_ENV_FILE.is_file() else ".env"


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://infrapilot:infrapilot@localhost:5432/infrapilot"
    agent_api_key: str = ""
    approver_api_key: str = ""
    approver_name: str = "configured_approver"
    rollback_approval_ttl_minutes: int = Field(default=30, ge=5, le=1440)
    public_base_url: str = "http://127.0.0.1:8000"
    aws_profile: str = ""
    aws_cli_access_key: str = ""
    aws_cli_secret_key: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-6-luna"
    openai_embedding_model: str = "text-embedding-3-small"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"
    langfuse_tracing_environment: str = "development"
    langfuse_tracing_enabled: bool = True
    github_token: str = ""
    github_api_url: str = "https://api.github.com"
    github_workflow_timeout_seconds: int = Field(default=1800, ge=30, le=7200)
    github_run_lookup_timeout_seconds: int = Field(default=120, ge=10, le=600)
    healthcheck_timeout_seconds: int = Field(default=180, ge=10, le=600)
    max_tool_rounds: int = Field(default=4, ge=1, le=10)

    # Prefer this checkout's .env even when a command is launched from another directory.
    # In installed deployments without a project .env, retain the normal current-directory fallback.
    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")


settings = Settings()
