# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/sdk/pub/service.py
"""Platform-side public content service.

Glue between the app surface and the SDK primitives:

- resolves the per-alias config from app props (``public_content.<alias>``);
- constructs the tiered :class:`PublicContentRegistry` for an app;
- ensures hot indexes on app load (Moment A — many workers race; guarded);
- serves the crawlable artifacts for the reserved public route
  ``public/__content__/…``: item pages, per-alias and per-catalog sitemaps,
  and the machine-readable sitemap descriptor list a host uses to federate
  its own top-level sitemap index;
- optional Data Bus change notification. The Data Bus message is a
  notification hook only — the durable registry/generation marker stays
  authoritative and consumers must resync from durable records when they miss
  messages.
"""
from __future__ import annotations

import json
import re
import logging
from typing import Any, Dict, List, Mapping, Optional

from pydantic import ValidationError

from kdcube_ai_app.apps.chat.sdk.pub.model import (
    INDEX_SCHEMA,
    ROOT_REDIRECT_NEWEST,
    PublicContentAliasConfig,
    PublicContentAliasIndex,
    PublicContentCatalogConfig,
    PublicContentIndexEntry,
    PublicContentItem,
)
from kdcube_ai_app.apps.chat.sdk.pub.pages import build_item_shell, render_catalog_page
from kdcube_ai_app.apps.chat.sdk.pub.registry import PublicContentRegistry
from kdcube_ai_app.apps.chat.sdk.pub.render import render_gone_page, render_item_page
from kdcube_ai_app.apps.chat.sdk.pub.sitemap import render_sitemap_xml, sitemap_descriptor
from kdcube_ai_app.apps.chat.sdk.runtime.http_ops import BundleBinaryResponse
from kdcube_ai_app.apps.chat.sdk.storage.bundle_artifact_storage import BundleArtifactStorage

_log = logging.getLogger("kdcube.sdk.pub.service")

DATA_BUS_SUBJECT = "public_content.changed"
CONTENT_ROUTE_SEGMENT = "__content__"

_HTML = "text/html; charset=utf-8"
_XML = "application/xml; charset=utf-8"
_JSON = "application/json; charset=utf-8"
# The newest-item root redirect changes whenever an item is published, so a
# shared cache keeps it only briefly.
_NEWEST_REDIRECT_CACHE_CONTROL = "public, max-age=60"


