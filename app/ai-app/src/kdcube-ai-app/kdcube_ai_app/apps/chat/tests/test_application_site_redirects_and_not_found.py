"""Two answers a site of separate pages needs, besides its pages.

- ``ui.main_view.site.redirect_hosts``: further hosts whose every request is sent, with 301, to the
  first of ``hosts``, path and query kept.
- A ``404.html`` among the site's files: an address that names no file answers that page with 404,
  instead of the site's index with 200.

A site with neither is served as before.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations
from kdcube_ai_app.apps.chat.sdk.solutions.sites import (
    ApplicationSiteCatalog,
    SiteRegistryError,
    build_application_site_catalog,
)
from kdcube_ai_app.infra.plugin import bundle_storage


_APP = "pages@1"
_OTHER = "docs@1"
_HOST = "example.com"
_WWW = "www.example.com"


def _catalog(*, other=None, **site) -> ApplicationSiteCatalog:
    def _props(alias, declared):
        return {"ui": {"main_view": {"site": {"enabled": True, "alias": alias, **declared}}}}

    return build_application_site_catalog(
        tenant="tenant-a",
        project="project-a",
        application_props={
            _APP: _props("pages", {"hosts": [_HOST], **site}),
            _OTHER: _props("docs", {"hosts": ["docs.example.org"], **(other or {})}),
        },
        application_specs={
            app: {"path": f"/applications/{app}", "module": None, "singleton": False} for app in (_APP, _OTHER)
        },
    )


@pytest.fixture
def browse(monkeypatch, tmp_path):
    """Asks the real routes for an address, over a site folder of real files."""

    ui = tmp_path / "ui"
    (ui / "assets").mkdir(parents=True)
    (ui / "guide").mkdir()
    for name, words in {
        "index.html": "home", "about.html": "about", "guide/index.html": "guide",
    }.items():
        (ui / name).write_text(f"<html><head></head><body>{words}</body></html>", encoding="utf-8")
    (ui / "assets" / "app.js").write_text("run()", encoding="utf-8")

    monkeypatch.setattr(bundle_storage, "storage_for_spec", lambda **_: tmp_path)
    monkeypatch.setattr(integrations, "_require_application_ready", lambda **_: None)
    monkeypatch.setattr(integrations, "_resolve_path_scope", lambda *, tenant, project: (tenant, project))
    monkeypatch.setattr(integrations, "running_site_spec", lambda catalog, site: SimpleNamespace(id=site.application_id))
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/integrations")

    def _get(catalog, address: str, *, host: str = _HOST, not_found_page: bool = False, headers=None):
        async def _current(_request):
            return catalog

        monkeypatch.setattr(integrations, "_application_site_catalog", _current)
        if not_found_page:
            (ui / "404.html").write_text("<html><head></head><body>no such page</body></html>", encoding="utf-8")
        client = TestClient(app, base_url=f"https://{host}", follow_redirects=False)
        return client.get(f"/api/integrations/{address}", headers=headers)

    return _get


# ── An address that names no file ────────────────────────────────────────────


@pytest.mark.parametrize("address", ["site-root/nothing-here", "site-root/guide/nothing", "site-root/assets/old.js",
                                     "site-root/assets", "sites/pages/nothing-here"])
def test_a_site_with_a_404_page_answers_it_for_an_address_without_a_file(browse, address) -> None:
    answer = browse(_catalog(), address, not_found_page=True)

    assert answer.status_code == 404
    assert "no such page" in answer.text
    assert answer.headers["content-type"].startswith("text/html")
    assert answer.headers["cache-control"] == "no-cache"
    # Its own links need the site's base, like every page of the site.
    assert f'<base href="{"/sites/pages/" if address.startswith("sites") else "/"}"' in answer.text


def test_a_404_page_is_never_answered_as_unchanged(browse) -> None:
    first = browse(_catalog(), "site-root/nothing-here", not_found_page=True)

    assert "etag" not in first.headers
    assert browse(_catalog(), "site-root/nothing-here", headers={"If-None-Match": "*"}).status_code == 404


@pytest.mark.parametrize("address, words", [
    ("site-root", "home"), ("site-root/index.html", "home"), ("site-root/about.html", "about"),
    ("site-root/guide/", "guide"), ("site-root/assets/app.js", "run()"),
])
def test_what_names_a_file_is_served_as_before(browse, address, words) -> None:
    answer = browse(_catalog(), address, not_found_page=True)

    assert (answer.status_code, words in answer.text) == (200, True)


def test_a_site_without_a_404_page_stays_a_one_page_application(browse) -> None:
    answer = browse(_catalog(), "site-root/client/route")

    assert (answer.status_code, "home" in answer.text) == (200, True)


def test_a_404_page_of_an_application_that_is_no_site_changes_nothing(browse) -> None:
    """The same files at the application's own address keep the one-page fallback."""

    browse(_catalog(), "site-root", not_found_page=True)
    answer = browse(_catalog(), f"bundles/tenant-a/project-a/{_APP}/public/static/client/route")

    assert (answer.status_code, "home" in answer.text) == (200, True)


