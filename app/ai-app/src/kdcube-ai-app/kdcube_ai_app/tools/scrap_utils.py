# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# tools/scrap_utils.py
import json, re
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup, NavigableString, Tag

import base64, os, mimetypes, requests
from urllib.parse import urljoin, urlparse
from typing import Dict, Optional, List, Any, Tuple

from kdcube_ai_app.apps.utils.sql_dt_utils import _parse_utc_instant
from kdcube_ai_app.tools.extraction_types import ImageSpec

logger = logging.getLogger(__name__)

_DATA_IMAGE_RE = re.compile(r"^data:([^;]+);base64,(.+)$", re.IGNORECASE)

def build_content_blocks_from_html(
        *,
        post_url: str,
        raw_html: str,
        title: str = "",
) -> List[Dict[str, Any]]:
    """
    Build ordered content blocks (text/image) from cleaned HTML.
    Keeps inline data:image embeds as image blocks; text blocks are kept in order.
    """
    raw_html = raw_html or ""
    if not raw_html.strip():
        return []

    if not title:
        title = html_title(raw_html) or ""

    clean_fragment = make_clean_content_html(
        post_url=post_url,
        raw_html=raw_html,
        title=title or "",
        strip_data_images=False,
    )
    if not clean_fragment:
        return []

    soup = BeautifulSoup(clean_fragment, "lxml")
    container = soup.find("article") or soup.body or soup
    blocks: List[Dict[str, Any]] = []
    skipped: set[int] = set()

    def _add_text(text: str) -> None:
        t = (text or "").strip()
        if t:
            blocks.append({"type": "text", "text": t})

    def _add_image(src: str, alt: Optional[str] = None, caption: Optional[str] = None) -> None:
        if not src:
            return
        src = src.strip()
        block: Dict[str, Any] = {"type": "image"}
        if alt:
            block["alt"] = alt.strip()
        if caption:
            block["caption"] = caption.strip()
        m = _DATA_IMAGE_RE.match(src)
        if m:
            block["mime"] = m.group(1).strip().lower()
            block["base64"] = m.group(2).strip()
        else:
            block["url"] = src
        blocks.append(block)

    def _walk(node: Any) -> None:
        for child in list(getattr(node, "children", []) or []):
            if not hasattr(child, "name"):
                continue
            if id(child) in skipped:
                continue
            if not child.name:
                continue
            tag = child.name.lower()
            if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "pre", "blockquote"}:
                _add_text(child.get_text(" ", strip=True))
                continue
            if tag in {"ul", "ol"}:
                for li in child.find_all("li", recursive=False):
                    _add_text(li.get_text(" ", strip=True))
                continue
            if tag == "table":
                _add_text(child.get_text(" ", strip=True))
                continue
            if tag == "figure":
                img = child.find("img")
                caption = None
                cap = child.find("figcaption")
                if cap:
                    caption = cap.get_text(" ", strip=True)
                    skipped.add(id(cap))
                if img and img.get("src"):
                    _add_image(
                        img.get("src"),
                        alt=img.get("alt"),
                        caption=caption,
                    )
                    skipped.add(id(img))
                continue
            if tag == "img":
                _add_image(child.get("src", ""), alt=child.get("alt"))
                continue
            _walk(child)

    _walk(container)
    return blocks

try:
    from markdownify import markdownify as _md_convert
except Exception:
    _md_convert = None

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

def _get_soup(url: str, session: Optional[requests.Session] = None, **kwargs) -> BeautifulSoup:
    s = session or requests.Session()
    headers = {"User-Agent": UA, "Accept-Language": "en"}
    resp = s.get(url, headers=headers, timeout=kwargs.get("timeout", 20))
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    # make headers available to extractors (no API break)
    try:
        soup._http_last_modified = resp.headers.get("Last-Modified")
    except Exception:
        pass
    return soup

def _post_soup(url: str, data: Dict[str, str], session: Optional[requests.Session] = None, **kwargs) -> BeautifulSoup:
    s = session or requests.Session()
    headers = {"User-Agent": UA, "Accept-Language": "en"}
    resp = s.post(url, headers=headers, data=data, timeout=kwargs.get("timeout", 20))
    resp.raise_for_status()
    return BeautifulSoup(resp.text, "lxml")

# ============================================================================
# Date parsing helpers (shared)
# ============================================================================

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_ISO_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")

def _parse_human_date(s: str) -> Optional[str]:
    """
    Parse dates like 'September 19, 2025' -> ISO date '2025-09-19'.
    Returns None if parsing fails.
    """
    s = (s or "").strip()[:500]   # a date stands near the beginning; a page may give any length
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", s)
    if not m:
        return None
    month = _MONTHS.get(m.group(1).lower())
    if not month:
        return None
    try:
        dt = datetime(int(m.group(3)), month, int(m.group(2)))
        return dt.date().isoformat()
    except Exception:
        return None

