"""Execute upload methods with real slot storage and signed-token verification."""
import ast
import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations import file_staging as staging
from kdcube_ai_app.storage.storage import StorageUnavailableError
from kdcube_ai_app.apps.chat.sdk.solutions.conversation.download_links import mint_file_download_token, verify_file_download_token


BUNDLE = Path(__file__).resolve().parents[1]
SECRET = "fixture-upload-signing-secret"
OWNER = SimpleNamespace(user_id="user-a", tenant="tenant-a", project="project-a")


def upload_methods(tmp_path):
    # Exercise the actual method bodies with host ports supplied explicitly.
    # The full app's heavy startup graph is outside this storage contract test.
    source = BUNDLE / "entrypoint.py"
    tree = ast.parse(source.read_text())
    entry = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "KDCubeServicesEntrypoint")
    names = {"_integration_upload_slot", "integration_file_upload", "_provider_fetch_origin", "_provider_fetch_url", "_provider_fetch_ttl_seconds"}
    methods = [n for n in entry.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert len(methods) == 5
    for method in methods:
        method.decorator_list = []
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *methods], type_ignores=[]))
    namespace = {
        "get_public_base_url": lambda: "https://runtime.example",
        "connection_hub_public_base_url": lambda: "",
        "kdcube_runtime_local_base": lambda: "http://127.0.0.1:8020",
        "PROVIDER_FETCH_CONFIG_PREFIX": "integrations.provider_fetch",
        "new_staged_ref": staging.new_staged_ref,
        "create_slot": getattr(staging, "create_slot", None),
        "delete_staged": staging.delete_staged,
        "save_staged": staging.save_staged,
        "create_slot_a": getattr(staging, "create_slot_a", None),
        "delete_staged_a": getattr(staging, "delete_staged_a", None),
        "save_staged_a": getattr(staging, "save_staged_a", None),
        "StorageUnavailableError": StorageUnavailableError,
        "staging_root": staging.staging_root,
        "MAX_STAGED_FILE_BYTES": staging.MAX_STAGED_FILE_BYTES,
        "STAGED_TTL_SECONDS": staging.STAGED_TTL_SECONDS,
        "mint_file_download_token": mint_file_download_token,
        "verify_file_download_token": verify_file_download_token,
        "bundle_operation_url": lambda **kw: "https://runtime.example/upload?" + urlencode(kw["query"]),
        "LOGGER": logging.getLogger(__name__),
        "CONV_FILE_DOWNLOAD_SECRET_KEY": "fixture-signing-reference",
    }
    exec(compile(module, str(source), "exec"), namespace)
    async def secret():
        return SECRET
    app = SimpleNamespace(settings=SimpleNamespace(STORAGE_PATH=str(tmp_path)), _conv_download_secret=secret, _named_services_bundle_id=lambda: "services",
                          bundle_prop=lambda key, default=None: default)
    app._provider_fetch_origin = lambda: namespace["_provider_fetch_origin"](app)
    app._provider_fetch_ttl_seconds = lambda: namespace["_provider_fetch_ttl_seconds"](app)
    return app, namespace


def request(*chunks):
    received = []

    async def stream():
        for chunk in chunks:
            received.append(chunk)
            yield chunk

    async def body():
        return b"".join([chunk async for chunk in stream()])

    return SimpleNamespace(query_params={}, body=body, stream=stream, received=received)


def test_upload_token_carries_only_reference_expiry_and_version(tmp_path):
    app, methods = upload_methods(tmp_path)
    slot = asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png", "user_id": "untrusted"}))
    assert slot is not None
    token = parse_qs(urlparse(slot["upload_url"]).query)["upload_token"][0]
    claims = verify_file_download_token(SECRET, token, fi_ref=slot["staged_ref"], require_user_scope=False, writes=True)
    assert set(claims) == {"fi_ref", "exp", "v", "use"}
    identity, _ = staging.parse_staged_ref(slot["staged_ref"])
    record = json.loads((staging.staging_root(str(tmp_path)) / identity / ".owner.json").read_text())
    assert (record["user"], record["tenant"], record["project"]) == (OWNER.user_id, OWNER.tenant, OWNER.project)


