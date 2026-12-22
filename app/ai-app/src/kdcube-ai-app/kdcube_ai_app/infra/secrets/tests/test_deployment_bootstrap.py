import asyncio
import copy
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

import kdcube_ai_app.infra.secrets.manager as providers
from kdcube_ai_app.infra.secrets import deployment_bootstrap as bootstrap
from kdcube_ai_app.infra.secrets.manager import (
    AwsSecretsManagerSecretsManager, InMemorySecretsManager, ISecretsManager,
    SecretsFileSecretsManager, SecretsManagerConfig, SecretsManagerError,
    SecretsManagerWriteError, SecretsServiceSecretsManager,
)


def descriptor(refresh="oauth_original.refresh_signing_secret", management=bootstrap.MANAGEMENT_SIGNER):
    return {"bundles": {"items": [{"id": bootstrap.HUB_ID, "config": {"connections": {
        "delegated_credentials": {
            "oauth": {"original_exchange": {"refresh_signing_secret_ref": refresh}},
            "admission": {"services": {"kdcube-management": {"secret_ref": management}}},
        },
    }}}]}}


class AwsError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class Aws:
    def __init__(self):
        self.data = {}
        self.error = None
        self.writes = []

    async def get_secret_value(self, *, SecretId):
        await asyncio.sleep(0)
        if self.error:
            raise AwsError(self.error)
        if SecretId not in self.data:
            raise AwsError("ResourceNotFoundException")
        return {"SecretString": self.data[SecretId]}

    async def put_secret_value(self, *, SecretId, SecretString):
        if SecretId not in self.data:
            raise AwsError("ResourceNotFoundException")
        self.data[SecretId] = SecretString
        self.writes.append(SecretId)

    async def create_secret(self, *, Name, SecretString):
        if Name in self.data:
            raise AwsError("ResourceExistsException")
        self.data[Name] = SecretString
        self.writes.append(Name)


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return self.body


class Http:
    def __init__(self):
        self.data, self.writes = {}, []
        self.error = None
        self.durable = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def get(self, url, **_):
        await asyncio.sleep(0)
        if url.endswith("/health"):
            return Response(200, {"status": "ok", "vault": {"ok": True, "code": "ok"}}) if self.durable else Response(200, {"status": "ok"})
        if self.error:
            return Response(self.error, {})
        key = unquote(url.rsplit("/", 1)[-1])
        return Response(200, {"value": self.data[key]}) if key in self.data else Response(404, {})

    async def post(self, url, *, json, **_):
        assert json["expected_generation"] == 0
        key = json["key"]
        if key in self.data:
            return Response(409, {})
        self.data[key] = json["value"]
        self.writes.append(key)
        return Response(200, {"status": "ok", "generation": 1})


@pytest.fixture(params=["memory", "file", "service", "aws"])
def backend(request, tmp_path, monkeypatch):
    kind = request.param
    io = None
    if kind == "memory":
        manager = InMemorySecretsManager()
    elif kind == "file":
        monkeypatch.setenv("KDCUBE_SECRETS_OWNER_UID", str(os.getuid()))
        manager = SecretsFileSecretsManager(SecretsManagerConfig(
            provider="secrets-file", component="test", runtime_secrets_root=str(tmp_path / "secrets"),
            global_secrets_yaml=(tmp_path / "secrets.yaml").as_uri(),
        ))
    elif kind == "service":
        io = Http()
        monkeypatch.setattr(providers, "_get_httpx", lambda: SimpleNamespace(AsyncClient=lambda **_: io))
        manager = SecretsServiceSecretsManager(SecretsManagerConfig(
            provider="secrets-service", component="test", url="http://fixture", token="reader", admin_token="writer",
        ))
    else:
        io = Aws()
        manager = AwsSecretsManagerSecretsManager(SecretsManagerConfig(
            provider="aws-sm", component="test", aws_sm_prefix="fixture", tenant="t", project="p",
        ))

        @asynccontextmanager
        async def client():
            yield io

        monkeypatch.setattr(manager, "_client_cm", client)
        lock = asyncio.Lock()

        async def acquire(_):
            await lock.acquire()
            return lock, "held"

        async def release(*_, **__):
            lock.release()

        monkeypatch.setattr(manager, "_acquire_distributed_lock", acquire)
        monkeypatch.setattr(manager, "_release_distributed_lock", release)
    return kind, manager, io


