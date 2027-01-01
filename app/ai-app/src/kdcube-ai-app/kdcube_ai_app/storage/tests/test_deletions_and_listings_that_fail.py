"""A listing or a deletion that fails says so.

An empty listing, "not there" and a finished deletion are answers the store
gave. When it gave none, or left a file behind, the call raises: callers drop
their records after a deletion, and would lose sight of files still there.
"""
import asyncio
import os

import pytest

botocore_exceptions = pytest.importorskip("botocore.exceptions")
ClientError = botocore_exceptions.ClientError

from kdcube_ai_app.apps.chat.sdk.storage.ai_bundle_storage import BundleArtifactStorage  # noqa: E402
from kdcube_ai_app.storage.storage import (  # noqa: E402
    InMemoryStorageBackend,
    LocalFileSystemBackend,
    S3StorageBackend,
    StorageUnavailableError,
)


def _error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Synthetic")


class _Bucket:
    """The objects of a made-up bucket, which calls fail, and which keys S3 keeps when asked to delete them."""

    def __init__(self, *keys):
        self.keys, self.failing, self.kept = set(keys), {}, set()

    def call(self, name):
        if name in self.failing:
            raise self.failing[name]

    def head_object(self, Bucket, Key):
        self.call("head")
        if Key not in self.keys:
            raise _error("404", 404)
        return {}

    def page(self, Prefix="", Delimiter=None, **_):
        self.call("list")
        contents, folders = [], set()
        for key in sorted(k for k in self.keys if k.startswith(Prefix)):
            rest = key[len(Prefix):]
            if Delimiter and Delimiter in rest:
                folders.add(Prefix + rest.split(Delimiter)[0] + Delimiter)
            else:
                contents.append({"Key": key, "Size": 1})
        page = {"KeyCount": len(contents) + len(folders)}
        if contents:
            page["Contents"] = contents
        if folders:
            page["CommonPrefixes"] = [{"Prefix": f} for f in sorted(folders)]
        return page

    def delete_object(self, Bucket, Key):
        self.call("delete")
        self.keys.discard(Key)
        return {}

    def delete_objects(self, Bucket, Delete):
        self.call("delete")
        asked = {o["Key"] for o in Delete["Objects"]}
        self.keys -= asked - self.kept
        return {"Errors": [{"Key": k, "Code": "InternalError"} for k in sorted(asked & self.kept)]}


class _Sync:
    def __init__(self, bucket):
        self.b = bucket
        self.head_object, self.delete_object = bucket.head_object, bucket.delete_object
        self.delete_objects = bucket.delete_objects

    def list_objects(self, **kw):
        return self.b.page(**kw)

    list_objects_v2 = list_objects

    def get_paginator(self, _name):
        bucket = self.b

        class _Paginator:
            def paginate(self, **kw):
                yield bucket.page(**kw)

        return _Paginator()


class _Async:
    def __init__(self, bucket):
        self.b = bucket

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def head_object(self, **kw):
        return self.b.head_object(**kw)

    async def delete_object(self, **kw):
        return self.b.delete_object(**kw)

    async def delete_objects(self, **kw):
        return self.b.delete_objects(**kw)

    def get_paginator(self, _name):
        bucket = self.b

        class _Paginator:
            async def paginate(self, **kw):
                yield bucket.page(**kw)

        return _Paginator()


KEYS = ("root/a/file.bin", "root/a/sub/one.bin", "root/a/sub/two.bin")


@pytest.fixture
def s3(monkeypatch):
    bucket = _Bucket(*KEYS)

    async def _client(self):
        return _Async(bucket)

    monkeypatch.setattr(S3StorageBackend, "_create_s3_client", lambda self, kwargs: _Sync(bucket))
    monkeypatch.setattr(S3StorageBackend, "_get_async_client", _client)
    return S3StorageBackend("synthetic-bucket", prefix="root", skip_bucket_check=True), bucket


def _run(backend, name, *args):
    """Call the method, or its async form when the name ends with `_a`."""
    result = getattr(backend, name)(*args)
    return asyncio.run(result) if name.endswith("_a") else result


BOTH = lambda name: [name, name + "_a"]  # noqa: E731
OUTAGES = [_error("SlowDown", 503), _error("AccessDenied", 403), _error("NoSuchBucket", 404),
           botocore_exceptions.EndpointConnectionError(endpoint_url="https://s3.example")]


