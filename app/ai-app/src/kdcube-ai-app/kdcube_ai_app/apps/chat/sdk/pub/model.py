# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# chat/sdk/pub/model.py
"""Public content model.

An app declares public, discoverable content items (articles, docs, catalog
entries, reports). The platform owns the discoverability artifacts generated
from these items: crawlable HTML pages, JSON-LD, canonical/OG/Twitter metadata,
per-alias sitemaps, and filtered sitemaps for configured catalogs.

Visibility vocabulary: an item is exposed because its alias is explicitly
public and the item's publication state is ``published`` — scoped by
tenant/project/app. There is no per-user audience concept on this surface.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# Hot-index entry schema. Bumped when PublicContentIndexEntry gains fields the
# serving layer depends on; ride the rebuild signature so a fleet upgrades its
# hot tier once (see PublicContentRegistry.index_signature).
INDEX_SCHEMA = 2

PublicationState = Literal["published", "retracted"]

# The reserved ``root_redirect`` value that sends the alias root to its newest
# published item (see PublicContentAliasConfig.root_redirect).
ROOT_REDIRECT_NEWEST = "newest"

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:[a-z0-9._-]*[a-z0-9])?$")
# Slug path: one or more slug segments joined by "/" (clean, human-readable
# permalinks — no session/auth params, no uppercase, no spaces).
_SLUG_PATH_RE = re.compile(
    r"^[a-z0-9]+(?:[a-z0-9._-]*[a-z0-9])?(?:/[a-z0-9]+(?:[a-z0-9._-]*[a-z0-9])?)*$"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_slug_path(raw: str) -> str:
    """Normalize a caller-supplied slug path; raise ValueError when unusable."""
    slug = str(raw or "").strip().strip("/").lower()
    if slug.endswith(".html"):
        slug = slug[: -len(".html")]
    if not slug or not _SLUG_PATH_RE.match(slug):
        raise ValueError(f"invalid public content slug: {raw!r}")
    return slug


class PublicContentImage(BaseModel):
    """An image attached to an item (OG card / JSON-LD image)."""

    url: str
    alt: str = ""
    width: Optional[int] = None
    height: Optional[int] = None


class PublicContentItem(BaseModel):
    """One public content item owned by an app.

    The app supplies content and metadata; the platform renders the crawlable
    page, structured data, and sitemap entry from it. ``body_html`` is the
    item's crawlable body (real text, no client rendering required).
    """

    alias: str = Field(description="Public content alias this item belongs to.")
    slug: str = Field(description="Slug path unique within the alias (clean permalink).")
    title: str
    summary: str = ""
    body_html: str = ""
    headline_in_body: bool = Field(
        default=False,
        description=(
            "True when body_html already renders its own headline/summary "
            "presentation (authored articles with their own header card). "
            "The page renderer then omits its generated <h1> and summary "
            "paragraph so they are not duplicated; <title>, metadata, and "
            "JSON-LD are unaffected."
        ),
    )
    language: str = "en"
    kicker: str = Field(
        default="",
        description=(
            "Short editorial badge shown on catalog/list cards next to the "
            "date (e.g. 'Deep', 'Shorts'). Presentation-only."
        ),
    )
    schema_type: str = Field(
        default="Article",
        description="JSON-LD @type: Article | BlogPosting | Product | FAQPage | ...",
    )
    jsonld_extra: Dict[str, Any] = Field(
        default_factory=dict,
        description="Extra/override JSON-LD fields merged over the generated document.",
    )
    images: List[PublicContentImage] = Field(default_factory=list)
    author: str = ""
    section: str = ""
    tags: List[str] = Field(default_factory=list)
    published_at: str = Field(default_factory=utc_now_iso)
    lastmod: str = Field(default_factory=utc_now_iso)
    state: PublicationState = "published"

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        return normalize_slug_path(value)

    @field_validator("alias")
    @classmethod
    def _validate_alias(cls, value: str) -> str:
        alias = str(value or "").strip().lower()
        if not alias or not _SLUG_RE.match(alias):
            raise ValueError(f"invalid public content alias: {value!r}")
        return alias


class PublicContentIndexEntry(BaseModel):
    """The bounded per-item record kept in the hot alias index.

    This is what the sitemap, the serving route, AND the catalog/list pages
    read on the hot path; the full item record stays in the durable store.
    Card presentation fields (summary, tags, section, kicker) are bounded
    copies so a catalog render never touches the durable backend.
    """

    slug: str
    title: str = ""
    summary: str = ""
    tags: List[str] = Field(default_factory=list)
    section: str = ""
    kicker: str = ""
    lastmod: str = ""
    published_at: str = ""
    state: PublicationState = "published"


class PublicContentAliasIndex(BaseModel):
    """The hot per-alias index: atomically replaced, read lock-free."""

    alias: str
    generation: int = 0
    # Entry schema this index was written with. Old index files (no field)
    # read as 1; the serving layer treats < INDEX_SCHEMA as rebuild-worthy.
    index_schema: int = 1
    updated_at: str = Field(default_factory=utc_now_iso)
    entries: List[PublicContentIndexEntry] = Field(default_factory=list)

    def entry(self, slug: str) -> Optional[PublicContentIndexEntry]:
        for item in self.entries:
            if item.slug == slug:
                return item
        return None

    def upsert(self, entry: PublicContentIndexEntry) -> None:
        for i, existing in enumerate(self.entries):
            if existing.slug == entry.slug:
                self.entries[i] = entry
                return
        self.entries.append(entry)


class OpenGraphDefaults(BaseModel):
    """Alias-level defaults for OG/Twitter cards."""

    site_name: str = ""
    image: str = ""
    twitter_site: str = ""


_THEME_TOKEN_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
# Token values land inside a <style> block as CSS custom-property values;
# reject anything that could terminate the declaration/block or open markup.
_THEME_TOKEN_VALUE_RE = re.compile(r"^[^<>{};]*$")


# A script of the site itself: one path on the page's own address. "//" and "/\\" would name another server; blanks and
# control characters are left out by a browser and could turn a path into one of those.
_OWN_SCRIPT_RE = re.compile(r"/(?![/\\])[A-Za-z0-9._~%@+=,/-]*\.m?js(?:\?[A-Za-z0-9._~%=&-]*)?")


def _clean_theme_map(raw: Dict[str, Any]) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    for key, value in (raw or {}).items():
        k = str(key or "").strip().lower()
        v = str(value or "").strip()
        if not _THEME_TOKEN_KEY_RE.match(k):
            raise ValueError(f"invalid presentation theme token name: {key!r}")
        if not _THEME_TOKEN_VALUE_RE.match(v):
            raise ValueError(f"invalid presentation theme token value for {key!r}")
        clean[k] = v
    return clean


class PublicContentPresentation(BaseModel):
    """Application-owned presentation for the catalog/list surfaces.

    The SDK owns behavior and semantic structure (routing, SEO, pagination,
    search, accessibility, the stable ``kdcpub-*`` classes) plus a neutral
    default theme. The app owns how it looks:

    - ``theme``: design-token overrides. Every token is emitted as a
      ``--kdcpub-<name>`` CSS variable (``_`` becomes ``-``), and the SDK
      styles reference only those variables — so tokens reach typography,
      colors, spacing and widths without any custom CSS.
    - ``stylesheets``: URLs of app-owned stylesheets (public assets), loaded
      AFTER the SDK default styles so they can restyle anything via the
      ``kdcpub-*`` contract. Large CSS bodies belong in an asset, not YAML.
    """

    theme: Dict[str, str] = Field(default_factory=dict)
    stylesheets: List[str] = Field(default_factory=list)

    @field_validator("theme", mode="before")
    @classmethod
    def _validate_theme(cls, value: Any) -> Dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("presentation theme must be a mapping of token: value")
        return _clean_theme_map(value)

    @field_validator("stylesheets", mode="before")
    @classmethod
    def _coerce_stylesheets(cls, value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        return [str(item).strip() for item in value if str(item or "").strip()]


class PublicContentCatalogConfig(BaseModel):
    """One browsable catalog (fold) of an alias: a slug prefix served as a
    server-rendered, paginated, searchable listing page, the same data
    rendered as the article-page side rail, and a filtered sitemap generated
    from the alias index.

    Declared under ``public_content.<alias>.catalogs`` keyed by prefix::

        catalogs:
          kdcube/blogs:   { title: "Engineering blog", accent: "#01BEB2" }
          kdcube/journal: { title: "Our Journal",      accent: "#0969DA" }
    """

    prefix: str = Field(
        description=(
            "Slug prefix this catalog lists (e.g. engineering). An empty "
            "prefix declares the alias landing catalog and covers every item."
        )
    )
    title: str = ""
    nav_label: str = Field(
        default="",
        description="Short label for fold pills / nav (defaults to title).",
    )
    eyebrow: str = ""
    subtitle: str = ""
    accent: str = Field(
        default="",
        description="Accent color (hex) — selection tints, buttons, links.",
    )
    background: str = Field(default="", description="Page background tint (hex).")
    border: str = Field(default="", description="Card/hairline border color (hex).")
    presentation: Optional[PublicContentPresentation] = Field(
        default=None,
        description=(
            "Per-fold presentation overrides, merged over the alias "
            "presentation: theme tokens override, stylesheets append. The "
            "accent/background/border shorthands above are equivalent to the "
            "same-named theme tokens."
        ),
    )
    page_size: int = Field(default=10, ge=1, le=100)
    search_placeholder: str = ""

    @field_validator("prefix")
    @classmethod
    def _validate_prefix(cls, value: str) -> str:
        if not str(value or "").strip().strip("/"):
            return ""
        return normalize_slug_path(value)

    @property
    def label(self) -> str:
        return self.nav_label or self.title or self.prefix

    def covers(self, slug: str) -> bool:
        clean = str(slug or "").strip("/")
        if not self.prefix:
            return True
        return clean == self.prefix or clean.startswith(self.prefix + "/")


class PublicContentChromeLink(BaseModel):
    """One navigation link in the chrome header."""

    label: str
    href: str


class PublicContentChromeConfig(BaseModel):
    """Site chrome rendered above catalog pages and item pages: a slim sticky
    header with brand + navigation. Styles are namespaced so authored article
    CSS and the chrome cannot bleed into each other."""

    brand_label: str = ""
    brand_href: str = ""
    logo_url: str = ""
    links: List[PublicContentChromeLink] = Field(default_factory=list)


class PublicContentAliasConfig(BaseModel):
    """Operator/app configuration for one public content alias.

    Declared in the app config (``bundles.yaml``) under the public content
    block. Exposure is explicit: nothing is public unless ``enabled`` is true.
    """

    alias: str
    enabled: bool = False
    base_path: str = Field(
        default="",
        description="Public path prefix for item pages under the app public route.",
    )
    canonical_base: str = Field(
        default="",
        description=(
            "Absolute base URL used for rel=canonical and sitemap entries "
            "(e.g. https://example.com/news). Operator-mapped via CDN/vanity "
            "path. Empty = derive from the serving route."
        ),
    )
    root_redirect: str = Field(
        default="",
        description=(
            "Optional alias-root redirect. A non-empty catalog prefix (e.g. "
            "industry/ai) sends the root to that catalog; it requires that no "
            "empty-prefix root catalog is configured. The reserved value "
            "'newest' sends the bare root to the newest published item of the "
            "empty-prefix root catalog (newest published_at first, then the "
            "slug); it requires that root catalog, which keeps serving the "
            "listing for a root request with a query string or when the "
            "catalog has no published item."
        ),
    )
    sitemap: bool = True
    og_defaults: OpenGraphDefaults = Field(default_factory=OpenGraphDefaults)
    presentation: Optional[PublicContentPresentation] = Field(
        default=None,
        description=(
            "Application-owned presentation for every surface of this alias "
            "(catalog pages, item-page chrome/rail): theme tokens + app "
            "stylesheets loaded after the SDK defaults."
        ),
    )
    page_script: str = Field(
        default="",
        description=(
            "One script of the site, loaded in the head of every catalog/list "
            "page and every item page: a path on the site's own address, such as "
            "/assets/visits.js. An address of another server is refused."
        ),
    )
    catalogs: List[PublicContentCatalogConfig] = Field(default_factory=list)
    chrome: Optional[PublicContentChromeConfig] = None

    @model_validator(mode="before")
    @classmethod
    def _catalogs_mapping_form(cls, data: Any) -> Any:
        """Accept the natural YAML mapping form ``catalogs: {<prefix>: {…}}``
        alongside the list form; the key becomes the prefix."""
        if isinstance(data, dict):
            raw = data.get("catalogs")
            if isinstance(raw, dict):
                data = dict(data)
                data["catalogs"] = [
                    {**(value if isinstance(value, dict) else {}), "prefix": key}
                    for key, value in raw.items()
                ]
        return data

    @field_validator("alias")
    @classmethod
    def _validate_alias(cls, value: str) -> str:
        alias = str(value or "").strip().lower()
        if not alias or not _SLUG_RE.match(alias):
            raise ValueError(f"invalid public content alias: {value!r}")
        return alias

    @field_validator("page_script", mode="before")
    @classmethod
    def _validate_page_script(cls, value: Any) -> str:
        if value is None or value == "":
            return ""
        if not isinstance(value, str) or not _OWN_SCRIPT_RE.fullmatch(value):
            raise ValueError(
                "page_script must be one script path on the site's own address, such as /assets/visits.js"
            )
        return value

    @field_validator("root_redirect")
    @classmethod
    def _validate_root_redirect(cls, value: str) -> str:
        clean = str(value or "").strip().strip("/")
        return normalize_slug_path(clean) if clean else ""

    @model_validator(mode="after")
    def _validate_root_landing(self) -> "PublicContentAliasConfig":
        if not self.root_redirect:
            return self
        if self.root_redirect == ROOT_REDIRECT_NEWEST:
            if self.catalog("") is None:
                raise ValueError(
                    "root_redirect 'newest' requires an empty-prefix root catalog"
                )
            return self
        if self.catalog("") is not None:
            raise ValueError(
                "root_redirect cannot be combined with an empty-prefix root catalog"
            )
        if self.catalog(self.root_redirect) is None:
            raise ValueError(
                "root_redirect must name a configured non-empty catalog prefix"
            )
        return self

    def canonical_url(self, slug: str) -> str:
        base = (self.canonical_base or "").rstrip("/")
        if not base:
            return ""
        clean = str(slug or "").strip("/")
        return f"{base}/{clean}" if clean else base

    def catalog(self, prefix: str) -> Optional[PublicContentCatalogConfig]:
        """The catalog configured for exactly this prefix, if any."""
        clean = str(prefix or "").strip("/")
        for entry in self.catalogs:
            if entry.prefix == clean:
                return entry
        return None

    def catalog_for_slug(self, slug: str) -> Optional[PublicContentCatalogConfig]:
        """The catalog whose prefix covers this item slug, if any (longest wins)."""
        best: Optional[PublicContentCatalogConfig] = None
        for entry in self.catalogs:
            if entry.covers(slug) and (best is None or len(entry.prefix) > len(best.prefix)):
                best = entry
        return best