@pytest.mark.asyncio
async def test_fresh_refresh_and_one_missing_preserve_provider_values(backend, monkeypatch, capsys):
    _, manager, _ = backend
    bundles = descriptor()
    created = await bootstrap.ensure_hub_signers(manager, bundles=bundles)
    assert len(created) == 3
    original = {key: await manager.get_secret_strict(key) for key in created}
    assert len(set(original.values())) == 3
    assert all(len(value) == 64 and bytes.fromhex(value) for value in original.values())
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap.secrets, "token_hex", lambda *_: pytest.fail("all-present generated a value"))
        assert await bootstrap.ensure_hub_signers(manager, bundles=bundles) == ()
    missing = created[1]
    if backend[0] in {"memory", "file"}:
        await manager.delete_secret(missing)
    if backend[0] == "service":
        backend[2].data.pop(missing)
    elif backend[0] == "aws":
        payload = json.loads(backend[2].data[manager._secret_id(missing)])
        providers._delete_nested_value(payload, manager._tail_for_key(missing))
        backend[2].data[manager._secret_id(missing)] = json.dumps(payload)
    assert await bootstrap.ensure_hub_signers(manager, bundles=bundles) == (missing,)
    assert all([await manager.get_secret_strict(key) == value for key, value in original.items() if key != missing])
    output = capsys.readouterr()
    assert not output.out and not output.err


@pytest.mark.asyncio
async def test_concurrent_creation_preserves_one_winner_and_verifies_it(backend):
    _, manager, _ = backend
    other = copy.copy(manager)
    if backend[0] == "aws":
        other._write_lock = asyncio.Lock()
    first, second = await asyncio.gather(
        bootstrap.ensure_hub_signers(manager, bundles=descriptor()),
        bootstrap.ensure_hub_signers(other, bundles=descriptor()),
    )
    assert len(first) + len(second) == 3
    assert not set(first) & set(second)
    assert all([await manager.get_secret_strict(key) is not None for key in first + second])


@pytest.mark.asyncio
async def test_configured_references_and_existing_seed_are_respected(backend):
    _, manager, _ = backend
    bundles = descriptor("custom.refresh", "custom.management")
    seed = {"bundles": {"items": [{"id": bootstrap.HUB_ID, "secrets": {
        "custom": {"refresh": "known-seed-" + "x" * 40},
    }}]}}
    keys = await bootstrap.ensure_hub_signers(manager, bundles=bundles, seed_bundles=seed)
    assert f"bundles.{bootstrap.HUB_ID}.secrets.custom.refresh" in keys
    assert await manager.get_secret_strict(keys[0]) == "known-seed-" + "x" * 40
    assert await manager.get_secret_strict(f"bundles.{bootstrap.HUB_ID}.secrets.{bootstrap.REFRESH_SIGNER}") is None


@pytest.mark.asyncio
async def test_retry_after_partial_creation_preserves_first_key(backend, monkeypatch):
    _, manager, _ = backend
    original_create = manager.create_bundle_secret
    calls = []

    async def fail_second(key, value):
        calls.append(key)
        if len(calls) == 2:
            raise SecretsManagerWriteError("provider unavailable")
        return await original_create(key, value)

    with monkeypatch.context() as patch:
        patch.setattr(manager, "create_bundle_secret", fail_second)
        with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_create_unavailable"):
            await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    first = await manager.get_secret_strict(calls[0])
    assert len(await bootstrap.ensure_hub_signers(manager, bundles=descriptor())) == 2
    assert await manager.get_secret_strict(calls[0]) == first