@pytest.mark.parametrize("failure", OUTAGES, ids=lambda f: type(f).__name__ + str(getattr(f, "response", {}).get("Error", "")))
@pytest.mark.parametrize("name,args", [
    *((n, ("a/sub",)) for n in BOTH("exists") + BOTH("list_dir") + BOTH("list_files") + BOTH("delete") + BOTH("delete_tree")),
    *((n, ("a/sub", "o")) for n in BOTH("list_with_prefix")),
])
def test_s3_a_listing_without_an_answer_raises(s3, name, args, failure):
    backend, bucket = s3
    bucket.failing["list"] = failure
    with pytest.raises(StorageUnavailableError):
        _run(backend, name, *args)
    assert bucket.keys == set(KEYS)


@pytest.mark.parametrize("name", BOTH("exists"))
def test_s3_a_file_nobody_could_look_at_is_not_reported_missing(s3, name):
    backend, bucket = s3
    bucket.failing["head"] = _error("SlowDown", 503)
    with pytest.raises(StorageUnavailableError):
        _run(backend, name, "a/file.bin")


@pytest.mark.parametrize("name", BOTH("exists"))
def test_s3_files_folders_and_nothing_are_still_told_apart(s3, name):
    backend, _ = s3
    assert [_run(backend, name, p) for p in ("a/file.bin", "a/sub", "a/none")] == [True, True, False]


@pytest.mark.parametrize("name", BOTH("delete") + BOTH("delete_tree"))
@pytest.mark.parametrize("path", ["a/file.bin", "a/sub"], ids=["file", "folder"])
def test_s3_a_refused_deletion_raises(s3, name, path):
    backend, bucket = s3
    bucket.failing["delete"] = _error("AccessDenied", 403)
    with pytest.raises(StorageUnavailableError):
        _run(backend, name, path)
    assert bucket.keys == set(KEYS)


@pytest.mark.parametrize("name", BOTH("delete") + BOTH("delete_tree"))
def test_s3_one_object_left_behind_raises_although_s3_answered(s3, name):
    backend, bucket = s3
    bucket.kept = {"root/a/sub/two.bin"}
    with pytest.raises(StorageUnavailableError) as raised:
        _run(backend, name, "a/sub")
    assert raised.value.retryable is True and raised.value.code == "InternalError"

    bucket.kept = set()
    _run(backend, name, "a/sub")
    assert bucket.keys == {"root/a/file.bin"}


@pytest.mark.parametrize("name", BOTH("delete") + BOTH("delete_tree"))
def test_s3_what_is_not_there_is_no_failure(s3, name):
    backend, bucket = s3
    _run(backend, name, "a/none")
    assert bucket.keys == set(KEYS)


@pytest.mark.parametrize("name", BOTH("delete_tree"))
def test_s3_a_single_file_is_deleted_and_counted_too(s3, name):
    backend, bucket = s3
    assert [_run(backend, name, p) for p in ("a/file.bin", "a/file.bin", "a/sub")] == [1, 0, 2]
    assert bucket.keys == set()


# ---------- the local disk ----------


@pytest.mark.parametrize("name", BOTH("delete_tree"))
@pytest.mark.parametrize("store", ["s3", "memory"])
def test_a_folder_named_as_one_leaves_the_file_of_the_same_name(s3, name, store):
    """An object store can hold both "staging/item" and "staging/item/chunk"."""
    backend, bucket = s3
    held = ("staging/item", "staging/item/chunk", "staging/item-2")
    if store == "s3":
        bucket.keys = {f"root/{key}" for key in held}
        left = lambda: sorted(key.removeprefix("root/") for key in bucket.keys)  # noqa: E731
    else:
        backend = InMemoryStorageBackend()
        for key in held:
            backend.write_bytes(key, b"x")
        left = lambda: sorted(key for key in held if key != "staging/item/chunk" and backend.exists(key))  # noqa: E731
    assert _run(backend, name, "staging/item/") == 1
    assert _run(backend, name, "staging/item/") == 0, "asked again, the empty folder takes nothing else"
    assert left() == ["staging/item", "staging/item-2"]
    assert _run(backend, name, "staging/item") == 1 and left() == ["staging/item-2"]


@pytest.fixture
def local(tmp_path):
    backend = LocalFileSystemBackend(str(tmp_path))
    for key in KEYS:
        backend.write_bytes(key.removeprefix("root/"), b"x")
    return backend