@pytest.mark.parametrize("setting, hub, expected", [
    ("https://set.example/", "https://hub.example", "https://set.example"),
    ("", "https://hub.example", "https://hub.example"),
])
def test_a_call_from_inside_this_machine_gives_addresses_that_are_reached_from_outside(tmp_path, monkeypatch, setting, hub, expected):
    """The caller may be another app of this process: its request names an address nobody outside can reach."""
    from connection_hub.delegated_to_kdcube import public_base
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_urls import bundle_operation_url

    monkeypatch.setattr(public_base, "_public_base_url", hub)
    app, methods = upload_methods(tmp_path)
    methods.update(get_public_base_url=lambda: "http://127.0.0.1:8020", bundle_operation_url=bundle_operation_url,
                   connection_hub_public_base_url=public_base.connection_hub_public_base_url)
    app.bundle_prop = lambda key, default=None: setting if key.endswith(".public_base_url") else default
    slot = asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"}))
    link = asyncio.run(methods["_provider_fetch_url"](app, OWNER, {"staged_ref": slot["staged_ref"]}))
    assert slot["upload_url"].startswith(expected + "/api/") and link["url"].startswith(expected + "/api/")


def test_no_address_rather_than_one_that_nobody_outside_can_reach(tmp_path):
    """While the public address isn't known here yet, a call from inside gets none; a person's own local address still counts."""
    app, methods = upload_methods(tmp_path)
    methods["get_public_base_url"] = lambda: "http://127.0.0.1:8020"
    assert asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"})) is None
    assert asyncio.run(methods["_provider_fetch_url"](app, OWNER, {"staged_ref": staging.new_staged_ref("image.png")})) is None
    assert not list((tmp_path).rglob(".owner.json"))
    methods["get_public_base_url"] = lambda: "http://localhost:5173"
    assert asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"})) is not None


def test_an_identity_free_token_uploads_into_its_precreated_slot(tmp_path):
    app, methods = upload_methods(tmp_path)
    slot = asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"}))
    assert slot is not None
    token = parse_qs(urlparse(slot["upload_url"]).query)["upload_token"][0]
    response = asyncio.run(methods["integration_file_upload"](app, request(b"image bytes"), object_ref=slot["staged_ref"], upload_token=token))
    assert response.status_code == 200
    assert staging.load_staged(staging.staging_root(str(tmp_path)), slot["staged_ref"], owner=OWNER) == ("image.png", b"image bytes")


def test_a_signed_token_cannot_create_a_slot_that_was_never_requested(tmp_path):
    app, methods = upload_methods(tmp_path)
    ref = staging.new_staged_ref("image.png")
    # A signed legacy-shaped token still cannot confer slot-creation authority.
    token, _ = mint_file_download_token(SECRET, fi_ref=ref, user_id=OWNER.user_id, writes=True)
    response = asyncio.run(methods["integration_file_upload"](app, request(b"image bytes"), object_ref=ref, upload_token=token))
    assert response.status_code == 404
    identity, _ = staging.parse_staged_ref(ref)
    assert not (staging.staging_root(str(tmp_path)) / identity).exists()


@pytest.mark.parametrize("field", ["user_id", "tenant", "project"])
def test_unbound_identity_cannot_request_an_upload_slot(tmp_path, field):
    app, methods = upload_methods(tmp_path)
    owner = SimpleNamespace(**{**vars(OWNER), field: ""})
    slot = asyncio.run(methods["_integration_upload_slot"](app, owner, {"filename": "image.png"}))
    assert slot is None


def test_upload_refuses_another_refs_token(tmp_path):
    app, methods = upload_methods(tmp_path)
    ref = staging.new_staged_ref("image.png")
    token, _ = mint_file_download_token(SECRET, fi_ref=staging.new_staged_ref("other.png"), user_id="", include_identity=False, writes=True)
    response = asyncio.run(methods["integration_file_upload"](app, request(b"bytes"), object_ref=ref, upload_token=token))
    assert response.status_code == 403


def test_upload_reads_the_body_before_reporting_an_incomplete_request(tmp_path):
    app, methods = upload_methods(tmp_path)
    chunks = [b"first chunk", b"second chunk"]
    upload = request(*chunks)
    response = asyncio.run(methods["integration_file_upload"](app, upload))
    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "upload_request_invalid"}
    assert upload.received == chunks