@pytest.mark.asyncio
async def test_unsupported_provider_with_present_keys_is_a_noop():
    class ReadOnly(ISecretsManager):
        provider_type = "read-only"

        async def get_secret(self, key):
            return "existing-" + "x" * 40

    assert await bootstrap.ensure_hub_signers(ReadOnly(), bundles=descriptor()) == ()


@pytest.mark.asyncio
async def test_unsupported_provider_with_missing_key_refuses():
    class ReadOnly(ISecretsManager):
        provider_type = "read-only"

        async def get_secret(self, key):
            return None

    with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_create_unavailable"):
        await bootstrap.ensure_hub_signers(ReadOnly(), bundles=descriptor())


@pytest.mark.asyncio
@pytest.mark.parametrize("backend,error", [
    ("service", 403), ("service", 503), ("aws", "AccessDeniedException"), ("aws", "InternalServiceError"),
], indirect=["backend"])
async def test_remote_read_failure_is_not_absence(backend, error):
    kind, manager, io = backend
    io.error = error
    with pytest.raises(SecretsManagerError):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    assert io.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["service"], indirect=True)
async def test_service_missing_key_refuses_ephemeral_backend(backend):
    _, manager, io = backend
    io.durable = False
    with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_create_unavailable"):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    assert io.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["file", "service", "aws"], indirect=True)
async def test_unparseable_provider_record_refuses_without_writing(backend):
    kind, manager, io = backend
    if kind == "file":
        store = manager._user_store()
        store.set_app(bundle_id=bootstrap.HUB_ID, key=bootstrap.REFRESH_SIGNER, value="existing")
        path = store.app_path(bundle_id=bootstrap.HUB_ID, key=bootstrap.REFRESH_SIGNER)
        path.write_text("invalid-json")
        before = path.read_bytes()
    elif kind == "aws":
        io.data[f"fixture/bundles/{bootstrap.HUB_ID}/secrets"] = "invalid-json"
    elif kind == "service":
        async def malformed(*_, **__):
            return Response(200, {"unexpected": "payload"})
        io.get = malformed
    with pytest.raises(SecretsManagerError):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    if kind == "file":
        assert path.read_bytes() == before
    else:
        assert io.writes == []


@pytest.mark.parametrize("refresh,management", [(None, bootstrap.MANAGEMENT_SIGNER), ("../escape", "mgmt"), ("same", "same")])
def test_invalid_or_colliding_references_refuse(refresh, management):
    with pytest.raises(SecretsManagerError):
        bootstrap.signing_paths(descriptor(refresh, management)["bundles"]["items"][0]["config"])


def test_management_consumer_reference_must_match_admission():
    with pytest.raises(SecretsManagerError, match="must_match"):
        bootstrap.signing_paths(descriptor()["bundles"]["items"][0]["config"], management_secret_ref="different")


def test_module_error_does_not_expose_provider_details(monkeypatch, capsys):
    async def fail():
        raise RuntimeError("sensitive-provider-value")
    monkeypatch.setattr(bootstrap, "_run", fail)
    assert bootstrap.main() == 1
    assert "sensitive-provider-value" not in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["file"], indirect=True)
async def test_unsafe_file_permissions_are_not_a_missing_secret(backend):
    _, manager, _ = backend
    store = manager._user_store()
    store.set_app(bundle_id=bootstrap.HUB_ID, key=bootstrap.REFRESH_SIGNER, value="existing")
    path = store.app_path(bundle_id=bootstrap.HUB_ID, key=bootstrap.REFRESH_SIGNER)
    path.chmod(0o644)
    with pytest.raises(SecretsManagerError):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    assert json.loads(path.read_text())["value"] == "existing"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aws"], indirect=True)
