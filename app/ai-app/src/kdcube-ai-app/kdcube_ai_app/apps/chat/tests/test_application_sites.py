from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.proc.rest.integrations.application_site_readiness import (
    application_site_wait_response,
)
from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
    ApplicationSite,
    ApplicationSiteTarget,
    SITE_AUTH_PLATFORM_SESSION,
    SiteHostRefused,
    compile_application_site_catalog,
    request_site_host,
)
from kdcube_ai_app.apps.middleware.gateway import STATE_SESSION
from kdcube_ai_app.auth.http_refusals import SignInRequired
from kdcube_ai_app.auth.sessions import RequestContext, UserSession, UserType
from kdcube_ai_app.infra.plugin.app_readiness import (
    ApplicationLifecycleState,
    ApplicationNotReadyError,
    ApplicationReadinessMode,
    ApplicationReadinessSnapshot,
)


_SITE_TARGET = ApplicationSiteTarget(
    path="/applications/website@1",
    module=None,
    singleton=False,
)


def _request(
    *,
    host: str = "runtime.example.com",
    path: str = "/",
    query_string: bytes = b"",
    headers: tuple[tuple[bytes, bytes], ...] = (),
) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            # As a server hands it over: `path` decoded, `raw_path` as sent.
            "path": unquote(path),
            "raw_path": path.encode("ascii"),
            "query_string": query_string,
            "headers": [(b"host", host.encode("utf-8")), *headers],
            "scheme": "https",
            "server": (host, 443),
            "client": ("127.0.0.1", 12345),
            "http_version": "1.1",
        }
    )


def _user_session() -> UserSession:
    return UserSession(
        session_id="session-1",
        user_type=UserType.REGISTERED,
        user_id="user-1",
        roles=[],
        permissions=[],
    )


def _readiness_snapshot(
    state: ApplicationLifecycleState,
) -> ApplicationReadinessSnapshot:
    return ApplicationReadinessSnapshot(
        tenant="tenant-a",
        project="project-a",
        application_id="website@1",
        readiness=ApplicationReadinessMode.INDEPENDENT,
        state=state,
        desired_generation="generation-2",
        ready_generation="generation-1",
        attempt=2,
        error_code=None,
        error_message=None,
        retry_at=None,
        started_at="2026-09-13T03:00:00Z",
        finished_at=None,
        updated_at="2026-09-13T03:00:01Z",
    )


@pytest.mark.asyncio
async def test_site_alias_delegates_to_standard_static_serving(monkeypatch) -> None:
    sites = [ApplicationSite("website@1", "docs", False, ("docs.example.com",), _SITE_TARGET)]
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=sites,
    )
    captured = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations._serve_application_site(
        request=_request(),
        site_alias="docs",
        path="guide/getting-started",
    )

    assert response.status_code == 200
    assert captured["tenant"] == "tenant-a"
    assert captured["project"] == "project-a"
    assert captured["bundle_id"] == "website@1"
    assert captured["path"] == "guide/getting-started"
    assert captured["base_href"] == "/sites/docs/"
    assert captured["html_context"]["application_id"] == "website@1"
    assert captured["html_context"]["catalog_revision"] == catalog.revision
    # The page routes on the part after the site root, handed to it here so an
    # application's address (/sites/<alias>/<its-own-path>) opens the page on
    # that path without the page parsing its own location.
    assert captured["html_context"]["public_base"] == "/sites/docs/"
    assert captured["html_context"]["site_path"] == "guide/getting-started"
    assert captured["resolved_spec"].id == "website@1"
    assert captured["resolved_spec"].path == _SITE_TARGET.path


@pytest.mark.asyncio
async def test_site_root_and_index_hand_the_page_an_empty_site_path(monkeypatch) -> None:
    sites = [ApplicationSite("website@1", "docs", False, ("docs.example.com",), _SITE_TARGET)]
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=sites,
    )
    seen: list[str] = []

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        seen.append(kwargs["html_context"]["site_path"])
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    await integrations.application_site_root("docs", _request(path="/sites/docs"))
    await integrations.application_site_path("docs", "index.html", _request(path="/sites/docs/index.html"))
    await integrations.application_site_path("docs", "sample-site/", _request(path="/sites/docs/sample-site/"))

    assert seen == ["", "", "sample-site"]
    assert integrations._application_site_path("/a/b/") == "a/b"


