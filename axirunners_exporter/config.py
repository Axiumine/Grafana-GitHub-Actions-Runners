# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
"""Configuration from environment variables."""

from collections.abc import Mapping
from dataclasses import dataclass


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    api_url: str
    app_id: str
    app_key_file: str
    token: str
    orgs: tuple[str, ...]
    listen_address: str
    listen_port: int
    poll_interval: float
    slow_interval: float
    sweep_interval: float
    reserve_percent: int
    max_requests_per_hour: int
    workers: int
    log_level: str


def _number(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}")
    return value


def load(env: Mapping[str, str]) -> Config:
    def text(name: str, default: str = "") -> str:
        return env.get(name, "").strip() or default

    config = Config(
        api_url=text("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        app_id=text("GITHUB_APP_ID"),
        app_key_file=text("GITHUB_APP_PRIVATE_KEY_FILE"),
        token=text("GITHUB_TOKEN"),
        orgs=tuple(org.strip() for org in env.get("GITHUB_ORGS", "").split(",") if org.strip()),
        listen_address=text("LISTEN_ADDRESS", "127.0.0.1"),
        listen_port=_number(env, "LISTEN_PORT", 9504, 1),
        poll_interval=_number(env, "POLL_INTERVAL", 30, 5),
        slow_interval=_number(env, "SLOW_INTERVAL", 600, 30),
        sweep_interval=_number(env, "SWEEP_INTERVAL", 3600, 60),
        reserve_percent=_number(env, "RESERVE_PERCENT", 10, 0, 90),
        max_requests_per_hour=_number(env, "MAX_REQUESTS_PER_HOUR", 0, 0),
        workers=_number(env, "WORKERS", 8, 1),
        log_level=text("LOG_LEVEL", "INFO").upper(),
    )
    if config.app_id or config.app_key_file:
        if not (config.app_id and config.app_key_file):
            raise ConfigError("GitHub App login needs both GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_FILE")
    elif not (config.token and config.orgs):
        raise ConfigError("set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_FILE, or GITHUB_TOKEN and GITHUB_ORGS")
    if config.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
    return config
