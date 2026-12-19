# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Giovanni Manzoni
import pytest

from axirunners_exporter.config import ConfigError, load

TOKEN = {"GITHUB_TOKEN": "t", "GITHUB_ORGS": "one, two,"}
APP = {"GITHUB_APP_ID": "42", "GITHUB_APP_PRIVATE_KEY_FILE": "/etc/key.pem"}


def test_defaults():
    config = load(TOKEN)
    assert config.orgs == ("one", "two")
    assert (config.api_url, config.listen_address, config.listen_port) == ("https://api.github.com", "127.0.0.1", 9504)
    assert (config.poll_interval, config.slow_interval, config.sweep_interval, config.workers) == (30, 600, 3600, 8)
    assert (config.reserve_percent, config.max_requests_per_hour) == (10, 0)
    assert config.log_level == "INFO"


def test_overrides():
    config = load(
        {
            **APP,
            "GITHUB_API_URL": "https://ghe.example/api/v3/",
            "LISTEN_ADDRESS": "0.0.0.0",
            "LISTEN_PORT": "8000",
            "POLL_INTERVAL": "15",
            "SLOW_INTERVAL": "120",
            "SWEEP_INTERVAL": "600",
            "WORKERS": "2",
            "RESERVE_PERCENT": "25",
            "MAX_REQUESTS_PER_HOUR": "3000",
            "LOG_LEVEL": "debug",
        }
    )
    assert config.api_url == "https://ghe.example/api/v3"
    assert (config.app_id, config.app_key_file) == ("42", "/etc/key.pem")
    assert (config.listen_address, config.listen_port, config.log_level) == ("0.0.0.0", 8000, "DEBUG")
    assert (config.poll_interval, config.slow_interval, config.sweep_interval, config.workers) == (15, 120, 600, 2)
    assert (config.reserve_percent, config.max_requests_per_hour) == (25, 3000)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "set GITHUB_APP_ID"),
        ({"GITHUB_TOKEN": "t"}, "set GITHUB_APP_ID"),
        ({"GITHUB_APP_ID": "42"}, "needs both"),
        ({"GITHUB_APP_PRIVATE_KEY_FILE": "/k"}, "needs both"),
        ({**TOKEN, "LISTEN_PORT": "x"}, "LISTEN_PORT must be a whole number"),
        ({**TOKEN, "POLL_INTERVAL": "1"}, "POLL_INTERVAL must be at least 5"),
        ({**TOKEN, "RESERVE_PERCENT": "95"}, "RESERVE_PERCENT must be at most 90"),
        ({**TOKEN, "MAX_REQUESTS_PER_HOUR": "-1"}, "MAX_REQUESTS_PER_HOUR must be at least 0"),
        ({**TOKEN, "LOG_LEVEL": "loud"}, "LOG_LEVEL"),
    ],
)
def test_rejects(env, message):
    with pytest.raises(ConfigError, match=message):
        load(env)
