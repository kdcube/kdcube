# SPDX-License-Identifier: MIT
"""Serve one registered build file (the ``ASSET`` route), or a plain 404.

Called from proc's gateway middleware after ``match_asset_route`` decided the request and the
gateway admitted it on the asset budget. The router never sees the request, so no catch-all
route runs for it: a miss is ``404 {"detail": "Not found"}``, never the site's ``index.html``
and never the widget's payload.

Order: the target's readiness and authorization (the site's ``platform_session`` check, or the
widget's sign-in, bundle and widget visibility checks) run before any file is touched. Then
``AssetFileResponse`` opens the file relative to the build's ``assets`` directory descriptor
(``O_NOFOLLOW`` on both), requires a regular file on the opened descriptor, streams that same
descriptor, and holds one of the process's in-flight slots from before the open until the last
byte is sent or the request is cancelled.

Caching: a private target's file is sent ``private, no-cache`` with a strong ``ETag``. The
browser may keep it, but revalidates on every use, and revalidation passes authorization again,
so a signed-out, changed or revoked account never reuses it. A public site's file keeps
``public, max-age=31536000, immutable``.
"""

from __future__ import annotations

import errno
import logging
import mimetypes
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from kdcube_ai_app.apps.middleware.asset_route import AssetRoute
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.infra.plugin import ui_pages

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
PRIVATE_CACHE_CONTROL = "private, no-cache"
PUBLIC_CACHE_CONTROL = "public, max-age=31536000, immutable"
_CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
}

# Responses in flight in this process (one event loop per process). Not an asyncio primitive: a slot
# is taken and returned synchronously, so a cancelled request can never leave it taken.
_in_flight = 0


def in_flight() -> int:
    return _in_flight


class AssetMiss(Exception):
    """No regular file of that name directly inside the build's assets directory."""


def _content_type(file_name: str) -> str:
    suffix = os.path.splitext(file_name)[1].lower()
    return _CONTENT_TYPES.get(suffix) or mimetypes.guess_type(file_name)[0] or "application/octet-stream"


