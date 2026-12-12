# SPDX-License-Identifier: GPL-3.0-or-later
"""Network exposure without a token is refused at the configuration boundary."""

import pytest
from pydantic import ValidationError

from ritterradar.config import Settings, is_loopback_name

TOKEN = "test-only-random-secret-with-32-characters"


def _settings(**values):
    return Settings(_env_file=None, **values)


def test_default_and_loopback_compose_settings_need_no_token():
    assert _settings().auth_token is None
    compose = _settings(host="127.0.0.1", allowed_hosts=["127.0.0.1", "localhost"])
    assert compose.allowed_hosts == ["127.0.0.1", "localhost"]


@pytest.mark.parametrize(
    "name", ["localhost", "LOCALHOST", "127.0.0.1", "127.8.9.10", "::1", "[::1]"]
)
def test_loopback_names(name):
    assert is_loopback_name(name)


@pytest.mark.parametrize(
    "name", ["0.0.0.0", "::", "192.168.1.10", "ritter.example", "localhost.example", ""]
)
def test_non_loopback_names(name):
    assert not is_loopback_name(name)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "ritter.example"])
def test_network_bind_requires_token(host):
    with pytest.raises(ValidationError, match="RITTERRADAR_HOST.*RITTERRADAR_AUTH_TOKEN"):
        _settings(host=host)
    assert _settings(host=host, auth_token=TOKEN).host == host


def test_public_allowed_host_behind_loopback_proxy_requires_token():
    hosts = ["127.0.0.1", "localhost", "ritter.example"]
    with pytest.raises(ValidationError, match="ritter.example.*RITTERRADAR_AUTH_TOKEN"):
        _settings(allowed_hosts=hosts)
    with pytest.raises(ValidationError, match="RITTERRADAR_AUTH_TOKEN"):
        _settings(auth_token="", allowed_hosts=hosts)  # empty means unset
    assert _settings(allowed_hosts=hosts, auth_token=TOKEN).allowed_hosts == hosts


def test_run_reports_invalid_configuration_without_secret_values(monkeypatch):
    import ritterradar.main as main

    def invalid():
        return _settings(host="0.0.0.0", auth_token="short-secret-value")

    monkeypatch.setattr(main, "get_settings", invalid)
    with pytest.raises(SystemExit) as exc:
        main.run()
    message = str(exc.value)
    assert message.startswith("Invalid RitterRadar configuration")
    assert "at least 32 characters" in message
    assert "short-secret-value" not in message

    monkeypatch.setattr(main, "get_settings", lambda: _settings(host="0.0.0.0"))
    with pytest.raises(SystemExit, match="RITTERRADAR_HOST='0.0.0.0'"):
        main.run()