async def test_aws_missing_key_requires_the_existing_deployment_lock(backend, monkeypatch):
    _, manager, io = backend

    async def no_lock(_):
        return None, None

    monkeypatch.setattr(manager, "_acquire_distributed_lock", no_lock)
    with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_create_unavailable"):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    assert io.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aws"], indirect=True)
async def test_aws_add_absent_preserves_unrelated_keys_and_refuses_parent_collision(backend):
    _, manager, io = backend
    doc = f"fixture/bundles/{bootstrap.HUB_ID}/secrets"
    io.data[doc] = json.dumps({"unrelated": "existing", "oauth_original": "parent-value"})
    before = io.data[doc]
    with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_create_unavailable"):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    assert io.data[doc] == before
    assert io.writes == []
    io.data[doc] = json.dumps({"unrelated": "existing"})
    assert len(await bootstrap.ensure_hub_signers(manager, bundles=descriptor())) == 3
    assert json.loads(io.data[doc])["unrelated"] == "existing"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [1, 31, 4097])
async def test_invalid_explicit_refresh_seed_is_refused_without_publishing(size):
    manager = InMemorySecretsManager()
    seed = {"bundles": {"items": [{"id": bootstrap.HUB_ID, "secrets": {
        "oauth_original": {"refresh_signing_secret": "x" * size},
    }}]}}
    with pytest.raises(bootstrap.DeploymentBootstrapError, match="invalid_signing_seed_length") as caught:
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor(), seed_bundles=seed)
    assert caught.value.key == f"bundles.{bootstrap.HUB_ID}.secrets.{bootstrap.REFRESH_SIGNER}"
    assert await manager.list_all_secret_keys() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["aws"], indirect=True)
async def test_aws_expired_lease_refuses_bootstrap_even_after_write(backend, monkeypatch):
    _, manager, io = backend

    class ExpiredLease:
        async def eval(self, *args):
            return 0

    async def acquire(_):
        return ExpiredLease(), "expired-token"

    monkeypatch.setattr(manager, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(manager, "_release_distributed_lock",
                        AwsSecretsManagerSecretsManager._release_distributed_lock.__get__(manager))
    with pytest.raises(bootstrap.DeploymentBootstrapError, match="provider_write_lease_lost"):
        await bootstrap.ensure_hub_signers(manager, bundles=descriptor())
    # Detection cannot undo a completed AWS put; do not claim success or rotate it.
    assert io.writes


def test_main_reports_finite_seed_reason_and_key_only(monkeypatch, capsys):
    key = f"bundles.{bootstrap.HUB_ID}.secrets.{bootstrap.REFRESH_SIGNER}"

    async def fail():
        raise bootstrap.DeploymentBootstrapError("invalid_signing_seed_length", key)

    monkeypatch.setattr(bootstrap, "_run", fail)
    assert bootstrap.main() == 1
    assert capsys.readouterr().out.strip() == (
        f"Connection Hub signing secret bootstrap refused: invalid_signing_seed_length [{key}]"
    )


@pytest.mark.asyncio
async def test_real_host_vault_http_app_maps_conflict_to_409_and_reads_race_winner(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path

    import httpx
    from kdcube_ai_app.infra.secrets.host_vault.broker import BrokerReadResult, BrokerResult
    from kdcube_ai_app.infra.secrets.host_vault.protocol import ErrorCode

    for name in ("host-vault-client.crt", "host-vault-client.key", "host-vault-ca.crt"):
        (tmp_path / name).write_text("synthetic identity; no TLS connection is made")
    monkeypatch.setenv("KDCUBE_HOST_VAULT_IDENTITY_DIR", str(tmp_path))
    monkeypatch.setenv("KDCUBE_HOST_VAULT_ADDR", "127.0.0.1:1")
    monkeypatch.setenv("KDCUBE_SECRETS_TENANT", "fixture")
    monkeypatch.setenv("KDCUBE_SECRETS_PROJECT", "fixture")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(tmp_path / "absent-assembly.yaml"))
    script = Path(__file__).resolve().parents[6] / "deployment/docker/all_in_one_kdcube/secrets/host_vault/broker_server.py"
    spec = importlib.util.spec_from_file_location("broker_http_app_under_test", script)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    winner = "another-bootstrap-winner-" + "x" * 40
    values = {}

    class RacingBroker:
        def health(self):
            return {"ok": True, "code": "ok"}

        def read(self, *, application, key):
            return BrokerReadResult(True, ErrorCode.OK, values[key], 1) if key in values else BrokerReadResult(False, ErrorCode.NOT_FOUND)

        def set(self, *, application, key, value, expected_generation):
            assert expected_generation == 0
            values[key] = winner
            return BrokerResult(False, ErrorCode.CONFLICT)

    monkeypatch.setattr(module, "BROKER", RacingBroker())
    monkeypatch.setattr(module, "ADMIN_TOKEN", "writer")
    monkeypatch.setattr(module, "READ_TOKENS", {"reader"})
    transport = httpx.ASGITransport(app=module.app)
    monkeypatch.setattr(providers, "_get_httpx", lambda: SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
    ))
    manager = SecretsServiceSecretsManager(SecretsManagerConfig(
        provider="secrets-service", component="test", url="http://fixture", token="reader", admin_token="writer",
    ))
    # Exercise the actual HTTP /set mapping, then the manager's loser readback.
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post("http://fixture/set", json={"key": "bundles.connection-hub@1-0.secrets.probe", "value": "candidate", "expected_generation": 0}, headers={"X-KDCUBE-ADMIN-TOKEN": "writer"})
    assert response.status_code == 409
    assert response.json() == {"detail": ErrorCode.CONFLICT.value}
    values.clear()
    assert await bootstrap.ensure_hub_signers(manager, bundles=descriptor()) == ()
    assert len(values) == 3 and set(values.values()) == {winner}