def test_upload_drains_an_oversized_file_without_loading_it_as_one_body(tmp_path):
    app, methods = upload_methods(tmp_path)
    methods["MAX_STAGED_FILE_BYTES"] = 5
    slot = asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"}))
    ref = slot["staged_ref"]
    token = parse_qs(urlparse(slot["upload_url"]).query)["upload_token"][0]
    chunks = [b"1234", b"56", b"78"]
    upload = request(*chunks)

    async def body():
        pytest.fail("The upload handler should stream the body")

    upload.body = body
    response = asyncio.run(methods["integration_file_upload"](app, upload, object_ref=ref, upload_token=token))
    assert response.status_code == 413
    assert json.loads(response.body) == {"error": "upload_too_large"}
    assert upload.received == chunks
    with pytest.raises(FileNotFoundError):
        staging.load_staged(staging.staging_root(str(tmp_path)), ref, owner=OWNER)


def test_an_address_for_fetching_a_file_never_replaces_it(tmp_path):
    app, methods = upload_methods(tmp_path)
    slot = asyncio.run(methods["_integration_upload_slot"](app, OWNER, {"filename": "image.png"}))
    ref = slot["staged_ref"]
    token, _ = mint_file_download_token(SECRET, fi_ref=ref, user_id="", include_identity=False)
    response = asyncio.run(methods["integration_file_upload"](app, request(b"other"), object_ref=ref, upload_token=token))
    assert response.status_code == 403
    with pytest.raises(FileNotFoundError):
        staging.load_staged(staging.staging_root(str(tmp_path)), ref, owner=OWNER)


