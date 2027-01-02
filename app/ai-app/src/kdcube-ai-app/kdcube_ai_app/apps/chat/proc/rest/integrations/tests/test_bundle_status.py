# SPDX-License-Identifier: MIT

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.proc.app_deployment.models import AppStaticSurfaceManifest
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.infra.plugin import bundle_registry
from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, BundlesRegistry


def _wire(monkeypatch: pytest.MonkeyPatch, tmp_path, *, host: str = "127.0.0.1"):
    source = {
        "mode": "snapshot",
        "commit": "abc123",
        "path": str(tmp_path),
        "mounted_path": "/bundles/app@1-0",
    }
    lifecycle = SimpleNamespace(
        loaded_source_diagnostic=lambda bundle_id: {
            "source": source,
            "application_generation": "app-generation-1",
            "path": str(tmp_path),
        }
        if bundle_id == "app@1-0"
        else None
    )
    request = SimpleNamespace(
        client=SimpleNamespace(host=host),
        app=SimpleNamespace(
            state=SimpleNamespace(
                redis_async=object(),
                application_lifecycle=lifecycle,
            )
        ),
    )
    registry = BundlesRegistry(
        default_bundle_id="app@1-0",
        bundles={
            "app@1-0": BundleEntry(
                id="app@1-0",
                path="/bundles/app@1-0",
                module="entrypoint",
                singleton=True,
            )
        },
    )

    async def _load_registry(*args):
        del args
        return registry

    async def _load_widget_manifest(_storage_root, _generation=None):
        return AppStaticSurfaceManifest(
            tenant="tenant-a",
            project="project-a",
            bundle_id="app@1-0",
            source_generation="source-generation-1",
            application_generation="app-generation-1",
            props_fingerprint="props-1",
            deployment_signature="deployment-1",
            generated_at="2026-09-24T00:00:00Z",
            source=source,
        )

    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(
            TENANT="tenant-a",
            PROJECT="project-a",
            INSTANCE_ID="proc-1",
        ),
    )
    monkeypatch.setattr(integrations, "load_registry", _load_registry)
    monkeypatch.setattr(integrations, "load_deployment_manifest", _load_widget_manifest)
    monkeypatch.setattr(
        integrations,
        "load_bundle_manifest",
        lambda *args, **kwargs: pytest.fail("status must not import bundle code"),
    )
    monkeypatch.setattr(
        bundle_registry,
        "get_all",
        lambda: {"app@1-0": {"id": "app@1-0", "path": str(tmp_path), "source": source}},
    )

    return request, source


@pytest.mark.asyncio
async def test_live_bundle_status_reads_loaded_and_widget_receipts_without_importing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    request, source = _wire(monkeypatch, tmp_path)
    result = await integrations.internal_bundle_status(
        integrations.BundleStatusRequest(bundle_id="app@1-0"),
        request,
    )

    assert result["loaded"] is True
    assert result["source"] == source
    assert result["process"] == {
        "component": "chat-proc",
        "instance_id": "proc-1",
        "pid": result["process"]["pid"],
        "loaded": {
            "source": source,
            "application_generation": "app-generation-1",
            "path": str(tmp_path),
        },
    }
    assert result["widget"]["source"] == source
    assert result["widget"]["deployment_signature"] == "deployment-1"
    assert result["path_exists"] is True


@pytest.mark.asyncio
async def test_several_explicit_ids_are_answered_in_one_request(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """One request per app tripped the gateway's anonymous burst limit (10 per 60 s)."""
    request, source = _wire(monkeypatch, tmp_path)
    result = await integrations.internal_bundle_status(
        integrations.BundleStatusRequest(bundle_ids=["app@1-0", "other@1", "app@1-0", " "]),
        request,
    )
    assert result["status"] == "ok" and list(result["bundles"]) == ["app@1-0", "other@1"]
    assert result["bundles"]["app@1-0"]["loaded"] is True and result["bundles"]["app@1-0"]["source"] == source
    assert result["bundles"]["other@1"]["declared"] is False and result["bundles"]["other@1"]["loaded"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,status", [
    ({}, 400),
    ({"bundle_ids": [f"a{i}@1" for i in range(65)]}, 400),
])
async def test_status_refuses_no_id_or_too_many(monkeypatch: pytest.MonkeyPatch, tmp_path, payload, status) -> None:
    request, _ = _wire(monkeypatch, tmp_path)
    with pytest.raises(integrations.HTTPException) as raised:
        await integrations.internal_bundle_status(integrations.BundleStatusRequest(**payload), request)
    assert raised.value.status_code == status


@pytest.mark.asyncio
async def test_status_stays_loopback_only_for_a_batch(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    request, _ = _wire(monkeypatch, tmp_path, host="172.18.0.1")  # a call through the published port
    with pytest.raises(integrations.HTTPException) as raised:
        await integrations.internal_bundle_status(integrations.BundleStatusRequest(bundle_ids=["app@1-0"]), request)
    assert raised.value.status_code == 403
