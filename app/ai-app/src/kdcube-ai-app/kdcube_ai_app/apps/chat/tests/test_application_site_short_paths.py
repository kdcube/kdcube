"""A site may name short paths for public GET operations of its own application.

``ui.main_view.site.paths`` maps one plain path segment to the alias of a public
operation of the application that owns the site:

    site:
      paths:
        welcome: greeting_page

``/welcome`` on the site's host (or ``/sites/<alias>/welcome``) then answers what
the operation's full address answers. A site without ``paths`` is unchanged.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.middleware.gateway_policy import GatewayPolicyResolver
from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
    ApplicationSiteCatalog,
    SiteRegistryError,
    build_application_site_catalog,
)


_APP = "hello@1"
_OTHER = "docs@1"
_HOST = "hello.example.com"
_SPECS = {
    _APP: {"path": "/applications/hello@1", "module": None, "singleton": False},
    _OTHER: {"path": "/applications/docs@1", "module": None, "singleton": False},
}


def _props(alias: str, **site) -> dict:
    return {"ui": {"main_view": {"site": {"enabled": True, "alias": alias, **site}}}}


def _catalog(*, paths=None, default: bool = False, auth: str = "platform_session", **site) -> ApplicationSiteCatalog:
    named = {**site, **({} if paths is None else {"paths": paths})}
    return build_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        application_props={
            _APP: _props("hello", hosts=[_HOST], auth={"mode": auth}, **named),
            _OTHER: _props("docs", hosts=["docs.example.com"], default=default),
        },
        application_specs=_SPECS,
    )


def _request(path: str, *, host: str = _HOST, query: bytes = b"") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query,
            "headers": [(b"host", host.encode("ascii")), (b"accept", b"text/html")],
            "scheme": "https",
            "server": (host, 443),
            "client": ("127.0.0.1", 12345),
            "http_version": "1.1",
        }
    )


@pytest.fixture
def served(monkeypatch):
    """What a request reached: an operation, a site file or the sign-in."""

    reached: list[tuple[str, dict]] = []

    async def _operation(**kwargs):
        reached.append(("operation", kwargs))
        return SimpleNamespace(status_code=200)

    async def _file(**kwargs):
        reached.append(("file", kwargs))
        return SimpleNamespace(status_code=200)

    def _sign_in(request, session, *, return_path=None):
        reached.append(("sign_in", {"return_path": return_path}))
        return SimpleNamespace(status_code=302)

    monkeypatch.setattr(integrations, "_call_bundle_op_limited", _operation)
    monkeypatch.setattr(integrations, "serve_static_asset", _file)
    monkeypatch.setattr(integrations, "enforce_platform_session_user", _sign_in)

    async def _get(catalog, path: str, *, site_alias: str = "", host: str = _HOST, query: bytes = b""):
        async def _current(_request):
            return catalog

        monkeypatch.setattr(integrations, "_application_site_catalog", _current)
        reached.clear()
        request = _request("/" + path, host=host, query=query)
        await integrations._serve_application_site(request=request, site_alias=site_alias, path=path)
        assert len(reached) == 1, reached
        return (*reached[0], request)

    return _get


# ── Serving ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_short_path_answers_the_public_operation_of_the_sites_own_application(served) -> None:
    kind, call, request = await served(
        _catalog(paths={"welcome": "greeting_page"}), "welcome", query=b"next=%2Freports%3Fday%3D1"
    )

    assert kind == "operation"
    assert (call["tenant"], call["project"], call["bundle_id"]) == ("tenant-a", "project-a", _APP)
    assert call["operation"] == "greeting_page"
    # Only the public route: it opens nothing that isn't public at its full address.
    assert call["route"] == "public"
    # The operation reads its query from the same request, unchanged.
    assert call["request"] is request
    assert request.query_params["next"] == "/reports?day=1"


@pytest.mark.asyncio
async def test_a_short_path_is_answered_before_the_site_asks_for_a_sign_in(served) -> None:
    """A sign-in page behind the site's own sign-in check would send the browser in a circle."""

    catalog = _catalog(paths={"welcome": "greeting_page"}, auth="platform_session")

    assert (await served(catalog, "welcome"))[0] == "operation"
    assert (await served(catalog, "anything-else"))[0] == "sign_in"


