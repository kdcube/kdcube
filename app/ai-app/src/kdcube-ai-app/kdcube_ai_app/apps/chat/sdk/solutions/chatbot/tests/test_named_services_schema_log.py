# SPDX-License-Identifier: MIT

"""A list of functions that could not be prepared: the log says what kind of error it was and where, never its text."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint

PRIVATE = "token=made-up for ann@example.test"


def _app(named_services):
    lines = []
    app = BaseEntrypoint.__new__(BaseEntrypoint)
    app.logger = SimpleNamespace(log=lambda text, level="INFO": lines.append((level, text)))
    app.named_services = named_services
    app.runtime_identity = lambda: {"tenant": "t", "project": "p"}
    app._named_services_bundle_id = lambda: "app@1-0"
    app._configure_named_service_schema_search = lambda provider: None
    return app, lines


def _provider(name, ensure):
    return SimpleNamespace(provider=SimpleNamespace(ensure_schema_catalog_index=ensure), spec=SimpleNamespace(provider_id=name))


@pytest.mark.asyncio
async def test_the_registry_that_could_not_be_built():
    def no_registry():
        raise LookupError(PRIVATE)

    app, lines = _app(no_registry)
    await app._ensure_named_services_schema_indexes()
    [(level, text)] = lines
    assert level == "WARNING" and "registry construction failed (non-fatal): LookupError at " in text
    assert "tests/test_named_services_schema_log.py:" in text and text.endswith(" in no_registry")
    assert "made-up" not in text and "ann@" not in text


@pytest.mark.asyncio
async def test_the_list_that_could_not_be_prepared_and_the_next_one_still_is():
    def provider_call():
        raise TimeoutError(PRIVATE)

    async def fails(*, context):
        try:
            provider_call()
        except TimeoutError as exc:
            raise RuntimeError(f"embedding: {exc}") from exc

    async def works(*, context):
        return [{"vector_backend": "sqlite"}]

    app, lines = _app(lambda: SimpleNamespace(providers=lambda: [_provider("first", fails), _provider("second", works)]))
    await app._ensure_named_services_schema_indexes()
    (level, text), (_, ready) = lines
    assert level == "WARNING" and "preparation failed provider=first (non-fatal): RuntimeError at " in text
    assert " in fails < TimeoutError at " in text and text.endswith(" in provider_call")
    assert "made-up" not in text and "ann@" not in text and "\n" not in text
    assert "index ready provider=second" in ready