@pytest.mark.asyncio
async def test_a_seed_written_as_a_secret_record_is_used_as_its_value(backend):
    """A descriptor seed may be a secret record; its value is the seed, never the mapping."""
    _, manager, _ = backend
    bundles = descriptor()
    seed_value = "ab" * 32
    seed = descriptor()
    seed["bundles"]["items"][0]["secrets"] = {
        "oauth_original": {"refresh_signing_secret": {"_secret": "v1", "value": seed_value, "description": "seed"}},
    }
    created = await bootstrap.ensure_hub_signers(manager, bundles=bundles, seed_bundles=seed)
    stored = [await manager.get_secret_strict(key) for key in created]
    assert seed_value in stored


@pytest.mark.asyncio
async def test_an_aws_create_beneath_a_secret_record_is_refused_before_any_write(backend):
    """A create-only write under a record is refused, and neither the value nor the inventory moves."""
    kind, manager, io = backend
    if kind != "aws":
        pytest.skip("grouped documents exist only in the AWS provider")
    key = "bundles.app@1.secrets.group.token"
    io.data[manager._secret_id(key)] = json.dumps({"group": {"_secret": "v1", "value": "kept"}})
    with pytest.raises(providers.SecretsManagerWriteError, match="secret_key_beneath_record"):
        await manager.create_bundle_secret(key, "new")
    assert io.writes == []
    assert json.loads(io.data[manager._secret_id(key)]) == {"group": {"_secret": "v1", "value": "kept"}}


@pytest.mark.asyncio
async def test_an_aws_create_over_a_secret_record_reports_it_present(backend):
    kind, manager, io = backend
    if kind != "aws":
        pytest.skip("grouped documents exist only in the AWS provider")
    key = "bundles.app@1.secrets.token"
    io.data[manager._secret_id(key)] = json.dumps({"token": {"_secret": "v1", "value": "kept", "labels": ["a"]}})
    assert await manager.create_bundle_secret(key, "new") is False
    assert await manager.get_secret_strict(key) == "kept"
    assert io.writes == []