def open_asset(assets_dir: Path, file_name: str) -> tuple[int, int, os.stat_result]:
    """Open ``assets_dir/file_name`` without following any link at either step.

    Returns ``(dir_fd, fd, stat)``; the caller closes both descriptors. Raises ``AssetMiss`` for a
    missing file, a symlink (``assets`` itself or the file), a directory, or anything not a regular
    file, checked on the opened descriptor, so the file served is the file checked.
    """
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        dir_fd = os.open(str(assets_dir), dir_flags)
    except OSError as exc:
        raise AssetMiss(f"assets directory unavailable: {errno.errorcode.get(exc.errno, exc.errno)}") from None
    try:
        fd = os.open(file_name, file_flags, dir_fd=dir_fd)
    except OSError as exc:
        os.close(dir_fd)
        raise AssetMiss(f"asset unavailable: {errno.errorcode.get(exc.errno, exc.errno)}") from None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        os.close(dir_fd)
        raise AssetMiss("asset unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        os.close(dir_fd)
        raise AssetMiss("asset is not a regular file")
    return dir_fd, fd, info


def _etag(info: os.stat_result) -> str:
    return f'"{info.st_size:x}-{info.st_mtime_ns:x}-{info.st_ino:x}"'


def _etag_matches(header: str, etag: str) -> bool:
    candidates = [item.strip() for item in str(header or "").split(",")]
    return "*" in candidates or etag in candidates or f"W/{etag}" in candidates


async def _send_simple(send: Any, status: int, body: bytes, headers: list[tuple[bytes, bytes]]) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _json_headers(extra: dict[str, str] | None = None) -> list[tuple[bytes, bytes]]:
    headers = {"content-type": "application/json", "cache-control": "no-store", **(extra or {})}
    return [(key.encode("latin-1"), value.encode("latin-1")) for key, value in headers.items()]


class AssetFileResponse:
    """An ASGI response that serves one build file from its assets directory, or a plain 404."""

    def __init__(
        self,
        *,
        assets_dir: Path,
        file_name: str,
        method: str,
        cache_control: str,
        max_in_flight: int,
        if_none_match: str = "",
        extra_headers: dict[str, str] | None = None,
        find_elsewhere: Callable[[], Path | None] | None = None,
    ) -> None:
        self.assets_dir = assets_dir
        # Where a file this build lacks may lie: the page can have come from a server of another version.
        self.find_elsewhere = find_elsewhere
        self.file_name = file_name
        self.method = method
        self.cache_control = cache_control
        self.max_in_flight = max(1, int(max_in_flight))
        self.if_none_match = if_none_match
        self.extra_headers = dict(extra_headers or {})
        # Read by the gateway middleware, which sets its own headers on the response it returns.
        self.headers: dict[str, str] = {}

    @property
    def shared_cacheable(self) -> bool:
        """A public file: any cache may store it and replay it to anyone, so it must carry nothing
        about the caller (no session, user type or instance header)."""
        return self.cache_control.startswith("public")

    def _headers(self, base: dict[str, str]) -> list[tuple[bytes, bytes]]:
        merged = {**self.extra_headers, **self.headers, **base}
        return [(key.lower().encode("latin-1"), str(value).encode("latin-1")) for key, value in merged.items()]

    def _open(self) -> tuple[int, int, os.stat_result]:
        try:
            return open_asset(self.assets_dir, self.file_name)
        except AssetMiss:
            found = self.find_elsewhere() if self.find_elsewhere is not None else None
            if found is None:
                raise
            return open_asset(found.parent, found.name)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        global _in_flight
        if _in_flight >= self.max_in_flight:
            await _send_simple(send, 503, b'{"detail":"Busy"}', self._headers(
                {"content-type": "application/json", "cache-control": "no-store", "retry-after": "1"}
            ))
            return
        _in_flight += 1
        dir_fd = fd = None
        try:
            try:
                dir_fd, fd, info = await anyio.to_thread.run_sync(self._open)
            except AssetMiss as miss:
                logger.debug("asset miss: file=%s reason=%s", self.file_name, miss)
                await _send_simple(send, 404, b'{"detail":"Not found"}', self._headers(
                    {"content-type": "application/json", "cache-control": "no-store"}
                ))
                return
            etag = _etag(info)
            common = {"cache-control": self.cache_control, "etag": etag, "x-content-type-options": "nosniff"}
            if self.if_none_match and _etag_matches(self.if_none_match, etag):
                await _send_simple(send, 304, b"", self._headers(common))
                return
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": self._headers({
                    **common,
                    "content-type": _content_type(self.file_name),
                    "content-length": str(info.st_size),
                }),
            })
            if self.method == "HEAD":
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            remaining = info.st_size
            ended = False
            while remaining > 0:
                chunk = await anyio.to_thread.run_sync(os.read, fd, min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                ended = remaining == 0
                await send({"type": "http.response.body", "body": chunk, "more_body": not ended})
            if not ended:
                # An empty file, or one that shrank while it was sent: the body always ends with a final frame.
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            for descriptor in (fd, dir_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
            _in_flight -= 1


def _is_anonymous(session: UserSession | None) -> bool:
    user_type = getattr(session, "user_type", UserType.ANONYMOUS)
    return session is None or str(getattr(user_type, "value", user_type)).lower() == UserType.ANONYMOUS.value


async def _site_build(request: Request, route: AssetRoute, session: UserSession) -> tuple[Any, bool]:
    from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations as rest
    from kdcube_ai_app.apps.chat.sdk.solutions.sites.registry import SiteRegistryError
    from kdcube_ai_app.infra.plugin.bundle_storage import storage_for_spec

    target = route.target
    try:
        catalog = await rest._application_site_catalog(request)
        if target.kind == "site_root":
            site = catalog.resolve(alias="", host=target.host)
        else:
            site = catalog.resolve(alias=target.site)
    except SiteRegistryError as exc:
        logger.error("Invalid application site registry: %s", exc)
        raise HTTPException(status_code=503, detail="Application site registry is invalid") from exc
    except Exception as exc:
        logger.exception("Failed to resolve application site for an asset")
        raise HTTPException(status_code=503, detail="Application site registry is unavailable") from exc
    if site is None or site.alias != target.site:
        if target.kind == "site_root":
            logger.warning("asset site_root host %s no longer resolves to site %s", target.host, target.site)
        raise HTTPException(status_code=404, detail="Not found")

    private = site.auth_mode == rest.SITE_AUTH_PLATFORM_SESSION
    if private and _is_anonymous(session):
        raise HTTPException(status_code=401, detail="User is required.")
    if site.target is None or not site.target.path:
        raise HTTPException(status_code=503, detail=f"Application site owner '{site.application_id}' is unavailable")
    readiness = rest._require_application_ready(
        tenant=catalog.tenant,
        project=catalog.project,
        application_id=site.application_id,
    )
    spec = rest.running_site_spec(catalog, site)
    storage_root = await anyio.to_thread.run_sync(
        lambda: storage_for_spec(spec=spec, tenant=catalog.tenant, project=catalog.project, ensure=False)
    )
    if not storage_root:
        raise HTTPException(status_code=404, detail="Not found")
    root = await rest.built_page_root(
        storage_root, page=ui_pages.MAIN_PAGE, application_generation=rest.serving_generation(readiness))
    return rest.WidgetBuildRoot(root, Path(storage_root), ui_pages.MAIN_PAGE), private


async def _widget_build(
    request: Request, route: AssetRoute, session: UserSession, *, tenant: str, project: str
) -> Any:
    from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations as rest

    if _is_anonymous(session):
        raise HTTPException(status_code=401, detail="User is required.")
    denial = rest.enforce_protected_widget_user(request, session)
    if denial is not None:
        # A browser-navigation redirect makes no sense for a file; the same denial, as a status.
        raise HTTPException(status_code=401, detail="User is required.")
    result = await rest._serve_static_widget_app(
        tenant=tenant,
        project=project,
        bundle_id=route.target.bundle,
        widget_alias=route.target.widget,
        widget_path="index.html",
        request=request,
        session=session,
        asset_root_only=True,
    )
    if not isinstance(result, rest.WidgetBuildRoot):
        # Not a static widget build (its payload is the app's own code), or no build: never a fallback.
        raise HTTPException(status_code=404, detail="Not found")
    return result


async def asset_response(
    request: Request,
    route: AssetRoute,
    session: UserSession,
    *,
    tenant: str,
    project: str,
    max_in_flight: int,
) -> AssetFileResponse | JSONResponse:
    """Authorize the route's target and return the response that serves its file.

    Raises ``HTTPException`` (401, 403, 404, 503) or ``ApplicationNotReadyError`` before any file is
    touched; the caller turns them into plain responses. Never returns HTML.
    """
    if route.target.kind in ("site", "site_root"):
        build, private = await _site_build(request, route, session)
    else:
        build = await _widget_build(request, route, session, tenant=tenant, project=project)
        private = True
    return AssetFileResponse(
        assets_dir=build.path / ui_pages.ASSETS_DIRNAME,
        file_name=route.file_name,
        method=route.method,
        cache_control=PRIVATE_CACHE_CONTROL if private else PUBLIC_CACHE_CONTROL,
        max_in_flight=max_in_flight,
        if_none_match=request.headers.get("if-none-match", "") if private else "",
        find_elsewhere=(
            lambda: ui_pages.asset_of_another_build(
                build.storage_root, build.page, f"{ui_pages.ASSETS_DIRNAME}/{route.file_name}")
        ) if build.storage_root is not None else None,
    )


__all__ = [
    "AssetFileResponse",
    "AssetMiss",
    "PRIVATE_CACHE_CONTROL",
    "PUBLIC_CACHE_CONTROL",
    "asset_response",
    "in_flight",
    "open_asset",
]
