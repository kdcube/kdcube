# SPDX-License-Identifier: MIT

"""Two servers of two versions share one storage. A page comes from either one, and its files from either one.

Each version is deployed by the real deployment and served by the real routes; only the app and its settings are made up.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.app_deployment import coordinator
from kdcube_ai_app.apps.chat.proc.rest.integrations import asset_serving, integrations
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.infra.plugin import bundle_storage
from kdcube_ai_app.infra.plugin.bundle_loader import BundleInterfaceManifest, BundleSpec, UIWidgetSpec

T, P, APP = "tenant-a", "project-a", "app@1-0"
BUILD = ('echo built >> "{log}"; mkdir -p "$OUTDIR/assets" && V=$(cat page.txt) && echo "$V" > "$OUTDIR/assets/$V.js"'
         ' && echo "<html><head></head><body><script src=assets/$V.js></script></body></html>" > "$OUTDIR/index.html"')


class Servers:
    """One storage; ``deploy`` is a server of a version that starts, ``server`` says which one answers."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.source, self.storage, self.log = tmp_path / "source", tmp_path / "storage", tmp_path / "built.log"
        self.storage.mkdir()
        self.props = {"ui": {
            "main_view": {"src_folder": "main", "build_command": BUILD.format(log=self.log)},
            "widgets": {"list": {"src_folder": "list", "build_command": BUILD.format(log=self.log)}}}}
        self.entry = SimpleNamespace(id=APP, path=str(self.source), module="entrypoint", singleton=True, repo=None,
                                     ref=None, subdir=None, git_commit=None)
        self.server = ""

        async def props(**_):
            return self.props

        async def storage_root(**_):
            return self.storage

        async def registry(*_, **__):
            return SimpleNamespace(bundles={APP: self.entry})

        async def spec(**_):
            return BundleSpec(id=APP, path=str(self.source), module="entrypoint")

        def ready(**_):
            return SimpleNamespace(ready=True, desired_generation=self.server, serving_generation=None)

        monkeypatch.setattr(coordinator, "static_widget_deployment_enabled", lambda: True)
        monkeypatch.setattr(coordinator, "get_bundle_props_from_authority", props)
        monkeypatch.setattr(coordinator, "resolve_app_storage_root", storage_root)
        monkeypatch.setattr(coordinator, "get_settings", lambda: SimpleNamespace(PLATFORM=SimpleNamespace(
            APPLICATIONS=SimpleNamespace(
                BUNDLES_PRELOAD_LOCK_TTL_SECONDS=30, BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS=30))))
        monkeypatch.setattr(coordinator, "discover_bundle_interface_manifest", lambda *_, **__: BundleInterfaceManifest(
            bundle_id=APP, ui_widgets=(UIWidgetSpec(method_name="list", alias="list", icon={}),)))
        monkeypatch.setattr(integrations, "static_widget_delivery_mode", lambda: "deployed")
        monkeypatch.setattr(integrations, "_require_application_ready", ready)
        monkeypatch.setattr(integrations, "_resolve_path_scope", lambda **_: (T, P))
        monkeypatch.setattr(integrations, "_get_app_redis", lambda _request: object())
        monkeypatch.setattr(integrations, "load_registry", registry)
        monkeypatch.setattr(integrations, "store_read_bundle_props_from_authority", props)
        monkeypatch.setattr(integrations, "_endpoint_visible", lambda *_, **__: True)
        monkeypatch.setattr(integrations, "_resolve_bundle_spec_from_runtime", spec)
        monkeypatch.setattr(bundle_storage, "bundle_storage_dir", lambda **_: self.storage)
        monkeypatch.setattr(bundle_storage, "storage_for_spec", lambda **_: self.storage)

    async def deploy(self, version: str) -> None:
        for page in ("main", "list"):
            (self.source / page).mkdir(parents=True, exist_ok=True)
            (self.source / page / "page.txt").write_text(f"{page}-{version}")
        app = BaseEntrypoint.__new__(BaseEntrypoint)
        app.bundle_props, app.config = self.props, SimpleNamespace(
            ai_bundle_spec=SimpleNamespace(id=APP), log_level="ERROR")
        app.bundle_storage_root, app._bundle_root = lambda: self.storage, lambda: str(self.source)
        app._ui_build_owned_by_app_deployment = lambda: True
        app.logger = SimpleNamespace(log=lambda *_, **__: None)
        await coordinator._reconcile_static_surfaces(
            workflow=app, bundle_spec=self.entry, bundle_id=APP, tenant=T, project=P, descriptor_props=self.props,
            effective_props=self.props, storage_root=self.storage,
            logger=SimpleNamespace(log=lambda *_, **__: None),
            source_generation=coordinator.source_generation_for_spec(self.entry), source_identity={},
            application_generation=version, source_fingerprint=version,
            descriptor_props_hash=coordinator.props_fingerprint(self.props), lock_ttl=30)

    def builds(self) -> int:
        return len(self.log.read_text().split())

    async def ask(self, server: str, page: str, path: str) -> str:
        """What one server answers for a page or one of its files."""
        self.server = server
        request = Request({
            "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http", "path": "/", "raw_path": b"/",
            "query_string": b"", "headers": [], "server": ("t", 80), "client": ("c", 1),
            "app": SimpleNamespace(state=SimpleNamespace())})
        session = SimpleNamespace(roles=[], user_type="registered")
        if page == "main":
            answer = await integrations.serve_static_asset(T, P, APP, request, path=path, session=session)
        else:
            answer = await integrations._serve_static_widget_app(
                tenant=T, project=P, bundle_id=APP, widget_alias="list", widget_path=path, request=request,
                session=session)
        if hasattr(answer, "path"):
            return Path(answer.path).read_text().strip()
        return re.search(r"assets/[\w-]+\.js", bytes(answer.body).decode())[0]


