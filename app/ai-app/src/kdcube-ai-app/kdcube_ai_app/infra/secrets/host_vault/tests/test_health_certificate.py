# SPDX-License-Identifier: MIT
"""The vault server certificate's expiry in the broker's health answer and in
the vault's start log.

Every CA, key and certificate here is FAKE material generated in memory or in a
temporary directory."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import logging

from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from kdcube_ai_app.infra.secrets.host_vault import audit, broker, identity, keys, service, storage, transport

AI_APP_ROOT = Path(__file__).resolve().parents[7]
VAULT_SERVER = AI_APP_ROOT / "deployment/docker/all_in_one_kdcube/secrets/host_vault/vault_server.py"
DAY = 86400.0


def _server_cert(ca: identity.HostIssuingCA, *, not_after: dt.datetime) -> tuple[bytes, bytes]:
    """A server certificate for localhost with an explicit notAfter (in the past for 'expired')."""
    ca_key = serialization.load_pem_private_key(ca.key_pem, password=None)
    ca_cert = x509.load_pem_x509_certificate(ca.cert_pem)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_after - dt.timedelta(days=100))
        .not_valid_after(not_after)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return (
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
        cert.public_bytes(serialization.Encoding.PEM),
    )


def _in_days(days: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0) + dt.timedelta(days=days)


@pytest.fixture
def serve(tmp_path):
    servers = []

    def start(server_days: float) -> broker.SecretsBroker:
        ca = identity.HostIssuingCA.generate()
        registry = identity.TrustRegistry(tmp_path / "trust.json", ca=ca)
        vault = service.HostVaultService(
            store=storage.FileDurableSecretStore(tmp_path / "store", keys.FakeInMemoryRootKeyProvider()),
            registry=registry,
            audit=audit.MemoryAuditSink(),
        )
        skey, scert = _server_cert(ca, not_after=_in_days(server_days))
        for name, data in (("server.key", skey), ("server.crt", scert), ("ca.crt", ca.cert_pem)):
            (tmp_path / name).write_bytes(data)
        server = transport.HostVaultServer(
            tls=transport.ServerTLS(tmp_path / "server.crt", tmp_path / "server.key", tmp_path / "ca.crt"),
            handler=lambda body, peer: vault.handle(body, peer_cert_pem=peer),
        )
        server.serve_in_thread()
        servers.append(server)
        deployment = identity.DeploymentKey.generate()
        ticket = registry.mint_ticket(deployment_id="dep-1", namespaces=["demo-tenant/demo-project/*"])
        cert, _ = registry.enroll(ticket_id=ticket.ticket_id, csr_pem=deployment.csr())
        deployment.write_identity_files(tmp_path / "identity", cert_pem=cert, ca_pem=ca.cert_pem)
        host, port = server.address
        client = transport.HostVaultClient(
            host=host, port=port, server_hostname="localhost",
            tls=transport.ClientTLS(tmp_path / "identity" / "host-vault-client.crt",
                                    tmp_path / "identity" / "host-vault-client.key",
                                    tmp_path / "identity" / "host-vault-ca.crt"),
        )
        return broker.SecretsBroker(transport=client, tenant="demo-tenant", project="demo-project")

    yield start
    for server in servers:
        server.shutdown()


def _no_key_material(answer: dict) -> None:
    text = json.dumps(answer)
    assert "PRIVATE KEY" not in text and "BEGIN" not in text


def test_a_healthy_answer_keeps_its_fields_and_adds_the_server_certificate(serve):
    answer = serve(90).health()

    assert answer["ok"] is True and answer["code"] == "ok" and answer["deployment_id"] == "dep-1"
    assert set(answer) == {"ok", "code", "deployment_id", "server_certificate"}
    certificate = answer["server_certificate"]
    assert certificate["code"] == "ok"
    assert 89 < certificate["days_left"] <= 90
    assert certificate["not_after"] == _in_days(90).strftime("%Y-%m-%dT%H:%M:%SZ")
    _no_key_material(answer)


def test_an_expiring_certificate_never_makes_health_fail(serve):
    answer = serve(10).health()

    assert answer["ok"] is True
    assert answer["server_certificate"]["code"] == "expiring"
    assert 9 < answer["server_certificate"]["days_left"] <= 10


def test_an_expired_certificate_reports_a_clear_code(serve):
    answer = serve(-1).health()

    assert answer["ok"] is False and answer["code"] == "backend_unavailable"
    assert answer["server_certificate"]["code"] == "expired"
    assert broker.health_failure_detail(answer) == "server_certificate_expired"
    _no_key_material(answer)


def test_other_failures_keep_their_exact_answer_and_detail():
    assert broker.health_failure_detail({"ok": False, "code": "unauthenticated"}) == "unauthenticated"
    assert broker.health_failure_detail({"ok": False}) == "backend_unavailable"


def test_a_transport_without_certificate_data_answers_as_before():
    class Plain(broker.VaultTransport):
        def call(self, request):
            from kdcube_ai_app.infra.secrets.host_vault.protocol import VaultResponse

            return VaultResponse.success(request, deployment_id="dep-1")

    assert broker.SecretsBroker(transport=Plain(), tenant="t", project="p").health() == {
        "ok": True, "code": "ok", "deployment_id": "dep-1",
    }


def test_server_certificate_status_codes():
    peer = {"notAfter": "Jan  1 00:00:00 2030 GMT"}
    at = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc).timestamp()

    assert transport.server_certificate_status(peer, now=at - 60 * DAY)["code"] == "ok"
    assert transport.server_certificate_status(peer, now=at - 30 * DAY)["code"] == "expiring"
    assert transport.server_certificate_status(peer, now=at + 1)["code"] == "expired"
    assert transport.server_certificate_status(peer, now=at)["not_after"] == "2030-01-01T00:00:00Z"


# ── the vault's start log ─────────────────────────────────────────────────


def _vault_server():
    spec = importlib.util.spec_from_file_location("vault_server_under_test", VAULT_SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not VAULT_SERVER.is_file(), reason="vault_server.py is not in this tree")
def test_the_vault_logs_its_certificate_expiry_at_start(tmp_path, caplog):
    vault_server = _vault_server()
    ca = identity.HostIssuingCA.generate()
    cases = {"ok": 60, "expiring": 12, "expired": -2}
    with caplog.at_level(logging.INFO, logger="kdcube.host_vault.server"):
        for expected, days in cases.items():
            path = tmp_path / f"{expected}.crt"
            path.write_bytes(_server_cert(ca, not_after=_in_days(days))[1])
            assert vault_server.log_server_certificate(path) == expected
        (tmp_path / "garbage.crt").write_text("not a certificate")
        assert vault_server.log_server_certificate(tmp_path / "garbage.crt") == "unreadable"
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("expires on" in text and "renew" in text for text in warnings)
    assert any("expired on" in text for text in warnings)
    assert all("PRIVATE KEY" not in record.getMessage() for record in caplog.records)
