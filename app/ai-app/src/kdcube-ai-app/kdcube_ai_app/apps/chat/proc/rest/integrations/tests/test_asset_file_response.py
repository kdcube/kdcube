# SPDX-License-Identifier: MIT
"""A build file is opened through the assets directory descriptor, checked on the opened descriptor,
streamed from it, and the process's in-flight slot is held until the response ends however it ends."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from kdcube_ai_app.apps.chat.proc.rest.integrations import asset_serving
from kdcube_ai_app.apps.chat.proc.rest.integrations.asset_serving import (
    PRIVATE_CACHE_CONTROL,
    AssetFileResponse,
    AssetMiss,
    open_asset,
)


@pytest.fixture()
def build(tmp_path: Path) -> Path:
    assets = tmp_path / "ui" / "assets"
    assets.mkdir(parents=True)
    (assets / "index-a1.js").write_bytes(b"console.log(1);" * 10_000)
    (assets / "dir").mkdir()
    (assets / "inside-link.js").symlink_to(assets / "index-a1.js")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    (assets / "outside-link.js").symlink_to(tmp_path / "secret.txt")
    os.mkfifo(assets / "fifo.js")
    (assets / "empty.js").write_bytes(b"")
    return assets


def test_only_a_regular_file_directly_inside_assets_opens(build: Path):
    dir_fd, fd, info = open_asset(build, "index-a1.js")
    assert info.st_size == 150_000
    os.close(fd)
    os.close(dir_fd)
    for name in ("missing.js", "dir", "inside-link.js", "outside-link.js", "fifo.js"):
        with pytest.raises(AssetMiss):
            open_asset(build, name)


def test_a_symlinked_assets_directory_is_refused(build: Path, tmp_path: Path):
    linked = tmp_path / "ui" / "linked-assets"
    linked.symlink_to(build, target_is_directory=True)
    with pytest.raises(AssetMiss):
        open_asset(linked, "index-a1.js")


class _Sink:
    def __init__(self, *, fail_after: int | None = None, delay: float = 0.0) -> None:
        self.messages: list[dict] = []
        self.fail_after = fail_after
        self.delay = delay

    async def __call__(self, message: dict) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_after is not None and len(self.messages) >= self.fail_after:
            raise OSError("client went away")
        self.messages.append(message)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def headers(self) -> dict[str, str]:
        return {k.decode(): v.decode() for k, v in self.messages[0]["headers"]}

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.messages[1:])


def _response(build: Path, name: str, *, method="GET", if_none_match="", max_in_flight=4) -> AssetFileResponse:
    return AssetFileResponse(
        assets_dir=build, file_name=name, method=method, cache_control=PRIVATE_CACHE_CONTROL,
        max_in_flight=max_in_flight, if_none_match=if_none_match,
    )


async def _receive():
    return {"type": "http.disconnect"}


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def test_a_file_is_streamed_with_private_revalidating_cache_and_the_slot_is_returned(build: Path):
    async def run():
        sink = _Sink()
        await _response(build, "index-a1.js")({"type": "http"}, _receive, sink)
        assert sink.status == 200
        assert sink.body == (build / "index-a1.js").read_bytes()
        assert sink.headers["cache-control"] == "private, no-cache"
        assert sink.headers["content-type"].startswith("text/javascript")
        assert sink.headers["content-length"] == "150000"
        assert sink.headers["etag"].startswith('"')
        assert asset_serving.in_flight() == 0

        revalidate = _Sink()
        await _response(build, "index-a1.js", if_none_match=sink.headers["etag"])({}, _receive, revalidate)
        assert revalidate.status == 304 and revalidate.body == b""

        head = _Sink()
        await _response(build, "index-a1.js", method="HEAD")({}, _receive, head)
        assert head.status == 200 and head.body == b"" and head.headers["content-length"] == "150000"

        miss = _Sink()
        await _response(build, "inside-link.js")({}, _receive, miss)
        assert miss.status == 404 and miss.body == b'{"detail":"Not found"}'
        assert asset_serving.in_flight() == 0

    asyncio.run(run())


def test_every_body_ends_with_a_final_frame_an_empty_file_included(build: Path):
    async def run():
        for name, method, size in (("empty.js", "GET", 0), ("empty.js", "HEAD", 0), ("index-a1.js", "GET", 150_000)):
            sink = _Sink()
            await _response(build, name, method=method)({}, _receive, sink)
            assert sink.status == 200 and sink.headers["content-length"] == str(size)
            assert [m["type"] for m in sink.messages[1:]] == ["http.response.body"] * (len(sink.messages) - 1)
            assert len(sink.messages) >= 2, "no body frame after the response start"
            assert sink.messages[-1].get("more_body", False) is False
            assert all(m.get("more_body") for m in sink.messages[1:-1])
            assert len(sink.body) == (size if method == "GET" else 0)

    asyncio.run(run())


def test_the_slot_is_returned_when_the_client_goes_away_mid_body(build: Path):
    async def run():
        before = _open_descriptors()
        with pytest.raises(OSError):
            await _response(build, "index-a1.js")({}, _receive, _Sink(fail_after=2))
        assert asset_serving.in_flight() == 0
        assert _open_descriptors() == before

    asyncio.run(run())


def test_the_slot_is_returned_when_the_request_is_cancelled_mid_stream(build: Path):
    async def run():
        before = _open_descriptors()
        sink = _Sink(delay=0.05)
        task = asyncio.create_task(_response(build, "index-a1.js")({}, _receive, sink))
        await asyncio.sleep(0.12)
        assert asset_serving.in_flight() == 1
        assert _open_descriptors() == before + 2  # the assets directory and the file
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert asset_serving.in_flight() == 0
        assert _open_descriptors() == before

    asyncio.run(run())


def test_a_full_process_answers_503_and_never_opens_the_file(build: Path, monkeypatch):
    opened: list[str] = []
    real_open = asset_serving.open_asset

    def _spy(directory, name):
        opened.append(name)
        return real_open(directory, name)

    monkeypatch.setattr(asset_serving, "open_asset", _spy)

    async def run():
        slow = _Sink(delay=0.05)
        first = asyncio.create_task(_response(build, "index-a1.js", max_in_flight=1)({}, _receive, slow))
        await asyncio.sleep(0.06)
        busy = _Sink()
        await _response(build, "index-a1.js", max_in_flight=1)({}, _receive, busy)
        assert busy.status == 503 and busy.headers["retry-after"] == "1"
        await first
        assert opened == ["index-a1.js"]
        assert asset_serving.in_flight() == 0

    asyncio.run(run())