def _parse_date_any(s: str) -> Optional[datetime]:
    """
    Robust-ish parse for the typical things we see in HTML:
    - ISO 8601 (optionally with 'Z')
    - RFC 822/2822 / HTTP date (via email.utils.parsedate_to_datetime)
    - 'September 19, 2025'
    - '2025-9-19', '2025/09/19'
    """
    if not s:
        return None
    s = s.strip()

    # ISO 8601 (allow 'Z')
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        pass

    # RFC 2822/822 (e.g. RSS, HTTP)
    try:
        dt = parsedate_to_datetime(s)
        return dt
    except Exception:
        pass
    # "September 19, 2025"
    iso = _parse_human_date(s)
    if iso:
        try:
            y, m, d = map(int, iso.split("-"))
            return datetime(y, m, d)
        except Exception:
            pass
    # "2025-9-19" or "2025/09/19"
    m = _ISO_DATE_RE.search(s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            pass

    return None

def _normalize_to_utc_iso(dt: datetime) -> str:
    """Ensure datetime is timezone-aware (UTC) and return isoformat()."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

# ============================================================================
# Misc helpers
# ============================================================================

def _text(el) -> str:
    return el.get_text(" ", strip=True) if el else ""

def _safe_filename_from_url(src: str, i: int) -> str:
    name = (urlparse(src).path.rsplit("/", 1)[-1] or "").split("?")[0]
    if not name:
        name = f"img_{i:03d}"
    # strip path separators just in case
    name = name.replace("/", "_").replace("\\", "_")
    return name[:128]

def _guess_ext(content_type: Optional[str], fallback: str = ".bin") -> str:
    if not content_type:
        return fallback
    ct = content_type.split(";")[0].strip().lower()
    overrides = {"image/jpeg": ".jpg", "image/jpg": ".jpg"}
    return overrides.get(ct) or mimetypes.guess_extension(ct) or fallback

def _ensure_extension(name: str, content_type: Optional[str]) -> str:
    root, ext = os.path.splitext(name)
    if ext:
        return name
    return f"{root}{_guess_ext(content_type, '.bin')}"

def build_imagespecs_from_urls(
        post_url: str,
        image_urls: List[str],
        *,
        max_images: int = 64,
        timeout_sec: int = 10,
        max_image_bytes: int = 5 * 1024 * 1024,
) -> List[ImageSpec]:
    """Resolve, fetch, and package images as ImageSpec for HtmlPostPayload."""
    s = requests.Session()
    headers = {"User-Agent": UA, "Accept": "*/*"}
    seen = set()
    out: List[ImageSpec] = []

    for i, raw in enumerate(image_urls):
        if len(out) >= max_images:
            break

        # resolve relative → absolute
        resolved = urljoin(post_url, raw.strip())
        if not resolved or resolved in seen:
            continue
        seen.add(resolved)

        content: bytes = b""
        content_type: Optional[str] = None
        filename = _safe_filename_from_url(resolved, i)

        # data: URI?
        if resolved.startswith("data:"):
            try:
                header, b64 = resolved.split(",", 1)
                content_type = header.split(";")[0][5:]  # after "data:"
                content = base64.b64decode(b64, validate=False)
            except Exception:
                continue
        else:
            # HTTP(S) fetch
            try:
                r = s.get(resolved, headers=headers, timeout=timeout_sec)
                r.raise_for_status()
                content = r.content
                content_type = r.headers.get("Content-Type")
            except Exception:
                continue

        if not content or len(content) > max_image_bytes:
            continue

        filename = _ensure_extension(filename, content_type)

        out.append(ImageSpec(
            src=resolved,
            filename=filename,
            content=content,               # bytes are OK (Pydantic will handle)
            content_type=content_type or None,
        ))
    return out

# ============================================================================
# Shared publication/modified date extraction
# ============================================================================

PublicationDateMeta = Dict[str, Optional[str] | float]

def extract_publication_dates_core(
    *,
    soup: Optional[BeautifulSoup],
    url: str,
    last_modified_header: Optional[str] = None,
    sitemap_lastmod: Optional[str] = None,
    archive_snapshot_date: Optional[str] = None,
    archive_snapshot_url: Optional[str] = None,
) -> PublicationDateMeta:
    """
    Shared date extractor used by both sync tools and async fetchers.

    It tries, in order:
    - JSON-LD Article/NewsArticle/BlogPosting
    - Meta tags (OpenGraph, article:*, DC/dcterms, citation_publication_date)
    - <time> / itemprop / common date classes
    - Parsely/Sailthru JSON blobs
    - Visible "Last updated" / "Published on" text patterns
    - schema.org WebPage/Website with dateModified / datePublished
    - URL patterns (/YYYY/MM/DD/)
    - HTTP Last-Modified header
    - Sitemap <lastmod> (mainly as modified, weakly as publish if nothing else)
    - Copyright footer year (weak publish)
    - Archive snapshot date (only as very weak modified if nothing else)

    Returns dict with keys:
      - published_time_raw / published_time_iso
      - modified_time_raw / modified_time_iso
      - archive_snapshot_date / archive_snapshot_url
      - date_method / date_confidence  (for the "main" content date)
    """
    out: PublicationDateMeta = {
        "published_time_raw": None,
        "published_time_iso": None,
        "modified_time_raw": None,
        "modified_time_iso": None,
        "archive_snapshot_date": archive_snapshot_date,
        "archive_snapshot_url": archive_snapshot_url,
        "date_method": None,
        "date_confidence": 0.0,
    }

    def _set(kind: str, raw: str, method: str, conf: float) -> bool:
        """
        Set published/modified time with best-method tracking.
        kind: "published" | "modified"
        """
        dt = _parse_date_any(raw)
        if not dt:
            return False
        iso = _normalize_to_utc_iso(dt)

        if kind == "published":
            out["published_time_raw"] = raw
            out["published_time_iso"] = iso
        elif kind == "modified":
            out["modified_time_raw"] = raw
            out["modified_time_iso"] = iso
        else:
            return False

        # Track best overall content date (for freshness)
        if conf > (out["date_confidence"] or 0.0):
            out["date_method"] = method
            out["date_confidence"] = conf
        return True

    # ----------------------------- 1) JSON-LD Article -------------------------
    if soup:
        try:
            for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
                try:
                    data = json.loads(node.string or "")
                except Exception:
                    continue
                objs = data if isinstance(data, list) else [data]
                for obj in objs:
                    if not isinstance(obj, dict):
                        continue
                    types = obj.get("@type") or obj.get("type")
                    if isinstance(types, str):
                        types = [types]
                    types = [t.lower() for t in (types or []) if isinstance(t, str)]

                    if any(t in ("article", "newsarticle", "blogposting") for t in types):
                        pub = obj.get("datePublished") or obj.get("dateCreated")
                        mod = obj.get("dateModified") or obj.get("dateUpdated")
                        if pub:
                            _set("published", pub, "jsonld:article", 0.98)
                        if mod:
                            _set("modified", mod, "jsonld:article:modified", 0.95)
        except Exception:
            pass

    # -------------------------- 2) Meta tags (OG/Article/DC) ------------------
    if soup:
        try:
            meta_pub_keys = [
                ("property", "article:published_time"),
                ("name", "article:published_time"),
                ("property", "og:published_time"),
                ("name", "pubdate"),
                ("name", "publish-date"),
                ("name", "date"),
                ("name", "DC.date"),
                ("name", "DC.date.issued"),
                ("name", "DC.date.published"),
                ("name", "dcterms.created"),
                ("name", "dcterms.issued"),
                ("name", "citation_publication_date"),
            ]
            for attr, key in meta_pub_keys:
                el = soup.find("meta", attrs={attr: key})
                if el and el.get("content"):
                    _set("published", el["content"].strip(), f"meta:{key}", 0.9)

            meta_mod_keys = [
                ("property", "article:modified_time"),
                ("name", "article:modified_time"),
                ("property", "og:updated_time"),
                ("name", "dcterms.modified"),
                ("name", "DC.date.modified"),
            ]
            for attr, key in meta_mod_keys:
                el = soup.find("meta", attrs={attr: key})
                if el and el.get("content"):
                    _set("modified", el["content"].strip(), f"meta:{key}", 0.9)

            # Parsely / Sailthru blobs
            for key in ["parsely-page", "sailthru.date"]:
                el = soup.find("meta", attrs={"name": key})
                if el and el.get("content"):
                    try:
                        blob = json.loads(el["content"])
                        pub = blob.get("pub_date") or blob.get("date")
                        if pub:
                            _set("published", pub, f"meta:{key}", 0.85)
                    except Exception:
                        # some sites put raw date here
                        _set("published", el["content"].strip(), f"meta:{key}", 0.7)
        except Exception:
            pass

    # --------------- 3) <time> / itemprop / common classes --------------------
    if soup:
        try:
            sel = [
                'time[datetime]',
                'time[content]',
                'meta[itemprop="datePublished"][content]',
                '[itemprop="datePublished"]',
                '.entry-date',
                '.post-date',
                '.published',
                'time.published',
            ]
            for el in soup.select(",".join(sel)):
                v = el.get("datetime") or el.get("content") or el.get_text(" ", strip=True)
                if v:
                    _set("published", v, "dom:time/byline", 0.75)
        except Exception:
            pass

    # --------------- 4) Visible text patterns (published/updated) -------------
    if soup:
        try:
            page_text = soup.get_text(" ", strip=True)

            # Published-like patterns
            published_patterns = [
                (r'published\s+on\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.75),
                (r'posted\s+on\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.7),
                (r'first\s+published\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.7),
            ]
            for pat, conf in published_patterns:
                m = re.search(pat, page_text, re.IGNORECASE)
                if m:
                    _set("published", m.group(1), "text:published_pattern", conf)
                    break

            # Updated-like patterns
            updated_patterns = [
                (r'last\s+updated?\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.7),
                (r'updated\s+on\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.7),
                (r'modified\s*:?\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4})', 0.6),
                # very generic numeric pattern, low confidence
                (r'(\d{1,2}[/.]\d{1,2}[/.]\d{2,4})', 0.4),
            ]
            for pat, conf in updated_patterns:
                m = re.search(pat, page_text, re.IGNORECASE)
                if m:
                    _set("modified", m.group(1), "text:updated_pattern", conf)
                    break
        except Exception:
            pass

    # --------------- 5) schema.org WebPage/Website dateModified --------------
    if soup:
        try:
            for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
                try:
                    data = json.loads(node.string or "")
                except Exception:
                    continue
                objs = data if isinstance(data, list) else [data]
                for obj in objs:
                    if not isinstance(obj, dict):
                        continue
                    types = obj.get("@type") or obj.get("type")
                    if isinstance(types, str):
                        types = [types]
                    types = [t.lower() for t in (types or []) if isinstance(t, str)]

                    if any(t in ("webpage", "website") for t in types):
                        d_mod = obj.get("dateModified")
                        d_pub = obj.get("datePublished")
                        if d_mod:
                            _set("modified", d_mod, "jsonld:webpage:modified", 0.55)
                        if d_pub:
                            _set("published", d_pub, "jsonld:webpage:published", 0.5)
        except Exception:
            pass

    # --------------- 6) URL pattern (/YYYY/MM/DD/) ---------------------------
    if not out["published_time_iso"]:
        try:
            m = re.search(r"/(20\d{2})/([01]?\d)/([0-3]?\d)/", url or "")
            if m:
                y, mo, d = map(int, m.groups())
                dt = datetime(y, mo, d)
                _set("published", f"{y:04d}-{mo:02d}-{d:02d}", "url_path", 0.6)
        except Exception:
            pass

    # --------------- 7) HTTP Last-Modified header ----------------------------
    if last_modified_header:
        # treat primarily as modified
        if _set("modified", last_modified_header, "http:last-modified", 0.75):
            # if we still have no published date at all, we can use it as weak proxy
            if not out["published_time_iso"]:
                _set("published", last_modified_header, "http:last-modified_as_pub", 0.5)

    # --------------- 8) Sitemap <lastmod> ------------------------------------
    if sitemap_lastmod:
        # treat primarily as modified – crawl hint for "content changed"
        if _set("modified", sitemap_lastmod, "sitemap:lastmod", 0.65):
            if not out["published_time_iso"]:
                # if we truly have nothing better, we *may* also treat this as a weak publish date
                _set("published", sitemap_lastmod, "sitemap:lastmod_as_pub", 0.5)

    # --------------- 9) Copyright year in footer/text ------------------------
    if soup and not out["published_time_iso"]:
        try:
            # Prefer footer if present
            footer = soup.find(['footer', 'div'], id=lambda x: x and 'footer' in x.lower())
            search_text = footer.get_text(" ", strip=True) if footer else soup.get_text(" ", strip=True)

            copyright_patterns = [
                r'©\s*(\d{4})',
                r'copyright\s+©?\s*(\d{4})',
                r'\(c\)\s*(\d{4})',
            ]
            for pat in copyright_patterns:
                m = re.search(pat, search_text, re.IGNORECASE)
                if m:
                    year = int(m.group(1))
                    current_year = datetime.now(timezone.utc).year
                    if 2000 <= year <= current_year + 1:
                        dt = datetime(year, 1, 1)
                        iso = _normalize_to_utc_iso(dt)
                        out["published_time_raw"] = str(year)
                        out["published_time_iso"] = iso
                        if 0.3 > (out["date_confidence"] or 0.0):
                            out["date_method"] = "copyright_year"
                            out["date_confidence"] = 0.3
                        break
        except Exception:
            pass

    # --------------- 10) Archive snapshot date (Wayback) ---------------------
    # We never treat archive snapshot as publish date by default.
    # If we *still* have neither published nor modified, it can serve as a
    # very weak "seen alive at" / modified-ish signal. It is always exposed
    # separately as archive_snapshot_date/url.
    if archive_snapshot_date:
        if not out["published_time_iso"] and not out["modified_time_iso"]:
            if _set("modified", archive_snapshot_date, "archive:wayback", 0.2):
                # do NOT set published_time_* from archive snapshot
                pass

    return out

def extract_publication_dates_from_html(
    html: str,
    url: str,
    last_modified_header: Optional[str] = None
) -> Dict[str, Optional[str]]:
    """
    Synchronous convenience wrapper around extract_publication_dates_core.
    Does *not* attempt sitemap/wayback since that requires async/network.
    """
    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:
        soup = None

    meta = extract_publication_dates_core(
        soup=soup,
        url=url,
        last_modified_header=last_modified_header,
    )
    return meta

def extract_publication_dates(
    soup: BeautifulSoup,
    url: str
) -> Dict[str, Optional[str]]:
    """
    Backwards-compatible wrapper for older call sites.

    Returns:
      {
        'published_time_raw', 'published_time_iso',
        'modified_time_raw',  'modified_time_iso',
        'method', 'confidence'
      }
    """
    meta = extract_publication_dates_core(
        soup=soup,
        url=url,
        last_modified_header=getattr(soup, "_http_last_modified", None),
    )
    return {
        "published_time_raw": meta.get("published_time_raw"),
        "published_time_iso": meta.get("published_time_iso"),
        "modified_time_raw": meta.get("modified_time_raw"),
        "modified_time_iso": meta.get("modified_time_iso"),
        "method": meta.get("date_method"),
        "confidence": meta.get("date_confidence") or 0.0,
    }

def _effective_post_instant(post) -> datetime | None:
    """
    Prefer modified, else published, else archive snapshot, using the richest
    field available. This is used as a single "content date" for ranking/
    freshness when we don't care about exact provenance.
    """
    meta: Dict[str, Any] = getattr(post, "meta", {}) or {}
    candidates = [
        meta.get("modified_time_iso"),
        meta.get("published_time_iso"),
        meta.get("archive_snapshot_date"),
        getattr(post, "modified", None),
        getattr(post, "date_raw", None),
        getattr(post, "date", None),
    ]
    for c in candidates:
        dt = _parse_utc_instant(c)
        if dt:
            return dt
    return None

# ============================================================================
# HTML → cleaned article / markdown / title
# ============================================================================

def to_full_html_document(*, fragment_html: str, title: str,
                          canonical: str | None = None,
                          og_url: str | None = None,
                          og_title: str | None = None) -> str:
    doc = BeautifulSoup("", "lxml")
    html = doc.new_tag("html", lang="en"); doc.append(html)
    head = doc.new_tag("head"); html.append(head)
    meta = doc.new_tag("meta", charset="utf-8"); head.append(meta)
    t = doc.new_tag("title"); t.string = (title or "").strip(); head.append(t)
    if canonical:
        head.append(doc.new_tag("link", rel="canonical", href=canonical))
    if og_title or title:
        head.append(doc.new_tag("meta", property="og:title", content=og_title or title))
    if og_url or canonical:
        head.append(doc.new_tag("meta", property="og:url", content=og_url or canonical))
    body = doc.new_tag("body"); html.append(body)
    # insert your already-clean <article> fragment
    frag = BeautifulSoup(fragment_html or "", "lxml")
    for el in list(frag.contents):
        body.append(el.extract())
    return str(doc)

# def make_clean_content_html(
#         *,
#         post_url: str,
#         raw_html: str,
#         title: str,
#         author: Optional[str] = None,
#         date_display: Optional[str] = None,   # iso date or nice date
#         canonical: Optional[str] = None,
#         categories: Optional[List[str]] = None,
#         tags: Optional[List[str]] = None,
# ) -> str:
#     """
#     Return a cleaned HTML article fragment with a canonical <h1> at the top.
#     This guarantees the title survives into Markdown as an H1 for segmentation.
#
#     FIXED: Intelligently finds content container instead of using soup.body,
#     which handles modern grid/flex layouts better.
#     """
#     soup = BeautifulSoup(raw_html or "", "lxml")
#
#     # 1) Strip obvious noise FIRST (before content detection)
#     # This helps content detection work better
#     for bad in soup.select("script, style, noscript, form, iframe[data-aa]"):
#         bad.decompose()
#
#     # Remove common noise elements
#     for bad in soup.select(".share, .social, .related-posts"):
#         bad.decompose()
#
#     # 2) Find the actual content container intelligently
#     # Try multiple strategies in order of confidence
#     content_container = None
#
#     # Strategy 1: Look for semantic article/main tags
#     content_container = soup.find('article') or soup.find('main')
#
#     # Strategy 2: Look for content-like class/id names
#     if not content_container or len(content_container.get_text(strip=True)) < 200:
#         content_candidates = soup.find_all(
#             ['div', 'section'],
#             class_=lambda x: x and any(
#                 keyword in str(x).lower()
#                 for keyword in ['content', 'article', 'post', 'entry', 'body', 'main', 'text', 'story', 'pricing', 'documentation']
#             ),
#         )
#         # Pick the one with most text content
#         if content_candidates:
#             content_container = max(content_candidates, key=lambda x: len(x.get_text(strip=True)))
#
#     # Strategy 3: Look for id-based content markers
#     if not content_container or len(content_container.get_text(strip=True)) < 200:
#         for id_pattern in ['content', 'main', 'article', 'post', 'entry']:
#             el = soup.find(id=lambda x: x and id_pattern in x.lower())
#             if el and len(el.get_text(strip=True)) >= 200:
#                 content_container = el
#                 break
#
#     # Strategy 4: Remove structural noise (nav, header, footer, sidebars)
#     # then use body
#     if not content_container:
#         # Remove structural elements that aren't content
#         for structural in soup.select('nav, header[role="banner"], footer, aside, .sidebar, [role="navigation"], [role="complementary"]'):
#             structural.decompose()
#         content_container = soup.body or soup
#
#     # 3) Resolve links/images to absolute URLs; keep alt text, drop heavy attrs
#     for a in content_container.select("a[href]"):
#         href = a.get("href")
#         if href:
#             a["href"] = urljoin(post_url, href)
#     for img in content_container.select("img[src]"):
#         src = img.get("src")
#         if src:
#             img["src"] = urljoin(post_url, src)
#         # remove noisy attrs that don't help retrieval
#         for attr in ("srcset", "sizes", "loading", "decoding"):
#             if img.has_attr(attr):
#                 del img[attr]
#
#     # 4) Build a canonical article with <h1> + optional byline
#     art = soup.new_tag("article", **{"class": "clean-post"})
#     art["data-source-url"] = post_url
#     if canonical:
#         art["data-canonical"] = canonical
#
#     header = soup.new_tag("header")
#     h1 = soup.new_tag("h1")
#     h1.string = (title or "").strip()
#     header.append(h1)
#
#     byline_parts = []
#     if author: byline_parts.append(author.strip())
#     if date_display: byline_parts.append(date_display.strip())
#     if byline_parts:
#         byline = soup.new_tag("p", **{"class": "byline"})
#         byline.string = " | ".join(byline_parts)
#         header.append(byline)
#
#     # Optional: keep categories/tags in a light-touch way (helps later heuristics)
#     if categories:
#         nav = soup.new_tag("nav", **{"aria-label": "categories"})
#         ul = soup.new_tag("ul", **{"class": "categories"})
#         for c in categories:
#             li = soup.new_tag("li"); li.string = c
#             ul.append(li)
#         nav.append(ul)
#         header.append(nav)
#
#     art.append(header)
#
#     # 5) Append cleaned content into <section>
#     body = soup.new_tag("section", **{"class": "post-body"})
#
#     # Move all content from the found container
#     for child in list(content_container.children):
#         # Skip empty whitespace-only strings
#         if isinstance(child, NavigableString) and not child.strip():
#             continue
#         # Skip script/style that might have survived
#         if isinstance(child, Tag) and child.name in ['script', 'style', 'noscript']:
#             continue
#         body.append(child.extract())
#
#     art.append(body)
#
#     return str(art)

def _score_container(element: Tag, url: str = "") -> float:
    """Score a potential content container. Higher = better."""
    if not element:
        return 0.0

    score = 0.0
    text = element.get_text(strip=True)
    text_length = len(text)

    # Base score: text length (diminishing returns)
    score += min(text_length / 10.0, 200.0)

    # Semantic tags
    if element.name in ['article', 'main']:
        score += 100.0
    elif element.name in ['section', 'div']:
        score += 10.0

    # Content-related classes/IDs
    element_classes = ' '.join(element.get('class', [])).lower()
    element_id = (element.get('id') or '').lower()
    combined = element_classes + ' ' + element_id

    content_keywords = [
        'content', 'article', 'post', 'entry', 'main', 'body', 'text',
        'story', 'documentation', 'docs', 'pricing', 'features'
    ]
    for keyword in content_keywords:
        if keyword in combined:
            score += 50.0
            break

    # Negative signals
    noise_keywords = ['nav', 'menu', 'footer', 'header', 'ad', 'comment']
    for keyword in noise_keywords:
        if keyword in combined:
            score -= 50.0
            break

    # Structural content markers
    has_headings = len(element.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])) > 0
    has_paragraphs = len(element.find_all('p')) > 0

    if has_headings:
        score += 30.0
    if has_paragraphs:
        score += 20.0

    # Text density
    html_length = len(str(element))
    if html_length > 0:
        density = text_length / html_length
        score += min(density * 100.0, 50.0)

    # Penalty for too small
    if text_length < 200:
        score *= 0.5

    # Penalty for being INSIDE nav/header/footer (but not for BEING one)
    if element.name not in ['aside', 'nav', 'header', 'footer']:
        parent = element.parent
        while parent:
            if parent.name in ['nav', 'header', 'footer']:
                score *= 0.3  # Severe penalty
                break
            parent = parent.parent

    return score


