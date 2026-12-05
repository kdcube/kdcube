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
import re
import socket
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from kdcube_ai_app.infra.rendering.request_policy import (
    MATHJAX_URL,
    MAX_REDIRECT_HOPS,
    MERMAID_URL,
    VENDOR_DIR,
    VENDOR_ORIGIN,
    is_render_request_allowed,
    new_render_context,
    render_roots,
    vendor_asset_path,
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
    # The path is inside the root, so only the host check refuses it.
    (tmp_path / "x.png").write_bytes(b"x")
    assert is_render_request_allowed(f"file://{tmp_path}/x.png", [tmp_path])
    assert is_render_request_allowed(f"file://localhost{tmp_path}/x.png", [tmp_path])
    assert not is_render_request_allowed(f"file://fileserver{tmp_path}/x.png", [tmp_path])


def test_no_directory_means_no_files(tmp_path):
    target = tmp_path / "x.html"
    target.write_text("x")
    assert not is_render_request_allowed(target.as_uri(), [])


def test_no_network_url_is_allowed():
    for url in (
        "https://cdn.jsdelivr.net/npm/mermaid@11.3.0/dist/mermaid.min.js",  # the former CDN allowlist
        "https://unpkg.com/react@18/umd/react.production.min.js",
        "https://cdn.tailwindcss.com",
        "https://fonts.googleapis.com/css2?family=Inter",
        "https://fonts.gstatic.com/s/inter/v1/x.woff2",
        "https://example.com/script.js",
        "http://127.0.0.1:8080/",                       # loopback
        "http://localhost/",
        "https://169.254.169.254/latest/meta-data/",    # link-local
        "http://10.0.0.5/internal",                     # private range
        "ws://127.0.0.1:9222/devtools",                 # other schemes
        "ftp://example.com/x",
        "chrome://settings",
        f"{VENDOR_ORIGIN}/mermaid/11.3.0/mermaid.min.js",  # bundled assets are served, never allowed out
    ):
        assert not is_render_request_allowed(url, []), url


def test_bundled_assets_map_to_files_inside_the_vendor_folder():
    assert vendor_asset_path(MERMAID_URL) == (VENDOR_DIR / "mermaid/11.3.0/mermaid.min.js").resolve()
    assert vendor_asset_path(MATHJAX_URL) == (VENDOR_DIR / "mathjax/3.2.2/es5/tex-chtml.js").resolve()
    font = f"{VENDOR_ORIGIN}/mathjax/3.2.2/es5/output/chtml/fonts/woff-v2/MathJax_Zero.woff"
    assert vendor_asset_path(font) is not None
    assert vendor_asset_path(MERMAID_URL + "?v=1#x") == vendor_asset_path(MERMAID_URL)
    for url in (
        f"{VENDOR_ORIGIN}/mermaid/11.3.0/missing.js",           # not bundled
        f"{VENDOR_ORIGIN}/../request_policy.py",                # climbs out
        f"{VENDOR_ORIGIN}/mermaid/11.3.0/%2e%2e/%2e%2e/../request_policy.py",
        f"{VENDOR_ORIGIN}/mermaid",                             # a directory
        f"{VENDOR_ORIGIN}.example.com/mermaid/11.3.0/mermaid.min.js",  # a look-alike origin
        "https://cdn.jsdelivr.net/npm/mermaid@11.3.0/dist/mermaid.min.js",
    ):
        assert vendor_asset_path(url) is None, url


def test_bundled_libraries_ship_with_their_licenses():
    for folder in ("mermaid/11.3.0", "mathjax/3.2.2"):
        assert (VENDOR_DIR / folder / "LICENSE").is_file(), folder
    assert "MIT" in (VENDOR_DIR / "mermaid/11.3.0/LICENSE").read_text()
    assert "Apache License" in (VENDOR_DIR / "mathjax/3.2.2/LICENSE").read_text()
    assert len(list((VENDOR_DIR / "mathjax/3.2.2/es5/output/chtml/fonts/woff-v2").glob("*.woff"))) == 23
    assert len(list((VENDOR_DIR / "mathjax/3.2.2/es5/input/tex/extensions").glob("*.js"))) == 35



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


def _blue_png(size: int = 12) -> bytes:
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\x00\x00\xff" * size for _ in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


_BLUE_PNG = _blue_png()


class _Site(http.server.BaseHTTPRequestHandler):
    """A local site with redirect chains, a page and a service worker script."""

    hits: list[str] = []

    def do_GET(self):  # noqa: N802 - http.server API
        type(self).hits.append(self.path)
        redirects = {"/good": "/ok", "/hop1": "/hop2", "/hop2": "/secret"}
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        if self.path.startswith("/loop/"):
            self.send_response(302)
            self.send_header("Location", f"/loop/{int(self.path.rsplit('/', 1)[1]) + 1}")
            self.end_headers()
            return
        kinds = {"/page": "text/html", "/sw.js": "application/javascript"}
        self.send_response(200)
        self.send_header("Content-Type", kinds.get(self.path, "text/plain"))
        self.end_headers()
        body = {"/page": b"<!doctype html><html><body>page</body></html>",
                "/sw.js": b"self.addEventListener('fetch', () => {});"}.get(self.path, b"ok")
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def local_site():
    _Site.hits = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Site)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, _Site.hits
    finally:
        server.shutdown()