def _refuse(monkeypatch, name, error=PermissionError):
    """Make the disk refuse to remove files of this name."""
    real = os.unlink

    def unlink(path, *args, **kw):
        if os.path.basename(os.fspath(path)) == name:
            raise error(name)
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "unlink", unlink)


@pytest.mark.parametrize("name", BOTH("delete") + BOTH("delete_tree"))
@pytest.mark.parametrize("path,kept", [("a/file.bin", "file.bin"), ("a/sub", "one.bin")], ids=["file", "folder"])
def test_local_a_refused_deletion_raises(local, monkeypatch, name, path, kept):
    with monkeypatch.context() as patched:
        _refuse(patched, kept)
        with pytest.raises(PermissionError):
            _run(local, name, path)
    if path == "a/sub":  # the rest of the folder is gone all the same
        assert local.list_files("a/sub") == [("a/sub/one.bin", 1)]
    _run(local, name, path)
    assert not local.exists(path)


@pytest.mark.parametrize("name", BOTH("delete") + BOTH("delete_tree"))
def test_local_a_file_somebody_else_removed_meanwhile_is_no_failure(local, monkeypatch, name):
    real = os.unlink

    def unlink(path, *args, **kw):
        real(path, *args, **kw)
        raise FileNotFoundError(path)

    monkeypatch.setattr(os, "unlink", unlink)
    _run(local, name, "a/sub")
    assert not local.exists("a/sub")


@pytest.mark.parametrize("name", BOTH("list_files"))
def test_local_a_folder_that_cannot_be_read_is_not_an_empty_one(local, monkeypatch, name):
    real = os.scandir

    def scandir(path="."):
        if os.path.basename(os.fspath(path)) == "sub":
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError):
        _run(local, name, "a")


# ---------- the storage of an app ----------


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads every folder")
@pytest.mark.parametrize("name", ["list_with_prefix", "list_with_prefix_a", "list_dir", "list_dir_a"])
def test_local_a_folder_without_the_right_to_read_it_raises(tmp_path, name):
    backend = LocalFileSystemBackend(str(tmp_path))
    backend.write_text("day/one.json", "{}")
    args = ("day", "o") if "prefix" in name else ("day",)
    assert _run(backend, name, *args) == ["one.json"]
    (tmp_path / "day").chmod(0)
    try:
        with pytest.raises(PermissionError):
            _run(backend, name, *args)
    finally:
        (tmp_path / "day").chmod(0o700)


def test_local_a_prefix_is_taken_letter_by_letter(tmp_path):
    backend = LocalFileSystemBackend(str(tmp_path))
    for name in ("a[1].json", "a1.json", "b.json", "a/inside.json"):
        backend.write_text(name, "{}")
    assert backend.list_with_prefix("", "a[") == ["a[1].json"] and sorted(backend.list_with_prefix("", "a")) == ["a1.json", "a[1].json"]


def _app(backend):
    storage = BundleArtifactStorage.__new__(BundleArtifactStorage)
    storage.backend, storage._bundle_root = backend, "a"
    return storage


def test_an_app_hears_that_its_folder_or_file_is_still_there(s3, local, monkeypatch):
    backend, bucket = s3
    bucket.kept = {"root/a/sub/one.bin"}
    with pytest.raises(StorageUnavailableError):
        _app(backend).delete("sub/")
    bucket.failing["delete"] = _error("SlowDown", 503)
    with pytest.raises(StorageUnavailableError):
        _app(backend).delete("file.bin")

    _refuse(monkeypatch, "one.bin")
    with pytest.raises(PermissionError):
        _app(local).delete("sub/")


def test_an_app_deletes_a_folder_in_every_store_and_hears_how_much(s3, local):
    memory = InMemoryStorageBackend()
    for key in KEYS:
        memory.write_bytes(key.removeprefix("root/"), b"x")
    for backend in (s3[0], local, memory):
        app = _app(backend)
        assert app.delete("sub/") == 2
        assert app.delete("sub/") == 0
        assert backend.exists("a/file.bin")


def test_an_apps_folder_goes_without_the_file_of_the_same_name(s3):
    backend, bucket = s3
    bucket.keys.add("root/a/sub")
    app = _app(backend)
    assert [app.delete("sub/"), app.delete("sub/")] == [2, 0] and bucket.keys == {"root/a/sub", "root/a/file.bin"}


def test_local_a_file_is_no_folder(local):
    assert local.delete_tree("a/file.bin/") == 0 and local.exists("a/file.bin")
