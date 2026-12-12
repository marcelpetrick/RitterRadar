# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marcel Petrick <mail@marcelpetrick.it>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Application-wide configuration via pydantic-settings."""

import ipaddress
from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_prefix="RITTERRADAR_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    sources_file: Path = Path("config/sources.yaml")
    db_path: Path = Path("data/ritterradar.db")
    workers: int = Field(default=3, ge=0, le=8)
    geocoder_email: str = "ritterradar@localhost"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"
    crawl_interval_hours: float = Field(default=24, ge=0.01, le=8760)
    allowed_hosts: list[str] = ["127.0.0.1", "localhost", "::1"]
    auth_token: SecretStr | None = None
    offline: bool = False
    request_limit: int = Field(default=120, ge=10, le=10000)
    request_concurrency: int = Field(default=16, ge=1, le=64)
    max_response_bytes: int = Field(default=8_000_000, ge=1024, le=32_000_000)
    max_crawl_records: int = Field(default=10000, ge=1, le=50000)
    crawl_timeout_seconds: float = Field(default=900, ge=1, le=3600)
    max_crawl_pages: int = Field(default=50, ge=1, le=100)
    queue_limit: int = Field(default=32, ge=1, le=256)
    cache_days: int = Field(default=30, ge=1, le=365)

    @field_validator("auth_token")
    @classmethod
    def require_substantial_token(cls, token: SecretStr | None) -> SecretStr | None:
        if token is not None and not token.get_secret_value():
            return None  # an empty variable (e.g. from Compose) means "no token"
        if token is not None and len(token.get_secret_value()) < 32:
            raise ValueError("RITTERRADAR_AUTH_TOKEN must contain at least 32 characters")
        return token

    @model_validator(mode="after")
    def require_token_beyond_loopback(self) -> Self:
        """Refuse network exposure without authentication.

        The request middleware lets loopback peers in without a token. A
        same-host reverse proxy also connects from loopback, so accepting a
        public Host name or binding a public address without a token would
        expose the whole API unauthenticated.
        """
        if self.auth_token is not None:
            return self
        exposed = [name for name in self.allowed_hosts if not is_loopback_name(name)]
        if not is_loopback_name(self.host):
            raise ValueError(
                f"RITTERRADAR_HOST={self.host!r} is not a loopback address; "
                "set RITTERRADAR_AUTH_TOKEN (32+ characters) before binding to the network"
            )
        if exposed:
            raise ValueError(
                f"RITTERRADAR_ALLOWED_HOSTS contains non-loopback host(s) {exposed!r}; "
                "set RITTERRADAR_AUTH_TOKEN (32+ characters) before accepting them, "
                "because a same-host reverse proxy reaches the app from loopback"
            )
        return self


def is_loopback_name(value: str) -> bool:
    """Return True for localhost, 127.0.0.0/8 and ::1 (brackets allowed)."""
    name = value.strip().removeprefix("[").removesuffix("]")
    if name.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached singleton Settings instance."""
    return Settings()