def _why(exc: Exception) -> str:
    """Which settings are wrong, and what each must be."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, one['loc']))}: {one['msg']}" for one in exc.errors())
    return type(exc).__name__


def resolve_alias_configs(props: Optional[Dict[str, Any]]) -> Dict[str, PublicContentAliasConfig]:
    """Read the ``public_content`` block from app props.

    Exposure is explicit: an alias missing from the block, or present with
    ``enabled: false``, is not public.
    """
    block = (props or {}).get("public_content") or {}
    configs: Dict[str, PublicContentAliasConfig] = {}
    if not isinstance(block, dict):
        return configs
    for alias, raw in block.items():
        if not isinstance(raw, dict):
            continue
        try:
            configs[str(alias)] = PublicContentAliasConfig(alias=str(alias), **raw)
        except Exception as exc:
            _log.warning("[pub.service] invalid public_content config for alias=%s (skipped): %s", alias, _why(exc))
    return configs


def build_registry(
    *,
    alias: str,
    tenant: str,
    project: str,
    bundle_id: str,
    hot_root: Any,
    logger: Optional[Any] = None,
    notifier: Optional[Any] = None,
) -> PublicContentRegistry:
    durable = BundleArtifactStorage(tenant=tenant, project=project, bundle_id=bundle_id)
    return PublicContentRegistry(
        alias=alias,
        durable=durable,
        hot_root=hot_root,
        logger=logger,
        notifier=notifier,
    )


def make_databus_notifier(
    *,
    tenant: str,
    project: str,
    bundle_id: str,
    redis: Any | None = None,
):
    """Build a change notifier that publishes ``public_content.changed``.

    Notification only: failures are swallowed by the registry, and consumers
    (submission/syndication workers, when they land) must treat the durable
    registry as the source of truth and resync when messages are missed.
    """
    from kdcube_ai_app.apps.chat.sdk.runtime.data_bus.publisher import DataBusPublisher

    publisher = DataBusPublisher(redis=redis, tenant=tenant, project=project, bundle_id=bundle_id)

    async def _notify(op: str, item: PublicContentItem) -> None:
        await publisher.publish(
            subject=DATA_BUS_SUBJECT,
            payload={
                "op": op,
                "alias": item.alias,
                "slug": item.slug,
                "state": item.state,
                "lastmod": item.lastmod,
            },
            idempotency_key=f"{item.alias}:{item.slug}:{item.lastmod}:{op}",
        )

    return _notify


def _manifest_aliases(workflow: Any, *, bundle_id: str) -> Dict[str, Any]:
    from kdcube_ai_app.infra.plugin.bundle_loader import discover_bundle_interface_manifest

    manifest = discover_bundle_interface_manifest(workflow, bundle_id=bundle_id)
    return {spec.alias: spec for spec in getattr(manifest, "public_content", ()) or ()}


async def ensure_public_content_ready(
    *,
    workflow: Any,
    tenant: str,
    project: str,
    bundle_id: str,
    props: Optional[Dict[str, Any]],
    hot_root: Any,
    logger: Optional[Any] = None,
) -> None:
    """Bring hot indexes current for every declared+enabled alias (app load).

    Moment A: many workers across many instances call this concurrently; the
    registry's once-per-signature guard makes it one rebuild per fleet.
    """
    if not hot_root:
        return
    declared = _manifest_aliases(workflow, bundle_id=bundle_id)
    configs = resolve_alias_configs(props)
    for alias, config in configs.items():
        if not config.enabled or alias not in declared:
            continue
        registry = build_registry(
            alias=alias,
            tenant=tenant,
            project=project,
            bundle_id=bundle_id,
            hot_root=hot_root,
            logger=logger,
        )
        try:
            await registry.ensure_hot_index()
        except Exception:
            # App load must not fail because a content index is momentarily
            # unbuildable; serving falls back to durable reads per item.
            _log.warning("[pub.service] ensure_hot_index failed alias=%s bundle=%s", alias, bundle_id, exc_info=True)


def _binary(content: str, media_type: str, status_code: int = 200) -> BundleBinaryResponse:
    return BundleBinaryResponse(
        content=content.encode("utf-8"),
        media_type=media_type,
        status_code=status_code,
    )


def _not_found(detail: str) -> BundleBinaryResponse:
    return _binary(json.dumps({"detail": detail}), _JSON, status_code=404)


# Item assets served next to the page: the social-preview raster above all, and
# an item's films. Any other path stays a content slug.
_ASSET_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

_RANGE_RE = re.compile(r"^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", re.IGNORECASE)
# Any byte position at or past this is past the end of every asset; a longer number in a header is read as this
# instead of being converted whole (Python refuses to convert very long digit strings).
_RANGE_CAP = 10 ** 18


def _range_number(text: str) -> int:
    digits = text.lstrip("0") or "0"
    return _RANGE_CAP if len(digits) > 18 else int(digits)


def _byte_range(range_header: Optional[str], size: int) -> Optional[tuple]:
    """The one byte range a ``Range`` header asks of ``size`` bytes.

    Returns ``None`` when the whole asset is to be served (no header, a
    malformed one, or several ranges: RFC 9110 lets a server ignore those),
    ``()`` when the range cannot be satisfied, else ``(first, last)``
    inclusive. A video element asks for ranges to seek, and Safari plays
    nothing without a 206 answer."""
    if not range_header:
        return None
    match = _RANGE_RE.match(range_header)
    if match is None:
        return None
    first_text, last_text = match.group(1), match.group(2)
    if not first_text and not last_text:
        return None
    if not first_text:  # suffix: the last N bytes
        suffix = _range_number(last_text)
        if suffix == 0 or size == 0:
            return ()
        return (max(0, size - suffix), size - 1)
    first = _range_number(first_text)
    if first >= size:
        return ()
    last = _range_number(last_text) if last_text else size - 1
    if last < first:
        return None
    return (first, min(last, size - 1))


def _asset_response(data: bytes, media_type: str, range_header: Optional[str]) -> BundleBinaryResponse:
    """An item asset, whole (200) or the one byte range asked (206, or 416 when unsatisfiable)."""
    headers = {"Cache-Control": "public, max-age=3600", "Accept-Ranges": "bytes"}
    span = _byte_range(range_header, len(data))
    if span is None:
        return BundleBinaryResponse(content=data, media_type=media_type, headers=headers)
    if span == ():
        return BundleBinaryResponse(
            content=b"",
            media_type=media_type,
            headers={**headers, "Content-Range": f"bytes */{len(data)}"},
            status_code=416,
        )
    first, last = span
    return BundleBinaryResponse(
        content=data[first:last + 1],
        media_type=media_type,
        headers={**headers, "Content-Range": f"bytes {first}-{last}/{len(data)}"},
        status_code=206,
    )


def _asset_mime(name: str) -> Optional[str]:
    dot = name.rfind(".")
    return _ASSET_MIME.get(name[dot:].lower()) if dot > 0 else None


def _redirect(location: str, *, cache_control: str = "") -> BundleBinaryResponse:
    headers = {"Location": location}
    if cache_control:
        headers["Cache-Control"] = cache_control
    return BundleBinaryResponse(
        content=b"",
        media_type="text/plain; charset=utf-8",
        headers=headers,
        status_code=302,
    )


# ------------------ catalog helpers ------------------


def _published_under(
    index: PublicContentAliasIndex, catalog: PublicContentCatalogConfig
) -> List[PublicContentIndexEntry]:
    """Published entries of one catalog, newest first."""
    covered = [
        e for e in index.entries if e.state == "published" and catalog.covers(e.slug)
    ]
    covered.sort(key=lambda e: (e.published_at or "", e.slug), reverse=True)
    return covered


def _catalog_counts(
    index: PublicContentAliasIndex, config: PublicContentAliasConfig
) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for catalog in config.catalogs:
        counts[catalog.prefix] = sum(
            1
            for e in index.entries
            if e.state == "published" and catalog.covers(e.slug)
        )
    return counts


def _lexical_search(
    entries: List[PublicContentIndexEntry], query: str
) -> List[PublicContentIndexEntry]:
    """Rank entries by naive token overlap over title/tags/summary — the
    degrade path when the app declares no search hook (or it fails)."""
    tokens = [t for t in str(query or "").lower().split() if t]
    if not tokens:
        return []
    scored: List[tuple] = []
    for entry in entries:
        title = (entry.title or "").lower()
        summary = (entry.summary or "").lower()
        tags = " ".join(entry.tags).lower()
        score = 0
        matched = 0
        for token in tokens:
            hit = False
            if token in title:
                score += 3
                hit = True
            if token in tags:
                score += 2
                hit = True
            if token in summary:
                score += 1
                hit = True
            matched += 1 if hit else 0
        if score > 0:
            scored.append((matched, score, entry.published_at or "", entry))
    # All-terms-first: entries matching every query word are the result set
    # when any exist; otherwise any-term matches answer (never "the whole
    # catalog, reordered" for a query sharing one common word with everything).
    strict = [row for row in scored if row[0] == len(tokens)]
    pool = strict or scored
    pool.sort(key=lambda row: (row[1], row[2]), reverse=True)
    return [row[3] for row in pool]


async def _search_hook_slugs(
    *,
    workflow: Any,
    bundle_id: str,
    alias: str,
    query: str,
    prefix: str,
    limit: int,
) -> Optional[List[str]]:
    """Run the app's declared search hook; None means degrade to lexical."""
    from kdcube_ai_app.infra.plugin.bundle_loader import discover_bundle_interface_manifest

    manifest = discover_bundle_interface_manifest(workflow, bundle_id=bundle_id)
    spec = next(
        (
            s
            for s in getattr(manifest, "public_content_search", ()) or ()
            if s.alias == alias
        ),
        None,
    )
    if spec is None:
        return None
    method = getattr(workflow, spec.method_name, None)
    if not callable(method):
        return None
    try:
        raw = await method(query, prefix=prefix, limit=limit)
    except Exception:
        _log.warning(
            "[pub.service] search hook failed alias=%s prefix=%s (degrading to lexical)",
            alias, prefix, exc_info=True,
        )
        return None
    slugs: List[str] = []
    for row in raw or []:
        if isinstance(row, str):
            slugs.append(row.strip().strip("/"))
        elif isinstance(row, Mapping):
            slug = str(row.get("slug") or "").strip().strip("/")
            if slug:
                slugs.append(slug)
    return slugs