def test_bundle_staging_calls_make_their_owner_boundary_explicit():
    for relative in ("entrypoint.py", "services/provider_fetch.py", "services/telegram/notify.py"):
        tree = ast.parse((BUNDLE / relative).read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id.removesuffix("_a") not in {"load_staged", "save_staged", "delete_staged"}:
                continue
            owner = next((kw.value for kw in node.keywords if kw.arg == "owner"), None)
            assert owner is not None, f"{relative}:{node.lineno} omits staging owner"
            if isinstance(owner, ast.Constant) and owner.value is None:
                assert (relative, node.func.id.removesuffix("_a")) in {("entrypoint.py", "save_staged"), ("services/provider_fetch.py", "load_staged")}


@pytest.mark.asyncio
@pytest.mark.parametrize(("slot_tool", "call_tool", "args"), [
    ("productivity_docs_request_upload", "productivity_docs_import", {"title": "Fixture", "source_format": "txt"}),
    ("productivity_drive_request_upload", "productivity_drive_upload_file", {"name": "fixture.txt"}),
])
async def test_google_upload_uses_signed_slots_and_sends_the_staged_bytes(tmp_path, monkeypatch, slot_tool, call_tool, args):
    import hashlib
    import httpx

    from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

    load = lambda path: load_dynamic_module_for_path(BUNDLE / path)[1]
    module = load("surfaces/mcp/productivity.py")
    mail_files = load("services/productivity/mail_files.py")
    app, methods = upload_methods(tmp_path)
    store = staging.staging_root(str(tmp_path))
    identity = {"user_id": OWNER.user_id, "tenant_id": OWNER.tenant, "project_id": OWNER.project}
    monkeypatch.setattr(mail_files, "get_current_user_identity", lambda: identity)
    monkeypatch.setattr(mail_files, "get_settings", lambda: SimpleNamespace(PLATFORM=SimpleNamespace(
        HOSTED_SERVICES=SimpleNamespace(AV=SimpleNamespace(APP_AV_SCAN=False)))))

    async def place(owner, info):
        return await methods["_integration_upload_slot"](app, owner, info)

    async def enforce(*_args, **_kwargs):
        return None

    async def credential(_self, **_kwargs):
        return SimpleNamespace(ok=True, access_token="synthetic", account_id="fixture")

    data = b"literal payload used for the staged-file regression\n" * 23_000
    seen = []

    def reply(upstream):
        seen.append((upstream.method, upstream.url.path))
        if upstream.method == "PUT":
            assert upstream.content == data
            return httpx.Response(200, json={"id": "fixture", "size": str(len(data))})
        if upstream.url.params.get("uploadType") == "resumable":
            assert upstream.headers["X-Upload-Content-Length"] == str(len(data))
            return httpx.Response(200, headers={"Location": "https://upload.example.test/session"})
        assert upstream.url.params.get("uploadType") == "multipart"
        assert data in upstream.content
        return httpx.Response(200, json={"id": "fixture"})

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(module, "enforce_tool_requirements", enforce)
    monkeypatch.setattr(module.GoogleDocsService, "_credential", credential)
    mcp = module.build_productivity_mcp_app(name="staging", config_factory=dict, tenant_factory=lambda: OWNER.tenant,
                                            project_factory=lambda: OWNER.project, request=None,
                                            mail_files=mail_files.MailFiles(root=lambda: store, place=place, link=place))
    slot_result = await mcp.call_tool(slot_tool, {"filename": "fixture.txt"})
    slot = json.loads(slot_result.content[0].text)["ret"]
    token = parse_qs(urlparse(slot["upload_url"]).query)["upload_token"][0]
    ref = slot["staged_ref"]
    upload = await methods["integration_file_upload"](app, request(data[:512_000], data[512_000:]),
                                                       object_ref=ref, upload_token=token)
    assert upload.status_code == 200 and len(data) > 1024 * 1024
    descriptor = {"filename": slot["filename"], "staged_ref": ref, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    result = await mcp.call_tool(call_tool, {**args, "files": [descriptor]})
    assert json.loads(result.content[0].text)["ok"]
    assert seen[0] == ("POST", "/upload/drive/v3/files")
    assert any(method == "PUT" for method, _ in seen) == (call_tool == "productivity_drive_upload_file")
    with pytest.raises(FileNotFoundError):
        await staging.load_staged_a(store, ref, owner=OWNER)

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "enabled", "error"),
    [
        ("clean", True, None),
        ("infected", True, "attachment_has_a_virus"),
        ("not_checked", True, "attachment_not_checked"),
        ("clean", False, "attachment_not_checked"),
        ("late_clean", True, "attachment_not_checked"),
    ],
)
async def test_drive_download_scans_original_bytes_and_returns_a_signed_link(tmp_path, monkeypatch, verdict, enabled, error):
    import httpx

    from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

    def load(path):
        return load_dynamic_module_for_path(BUNDLE / path)[1]

    surface = load("surfaces/mcp/productivity.py")
    mail_files = load("services/productivity/mail_files.py")
    provider_fetch = load("services/provider_fetch.py")
    app, methods = upload_methods(tmp_path)
    store = staging.staging_root(str(tmp_path))
    identity = {"user_id": OWNER.user_id, "tenant_id": OWNER.tenant, "project_id": OWNER.project}
    monkeypatch.setattr(mail_files, "get_current_user_identity", lambda: identity)
    monkeypatch.setattr(mail_files, "get_settings", lambda: SimpleNamespace(PLATFORM=SimpleNamespace(
        HOSTED_SERVICES=SimpleNamespace(AV=SimpleNamespace(APP_AV_SCAN=enabled)))))
    data = b"original Drive file bytes\x00\xff" * 42_000
    scans, claims, seen = [], [], []

    if verdict == "late_clean":
        monkeypatch.setitem(surface.register_google_docs_tools.__globals__, "_DRIVE_CHECK_SECONDS", 0.6)

    async def scan(contents, _seconds):
        scans.append(contents)
        if verdict == "late_clean":
            time.sleep(0.65)
            return SimpleNamespace(state="clean")
        return SimpleNamespace(state=verdict)

    async def ensure_claim(_self, **kwargs):
        claims.append(kwargs)
        return SimpleNamespace(ok=True, access_token="synthetic", account_id="fixture")

    async def enforce(*_args, **_kwargs):
        return None

    async def place(*_args, **_kwargs):
        pytest.fail("A file download does not request an upload slot")

    async def link(owner, info):
        return await methods["_provider_fetch_url"](app, owner, info)

    def reply(request):
        assert request.method == "GET" and request.url.path == "/drive/v3/files/test-file"
        seen.append(request.url.params.get("alt") or "metadata")
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=data)
        return httpx.Response(200, json={
            "id": "test-file", "name": "test.bin", "size": str(len(data)),
            "mimeType": "application/octet-stream", "capabilities": {"canDownload": True},
        })

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(mail_files, "av_check_bytes_async", scan)
    monkeypatch.setattr(surface.GoogleDocsService, "_credential", ensure_claim)
    monkeypatch.setattr(surface, "enforce_tool_requirements", enforce)
    mcp = surface.build_productivity_mcp_app(
        name="drive", config_factory=dict, tenant_factory=lambda: OWNER.tenant,
        project_factory=lambda: OWNER.project, request=None,
        mail_files=mail_files.MailFiles(root=lambda: store, place=place, link=link),
    )

    result = await mcp.call_tool("productivity_drive_download_file", {"file_id": "test-file", "account_id": "fixture"})
    answer = json.loads(result.content[0].text)

    assert seen == ["metadata", "media"]
    assert claims[0]["claim"] == ["drive:read"] and claims[0]["account_id"] == "fixture"
    assert scans == ([data] if enabled else [])
    if error:
        assert answer["error"]["code"] == error and not answer["ret"]
        assert not list(tmp_path.rglob(".owner.json"))
    else:
        assert answer["ok"]
        ret = answer["ret"]
        assert set(ret) == {"file_id", "filename", "size", "sha256", "mime_type", "account_id", "staged_ref", "url", "expires_at"}
        assert ret["size"] == len(data) and ret["sha256"] == hashlib.sha256(data).hexdigest()
        assert await staging.load_staged_a(store, ret["staged_ref"], owner=OWNER) == ("test.bin", data)
        token = parse_qs(urlparse(ret["url"]).query)["download_token"][0]
        response = await asyncio.to_thread(
            provider_fetch.serve_provider_fetch,
            secret=SECRET, root=store, ref=ret["staged_ref"], token=token,
        )
        assert (response.status, response.body) == (200, data)
        assert response.headers["Content-Disposition"] == "attachment"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["metadata", "media"])
