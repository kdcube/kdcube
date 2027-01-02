# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Files, secrets and Redis keys of one person go; those of somebody with a similar id stay."""

from __future__ import annotations

import fnmatch
import hashlib

import pytest

from kdcube_ai_app.ops.person_data import PersonIdentities
from kdcube_ai_app.ops.person_data.stores import (FolderStore, RedisStore, SecretStore, StoreRefused,
                                                  conversation_bases, count_all, platform_key_forms, remove_all)
from kdcube_ai_app.storage.storage import LocalFileSystemBackend

pytestmark = pytest.mark.asyncio
ANN = PersonIdentities("google:77", ("agent:x",), ("ann@example.org",))
HASH = hashlib.sha256(b"google:77").hexdigest()


class _Secrets:
    def __init__(self, *keys):
        self.keys = list(keys)

    async def list_secret_keys(self, inventory):
        assert inventory == "users.__keys"
        return list(self.keys)

    async def delete_many(self, keys):
        for key in list(keys):
            self.keys.remove(key)

    async def drop_empty_user_folders(self, user_id):
        return 0


class _Redis:
    def __init__(self, *keys):
        self.keys = {key.encode() for key in keys}

    async def scan_iter(self, match, count):
        for key in sorted(self.keys):
            if fnmatch.fnmatchcase(key.decode(), match):
                yield key
                yield key   # a scan may give a key twice

    async def delete(self, key):
        found = key in self.keys
        self.keys.discard(key)
        return int(found)


def _files(tmp_path, *names):
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")


def _left(tmp_path):
    return sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file())


async def test_folders_of_the_person_go_in_every_layout_and_similar_ones_stay(tmp_path):
    here = "cb/tenants/t/projects/p"
    theirs = [f"{here}/conversation/google:77/c1/a.json", f"{here}/conversation/registered/google:77/c1/b.json",
              f"{here}/attachments/google:77/c1/turn/f.png", f"{here}/executions/paid/agent:x/c1/out.txt"]
    others = [f"{here}/conversation/google:777/c1/a.json", f"{here}/conversation/77/c1/a.json",
              f"{here}/conversation/google:7/google:77/a.json", "cb/tenants/t/projects/q/conversation/google:77/c/a"]
    _files(tmp_path, *theirs, *others)
    store = FolderStore(LocalFileSystemBackend(str(tmp_path)), conversation_bases("cb", "t", "p"))
    assert (await store.count(ANN), await store.remove(ANN)) == (4, 4)
    assert (await store.count(ANN), await store.remove(ANN)) == (0, 0)
    assert _left(tmp_path) == sorted(others)


@pytest.mark.parametrize("subject", ["registered", "..", ".", "a/b", "a\\b", " ann"])
async def test_an_id_that_is_no_folder_of_its_own_stops_it_before_anything_goes(tmp_path, subject):
    _files(tmp_path, "cb/tenants/t/projects/p/conversation/registered/bob/c/a.json")
    redis = _Redis(f"quota_lock:t:p:{subject}:s:b")
    stores = [RedisStore(redis, platform_key_forms("t", "p")),
              FolderStore(LocalFileSystemBackend(str(tmp_path)), conversation_bases("cb", "t", "p"))]
    with pytest.raises(StoreRefused):
        await remove_all(stores, PersonIdentities(subject))
    assert len(_left(tmp_path)) == 1 and len(redis.keys) == 1


async def test_secrets_of_every_app_go_and_an_id_with_a_dot_is_not_mixed_up():
    secrets = _Secrets("users.google:77.secrets.k", "users.google:77.bundles.app@1.secrets.k", "users.agent:x.secrets.z",
                       "users.google:777.secrets.k", "users.google:77.more.secrets.k", "bundles.app.secrets.google:77")
    store = SecretStore(secrets)
    assert (await store.count(ANN), await store.remove(ANN), await store.count(ANN)) == (3, 3, 0)
    assert secrets.keys == ["users.google:777.secrets.k", "users.google:77.more.secrets.k",
                            "bundles.app.secrets.google:77"]


async def test_every_kind_of_key_goes_and_nobody_elses():
    session, limit = "t:p:kdcube:auth:bundle-session", "kdcube:economics:rl"
    theirs = [
        "t:p:kdcube:session:registered:google:77", "t:p:kdcube:session:paid:agent:x", f"{session}:user:google:77",
        f"{session}:user-version:google:77", f"{session}:user-sessions:google:77", f"{session}:lock:user:{HASH}",
        f"{session}:projection:abc:user-sessions:{HASH}", f"{limit}:app@1:t:p:google:77:reqs:day:20270102",
        f"{limit}:app@1:t:p:google:77:locks", f"{limit}:app@1:t:p:google:77:last_turn_at", f"{limit}:bundles:t:p:google:77",
        "kdcube:economics:plan.balance:user_credits:t:p:google:77", "quota_lock:t:p:google:77:plan:app@1",
        "t:p:kdcube:lock:conversation:t:p:google:77:c1", "kdcube:config:bundles:user-secrets:t:p:app@1:google:77"]
    others = [
        "t:p:kdcube:session:registered:google:777", "t:p:kdcube:session:registered:linkedin:google:77",
        "t:p:kdcube:session:registered:77", "t:q:kdcube:session:registered:google:77", f"{session}:session:google:77",
        f"{limit}:app@1:t:p:google:77:88:reqs:total", f"{limit}:app@1:t:q:google:77:reqs:total",
        f"{limit}:app@1:t:p:google:reqs:total", "quota_lock:t:p:google:77:88:plan:app@1", "t:p:kdcube:other:google:77"]
    redis = _Redis(*theirs, *others)
    store = RedisStore(redis, platform_key_forms("t", "p"))
    assert await count_all([store], ANN) == {"redis": len(theirs)}
    assert await remove_all([store], ANN) == {"redis": len(theirs)}
    assert redis.keys == {key.encode() for key in others}
    assert await remove_all([store], ANN) == {"redis": 0}