def _allow_paths(port: int, *prefixes: str):
    """A test decision that allows only the given paths on the local site."""

    def allowed(url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob", "about"):
            return True
        return parts.hostname == "127.0.0.1" and parts.port == port and parts.path.startswith(prefixes)

    return allowed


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
async def test_a_rendered_page_draws_mermaid_from_the_bundled_library(browser, tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    page_path = root / "m.html"
    page_path.write_text(f'''<!doctype html><html><body><div id="out"></div>
<script src="{MERMAID_URL}"></script>
<script>
  window.__done = (async () => {{
    mermaid.initialize({{startOnLoad: false, securityLevel: "strict"}});
    const r = await mermaid.render("d1", "flowchart LR\\n  A --> B");
    document.getElementById("out").innerHTML = r.svg;
    return "ok";
  }})().catch(e => "error: " + e);
</script></body></html>''')
    failed = []
    context = await new_render_context(browser, render_roots(root))
    try:
        page = await context.new_page()
        page.on("requestfailed", lambda request: failed.append(request.url))
        await page.goto(page_path.as_uri(), wait_until="load")
        result = await page.evaluate("window.__done")
        nodes = await page.evaluate("document.querySelectorAll('#out svg .node').length")
    finally:
        await context.close()

    assert result == "ok"
    assert nodes == 2
    assert failed == []


@pytest.mark.asyncio
async def test_a_rendered_page_typesets_math_with_the_bundled_mathjax_and_its_fonts(browser, tmp_path):
    root = tmp_path / "out"
    root.mkdir()
    page_path = root / "math.html"
    page_path.write_text(f'''<!doctype html><html><body><p id="m">\\(x^2 + \\sqrt{{y}}\\)</p>
<script src="{MATHJAX_URL}"></script></body></html>''')
    failed, fonts = [], []
    context = await new_render_context(browser, render_roots(root))
    try:
        page = await context.new_page()
        page.on("requestfailed", lambda request: failed.append(request.url))
        page.on("requestfinished", lambda request: fonts.append(request.url) if request.url.endswith(".woff") else None)
        await page.goto(page_path.as_uri(), wait_until="load")
        await page.wait_for_function("window.MathJax && MathJax.startup && MathJax.startup.promise", timeout=20000)
        await page.evaluate("MathJax.startup.promise")
        await page.evaluate("document.fonts.ready.then(() => true)")
        containers = await page.evaluate("document.querySelectorAll('mjx-container').length")
        # A cross-origin web font is used only when its response allows the page's origin.
        loaded_faces = await page.evaluate(
            "[...document.fonts].filter(f => f.family.includes('MJX') && f.status === 'loaded').length"
        )
    finally:
        await context.close()

    assert containers == 1
    assert failed == []
    assert fonts and all(url.startswith(VENDOR_ORIGIN + "/mathjax/3.2.2/") for url in fonts)
    assert loaded_faces > 0


@pytest.mark.asyncio
async def test_tex_extensions_that_mathjax_loads_on_demand_are_bundled(browser, tmp_path):
    # These macros make MathJax fetch an extension from input/tex/extensions/ when first used;
    # if one is missing, startup fails and no formula on the page is typeset.
    formulas = [
        r"x^2 + \sqrt{y}",
        r"\boldsymbol{v}",
        r"\cancel{y}",
        r"\ce{H2O}",
        r"\color{red}{z}",
        r"\bbox[yellow]{w}",
        r"\require{physics} \dv{f}{x}",
    ]
    root = tmp_path / "out"
    root.mkdir()
    body = "".join(f"<p>\\({f}\\)</p>" for f in formulas)
    (root / "ext.html").write_text(f'<!doctype html><html><body>{body}<script src="{MATHJAX_URL}"></script></body></html>')
    failed, extensions = [], []
    context = await new_render_context(browser, render_roots(root))
    try:
        page = await context.new_page()
        page.on("requestfailed", lambda request: failed.append(request.url))
        page.on("requestfinished", lambda request: extensions.append(request.url.rsplit("/", 1)[-1])
                if "/input/tex/extensions/" in request.url else None)
        await page.goto((root / "ext.html").as_uri(), wait_until="load")
        await page.wait_for_function("window.MathJax && MathJax.startup && MathJax.startup.promise", timeout=20000)
        outcome = await page.evaluate("MathJax.startup.promise.then(() => 'ok', e => 'error: ' + e)")
        containers = await page.evaluate("document.querySelectorAll('mjx-container').length")
        errors = await page.evaluate("document.querySelectorAll('mjx-merror').length")
    finally:
        await context.close()

    assert outcome == "ok"
    assert failed == []
    assert containers == len(formulas)
    assert errors == 0
    assert {"boldsymbol.js", "cancel.js", "mhchem.js", "color.js", "bbox.js", "physics.js"} <= set(extensions)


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


@pytest.mark.asyncio
async def test_every_redirect_hop_is_checked_before_it_is_requested(browser, local_site):
    port, hits = local_site
    base = f"http://127.0.0.1:{port}"
    # /good -> /ok is allowed; /hop1 -> /hop2 -> /secret is refused at its last hop.
    context = await new_render_context(
        browser, (), is_allowed=_allow_paths(port, "/page", "/good", "/ok", "/hop1", "/hop2"),
    )
    try:
        page = await context.new_page()
        await page.goto(f"{base}/page")
        results = await page.evaluate("""async (base) => {
            const out = {};
            for (const p of ['/good', '/hop1']) {
                try { const r = await fetch(base + p); out[p] = r.status + ' ' + (await r.text()); }
                catch (e) { out[p] = 'blocked'; }
            }
            return out;
        }""", base)
    finally:
        await context.close()

    assert results == {"/good": "200 ok", "/hop1": "blocked"}
    assert "/ok" in hits
    assert "/hop2" in hits          # the second hop was fetched by the policy and checked
    assert "/secret" not in hits    # the refused hop was never requested


@pytest.mark.asyncio
async def test_a_redirect_chain_longer_than_the_limit_is_refused(browser, local_site):
    port, hits = local_site
    base = f"http://127.0.0.1:{port}"
    context = await new_render_context(browser, (), is_allowed=_allow_paths(port, "/page", "/loop/"))
    try:
        page = await context.new_page()
        await page.goto(f"{base}/page")
        result = await page.evaluate(
            "async (url) => { try { await fetch(url); return 'loaded'; } catch (e) { return 'blocked'; } }",
            f"{base}/loop/0",
        )
    finally:
        await context.close()

    assert result == "blocked"
    assert len([h for h in hits if h.startswith("/loop/")]) == MAX_REDIRECT_HOPS + 1


@pytest.mark.asyncio
async def test_a_rendered_page_cannot_register_a_service_worker(browser, local_site):
    port, hits = local_site
    base = f"http://127.0.0.1:{port}"
    # The page and the worker script are both allowed: only the context's block stops it.
    context = await new_render_context(browser, (), is_allowed=_allow_paths(port, "/page", "/sw.js"))
    try:
        page = await context.new_page()
        await page.goto(f"{base}/page")
        result = await page.evaluate("""async () => {
            try {
                const reg = await navigator.serviceWorker.register('/sw.js');
                await new Promise(r => setTimeout(r, 800));
                return (reg.active || reg.installing || reg.waiting) ? 'registered' : 'none';
            } catch (e) { return 'refused'; }
        }""")
        workers = len(context.service_workers)
    finally:
        await context.close()

    assert result == "refused"
    assert workers == 0
    assert "/sw.js" not in hits


@pytest.mark.asyncio
async def test_a_rendered_page_cannot_open_a_websocket(browser, tmp_path):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    accepted = []

    def accept_loop():
        while True:
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            accepted.append(conn)

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    root = tmp_path / "out"
    root.mkdir()
    page_path = root / "ws.html"
    page_path.write_text(
        f'<script>window.__ws = new WebSocket("ws://127.0.0.1:{port}/");'
        f'window.__ws.onerror = () => {{ window.__wsState = "error"; }};'
        f'window.__ws.onclose = () => {{ window.__wsState = window.__wsState || "closed"; }};</script>'
    )
    context = await new_render_context(browser, render_roots(root))
    try:
        page = await context.new_page()
        await page.goto(page_path.as_uri())
        await page.wait_for_timeout(800)
        state = await page.evaluate("window.__ws.readyState")
    finally:
        await context.close()
        listener.close()
        for conn in accepted:
            conn.close()

    assert accepted == []
    assert state != 1  # never OPEN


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


def _recording(module, monkeypatch):
    """Wrap ``module.new_render_context`` and record the directories each context is given."""

    calls: list[tuple] = []
    original = module.new_render_context

    async def wrapper(browser, allowed_roots, **kwargs):
        calls.append(tuple(allowed_roots))
        return await original(browser, allowed_roots, **kwargs)

    monkeypatch.setattr(module, "new_render_context", wrapper)
    return calls


@pytest.mark.asyncio
async def test_write_pdf_html_cannot_read_outside_files_or_reach_local_http(
    browser, local_server, render_dirs, shared_browser_closed_after, monkeypatch,
):
    from kdcube_ai_app.apps.chat.sdk.tools import md2pdf_async
    from kdcube_ai_app.apps.chat.sdk.tools.rendering_tools import RenderingTools

    server, hits = local_server
    tmp_path, outdir = render_dirs
    outside = tmp_path / "secret.png"
    outside.write_bytes(_BLUE_PNG)
    (outdir / "own.png").write_bytes(_RED_PNG)
    calls = _recording(md2pdf_async, monkeypatch)

    result = await RenderingTools().write_pdf(
        path="probe.pdf",
        content='<img src="own.png" width="120" height="120">' + _hostile_html(outside, server),
        format="html",
    )

    assert result.get("ok") is True, result
    pdf = (outdir / "probe.pdf").read_bytes()
    assert hits == []
    # The page's own 8x8 image is embedded; the outside 12x12 file is not (a blocked <img>
    # shows Chromium's broken-image icon, which is why images are told apart by size).
    images = re.findall(rb"/Subtype /Image\s*/Width (\d+)\s*/Height (\d+)", pdf)
    assert (b"8", b"8") in images
    assert (b"12", b"12") not in images
    # The PDF context may read only inside the output directory.
    assert calls and all(
        root == outdir.resolve() or outdir.resolve() in root.parents for roots in calls for root in roots
    )


@pytest.mark.asyncio
async def test_write_png_mermaid_svg_context_reads_no_files(browser, render_dirs, shared_browser_closed_after, monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.tools import rendering_tools
    from kdcube_ai_app.apps.chat.sdk.tools.rendering_tools import RenderingTools

    calls = _recording(rendering_tools, monkeypatch)
    result = await RenderingTools().write_png(
        path="m.png", content="flowchart LR\n  A --> B", format="mermaid", width=800, height=600,
        fit="viewport", full_page=False,   # the path that screenshots the serialized SVG
    )
    assert result.get("ok") is True, result   # Mermaid is bundled, so this runs without network
    assert len(calls) == 2
    # The page context reads the output directory; the serialized-SVG context reads no files at all.
    _, outdir = render_dirs
    assert calls[0] == (outdir.resolve(),)
    assert calls[1] == ()


def test_the_svg_context_is_given_no_directories():
    # Structural counterpart of the test above.
    source = (Path(__file__).resolve().parents[3] / "apps/chat/sdk/tools/rendering_tools.py").read_text()
    call = source.index("png_context = await new_render_context(")
    assert source[call:call + 200].split("\n")[1:3] == ["                        conv._browser,", "                        (),"]


def test_rendering_mermaid_is_strict_and_a_caller_config_cannot_relax_it():
    source = (Path(__file__).resolve().parents[3] / "apps/chat/sdk/tools/rendering_tools.py").read_text()
    assert "securityLevel: 'loose'" not in source
    assert '"securityLevel": "loose"' not in source
    # write_png applies the caller's mermaid_config, then forces the level back to strict.
    merge = source.index("mermaid_cfg.update(user_cfg)")
    assert source.index('mermaid_cfg["securityLevel"] = "strict"', merge) > merge