@pytest.mark.asyncio
async def test_platform_session_site_redirects_signed_out_browser_before_serving(
    monkeypatch,
) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite(
                "board@1",
                "problem-board",
                False,
                (),
                _SITE_TARGET,
                SITE_AUTH_PLATFORM_SESSION,
            )
        ],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(
        integrations,
        "serve_static_asset",
        lambda **_kwargs: pytest.fail("signed-out site shell was served"),
    )
    response = await integrations.application_site_path(
        site_alias="problem-board",
        path="inbox",
        # The proxy rewrites /sites/ to proc's /api/integrations mount.
        request=_request(
            path="/api/integrations/sites/problem-board/inbox",
            query_string=b"worker=codex-ui&message=mail-9",
            headers=(
                (b"accept", b"text/html,application/xhtml+xml"),
                (b"sec-fetch-dest", b"document"),
                (b"sec-fetch-mode", b"navigate"),
            ),
        ),
    )

    assert response.status_code == 302
    assert response.headers["location"].endswith(
        "?next=%2Fsites%2Fproblem-board%2Finbox%3Fworker%3Dcodex-ui%26message%3Dmail-9"
    )
    assert response.headers["cache-control"] == "no-store"


def _protected_site_catalog(*, alias: str = "problem-board", default: bool = False, hosts: tuple[str, ...] = ()):
    return compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite(
                "board@1",
                alias,
                default,
                hosts,
                _SITE_TARGET,
                SITE_AUTH_PLATFORM_SESSION,
            )
        ],
    )


_DOCUMENT_HEADERS = (
    (b"accept", b"text/html,application/xhtml+xml"),
    (b"sec-fetch-dest", b"document"),
    (b"sec-fetch-mode", b"navigate"),
)


def _serve_protected(monkeypatch, catalog) -> None:
    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(
        integrations,
        "serve_static_asset",
        lambda **_kwargs: pytest.fail("signed-out site shell was served"),
    )


@pytest.mark.asyncio
async def test_platform_session_default_site_returns_to_the_public_root_path(monkeypatch) -> None:
    _serve_protected(monkeypatch, _protected_site_catalog(default=True, hosts=("board.example.test",)))

    response = await integrations.application_site_landing_path(
        path="sample-site/",
        request=_request(
            host="board.example.test",
            path="/api/integrations/site-root/sample-site/",
            query_string=b"view=inbox",
            headers=_DOCUMENT_HEADERS,
        ),
    )

    assert response.status_code == 302
    assert response.headers["location"].endswith("?next=%2Fsample-site%2F%3Fview%3Dinbox")


@pytest.mark.asyncio
async def test_platform_session_site_return_path_keeps_an_encoded_sub_path(monkeypatch) -> None:
    _serve_protected(monkeypatch, _protected_site_catalog())

    # The router hands the handler the decoded sub-path; the return path encodes
    # it again, and `next` encodes that once more as a query value.
    response = await integrations.application_site_path(
        site_alias="problem-board",
        path="my project/",
        request=_request(
            path="/api/integrations/sites/problem-board/my%20project/",
            query_string=b"q=a%26b",
            headers=_DOCUMENT_HEADERS,
        ),
    )

    assert response.status_code == 302
    assert response.headers["location"].endswith(
        "?next=%2Fsites%2Fproblem-board%2Fmy%2520project%2F%3Fq%3Da%2526b"
    )


def _callback_target(location: str) -> str:
    """The address the sign-in callback returns to, after its own guard."""
    from connection_hub.server_side_login.next_url import safe_next_target

    return safe_next_target(parse_qs(urlsplit(location).query)["next"][0])


