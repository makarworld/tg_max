from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Bridge Bot configuration settings."""

    # Telegram settings
    tg_bot_token: str = Field(default="", description="Telegram bot API token")
    owner_tg_id: int = Field(default=0, description="Telegram ID of the bot owner")
    allowed_tg_users: List[int] = Field(default_factory=list, description="Whitelist of TG user IDs")

    # MAX Messenger settings
    max_bot_token: str = Field(default="", description="MAX bot API token")
    max_api_base_url: str = Field(
        default="https://platform-api2.max.ru",
        description="MAX Bot API base endpoint",
    )

    # Operational limits
    max_file_size_mb: int = Field(
        default=20,
        description="Maximum file size in megabytes for transfers",
    )
    pairing_code_ttl_minutes: int = Field(
        default=30,
        description="TTL for pairing codes in minutes",
    )
    require_admin_approval: bool = Field(
        default=False,
        description="Require admin approval before establishing bridge pairing",
    )

    # Paths and logging
    log_level: str = Field(default="INFO", description="Log level")
    db_path: Path = Field(default=Path("data/bridge.db"), description="SQLite database path")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("allowed_tg_users", mode="before")
    @classmethod
    def parse_allowed_users(cls, v: Optional[str | List[int]]) -> List[int]:
        if not v:
            return []
        if isinstance(v, list):
            return [int(x) for x in v]
        if isinstance(v, str):
            clean = v.strip()
            if not clean:
                return []
            return [int(x.strip()) for x in clean.split(",") if x.strip()]
        return []

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
