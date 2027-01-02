# SPDX-License-Identifier: MIT

"""The server's git key goes only to the hosts it is meant for. Real git, local servers, a made-up key."""

from __future__ import annotations

import base64
import http.server
import os
import pathlib
import ssl
import subprocess
import threading
from types import SimpleNamespace

import pytest

from kdcube_ai_app.apps.chat.sdk.config import _git_hosts
from kdcube_ai_app.infra.git import auth as git_auth

KEY = "made-up-key"


def _hosts(monkeypatch, hosts):
    monkeypatch.setattr(git_auth, "get_settings", lambda: SimpleNamespace(
        PLATFORM=SimpleNamespace(APPLICATIONS=SimpleNamespace(GIT=SimpleNamespace(GIT_HOSTS=hosts)))))


@pytest.fixture
def no_stored_key(monkeypatch):
    async def none(key, default=None, **kwargs):
        return default

    monkeypatch.setattr(git_auth, "get_secret", none)


class _Server:
    """Asks everybody for a login, and keeps what it was sent. ``to`` sends the caller on to another address."""

    def __init__(self, certificate=None, to=None):
        self.sent, self.asked = [], 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.asked += 1
                login = self.headers.get("Authorization")
                if login:
                    outer.sent.append(base64.b64decode(login.split()[-1]).decode())
                if to:
                    self.send_response(302)
                    self.send_header("Location", to + self.path)
                else:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="made-up"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*certificate)
            self._http.socket = context.wrap_socket(self._http.socket, server_side=True)
        self.host = f"localhost:{self._http.server_port}"
        self.address = f"{'https' if certificate else 'http'}://{self.host}"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def close(self):
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def servers(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    made = []

    def make(*, tls=True, to=None):
        made.append(_Server((str(cert), str(key)) if tls else None, to))
        return made[-1]

    make.certificate = str(cert)
    yield make
    for server in made:
        server.close()


async def _ask(servers, tmp_path, address, *, git_url, user=None):
    env = await git_auth.build_git_env(
        git_http_token=KEY, git_http_user=user, askpass_script_path=tmp_path / "askpass.sh", git_url=git_url,
        base_env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_SSL_CAINFO": servers.certificate,
                  "GIT_CONFIG_NOSYSTEM": "1", "NO_PROXY": "*"})
    done = subprocess.run(["git", "ls-remote", address], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode != 0
    return env, done.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
async def test_its_own_host_gets_the_key(monkeypatch, servers, tmp_path, named):
    own = servers()
    _hosts(monkeypatch, [own.host])
    address = f"{own.address}/a/b.git"
    await _ask(servers, tmp_path, address, git_url=address if named else None)
    assert own.sent and set(own.sent) == {f"x-access-token:{KEY}"}


@pytest.mark.asyncio
async def test_a_user_in_the_address_still_gets_the_key(monkeypatch, servers, tmp_path):
    own = servers()
    _hosts(monkeypatch, [own.host])
    address = f"https://some-user@{own.host}/a/b.git"
    await _ask(servers, tmp_path, address, git_url=address)
    # Git first tries the name alone, without a password.
    assert set(own.sent) == {"some-user:", f"some-user:{KEY}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("tls", [True, False])
async def test_another_host_never_gets_it(monkeypatch, servers, tmp_path, named, tls):
    other = servers(tls=tls)
    # Without https not even the host on the list gets it.
    _hosts(monkeypatch, ["github.com"] if tls else [other.host])
    address = f"{other.address}/a/b.git"
    env, said = await _ask(servers, tmp_path, address, git_url=address if named else None)
    assert other.asked and other.sent == []
    assert "git key is not sent to this address" in said and KEY not in said
    if named:
        assert KEY not in str(env)


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("tls", [True, False])
async def test_a_redirect_to_another_host_never_gets_it(monkeypatch, servers, tmp_path, named, tls):
    other = servers(tls=tls)
    own = servers(to=other.address)
    _hosts(monkeypatch, [own.host])
    address = f"{own.address}/a/b.git"
    await _ask(servers, tmp_path, address, git_url=address if named else None)
    assert own.asked and other.asked and other.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("user", ["github.com%2F", "github.com", "github.com%2F%27:%20", "x-access-token%40github.com%2F"])
async def test_a_user_name_that_looks_like_the_host_changes_nothing(monkeypatch, servers, tmp_path, user):
    other = servers()
    _hosts(monkeypatch, ["github.com"])
    address = f"https://{user}@{other.host}/a/b.git"
    for git_url in (address, None):
        await _ask(servers, tmp_path, address, git_url=git_url)
    # Git sends the name that stood in the address, never the key.
    assert other.asked and KEY not in str(other.sent)


@pytest.mark.asyncio
async def test_a_key_already_in_the_environment_is_taken_out(monkeypatch, no_stored_key, tmp_path):
    _hosts(monkeypatch, None)
    base = {"GIT_HTTP_TOKEN": KEY, "GIT_HTTP_USER": "somebody", "GIT_ASKPASS": "/another/script"}
    env = await git_auth.build_git_env(base_env=base, git_url="https://git.example.org/a.git",
                                       askpass_script_path=tmp_path / "askpass.sh")
    assert KEY not in str(env) and env["GIT_ASKPASS"] == str(tmp_path / "askpass.sh")
    assert base["GIT_HTTP_TOKEN"] == KEY


@pytest.mark.asyncio
async def test_no_key_when_the_script_cannot_be_written(monkeypatch, tmp_path):
    _hosts(monkeypatch, None)
    (tmp_path / "file").write_text("")
    env = await git_auth.build_git_env(git_http_token=KEY, base_env={}, git_url="https://github.com/a/b.git",
                                       askpass_script_path=tmp_path / "file" / "askpass.sh")
    assert KEY not in str(env) and "GIT_ASKPASS" not in env


@pytest.mark.asyncio
async def test_an_older_script_is_replaced(monkeypatch, tmp_path):
    _hosts(monkeypatch, None)
    script = tmp_path / "askpass.sh"
    script.write_text('#!/bin/sh\necho "${GIT_HTTP_TOKEN}"\n')
    script.chmod(0o700)
    await git_auth.build_git_env(git_http_token=KEY, base_env={}, askpass_script_path=script)
    assert script.read_text() == git_auth._ASKPASS_SCRIPT and os.access(script, os.X_OK)


@pytest.mark.asyncio
async def test_the_script_lies_where_nobody_else_can_put_one(monkeypatch, tmp_path):
    _hosts(monkeypatch, None)
    monkeypatch.setattr(git_auth, "_private_folder", None)
    monkeypatch.setattr(git_auth.tempfile, "tempdir", str(tmp_path))

    async def script():
        return pathlib.Path((await git_auth.build_git_env(git_http_token=KEY, base_env={}))["GIT_ASKPASS"])

    first = await script()
    assert first.parent.parent == tmp_path and first.parent.stat().st_mode & 0o777 == 0o700 == first.stat().st_mode & 0o777
    assert await script() == first, "one folder for the whole process"
    for change in (lambda: first.parent.chmod(0o777), lambda: _gone(first.parent)):
        change()
        again = await script()
        assert again.parent != first.parent and again.read_text() == git_auth._ASKPASS_SCRIPT
        first = again


def _gone(folder):
    for one in folder.iterdir():
        one.unlink()
    folder.rmdir()


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["link", "others may write", "not ours"])
async def test_a_script_that_isnt_surely_ours_is_never_used(monkeypatch, tmp_path, what):
    """The same words, but somebody else could change them between our look and git's call."""
    _hosts(monkeypatch, None)
    folder = tmp_path / "ours"
    folder.mkdir(mode=0o700)
    script, other = folder / "askpass.sh", tmp_path / "theirs.sh"
    other.write_text(git_auth._ASKPASS_SCRIPT)
    other.chmod(0o700)
    if what == "link":
        script.symlink_to(other)
    else:
        script.write_text(git_auth._ASKPASS_SCRIPT)
        script.chmod(0o777 if what == "others may write" else 0o700)
    if what == "not ours":
        monkeypatch.setattr(git_auth.os, "geteuid", lambda me=os.geteuid(): me + 1)
        env = await git_auth.build_git_env(git_http_token=KEY, base_env={}, askpass_script_path=script)
        assert KEY not in str(env) and "GIT_ASKPASS" not in env
        return
    before = script.lstat().st_ino
    await git_auth.build_git_env(git_http_token=KEY, base_env={}, askpass_script_path=script)
    now = script.lstat()
    assert now.st_ino != before and not script.is_symlink() and now.st_mode & 0o022 == 0
    assert other.read_text() == git_auth._ASKPASS_SCRIPT


@pytest.mark.asyncio
async def test_no_key_when_others_can_change_the_folder(monkeypatch, tmp_path):
    _hosts(monkeypatch, None)
    folder = tmp_path / "open"
    folder.mkdir()
    folder.chmod(0o777)
    env = await git_auth.build_git_env(git_http_token=KEY, base_env={}, askpass_script_path=folder / "askpass.sh")
    assert KEY not in str(env) and "GIT_ASKPASS" not in env


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [
    "git@git.example.org:a/b.git", "ssh://git@git.example.org:2222/a/b.git", "git.example.org:a/b.git",
    "ssh://github.com@git.example.org/a/b.git", "github.com@git.example.org:a/b.git"])