def make_clean_content_html(
        *,
        post_url: str,
        raw_html: str,
        title: str,
        author: Optional[str] = None,
        date_display: Optional[str] = None,
        canonical: Optional[str] = None,
        categories: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        strip_data_images: bool = True,
) -> str:
    """
    PRODUCTION-READY version with two-phase cleaning:
    1. Find best content container (scoring, don't remove structural elements yet)
    2. Remove noise FROM the chosen container

    This handles:
    - Sites with content in <aside>: aside scores high, gets picked
    - Sites with noise in <nav>: nav scores low, doesn't get picked, removed from content
    """
    try:
        soup = BeautifulSoup(raw_html or "", "lxml")

        # PHASE 1: Remove ONLY truly useless noise (not structural elements)
        # Don't remove nav/header/footer/aside yet - they might contain content!
        noise_selectors = [
            "script", "style", "noscript", "form",
            "iframe[data-aa]", "iframe[src*='ads']",
            ".advertisement", ".ad-container", "[class*='ad-']",
            ".cookie-banner", ".popup", ".modal"
        ]
        for bad in soup.select(", ".join(noise_selectors)):
            bad.decompose()

        # PHASE 2: Find content container using SCORING
        content_container = None
        best_score = 0.0
        extraction_method = "unknown"

        # Try all potential containers (including aside, nav if they have content!)
        all_candidates = []

        # Strategy 1: Semantic tags (prefer these)
        all_candidates.extend(soup.find_all(['article', 'main']))

        # Strategy 2: Content-related classes
        all_candidates.extend(soup.find_all(
            ['div', 'section', 'aside'],  # Include aside!
            class_=lambda x: x and any(
                kw in str(x).lower()
                for kw in ['content', 'article', 'post', 'main', 'documentation', 'docs', 'pricing']
            )
        ))

        # Strategy 3: All divs/sections/asides (limit to top 20)
        more_candidates = soup.find_all(['div', 'section', 'aside'])
        more_candidates = sorted(more_candidates, key=lambda x: len(x.get_text(strip=True)), reverse=True)[:20]
        all_candidates.extend(more_candidates)

        # Remove duplicates
        seen = set()
        unique_candidates = []
        for c in all_candidates:
            if id(c) not in seen:
                seen.add(id(c))
                unique_candidates.append(c)

        # Score all candidates
        for candidate in unique_candidates:
            score = _score_container(candidate, post_url)
            if score > best_score:
                best_score = score
                content_container = candidate
                extraction_method = f"{candidate.name}_scored"

        # Fallback: Remove structural noise, then use body
        if not content_container or best_score < 20:
            for structural in soup.select('nav, header[role="banner"], footer, .sidebar'):
                structural.decompose()
            content_container = soup.body or soup
            extraction_method = "body_fallback"
            best_score = _score_container(content_container, post_url) if content_container else 0

        logger.info(f"Content extraction: method={extraction_method}, score={best_score:.1f}, "
                    f"tag={content_container.name if content_container else 'none'}")

        # PHASE 3: Remove noise FROM the chosen container
        # Now that we've picked the content, remove structural noise that's INSIDE it
        if content_container:
            # Remove noise elements that are children of the content container
            noise_children = content_container.select(
                "nav, header[role='banner'], footer, "
                ".share, .social, .related-posts, .comments, "
                ".advertisement, [class*='ad-']"
            )
            for noise in noise_children:
                # Don't remove if this IS the content container itself
                if noise != content_container:
                    noise.decompose()

        # PHASE 4: Resolve links/images
        if content_container:
            for a in content_container.select("a[href]"):
                href = a.get("href")
                if href:
                    try:
                        a["href"] = urljoin(post_url, href)
                    except Exception:
                        pass

            for img in content_container.select("img[src]"):
                src = img.get("src")
                if strip_data_images and src and src.strip().lower().startswith("data:"):
                    img.decompose()
                    continue
                if src:
                    try:
                        img["src"] = urljoin(post_url, src)
                    except Exception:
                        pass
                for attr in ("srcset", "sizes", "loading", "decoding"):
                    if img.has_attr(attr):
                        del img[attr]

        # PHASE 5: Build canonical article
        art = soup.new_tag("article", **{"class": "clean-post"})
        art["data-source-url"] = post_url
        art["data-extraction-method"] = extraction_method
        art["data-extraction-score"] = f"{best_score:.1f}"
        if canonical:
            art["data-canonical"] = canonical

        header = soup.new_tag("header")
        h1 = soup.new_tag("h1")
        h1.string = (title or "").strip()
        header.append(h1)

        if author or date_display:
            byline = soup.new_tag("p", **{"class": "byline"})
            parts = []
            if author:
                parts.append(author.strip())
            if date_display:
                parts.append(date_display.strip())
            byline.string = " | ".join(parts)
            header.append(byline)

        if categories:
            nav = soup.new_tag("nav", **{"aria-label": "categories"})
            ul = soup.new_tag("ul", **{"class": "categories"})
            for c in categories:
                li = soup.new_tag("li")
                li.string = c
                ul.append(li)
            nav.append(ul)
            header.append(nav)

        art.append(header)

        # PHASE 6: Extract content
        body = soup.new_tag("section", **{"class": "post-body"})

        if content_container:
            for child in list(content_container.children):
                if isinstance(child, NavigableString) and not child.strip():
                    continue
                if isinstance(child, Tag) and child.name in ['script', 'style', 'noscript']:
                    continue
                body.append(child.extract())

        art.append(body)

        return str(art)

    except Exception as e:
        logger.error(f"Error in make_clean_content_html: {e}", exc_info=True)
        return f'<article class="clean-post" data-source-url="{post_url}"><header><h1>{title or ""}</h1></header><section class="post-body"></section></article>'

