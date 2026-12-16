# SPDX-License-Identifier: MIT
"""One decision on the raw path: registered build file, refusal, or the ordinary route.

The gateway's classification reads the same decision (never the path again), so the two agree.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.middleware.asset_route import (
    STATE_ASSET_ROUTE,
    AssetRefusal,
    AssetRoute,
    match_asset_route,
)
from kdcube_ai_app.apps.middleware.gateway_policy import (
    RATE_BUDGET_ASSET,
    RATE_BUDGET_DEFAULT,
    EndpointClass,
    GatewayPolicyResolver,
)
from kdcube_ai_app.infra.gateway.asset_routes import parse_asset_routes

SETTINGS = parse_asset_routes({
    "targets": [
        {"kind": "site", "site": "project-board"},
        {"kind": "widget", "bundle": "problem-board@1-0", "widget": "problem_board"},
        {"kind": "widget", "bundle": "problem-board@1-0", "widget": "project_core"},
        {"kind": "site_root", "host": "app.example.com", "site": "project-board"},
    ],
    "limits": {
        role: {"burst": 10, "hourly": 100}
        for role in ("anonymous", "external", "registered", "paid", "privileged", "aggregate")
    },
    "max_in_flight_per_process": 4,
})
WIDGET = "/api/integrations/bundles/tenant-a/project-a/problem-board@1-0/widgets/problem_board/assets/"


def _scope(raw_path: bytes, *, method="GET", query=b"", host=b"app.example.com", forwarded_host=None, path=None):
    headers = [(b"host", host)] if host is not None else []
    if forwarded_host is not None:
        headers.append((b"x-forwarded-host", forwarded_host))
    return {
        "type": "http",
        "method": method,
        "raw_path": raw_path,
        "path": path if path is not None else raw_path.decode("latin-1"),
        "query_string": query,
        "headers": headers,
    }


def _match(scope):
    return match_asset_route(scope, SETTINGS, tenant="tenant-a", project="project-a")


@pytest.mark.parametrize(
    "raw_path, kind, file_name",
    [
        (b"/api/integrations/sites/project-board/assets/index-BX12.js", "site", "index-BX12.js"),
        (WIDGET.encode() + b"index-a1.css", "widget", "index-a1.css"),
        (b"/api/integrations/bundles/tenant-a/project-a/problem-board@1-0/widgets/project_core/assets/x.js", "widget", "x.js"),
        (b"/api/integrations/site-root/assets/index-BX12.js", "site_root", "index-BX12.js"),
    ],
)
def test_registered_targets_are_asset_routes(raw_path, kind, file_name):
    result = _match(_scope(raw_path))
    assert isinstance(result, AssetRoute)
    assert result.target.kind == kind
    assert result.file_name == file_name


@pytest.mark.parametrize(
    "raw_path, host",
    [
        # not registered: another app's public widget, another bundle, another tenant, the build root files
        (b"/api/integrations/bundles/tenant-a/project-a/news@2026-05-20-12-05/public/widgets/news_run_stats/assets/x.js",
         b"app.example.com"),
        (b"/api/integrations/bundles/tenant-a/project-a/problem-board@1-0/widgets/chat/assets/x.js", b"app.example.com"),
        (b"/api/integrations/bundles/demo-tenant/demo-project/problem-board@1-0/widgets/problem_board/assets/x.js",
         b"app.example.com"),
        (b"/api/integrations/sites/project-board/index.html", b"app.example.com"),
        (b"/api/integrations/sites/project-board/", b"app.example.com"),
        (b"/api/integrations/sites/project-board/favicon.svg", b"app.example.com"),
        (b"/api/integrations/sites/connections/assets/x.js", b"app.example.com"),
        (b"/api/integrations/static/tenant-a/project-a/problem-board@1-0/assets/x.js", b"app.example.com"),
        # an encoded variant of a registered prefix is not a match
        (b"/api/integrations/sites/project%2Dboard/assets/x.js", b"app.example.com"),
        (b"/api/integrations/bundles/tenant-a/project-a/problem-board%401-0/widgets/problem_board/assets/x.js", b"app.example.com"),
        # site-root for a host that is not bound
        (b"/api/integrations/site-root/assets/x.js", b"example.com"),
        (b"/api/integrations/site-root/assets/x.js", b"evil.example"),
    ],
)
def test_everything_else_keeps_the_ordinary_route(raw_path, host):
    assert _match(_scope(raw_path, host=host)) is None


@pytest.mark.parametrize(
    "tail",
    [b"a/b.js", b"..%2Fx", b"%2e%2e", b"x%2Fy.js", b"", b".x", b"..", b"x.js/", b"a\\b.js", b"/x.js", b"x.js\n",
     b"x" * 129],
)
def test_a_registered_prefix_with_anything_but_one_plain_file_name_is_refused(tail):
    result = _match(_scope(WIDGET.encode() + tail))
    assert isinstance(result, AssetRefusal) and result.status_code == 400


def test_a_query_string_a_decoding_mismatch_and_other_methods_are_refused():
    assert _match(_scope(WIDGET.encode() + b"x.js", query=b"v=1")) == AssetRefusal(400, "Asset requests take no query string")
    mismatch = _match(_scope(WIDGET.encode() + b"x.js", path=WIDGET + "y.js"))
    assert isinstance(mismatch, AssetRefusal) and mismatch.status_code == 400
    for method in ("POST", "PUT", "DELETE", "OPTIONS"):
        assert _match(_scope(WIDGET.encode() + b"x.js", method=method)).status_code == 405
    assert isinstance(_match(_scope(WIDGET.encode() + b"x.js", method="HEAD")), AssetRoute)


def test_site_root_is_bound_by_host_only_and_a_differing_forwarded_host_is_refused():
    raw = b"/api/integrations/site-root/assets/x.js"
    assert isinstance(_match(_scope(raw, host=b"APP.example.com:443")), AssetRoute)
    assert isinstance(_match(_scope(raw, forwarded_host=b"app.example.com")), AssetRoute)
    refused = _match(_scope(raw, forwarded_host=b"example.com"))
    assert isinstance(refused, AssetRefusal) and refused.status_code == 400
    # A forwarded host cannot bind an unbound Host either.
    assert _match(_scope(raw, host=b"example.com", forwarded_host=b"app.example.com")) is None


def test_off_settings_match_nothing():
    assert match_asset_route(_scope(WIDGET.encode() + b"x.js"), parse_asset_routes(None), tenant="tenant-a",
                             project="project-a") is None


def _request(scope, asset_route=None) -> Request:
    request = Request({**scope, "app": SimpleNamespace(state=SimpleNamespace())})
    if asset_route is not None:
        setattr(request.state, STATE_ASSET_ROUTE, asset_route)
    return request


def test_the_policy_reads_the_decision_and_no_bypass_pattern_exempts_it():
    resolver = GatewayPolicyResolver()
    resolver._component = "proc"
    resolver.set_bypass_throttling_patterns([r"^/api/integrations/.*$", r".*\.js$"])
    scope = _scope(WIDGET.encode() + b"x.js")
    decided = _match(scope)
    policy = resolver.resolve(_request(scope, decided))
    assert policy.cls == EndpointClass.ASSET
    assert policy.rate_budget == RATE_BUDGET_ASSET
    assert (policy.bypass_throttling, policy.bypass_gate, policy.bypass_backpressure) == (False, False, False)

    # The same path without the decision (the ordinary route) is classified as before.
    ordinary = resolver.resolve(_request(scope))
    assert ordinary.cls == EndpointClass.CHAT_INGRESS
    assert ordinary.rate_budget == RATE_BUDGET_DEFAULT
