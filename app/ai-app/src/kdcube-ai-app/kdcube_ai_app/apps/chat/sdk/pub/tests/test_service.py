# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

"""Public content service tests: config resolution + the serving dispatcher."""
from __future__ import annotations

import asyncio
import json

from kdcube_ai_app.apps.chat.sdk.pub.model import PublicContentItem
from kdcube_ai_app.apps.chat.sdk.pub.registry import PublicContentRegistry
from kdcube_ai_app.apps.chat.sdk.pub.service import (
    ensure_public_content_ready,
    resolve_alias_configs,
    serve_public_content,
)
from kdcube_ai_app.apps.chat.sdk.storage.bundle_artifact_storage import BundleArtifactStorage
from kdcube_ai_app.infra.plugin.bundle_loader import public_content


class _FakeApp:
    BUNDLE_ID = "news@test"

    @public_content(alias="news")
    async def news_items(self):
        return []


_PROPS = {
    "public_content": {
        "news": {
            "enabled": True,
            "canonical_base": "https://kdcube.tech/news",
            "sitemap": True,
            "og_defaults": {"site_name": "KDCube"},
        },
        "disabled_alias": {"enabled": False},
    }
}

_BASE = "http://localhost:8010/api/integrations/bundles/t1/p1/news@test/public/__content__"


def _seed(tmp_path) -> None:
    registry = PublicContentRegistry(
        alias="news",
        durable=BundleArtifactStorage(
            tenant="t1", project="p1", bundle_id="news@test",
            storage_uri=(tmp_path / "durable").as_uri(),
        ),
        hot_root=tmp_path / "hot",
    )
    asyncio.run(registry.publish(PublicContentItem(
        alias="news", slug="kdcube/journal/lane",
        title="The Conversation Is a Lane", summary="Deep dive.",
        body_html="<p>Body.</p>",
    )))
    asyncio.run(registry.publish(PublicContentItem(
        alias="news", slug="kdcube/journal/gone", title="Gone", state="published",
    )))
    asyncio.run(registry.retract("kdcube/journal/gone"))


def _serve(tmp_path, path_tail: str, monkeypatch=None, props=_PROPS, range_header=None):
    # Route the module-level BundleArtifactStorage construction at tmp durable.
    import kdcube_ai_app.apps.chat.sdk.pub.service as service_mod

    original = service_mod.BundleArtifactStorage

    def _factory(**kwargs):
        kwargs.setdefault("storage_uri", (tmp_path / "durable").as_uri())
        kwargs["storage_uri"] = (tmp_path / "durable").as_uri()
        return original(**kwargs)

    service_mod.BundleArtifactStorage = _factory
    try:
        return asyncio.run(serve_public_content(
            workflow=_FakeApp(),
            tenant="t1", project="p1", bundle_id="news@test",
            props=props,
            hot_root=tmp_path / "hot",
            path_tail=path_tail,
            serving_base_url=_BASE,
            range_header=range_header,
        ))
    finally:
        service_mod.BundleArtifactStorage = original


def test_resolve_alias_configs_reads_block():
    configs = resolve_alias_configs(_PROPS)
    assert configs["news"].enabled and configs["news"].canonical_base == "https://kdcube.tech/news"
    assert not configs["disabled_alias"].enabled


def test_item_page_served_with_canonical_and_jsonld(tmp_path):
    _seed(tmp_path)
    resp = _serve(tmp_path, "news/kdcube/journal/lane")
    assert resp.status_code == 200 and resp.media_type.startswith("text/html")
    page = resp.content.decode("utf-8")
    assert "<title>The Conversation Is a Lane</title>" in page
    assert 'rel="canonical" href="https://kdcube.tech/news/kdcube/journal/lane"' in page
    assert "application/ld+json" in page


def test_retracted_item_serves_410(tmp_path):
    _seed(tmp_path)
    resp = _serve(tmp_path, "news/kdcube/journal/gone")
    assert resp.status_code == 410
    assert "noindex" in resp.content.decode("utf-8")


def test_unknown_item_serves_404(tmp_path):
    _seed(tmp_path)
    assert _serve(tmp_path, "news/kdcube/journal/never").status_code == 404


def test_sitemap_lists_published_only(tmp_path):
    _seed(tmp_path)
    resp = _serve(tmp_path, "news/sitemap.xml")
    assert resp.status_code == 200 and resp.media_type.startswith("application/xml")
    xml = resp.content.decode("utf-8")
    assert "<loc>https://kdcube.tech/news/kdcube/journal/lane</loc>" in xml
    assert "gone" not in xml


def test_descriptor_list_for_host_federation(tmp_path):
    _seed(tmp_path)
    resp = _serve(tmp_path, "")
    body = json.loads(resp.content)
    assert len(body["sitemaps"]) == 1
    desc = body["sitemaps"][0]
    assert desc["alias"] == "news"
    assert desc["sitemap_url"] == f"{_BASE}/news/sitemap.xml"
    assert desc["item_count"] == 1  # retracted item excluded


def test_disabled_or_undeclared_alias_is_404(tmp_path):
    _seed(tmp_path)
    assert _serve(tmp_path, "disabled_alias/sitemap.xml").status_code == 404
    assert _serve(tmp_path, "ghost/sitemap.xml").status_code == 404
    # Explicit exposure: no props block at all -> nothing is public.
    assert _serve(tmp_path, "news/kdcube/journal/lane", props={}).status_code == 404