@pytest.mark.asyncio
async def test_a_short_path_works_under_the_sites_alias(served) -> None:
    kind, call, _ = await served(
        _catalog(paths={"welcome": "greeting_page"}), "welcome", site_alias="hello", host="runtime.example.com"
    )

    assert (kind, call["bundle_id"], call["operation"]) == ("operation", _APP, "greeting_page")


@pytest.mark.asyncio
async def test_a_short_path_belongs_to_its_own_site_only(served) -> None:
    catalog = _catalog(paths={"welcome": "greeting_page"}, default=True)

    kind, call, _ = await served(catalog, "welcome", host="docs.example.com")
    assert (kind, call["bundle_id"]) == ("file", _OTHER)
    kind, call, _ = await served(catalog, "welcome", host="unknown.example.com")
    assert (kind, call["bundle_id"]) == ("file", _OTHER)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["welcome/more", "Welcome", "welcome.html", "greeting_page", "public/greeting_page"])
async def test_only_the_exact_name_is_a_short_path(served, path) -> None:
    kind, call, _ = await served(_catalog(paths={"welcome": "greeting_page"}, auth="public"), path)

    assert (kind, call["path"]) == ("file", path)


@pytest.mark.asyncio
async def test_a_site_without_short_paths_serves_every_path_as_before(served) -> None:
    kind, call, _ = await served(_catalog(auth="public"), "welcome")

    assert (kind, call["path"]) == ("file", "welcome")


def test_the_routes_of_a_site_answer_a_short_path_over_http(monkeypatch) -> None:
    """Through the real routes: the query arrives, and only GET is answered."""

    async def _operation(**kwargs):
        return JSONResponse({"operation": kwargs["operation"], "next": kwargs["request"].query_params.get("next")})

    async def _current(_request):
        return _catalog(paths={"welcome": "greeting_page"})

    monkeypatch.setattr(integrations, "_call_bundle_op_limited", _operation)
    monkeypatch.setattr(integrations, "_application_site_catalog", _current)
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/integrations")
    client = TestClient(app, base_url=f"https://{_HOST}")

    for address in ("/api/integrations/site-root/welcome", "/api/integrations/sites/hello/welcome"):
        answer = client.get(address, params={"next": "/reports?day=1"})
        assert (answer.status_code, answer.json()) == (200, {"operation": "greeting_page", "next": "/reports?day=1"})
        assert client.post(address).status_code == 405


@pytest.mark.asyncio
async def test_a_further_name_answers_a_short_path(served) -> None:
    catalog = _catalog(paths={"welcome": "greeting_page"}, path_aliases=["hi"])

    for name in ("hi", "hello"):
        kind, call, _ = await served(catalog, "welcome", site_alias=name, host="runtime.example.com")
        assert (kind, call["bundle_id"], call["operation"]) == ("operation", _APP, "greeting_page")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["index.html", "", "site.js", "welcome/more", "Welcome", "greeting_page"])
async def test_a_further_name_answers_nothing_else_of_the_site(served, path) -> None:
    """Neither a file nor the sign-in: the site doesn't stand a second time under another name."""

    catalog = _catalog(paths={"welcome": "greeting_page"}, path_aliases=["hi"])

    with pytest.raises(HTTPException) as refused:
        await served(catalog, path, site_alias="hi")
    assert (refused.value.status_code, refused.value.detail) == (404, "Application site 'hi' not found")


