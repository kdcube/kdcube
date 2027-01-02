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
    assert " at test_named_services_schema_log.py:" in text and text.endswith(" in no_registry")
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


@pytest.mark.asyncio
async def test_what_the_code_itself_is_called_is_repeated_only_when_it_is_a_plain_name():
    async def fails(*, context):
        exec(compile("raise kind('made-up')", "/apps/ann@example.test/token=made-up\n.py", "exec"),
             {"kind": type("ann@example.test\nmade-up", (Exception,), {})})

    app, lines = _app(lambda: SimpleNamespace(providers=lambda: [_provider("first", fails)]))
    await app._ensure_named_services_schema_indexes()
    [(_, text)] = lines
    assert text.endswith("provider=first (non-fatal): ? at ?:1 in module")


@pytest.mark.asyncio
async def test_an_app_whose_source_cannot_be_read_does_not_stop_the_next_one():
    """Python asks a module's loader for its source lines when a traceback is described; that may fail too."""
    class Loader:
        def get_source(self, name):
            raise RuntimeError(PRIVATE)

    async def fails(*, context):
        exec(compile("raise TimeoutError()", "/apps/away/provider.py", "exec"),
             {"__name__": "provider", "__loader__": Loader()})

    async def works(*, context):
        return [{"vector_backend": "sqlite"}]

    app, lines = _app(lambda: SimpleNamespace(providers=lambda: [_provider("first", fails), _provider("second", works)]))
    await app._ensure_named_services_schema_indexes()
    assert lines[0][1].endswith("(non-fatal): TimeoutError at provider.py:1 in module")
    assert "index ready provider=second" in lines[1][1]


@pytest.mark.asyncio
async def test_an_error_that_cannot_be_described_is_a_question_mark(monkeypatch):
    from kdcube_ai_app.apps.utils import private_errors

    def no(*_):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(private_errors, "_related", no)
    assert private_errors.error_origins(ValueError(PRIVATE)) == "?"
