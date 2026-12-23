# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Amazon clients are built once and kept; nothing they fetched is."""

from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("botocore")
pytest.importorskip("aiobotocore")

from kdcube_ai_app.apps.chat.sdk.storage.conversation_store import ConversationStore  # noqa: E402
from kdcube_ai_app.infra.aws import shared_clients  # noqa: E402
from kdcube_ai_app.infra.secrets.manager import (  # noqa: E402
    AwsSecretsManagerSecretsManager, SecretsManagerConfig,
)
from kdcube_ai_app.storage import storage as storage_module  # noqa: E402


class _Body:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def read(self, *_):
        return b"bytes"

    def close(self):
        self.closed = True


class _Amazon:
    """Stands in for boto3 and aioboto3 and counts what is built and asked."""

    def __init__(self):
        self.built, self.async_built, self.closed = [], [], []
        self.heads, self.reads, self.head_failures, self.open_failures = [], [], 0, 0
        self.value, self.gate, self.credentials, self.bodies = "one", None, True, []
        self.credential_misses = 0
        amazon = self

        class Client:
            def head_bucket(self, Bucket):
                amazon.heads.append(Bucket)
                if amazon.head_failures:
                    amazon.head_failures -= 1
                    raise OSError("synthetic outage")

        class AsyncClient:
            async def __aenter__(self):
                await asyncio.sleep(0)
                if amazon.open_failures:
                    amazon.open_failures -= 1
                    raise OSError("synthetic outage")
                return self

            async def __aexit__(self, *_exc):
                amazon.closed.append(self)

            async def get_object(self, Bucket, Key):
                amazon.bodies.append(_Body())
                return {"Body": amazon.bodies[-1]}

            async def get_secret_value(self, SecretId):
                amazon.reads.append(SecretId)
                value = amazon.value
                if amazon.gate is not None:
                    await amazon.gate.wait()
                return {"SecretString": value}

            async def put_secret_value(self, SecretId, SecretString):
                amazon.value = SecretString

        class Session:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def client(self, service, config=None):
                self.get_credentials()  # as the library does
                amazon.built.append((service, self.kwargs))
                return Client()

            def get_credentials(self):
                if amazon.credential_misses:
                    amazon.credential_misses -= 1
                    return None
                return object() if amazon.credentials else None

        class AsyncSession(Session):
            def client(self, service, config=None):
                amazon.async_built.append((service, self.kwargs))
                return AsyncClient()

            async def get_credentials(self):
                return object() if amazon.credentials else None

        self.boto3 = SimpleNamespace(Session=Session)
        self.aioboto3 = SimpleNamespace(Session=AsyncSession)


@pytest.fixture
def amazon(monkeypatch):
    fake = _Amazon()
    monkeypatch.setitem(sys.modules, "boto3", fake.boto3)
    monkeypatch.setitem(sys.modules, "aioboto3", fake.aioboto3)
    shared_clients._forget_all()
    storage_module._reachable_buckets.clear()
    yield fake
    shared_clients._forget_all()
    storage_module._reachable_buckets.clear()


def _secrets():
    return AwsSecretsManagerSecretsManager(SecretsManagerConfig(
        provider="aws-sm", component="proc", aws_region="eu-west-1", aws_sm_prefix="synthetic"))


def test_many_storage_backends_take_one_client_and_one_bucket_check(amazon):
    stores = [ConversationStore("s3://synthetic-bucket/root") for _ in range(10)]
    assert len(amazon.built) == 1
    assert amazon.heads == ["synthetic-bucket"]
    assert len({id(store.backend.s3_client) for store in stores}) == 1


def test_a_second_bucket_is_checked_and_keeps_its_own_path(amazon):
    first = storage_module.create_storage_backend("s3://one/a")
    second = storage_module.create_storage_backend("s3://two/b")
    assert amazon.heads == ["one", "two"]
    assert (first.bucket_name, second.bucket_name) == ("one", "two")
    assert first._get_s3_key("x") != second._get_s3_key("x")


def test_a_failed_bucket_check_is_not_remembered(amazon):
    amazon.head_failures = 1
    with pytest.raises(ConnectionError):
        storage_module.create_storage_backend("s3://synthetic-bucket/root")
    storage_module.create_storage_backend("s3://synthetic-bucket/root")
    assert len(amazon.heads) == 2


def test_two_accounts_never_share_a_client(amazon):
    one = shared_clients.shared_client("s3", aws_access_key_id="A", aws_secret_access_key="a")
    two = shared_clients.shared_client("s3", aws_access_key_id="B", aws_secret_access_key="b")
    assert one is not two
    assert one is shared_clients.shared_client("s3", aws_secret_access_key="a", aws_access_key_id="A", region_name=None)