def test_ensure_public_content_ready_builds_cold_hot_tier(tmp_path):
    _seed(tmp_path)
    import shutil

    shutil.rmtree(tmp_path / "hot")

    import kdcube_ai_app.apps.chat.sdk.pub.service as service_mod

    original = service_mod.BundleArtifactStorage

    def _factory(**kwargs):
        kwargs["storage_uri"] = (tmp_path / "durable").as_uri()
        return original(**kwargs)

    service_mod.BundleArtifactStorage = _factory
    try:
        asyncio.run(ensure_public_content_ready(
            workflow=_FakeApp(),
            tenant="t1", project="p1", bundle_id="news@test",
            props=_PROPS,
            hot_root=tmp_path / "hot",
        ))
    finally:
        service_mod.BundleArtifactStorage = original

    assert (tmp_path / "hot" / "_public_content" / "news" / "index.json").exists()


# An item's film (the public news pages, 17 Dec 2026): .mp4 and .webm assets are served, and a browser's video element
# fetches them in byte ranges, so one range answers 206 with exactly those bytes.
_FILM = bytes(range(256)) * 4  # 1024 bytes, each position distinct within 256


def _seed_film(tmp_path, name: str, mime: str) -> None:
    _seed(tmp_path)
    registry = PublicContentRegistry(
        alias="news",
        durable=BundleArtifactStorage(
            tenant="t1", project="p1", bundle_id="news@test",
            storage_uri=(tmp_path / "durable").as_uri(),
        ),
        hot_root=tmp_path / "hot",
    )
    asyncio.run(registry.put_item_asset("kdcube/journal/lane", name, _FILM, mime=mime))


def test_film_assets_are_served_whole_with_their_video_type(tmp_path):
    for name, mime in (("film.mp4", "video/mp4"), ("film.webm", "video/webm")):
        _seed_film(tmp_path, name, mime)
        res = _serve(tmp_path, f"news/kdcube/journal/lane/{name}")
        assert res.status_code == 200, name
        assert res.media_type == mime
        assert res.content == _FILM
        assert res.headers["Accept-Ranges"] == "bytes"
        assert "Content-Range" not in res.headers


def test_film_byte_ranges_answer_206_with_exactly_those_bytes(tmp_path):
    _seed_film(tmp_path, "film.mp4", "video/mp4")
    cases = {
        "bytes=0-1": (0, 1),
        "bytes=100-199": (100, 199),
        "bytes=1000-": (1000, 1023),        # open: to the end
        "bytes=-24": (1000, 1023),          # suffix: the last 24
        "bytes=1000-5000": (1000, 1023),    # past the end: clipped
        "bytes=-5000": (0, 1023),           # suffix longer than the film
    }
    for header, (first, last) in cases.items():
        res = _serve(tmp_path, "news/kdcube/journal/lane/film.mp4", range_header=header)
        assert res.status_code == 206, header
        assert res.content == _FILM[first:last + 1], header
        assert res.headers["Content-Range"] == f"bytes {first}-{last}/1024", header
        assert res.media_type == "video/mp4"


def test_film_range_beyond_the_end_answers_416(tmp_path):
    _seed_film(tmp_path, "film.webm", "video/webm")
    for header in ("bytes=1024-", "bytes=5000-6000", "bytes=-0"):
        res = _serve(tmp_path, "news/kdcube/journal/lane/film.webm", range_header=header)
        assert res.status_code == 416, header
        assert res.content == b""
        assert res.headers["Content-Range"] == "bytes */1024"


def test_oversized_range_numbers_answer_a_range_never_an_error(tmp_path):
    """A header with numbers longer than Python converts (4300 digits) is answered like any other range."""
    _seed_film(tmp_path, "film.mp4", "video/mp4")
    huge = "9" * 5000
    cases = {
        f"bytes={huge}-": (416, None),                 # starts past the end
        f"bytes=0-{huge}": (206, (0, 1023)),           # ends past the end: clipped
        f"bytes=-{huge}": (206, (0, 1023)),            # a suffix longer than the film
        f"bytes={'0' * 5000}5-9": (206, (5, 9)),       # leading zeros are still the number
    }
    for header, (status, span) in cases.items():
        res = _serve(tmp_path, "news/kdcube/journal/lane/film.mp4", range_header=header)
        assert res.status_code == status, header[:40]
        if span:
            assert res.content == _FILM[span[0]:span[1] + 1]
            assert res.headers["Content-Range"] == f"bytes {span[0]}-{span[1]}/1024"
        else:
            assert res.headers["Content-Range"] == "bytes */1024"


def test_unusable_range_headers_serve_the_whole_film(tmp_path):
    _seed_film(tmp_path, "film.mp4", "video/mp4")
    for header in ("items=0-1", "bytes=5-2", "bytes=0-1, 4-5", "bytes=-", "nonsense"):
        res = _serve(tmp_path, "news/kdcube/journal/lane/film.mp4", range_header=header)
        assert res.status_code == 200, header
        assert res.content == _FILM, header


def test_images_are_served_as_before_and_honour_a_range_too(tmp_path):
    _seed_film(tmp_path, "social-preview.png", "image/png")
    whole = _serve(tmp_path, "news/kdcube/journal/lane/social-preview.png")
    assert whole.status_code == 200 and whole.media_type == "image/png" and whole.content == _FILM
    assert whole.headers["Cache-Control"] == "public, max-age=3600"
    part = _serve(tmp_path, "news/kdcube/journal/lane/social-preview.png", range_header="bytes=0-9")
    assert part.status_code == 206 and part.content == _FILM[:10]


def test_a_missing_film_is_still_a_404(tmp_path):
    _seed(tmp_path)
    res = _serve(tmp_path, "news/kdcube/journal/lane/film.mp4")
    assert res.status_code == 404
