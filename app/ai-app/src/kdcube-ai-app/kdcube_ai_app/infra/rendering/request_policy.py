"""Request policy for pages the SDK renders in its headless browser.

Rendering tools (PNG, PDF, PPTX and the like) load agent- or user-written HTML,
Markdown and Mermaid into Chromium from a file:// page and capture the result.
That content may contain arbitrary markup, so the page must not be able to load
local files outside its own render directory or reach the network at all.

Every rendering browser context goes through ``new_render_context`` (or
``apply_render_request_policy`` on a context it created). Each request the page
makes, its frames included, is handled in this order:

- a request under ``VENDOR_ORIGIN`` is answered from the libraries bundled in
  ``vendor/`` (Mermaid, MathJax); the origin never resolves, so nothing leaves
  the host, and a path outside the bundle is refused;
- anything else is checked by ``is_render_request_allowed`` and aborted unless
  it is a ``data:``, ``blob:`` or ``about:`` URL, or a ``file://`` path inside
  one of the context's allowed directories after symlinks are resolved. The
  policy serves such a file itself, so the browser never reads a local file (it
  may run as a user without access to the render directory, ``unprivileged_browser``).

No network request is allowed. When a caller passes its own ``is_allowed`` that
admits ``http``/``https`` (tests do), the policy fetches those requests itself,
one redirect hop at a time, checking every target before it is requested and
refusing a chain longer than ``MAX_REDIRECT_HOPS``. Service workers are blocked
and WebSocket connections are closed.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

logger = logging.getLogger(__name__)

# Libraries bundled for rendering pages (see vendor/README.md), served under a reserved
# origin that never resolves: the policy answers these requests from VENDOR_DIR.
VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
VENDOR_ORIGIN = "https://kdcube-render-assets.invalid"
MERMAID_URL = f"{VENDOR_ORIGIN}/mermaid/11.3.0/mermaid.min.js"
MATHJAX_URL = f"{VENDOR_ORIGIN}/mathjax/3.2.2/es5/tex-chtml.js"

_VENDOR_CONTENT_TYPES = {
    ".js": "application/javascript",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".css": "text/css",
}

_ALWAYS_ALLOWED_SCHEMES = frozenset({"data", "blob", "about"})
_NETWORK_SCHEMES = frozenset({"http", "https"})
MAX_REDIRECT_HOPS = 10


def _resolved(path: Path) -> Optional[Path]:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return None


def _file_target(url: str) -> Optional[Path]:
    """The resolved local path a ``file://`` URL names."""

    try:
        return _resolved(Path(unquote(urlsplit(url).path)))
    except ValueError:
        return None


def render_roots(*candidates: Any, within: Any = None) -> Tuple[Path, ...]:
    """The resolved directories a render may read from.

    ``within``, when given, bounds every candidate: a candidate outside it (for
    example a caller-supplied base directory) is dropped rather than widening the
    policy. ``within`` itself is always included.
    """

    bound = _resolved(Path(within)) if within else None
    roots = [bound] if bound else []
    for candidate in candidates:
        if not candidate:
            continue
        resolved = _resolved(Path(candidate))
        if resolved is None:
            continue
        if bound is not None and resolved != bound and bound not in resolved.parents:
            logger.warning("render request policy: ignoring directory outside the output directory")
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def vendor_asset_path(url: str) -> Optional[Path]:
    """The bundled file a ``VENDOR_ORIGIN`` URL names, or ``None`` when it names none.

    The path is resolved and must stay inside ``VENDOR_DIR``; query strings and
    fragments are ignored.
    """

    if not url.startswith(VENDOR_ORIGIN + "/"):
        return None
    try:
        path = unquote(urlsplit(url).path).lstrip("/")
    except ValueError:
        return None
    target = _resolved(VENDOR_DIR / path)
    vendor = _resolved(VENDOR_DIR)
    if target is None or vendor is None or vendor not in target.parents or not target.is_file():
        return None
    return target


def is_render_request_allowed(url: str, allowed_roots: Iterable[Path]) -> bool:
    """Whether a rendering page may load ``url``."""

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme in _ALWAYS_ALLOWED_SCHEMES:
        return True
    if scheme == "file":
        if parts.netloc not in ("", "localhost"):
            return False
        target = _resolved(Path(unquote(parts.path)))
        if target is None:
            return False
        for root in allowed_roots:
            root_path = _resolved(Path(root))
            if root_path is not None and (target == root_path or root_path in target.parents):
                return True
        return False
    return False


async def apply_render_request_policy(
    context: Any,
    allowed_roots: Iterable[Path],
    *,
    is_allowed: Optional[Callable[[str], bool]] = None,
) -> None:
    """Abort every request of ``context`` that the render policy does not allow.

    ``is_allowed`` replaces the default decision (``is_render_request_allowed``
    with ``allowed_roots``); tests use it to allow a local server.
    """

    roots = tuple(allowed_roots)
    allowed = is_allowed or (lambda url: is_render_request_allowed(url, roots))

    async def _route(route: Any) -> None:
        url = route.request.url
        if url.startswith(VENDOR_ORIGIN + "/"):
            asset = vendor_asset_path(url)
            if asset is None:
                logger.info("render request policy: refused an unknown bundled asset")
                await route.abort("blockedbyclient")
                return
            await route.fulfill(
                path=str(asset),
                content_type=_VENDOR_CONTENT_TYPES.get(asset.suffix, "application/octet-stream"),
            )
            return
        if not allowed(url):
            logger.info("render request policy: blocked a %s request", urlsplit(url).scheme or "unknown")
            await route.abort("blockedbyclient")
            return
        scheme = (urlsplit(url).scheme or "").lower()
        if scheme == "file":
            # Served from here, by the Playwright driver: the browser itself may run as a
            # user that cannot read the render directory (unprivileged_browser), and it
            # never needs to read a local file.
            path = _file_target(url)
            if path is None or not path.is_file():
                await route.abort("filenotfound")
                return
            await route.fulfill(path=str(path))
            return
        if scheme not in _NETWORK_SCHEMES:
            await route.continue_()
            return
        # Follow redirects here, one hop at a time, so every target is checked before it
        # is requested; the browser itself would follow them without routing the hops.
        target = url
        for _ in range(MAX_REDIRECT_HOPS + 1):
            try:
                response = await route.fetch(url=target, max_redirects=0)
            except Exception:
                await route.abort("failed")
                return
            if not 300 <= response.status < 400:
                await route.fulfill(response=response)
                return
            location = response.headers.get("location")
            target = urljoin(target, location) if location else ""
            if not target or not allowed(target):
                logger.info("render request policy: blocked a redirect")
                await route.abort("blockedbyclient")
                return
        logger.info("render request policy: blocked a redirect chain longer than %d hops", MAX_REDIRECT_HOPS)
        await route.abort("blockedbyclient")

    await context.route("**/*", _route)

    route_web_socket = getattr(context, "route_web_socket", None)
    if route_web_socket is not None:
        async def _close_web_socket(ws: Any) -> None:
            await ws.close()

        await route_web_socket("**/*", _close_web_socket)


async def new_render_context(
    browser: Any,
    allowed_roots: Iterable[Path],
    *,
    is_allowed: Optional[Callable[[str], bool]] = None,
    **context_options: Any,
) -> Any:
    """A new browser context for rendering, with the request policy applied."""

    context_options.setdefault("service_workers", "block")
    context = await browser.new_context(**context_options)
    try:
        await apply_render_request_policy(context, allowed_roots, is_allowed=is_allowed)
    except Exception:
        await context.close()
        raise
    return context
