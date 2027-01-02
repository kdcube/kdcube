# SPDX-License-Identifier: MIT
"""The ASSET route end to end, through proc's own app and gateway middleware.

Real: proc's FastAPI app and middleware, ``match_asset_route``, ``GatewayPolicyResolver``,
``FastAPIGatewayAdapter``, ``RequestGateway.process_request``, ``RateLimiter`` against a disposable
Redis (KDCUBE_TEST_REDIS_URL), and the asset handler. Stubbed: who the caller is (a header names a
test user), the site catalog and readiness, the bundle storage location, and the widget's own
visibility decision (``_serve_static_widget_app``, whose ``asset_root_only`` checks are tested in
test_widget_build_root.py). The site's SPA handler and the widget payload are spied on: an asset
request must never reach them.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.proc import web_app
from kdcube_ai_app.apps.chat.proc.rest.integrations import asset_serving, integrations as rest
from kdcube_ai_app.apps.chat.sdk.solutions.sites.registry import ApplicationSite, ApplicationSiteTarget
from kdcube_ai_app.apps.middleware.gateway import FastAPIGatewayAdapter
from kdcube_ai_app.apps.middleware.gateway_policy import EndpointClass, GatewayPolicyResolver
from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.infra.plugin.app_readiness import ApplicationNotReadyError
from kdcube_ai_app.infra.gateway.asset_routes import parse_asset_routes
from kdcube_ai_app.infra.gateway.gateway import RequestGateway
from kdcube_ai_app.infra.gateway.rate_limiter import RateLimitConfig, RateLimiter
from kdcube_ai_app.infra.plugin import bundle_storage

pytestmark = pytest.mark.skipif(
    not os.getenv("KDCUBE_TEST_REDIS_URL"), reason="requires a disposable Redis (KDCUBE_TEST_REDIS_URL)"
)

SITE = "/api/integrations/sites/example-site/assets/"
ROOT = "/api/integrations/site-root/assets/"
WIDGET = "/api/integrations/bundles/tenant-a/project-a/example-app@1-0/widgets/example_widget/assets/"
JS = b"export const board = 1;\n" * 100


class _Circuit:
    async def check_request_allowed(self, session):
        return None

    async def record_success(self):
        return None

    async def record_failure(self, reason):
        return None


class _Auth:
    """Who the caller is: header x-test-user names alice (may see the widget), bob (may not) or nobody."""

    async def resolve_session(self, request, context, allow_connection_hub=True):
        name = request.headers.get("x-test-user", "")
        user_type = UserType.REGISTERED if name else UserType.ANONYMOUS
        return SimpleNamespace(
            session_id=f"session-{name or 'anonymous'}-{request.app.state.test_run}",
            user_id=name or None,
            user_type=user_type,
            roles=["viewer"] if name == "alice" else [],
            rate_limit_subject="",
        )


class _Harness:
    def __init__(
        self, tmp_path: Path, monkeypatch, *, asset_burst: int = 50, redis_url: str | None = None,
        site_auth_mode: str = rest.SITE_AUTH_PLATFORM_SESSION,
    ):
        import redis.asyncio as aioredis

        self.run = uuid.uuid4().hex
        self.site_build = tmp_path / "site"
        assets = self.site_build / "ui" / "assets"
        assets.mkdir(parents=True)
        (self.site_build / "ui" / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
        (assets / "index-a1.js").write_bytes(JS)
        (assets / "dir").mkdir()
        (assets / "inside-link.js").symlink_to(assets / "index-a1.js")
        (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
        (assets / "outside-link.js").symlink_to(tmp_path / "secret.txt")
        self.widget_build = tmp_path / "widget"
        (self.widget_build / "assets").mkdir(parents=True)
        (self.widget_build / "index.html").write_text("<html>WIDGET</html>", encoding="utf-8")
        (self.widget_build / "assets" / "w-b2.js").write_bytes(b"widget();")

        roles = {role: {"burst": asset_burst, "hourly": 1000}
                 for role in ("anonymous", "external", "registered", "paid", "privileged")}
        self.gateway_config = SimpleNamespace(
            tenant_id="tenant-a",
            project_id="project-a",
            asset_routes=parse_asset_routes({
                "targets": [
                    {"kind": "site", "site": "example-site"},
                    {"kind": "site_root", "host": "app.example.com", "site": "example-site"},
                    {"kind": "widget", "bundle": "example-app@1-0", "widget": "example_widget"},
                ],
                "limits": {**roles, "aggregate": {"burst": 1000, "hourly": 10000}},
                "max_in_flight_per_process": 8,
            }),
            redis=SimpleNamespace(rate_limit_key_ttl=3600),
            profile=SimpleNamespace(value="test"),
        )
        limiter = RateLimiter.__new__(RateLimiter)
        limiter.redis_url = redis_url or os.environ["KDCUBE_TEST_REDIS_URL"]
        limiter.redis = aioredis.from_url(limiter.redis_url)
        limiter.gateway_config = self.gateway_config
        limiter.monitor = SimpleNamespace(record_throttling_event=self._noop)
        limiter.RATE_LIMIT_PREFIX = f"test:asset-e2e:{self.run}"
        limiter.limits = {
            UserType.REGISTERED: RateLimitConfig(requests_per_hour=1000, burst_limit=50, burst_window=60),
            UserType.ANONYMOUS: RateLimitConfig(requests_per_hour=1000, burst_limit=50, burst_window=60),
        }
        self.limiter = limiter
        self.backpressure: list[str] = []

        async def _capacity(user_type, session, context, endpoint):
            self.backpressure.append(endpoint)

        gateway = RequestGateway.__new__(RequestGateway)
        gateway.gateway_config = self.gateway_config
        gateway.circuit_manager = SimpleNamespace(get_circuit_breaker=lambda name, cfg=None: _Circuit())
        gateway.rate_limiter = limiter
        gateway.backpressure_manager = SimpleNamespace(check_capacity=_capacity)
        gateway.throttling_monitor = SimpleNamespace(record_request=self._noop)
        policy = GatewayPolicyResolver()
        policy._component = "proc"
        self.policies: list[EndpointClass] = []
        real_resolve = policy.resolve

        def _resolve(request):
            decided = real_resolve(request)
            self.policies.append(decided.cls)
            return decided

        policy.resolve = _resolve
        adapter = FastAPIGatewayAdapter(gateway, policy)
        adapter.request_auth_resolver = _Auth()
        # The state keeps its values in this dictionary, not as attributes. Set as attributes, a second harness in one
        # test makes pytest 9.2 remove them twice at the end.
        for name, value in (("gateway_adapter", adapter), ("test_run", self.run), ("draining", False)):
            monkeypatch.setitem(web_app.app.state._state, name, value)

        site = ApplicationSite(
            alias="example-site", application_id="example-app@1-0", auth_mode=site_auth_mode,
            target=ApplicationSiteTarget(path="/bundles/example-app", module="entrypoint", singleton=False),
            hosts=("app.example.com",), default=False,
        )

        class _Catalog:
            tenant, project, revision = "tenant-a", "project-a", "r1"

            def resolve(self, *, alias="", host=""):
                if alias:
                    return site if alias == "example-site" else None
                return site if host.split(":")[0].lower() == "app.example.com" else None

            def resolve_path_alias(self, *, alias, path):
                return None

        async def _catalog(request):
            return _Catalog()

        self.not_ready = False

        def _ready(**kwargs):
            if self.not_ready:
                raise ApplicationNotReadyError(SimpleNamespace(
                    application_id="example-app@1-0",
                    state=SimpleNamespace(value="loading"),
                    public_unavailable_payload=lambda: {"status": "loading"},
                ))
            return None

        async def _widget(**kwargs):
            if "viewer" not in (kwargs["session"].roles or []):
                raise HTTPException(status_code=403, detail="Bundle widget example_widget is not visible to this user")
            assert kwargs["asset_root_only"] is True
            return rest.WidgetBuildRoot(self.widget_build)

        self.spa_calls: list = []
        self.payload_calls: list = []

        async def _spa(*args, **kwargs):
            self.spa_calls.append(kwargs.get("path"))
            raise HTTPException(status_code=418, detail="the router served it")

        async def _payload(*args, **kwargs):
            self.payload_calls.append(kwargs)
            return {}

        self.opened: list[str] = []
        real_open = asset_serving.open_asset

        def _open(directory, name):
            self.opened.append(name)
            return real_open(directory, name)

        monkeypatch.setattr(rest, "_application_site_catalog", _catalog)
        monkeypatch.setattr(rest, "_require_application_ready", _ready)
        monkeypatch.setattr(rest, "_serve_static_widget_app", _widget)
        monkeypatch.setattr(rest, "serve_static_asset", _spa)
        monkeypatch.setattr(rest, "_fetch_bundle_widget_payload", _payload)
        monkeypatch.setattr(asset_serving, "open_asset", _open)
        monkeypatch.setattr(bundle_storage, "storage_for_spec", lambda **kwargs: self.site_build)

    @staticmethod
    async def _noop(*args, **kwargs):
        return None

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=web_app.app), base_url="http://app.example.com")

    async def counts(self) -> dict[str, int]:
        found = {}
        async for key in self.limiter.redis.scan_iter(match=f"{self.limiter.RATE_LIMIT_PREFIX}:*:burst"):
            found[key.decode().removeprefix(self.limiter.RATE_LIMIT_PREFIX + ":")] = await self.limiter.redis.zcard(key)
        return found

    async def close(self):
        await self.limiter.redis.aclose()


def _run(coro):
    return asyncio.run(coro)


def test_a_registered_site_file_is_served_on_the_asset_budget_never_by_the_router(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            response = await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})
            assert response.status_code == 200
            assert response.content == JS
            assert response.headers["cache-control"] == "private, no-cache"
            assert response.headers["etag"]
            root = await client.get(ROOT + "index-a1.js", headers={"x-test-user": "alice", "host": "app.example.com"})
            assert root.status_code == 200 and root.content == JS
        assert h.policies == [EndpointClass.ASSET, EndpointClass.ASSET]
        assert await h.counts() == {f"session-alice-{h.run}:asset:burst": 2, "asset:aggregate:burst": 2}
        assert h.backpressure == [SITE + "index-a1.js", ROOT + "index-a1.js"]
        assert h.spa_calls == [] and h.payload_calls == []
        await h.close()

    _run(run())


def test_a_widget_file_is_authorized_before_the_file_is_touched(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            allowed = await client.get(WIDGET + "w-b2.js", headers={"x-test-user": "alice"})
            hidden = await client.get(WIDGET + "w-b2.js", headers={"x-test-user": "bob"})
            anonymous = await client.get(WIDGET + "w-b2.js")
            site_anonymous = await client.get(SITE + "index-a1.js")
        assert allowed.status_code == 200 and allowed.content == b"widget();"
        assert allowed.headers["cache-control"] == "private, no-cache"
        assert hidden.status_code == 403
        assert anonymous.status_code == 401 and site_anonymous.status_code == 401
        assert hidden.json() == {"detail": "User has no roles assigned."}
        for refusal in (anonymous, site_anonymous):
            assert refusal.json() == {"detail": "User is required.", "code": "sign_in_required"}
        assert h.opened == ["w-b2.js"]
        assert h.payload_calls == []
        await h.close()

    _run(run())


@pytest.mark.parametrize("name", ["missing.js", "dir", "inside-link.js", "outside-link.js"])
def test_a_miss_is_a_plain_404_never_the_spa_or_the_widget_payload(tmp_path, monkeypatch, name):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            site = await client.get(SITE + name, headers={"x-test-user": "alice"})
            widget = await client.get(WIDGET + name, headers={"x-test-user": "alice"})
        for response in (site, widget):
            assert response.status_code == 404
            assert response.json() == {"detail": "Not found"}
            assert b"<html" not in response.content
        assert h.spa_calls == [] and h.payload_calls == []
        await h.close()

    _run(run())


@pytest.mark.parametrize(
    "path, status",
    [
        (SITE + "..%2Findex.html", 400),
        (SITE + "%2e%2e", 400),
        (SITE + "a/b.js", 400),
        (SITE + "index-a1.js?v=1", 400),
    ],
)
def test_ambiguous_requests_are_refused_before_the_gateway(tmp_path, monkeypatch, path, status):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            response = await client.get(path, headers={"x-test-user": "alice"})
            post = await client.post(SITE + "index-a1.js", headers={"x-test-user": "alice"})
            forwarded = await client.get(
                ROOT + "index-a1.js", headers={"x-test-user": "alice", "x-forwarded-host": "example.com"},
            )
        assert response.status_code == status
        assert post.status_code == 405 and forwarded.status_code == 400
        assert h.opened == [] and h.spa_calls == [] and h.payload_calls == []
        assert await h.counts() == {}
        await h.close()

    _run(run())


def test_a_client_sent_forwarded_host_does_not_choose_the_site_root(tmp_path, monkeypatch):
    # The proxies pass a client's own X-Forwarded-Host through on /api/integrations/.
    # The site root is bound by Host alone, so the header cannot pick a host-bound site.
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            chosen = await client.get(
                "/api/integrations/site-root/",
                headers={"x-test-user": "alice", "host": "other.example.com", "x-forwarded-host": "app.example.com"},
            )
            served_spa_before = list(h.spa_calls)
            bound = await client.get("/api/integrations/site-root/", headers={"x-test-user": "alice"})
        assert chosen.status_code == 400
        assert chosen.json()["detail"] == "X-Forwarded-Host does not match Host"
        assert served_spa_before == []
        assert bound.status_code == 418 and h.spa_calls == ["index.html"]
        await h.close()

    _run(run())


def test_an_unregistered_target_keeps_the_ordinary_route_and_the_main_budget(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            response = await client.get(
                "/api/integrations/sites/connections/assets/x.js", headers={"x-test-user": "alice"},
            )
        assert response.status_code == 404  # the ordinary site route: unknown site
        assert h.policies == [EndpointClass.CHAT_INGRESS]
        assert await h.counts() == {f"session-alice-{h.run}:burst": 1}
        await h.close()

    _run(run())


def test_the_asset_limit_refuses_with_429_and_operations_keep_their_own_budget(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch, asset_burst=3)
        async with h.client() as client:
            statuses = [
                (await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})).status_code
                for _ in range(4)
            ]
            refused = await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})
            ordinary = await client.get(
                "/api/integrations/sites/connections/assets/x.js", headers={"x-test-user": "alice"},
            )
        assert statuses == [200, 200, 200, 429]
        assert refused.status_code == 429 and int(refused.headers["retry-after"]) >= 1
        assert ordinary.status_code == 404  # admitted on the main budget
        assert h.opened == ["index-a1.js"] * 3
        await h.close()

    _run(run())


def test_a_public_file_carries_nothing_about_its_caller(tmp_path, monkeypatch):
    """A public file may be stored by any cache and replayed to anyone, so the whole response a
    signed-in caller gets, through every middleware, is the one anybody gets."""
    async def run():
        h = _Harness(tmp_path, monkeypatch, site_auth_mode="public")
        async with h.client() as client:
            responses = [
                await client.get(SITE + "index-a1.js", headers=headers)
                for headers in (
                    {"x-test-user": "alice", "x-request-id": "chosen-by-alice-0001"},
                    {"x-test-user": "bob"},
                    {},
                )
            ]
            private = await client.get(
                SITE.replace("example-site", "connections") + "x.js", headers={"x-request-id": "chosen-0002"},
            )
            conditional = await client.get(
                SITE + "index-a1.js", headers={"x-test-user": "alice", "if-none-match": responses[0].headers["etag"]},
            )
        per_request = {"date"}
        seen = [{k: v for k, v in r.headers.items() if k not in per_request} for r in responses]
        # The request id, even one the caller chose, is never on a response any cache may replay;
        # every other response keeps echoing it.
        assert all("x-request-id" not in r.headers for r in responses)
        assert private.headers["x-request-id"] == "chosen-0002"
        for response in responses:
            assert response.status_code == 200 and response.content == JS
            assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert not {k for k in response.headers if k.startswith(("x-session", "x-user", "x-kdcube"))}
            assert "set-cookie" not in response.headers
            assert set(response.headers) - per_request == {
                "cache-control", "content-length", "content-type", "etag", "x-content-type-options",
            }
        assert seen[0] == seen[1] == seen[2]
        # A public file is never answered by a conditional 304: it does not revalidate, so the
        # private-only 304 path (which runs after authorization) is not reached here.
        assert conditional.status_code == 200 and conditional.content == JS
        await h.close()

    _run(run())


def test_a_private_file_keeps_the_caller_headers_and_revalidates(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            response = await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})
        assert response.headers["cache-control"] == "private, no-cache"
        assert response.headers["x-user-type"] == "registered"
        assert response.headers["x-session-id"] == f"session-alice-{h.run}"
        await h.close()

    _run(run())


def test_revalidation_passes_authorization_again(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch)
        async with h.client() as client:
            first = await client.get(WIDGET + "w-b2.js", headers={"x-test-user": "alice"})
            etag = first.headers["etag"]
            again = await client.get(WIDGET + "w-b2.js", headers={"x-test-user": "alice", "if-none-match": etag})
            # The same cached copy, after sign-out or for another account: revalidation is refused.
            signed_out = await client.get(WIDGET + "w-b2.js", headers={"if-none-match": etag})
            other = await client.get(WIDGET + "w-b2.js", headers={"x-test-user": "bob", "if-none-match": etag})
        assert again.status_code == 304 and again.content == b""
        assert signed_out.status_code == 401 and other.status_code == 403
        await h.close()

    _run(run())


def test_a_failing_budget_store_or_a_target_not_ready_serves_no_file(tmp_path, monkeypatch):
    async def run():
        h = _Harness(tmp_path, monkeypatch, redis_url="redis://127.0.0.1:1/0")
        async with h.client() as client:
            down = await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})
        assert down.status_code == 503 and down.headers["retry-after"]
        assert h.opened == []
        await h.close()

        h = _Harness(tmp_path / "again", monkeypatch)
        h.not_ready = True
        async with h.client() as client:
            not_ready = await client.get(SITE + "index-a1.js", headers={"x-test-user": "alice"})
        assert not_ready.status_code == 503 and not_ready.json() == {"status": "loading"}
        assert h.opened == [] and h.spa_calls == []
        await h.close()

    _run(run())


def test_an_ordinary_route_public_file_carries_nothing_about_its_caller(tmp_path, monkeypatch):
    """The ordinary route too. A public widget's build file is served by the router (no ASSET
    target matches /public/widgets/) and sent public, so a CDN replays it to anyone. A signed-in
    caller's session id, user type, request id and proc instance must not be on it; a private
    response through the same middleware keeps them."""
    from fastapi.responses import Response

    async def run():
        h = _Harness(tmp_path, monkeypatch)
        cache = {"value": "public, max-age=31536000, immutable"}

        async def _public_widget(**kwargs):
            assert kwargs["public"] is True
            return Response(
                content=b"miniapp();", media_type="text/javascript",
                headers={"Cache-Control": cache["value"], "ETag": '"w322"'},
            )

        monkeypatch.setattr(rest, "_serve_static_widget_app", _public_widget)
        path = "/api/integrations/bundles/tenant-a/project-a/example-app@1-0/public/widgets/telegram_miniapp/assets/index-m1.js"
        async with h.client() as client:
            responses = [
                await client.get(path, headers=headers)
                for headers in (
                    {"x-test-user": "alice", "x-request-id": "chosen-by-alice-0322"},
                    {"x-test-user": "bob"},
                    {},
                )
            ]
            cache["value"] = "private, no-cache"
            private = await client.get(path, headers={"x-test-user": "alice", "x-request-id": "chosen-0323"})
        per_request = {"date"}
        seen = [{k: v for k, v in r.headers.items() if k not in per_request} for r in responses]
        for response in responses:
            assert response.status_code == 200 and response.content == b"miniapp();"
            assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
            assert not {k for k in response.headers if k.startswith(("x-session", "x-user", "x-kdcube", "x-request"))}
        assert seen[0] == seen[1] == seen[2]
        assert private.headers["x-session-id"] == f"session-alice-{h.run}"
        assert private.headers["x-user-type"] == "registered"
        assert private.headers["x-request-id"] == "chosen-0323"
        assert any(k.startswith("x-kdcube") for k in private.headers)
        await h.close()

    _run(run())