@pytest.mark.asyncio
async def test_the_card_pass_key_is_made_when_missing_and_left_alone_when_present(backend, monkeypatch, capsys):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    _, manager, _ = backend
    assert await bootstrap.ensure_card_pass_key(manager, bundles={"bundles": {"items": []}}) == ()
    assert await manager.get_secret_strict(bootstrap.CARD_PASS_SIGNING_KEY) is None
    created = await bootstrap.ensure_card_pass_key(manager, bundles=descriptor())
    assert created == (bootstrap.CARD_PASS_SIGNING_KEY,)
    stored = await manager.get_secret_strict(bootstrap.CARD_PASS_SIGNING_KEY)
    key = serialization.load_pem_private_key(stored.encode("ascii"), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, "_new_card_pass_key", lambda: pytest.fail("a present key was replaced"))
        assert await bootstrap.ensure_card_pass_key(manager, bundles=descriptor()) == ()
    assert await manager.get_secret_strict(bootstrap.CARD_PASS_SIGNING_KEY) == stored
    output = capsys.readouterr()
    assert not output.out and not output.err and "PRIVATE KEY" not in output.out + output.err


@pytest.mark.asyncio
async def test_two_processes_making_the_card_pass_key_keep_one(backend):
    _, manager, _ = backend
    other = copy.copy(manager)
    if backend[0] == "aws":
        other._write_lock = asyncio.Lock()
    first, second = await asyncio.gather(
        bootstrap.ensure_card_pass_key(manager, bundles=descriptor()),
        bootstrap.ensure_card_pass_key(other, bundles=descriptor()),
    )
    assert len(first) + len(second) == 1
    assert await manager.get_secret_strict(bootstrap.CARD_PASS_SIGNING_KEY) is not None


@pytest.mark.asyncio
async def test_an_unreadable_provider_is_not_a_missing_card_pass_key(backend):
    _, manager, _ = backend

    async def broken(_key):
        raise RuntimeError("provider down")

    manager.get_secret_strict = broken
    with pytest.raises(bootstrap.DeploymentBootstrapError) as raised:
        await bootstrap.ensure_card_pass_key(manager, bundles=descriptor())
    assert raised.value.code == "provider_read_unavailable"


def test_main_reports_the_card_pass_key_by_name_only(monkeypatch, capsys):
    async def run():
        return (bootstrap.CARD_PASS_SIGNING_KEY,)

    monkeypatch.setattr(bootstrap, "_run", run)
    assert bootstrap.main() == 0
    out = capsys.readouterr().out
    assert out.strip() == f"Created missing signing secret: {bootstrap.CARD_PASS_SIGNING_KEY}"
    from kdcube_cli.hub_signers import public_bootstrap_created_lines

    assert public_bootstrap_created_lines(out) == (out.strip(),)


def _broker_http_app(tmp_path, monkeypatch, broker):
    """The real host-vault HTTP app (broker_server.py) over a given broker."""
    import importlib.util
    import sys
    from pathlib import Path

    for name in ("host-vault-client.crt", "host-vault-client.key", "host-vault-ca.crt"):
        (tmp_path / name).write_text("synthetic identity; no TLS connection is made")
    monkeypatch.setenv("KDCUBE_HOST_VAULT_IDENTITY_DIR", str(tmp_path))
    monkeypatch.setenv("KDCUBE_HOST_VAULT_ADDR", "127.0.0.1:1")
    monkeypatch.setenv("KDCUBE_SECRETS_TENANT", "fixture")
    monkeypatch.setenv("KDCUBE_SECRETS_PROJECT", "fixture")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(tmp_path / "absent-assembly.yaml"))
    script = Path(__file__).resolve().parents[6] / "deployment/docker/all_in_one_kdcube/secrets/host_vault/broker_server.py"
    spec = importlib.util.spec_from_file_location("broker_http_app_health_under_test", script)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BROKER", broker)
    monkeypatch.setattr(module, "ADMIN_TOKEN", "writer")
    monkeypatch.setattr(module, "READ_TOKENS", {"reader"})
    return module.app