async def _current_index(registry: PublicContentRegistry) -> Optional[PublicContentAliasIndex]:
    """The hot index, rebuilding when missing or written by an older entry
    schema (the signature carries the schema, so ensure rebuilds once)."""
    index = await registry.read_index()
    if index is None or index.index_schema < INDEX_SCHEMA:
        await registry.ensure_hot_index()
        index = await registry.read_index()
    return index


def _as_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except Exception:
        return 0


async def _serve_catalog_page(
    *,
    workflow: Any,
    bundle_id: str,
    config: PublicContentAliasConfig,
    catalog: PublicContentCatalogConfig,
    registry: PublicContentRegistry,
    alias_base: str,
    query_params: Mapping[str, Any],
) -> BundleBinaryResponse:
    index = await _current_index(registry)
    if index is None:
        return _not_found(f"No content index for alias {config.alias}")

    def _url_for_slug(slug: str) -> str:
        return config.canonical_url(slug) or (f"{alias_base}/{slug}" if alias_base else f"/{slug}")

    def _url_for_catalog(entry: PublicContentCatalogConfig) -> str:
        return _url_for_slug(entry.prefix)

    all_entries = _published_under(index, catalog)
    counts = _catalog_counts(index, config)
    query = str(query_params.get("q") or "").strip()
    offset = _as_offset(query_params.get("offset"))
    page_size = catalog.page_size

    search_tier = ""
    if query:
        slugs = await _search_hook_slugs(
            workflow=workflow,
            bundle_id=bundle_id,
            alias=config.alias,
            query=query,
            prefix=catalog.prefix,
            limit=max(50, page_size * 5),
        )
        if slugs is None:
            results = _lexical_search(all_entries, query)
            search_tier = "basic"
        else:
            by_slug = {e.slug: e for e in all_entries}
            results = [by_slug[s] for s in slugs if s in by_slug]
            search_tier = "engine"
        total = len(results)
        window = results[offset:offset + page_size]
        searched = True
    else:
        total = len(all_entries)
        window = all_entries[offset:offset + page_size]
        searched = False

    page = render_catalog_page(
        config=config,
        catalog=catalog,
        entries=window,
        counts=counts,
        offset=offset,
        query=query,
        catalog_url=_url_for_catalog(catalog),
        catalog_url_for=_url_for_catalog,
        item_url_for=_url_for_slug,
        total_in_catalog=total,
        searched=searched,
        search_tier=search_tier,
    )
    return _binary(page, _HTML)