def test_threads_that_start_together_build_one_client(amazon):
    start, got = threading.Barrier(8), []

    def use():
        start.wait()
        got.append(shared_clients.shared_client("s3"))

    threads = [threading.Thread(target=use) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(got) == 8 and len({id(client) for client in got}) == 1
    assert len(amazon.built) == 1


def test_async_reads_share_the_loops_client_and_each_loop_has_its_own(amazon):
    backend = storage_module.create_storage_backend("s3://synthetic-bucket/root")

    async def read():
        assert await asyncio.gather(*(backend.read_bytes_a("x") for _ in range(20))) == [b"bytes"] * 20

    asyncio.run(read())
    assert len(amazon.async_built) == 1
    asyncio.run(read())
    assert len(amazon.async_built) == 2
    assert len(shared_clients._loops) == 1  # the ended loop's clients went with it


@pytest.mark.asyncio
async def test_a_client_that_failed_to_open_is_tried_again(amazon):
    amazon.open_failures = 1
    with pytest.raises(OSError):
        async with shared_clients.shared_async_client("s3"):
            pass
    async with shared_clients.shared_async_client("s3") as client:
        assert client is not None
    assert len(amazon.async_built) == 2


@pytest.mark.asyncio
async def test_a_failure_nobody_waited_for_is_not_given_to_the_next_caller(amazon):
    amazon.open_failures = 1

    async def use():
        async with shared_clients.shared_async_client("s3"):
            pass

    first = asyncio.create_task(use())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    for _ in range(5):
        await asyncio.sleep(0)
    await use()
    assert len(amazon.async_built) == 2


def test_a_client_made_without_credentials_is_not_kept(amazon):
    amazon.credentials = False
    first = shared_clients.shared_client("s3")
    amazon.credentials = True
    second = shared_clients.shared_client("s3")
    assert first is not second
    assert second is shared_clients.shared_client("s3")


def test_credentials_that_come_while_a_client_is_made_do_not_keep_it(amazon):
    amazon.credential_misses = 1
    first = shared_clients.shared_client("s3")
    assert shared_clients.shared_client("s3") is not first


@pytest.mark.asyncio
async def test_an_async_client_made_without_credentials_ends_with_its_caller(amazon):
    amazon.credentials = False
    async with shared_clients.shared_async_client("s3") as first:
        assert amazon.closed == []
    assert amazon.closed == [first]
    amazon.credentials = True
    async with shared_clients.shared_async_client("s3") as second:
        pass
    async with shared_clients.shared_async_client("s3") as third:
        pass
    assert second is third and second is not first
    assert amazon.closed == [first]


@pytest.mark.asyncio
async def test_a_download_left_halfway_closes_its_response(amazon):
    backend = storage_module.create_storage_backend("s3://synthetic-bucket/root")
    pieces = backend.iter_bytes_a("x")
    assert await anext(pieces) == b"bytes"
    assert not hasattr(amazon.bodies[0], "closed")
    await pieces.aclose()
    assert amazon.bodies[0].closed
    await backend.read_bytes_a("x")
    assert amazon.bodies[1].closed


@pytest.mark.asyncio
async def test_closing_closes_once_and_the_next_use_opens_anew(amazon):
    async with shared_clients.shared_async_client("s3"):
        pass
    assert amazon.closed == []
    await shared_clients.close_shared_async_clients()
    await shared_clients.close_shared_async_clients()
    assert len(amazon.closed) == 1
    async with shared_clients.shared_async_client("s3"):
        pass
    assert len(amazon.async_built) == 2


@pytest.mark.asyncio
async def test_secret_lookups_together_share_one_read_and_keep_nothing(amazon):
    manager = _secrets()
    assert await asyncio.gather(*(
        manager._get_secret_string_by_id("doc", strict=False) for _ in range(20))) == ["one"] * 20
    assert amazon.reads == ["doc"]
    amazon.value = "two"
    assert await manager._get_secret_string_by_id("doc", strict=False) == "two"
    assert len(amazon.async_built) == 1


@pytest.mark.asyncio
async def test_a_strict_read_is_its_own(amazon):
    manager = _secrets()
    await asyncio.gather(*(manager._get_secret_string_by_id("doc", strict=True) for _ in range(3)))
    assert len(amazon.reads) == 3


@pytest.mark.asyncio
async def test_a_lookup_after_a_write_never_joins_a_read_from_before_it(amazon):
    manager = _secrets()
    amazon.gate = asyncio.Event()
    before = asyncio.create_task(manager._get_secret_string_by_id("doc", strict=False))
    while not amazon.reads:
        await asyncio.sleep(0)
    await manager._put_secret_string_by_id("doc", "new", key="doc")
    after = asyncio.create_task(manager._get_secret_string_by_id("doc", strict=False))
    await asyncio.sleep(0)
    amazon.gate.set()
    assert await before == "one"
    assert await after == "new"


@pytest.mark.asyncio
async def test_one_callers_cancellation_leaves_the_read_to_the_others(amazon):
    manager = _secrets()
    amazon.gate = asyncio.Event()
    first, second = (asyncio.create_task(manager._get_secret_string_by_id("doc", strict=False)) for _ in range(2))
    while not amazon.reads:
        await asyncio.sleep(0)
    first.cancel()
    amazon.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == "one"
    assert amazon.reads == ["doc"]
