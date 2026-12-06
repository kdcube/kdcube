"""The public discovery route of an application site: /sites/{alias}/.well-known/application."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
    ApplicationSite,
    SiteRegistryError,
    ApplicationSiteTarget,
    SITE_AUTH_PLATFORM_SESSION,
    compile_application_site_catalog,
)
from kdcube_ai_app.apps.chat.sdk.solutions.sites.registry import application_site_from_props


_TARGET = ApplicationSiteTarget(path="/applications/board@1", module=None, singleton=False)


def _site(alias: str, *, discovery: str = "problem_board", target=_TARGET, auth_mode: str = SITE_AUTH_PLATFORM_SESSION):
    return ApplicationSite(
        application_id=f"{alias}@1-0",
        alias=alias,
        default=False,
        hosts=(),
        target=target,
        auth_mode=auth_mode,
        discovery_mcp_endpoint=discovery,
    )


def _catalog():
    return compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            _site("project-board"),
            _site("public-site", auth_mode="public"),
            _site("not-opted-in", discovery=""),
            _site("no-target", target=None),
        ],
    )


@pytest.fixture
def catalog(monkeypatch):
    value = _catalog()

    async def _resolve(_request):
        return value

    monkeypatch.setattr(integrations, "_application_site_catalog", _resolve)
    # The route answers before any sign-in: neither the site's sign-in check
    # nor a session reader may run.
    monkeypatch.setattr(
        integrations,
        "enforce_platform_session_user",
        lambda *_a, **_k: pytest.fail("discovery ran the site's sign-in check"),
    )
    monkeypatch.setattr(
        integrations,
        "_build_public_api_request_session",
        lambda *_a, **_k: pytest.fail("discovery read a session"),
    )
    return value


@pytest.fixture
def client(catalog):
    app = FastAPI()
    # The proxy rewrites /sites/... to /api/integrations/sites/...
    app.include_router(integrations.router, prefix="/api/integrations")
    return TestClient(app)


def _url(alias: str) -> str:
    return f"/api/integrations/sites/{alias}/.well-known/application"


def test_an_opted_in_site_answers_exactly_the_six_routing_fields(client) -> None:
    """The site declares ui.main_view.site.discovery.mcp_endpoint: problem_board."""
    response = client.get(_url("project-board"), follow_redirects=False)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {
        "schema_version": 1,
        "tenant": "tenant-a",
        "project": "project-a",
        "application_id": "project-board@1-0",
        "site_alias": "project-board",
        "mcp_endpoint_path": "/api/integrations/bundles/tenant-a/project-a/project-board@1-0/public/mcp/problem_board",
    }


def test_the_endpoint_path_is_a_single_slash_path_on_the_same_origin(client) -> None:
    """What the client accepts: one leading '/', no '//', no '\\', no scheme or host."""
    from urllib.parse import urlsplit

    path = client.get(_url("project-board")).json()["mcp_endpoint_path"]

    assert path.startswith("/") and "//" not in path and "\\" not in path
    parts = urlsplit(path)
    assert parts.scheme == "" and parts.netloc == ""


def test_a_platform_session_site_answers_without_signing_in(client) -> None:
    """The board's site requires sign-in for its pages; its coordinates do not."""
    response = client.get(_url("project-board"), follow_redirects=False)

    assert response.status_code == 200


def test_a_public_site_that_opts_in_answers_too(client) -> None:
    assert client.get(_url("public-site")).json()["site_alias"] == "public-site"


@pytest.mark.parametrize("alias", ["project-board", "unknown-site", "not-opted-in", "no-target"])
def test_answers_are_never_cached_never_redirect_set_no_cookie_and_carry_no_cors(client, alias) -> None:
    response = client.get(_url(alias), follow_redirects=False)

    assert response.status_code in (200, 404)
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    assert not any(name.lower().startswith("access-control-") for name in response.headers)


def test_unknown_not_opted_in_and_targetless_sites_get_one_identical_404(client) -> None:
    answers = [client.get(_url(alias), follow_redirects=False) for alias in ("unknown-site", "not-opted-in", "no-target")]

    assert {answer.status_code for answer in answers} == {404}
    assert {answer.content for answer in answers} == {b'{"detail":"Not found"}'}
    assert len({tuple(sorted(answer.headers.items())) for answer in answers}) == 1


