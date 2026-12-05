# SPDX-License-Identifier: MIT
"""The rendering browser runs as an unprivileged user with an empty environment.

Chromium runs with ``--no-sandbox`` (its own sandbox cannot run under Docker's default
seccomp profile, nor on Fargate), so a renderer escape lands as the user that started
it. chat-proc runs as root, next to its secrets: the browser is switched to ``nobody``,
with no capabilities and an empty environment, and reads no local file itself.
"""
import asyncio
import base64
import glob
import logging
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.rendering import shared_browser as shared_browser_mod
from kdcube_ai_app.infra.rendering import unprivileged_browser as unpriv

SECRET = "w172-probe-secret-value"


def test_the_wrapper_switches_to_nobody_with_no_capabilities_and_an_empty_environment():
    script = unpriv.wrapper_script("/opt/ms-playwright/chrome linux/chrome", Path("/tmp/home"), {"LANG": "C.UTF-8"})

    exec_line = next(line for line in script.splitlines() if line.startswith("exec "))
    assert exec_line.startswith(
        "exec setpriv --reuid=65534 --regid=65534 --clear-groups --inh-caps=-all --bounding-set=-all env -i "
    )
    assert "HOME=/tmp/home" in exec_line and "PATH=/usr/bin:/bin" in exec_line and "LANG=C.UTF-8" in exec_line
    assert exec_line.endswith("'/opt/ms-playwright/chrome linux/chrome' \"$@\"")
    # Playwright creates the profile directory as root: it is handed over before the switch.
    assert 'chown -R 65534:65534 -- "${arg#--user-data-dir=}"' in script


def test_the_wrapper_passes_only_locale_and_font_variables(monkeypatch, tmp_path):
    monkeypatch.setattr(unpriv.os, "geteuid", lambda: 0)
    monkeypatch.setattr(unpriv.shutil, "which", lambda name: "/usr/bin/setpriv")
    chowned = []
    monkeypatch.setattr(unpriv.os, "chown", lambda path, uid, gid: chowned.append((Path(path).name, uid, gid)))
    monkeypatch.setattr(unpriv.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "w"))
    (tmp_path / "w").mkdir()
    monkeypatch.setenv(SECRET, SECRET)
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/" + SECRET)
    monkeypatch.setenv("TZ", "UTC")

    wrapper = Path(unpriv.unprivileged_executable("/usr/bin/chromium"))

    script = wrapper.read_text()
    assert SECRET not in script
    assert "TZ=UTC" in script
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o700
    assert stat.S_IMODE(wrapper.parent.stat().st_mode) == 0o711
    assert chowned == [("home", 65534, 65534)]