@pytest.fixture
def servers(tmp_path, monkeypatch):
    return Servers(tmp_path, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["main", "list"])
async def test_both_versions_serve_their_pages_and_each_others_files(servers, page) -> None:
    await servers.deploy("old")
    await servers.deploy("new")
    for server in ("old", "new"):
        asset = await servers.ask(server, page, "index.html")
        assert asset == f"assets/{page}-{server}.js"
        for other in ("old", "new"):   # the next request may reach either one
            assert await servers.ask(other, page, asset) == f"{page}-{server}"


@pytest.mark.asyncio
async def test_the_way_back_builds_nothing(servers) -> None:
    for version in ("old", "new", "old"):
        await servers.deploy(version)
    assert servers.builds() == 4   # two pages, two versions
    assert await servers.ask("old", "main", "index.html") == "assets/main-old.js"


@pytest.mark.asyncio
async def test_a_version_that_was_never_deployed_is_not_given_anothers_page(servers) -> None:
    await servers.deploy("old")
    with pytest.raises(HTTPException) as refused:
        await servers.ask("unknown", "list", "index.html")
    assert refused.value.status_code == 503 and refused.value.detail["state"] == "widget_artifact_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["assets/../../../secret.js", "assets/nowhere.js", "../secret.js", "secret.js"])
async def test_only_files_of_the_pages_other_builds_are_found(servers, path) -> None:
    from kdcube_ai_app.infra.plugin import ui_pages

    await servers.deploy("old")
    (servers.storage / "secret.js").write_text("secret")
    (servers.storage / ".ui.pages" / "secret.js").write_text("secret")
    (servers.storage / ui_pages.current_pages(servers.storage)["main"] / "assets" / "link.js").symlink_to(
        servers.storage / "secret.js")
    (servers.storage / ui_pages.current_pages(servers.storage)["main"] / "assets" / "inside.js").symlink_to("main-old.js")
    assert ui_pages.asset_of_another_build(servers.storage, "main", path) is None
    assert ui_pages.asset_of_another_build(servers.storage, "main", "assets/link.js") is None
    assert ui_pages.asset_of_another_build(servers.storage, "main", "assets/inside.js") is None
    assert ui_pages.asset_of_another_build(servers.storage, "main", "assets/main-old.js") is not None


@pytest.mark.asyncio
async def test_the_asset_route_finds_the_other_builds_file(servers) -> None:
    from kdcube_ai_app.infra.plugin import ui_pages

    await servers.deploy("old")
    await servers.deploy("new")
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def fetch(name: str) -> tuple[int, bytes]:
        sent.clear()
        root = await integrations.built_page_root(servers.storage, page="main", application_generation="new")
        await asset_serving.AssetFileResponse(
            assets_dir=root / "assets", file_name=name, method="GET", cache_control="private, no-cache",
            max_in_flight=2,
            find_elsewhere=lambda: ui_pages.asset_of_another_build(servers.storage, "main", f"assets/{name}"),
        )({}, None, send)
        return sent[0]["status"], b"".join(one.get("body", b"") for one in sent[1:]).strip()

    assert await fetch("main-new.js") == (200, b"main-new")
    assert await fetch("main-old.js") == (200, b"main-old")
    assert (await fetch("nowhere.js"))[0] == 404