async def test_the_ssh_key_is_refused_for_another_host(monkeypatch, no_stored_key, address):
    _hosts(monkeypatch, None)
    for base in ({"GIT_SSH_KEY_PATH": "/made/up"}, {"GIT_SSH_COMMAND": "ssh -i /made/up"}):
        with pytest.raises(git_auth.GitHostNotAllowed, match="git.example.org"):
            await git_auth.build_git_env(base_env=base, git_url=address)
        with pytest.raises(git_auth.GitHostNotAllowed):   # also when a token is there beside it
            await git_auth.build_git_env(git_http_token=KEY, base_env=base, git_url=address)
    # Without a key of the server there is nothing to protect.
    await git_auth.build_git_env(base_env={}, git_url=address)


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["git@github.com:a/b.git", "ssh://git@github.com/a/b.git", "/srv/a.git",
                                     "https://git.example.org/a/b.git"])
async def test_the_ssh_key_serves_its_host(monkeypatch, no_stored_key, address):
    _hosts(monkeypatch, None)
    env = await git_auth.build_git_env(base_env={"GIT_SSH_KEY_PATH": "/made/up"}, git_url=address)
    assert "/made/up" in env["GIT_SSH_COMMAND"]


@pytest.mark.asyncio
@pytest.mark.parametrize("hosts, address, fits", [
    (["git.example.org"], "ssh://git@git.example.org:2222/a.git", False), (["git.example.org:2222"], "ssh://git@git.example.org:2222/a.git", True),
    (["git.example.org"], "ssh://git@git.example.org:22/a.git", True), (["git.example.org:2222"], "git@git.example.org:a.git", False),
    (["git.example.org"], "ssh://git@git.example.org:port/a.git", False)])
async def test_an_ssh_address_counts_with_its_port(monkeypatch, no_stored_key, hosts, address, fits):
    _hosts(monkeypatch, tuple(hosts))
    call = git_auth.build_git_env(base_env={"GIT_SSH_KEY_PATH": "/made/up"}, git_url=address)
    if fits:
        assert "/made/up" in (await call)["GIT_SSH_COMMAND"]
    else:
        with pytest.raises(git_auth.GitHostNotAllowed):
            await call


def test_the_hosts_of_the_setting(monkeypatch):
    for value, hosts in ((None, ("github.com",)), ([], ()), ("", ()), ("Git.Example.org", ("git.example.org",)),
                         (["github.com", " git.example.org:8443 ", "a b", "evil/x", "x@github.com"],
                          ("github.com", "git.example.org:8443"))):
        _hosts(monkeypatch, _git_hosts(value))
        assert git_auth.allowed_git_hosts() == hosts
