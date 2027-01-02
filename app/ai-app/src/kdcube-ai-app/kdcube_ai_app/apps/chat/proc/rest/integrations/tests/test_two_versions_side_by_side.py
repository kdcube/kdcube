# SPDX-License-Identifier: MIT

"""Two servers of two versions share one storage. A page comes from either one, and its files from either one.

Each version is deployed by the real deployment and served by the real routes; only the app and its settings are made up.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from kdcube_ai_app.apps.chat.proc.app_deployment import coordinator, storage
from kdcube_ai_app.apps.chat.proc.rest.integrations import asset_serving, integrations
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.entrypoint import BaseEntrypoint
from kdcube_ai_app.infra.plugin import bundle_storage, ui_pages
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
        monkeypatch.setattr(storage, "static_widget_deployment_enabled", lambda: True)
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
async def test_a_widget_served_without_its_deployment_finds_the_other_versions_files(servers, monkeypatch, tmp_path) -> None:
    await servers.deploy("old")
    await servers.deploy("new")
    spec = BundleSpec(id=APP, path=str(servers.source), module="entrypoint")
    manifest = coordinator.discover_bundle_interface_manifest()

    async def loaded(**_):
        return None

    async def applied(**_):
        return servers.props

    monkeypatch.setattr(integrations, "_load_bundle_workflow", loaded)
    monkeypatch.setattr(integrations, "_unpack_loaded_bundle_workflow", lambda _: (object(), spec, T, P, None))
    monkeypatch.setattr(integrations, "discover_bundle_interface_manifest", lambda *_, **__: manifest)
    monkeypatch.setattr(integrations, "_authoritative_bundle_props", lambda **_: servers.props)
    monkeypatch.setattr(integrations, "_apply_rest_bundle_props_to_workflow", applied)

    async def ask(server: str, path: str):
        return await integrations._serve_legacy_static_widget_app(
            tenant=T, project=P, bundle_id=APP, widget_alias="list", widget_path=path, generation=server,
            request=Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}),
            session=SimpleNamespace(roles=[], user_type="registered"))

    for server in ("old", "new"):
        assert f"list-{server}.js" in bytes((await ask(server, "index.html")).body).decode()
        for other in ("old", "new"):
            assert Path((await ask(server, f"assets/list-{other}.js")).path).read_text().strip() == f"list-{other}"
    # a link or a name that leads out of the built folder is still refused, and no other version's page is a way around it
    (tmp_path / "outside.js").write_text("outside")
    for folder in servers.storage.rglob("assets"):
        if (folder / "list-old.js").exists():
            (folder / "leak.js").symlink_to(tmp_path / "outside.js")
    for path in ("assets/leak.js", "assets/../../../../outside.js"):
        with pytest.raises(HTTPException) as refused:
            await ask("old", path)
        assert refused.value.status_code == 400
    assert "list-new.js" in bytes((await ask("new", "assets/leak.js")).body).decode()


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
    earlier_pages(servers)
    await servers.deploy("old")
    with pytest.raises(HTTPException) as refused:
        await servers.ask("unknown", "list", "index.html")
    assert refused.value.status_code == 503 and refused.value.detail["state"] == "widget_artifact_missing"
    with pytest.raises(HTTPException) as refused:
        await servers.ask("unknown", "main", "index.html")
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_a_page_whose_folder_is_gone_is_not_replaced_by_another_versions(servers) -> None:
    earlier_pages(servers)
    await servers.deploy("old")
    gone = servers.storage / ui_pages.current_pages(servers.storage)["main"]
    await servers.deploy("new")
    shutil.rmtree(gone)
    with pytest.raises(HTTPException) as refused:
        await servers.ask("old", "main", "index.html")
    assert refused.value.status_code == 503 and refused.value.detail["code"] == "main_view_artifact_missing"
    assert await servers.ask("new", "main", "index.html") == "assets/main-new.js"
    # The route for a site's files looks at the same folder.
    assert await storage.built_page_root(servers.storage, page="main", application_generation="old") == gone
    await servers.deploy("old")   # prepared again, it is there again
    assert await servers.ask("old", "main", "index.html") == "assets/main-old.js"


def earlier_pages(servers) -> Path:
    """What a server from before pages had folders of their own built."""
    for folder, name in (("ui", "main-earlier"), ("ui/widgets/list", "list-earlier")):
        (servers.storage / folder / "assets").mkdir(parents=True, exist_ok=True)
        (servers.storage / folder / "index.html").write_text(f"<script src=assets/{name}.js></script>")
        (servers.storage / folder / "assets" / f"{name}.js").write_text(name)
    return servers.storage / "ui"


@pytest.mark.asyncio
@pytest.mark.parametrize("links", [True, False], ids=["hard links", "no hard links"])
async def test_an_earlier_server_has_the_files_of_every_new_build(servers, monkeypatch, links) -> None:
    if not links:
        def refuse(*_, **__):
            raise PermissionError("this storage has no hard links")
        monkeypatch.setattr(ui_pages.os, "link", refuse)
    ui = earlier_pages(servers)
    await servers.deploy("one")
    await servers.deploy("two")
    for name in ("earlier", "one", "two"):
        assert (ui / "assets" / f"main-{name}.js").read_text().strip() == f"main-{name}"
        assert (ui / "widgets/list/assets" / f"list-{name}.js").read_text().strip() == f"list-{name}"
    assert "main-earlier" in (ui / "index.html").read_text()
    # A way back: the earlier server builds its pages anew and empties its folder. Then version two comes again.
    shutil.rmtree(ui)
    earlier_pages(servers)
    await servers.deploy("two")
    assert (ui / "assets/main-two.js").exists() and (ui / "widgets/list/assets/list-two.js").exists()


@pytest.mark.asyncio
async def test_a_file_of_the_earlier_server_is_never_replaced(servers) -> None:
    ui = earlier_pages(servers)
    (ui / "assets/main-one.js").write_text("its own")
    await servers.deploy("one")
    assert (ui / "assets/main-one.js").read_text() == "its own"
    for path in (servers.storage / ".ui.pages").rglob("*"):
        os.utime(path, (1, 1))
    ui_pages.publish_current(servers.storage, {})
    assert ui_pages.prune(servers.storage, ())
    assert (ui / "assets/main-one.js").read_text() == "its own"       # not ours, so it stays
    assert not (ui / "widgets/list/assets/list-one.js").exists()      # ours goes with its build
    assert (ui / "assets/main-earlier.js").exists()


@pytest.mark.asyncio
async def test_a_version_that_is_served_for_long_stays(servers) -> None:
    def days_pass() -> None:
        for path in servers.storage.rglob("*"):
            os.utime(path, (path.stat().st_mtime - 2 * 24 * 3600,) * 2)

    for version in ("serving", "unused"):
        await servers.deploy(version)
    for version in ("a", "b", "c", "d"):
        days_pass()
        await storage.renew_version(servers.storage, "serving")   # as its server does every hour
        await servers.deploy(version)
    assert await servers.ask("serving", "main", "index.html") == "assets/main-serving.js"
    assert await servers.ask("serving", "list", "index.html") == "assets/list-serving.js"
    assert await storage.load_deployment_manifest(servers.storage, "unused") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["page", "record"])
async def test_a_version_taken_into_use_during_the_clean_up_stays(servers, monkeypatch, kind) -> None:
    await servers.deploy("old")
    page = servers.storage / ui_pages.current_pages(servers.storage)["main"]
    for version in ("a", "b", "c"):
        await servers.deploy(version)
    record = storage.deployment_manifest_path(servers.storage, "old")
    for path in servers.storage.rglob("*"):
        os.utime(path, (time.time() - 2 * 24 * 3600,) * 2)
    wanted = page if kind == "page" else record
    rename = Path.rename

    def used_at_that_moment(self, target):
        if self == wanted:
            os.utime(self)
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", used_at_that_moment)
    await storage.keep_recent_versions(servers.storage, "c")
    assert wanted.exists()
    if kind == "record":
        assert await servers.ask("old", "main", "index.html") == "assets/main-old.js"
    assert not list(servers.storage.rglob(".removed.*"))


@pytest.mark.asyncio
async def test_no_linked_folder_is_searched(servers, tmp_path) -> None:
    await servers.deploy("old")
    outside = tmp_path / "outside"
    (outside / "assets").mkdir(parents=True)
    (outside / "assets/secret.js").write_text("secret")
    (servers.storage / ".ui.pages/main/linked").symlink_to(outside)
    (servers.storage / "ui").symlink_to(outside)
    assert ui_pages.asset_of_another_build(servers.storage, "main", "assets/secret.js") is None
    assert ui_pages.asset_of_another_build(servers.storage, "main", "assets/main-old.js") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["assets/../../../secret.js", "assets/nowhere.js", "../secret.js", "secret.js"])
async def test_only_files_of_the_pages_other_builds_are_found(servers, path) -> None:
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