def html_fragment_to_markdown_old(fragment_html: str) -> str:
    """
    Convert a cleaned HTML fragment (e.g., from make_clean_content_html) to Markdown.
    Uses markdownify if available; otherwise a light fallback that preserves basic structure.
    """
    fragment_html = fragment_html or ""
    if not fragment_html.strip():
        return ""

    if _md_convert:
        try:
            return _md_convert(fragment_html, heading_style="ATX", strip=["style", "script"]).strip()
        except Exception:
            pass

    # very small fallback: keep headings/paragraphs/lists/code reasonably
    soup = BeautifulSoup(fragment_html, "lxml")
    out = []

    def txt(el): return el.get_text(" ", strip=True)

    # Write headings as ATX
    for h in soup.find_all(re.compile(r"^h[1-6]$")):
        level = int(h.name[1])
        t = txt(h)
        if t:
            h.replace_with(soup.new_string(("#" * level) + " " + t + "\n"))

    # Code blocks
    for pre in soup.find_all("pre"):
        code = pre.get_text("", strip=False)
        pre.replace_with(soup.new_string("```\n" + code.strip("\n") + "\n```\n"))

    # Lists → simple bullets
    for ul in soup.find_all("ul"):
        lines = []
        for li in ul.find_all("li", recursive=False):
            t = txt(li)
            if t:
                lines.append(f"- {t}")
        ul.replace_with(soup.new_string("\n".join(lines) + ("\n" if lines else "")))

    # Tables → plain text rows (tiny)
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [txt(td) for td in tr.find_all(["td","th"])]
            if cells:
                rows.append(" | ".join(cells))
        table.replace_with(soup.new_string("\n".join(rows) + ("\n" if rows else "")))

    # Links: keep visible text; markdownify is better, but fallback keeps it simple
    for a in soup.find_all("a"):
        t = txt(a)
        href = a.get("href")
        a.replace_with(soup.new_string(f"[{t}]({href})" if (t and href) else (t or href or "")))

    # Images → alt (avoid noise)
    for img in soup.find_all("img"):
        alt = img.get("alt") or ""
        src = img.get("src") or ""
        img.replace_with(soup.new_string(f"![{alt}]({src})" if src else alt))

    md = soup.get_text("\n", strip=True)
    # normalize excessive blank lines
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()