@pytest.mark.parametrize(
    ("site_alias", "default", "handler_path", "proc_path", "expected"),
    [
        (
            "problem-board",
            False,
            "report?draft/#x%y",
            "/api/integrations/sites/problem-board/report%3Fdraft/%23x%25y",
            "/sites/problem-board/report%3Fdraft/%23x%25y?q=1",
        ),
        (
            "",
            True,
            "report?draft/#x%y",
            "/api/integrations/site-root/report%3Fdraft/%23x%25y",
            "/report%3Fdraft/%23x%25y?q=1",
        ),
        (
            "problem-board",
            False,
            "a#b/",
            "/api/integrations/sites/problem-board/a%23b/",
            "/sites/problem-board/a%23b/?q=1",
        ),
        (
            "",
            True,
            "x?y/",
            "/api/integrations/site-root/x%3Fy/",
            "/x%3Fy/?q=1",
        ),
        (
            "problem-board",
            False,
            "caf\u00e9 board/",
            "/api/integrations/sites/problem-board/caf%C3%A9%20board/",
            "/sites/problem-board/caf%C3%A9%20board/?q=1",
        ),
    ],
)
@pytest.mark.asyncio
async def test_platform_session_site_return_path_keeps_reserved_characters_in_the_path(
    monkeypatch, site_alias, default, handler_path, proc_path, expected
) -> None:
    _serve_protected(monkeypatch, _protected_site_catalog(default=default, hosts=("board.example.test",)))
    request = _request(host="board.example.test", path=proc_path, query_string=b"q=1", headers=_DOCUMENT_HEADERS)

    if site_alias:
        response = await integrations.application_site_path(site_alias=site_alias, path=handler_path, request=request)
    else:
        response = await integrations.application_site_landing_path(path=handler_path, request=request)

    assert response.status_code == 302
    target = _callback_target(response.headers["location"])
    assert target == expected
    # The literal ?, # and % stay in the path; only the original query follows.
    assert urlsplit(target).path == expected.split("?", 1)[0]


@pytest.mark.asyncio
async def test_platform_session_site_signed_out_page_links_to_the_public_path(monkeypatch) -> None:
    _serve_protected(monkeypatch, _protected_site_catalog())

    response = await integrations.application_site_root(
        site_alias="problem-board",
        request=_request(
            path="/api/integrations/sites/problem-board",
            query_string=b"signed_out=1",
            headers=_DOCUMENT_HEADERS,
        ),
    )

    assert response.status_code == 200
    body = response.body.decode("utf-8")
    assert "You are signed out." in body
    assert "next=%2Fsites%2Fproblem-board%2F\"" in body
    assert "signed_out" not in body.split("kdcube-sign-in", 1)[1].split("</a>", 1)[0]


@pytest.mark.asyncio
async def test_platform_session_framed_site_prompt_links_to_the_public_path(monkeypatch) -> None:
    _serve_protected(monkeypatch, _protected_site_catalog())

    response = await integrations.application_site_path(
        site_alias="problem-board",
        path="sample-site",
        request=_request(
            path="/api/integrations/sites/problem-board/sample-site",
            headers=(
                (b"accept", b"text/html"),
                (b"sec-fetch-dest", b"iframe"),
                (b"sec-fetch-mode", b"navigate"),
            ),
        ),
    )

    assert response.status_code == 200
    assert "Sign in to continue." in response.body.decode("utf-8")
    assert "next=%2Fsites%2Fproblem-board%2Fsample-site\"" in response.body.decode("utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("verification_unavailable", [False, True])
async def test_platform_session_site_rejects_signed_out_non_document_request(
    monkeypatch, verification_unavailable,
) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite(
                "board@1",
                "problem-board",
                False,
                (),
                _SITE_TARGET,
                SITE_AUTH_PLATFORM_SESSION,
            )
        ],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(
        integrations,
        "serve_static_asset",
        lambda **_kwargs: pytest.fail("signed-out site asset was served"),
    )

    request = _request(
        path="/sites/problem-board/assets/app.js",
        headers=(
            (b"accept", b"*/*"),
            (b"sec-fetch-dest", b"script"),
            (b"sec-fetch-mode", b"no-cors"),
        ),
    )
    context = RequestContext("192.0.2.10", "test agent", sign_in_check_unavailable=verification_unavailable)
    setattr(request.state, STATE_SESSION, UserSession("anonymous", UserType.ANONYMOUS, request_context=context))
    with pytest.raises(HTTPException) as exc_info:
        await integrations.application_site_path(site_alias="problem-board", path="assets/app.js", request=request)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "User is required."
    assert isinstance(exc_info.value, SignInRequired) is not verification_unavailable


