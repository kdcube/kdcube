"""The startup secret status reads presence through the selected provider.

KDCube is configured by descriptors, so a platform key normally has no
environment variable or settings value: the selected secrets provider holds it.
The status a service logs at startup must say so, never "not set" for a key the
provider holds, and it must never log a value.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk import config as sdk_config

SECRET_VALUE = "sk-test-value-never-logged"


class _Provider:
    def __init__(self, held: dict[str, str], *, fail: bool = False) -> None:
        self.held = held
        self.fail = fail
        self.asked: list[str] = []

    async def get_secret(self, key: str):
        self.asked.append(key)
        if self.fail:
            raise ConnectionError("secrets service unreachable")
        return self.held.get(key)


@pytest.fixture
def no_env_or_settings(monkeypatch):
    for _key, env_name, attr in sdk_config._STATUS_SECRETS:
        monkeypatch.delenv(env_name, raising=False)
    settings = SimpleNamespace(**{attr: None for _key, _env, attr in sdk_config._STATUS_SECRETS})
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)
    return settings


@pytest.mark.asyncio
async def test_a_key_only_the_provider_holds_is_reported_loaded(monkeypatch, caplog, no_env_or_settings) -> None:
    provider = _Provider({"platform.services.anthropic.api_key": SECRET_VALUE})
    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: provider)
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")

    statuses = await sdk_config.log_secret_statuses_async(force=True)

    assert statuses["platform.services.anthropic.api_key"] == "provider"
    assert statuses["platform.services.openai.api_key"] == "absent"
    text = caplog.text
    assert "Secret platform.services.anthropic.api_key loaded (provider)" in text
    assert "Secret platform.services.anthropic.api_key not set" not in text
    assert "Secret platform.services.openai.api_key not set" in text
    assert SECRET_VALUE not in text, "a status line never carries a value"


@pytest.mark.asyncio
async def test_an_unreachable_provider_is_not_reported_as_a_missing_key(monkeypatch, caplog, no_env_or_settings) -> None:
    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _Provider({}, fail=True))
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")

    statuses = await sdk_config.log_secret_statuses_async(force=True)

    assert set(statuses.values()) == {"unreadable"}
    assert "could not be read from the secrets provider (ConnectionError)" in caplog.text
    assert "not set" not in caplog.text


@pytest.mark.asyncio
async def test_the_environment_and_settings_still_count_without_asking_the_provider(
        monkeypatch, caplog, no_env_or_settings) -> None:
    provider = _Provider({})
    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: provider)
    monkeypatch.setenv("OPENAI_API_KEY", SECRET_VALUE)
    no_env_or_settings.BRAVE_API_KEY = SECRET_VALUE
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")

    statuses = await sdk_config.log_secret_statuses_async(force=True)

    assert statuses["platform.services.openai.api_key"] == "env"
    assert statuses["platform.services.brave.api_key"] == "settings"
    assert "platform.services.openai.api_key" not in provider.asked
    assert "platform.services.brave.api_key" not in provider.asked
    assert SECRET_VALUE not in caplog.text


def test_the_import_time_check_never_says_not_set(monkeypatch, caplog, no_env_or_settings) -> None:
    """The synchronous check cannot read the provider, so it leaves the key to it."""
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")
    sdk_config.log_secret_statuses(force=True)
    assert "not set" not in caplog.text
    assert "the secrets provider is read on use" in caplog.text


def test_both_services_log_the_status_at_startup_through_the_provider() -> None:
    from pathlib import Path

    root = Path(sdk_config.__file__).resolve().parents[1]
    for app in ("proc/web_app.py", "ingress/web_app.py"):
        source = (root / app).read_text()
        assert "await log_secret_statuses_async(force=True)" in source, app
        assert "\nlog_secret_statuses(force=True)" not in source, app


def test_building_settings_reports_no_secret_status(monkeypatch, caplog) -> None:
    """Settings sees only the environment and plain config: it must not call a provider-held key "not set"."""
    for _key, env_name, _attr in sdk_config._STATUS_SECRETS:
        monkeypatch.delenv(env_name, raising=False)
    sdk_config._SECRET_LOGGED.clear()
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")
    sdk_config.get_settings.cache_clear()
    try:
        sdk_config.get_settings()
    finally:
        sdk_config.get_settings.cache_clear()
    assert "not set" not in caplog.text


class _HungProvider:
    def __init__(self) -> None:
        self.started = 0

    async def get_secret(self, key: str):
        import asyncio

        self.started += 1
        await asyncio.sleep(30)


@pytest.mark.asyncio
async def test_a_hung_provider_costs_one_deadline_for_all_keys(monkeypatch, caplog, no_env_or_settings) -> None:
    import time

    provider = _HungProvider()
    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: provider)
    monkeypatch.setattr(sdk_config, "_STATUS_PROVIDER_TIMEOUT_SECONDS", 0.2)
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")

    began = time.monotonic()
    statuses = await sdk_config.log_secret_statuses_async(force=True)
    elapsed = time.monotonic() - began

    assert elapsed < 1.0, f"seven keys share one deadline, took {elapsed:.2f}s"
    assert provider.started == len(sdk_config._STATUS_SECRETS)
    assert set(statuses.values()) == {"unreadable"}
    assert "could not be read from the secrets provider (TimeoutError)" in caplog.text
    assert "not set" not in caplog.text


@pytest.mark.asyncio
async def test_a_provider_that_cannot_be_built_is_unreadable_once(monkeypatch, caplog, no_env_or_settings) -> None:
    built = []

    def _broken(_settings):
        built.append(1)
        raise RuntimeError("no provider")

    monkeypatch.setattr(sdk_config, "get_secrets_manager", _broken)
    caplog.set_level(logging.INFO, logger="kdcube.settings.secrets")

    statuses = await sdk_config.log_secret_statuses_async(force=True)

    assert built == [1]
    assert set(statuses.values()) == {"unreadable"}
    assert "(RuntimeError)" in caplog.text
