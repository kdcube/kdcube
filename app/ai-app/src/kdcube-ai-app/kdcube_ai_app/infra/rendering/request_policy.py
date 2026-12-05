"""Request policy for pages the SDK renders in its headless browser.

Rendering tools (PNG, PDF, PPTX and the like) load agent- or user-written HTML,
Markdown and Mermaid into Chromium from a file:// page and capture the result.
That content may contain arbitrary markup, so the page must not be able to load
local files outside its own render directory or reach hosts other than the few
public CDNs the SDK's own templates use.

Every rendering browser context goes through ``new_render_context`` (or
``apply_render_request_policy`` on a context it created): each request the page
makes, its frames included, is checked by ``is_render_request_allowed`` and
aborted unless it is

- a ``data:``, ``blob:`` or ``about:`` URL;
- a ``file://`` path inside one of the context's allowed directories, after
  symlinks are resolved;
- an ``https`` request to a host in ``RENDER_CDN_HOSTS`` on the default port.

Service workers are blocked and WebSocket connections are closed.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional, Tuple
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

# Public CDNs that the SDK's own rendering templates and visualization output load
# scripts, styles and fonts from. Nothing else on the network is reachable.
RENDER_CDN_HOSTS = frozenset({
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdn.tailwindcss.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
})

_ALWAYS_ALLOWED_SCHEMES = frozenset({"data", "blob", "about"})


def _resolved(path: Path) -> Optional[Path]:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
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
    if scheme == "https":
        try:
            port = parts.port
        except ValueError:
            return False
        host = (parts.hostname or "").lower().rstrip(".")
        return host in RENDER_CDN_HOSTS and port in (None, 443)
    return False


async def apply_render_request_policy(context: Any, allowed_roots: Iterable[Path]) -> None:
    """Abort every request of ``context`` that the render policy does not allow."""

    roots = tuple(allowed_roots)

    async def _route(route: Any) -> None:
        url = route.request.url
        if is_render_request_allowed(url, roots):
            await route.continue_()
            return
        logger.info("render request policy: blocked a %s request", urlsplit(url).scheme or "unknown")
        await route.abort("blockedbyclient")

    await context.route("**/*", _route)

    route_web_socket = getattr(context, "route_web_socket", None)
    if route_web_socket is not None:
        async def _close_web_socket(ws: Any) -> None:
            await ws.close()

        await route_web_socket("**/*", _close_web_socket)


async def new_render_context(browser: Any, allowed_roots: Iterable[Path], **context_options: Any) -> Any:
    """A new browser context for rendering, with the request policy applied."""

    context_options.setdefault("service_workers", "block")
    context = await browser.new_context(**context_options)
    try:
        await apply_render_request_policy(context, allowed_roots)
    except Exception:
        await context.close()
        raise
    return context
