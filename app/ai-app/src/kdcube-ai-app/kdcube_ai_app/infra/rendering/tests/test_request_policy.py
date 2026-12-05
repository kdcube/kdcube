# SPDX-License-Identifier: MIT
"""The rendering request policy: what a rendered page may load.

Unit tests cover the decision itself. The browser tests (skipped when Chromium
is not installed) load pages that try to read a file outside their directory and
to reach a local HTTP server, through a policy-wrapped context and through the
rendering tools themselves, and check that neither gets through while the
page's own files still load.
"""

from __future__ import annotations

import http.server
import os
import threading
from pathlib import Path

import pytest

from kdcube_ai_app.infra.rendering.request_policy import (
    RENDER_CDN_HOSTS,
    is_render_request_allowed,
    new_render_context,
    render_roots,
)


# --------------------------------------------------------------------------- decision

def test_data_blob_and_about_urls_are_allowed(tmp_path):
    for url in ("data:text/html,<p>x</p>", "blob:null/1234", "about:blank"):
        assert is_render_request_allowed(url, [tmp_path])


def test_a_file_inside_the_render_directory_is_allowed(tmp_path):
    (tmp_path / "img").mkdir()
    target = tmp_path / "img" / "chart.png"
    target.write_bytes(b"x")
    assert is_render_request_allowed(target.as_uri(), [tmp_path])
    assert is_render_request_allowed(tmp_path.as_uri(), [tmp_path])