@pytest.mark.asyncio
async def test_platform_session_site_serves_for_authenticated_user(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite(
                "board@1",
                "problem-board",
                False,
                (),
                _SITE_TARGET,
                SITE_AUTH_PLATFORM_SESSION,
            )
        ],
    )
    captured = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    request = _request(
        path="/sites/problem-board/",
        headers=((b"accept", b"text/html"),),
    )
    request.state.user_session = _user_session()
    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations.application_site_root(
        site_alias="problem-board",
        request=request,
    )

    assert response.status_code == 200
    assert captured["session"] is request.state.user_session


@pytest.mark.asyncio
async def test_site_route_translates_readiness_json_into_browser_wait_page(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("website@1", "docs", False, (), _SITE_TARGET)],
    )

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**_kwargs):
        raise ApplicationNotReadyError(
            _readiness_snapshot(ApplicationLifecycleState.PREPARING)
        )

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations.application_site_path(
        site_alias="docs",
        path="projects/alpha",
        request=_request(
            path="/sites/docs/projects/alpha",
            query_string=b"conversation=conv-7&message=mail-9",
        ),
    )
    body = response.body.decode("utf-8")

    assert response.status_code == 503
    assert response.media_type == "text/html"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == "2"
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert "This site is getting ready" in body
    assert '"autoRetry":true' in body
    assert '"maxAttempts":8' in body
    assert "window.location.reload()" in body
    assert "window.fetch(window.location.href" in body
    # Not ``location.replace``: with a "#section" in the address it only jumps inside the waiting page.
    assert "window.location.replace" not in body
    assert "window.location.href" in body
    assert "application_not_ready" not in body


@pytest.mark.parametrize(
    ("state", "expected_title", "auto_retry"),
    [
        (ApplicationLifecycleState.RETRYING, "This site is recovering", True),
        (ApplicationLifecycleState.FAILED, "This site needs attention", False),
        (ApplicationLifecycleState.DEPROVISIONING, "This site needs attention", False),
    ],
)
def test_site_wait_page_only_auto_retries_transient_states(
    state: ApplicationLifecycleState,
    expected_title: str,
    auto_retry: bool,
) -> None:
    response = application_site_wait_response(
        snapshot=_readiness_snapshot(state)
    )
    body = response.body.decode("utf-8")

    assert expected_title in body
    assert f'"autoRetry":{str(auto_retry).lower()}' in body
    assert response.headers["x-kdcube-site-retryable"] == str(auto_retry).lower()
    assert response.headers["x-kdcube-application-state"] == state.value
    assert "Automatic checks are paused because preparation is taking longer" in body


def _host_bound_catalog():
    return compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite("website@1", "docs", False, ("docs.example.com",), _SITE_TARGET),
            ApplicationSite("website@2", "www", True, (), _SITE_TARGET),
        ],
    )


def _serve_root(monkeypatch, request: Request) -> dict:
    catalog = _host_bound_catalog()
    captured: dict = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)
    return captured


@pytest.mark.asyncio
async def test_root_selects_site_by_host(monkeypatch) -> None:
    request = _request(host="docs.example.com")
    captured = _serve_root(monkeypatch, request)

    await integrations._serve_application_site(request=request, site_alias="")

    assert captured["bundle_id"] == "website@1"
    assert captured["base_href"] == "/"