def test_a_process_that_is_not_root_keeps_todays_launch_and_logs_it_once(monkeypatch, caplog):
    monkeypatch.setattr(unpriv.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(unpriv, "_logged_unavailable", False)

    with caplog.at_level(logging.WARNING, logger=unpriv.__name__):
        assert unpriv.unprivileged_executable("/usr/bin/chromium") is None
        assert unpriv.unprivileged_executable("/usr/bin/chromium") is None

    messages = [record.getMessage() for record in caplog.records if record.name == unpriv.__name__]
    assert len(messages) == 1 and "does not run as root" in messages[0]


def test_without_setpriv_the_browser_starts_as_before(monkeypatch):
    monkeypatch.setattr(unpriv.os, "geteuid", lambda: 0)
    monkeypatch.setattr(unpriv.shutil, "which", lambda name: None)

    assert unpriv.unavailable_reason() == "setpriv is not installed"


class _FakeChromium:
    executable_path = "/usr/bin/chromium"

    def __init__(self):
        self.launches = []

    async def launch(self, **kwargs):
        self.launches.append(kwargs)
        if "executable_path" in kwargs:
            raise RuntimeError("setpriv: setresuid failed: Operation not permitted")
        return "browser"


def test_a_wrapper_that_cannot_start_falls_back_and_logs_an_error(monkeypatch, caplog):
    chromium = _FakeChromium()
    service = shared_browser_mod.SharedBrowserService()
    service._playwright = SimpleNamespace(chromium=chromium)
    monkeypatch.setattr(shared_browser_mod, "unprivileged_executable", lambda real: "/tmp/kdcube-chromium-x/chromium")

    with caplog.at_level(logging.ERROR, logger=shared_browser_mod.__name__):
        browser = asyncio.run(service._launch(["--no-sandbox"]))

    assert browser == "browser"
    assert service.unprivileged is False
    assert [("executable_path" in launch) for launch in chromium.launches] == [True, False]
    assert any("could not start as an unprivileged user" in record.getMessage() for record in caplog.records)


def _browser_processes():
    rows = []
    for status_file in glob.glob("/proc/[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in Path(status_file).read_text().splitlines() if ":" in line)
        except OSError:
            continue
        if fields.get("Name", "").strip().startswith("chrom"):
            rows.append((status_file.split("/")[2], fields["Uid"].split()[0], fields["CapEff"].strip(), fields["CapBnd"].strip()))
    return rows


@pytest.mark.skipif(unpriv.unavailable_reason() is not None, reason="needs root and setpriv (the platform images)")
def test_the_real_browser_runs_unprivileged_and_renders_files_it_cannot_read(monkeypatch):
    pytest.importorskip("playwright.async_api")
    from kdcube_ai_app.infra.rendering.request_policy import new_render_context

    monkeypatch.setenv(SECRET, SECRET)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    render_dir = Path(tempfile.mkdtemp(prefix="md2pdf_"))  # 0700 and root's, as md2pdf creates it
    (render_dir / "dot.png").write_bytes(png)
    (render_dir / "page.html").write_text('<p id="x">ok</p><img id="i" src="dot.png">')

    async def run():
        before = {row[0] for row in _browser_processes()}  # another test's browser may be running
        service = shared_browser_mod.SharedBrowserService(headless=True)
        try:
            browser = await service.get_browser()
        except RuntimeError as exc:
            pytest.skip(f"no Chromium here: {exc}")
        try:
            context = await new_render_context(browser, [render_dir])
            page = await context.new_page()
            await page.goto(render_dir.joinpath("page.html").as_uri(), wait_until="load")
            loaded = (await page.inner_text("#x"), await page.evaluate("document.getElementById('i').naturalWidth"))
            pdf = await page.pdf()
            processes = [row for row in _browser_processes() if row[0] not in before]
            environments = []
            for pid, *_ in processes:
                # The browser's own user can read its environment; root cannot without CAP_SYS_PTRACE.
                result = subprocess.run(
                    ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "cat", f"/proc/{pid}/environ"],
                    capture_output=True,
                )
                if result.returncode == 0:
                    is_main = b"--type=" not in Path(f"/proc/{pid}/cmdline").read_bytes()
                    environments.append((is_main, result.stdout))
            await context.close()
            return service.unprivileged, loaded, len(pdf), processes, environments
        finally:
            await service.close()

    unprivileged, loaded, pdf_size, processes, environments = asyncio.run(run())

    assert unprivileged is True
    assert loaded == ("ok", 1)
    assert pdf_size > 0
    assert processes and all(row[1:] == ("65534", "0000000000000000", "0000000000000000") for row in processes)
    assert environments, "no browser process environment could be read as the browser user"
    for _, environment in environments:
        assert SECRET.encode() not in environment
    # Child processes overwrite their environment area with their title, so variable names are read
    # from the main browser process, which keeps the environment the wrapper gave it.
    main = [environment for is_main, environment in environments if is_main]
    assert main, "the main browser process was not found"
    names = {item.split(b"=", 1)[0].decode() for item in main[0].split(b"\0") if item}
    assert names <= {"HOME", "PATH", "LANG", "LC_ALL", "TZ", "FONTCONFIG_FILE", "FONTCONFIG_PATH"} | {
        # set by Chromium or Playwright for the browser itself
        "CHROME_DESKTOP", "GOOGLE_CRASHPAD_HANDLER_PROCESS_TYPE", "CHROME_HEADLESS", "DBUS_SESSION_BUS_ADDRESS",
    }, names