@pytest.mark.parametrize("linked, address", [
    ("404.html", "site-root/nothing-here"), ("guide/index.html", "site-root/guide/"), ("index.html", "site-root"),
])
def test_a_page_that_links_outside_the_built_files_is_refused(browse, tmp_path, linked, address) -> None:
    browse(_catalog(), "site-root", not_found_page=True)
    (tmp_path / "private.html").write_text("<html><head></head><body>not of this site</body></html>", encoding="utf-8")
    (tmp_path / "ui" / linked).unlink()
    (tmp_path / "ui" / linked).symlink_to(tmp_path / "private.html")

    answer = browse(_catalog(), address)

    assert answer.status_code == 400
    assert "not of this site" not in answer.text


def test_the_one_page_fallback_that_links_outside_is_refused(browse, tmp_path) -> None:
    (tmp_path / "private.html").write_text("<html><head></head><body>not of this site</body></html>", encoding="utf-8")
    (tmp_path / "ui" / "index.html").unlink()
    (tmp_path / "ui" / "index.html").symlink_to(tmp_path / "private.html")

    assert browse(_catalog(), "site-root/client/route").status_code == 400


def test_an_address_no_file_can_have_is_refused(browse) -> None:
    assert browse(_catalog(), "site-root/a%00b").status_code == 400


def test_a_link_inside_the_built_files_is_served_as_the_page_it_is(browse, tmp_path) -> None:
    browse(_catalog(), "site-root", not_found_page=True)
    (tmp_path / "ui" / "404.html").rename(tmp_path / "ui" / "missing.html")
    (tmp_path / "ui" / "404.html").symlink_to(tmp_path / "ui" / "missing.html")

    answer = browse(_catalog(), "site-root/nothing-here")

    assert (answer.status_code, "no such page" in answer.text) == (404, True)


@pytest.fixture(autouse=True)
def _the_static_route_finds_its_application(monkeypatch):
    async def _spec(**_kwargs):
        return SimpleNamespace(id=_APP)

    monkeypatch.setattr(integrations, "_resolve_bundle_spec_from_runtime", _spec)


# ── Further hosts ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("address, location", [
    ("site-root", "//example.com/"),
    ("site-root?from=mail", "//example.com/?from=mail"),
    ("site-root/guide/", "//example.com/guide/"),
    ("site-root/about.html?a=1&b=x%20y&a=2", "//example.com/about.html?a=1&b=x%20y&a=2"),
    ("site-root/a%20b%3Fc%23d", "//example.com/a%20b%3Fc%23d"),
    ("site-root//evil.example.net/x", "//example.com//evil.example.net/x"),
    ("site-root/nothing-here", "//example.com/nothing-here"),
])
def test_a_redirect_host_sends_every_address_to_the_first_host(browse, address, location) -> None:
    answer = browse(_catalog(hosts=[_HOST, "second.example.com"], redirect_hosts=[_WWW]), address, host=_WWW)

    assert (answer.status_code, answer.headers["location"]) == (301, location)
    assert answer.headers["cache-control"] == "no-store"


