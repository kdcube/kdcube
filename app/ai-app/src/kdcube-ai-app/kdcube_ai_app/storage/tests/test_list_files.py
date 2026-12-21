"""`list_files` lists every file under a folder, recursively, with its size.

A deletion plans by this list, so a listing that fails must raise, never
answer empty.
"""

import asyncio

import pytest

from kdcube_ai_app.storage.storage import InMemoryStorageBackend, LocalFileSystemBackend, S3StorageBackend


def _local(tmp_path):
    return LocalFileSystemBackend(str(tmp_path))


def _memory(tmp_path):
    return InMemoryStorageBackend()


@pytest.mark.parametrize("make", [_local, _memory], ids=["local", "memory"])
def test_every_file_under_the_folder_and_nothing_beside_it(tmp_path, make):
    backend = make(tmp_path)
    for path, data in [("p/att/u/c1/t1/a.bin", b"aa"), ("p/att/u/c1/t2/b.bin", b"bbb"),
                       ("p/att/u/c10/t1/x.bin", b"x"), ("p/att/u/c1.bin", b"y")]:
        backend.write_bytes(path, data)

    assert backend.list_files("p/att/u/c1") == [("p/att/u/c1/t1/a.bin", 2), ("p/att/u/c1/t2/b.bin", 3)]
    assert asyncio.run(backend.list_files_a("p/att/u/c1/")) == [("p/att/u/c1/t1/a.bin", 2), ("p/att/u/c1/t2/b.bin", 3)]
    assert backend.list_files("p/att/u/none") == []


def test_s3_lists_every_page_with_sizes_and_raises_on_a_failed_page(monkeypatch):
    pages = [
        {"Contents": [{"Key": "root/p/att/u/c1/t1/a.bin", "Size": 2}]},
        {"Contents": [{"Key": "root/p/att/u/c1/t2/b.bin", "Size": 3}]},
    ]
    seen = {}

    class _Paginator:
        def paginate(self, **kwargs):
            seen.update(kwargs)
            yield from pages

    class _Client:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return _Paginator()

    monkeypatch.setattr(S3StorageBackend, "_create_s3_client", lambda self, kwargs: _Client())
    backend = S3StorageBackend("synthetic-bucket", prefix="root", skip_bucket_check=True)

    assert backend.list_files("p/att/u/c1") == [("p/att/u/c1/t1/a.bin", 2), ("p/att/u/c1/t2/b.bin", 3)]
    assert seen == {"Bucket": "synthetic-bucket", "Prefix": "root/p/att/u/c1/"}

    def failing(**kwargs):
        yield pages[0]
        raise OSError("throttled")

    monkeypatch.setattr(_Paginator, "paginate", lambda self, **kw: failing(**kw))
    with pytest.raises(OSError):
        backend.list_files("p/att/u/c1")