def test_a_further_name_over_http(monkeypatch) -> None:
    """Through the real routes: the short path answers GET; the site's root and its discovery don't."""

    async def _operation(**kwargs):
        return JSONResponse({"operation": kwargs["operation"], "code": kwargs["request"].query_params.get("code")})

    async def _current(_request):
        return _catalog(paths={"welcome": "greeting_page"}, path_aliases=["hi"], discovery={"mcp_endpoint": "tools"})

    monkeypatch.setattr(integrations, "_call_bundle_op_limited", _operation)
    monkeypatch.setattr(integrations, "_application_site_catalog", _current)
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/integrations")
    client = TestClient(app, base_url=f"https://{_HOST}")

    answer = client.get("/api/integrations/sites/hi/welcome", params={"code": "a b&c"})
    assert (answer.status_code, answer.json()) == (200, {"operation": "greeting_page", "code": "a b&c"})
    assert client.post("/api/integrations/sites/hi/welcome").status_code == 405
    assert client.get("/api/integrations/sites/hi").status_code == 404
    assert client.get("/api/integrations/sites/hi/.well-known/application").status_code == 404
    assert client.get("/api/integrations/sites/hello/.well-known/application").status_code == 200


@pytest.mark.parametrize("address", ["/api/integrations/site-root/welcome", "/api/integrations/sites/hello/welcome", "/api/integrations/sites/hi/welcome"])
def test_a_short_path_is_limited_like_the_full_address(monkeypatch, address) -> None:
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    policy = GatewayPolicyResolver()
    full = f"/api/integrations/bundles/tenant-a/project-a/{_APP}/public/greeting_page"

    assert policy.resolve(_request(address)) == policy.resolve(_request(full))


# ── On for its short paths only ──────────────────────────────────────────────


def _paths_only(**site) -> ApplicationSiteCatalog:
    """One application's pages stay closed; the other one's site stands on its host and is the default."""
    return build_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        application_props={
            _APP: _props("hello", **{"enabled": "paths", "paths": {"welcome": "greeting_page"}, "path_aliases": ["hi"], **site}),
            _OTHER: _props("docs", hosts=["docs.example.com"], default=True),
        },
        application_specs=_SPECS,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["hello", "hi"])
@pytest.mark.parametrize("host", ["docs.example.com", "app.docs.example.com"])
async def test_a_site_on_for_its_short_paths_answers_them_on_every_host(served, name, host) -> None:
    kind, call, _ = await served(_paths_only(), "welcome", site_alias=name, host=host)

    assert (kind, call["bundle_id"], call["operation"], call["route"]) == ("operation", _APP, "greeting_page", "public")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["hello", "hi"])
