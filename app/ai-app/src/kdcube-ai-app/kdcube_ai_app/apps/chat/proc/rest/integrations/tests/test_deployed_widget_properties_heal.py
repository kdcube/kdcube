# SPDX-License-Identifier: MIT

"""A live properties write that told nobody must not leave a deployed page refused until a reload.

The served page still refuses while its manifest was deployed with other properties (the
properties decide who may see it), but it asks for the app to be prepared again, once per app
and set of properties across every process that shares the Redis.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.app_deployment import properties_heal
from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import (
    props_fingerprint,
    source_generation_for_spec,
)
from kdcube_ai_app.apps.chat.proc.app_deployment.models import AppStaticSurfaceManifest
from kdcube_ai_app.apps.chat.proc.app_deployment.storage import write_deployment_manifest
from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.infra.plugin import bundle_storage
from kdcube_ai_app.infra.plugin.bundle_store import props_update_channel

TENANT, PROJECT, APP = "tenant-a", "project-a", "app@1-0"
GENERATION = "application-generation-current"


class SharedRedis:
    """The Redis every process of a deployment shares: SET NX is atomic, PUBLISH is recorded."""

    def __init__(self, *, fail_set: bool = False) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.published: list[tuple[str, dict]] = []
        self.fail_set = fail_set

    async def set(self, key, value, nx=False, ex=None):
        if self.fail_set:
            raise ConnectionError("redis unavailable")
        if nx and key in self.values:
            return None
        self.values[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def publish(self, channel, message):
        self.published.append((channel, json.loads(message)))
        return 1


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/widget",
            "raw_path": b"/widget",
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
            "app": SimpleNamespace(state=SimpleNamespace()),
        }
    )


async def _deployed_with(monkeypatch, tmp_path: Path, *, redis, deployed_props: dict, live_props: dict) -> None:
    entry = SimpleNamespace(
        id=APP,
        path="/bundles/app",
        module="entrypoint",
        singleton=False,
        repo=None,
        ref=None,
        subdir=None,
        git_commit=None,
    )
    await write_deployment_manifest(
        tmp_path,
        AppStaticSurfaceManifest(
            tenant=TENANT,
            project=PROJECT,
            bundle_id=APP,
            source_generation=source_generation_for_spec(entry),
            application_generation=GENERATION,
            props_fingerprint=props_fingerprint(deployed_props),
            deployment_signature="deploy",
            generated_at="2026-12-20T05:00:00+00:00",
            widgets={},
        ),
    )

    async def _load_registry(*args, **kwargs):
        return SimpleNamespace(bundles={APP: entry})

    async def _live_props(**kwargs):
        return dict(live_props)

    monkeypatch.setattr(integrations, "_resolve_path_scope", lambda **kwargs: (TENANT, PROJECT))
    monkeypatch.setattr(integrations, "_get_app_redis", lambda request: redis)
    monkeypatch.setattr(integrations, "load_registry", _load_registry)
    monkeypatch.setattr(integrations, "store_read_bundle_props_from_authority", _live_props)
    monkeypatch.setattr(bundle_storage, "bundle_storage_dir", lambda **kwargs: tmp_path)


async def _load_page() -> HTTPException:
    with pytest.raises(HTTPException) as exc_info:
        await integrations._try_serve_deployed_static_widget_app(
            tenant=TENANT,
            project=PROJECT,
            bundle_id=APP,
            widget_alias="stats",
            widget_path="index.html",
            request=_request(),
            session=SimpleNamespace(roles=[]),
            application_generation=GENERATION,
        )
    return exc_info.value


def _assert_retryable_properties_refusal(exc: HTTPException) -> None:
    assert exc.status_code == 503
    assert exc.headers == {"Retry-After": "2"}
    assert exc.detail["reason"] == "application_properties_mismatch"
    assert exc.detail["retryable"] is True


@pytest.mark.asyncio
async def test_a_write_that_published_nothing_makes_the_page_ask_for_a_new_preparation(
    monkeypatch, tmp_path: Path
) -> None:
    # The app's descriptor file was written in place: the live properties moved, no update was published.
    redis = SharedRedis()
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 1}, live_props={"revision": 2})

    _assert_retryable_properties_refusal(await _load_page())

    assert redis.published == [
        (
            props_update_channel(TENANT, PROJECT),
            {
                "type": "bundles.props.update",
                "bundle_id": APP,
                "tenant": TENANT,
                "project": PROJECT,
                "ts": redis.published[0][1]["ts"],
                "source": properties_heal.SOURCE,
            },
        )
    ]


@pytest.mark.asyncio
async def test_the_version_that_serves_answers_the_page_and_a_new_preparation_is_asked_for_once(
    monkeypatch, tmp_path: Path
) -> None:
    # A miss sends the page to that version, which decides by the live properties who may see it.
    redis = SharedRedis()
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 1}, live_props={"revision": 2})
    asked: list[dict] = []
    monkeypatch.setattr(
        integrations,
        "application_readiness_registry",
        SimpleNamespace(serving_version=lambda **where: asked.append(where) or object()),
    )
    for _ in range(3):
        assert await integrations._try_serve_deployed_static_widget_app(
            tenant=TENANT, project=PROJECT, bundle_id=APP, widget_alias="stats", widget_path="index.html",
            request=_request(), session=SimpleNamespace(roles=[]), application_generation=GENERATION,
        ) is integrations._DEPLOYED_STATIC_WIDGET_MISS
    assert asked[0] == {"tenant": TENANT, "project": PROJECT, "application_id": APP}
    assert len(redis.published) == 1


@pytest.mark.asyncio
async def test_many_page_loads_on_many_processes_ask_once_per_app_and_properties(
    monkeypatch, tmp_path: Path
) -> None:
    # One Redis shared by every process and machine; the claim lives there, not in a process.
    redis = SharedRedis()
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 1}, live_props={"revision": 2})

    refusals = await asyncio.gather(*(_load_page() for _ in range(50)), return_exceptions=True)

    for refusal in refusals:
        _assert_retryable_properties_refusal(refusal)
    assert len(redis.published) == 1
    claim = properties_heal.properties_heal_key(
        tenant=TENANT,
        project=PROJECT,
        bundle_id=APP,
        props_fingerprint=props_fingerprint({"revision": 2}),
    )
    assert redis.ttls == {claim: properties_heal.CLAIM_SECONDS}

    # Properties that move again are a new claim: one more preparation, not a storm.
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 1}, live_props={"revision": 3})
    await asyncio.gather(*(_load_page() for _ in range(20)), return_exceptions=True)
    assert len(redis.published) == 2


@pytest.mark.asyncio
async def test_without_redis_the_page_answers_as_before(monkeypatch, tmp_path: Path) -> None:
    redis = SharedRedis(fail_set=True)
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 1}, live_props={"revision": 2})

    _assert_retryable_properties_refusal(await _load_page())
    assert redis.published == []


@pytest.mark.asyncio
async def test_matching_properties_ask_for_nothing(monkeypatch, tmp_path: Path) -> None:
    redis = SharedRedis()
    await _deployed_with(monkeypatch, tmp_path, redis=redis, deployed_props={"revision": 2}, live_props={"revision": 2})

    result = await integrations._try_serve_deployed_static_widget_app(
        tenant=TENANT,
        project=PROJECT,
        bundle_id=APP,
        widget_alias="stats",
        widget_path="index.html",
        request=_request(),
        session=SimpleNamespace(roles=[]),
        application_generation=GENERATION,
    )

    assert result is integrations._DEPLOYED_STATIC_WIDGET_MISS  # no such widget in this manifest
    assert redis.published == [] and redis.values == {}
