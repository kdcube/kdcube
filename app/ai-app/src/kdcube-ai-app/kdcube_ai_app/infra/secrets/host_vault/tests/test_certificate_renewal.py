# SPDX-License-Identifier: MIT
"""Renewal of the vault's server certificate and of a deployment's client
identity through hostvaultctl.

Every vault home, CA, key and certificate here is FAKE material generated in a
temporary directory by the same X.509 code the host CA uses."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import time
from pathlib import Path

import pytest
from cryptography import x509

from kdcube_ai_app.infra.secrets.host_vault import identity, keys

AI_APP_ROOT = Path(__file__).resolve().parents[7]
HOSTVAULTCTL = AI_APP_ROOT / "deployment/docker/all_in_one_kdcube/secrets/host_vault/hostvaultctl.py"
SERVER_NAMES = ["host.docker.internal", "localhost", "127.0.0.1"]

pytestmark = pytest.mark.skipif(not HOSTVAULTCTL.is_file(), reason="hostvaultctl.py is not in this tree")


def _load_ctl():
    spec = importlib.util.spec_from_file_location("hostvaultctl_under_test", HOSTVAULTCTL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ctl(monkeypatch):
    # Root-key custody classifies the volume; these cases are about certificates.
    monkeypatch.setattr(keys, "persistent_filesystem", lambda root: True)
    return _load_ctl()


def _run(ctl, capsys, *argv: str) -> tuple[int, dict, str]:
    code = ctl.main([*argv])
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert "PRIVATE KEY" not in captured.out + captured.err
    return code, (json.loads(lines[-1]) if lines else {}), captured.err


@pytest.fixture
def vault(ctl, capsys, tmp_path):
    home = tmp_path / "vault-home"
    identity_dir = tmp_path / "identity"
    identity_dir.mkdir()
    names = [arg for name in SERVER_NAMES for arg in ("--server-name", name)]
    assert _run(ctl, capsys, "--home", str(home), "init", *names)[0] == 0
    assert _run(ctl, capsys, "--home", str(home), "deployment-keygen", "--dir", str(identity_dir))[0] == 0
    issued = tmp_path / "issued.crt"
    code, record, _ = _run(
        ctl, capsys, "--home", str(home), "enroll", "--deployment-id", "demo-deployment",
        "--namespace", "demo-tenant/demo-project/*", "--csr", str(identity_dir / "host-vault-client.csr"),
        "--out", str(issued),
    )
    assert code == 0
    assert _run(
        ctl, capsys, "--home", str(home), "deployment-install", "--dir", str(identity_dir),
        "--cert", str(issued), "--ca", str(home / "tls" / "ca.crt"),
    )[0] == 0
    (identity_dir / "host-vault-client.csr").unlink()
    return home, identity_dir, record


def _cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _replaced(directory: Path) -> list[Path]:
    return sorted(directory.glob("replaced-*"))


def _renew_client(ctl, capsys, home: Path, identity_dir: Path, *, days: int = 90) -> tuple[int, dict, str]:
    staging = identity_dir / "renew-staging"
    code, _, err = _run(ctl, capsys, "--home", str(home), "deployment-renew-keygen", "--dir", str(identity_dir))
    if code:
        return code, {}, err
    code, issued, err = _run(
        ctl, capsys, "--home", str(home), "renew-identity",
        "--cert", str(identity_dir / "host-vault-client.crt"),
        "--csr", str(staging / "host-vault-client.csr"),
        "--out", str(staging / "host-vault-client.crt"),
        "--days", str(days),
    )
    if code:
        return code, issued, err
    code, installed, err = _run(
        ctl, capsys, "--home", str(home), "deployment-renew-install", "--dir", str(identity_dir),
        "--cert", str(staging / "host-vault-client.crt"), "--ca", str(home / "tls" / "ca.crt"),
    )
    if code or issued.get("mode") != "rotated":
        return code, {**issued, **installed}, err
    code, retired, err = _run(
        ctl, capsys, "--home", str(home), "retire-identity",
        "--fingerprint", issued["supersedes"], "--overlap", "600",
    )
    return code, {**issued, **installed, **retired}, err


def _record(home: Path, fingerprint: str):
    return {r.fingerprint: r for r in identity.TrustRegistry(home / "trust.json").records()}[fingerprint]


# ── server certificate ────────────────────────────────────────────────────


def test_renew_server_keeps_the_names_and_keeps_the_old_pair(ctl, capsys, vault):
    home, _, _ = vault
    tls = home / "tls"
    old_cert = (tls / "server.crt").read_bytes()
    old_key = (tls / "server.key").read_bytes()
    old_not_after = identity.certificate_not_after(old_cert)

    code, summary, _ = _run(ctl, capsys, "--home", str(home), "renew-server", "--days", "120")

    assert code == 0
    new_cert = (tls / "server.crt").read_bytes()
    assert new_cert != old_cert
    assert identity.certificate_names(new_cert) == SERVER_NAMES == identity.certificate_names(old_cert)
    assert summary["names"] == SERVER_NAMES
    assert identity.certificate_not_after(new_cert) > old_not_after
    assert summary["new_not_after"] > summary["old_not_after"]
    # Issued by the same, existing CA.
    x509.load_pem_x509_certificate(new_cert).verify_directly_issued_by(_cert(tls / "ca.crt"))
    # The old pair is kept, not deleted, and the keys stay owner-read-only.
    [replaced] = _replaced(tls)
    assert summary["replaced"] == str(replaced)
    assert (replaced / "server.crt").read_bytes() == old_cert
    assert (replaced / "server.key").read_bytes() == old_key
    assert _mode(tls / "server.key") == 0o400
    assert _mode(replaced / "server.key") == 0o400
    assert not list(tls.glob(".server.*.new"))


def test_renew_server_refuses_without_the_ca(ctl, capsys, vault):
    home, _, _ = vault
    old_cert = (home / "tls" / "server.crt").read_bytes()
    (home / "ca" / "ca.key").unlink()

    code, _, err = _run(ctl, capsys, "--home", str(home), "renew-server")

    assert code == 2
    assert "ca.key" in err
    assert (home / "tls" / "server.crt").read_bytes() == old_cert
    assert not _replaced(home / "tls")


def test_renew_server_refuses_without_a_current_certificate(ctl, capsys, vault):
    home, _, _ = vault
    (home / "tls" / "server.crt").unlink()

    code, _, err = _run(ctl, capsys, "--home", str(home), "renew-server")

    assert code == 2
    assert "server.crt" in err


# ── client identity ───────────────────────────────────────────────────────


def test_client_renewal_rotates_and_installs_a_chained_identity(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    old_cert = (identity_dir / "host-vault-client.crt").read_bytes()
    old_key = (identity_dir / "host-vault-client.key").read_bytes()

    code, summary, _ = _renew_client(ctl, capsys, home, identity_dir)

    assert code == 0
    assert summary["mode"] == "rotated"
    new_cert = (identity_dir / "host-vault-client.crt").read_bytes()
    new_key = (identity_dir / "host-vault-client.key").read_bytes()
    assert new_cert != old_cert and new_key != old_key
    # The new certificate chains to the vault CA and belongs to the new key.
    identity.verify_issued_identity(
        cert_pem=new_cert, key_pem=new_key, ca_cert_pem=(home / "tls" / "ca.crt").read_bytes()
    )
    assert "CN=demo-deployment" in _cert(identity_dir / "host-vault-client.crt").subject.rfc4514_string()
    # The registry has the rotated record, and the old one only for the overlap.
    registry = identity.TrustRegistry(home / "trust.json")
    records = {record.fingerprint: record for record in registry.records()}
    new_fp = identity.fingerprint_of(new_cert)
    assert records[new_fp].supersedes == enrolled["fingerprint"]
    assert records[new_fp].namespaces == ("demo-tenant/demo-project/*",)
    assert records[enrolled["fingerprint"]].not_after <= time.time() + 600 + 5
    assert registry.identify(new_cert).deployment_id == "demo-deployment"
    # Old files are kept aside; the staging folder is gone; the key is 0400.
    [replaced] = _replaced(identity_dir)
    assert (replaced / "host-vault-client.crt").read_bytes() == old_cert
    assert (replaced / "host-vault-client.key").read_bytes() == old_key
    assert not (identity_dir / "renew-staging").exists()
    assert _mode(identity_dir / "host-vault-client.key") == 0o400


def test_a_lapsed_identity_is_reissued_for_the_same_deployment(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    trust = json.loads((home / "trust.json").read_text())
    for row in trust["records"]:
        row["not_after"] = time.time() - 60
    (home / "trust.json").write_text(json.dumps(trust))

    code, summary, _ = _renew_client(ctl, capsys, home, identity_dir)

    assert code == 0
    assert summary["mode"] == "reissued"
    new_cert = (identity_dir / "host-vault-client.crt").read_bytes()
    record = identity.TrustRegistry(home / "trust.json").identify(new_cert)
    assert record.deployment_id == "demo-deployment"
    assert record.namespaces == ("demo-tenant/demo-project/*",)
    assert record.supersedes == enrolled["fingerprint"]


def test_a_refused_issue_leaves_the_current_identity(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    identity.TrustRegistry(home / "trust.json").revoke(enrolled["fingerprint"])
    before = {name: (identity_dir / name).read_bytes() for name in ("host-vault-client.crt", "host-vault-client.key")}

    code, _, err = _renew_client(ctl, capsys, home, identity_dir)

    assert code == 2
    assert "revoked" in err
    assert {name: (identity_dir / name).read_bytes() for name in before} == before
    assert not _replaced(identity_dir)


def test_install_refuses_a_certificate_for_another_key(ctl, capsys, vault, tmp_path):
    home, identity_dir, _ = vault
    before = (identity_dir / "host-vault-client.crt").read_bytes()
    assert _run(ctl, capsys, "--home", str(home), "deployment-renew-keygen", "--dir", str(identity_dir))[0] == 0
    stranger = identity.DeploymentKey.generate()
    ca = identity.HostIssuingCA(
        key_pem=(home / "ca" / "ca.key").read_bytes(), cert_pem=(home / "tls" / "ca.crt").read_bytes()
    )
    foreign = tmp_path / "foreign.crt"
    foreign.write_bytes(ca.issue(stranger.csr(), deployment_id="demo-deployment"))

    code, _, err = _run(
        ctl, capsys, "--home", str(home), "deployment-renew-install", "--dir", str(identity_dir),
        "--cert", str(foreign), "--ca", str(home / "tls" / "ca.crt"),
    )

    assert code == 2
    assert "staged key" in err
    assert (identity_dir / "host-vault-client.crt").read_bytes() == before
    assert not _replaced(identity_dir)


def test_install_refuses_a_certificate_from_another_ca(ctl, capsys, vault, tmp_path):
    home, identity_dir, _ = vault
    before = (identity_dir / "host-vault-client.crt").read_bytes()
    assert _run(ctl, capsys, "--home", str(home), "deployment-renew-keygen", "--dir", str(identity_dir))[0] == 0
    staged_key = identity.DeploymentKey((identity_dir / "renew-staging" / "host-vault-client.key").read_bytes())
    other_ca = identity.HostIssuingCA.generate()
    foreign = tmp_path / "foreign.crt"
    foreign.write_bytes(other_ca.issue(staged_key.csr(), deployment_id="demo-deployment"))

    code, _, err = _run(
        ctl, capsys, "--home", str(home), "deployment-renew-install", "--dir", str(identity_dir),
        "--cert", str(foreign), "--ca", str(home / "tls" / "ca.crt"),
    )

    assert code == 2
    assert "not signed by the vault CA" in err
    assert (identity_dir / "host-vault-client.crt").read_bytes() == before


def test_a_failure_while_swapping_puts_the_current_identity_back(ctl, capsys, vault, monkeypatch):
    home, identity_dir, _ = vault
    before = {
        name: (identity_dir / name).read_bytes()
        for name in ("host-vault-client.crt", "host-vault-client.key", "host-vault-ca.crt")
    }
    real_replace = os.replace

    def failing_replace(source, target):
        # The certificate is swapped first; fail on the key, half-way.
        if Path(target).name == "host-vault-client.key" and "renew-staging" in str(source):
            raise OSError("simulated failure")
        return real_replace(source, target)

    monkeypatch.setattr(ctl.os, "replace", failing_replace)

    enrolled_fp = identity.fingerprint_of(before["host-vault-client.crt"])
    accepted_until = _record(home, enrolled_fp).not_after

    with pytest.raises(OSError, match="simulated failure"):
        _renew_client(ctl, capsys, home, identity_dir)

    assert {name: (identity_dir / name).read_bytes() for name in before} == before
    # The vault still accepts the current certificate for as long as before.
    assert _record(home, enrolled_fp).not_after == accepted_until


def test_renew_keygen_needs_a_current_identity(ctl, capsys, tmp_path):
    code, _, err = _run(ctl, capsys, "deployment-renew-keygen", "--dir", str(tmp_path))

    assert code == 2
    assert "no current identity" in err


# ── two phases: record, install, then retire ──────────────────────────────


def test_renew_identity_leaves_the_current_identity_untouched(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    before = _record(home, enrolled["fingerprint"]).not_after
    assert _run(ctl, capsys, "--home", str(home), "deployment-renew-keygen", "--dir", str(identity_dir))[0] == 0
    staging = identity_dir / "renew-staging"

    code, issued, _ = _run(
        ctl, capsys, "--home", str(home), "renew-identity",
        "--cert", str(identity_dir / "host-vault-client.crt"),
        "--csr", str(staging / "host-vault-client.csr"), "--out", str(staging / "host-vault-client.crt"),
    )

    assert code == 0 and issued["mode"] == "rotated"
    current = _record(home, enrolled["fingerprint"])
    assert current.not_after == before and current.status == "active"
    assert _record(home, issued["fingerprint"]).status == "active"
    registry = identity.TrustRegistry(home / "trust.json")
    current_pem = (identity_dir / "host-vault-client.crt").read_bytes()
    assert registry.identify(current_pem).fingerprint == enrolled["fingerprint"]


def test_retire_shortens_to_the_overlap_and_never_extends(ctl, capsys, vault):
    home, _, enrolled = vault
    own_expiry = _record(home, enrolled["fingerprint"]).not_after

    code, summary, _ = _run(ctl, capsys, "--home", str(home), "retire-identity",
                            "--fingerprint", enrolled["fingerprint"], "--overlap", "600")
    assert code == 0 and summary["retired"] == enrolled["fingerprint"]
    shortened = _record(home, enrolled["fingerprint"]).not_after
    assert time.time() + 590 < shortened <= time.time() + 600

    # A longer overlap never extends past what is already recorded.
    assert _run(ctl, capsys, "--home", str(home), "retire-identity",
                "--fingerprint", enrolled["fingerprint"], "--overlap", str(400 * 86400))[0] == 0
    assert _record(home, enrolled["fingerprint"]).not_after == shortened < own_expiry


def test_retire_refuses_an_unknown_identity(ctl, capsys, vault):
    home, _, _ = vault
    code, _, err = _run(ctl, capsys, "--home", str(home), "retire-identity", "--fingerprint", "0" * 64)
    assert code == 2
    assert "no such identity" in err


def test_a_lapsed_identity_has_nothing_to_retire(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    trust = json.loads((home / "trust.json").read_text())
    for row in trust["records"]:
        row["not_after"] = time.time() - 60
    (home / "trust.json").write_text(json.dumps(trust))

    code, summary, _ = _renew_client(ctl, capsys, home, identity_dir)

    assert code == 0 and summary["mode"] == "reissued" and "retired" not in summary
    assert _record(home, enrolled["fingerprint"]).not_after < time.time()


def test_renew_identity_revokes_its_record_when_the_certificate_cannot_be_written(ctl, capsys, vault):
    home, identity_dir, enrolled = vault
    own_expiry = _record(home, enrolled["fingerprint"]).not_after
    assert _run(ctl, capsys, "--home", str(home), "deployment-renew-keygen", "--dir", str(identity_dir))[0] == 0
    unwritable = identity_dir / "no-such-folder" / "renewed.crt"  # parent missing: the write fails

    with pytest.raises(OSError):
        ctl.main([
            "--home", str(home), "renew-identity",
            "--cert", str(identity_dir / "host-vault-client.crt"),
            "--csr", str(identity_dir / "renew-staging" / "host-vault-client.csr"),
            "--out", str(unwritable),
        ])
    assert "PRIVATE KEY" not in "".join(capsys.readouterr())

    records = identity.TrustRegistry(home / "trust.json").records()
    [orphan] = [record for record in records if record.fingerprint != enrolled["fingerprint"]]
    assert orphan.supersedes == enrolled["fingerprint"]
    assert orphan.status == "revoked"  # nobody holds that certificate
    current = _record(home, enrolled["fingerprint"])
    assert current.status == "active" and current.not_after == own_expiry
    assert not unwritable.exists()
