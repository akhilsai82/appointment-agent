"""Settings, read from environment variables. Secrets have no defaults."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database: two roles, two pools. See scheduler/schema.sql for the grants.
    database_url_rw: SecretStr
    database_url_ro: SecretStr
    db_pool_max: int = 10
    db_statement_timeout_ms: int = 5000
    query_row_limit: int = 200

    # Bearer keys for the two public interfaces.
    api_key: SecretStr
    mcp_api_key: SecretStr

    # MCP
    mcp_url: str = "http://mcp-server:8001/mcp"
    mcp_allowed_hosts: str = "localhost:*,127.0.0.1:*,mcp-server:*"

    # Agent. ANTHROPIC_API_KEY may be empty: only the chat endpoint then fails (503).
    anthropic_api_key: SecretStr = SecretStr("")
    agent_model: str = "claude-opus-5-5"
    agent_effort: str = "medium"
    agent_max_steps: int = 12
    agent_turn_timeout_s: int = 180

    # Puts every caller in read-only mode, e.g. during maintenance.
    read_only_mode: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