def test_a_disabled_site_is_not_in_the_catalog_so_it_answers_the_same_404(client) -> None:
    props = {"ui": {"main_view": {"site": {"enabled": False, "alias": "project-board", "discovery": {"mcp_endpoint": "problem_board"}}}}}
    assert application_site_from_props(application_id="board@1-0", props=props) is None
    disabled_bundle = {"enabled": {"bundle": False}, **props}
    assert application_site_from_props(application_id="board@1-0", props=disabled_bundle) is None

    assert client.get(_url("disabled-site")).content == client.get(_url("unknown-site")).content


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD"])
def test_only_get_is_answered(client, method) -> None:
    response = client.request(method, _url("project-board"), follow_redirects=False)

    assert response.status_code == 405


def test_cookies_and_credentials_on_the_request_change_nothing(client) -> None:
    plain = client.get(_url("project-board"))
    with_credentials = client.get(
        _url("project-board"),
        headers={"Authorization": "Bearer not-a-token", "Cookie": "kdcube_session=not-a-session"},
    )

    assert with_credentials.status_code == 200
    assert with_credentials.content == plain.content
    assert "set-cookie" not in with_credentials.headers


class _NoCredentialsRequest(Request):
    """A request whose cookies and headers must not be read."""

    @property
    def cookies(self):  # type: ignore[override]
        raise AssertionError("discovery read a cookie")

    @property
    def headers(self):  # type: ignore[override]
        raise AssertionError("discovery read a request header")


@pytest.mark.asyncio
async def test_the_route_reads_no_cookie_token_or_header(catalog) -> None:
    request = _NoCredentialsRequest({"type": "http", "method": "GET", "path": "/", "headers": []})

    response = await integrations.application_site_discovery("project-board", request)

    assert response.status_code == 200
    assert json.loads(response.body)["site_alias"] == "project-board"


def test_the_site_route_still_serves_other_sub_paths(client, monkeypatch) -> None:
    """The discovery path is matched first; any other sub-path is still the site's."""
    calls = []

    async def _serve(**kwargs):
        calls.append(kwargs)
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("site")

    monkeypatch.setattr(integrations, "_serve_application_site", _serve)

    assert client.get("/api/integrations/sites/project-board/.well-known/other").text == "site"
    assert calls and calls[0]["path"] == ".well-known/other"


def test_the_endpoint_is_read_from_the_site_declaration() -> None:
    props = {"ui": {"main_view": {"site": {"enabled": True, "alias": "project-board",
                                           "discovery": {"mcp_endpoint": "problem_board"}}}}}

    assert application_site_from_props(application_id="board@1-0", props=props).discovery_mcp_endpoint == "problem_board"
    props["ui"]["main_view"]["site"]["discovery"] = {}
    assert application_site_from_props(application_id="board@1-0", props=props).discovery_mcp_endpoint == ""
    del props["ui"]["main_view"]["site"]["discovery"]
    assert application_site_from_props(application_id="board@1-0", props=props).discovery_mcp_endpoint == ""


@pytest.mark.parametrize("value", [True, "problem_board", {"mcp_endpoint": "a/b"}, {"mcp_endpoint": "../x"},
                                   {"mcp_endpoint": "https://other.example"}, {"mcp_endpoint": "a b"}])
def test_a_malformed_discovery_declaration_is_refused(value) -> None:
    props = {"ui": {"main_view": {"site": {"enabled": True, "alias": "project-board", "discovery": value}}}}

    with pytest.raises(SiteRegistryError):
        application_site_from_props(application_id="board@1-0", props=props)


def test_a_site_without_discovery_keeps_its_stored_form_and_revision() -> None:
    """Catalogs written before the flag existed keep their revision."""
    without = _site("project-board", discovery="")
    with_flag = _site("project-board", discovery="problem_board")

    assert "discovery" not in without.to_dict()
    assert with_flag.to_dict()["discovery"] == {"mcp_endpoint": "problem_board"}
    assert ApplicationSite.from_dict(with_flag.to_dict()).discovery_mcp_endpoint == "problem_board"
    assert ApplicationSite.from_dict(without.to_dict()).discovery_mcp_endpoint == ""
    before = compile_application_site_catalog(tenant="t", project="p", sites=[without]).revision
    legacy = compile_application_site_catalog(
        tenant="t", project="p", sites=[ApplicationSite.from_dict({k: v for k, v in without.to_dict().items()})]
    ).revision
    assert before == legacy
