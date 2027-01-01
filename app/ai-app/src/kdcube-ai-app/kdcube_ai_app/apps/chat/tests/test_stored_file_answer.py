# SPDX-License-Identifier: MIT

"""A stored file is shown by a browser only when it can't run anything; every other file is a download."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.ingress.resources import resources
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.tools.stored_file_answer import CLOSED, stored_file_headers

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 "
PAGE = b"<!doctype html><script>document.title='ran'</script>"
SVG = b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>"
XHTML = b"<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'><script>1</script></html>"

SHOWN = [
    ("a.png", PNG, "image/png"), ("a.jpg", JPEG, "image/jpeg"), ("a.JPEG", JPEG, "image/jpeg"),
    ("a.gif", b"GIF89a....", "image/gif"), ("a.webp", WEBP, "image/webp"), ("picture", PNG, "image/png"),
    ("a.txt", b"hello", "text/plain; charset=utf-8"), ("a.md", "grün".encode(), "text/plain; charset=utf-8"),
    ("a.csv", b"a,b", "text/plain; charset=utf-8"), ("a.json", b"{}", "text/plain; charset=utf-8"),
    ("a.txt", PAGE, "text/plain; charset=utf-8"),
]
HANDED_OUT = [
    ("a.html", PAGE), ("a.htm", PAGE), ("a.HTML", PAGE), ("a.xhtml", XHTML), ("a.svg", SVG), ("a.xml", XHTML), ("a.xsl", XHTML),
    ("page", PAGE), ("page.unknown", PAGE), ("a.png", PAGE), ("a.png", SVG), ("a.jpg", PNG), ("a.html", PNG), ("a.svg", PNG),
    ("a.pdf", b"%PDF-1.7"), ("a.js", b"1"), ("a.css", b"a{}"), ("a.html.gz", b"\x1f\x8b"), ("a.txt", b"\x00\x01"), ("a.txt", b"\xff\xfe<\x00"),
    ("a.mhtml", PAGE), ("a.html ", PAGE), ("a.txt.html", PAGE), ("", PAGE),
]


@pytest.mark.parametrize("name,data,kind", SHOWN)
def test_pictures_and_plain_text_are_shown(name, data, kind):
    headers = stored_file_headers(name, data, "text/html", download=False)
    assert headers["Content-Type"] == kind and headers["Content-Disposition"].startswith("inline;")
    assert headers.items() >= CLOSED.items()


@pytest.mark.parametrize("name,data", HANDED_OUT)
def test_everything_else_is_a_download(name, data):
    headers = stored_file_headers(name, data, "text/html", download=False)
    assert headers["Content-Disposition"].startswith("attachment;") and headers.items() >= CLOSED.items()


@pytest.mark.parametrize("name", ['a"; x=".png', "a\r\nX-Other: 1.png", "Bücher.png", "книга.png", "...", "a;b.png"])
def test_a_name_never_changes_the_header(name):
    line = stored_file_headers(name, PNG, "image/png", download=True)["Content-Disposition"]
    assert line.isascii() and line.startswith('attachment; filename="') and not set(line) & set("\r\n")
    assert line.count('"') == 2


@pytest.fixture
def ask(tmp_path, monkeypatch):
    base = tmp_path / "cb/tenants/t/projects/p"
    monkeypatch.setattr(resources, "get_settings", lambda: SimpleNamespace(STORAGE_PATH=tmp_path.as_uri()))
    who = UserSession(session_id="s", user_type=UserType.REGISTERED, user_id="ada")
    app = FastAPI()
    app.include_router(resources.router)
    for route in resources.router.routes:
        for part in route.dependant.dependencies:
            if part.name == "session":
                app.dependency_overrides[part.call] = lambda: who
            elif part.name in ("tenant", "project"):
                app.dependency_overrides[part.call] = lambda value=part.name[0]: value
    client = TestClient(app, raise_server_exceptions=False)

    def one(kind, name, data, ending, owner="ada"):
        place, address = {
            "attachment": (base / f"attachments/ada/c/turn_1/{name}", f"attachment/{name}"),
            "exec": (base / f"executions/ada/c/turn_1/out/{name}", f"exec/out/{name}")}[kind]
        if data is not None:
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_bytes(data)
        return client.get(f"/t/p/conv/{owner}/c/turn/turn_1/{address}/{ending}")
    return one


@pytest.mark.parametrize("kind", ["attachment", "exec"])
def test_both_addresses_of_a_stored_file(ask, kind):
    for name, data in (("page.html", PAGE), ("drawing.svg", SVG), ("feed.xml", XHTML), ("page", PAGE), ("false.png", PAGE)):
        for ending in ("preview", "download", "preview?attached=false"):
            answer = ask(kind, name, data, ending)
            assert answer.status_code == 200 and answer.content == data
            assert answer.headers["content-disposition"].startswith("attachment;"), (name, ending)
            assert answer.headers["content-security-policy"] == "sandbox; default-src 'none'"
            assert answer.headers["x-content-type-options"] == "nosniff"
    shown = ask(kind, "real.png", PNG, "preview")
    assert shown.headers["content-disposition"].startswith("inline;") and shown.headers["content-type"] == "image/png"
    assert ask(kind, "real.png", PNG, "download").headers["content-disposition"].startswith("attachment;")
    for refused, status in ((ask(kind, "none.html", None, "preview"), 404), (ask(kind, "page.html", PAGE, "preview", "olive"), 403),
                            (ask(kind, "page.html", PAGE, "download", "olive"), 403),
                            (ask(kind, "%252e%252e", None, "preview"), 400)):
        assert refused.status_code == status and refused.headers["content-security-policy"] == "sandbox; default-src 'none'"