@pytest.mark.asyncio
async def test_a_forwarded_host_equal_to_host_is_accepted(monkeypatch) -> None:
    # What the proxies send on / and /sites/: both headers carry the viewer's host,
    # one of them possibly with its port.
    request = _request(host="Docs.Example.com:8443", headers=((b"x-forwarded-host", b"docs.example.com"),))
    captured = _serve_root(monkeypatch, request)

    await integrations._serve_application_site(request=request, site_alias="")

    assert captured["bundle_id"] == "website@1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    ["www.example.com", "proxy.internal"],
    ids=["a-public-host", "a-proxy-rewritten-host"],
)
async def test_a_client_sent_forwarded_host_does_not_choose_the_site(monkeypatch, host) -> None:
    # On /api/integrations/ paths the proxies pass the client's own X-Forwarded-Host
    # through. It must not re-bind the request to the header's host-bound site.
    request = _request(host=host, headers=((b"x-forwarded-host", b"docs.example.com"),))
    captured = _serve_root(monkeypatch, request)

    with pytest.raises(HTTPException) as exc:
        await integrations._serve_application_site(request=request, site_alias="")

    assert exc.value.status_code == 400
    assert exc.value.detail == "X-Forwarded-Host does not match Host"
    assert captured == {}


@pytest.mark.asyncio
async def test_an_alias_request_does_not_depend_on_the_host(monkeypatch) -> None:
    request = _request(host="www.example.com", headers=((b"x-forwarded-host", b"docs.example.com"),))
    captured = _serve_root(monkeypatch, request)

    await integrations._serve_application_site(request=request, site_alias="docs")

    assert captured["bundle_id"] == "website@1"
    assert captured["base_href"] == "/sites/docs/"


@pytest.mark.asyncio
async def test_an_ambiguous_host_is_refused(monkeypatch) -> None:
    request = _request(host="www.example.com", headers=((b"host", b"docs.example.com"),))
    captured = _serve_root(monkeypatch, request)

    with pytest.raises(HTTPException) as exc:
        await integrations._serve_application_site(request=request, site_alias="")

    assert exc.value.status_code == 400
    assert captured == {}


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([(b"host", b"docs.example.com")], "docs.example.com"),
        ([], ""),
        ([(b"host", b"docs.example.com:443"), (b"x-forwarded-host", b"DOCS.example.com.")], "docs.example.com:443"),
    ],
)
def test_request_site_host_reads_host(headers, expected) -> None:
    assert request_site_host(headers) == expected


@pytest.mark.parametrize(
    "headers",
    [
        [(b"host", b"www.example.com"), (b"x-forwarded-host", b"docs.example.com")],
        [(b"x-forwarded-host", b"docs.example.com")],
        [(b"host", b"docs.example.com"), (b"x-forwarded-host", b"docs.example.com, www.example.com")],
        [(b"host", b"docs.example.com"), (b"x-forwarded-host", b"docs.example.com"), (b"x-forwarded-host", b"www.example.com")],
        [(b"host", b"docs.example.com"), (b"host", b"www.example.com")],
    ],
    ids=["differs", "no-host", "a-list", "a-second-header", "two-hosts"],
)
def test_request_site_host_refuses(headers) -> None:
    with pytest.raises(SiteHostRefused):
        request_site_host(headers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_prefix", "expected_location"),
    [
        ("/platform", "/platform/chat"),
        ("/control/ui", "/control/ui/chat"),
    ],
)
async def test_root_without_site_redirects_to_configured_platform(
    monkeypatch,
    route_prefix: str,
    expected_location: str,
) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(plain=lambda key: route_prefix if key == "proxy.route_prefix" else None),
    )

    response = await integrations.application_site_landing(request=_request())

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 307
    assert response.headers["location"] == expected_location