def test_the_site_is_served_at_its_own_hosts_and_at_its_alias(browse) -> None:
    catalog = _catalog(hosts=[_HOST, "second.example.com"], redirect_hosts=[_WWW])

    for host in (_HOST, "second.example.com"):
        assert browse(catalog, "site-root/about.html", host=host).status_code == 200
    # An address with the alias never depends on the host.
    assert browse(catalog, "sites/pages/about.html", host=_WWW).status_code == 200


def test_a_redirect_host_does_not_wait_for_a_sign_in(browse) -> None:
    catalog = _catalog(redirect_hosts=[_WWW], auth={"mode": "platform_session"})

    assert browse(catalog, "site-root/reports?day=1", host=_WWW).headers["location"] == "//example.com/reports?day=1"


def test_a_redirect_host_may_be_a_pattern_and_a_forwarded_host_is_no_target(browse) -> None:
    catalog = _catalog(redirect_hosts=["*.old.example.com"])

    assert browse(catalog, "site-root/x", host="a.old.example.com").headers["location"] == "//example.com/x"
    refused = browse(catalog, "site-root/x", host="a.old.example.com", headers={"X-Forwarded-Host": "evil.example.net"})
    assert refused.status_code == 400


@pytest.mark.parametrize("empty", [None, [], ""])
def test_a_site_without_redirect_hosts_keeps_its_catalog(browse, empty) -> None:
    catalog = _catalog(redirect_hosts=empty)

    assert all("redirect_hosts" not in site for site in catalog.to_dict()["sites"])
    assert catalog.revision == _catalog().revision
    assert catalog.redirect_target(_HOST) == catalog.redirect_target("unknown.example.com") == ""


def test_redirect_hosts_survive_the_shared_catalog() -> None:
    catalog = _catalog(redirect_hosts=["WWW.Example.com.", _WWW])

    assert ApplicationSiteCatalog.from_dict(catalog.to_dict()) == catalog
    assert catalog.redirect_target(f"{_WWW}:443") == _HOST
    assert catalog.revision != _catalog().revision


@pytest.mark.parametrize("site, other", [
    ({"redirect_hosts": [_HOST]}, {}),                                                    # in both lists
    ({"hosts": [_HOST, "*.example.com"], "redirect_hosts": [_WWW]}, {}),                  # inside a pattern of its own
    ({"redirect_hosts": ["docs.example.org"]}, {}),                                       # another site's host
    ({"redirect_hosts": ["*.example.org"]}, {}),                                          # a pattern over it
    ({"redirect_hosts": [_WWW]}, {"redirect_hosts": [_WWW]}),                             # in two sites
    ({"hosts": [], "redirect_hosts": [_WWW]}, {}),                                        # leads nowhere
    ({"hosts": ["*.example.com"], "redirect_hosts": ["example.net"]}, {}),                # leads to no exact host
])
def test_redirect_hosts_that_are_not_clear_are_refused(site, other) -> None:
    with pytest.raises(SiteRegistryError):
        _catalog(other=other, **site)


def test_a_site_for_its_short_paths_only_has_no_redirect_hosts() -> None:
    with pytest.raises(SiteRegistryError, match="redirect_hosts needs an exact name"):
        _catalog(enabled="paths", paths={"welcome": "greeting_page"}, hosts=[], redirect_hosts=[_WWW])


def test_a_further_name_of_a_site_answers_its_short_paths_beside_redirect_hosts(browse) -> None:
    catalog = _catalog(path_aliases=["p"], paths={"welcome": "greeting_page"}, redirect_hosts=[_WWW])

    assert catalog.resolve_path_alias(alias="p", path="welcome").alias == "pages"
    assert ApplicationSiteCatalog.from_dict(catalog.to_dict()) == catalog
    # A name under /sites/ doesn't depend on the host, so the redirect host serves it too.
    assert browse(catalog, "sites/pages/about.html", host=_WWW).status_code == 200
    assert browse(catalog, "site-root/welcome", host=_WWW).headers["location"] == f"//{_HOST}/welcome"
    assert browse(catalog, "sites/p/about.html").status_code == 404