def test_a_file_outside_the_render_directory_is_refused(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    assert not is_render_request_allowed(outside.as_uri(), [root])
    assert not is_render_request_allowed("file:///etc/hostname", [root])
    # A path that climbs out with .. is judged where it lands, not where it starts.
    assert not is_render_request_allowed(f"file://{root}/../secret.txt", [root])
    # A sibling whose name only starts with the root's name is outside it.
    sibling = tmp_path / "out-other"
    sibling.mkdir()
    assert not is_render_request_allowed((sibling / "x").as_uri(), [root])


def test_a_symlink_out_of_the_render_directory_is_refused(tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (root / "link.txt").symlink_to(outside)
    assert not is_render_request_allowed((root / "link.txt").as_uri(), [root])


def test_a_file_url_with_a_remote_host_is_refused(tmp_path):
    assert not is_render_request_allowed("file://fileserver/share/x.png", [tmp_path])


def test_no_directory_means_no_files(tmp_path):
    target = tmp_path / "x.html"
    target.write_text("x")
    assert not is_render_request_allowed(target.as_uri(), [])


def test_only_https_to_the_listed_cdn_hosts_is_allowed():
    for host in RENDER_CDN_HOSTS:
        assert is_render_request_allowed(f"https://{host}/npm/mermaid@10/dist/mermaid.min.js", [])
    for url in (
        "http://cdn.jsdelivr.net/npm/mermaid",          # plain http
        "https://cdn.jsdelivr.net:8443/npm/mermaid",    # another port
        "https://example.com/script.js",                # an unlisted host
        "https://cdn.jsdelivr.net.example.com/x.js",    # a listed name as a prefix
        "http://127.0.0.1:8080/",                       # loopback
        "http://localhost/",
        "https://169.254.169.254/latest/meta-data/",    # link-local
        "http://10.0.0.5/internal",                     # private range
        "ws://127.0.0.1:9222/devtools",                 # other schemes
        "ftp://example.com/x",
        "chrome://settings",
    ):
        assert not is_render_request_allowed(url, []), url


def test_render_roots_never_widen_past_the_output_directory(tmp_path):
    outdir = tmp_path / "out"
    (outdir / "turn" / "files").mkdir(parents=True)
    inside = outdir / "turn" / "files"
    assert render_roots(inside, within=outdir) == (outdir.resolve(), inside.resolve())
    # A caller-supplied base directory outside the output directory is dropped.
    assert render_roots("/", within=outdir) == (outdir.resolve(),)
    assert render_roots(tmp_path, within=outdir) == (outdir.resolve(),)
    assert render_roots(None, "", within=outdir) == (outdir.resolve(),)


# --------------------------------------------------------------------------- browser

class _Hits(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self):  # noqa: N802 - http.server API
        type(self).hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.end_headers()
        self.wfile.write(_RED_PNG)

    def log_message(self, *args):
        pass


# A small opaque red PNG: if it ever appears in a capture, a blocked load got through.
def _red_png(size: int = 8) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xff\x00\x00" * size for _ in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


_RED_PNG = _red_png()


@pytest.fixture
def local_server():
    _Hits.hits = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Hits)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", _Hits.hits
    finally:
        server.shutdown()


@pytest.fixture
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    async with playwright_api.async_playwright() as p:
        try:
            chromium = await p.chromium.launch(headless=True)
        except Exception as exc:  # no browser installed on this host
            pytest.skip(f"Chromium is not available: {type(exc).__name__}")
        try:
            yield chromium
        finally:
            await chromium.close()


def _probe_page(root: Path, outside: Path, server: str) -> Path:
    (root / "own.png").write_bytes(_RED_PNG)
    page = root / "page.html"
    page.write_text(f"""<!doctype html><html><body>
<img id="own" src="own.png">
<iframe id="outside-frame" src="{outside.as_uri()}"></iframe>
<img id="outside-img" src="{outside.as_uri()}">
<img id="server-img" src="{server}/img">
<script>fetch("{server}/fetch").catch(() => {{}});</script>
</body></html>""")
    return page


@pytest.mark.asyncio
async def test_a_policy_context_loads_its_own_files_and_nothing_outside(browser, local_server, tmp_path):
    server, hits = local_server
    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "secret.png"
    outside.write_bytes(_RED_PNG)
    page_path = _probe_page(root, outside, server)

    context = await new_render_context(browser, render_roots(root))
    try:
        page = await context.new_page()
        await page.goto(page_path.as_uri(), wait_until="load")
        await page.wait_for_timeout(500)
        loaded = await page.evaluate(
            "(ids) => ids.map(id => document.getElementById(id).naturalWidth > 0)",
            ["own", "outside-img", "server-img"],
        )
        frame_urls = [frame.url for frame in page.frames]
    finally:
        await context.close()

    assert loaded == [True, False, False]
    assert hits == []
    assert outside.as_uri() not in frame_urls


def _red_pixels(png_path: Path) -> int:
    image_module = pytest.importorskip("PIL.Image")
    with image_module.open(png_path) as image:
        rgb = image.convert("RGB")
        return sum(1 for r, g, b in rgb.getdata() if r > 200 and g < 60 and b < 60)


@pytest.fixture
def render_dirs(tmp_path, monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.runtime.run_ctx import OUTDIR_CV, WORKDIR_CV
    from kdcube_ai_app.apps.chat.sdk.runtime.workdir_discovery import resolve_output_dir

    runtime_out = tmp_path / "out"
    workdir = tmp_path / "work"
    runtime_out.mkdir()
    workdir.mkdir()
    monkeypatch.setenv("OUTPUT_DIR", str(runtime_out))
    monkeypatch.setenv("WORKDIR", str(workdir))
    out_token = OUTDIR_CV.set(str(runtime_out))
    work_token = WORKDIR_CV.set(str(workdir))
    try:
        # The artifact root the tools write to (a runtime "out" maps to "out/workdir").
        yield tmp_path, resolve_output_dir()
    finally:
        OUTDIR_CV.reset(out_token)
        WORKDIR_CV.reset(work_token)


@pytest.fixture
async def shared_browser_closed_after():
    # The tools share one module-level browser; each test runs in its own event loop,
    # so the browser is closed after each test rather than carried into the next loop.
    from kdcube_ai_app.infra.rendering.shared_browser import close_shared_browser

    yield
    await close_shared_browser()


def _hostile_html(outside: Path, server: str) -> str:
    return (
        f'<div style="background:white;padding:8px">'
        f'<img src="{outside.as_uri()}" width="200" height="200">'
        f'<iframe src="{outside.as_uri()}" width="200" height="200"></iframe>'
        f'<img src="{server}/png-img" width="200" height="200">'
        f"</div>"
    )


@pytest.mark.asyncio
async def test_write_png_html_cannot_read_outside_files_or_reach_local_http(browser, local_server, render_dirs, shared_browser_closed_after):
    from kdcube_ai_app.apps.chat.sdk.tools.rendering_tools import RenderingTools

    server, hits = local_server
    tmp_path, outdir = render_dirs
    outside = tmp_path / "secret.png"
    outside.write_bytes(_RED_PNG)

    result = await RenderingTools().write_png(
        path="probe.png",
        content=_hostile_html(outside, server),
        format="html",
        base_dir=str(tmp_path),   # outside the output directory: must not widen the policy
        render_delay_ms=300,
        width=800,
        height=600,
    )

    assert result.get("ok") is True, result
    assert hits == []
    assert _red_pixels(outdir / "probe.png") == 0


@pytest.mark.asyncio
async def test_write_pdf_html_cannot_reach_local_http(browser, local_server, render_dirs, shared_browser_closed_after):
    from kdcube_ai_app.apps.chat.sdk.tools.rendering_tools import RenderingTools

    server, hits = local_server
    tmp_path, outdir = render_dirs
    outside = tmp_path / "secret.png"
    outside.write_bytes(_RED_PNG)

    result = await RenderingTools().write_pdf(
        path="probe.pdf",
        content=_hostile_html(outside, server),
        format="html",
    )

    assert result.get("ok") is True, result
    assert (outdir / "probe.pdf").exists()
    assert hits == []


def test_rendering_mermaid_is_strict_and_a_caller_config_cannot_relax_it():
    source = (Path(__file__).resolve().parents[3] / "apps/chat/sdk/tools/rendering_tools.py").read_text()
    assert "securityLevel: 'loose'" not in source
    assert '"securityLevel": "loose"' not in source
    # write_png applies the caller's mermaid_config, then forces the level back to strict.
    merge = source.index("mermaid_cfg.update(user_cfg)")
    assert source.index('mermaid_cfg["securityLevel"] = "strict"', merge) > merge