async def test_with_the_secrets_in_files_no_folder_keeps_the_persons_id(tmp_path):
    from kdcube_ai_app.infra.secrets.manager import SecretsFileSecretsManager, SecretsManagerConfig

    for name in ("secrets.yaml", "bundles.secrets.yaml"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    manager = SecretsFileSecretsManager(SecretsManagerConfig(
        provider="secrets-file", component="proc", global_secrets_yaml=(tmp_path / "secrets.yaml").as_uri(),
        bundle_secrets_yaml=(tmp_path / "bundles.secrets.yaml").as_uri()))
    for user in ("google:77", "agent:x", "google:777"):
        for app in ("one@1-0", "two@1-0"):
            await manager.set_user_secret(user_id=user, bundle_id=app, key="token", value="made-up")
    await manager.set_secret("bundles.one@1-0.secrets.shared", "made-up")
    folders = {path.name: path for path in tmp_path.rglob("users/*") if path.parent.parent.name == "one@1-0"}
    assert len(folders) == 3
    half = next(path for name, path in folders.items() if "777" not in name and "77" in name) / ".broken-off"
    half.write_text("made-up", encoding="utf-8")
    store = SecretStore(manager)
    assert (await store.count(ANN), await store.remove(ANN), await store.count(ANN)) == (4, 4, 0)
    left = [path.name for path in tmp_path.rglob("users/*")]
    assert len(left) == 2 and all("777" in name for name in left)
    assert await manager.get_user_secret(user_id="google:777", bundle_id="two@1-0", key="token") == "made-up"
    assert await manager.get_secret("bundles.one@1-0.secrets.shared") == "made-up"
    assert await store.remove(ANN) == 0


async def test_with_the_secrets_at_amazon_their_documents_go_and_nobody_elses(monkeypatch):
    from contextlib import asynccontextmanager
    from kdcube_ai_app.infra.secrets.manager import AwsSecretsManagerSecretsManager, SecretsManagerConfig, SecretsManagerError

    class Missing(Exception):
        response = {"Error": {"Code": "ResourceNotFoundException"}}

    class Amazon:
        def __init__(self):
            self.documents = {}

        async def get_secret_value(self, *, SecretId):
            if SecretId not in self.documents:
                raise Missing
            return {"SecretString": self.documents[SecretId]}

        async def put_secret_value(self, *, SecretId, SecretString):
            if SecretId not in self.documents:
                raise Missing
            self.documents[SecretId] = SecretString

        async def create_secret(self, *, Name, SecretString):
            self.documents[Name] = SecretString

        async def delete_secret(self, *, SecretId, ForceDeleteWithoutRecovery):
            assert ForceDeleteWithoutRecovery, "a deleted secret must not wait somewhere for days"
            del self.documents[SecretId]

    amazon = Amazon()

    @asynccontextmanager
    async def client():
        yield amazon

    manager = AwsSecretsManagerSecretsManager(SecretsManagerConfig(
        provider="aws-sm", component="test", aws_sm_prefix="made-up", tenant="t", project="p"))
    monkeypatch.setattr(manager, "_client_cm", client)
    store = SecretStore(manager)
    with pytest.raises(SecretsManagerError):   # no list of the secrets: nobody knows, so nothing is called empty
        await store.count(ANN)
    for user in ("google:77", "google:777", "agent:x"):
        await manager.set_user_secret(user_id=user, key="token", value="made-up")
        await manager.set_user_secret(user_id=user, bundle_id="one@1-0", key="token", value="made-up")
    await manager.set_secret("bundles.one@1-0.secrets.shared", "made-up")

    assert (await store.count(ANN), await store.remove(ANN), await store.count(ANN)) == (4, 4, 0)

    assert len(amazon.documents) == 4, "the other person's two, the app's own and the list"
    assert "google:77." not in "".join(amazon.documents.values()) and "agent:x" not in "".join(amazon.documents.values())
    assert await manager.get_user_secret(user_id="google:777", bundle_id="one@1-0", key="token") == "made-up"
    assert await manager.get_secret("bundles.one@1-0.secrets.shared") == "made-up"
    assert await store.remove(ANN) == 0