async def _newest_root_redirect(
    *,
    config: PublicContentAliasConfig,
    registry: PublicContentRegistry,
    alias_base: str,
    query_params: Mapping[str, Any],
) -> Optional[BundleBinaryResponse]:
    """The 302 to the root catalog's newest published item, or ``None`` when
    the root keeps serving the listing: a request with a query string (search,
    paging) or a catalog with no published item."""
    if any(str(value or "") for value in query_params.values()):
        return None
    root_catalog = config.catalog("")
    if root_catalog is None:
        return None
    index = await _current_index(registry)
    if index is None:
        return None
    entries = _published_under(index, root_catalog)
    if not entries:
        return None
    slug = entries[0].slug
    target = config.canonical_url(slug) or (f"{alias_base}/{slug}" if alias_base else f"/{slug}")
    return _redirect(target, cache_control=_NEWEST_REDIRECT_CACHE_CONTROL)


async def serve_public_content(
    *,
    workflow: Any,
    tenant: str,
    project: str,
    bundle_id: str,
    props: Optional[Dict[str, Any]],
    hot_root: Any,
    path_tail: str,
    serving_base_url: str,
    query_params: Optional[Mapping[str, Any]] = None,
    logger: Optional[Any] = None,
    range_header: Optional[str] = None,
) -> BundleBinaryResponse:
    """Serve the reserved ``public/__content__/…`` route for one app.

    ``path_tail`` shapes:

    - ``""`` — machine-readable descriptor list of all enabled alias sitemaps
      (what a host reads to build its top-level sitemap index);
    - ``<alias>/sitemap.xml`` — the per-alias sitemap;
    - ``<alias>/<catalog-prefix>/sitemap.xml`` — one filtered catalog sitemap;
    - ``<alias>`` — either the optional root catalog (configured with an empty
      prefix) or a redirect to ``root_redirect``; with ``root_redirect:
      newest`` the bare root redirects to the root catalog's newest published
      item, and a root request with a query string serves the listing;
    - ``<alias>/<catalog-prefix>`` — a configured catalog: the server-rendered,
      paginated (``?offset=``), searchable (``?q=``) listing page;
    - ``<alias>/<slug…>`` — the crawlable item page (410 when retracted);
      wrapped in chrome + catalog rail when a configured catalog covers it.

    ``serving_base_url`` is the absolute URL of the ``__content__`` route
    root; it is the canonical fallback when the alias does not configure
    ``canonical_base``.
    """
    declared = _manifest_aliases(workflow, bundle_id=bundle_id)
    configs = resolve_alias_configs(props)
    base_url = (serving_base_url or "").rstrip("/")

    def _alias_base(alias: str) -> str:
        return f"{base_url}/{alias}" if base_url else ""

    tail = str(path_tail or "").strip().strip("/")

    if not tail:
        descriptors: List[Dict[str, Any]] = []
        for alias, config in sorted(configs.items()):
            if not config.enabled or alias not in declared or not config.sitemap:
                continue
            registry = build_registry(
                alias=alias, tenant=tenant, project=project, bundle_id=bundle_id,
                hot_root=hot_root, logger=logger,
            )
            index = await registry.read_index()
            if index is None:
                await registry.ensure_hot_index()
                index = await registry.read_index()
            if index is None:
                continue
            descriptors.append(
                sitemap_descriptor(
                    config=config,
                    sitemap_url=f"{_alias_base(alias)}/sitemap.xml",
                    index=index,
                )
            )
        return _binary(json.dumps({"sitemaps": descriptors}), _JSON)

    parts = tail.split("/")
    alias = parts[0]
    config = configs.get(alias)
    if config is None or not config.enabled or alias not in declared:
        return _not_found(f"Public content alias {alias} is not available")

    registry = build_registry(
        alias=alias, tenant=tenant, project=project, bundle_id=bundle_id,
        hot_root=hot_root, logger=logger,
    )
    rest = "/".join(parts[1:])

    if rest == "sitemap.xml":
        if not config.sitemap:
            return _not_found(f"Sitemap is not enabled for alias {alias}")
        index = await _current_index(registry)
        if index is None:
            return _not_found(f"No content index for alias {alias}")
        xml = render_sitemap_xml(index, config=config, fallback_base_url=_alias_base(alias))
        return _binary(xml, _XML)

    # Item assets: `<slug>/<name>.<ext>` serves the per-item binary stored in
    # the registry (the social-preview raster, an item's film), honouring one
    # byte range (``range_header``) so a video can seek. Checked before the
    # item lookup — an asset path never resolves to a page. A miss falls
    # through to the normal (404) path.
    if "/" in rest:
        asset_slug, asset_name = rest.rsplit("/", 1)
        asset_media_type = _asset_mime(asset_name)
        if asset_media_type is not None:
            data = None
            try:
                data = await registry.get_item_asset(asset_slug, asset_name)
            except ValueError:
                data = None
            if data is not None:
                return _asset_response(data, asset_media_type, range_header)
            # No stored asset — fall through; an image-looking slug still
            # resolves as content, and a genuine miss 404s there.

    catalog_sitemap_suffix = "/sitemap.xml"
    if rest.endswith(catalog_sitemap_suffix):
        if not config.sitemap:
            return _not_found(f"Sitemap is not enabled for alias {alias}")
        catalog_prefix = rest[: -len(catalog_sitemap_suffix)].strip("/")
        catalog = config.catalog(catalog_prefix)
        if catalog is None:
            return _not_found(f"Public content catalog {catalog_prefix} is not available")
        index = await _current_index(registry)
        if index is None:
            return _not_found(f"No content index for alias {alias}")
        xml = render_sitemap_xml(
            index,
            config=config,
            fallback_base_url=_alias_base(alias),
            catalog=catalog,
        )
        return _binary(xml, _XML)

    if not rest:
        if config.root_redirect == ROOT_REDIRECT_NEWEST:
            newest = await _newest_root_redirect(
                config=config,
                registry=registry,
                alias_base=_alias_base(alias),
                query_params=query_params or {},
            )
            if newest is not None:
                return newest
        elif config.root_redirect:
            target = config.canonical_url(config.root_redirect)
            if not target:
                target = f"{_alias_base(alias)}/{config.root_redirect}"
            return _redirect(target)
        root_catalog = config.catalog("")
        if root_catalog is None:
            return _not_found("Missing content slug")
        return await _serve_catalog_page(
            workflow=workflow,
            bundle_id=bundle_id,
            config=config,
            catalog=root_catalog,
            registry=registry,
            alias_base=_alias_base(alias),
            query_params=query_params or {},
        )

    # A configured catalog prefix serves the listing page, not an item.
    catalog = config.catalog(rest)
    if catalog is not None:
        return await _serve_catalog_page(
            workflow=workflow,
            bundle_id=bundle_id,
            config=config,
            catalog=catalog,
            registry=registry,
            alias_base=_alias_base(alias),
            query_params=query_params or {},
        )

    try:
        item = await registry.get_item(rest)
    except ValueError:
        return _not_found(f"Invalid content path {rest}")
    if item is None:
        return _not_found(f"No content at {rest}")
    if item.state == "retracted":
        return _binary(render_gone_page(item.slug), _HTML, status_code=410)

    # Items under a configured catalog get the site chrome + the collapsible
    # catalog rail; the crawlable document (canonical, JSON-LD, article body)
    # is unchanged. Shell failures degrade to the plain page — an article must
    # never 500 because the index is momentarily unavailable.
    head_extra = body_class = body_prefix = body_suffix = ""
    item_catalog = config.catalog_for_slug(item.slug)
    if item_catalog is not None:
        try:
            index = await _current_index(registry)
        except Exception:
            index = None
        if index is not None:
            def _url_for_slug(slug: str) -> str:
                return config.canonical_url(slug) or f"{_alias_base(alias)}/{slug}"

            head_extra, body_prefix, body_suffix = build_item_shell(
                config=config,
                catalog=item_catalog,
                entries=_published_under(index, item_catalog),
                active_slug=item.slug,
                counts=_catalog_counts(index, config),
                catalog_url=_url_for_slug(item_catalog.prefix),
                catalog_url_for=lambda c: _url_for_slug(c.prefix),
                item_url_for=_url_for_slug,
            )
            body_class = "kdcpub-body"

    page = render_item_page(
        item,
        config=config,
        fallback_canonical_url=f"{_alias_base(alias)}/{item.slug}",
        head_extra=head_extra,
        body_class=body_class,
        body_prefix=body_prefix,
        body_suffix=body_suffix,
    )
    return _binary(page, _HTML)