def _healthy_broker_answer(**extra):
    """A healthy broker answer as host_vault/broker.py builds it: ok/code, the
    deployment id, and both certificates' expiry from transport.expiry_status."""
    import time

    from kdcube_ai_app.infra.secrets.host_vault.transport import expiry_status

    now = time.time()
    answer = {
        "ok": True, "code": "ok", "deployment_id": "local-fixture",
        "server_certificate": expiry_status(now + 83 * 86400, now=now),
        "client_certificate": expiry_status(now + 20 * 86400, now=now),
    }
    answer.update(extra)
    return answer


@pytest.mark.asyncio
async def test_card_pass_key_is_created_through_a_host_vault_broker_that_reports_its_certificates(tmp_path, monkeypatch):
    """A runtime whose host vault reports certificate expiry in /health can still create the Card pass key."""
    import httpx
    from kdcube_ai_app.infra.secrets.host_vault.broker import BrokerReadResult, BrokerResult
    from kdcube_ai_app.infra.secrets.host_vault.protocol import ErrorCode

    values = {}

    class CertificateReportingBroker:
        def health(self):
            return _healthy_broker_answer()

        def read(self, *, application, key):
            return BrokerReadResult(True, ErrorCode.OK, values[key], 1) if key in values else BrokerReadResult(False, ErrorCode.NOT_FOUND)

        def set(self, *, application, key, value, expected_generation):
            assert expected_generation == 0
            if key in values:
                return BrokerResult(False, ErrorCode.CONFLICT)
            values[key] = value
            return BrokerResult(True, ErrorCode.OK, 1)

    transport = httpx.ASGITransport(app=_broker_http_app(tmp_path, monkeypatch, CertificateReportingBroker()))
    monkeypatch.setattr(providers, "_get_httpx", lambda: SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
    ))
    manager = SecretsServiceSecretsManager(SecretsManagerConfig(
        provider="secrets-service", component="test", url="http://fixture", token="reader", admin_token="writer",
    ))
    assert await manager.qualify_host_vault() is True
    assert await bootstrap.ensure_card_pass_key(manager, bundles=descriptor()) == (bootstrap.CARD_PASS_SIGNING_KEY,)
    assert list(values) == [bootstrap.CARD_PASS_SIGNING_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("vault, qualified", [
    ({"ok": True, "code": "ok"}, True),
    (_healthy_broker_answer(), True),
    (_healthy_broker_answer(server_certificate={"not_after": "", "days_left": None, "code": "expired"}), True),
    (_healthy_broker_answer(extra=True), False),
    (_healthy_broker_answer(server_certificate="2027-03-15T17:04:23Z"), False),
    (_healthy_broker_answer(server_certificate={"not_after": "x", "days_left": 1.0, "code": "unknown"}), False),
    (_healthy_broker_answer(client_certificate={"not_after": "x", "days_left": 1.0, "code": "ok", "key": "x"}), False),
    (_healthy_broker_answer(client_certificate={"not_after": "x", "days_left": "1", "code": "ok"}), False),
    (_healthy_broker_answer(ok=False), False),
    (_healthy_broker_answer(code="backend_unavailable"), False),
    (_healthy_broker_answer(deployment_id=""), False),
])
async def test_host_vault_qualification_accepts_the_broker_health_shape_and_nothing_else(monkeypatch, vault, qualified):
    class OneHealth:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url, **_):
            assert url == "http://fixture/health"
            return Response(200, {"status": "ok", "vault": vault})

    monkeypatch.setattr(providers, "_get_httpx", lambda: SimpleNamespace(AsyncClient=lambda **_: OneHealth()))
    manager = SecretsServiceSecretsManager(SecretsManagerConfig(
        provider="secrets-service", component="test", url="http://fixture", token="reader", admin_token="writer",
    ))
    assert await manager.qualify_host_vault() is qualified