@pytest.mark.parametrize("recognized", [False, True])
async def test_drive_download_limits_provider_error_output(monkeypatch, caplog, stage, recognized):
    import httpx

    from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import load_dynamic_module_for_path

    surface = load_dynamic_module_for_path(BUNDLE / "surfaces/mcp/productivity.py")[1]
    suspicious = "fixture-provider-only-text"
    reason = "userRateLimitExceeded" if recognized else suspicious + "-reason"
    status = "PERMISSION_DENIED" if recognized else suspicious + "-status"
    error_body = json.dumps({
        "error": {
            "status": status,
            "message": f"{suspicious} API_DISABLED invalidGrant insertRichLink",
            "details": [{"reason": suspicious}],
            "errors": [{"reason": reason}],
        }
    }).encode()

    class ErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield error_body[:31]
            yield error_body[31:]

    def reply(request):
        current = "media" if request.url.params.get("alt") == "media" else "metadata"
        if current == stage:
            return httpx.Response(403, headers={"Retry-After": suspicious}, stream=ErrorStream())
        assert current == "metadata"
        return httpx.Response(200, json={"name": "sample.bin", "mimeType": "application/octet-stream"})

    async def credential(_self, **_kwargs):
        return SimpleNamespace(ok=True, access_token="synthetic", account_id="fixture")

    async def enforce(*_args, **_kwargs):
        return None

    def unexpected_storage(*_args, **_kwargs):
        pytest.fail("A failed download never opens file storage")

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(surface.GoogleDocsService, "_credential", credential)
    monkeypatch.setattr(surface, "enforce_tool_requirements", enforce)
    mcp = surface.build_productivity_mcp_app(
        name="drive", config_factory=dict, tenant_factory=lambda: OWNER.tenant,
        project_factory=lambda: OWNER.project, request=None,
        mail_files=surface.MailFiles(root=unexpected_storage, place=unexpected_storage, link=unexpected_storage),
    )

    with caplog.at_level(logging.ERROR):
        result = await mcp.call_tool("productivity_drive_download_file", {"file_id": "test-file", "account_id": "fixture"})

    text = result.content[0].text
    answer = json.loads(text)
    assert answer["ok"] is False
    assert suspicious not in text and suspicious not in caplog.text
    assert "retry_after" not in answer["ret"]
    assert answer["ret"]["provider_status"] == 403
    assert answer["ret"]["provider_code"] == ("PERMISSION_DENIED" if recognized else "")
    assert answer["ret"]["provider_reason"] == ("userRateLimitExceeded" if recognized else "")
    assert answer["ret"]["retryable"] is recognized
    assert "Google Docs provider operation failed operation=drive_download" in caplog.text
    if recognized:
        assert "provider_code=PERMISSION_DENIED reason=userRateLimitExceeded" in caplog.text
    else:
        assert "provider_code= reason=" in caplog.text