def html_fragment_to_markdown(fragment_html: str) -> str:
    """
    Convert a cleaned HTML fragment (e.g., from make_clean_content_html) to Markdown.
    Uses markdownify if available; otherwise a fallback that properly converts structure.

    Key fix: The fallback now recursively processes elements and builds markdown strings
    directly, rather than modifying soup in-place and then calling get_text() which loses
    the markdown formatting.
    """
    fragment_html = fragment_html or ""
    if not fragment_html.strip():
        return ""

    # Try markdownify first (best quality)
    if _md_convert:
        try:
            return _md_convert(fragment_html, heading_style="ATX", strip=["style", "script"]).strip()
        except Exception:
            pass

    # Fallback: manual HTML to Markdown conversion
    soup = BeautifulSoup(fragment_html, "lxml")

    def txt(el):
        """Extract text from element."""
        return el.get_text(" ", strip=True) if el else ""

    def process_element(elem) -> str:
        """
        Recursively process an element and return its markdown representation.
        This preserves structure (headings, tables, lists) properly.
        """
        # Handle text nodes
        if isinstance(elem, NavigableString):
            text = str(elem).strip()
            # Preserve single spaces, collapse multiple
            text = re.sub(r'\s+', ' ', text)
            return text if text else ""

        if not isinstance(elem, Tag):
            return ""

        # Handle specific elements

        # Headings
        if elem.name and re.match(r"^h[1-6]$", elem.name):
            level = int(elem.name[1])
            text = txt(elem)
            if text:
                return f"\n{'#' * level} {text}\n\n"
            return ""

        # Code blocks
        elif elem.name == "pre":
            code = elem.get_text("", strip=False).strip()
            if code:
                return f"\n```\n{code}\n```\n\n"
            return ""

        # Inline code
        elif elem.name == "code" and (not elem.parent or elem.parent.name != "pre"):
            text = txt(elem)
            if text:
                return f"`{text}`"
            return ""

        # Tables - convert to proper markdown table format
        elif elem.name == "table":
            rows = []
            has_header = False

            for tr in elem.find_all("tr"):
                cells = []
                for cell in tr.find_all(["td", "th"]):
                    cell_text = txt(cell).replace("|", "\\|").replace("\n", " ")
                    cells.append(cell_text)

                if cells:
                    rows.append("| " + " | ".join(cells) + " |")

                    # Check if this row has <th> tags (header row)
                    if tr.find("th") and not has_header:
                        # Add separator after header
                        num_cols = len(cells)
                        separator = "| " + " | ".join(["---"] * num_cols) + " |"
                        rows.append(separator)
                        has_header = True

            if rows:
                return "\n" + "\n".join(rows) + "\n\n"
            return ""

        # Lists
        elif elem.name in ("ul", "ol"):
            list_items = []
            for i, li in enumerate(elem.find_all("li", recursive=False)):
                # Process list item children to preserve inline formatting
                li_content = []
                for child in li.children:
                    child_md = process_element(child)
                    if child_md:
                        li_content.append(child_md)

                text = "".join(li_content).strip()
                if text:
                    if elem.name == "ol":
                        list_items.append(f"{i+1}. {text}")
                    else:
                        list_items.append(f"- {text}")

            if list_items:
                return "\n" + "\n".join(list_items) + "\n\n"
            return ""

        # Links
        elif elem.name == "a":
            text = txt(elem)
            href = elem.get("href", "")
            if text and href:
                return f"[{text}]({href})"
            elif text:
                return text
            elif href:
                return f"<{href}>"
            return ""

        # Images
        elif elem.name == "img":
            alt = elem.get("alt", "")
            src = elem.get("src", "")
            if src:
                return f"![{alt}]({src})"
            elif alt:
                return alt
            return ""

        # Line breaks
        elif elem.name == "br":
            return "\n"

        # Bold
        elif elem.name in ("strong", "b"):
            text = txt(elem)
            if text:
                return f"**{text}**"
            return ""

        # Italic
        elif elem.name in ("em", "i"):
            text = txt(elem)
            if text:
                return f"*{text}*"
            return ""

        # Block elements - process children with spacing
        elif elem.name in ("p", "div", "section", "article", "blockquote"):
            child_content = []
            for child in elem.children:
                child_md = process_element(child)
                if child_md:
                    child_content.append(child_md)

            if child_content:
                result = "".join(child_content).strip()
                if result:
                    # Add blockquote marker if needed
                    if elem.name == "blockquote":
                        result = "\n".join(f"> {line}" for line in result.split("\n"))
                    return result + "\n\n"
            return ""

        # Default: process children recursively
        else:
            result = []
            for child in elem.children:
                child_md = process_element(child)
                if child_md:
                    result.append(child_md)
            return "".join(result)

    # Process all top-level children
    markdown_parts = []

    # Handle both full documents and fragments
    if soup.body:
        # Full HTML document
        for child in soup.body.children:
            md = process_element(child)
            if md and md.strip():
                markdown_parts.append(md)
    else:
        # HTML fragment
        for child in soup.children:
            md = process_element(child)
            if md and md.strip():
                markdown_parts.append(md)

    markdown = "".join(markdown_parts)

    # Clean up excessive whitespace
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)  # Max 2 newlines
    markdown = re.sub(r" +", " ", markdown)  # Collapse spaces
    markdown = markdown.strip()

    return markdown

def html_title(html: str) -> str:
    try:
        s = BeautifulSoup(html or "", "lxml")
        t = s.find("title")
        return (t.get_text(strip=True) if t else "").strip()
    except Exception:
        return ""
