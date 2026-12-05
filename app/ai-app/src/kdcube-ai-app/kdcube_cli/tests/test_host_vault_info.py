# SPDX-License-Identifier: MIT
"""`kdcube info` shows both host-vault certificates' expiry.

Every certificate is FAKE material generated in a temporary directory."""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
from pathlib import Path

import pytest
import yaml
from rich.console import Console

import kdcube_cli.cli as cli_mod
from kdcube_cli.host_vault import RENEW_COMMAND
from kdcube_cli.host_vault_service import host_vault_certificates_report

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402


def _cert(path: Path, *, days: float) -> Path:
    not_after = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) + dt.timedelta(days=days)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_after - dt.timedelta(days=200)).not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def _assembly(tmp_path: Path, *, local_service: bool = True, backend: str = "host-vault") -> dict:
    vault: dict = {
        "address": "host.docker.internal:7781",
        "server_name": "host.docker.internal",
        "identity_dir": str(tmp_path / "identity"),
    }
    if local_service:
        vault["local_service"] = {"home": str(tmp_path / "vault-home"), "python": sys.executable, "bind": "127.0.0.1"}
    return {
        "context": {"tenant": "demo", "project": "project-one"},
        "platform": {"services": {"proc": {"exec": {"py_code_exec_network_mode": "auto"}}}},
        "secrets": {"provider": "secrets-service", "service": {"backend": backend, "host_vault": vault}},
    }


def _states(report: dict) -> dict[str, str]:
    return {row["name"]: row["state"] for row in report["certificates"]}


# ── the report ────────────────────────────────────────────────────────────


def test_no_report_without_the_host_vault_backend(tmp_path):
    assert host_vault_certificates_report(_assembly(tmp_path, backend="ephemeral")) is None
    assert host_vault_certificates_report({"secrets": {"provider": "secrets-file"}}) is None
    assert host_vault_certificates_report({}) is None


def test_ok_expiring_and_expired_with_the_renew_command(tmp_path):
    _cert(tmp_path / "vault-home" / "tls" / "server.crt", days=12)
    _cert(tmp_path / "identity" / "host-vault-client.crt", days=-1)

    report = host_vault_certificates_report(_assembly(tmp_path))

    assert _states(report) == {"server": "expiring", "client": "expired"}
    assert report["renew_command"] == RENEW_COMMAND
    assert report["error"] == ""
    assert all(row["action"] == RENEW_COMMAND for row in report["certificates"])
    server = report["certificates"][0]
    assert set(server) == {"name", "path", "state", "not_after", "days_left", "detail", "action"}
    assert 11 < server["days_left"] <= 12
    assert "PRIVATE KEY" not in json.dumps(report)


def test_all_ok_has_no_renew_command(tmp_path):
    _cert(tmp_path / "vault-home" / "tls" / "server.crt", days=80)
    _cert(tmp_path / "identity" / "host-vault-client.crt", days=80)

    report = host_vault_certificates_report(_assembly(tmp_path))

    assert _states(report) == {"server": "ok", "client": "ok"}
    assert report["renew_command"] == ""
    assert all(row["action"] == "" for row in report["certificates"])


def test_missing_and_unreadable_point_to_enrollment_not_renewal(tmp_path):
    (tmp_path / "vault-home" / "tls").mkdir(parents=True)
    (tmp_path / "vault-home" / "tls" / "server.crt").write_text("garbage")

    report = host_vault_certificates_report(_assembly(tmp_path))

    assert _states(report) == {"server": "unreadable", "client": "missing"}
    assert report["renew_command"] == ""
    assert all("enroll" in row["action"] for row in report["certificates"])


def test_a_remote_vault_server_certificate_is_unknown(tmp_path):
    _cert(tmp_path / "identity" / "host-vault-client.crt", days=50)

    report = host_vault_certificates_report(_assembly(tmp_path, local_service=False))

    assert _states(report) == {"server": "unknown", "client": "ok"}
    assert report["renew_command"] == ""


def test_a_broken_host_vault_descriptor_is_reported_not_raised(tmp_path):
    assembly = _assembly(tmp_path)
    del assembly["secrets"]["service"]["host_vault"]["address"]

    report = host_vault_certificates_report(assembly)

    assert report["certificates"] == [] and "address" in report["error"]


# ── kdcube info ───────────────────────────────────────────────────────────


def _runtime(tmp_path: Path, assembly: dict) -> tuple[Path, Path]:
    workdir = tmp_path / "runtime"
    config_dir = workdir / "config"
    config_dir.mkdir(parents=True)
    (config_dir / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-one\n")
    (config_dir / "assembly.yaml").write_text(yaml.safe_dump(assembly))
    (config_dir / "bundles.yaml").write_text("bundles:\n  default_bundle_id: demo.bundle\n  items: []\n")
    repo_root = tmp_path / "repo"
    ai_app_root = repo_root / "app" / "ai-app"
    (ai_app_root / "deployment" / "docker" / "all_in_one_kdcube").mkdir(parents=True)
    (ai_app_root / "deployment" / "docker" / "all_in_one_kdcube" / "docker-compose.yaml").write_text("")
    (ai_app_root / "src" / "kdcube-ai-app" / "kdcube_ai_app").mkdir(parents=True)
    return repo_root, workdir


def test_info_json_carries_the_certificates(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_mod, "collect_running_service_attestation",
                        lambda **_k: {"status": "UNKNOWN", "services": []})
    _cert(tmp_path / "vault-home" / "tls" / "server.crt", days=5)
    _cert(tmp_path / "identity" / "host-vault-client.crt", days=70)
    repo_root, workdir = _runtime(tmp_path, _assembly(tmp_path))

    info = cli_mod._collect_runtime_info(repo_root=repo_root, workdir=workdir)

    report = info["host_vault_certificates"]
    assert _states(report) == {"server": "expiring", "client": "ok"}
    assert report["renew_command"] == RENEW_COMMAND
    json.dumps(info)  # serializable for --json


def test_info_without_the_host_vault_has_a_null_section(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_mod, "collect_running_service_attestation",
                        lambda **_k: {"status": "UNKNOWN", "services": []})
    repo_root, workdir = _runtime(tmp_path, {"context": {"tenant": "demo", "project": "project-one"}})

    assert cli_mod._collect_runtime_info(repo_root=repo_root, workdir=workdir)["host_vault_certificates"] is None


def test_info_never_fails_on_the_certificate_check(tmp_path, monkeypatch):
    def broken(_assembly):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli_mod, "host_vault_certificates_report", broken)
    (tmp_path / "assembly.yaml").write_text(yaml.safe_dump(_assembly(tmp_path)))

    assert cli_mod._collect_host_vault_certificates(tmp_path / "assembly.yaml") == {
        "certificates": [], "renew_command": "", "error": "RuntimeError",
    }
    assert cli_mod._collect_host_vault_certificates(None) is None


def test_info_human_output_shows_the_section_and_the_command(tmp_path):
    _cert(tmp_path / "vault-home" / "tls" / "server.crt", days=-3)
    report = host_vault_certificates_report(_assembly(tmp_path))
    out = io.StringIO()

    cli_mod._print_host_vault_certificates(Console(file=out, width=200, color_system=None), report)

    text = out.getvalue()
    assert "Host Vault Certificates" in text
    assert "server: expired" in text and "client: missing" in text
    assert f"Renew: {RENEW_COMMAND}" in text
    assert "client: restore the file or enroll" in text


def test_info_human_output_skips_the_section_without_the_host_vault():
    out = io.StringIO()
    cli_mod._print_host_vault_certificates(Console(file=out), None)
    assert out.getvalue() == ""
