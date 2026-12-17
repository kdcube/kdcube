from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations


def test_public_content_head_route_reaches_public_get_handler(monkeypatch):
    async def _fake_call_bundle_op_limited(**kwargs):
        assert kwargs["request"].method == "HEAD"
        assert kwargs["operation"] == "__content__"
        assert kwargs["path_tail"] == "blog/industry/sitemap.xml"
        return Response(content=b"ok", media_type="application/xml")

    monkeypatch.setattr(integrations, "_call_bundle_op_limited", _fake_call_bundle_op_limited)

    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/integrations")

    response = TestClient(app).head(
        "/api/integrations/bundles/demo/demo/news@2026-05-20-12-05"
        "/public/__content__/blog/industry/sitemap.xml"
    )

    assert response.status_code == 200


def test_head_response_preserves_headers_and_status_without_body():
    source = Response(
        content=b"<xml>body</xml>",
        media_type="application/xml",
        headers={"ETag": '"abc"'},
        status_code=200,
    )

    response = integrations._head_response_from(source)

    assert response.status_code == 200
    assert response.body == b""
    assert response.headers["etag"] == '"abc"'
    assert response.headers["content-type"].startswith("application/xml")
    assert response.headers["content-length"] == str(len(b"<xml>body</xml>"))


def test_public_content_route_forwards_range_and_keeps_the_partial_answer(monkeypatch, tmp_path):
    """A film's byte range reaches the service, and the 206 keeps its status, headers and sliced body (HEAD too)."""
    import asyncio
    from types import SimpleNamespace

    from starlette.requests import Request

    from kdcube_ai_app.apps.chat.sdk.pub import service as service_mod

    seen = {}

    async def _fake_serve(**kwargs):
        seen.update(kwargs)
        return service_mod._asset_response(bytes(range(100)), "video/mp4", kwargs.get("range_header"))

    monkeypatch.setattr(service_mod, "serve_public_content", _fake_serve)
    monkeypatch.setattr(integrations, "_authoritative_bundle_props", lambda **_: {})
    monkeypatch.setattr(integrations, "is_bundle_enabled", lambda props: True)
    workflow = SimpleNamespace(bundle_storage_root=lambda: tmp_path)

    def _call(method, range_value):
        headers = [(b"range", range_value.encode())] if range_value else []
        scope = {
            "type": "http", "method": method, "scheme": "http", "server": ("localhost", 8010),
            "path": "/api/integrations/bundles/t/p/news@1/public/__content__/news/a/film.mp4",
            "raw_path": b"", "query_string": b"", "headers": headers, "root_path": "",
        }
        return asyncio.run(integrations._serve_public_content_route(
            workflow=workflow, spec_resolved=SimpleNamespace(id="news@1"), tenant_id="t", project_id="p",
            request=Request(scope), path_tail="news/a/film.mp4",
        ))

    got = _call("GET", "bytes=10-19")
    assert seen["range_header"] == "bytes=10-19"
    assert got.status_code == 206
    assert got.body == bytes(range(10, 20))
    assert got.headers["content-range"] == "bytes 10-19/100"
    assert got.headers["accept-ranges"] == "bytes"
    assert got.headers["content-type"].startswith("video/mp4")
    assert got.headers["content-length"] == "10"

    head = _call("HEAD", "bytes=10-19")
    assert head.status_code == 206 and head.body == b""
    assert head.headers["content-range"] == "bytes 10-19/100"

    whole = _call("GET", None)
    assert seen["range_header"] is None
    assert whole.status_code == 200 and whole.body == bytes(range(100))