@pytest.mark.asyncio
async def test_clean_path_without_site_returns_controlled_404(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)

    with pytest.raises(HTTPException) as exc_info:
        await integrations.application_site_landing_path(
            path="docs/page",
            request=_request(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Application site path not found"


@pytest.mark.asyncio
@pytest.mark.parametrize("route_prefix", [None, ""])
async def test_root_without_site_uses_platform_fallback_when_prefix_is_missing(
    monkeypatch,
    route_prefix,
) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(
        integrations,
        "get_settings",
        lambda: SimpleNamespace(plain=lambda key: route_prefix if key == "proxy.route_prefix" else None),
    )

    response = await integrations.application_site_landing(request=_request())

    assert isinstance(response, RedirectResponse)
    assert response.status_code == 307
    assert response.headers["location"] == "/platform/chat"


@pytest.mark.asyncio
async def test_default_site_serves_root_when_no_host_match(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("site@1", "default", True, (), _SITE_TARGET)],
    )
    captured = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations.application_site_landing(request=_request(host="unknown.example.test"))

    assert response.status_code == 200
    assert captured["bundle_id"] == "site@1"
    assert captured["path"] == "index.html"
    assert captured["base_href"] == "/"


@pytest.mark.asyncio
async def test_wildcard_host_selects_site_for_nested_asset(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[
            ApplicationSite(
                "site@1",
                "site",
                False,
                ("*.example.test",),
                _SITE_TARGET,
            )
        ],
    )
    captured = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations.application_site_landing_path(
        path="assets/site.css",
        request=_request(host="docs.example.test"),
    )

    assert response.status_code == 200
    assert captured["bundle_id"] == "site@1"
    assert captured["path"] == "assets/site.css"
    assert captured["base_href"] == "/"


@pytest.mark.asyncio
async def test_unknown_alias_returns_controlled_404(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("site@1", "known", False, (), _SITE_TARGET)],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)

    with pytest.raises(HTTPException) as exc_info:
        await integrations.application_site_root(site_alias="missing", request=_request())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Application site 'missing' not found"


@pytest.mark.asyncio
async def test_missing_site_owner_returns_structured_503(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("site@1", "site", True, ())],
    )

    async def _catalog(_request):
        return catalog

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)

    with pytest.raises(HTTPException) as exc_info:
        await integrations.application_site_landing(request=_request())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Application site owner 'site@1' is unavailable"


@pytest.mark.asyncio
async def test_hot_catalog_lookup_does_not_access_request_redis(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("website@1", "docs", True, ())],
    )
    monkeypatch.setattr(
        integrations.application_site_catalog_runtime,
        "snapshot",
        lambda: catalog,
    )
    monkeypatch.setattr(
        integrations,
        "_get_app_redis",
        lambda _request: pytest.fail("site request attempted to read Redis"),
    )

    restored = await integrations._application_site_catalog(_request())

    assert restored is catalog


@pytest.mark.asyncio
async def test_host_root_path_forwards_requested_file(monkeypatch) -> None:
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("website@1", "docs", False, ("docs.example.com",), _SITE_TARGET)],
    )
    captured = {}

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    response = await integrations.application_site_landing_path(
        path="guide/index.html",
        request=_request(host="docs.example.com"),
    )

    assert response.status_code == 200
    assert captured["path"] == "guide/index.html"
    assert captured["base_href"] == "/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_mode", "expected_scope"),
    [(SITE_AUTH_PLATFORM_SESSION, "private"), ("public", "public")],
)
async def test_site_files_are_cached_privately_when_the_site_needs_a_sign_in(
    monkeypatch, auth_mode, expected_scope,
) -> None:
    # A sign-in-only site's files must never be marked for shared caches: a CDN
    # or proxy that stored one would serve it to a caller who never signed in.
    catalog = compile_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        sites=[ApplicationSite("board@1", "problem-board", False, (), _SITE_TARGET, auth_mode)],
    )
    seen: list[str] = []

    async def _catalog(_request):
        return catalog

    async def _serve_static_asset(**kwargs):
        seen.append(kwargs["cache_scope"])
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(integrations, "_application_site_catalog", _catalog)
    monkeypatch.setattr(integrations, "enforce_platform_session_user", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(integrations, "serve_static_asset", _serve_static_asset)

    await integrations.application_site_path(
        "problem-board", "assets/app.js", _request(path="/sites/problem-board/assets/app.js"),
    )

    assert seen == [expected_scope]
