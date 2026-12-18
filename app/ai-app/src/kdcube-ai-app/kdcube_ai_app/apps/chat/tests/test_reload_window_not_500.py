"""Requests caught in an app reload are answered as not ready or as a disconnect, never as a server error.

Two cases a board reload showed:

- A call admitted before the reload keeps running the old generation's code after the reload evicted that
  generation's virtual package (``kdcube_bundle_*``) from ``sys.modules``. Its next function-level import of its own
  package fails with ``ModuleNotFoundError`` naming the evicted package. It is answered with the retryable
  ``application_not_ready`` (503), and its retry reaches the current generation. An import error for a package that
  is still loaded is the app's own defect and stays a 500.
- An MCP client that stops waiting before the app is ready leaves nobody to answer: building the not-ready answer
  must not fail on reading its body, and the request is recorded as a client disconnect (499).
"""

from __future__ import annotations

import sys
import types

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.tests.test_integrations_operations_auth import (
    _dispatch,
    _patch_bundle_runtime,
    _session,
)
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationNotReadyError,
    ApplicationReadinessMode,
    ApplicationReadinessSnapshot,
)
from kdcube_ai_app.infra.plugin.bundle_loader import api, evicted_generation_not_ready

PACKAGE = "kdcube_bundle_reloadwindowtest"


@pytest.fixture
def generation():
    """One app generation's virtual package, with a module whose function imports a sibling lazily."""
    package = types.ModuleType(PACKAGE)
    package.__path__ = []
    services = types.ModuleType(f"{PACKAGE}.services")
    services.__path__ = []
    machines = types.ModuleType(f"{PACKAGE}.services.machines")
    machines.__package__ = f"{PACKAGE}.services"
    exec("def list_machines():\n    from . import machine_agents\n    return machine_agents\n", machines.__dict__)
    loaded = {PACKAGE: package, f"{PACKAGE}.services": services}
    sys.modules.update(loaded)

    def evict():
        for name in loaded:
            sys.modules.pop(name, None)

    def reload():
        sys.modules.update(loaded)

    yield SimpleGeneration(machines=machines, evict=evict, reload=reload)
    evict()


class SimpleGeneration:
    def __init__(self, *, machines, evict, reload):
        self.machines = machines
        self.evict = evict
        self.reload = reload


def _workflow_running(generation):
    class _Workflow:
        @api(alias="resources_list")
        async def resources_list(self, **kwargs):
            return generation.machines.list_machines()

    return _Workflow()


def _patch_workflow(monkeypatch, generation):
    _patch_bundle_runtime(monkeypatch)

    async def _get_workflow_instance(spec, wf_config, comm_context=None, redis=None, pg_pool=None):
        return _workflow_running(generation), None

    monkeypatch.setattr(integrations, "get_workflow_instance_async", _get_workflow_instance)


@pytest.mark.asyncio
async def test_an_operation_still_running_on_an_evicted_generation_is_told_the_app_is_not_ready(
        monkeypatch, generation):
    _patch_workflow(monkeypatch, generation)
    generation.evict()  # the reload evicts the generation while the call is admitted on it

    with pytest.raises(ApplicationNotReadyError) as raised:
        await _dispatch("resources_list", _session(["kdcube:role:member"]))

    assert isinstance(raised.value.__cause__, ModuleNotFoundError)
    assert raised.value.public_payload["retryable"] is True
    assert raised.value.public_payload["application_id"] == "bundle.demo"
    assert raised.value.snapshot.error_code == "generation_evicted"


@pytest.mark.asyncio
async def test_an_import_error_in_a_loaded_generation_stays_the_apps_own_failure(monkeypatch, generation):
    _patch_workflow(monkeypatch, generation)  # not evicted: the sibling module simply does not exist

    with pytest.raises(HTTPException) as raised:
        await _dispatch("resources_list", _session(["kdcube:role:member"]))

    assert raised.value.status_code == 500


def test_only_an_import_error_naming_an_evicted_app_package_is_not_ready(generation):
    scope = {"tenant": "tenant-a", "project": "project-a", "application_id": "bundle.demo"}
    assert evicted_generation_not_ready(RuntimeError("boom"), **scope) is None
    assert evicted_generation_not_ready(ModuleNotFoundError("x", name="requests_toolbelt"), **scope) is None
    # A loaded generation that lacks a module names the parent package, not the root: the app's own defect.
    with pytest.raises(ImportError) as loaded_error:
        generation.machines.list_machines()
    assert evicted_generation_not_ready(loaded_error.value, **scope) is None
    generation.evict()
    assert evicted_generation_not_ready(ModuleNotFoundError("x", name=PACKAGE), **scope) is not None
    # "cannot import name … from <root>" comes from a loaded root: the app's own defect.
    assert evicted_generation_not_ready(ImportError("cannot import name 'x'", name=PACKAGE), **scope) is None
    assert evicted_generation_not_ready(
        ModuleNotFoundError("x", name=PACKAGE), tenant="", project="project-a", application_id="bundle.demo",
    ) is None


def _not_ready() -> ApplicationNotReadyError:
    return ApplicationNotReadyError(ApplicationReadinessSnapshot(
        tenant="tenant-a", project="project-a", application_id="bundle.demo",
        readiness=ApplicationReadinessMode.INDEPENDENT, state=ApplicationLifecycleState.PREPARING,
        desired_generation="g2", ready_generation=None, attempt=1, error_code=None, error_message=None,
        retry_at=None, started_at=None, finished_at=None, updated_at="2026-12-18T00:00:00+00:00",
    ))


def _mcp_request(*, disconnected: bool) -> Request:
    delivered = False

    async def _receive():
        nonlocal delivered
        if disconnected or delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}',
                "more_body": False}

    return Request(
        {
            "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/mcp", "raw_path": b"/mcp", "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
        },
        _receive,
    )


@pytest.mark.asyncio
async def test_an_mcp_client_that_left_before_the_app_was_ready_is_a_disconnect_not_a_server_error():
    response = await integrations._mcp_application_not_ready_response(_mcp_request(disconnected=True), _not_ready())

    assert response.status_code == 499


@pytest.mark.asyncio
async def test_an_mcp_client_still_waiting_gets_the_protocol_not_ready_answer():
    response = await integrations._mcp_application_not_ready_response(_mcp_request(disconnected=False), _not_ready())

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    assert b'"id":7' in response.body


def test_the_answer_holds_when_the_next_generation_registers_the_same_package_before_the_check(generation):
    """The virtual package's name is stable per app path: the next generation may register it again first."""
    generation.evict()
    with pytest.raises(ModuleNotFoundError) as evicted_error:
        generation.machines.list_machines()
    generation.reload()  # the next generation registers the same root package

    not_ready = evicted_generation_not_ready(
        evicted_error.value, tenant="tenant-a", project="project-a", application_id="bundle.demo",
    )

    assert not_ready is not None
    assert not_ready.snapshot.error_code == "generation_evicted"