@pytest.mark.parametrize("path", ["index.html", "", "site.js", "welcome/more", "Welcome", "greeting_page"])
async def test_a_site_on_for_its_short_paths_answers_nothing_else(served, name, path) -> None:
    with pytest.raises(HTTPException) as refused:
        await served(_paths_only(), path, site_alias=name)
    assert (refused.value.status_code, refused.value.detail) == (404, f"Application site '{name}' not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["docs.example.com", "app.docs.example.com"])
@pytest.mark.parametrize("path", ["index.html", "welcome"])
async def test_a_site_on_for_its_short_paths_leaves_every_hosts_root_alone(served, host, path) -> None:
    kind, call, _ = await served(_paths_only(), path, host=host)

    assert (kind, call["bundle_id"]) == ("file", _OTHER)


def test_a_site_on_for_its_short_paths_over_http(monkeypatch) -> None:
    async def _operation(**kwargs):
        return JSONResponse({"operation": kwargs["operation"], "query": dict(kwargs["request"].query_params)})

    async def _current(_request):
        return _paths_only()

    monkeypatch.setattr(integrations, "_call_bundle_op_limited", _operation)
    monkeypatch.setattr(integrations, "_application_site_catalog", _current)
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/integrations")
    client = TestClient(app, base_url="https://app.docs.example.com")

    for name in ("hello", "hi"):
        root = f"/api/integrations/sites/{name}"
        # What a provider sends back arrives whole.
        query = {"code": "4/0A b&c=+", "state": "eyJ.x_y-z==", "scope": "mail https://example.com/a"}
        answer = client.get(f"{root}/welcome", params=query)
        assert (answer.status_code, answer.json()) == (200, {"operation": "greeting_page", "query": query})
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert client.request(method, f"{root}/welcome").status_code == 405, method
        for closed in ("", "/", "/index.html", "/welcome/", "/welcome/more", "/.well-known/application"):
            assert client.get(root + closed, params=query).status_code == 404, closed


@pytest.mark.parametrize(
    "site",
    [
        {"paths": {}},
        {"paths": None},
        {"hosts": [_HOST]},
        {"default": True},
        {"discovery": {"mcp_endpoint": "tools"}},
    ],
)
def test_a_setting_that_a_site_on_for_its_short_paths_cannot_keep_is_refused(site) -> None:
    with pytest.raises(SiteRegistryError, match="short paths only"):
        _paths_only(**site)


def test_a_site_on_for_its_short_paths_survives_the_shared_catalog() -> None:
    catalog = _paths_only()
    again = ApplicationSiteCatalog.from_dict(catalog.to_dict())

    assert again == catalog
    assert again.resolve(alias="hello") is None
    # The same settings with the whole site on are another catalog, so a process can't take one for the other.
    assert catalog.revision != _paths_only(enabled=True).revision


@pytest.mark.parametrize("value", ["path", "paths-only", "", None, False, "off"])
def test_only_the_exact_word_switches_the_short_paths_on(value) -> None:
    assert [site.application_id for site in _paths_only(enabled=value).sites] == [_OTHER]


def test_a_site_that_is_on_says_nothing_about_short_paths_only() -> None:
    """Its catalog reads the same for processes of the earlier version."""
    assert all("paths_only" not in site for site in _catalog(paths={"welcome": "greeting_page"}).to_dict()["sites"])


# ── The setting ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("empty", [None, {}])
def test_a_site_without_short_paths_keeps_its_catalog_revision(empty) -> None:
    """Processes of the earlier version read the same catalog while a deployment is replaced."""

    catalog = _catalog(paths=empty)

    assert all("paths" not in site for site in catalog.to_dict()["sites"])
    assert catalog.revision == _catalog().revision


@pytest.mark.parametrize("empty", [None, []])
def test_a_site_without_further_names_keeps_its_catalog_revision(empty) -> None:
    paths = {"welcome": "greeting_page"}
    catalog = _catalog(paths=paths, path_aliases=empty)

    assert all("path_aliases" not in site for site in catalog.to_dict()["sites"])
    assert catalog.revision == _catalog(paths=paths).revision


def test_further_names_survive_the_shared_catalog() -> None:
    catalog = _catalog(paths={"welcome": "greeting_page"}, path_aliases=["Hi", "hey", "hi"])

    assert ApplicationSiteCatalog.from_dict(catalog.to_dict()) == catalog
    assert next(site for site in catalog.sites if site.application_id == _APP).path_aliases == ("hey", "hi")


@pytest.mark.parametrize("names", ["hi", {"hi": "welcome"}, 7, [""], ["_root"], ["a/b"], [".."], ["h i"], ["hi\n/x"], [None], [7]])
def test_an_unusable_further_name_is_refused(names) -> None:
    with pytest.raises(SiteRegistryError, match="path_aliases"):
        _catalog(paths={"welcome": "greeting_page"}, path_aliases=names)


@pytest.mark.parametrize("first,second", [(_APP, _OTHER), (_OTHER, _APP)])
@pytest.mark.parametrize("taken", ["own", "further"])
def test_two_sites_never_share_a_name_whatever_their_order(first, second, taken) -> None:
    other = {"alias": "two"} if taken == "own" else {"alias": "other", "path_aliases": ["two"]}
    with pytest.raises(SiteRegistryError, match="already a name of the site"):
        build_application_site_catalog(
            tenant="tenant-a",
            project="project-a",
            application_props={first: _props("one", path_aliases=["two"]), second: _props(**other)},
        )


def test_a_further_name_that_is_the_sites_own_name_is_refused() -> None:
    with pytest.raises(SiteRegistryError, match="already a name of the site"):
        _catalog(paths={"welcome": "greeting_page"}, path_aliases=["hello"])


def test_short_paths_survive_the_shared_catalog() -> None:
    catalog = _catalog(paths={"welcome": "greeting_page"})

    assert ApplicationSiteCatalog.from_dict(catalog.to_dict()) == catalog
    assert catalog.revision != _catalog().revision


@pytest.mark.parametrize(
    "paths",
    [
        ["welcome"],
        {"": "greeting_page"},
        {"/": "greeting_page"},
        {"a/b": "greeting_page"},
        {"..": "greeting_page"},
        {".hidden": "greeting_page"},
        {"wel come": "greeting_page"},
        {"wel%63ome": "greeting_page"},
        {"welcome?x=1": "greeting_page"},
        {"welcome\n": "greeting_page"},
        {"index.html": "greeting_page"},
        {"welcome": ""},
        {"welcome": "mcp/tools"},
        {"welcome": "../operations/secret"},
    ],
)
def test_an_unusable_short_path_is_refused(paths) -> None:
    with pytest.raises(SiteRegistryError):
        _catalog(paths=paths)


def _platform_segments() -> set[str]:
    """The first segment of every address the web server keeps for the platform, read from its own rules."""

    root = next(parent for parent in Path(__file__).resolve().parents if (parent / "deployment" / "docker").is_dir())
    conf = root / "deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_ecs.conf"
    found = re.findall(r"^\s*location\s+(?:=\s+|\^~\s+)?/([^/\s{]+)", conf.read_text(encoding="utf-8"), re.M)
    return set(found)


def test_the_web_servers_rules_are_read() -> None:
    assert {"api", "sse", "auth", "sites", ".well-known", "health", "profile", "admin"} <= _platform_segments()


@pytest.mark.parametrize("segment", sorted(_platform_segments()))
def test_a_short_path_never_takes_an_address_of_the_platform(segment) -> None:
    with pytest.raises(SiteRegistryError):
        _catalog(paths={segment: "greeting_page"})


@pytest.mark.parametrize("name", ["monitoring-page", "monitoringx"])
def test_a_short_path_never_begins_like_an_open_ended_address_of_the_platform(name) -> None:
    """``location /monitoring`` takes everything that begins so, not only ``/monitoring``."""
    with pytest.raises(SiteRegistryError):
        _catalog(paths={name: "greeting_page"})


def test_every_open_ended_address_of_the_platform_is_known() -> None:
    """A new ``location /name`` without a closing slash must be added to the refused beginnings."""

    root = next(parent for parent in Path(__file__).resolve().parents if (parent / "deployment" / "docker").is_dir())
    found: set[str] = set()
    for conf in (root / "deployment").rglob("nginx_proxy*.conf"):
        found |= set(re.findall(r"^\s*location\s+(?:\^~\s+)?/([a-z0-9_-]+)\s*\{", conf.read_text(encoding="utf-8"), re.M))
    assert found == {"monitoring"}


@pytest.mark.parametrize(("route_prefix", "name"), [(None, "platform"), ("", "platform"), ("/platform", "platform")])
def test_a_short_path_never_takes_the_default_mount(route_prefix, name) -> None:
    with pytest.raises(SiteRegistryError):
        build_application_site_catalog(
            tenant="tenant-a",
            project="project-a",
            application_props={_APP: _props("hello", hosts=[_HOST], paths={name: "greeting_page"})},
            application_specs=_SPECS,
            route_prefix=route_prefix,
        )


def test_a_short_path_never_takes_the_control_planes_mount() -> None:
    with pytest.raises(SiteRegistryError):
        build_application_site_catalog(
            tenant="tenant-a",
            project="project-a",
            application_props={_APP: _props("hello", hosts=[_HOST], paths={"console": "greeting_page"})},
            application_specs=_SPECS,
            route_prefix="/console/ui",
        )
