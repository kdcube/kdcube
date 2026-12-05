# SPDX-License-Identifier: MIT
"""Host-vault certificate expiry checks and the one-command renewal.

Every vault home, CA, key and certificate is FAKE material generated in a
temporary directory; no real vault home or deployment identity is read."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

import kdcube_cli.cli as cli_mod
from kdcube_cli.control.models import ControlEventKind
from kdcube_cli.host_vault import (
    RENEW_COMMAND,
    certificate_expiry,
    certificate_messages,
    certificate_not_after,
    config_from_assembly,
    host_vault_certificate_status,
)
from kdcube_cli.host_vault_renew import (
    ROTATION_OVERLAP_SECONDS,
    HostVaultRenewError,
    renew_host_vault_certificates,
)
from kdcube_cli.host_vault_service import (
    HostVaultLocalService,
    HostVaultRestartResult,
    VAULT_SERVER_RELATIVE,
    startup_certificate_messages,
    stop_local_service,
)

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[6]
AI_APP_ROOT = REPO_ROOT / "app" / "ai-app"
DAY = 86400.0


def _self_signed(path: Path, *, not_after: dt.datetime) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_after - dt.timedelta(days=200))
        .not_valid_after(not_after)
        .sign(key, hashes.SHA256())
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def _in_days(days: float) -> dt.datetime:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).replace(microsecond=0)


def _assembly(tmp_path: Path, *, local_service: bool = True) -> dict:
    vault: dict = {
        "address": "host.docker.internal:7781",
        "server_name": "host.docker.internal",
        "identity_dir": str(tmp_path / "identity"),
    }
    if local_service:
        vault["local_service"] = {
            "home": str(tmp_path / "vault-home"),
            "python": sys.executable,
            "bind": "127.0.0.1",
        }
    return {
        "context": {"tenant": "demo-tenant", "project": "demo-project"},
        "platform": {"services": {"proc": {"exec": {"py_code_exec_network_mode": "auto"}}}},
        "secrets": {"provider": "secrets-service", "service": {"backend": "host-vault", "host_vault": vault}},
    }


# ── the expiry helper ─────────────────────────────────────────────────────


def test_expiry_states_ok_warning_expired_missing_and_unreadable(tmp_path):
    ok = certificate_expiry(_self_signed(tmp_path / "ok.crt", not_after=_in_days(60)), name="client")
    soon = certificate_expiry(_self_signed(tmp_path / "soon.crt", not_after=_in_days(10)), name="client")
    lapsed = certificate_expiry(_self_signed(tmp_path / "old.crt", not_after=_in_days(-1)), name="client")
    missing = certificate_expiry(tmp_path / "absent.crt", name="client")
    (tmp_path / "garbage.crt").write_text("not a certificate")
    unreadable = certificate_expiry(tmp_path / "garbage.crt", name="client")

    assert (ok.state, soon.state, lapsed.state, missing.state, unreadable.state) == (
        "ok", "expiring", "expired", "missing", "unreadable",
    )
    assert 59 < ok.days_left <= 60
    assert soon.not_after == _in_days(10).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert lapsed.days_left < 0


def test_the_warning_window_is_thirty_days(tmp_path):
    path = _self_signed(tmp_path / "c.crt", not_after=_in_days(31))
    assert certificate_expiry(path, name="server").state == "ok"
    assert certificate_expiry(path, name="server", now=time.time() + 2 * DAY).state == "expiring"


def test_expiry_reads_certificates_without_cryptography(tmp_path, monkeypatch):
    path = _self_signed(tmp_path / "c.crt", not_after=_in_days(45))
    expected = certificate_not_after(path)
    # The CLI does not depend on cryptography; the stdlib decoder is the fallback.
    monkeypatch.setitem(sys.modules, "cryptography", None)
    assert certificate_not_after(path) == expected


def test_messages_name_the_renew_command(tmp_path):
    statuses = [
        certificate_expiry(_self_signed(tmp_path / "s.crt", not_after=_in_days(5)), name="server"),
        certificate_expiry(_self_signed(tmp_path / "c.crt", not_after=_in_days(-2)), name="client"),
        certificate_expiry(tmp_path / "absent.crt", name="client"),
    ]

    messages = certificate_messages(statuses)

    assert [level for level, _ in messages] == ["warning", "error"]
    assert "server certificate expires" in messages[0][1]
    assert "client certificate expired" in messages[1][1]
    assert all(RENEW_COMMAND in text for _, text in messages)


def test_status_reads_the_server_certificate_only_from_a_local_vault_home(tmp_path):
    config = config_from_assembly(_assembly(tmp_path))
    _self_signed(tmp_path / "identity" / "host-vault-client.crt", not_after=_in_days(80))
    _self_signed(tmp_path / "vault-home" / "tls" / "server.crt", not_after=_in_days(20))

    local = {item.name: item.state for item in host_vault_certificate_status(config, vault_home=tmp_path / "vault-home")}
    remote = {item.name: item.state for item in host_vault_certificate_status(config, vault_home=None)}

    assert local == {"server": "expiring", "client": "ok"}
    assert remote == {"server": "unknown", "client": "ok"}


def test_startup_messages_warn_and_never_raise(tmp_path):
    assembly = _assembly(tmp_path)
    config = config_from_assembly(assembly)
    _self_signed(tmp_path / "identity" / "host-vault-client.crt", not_after=_in_days(-1))
    _self_signed(tmp_path / "vault-home" / "tls" / "server.crt", not_after=_in_days(12))

    levels = [level for level, _ in startup_certificate_messages(config, assembly)]
    assert sorted(levels) == ["error", "warning"]

    # A broken local_service declaration or an unreadable file is not this check's failure.
    broken = _assembly(tmp_path)
    broken["secrets"]["service"]["host_vault"]["local_service"] = {"home": "relative"}
    (tmp_path / "identity" / "host-vault-client.crt").write_text("garbage")
    assert startup_certificate_messages(config_from_assembly(broken), broken) == []


def test_start_emits_certificate_warnings_without_failing(tmp_path, monkeypatch):
    from kdcube_cli.control import local_lifecycle

    assembly = _assembly(tmp_path)
    events = []

    class Stop(Exception):
        pass

    def stop_after_preflight(*_args, **_kwargs):
        raise Stop

    monkeypatch.setattr(local_lifecycle, "startup_certificate_messages",
                        lambda *_a, **_k: [("warning", "soon"), ("error", "lapsed")])
    monkeypatch.setattr(local_lifecycle, "validate_host_vault_assembly_for_start",
                        lambda *_a, **_k: config_from_assembly(assembly))
    monkeypatch.setattr(local_lifecycle, "ensure_host_vault_running", stop_after_preflight)
    monkeypatch.setattr(local_lifecycle.installer_mod, "prepare_runtime_secrets", lambda _c: assembly)
    monkeypatch.setattr(local_lifecycle, "prepare_hub_signing_refs", lambda _c: False)

    controller = local_lifecycle.LocalLifecycleController.__new__(local_lifecycle.LocalLifecycleController)
    controller._reference = type("Ref", (), {"target_id": "local"})()
    controller._context = type("Ctx", (), {
        "config_dir": tmp_path / "config", "workdir": tmp_path / "workdir", "ai_app_root": AI_APP_ROOT,
    })()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / ".env").write_text("")
    controller.ensure_docker_responsive = lambda: None
    controller._check_before_start = lambda: None

    with pytest.raises(Stop):  # the start went on past the certificate check
        controller.start(local_lifecycle.LocalStartRequest(), event_sink=events.append)

    assert [(event.kind, event.message) for event in events] == [
        (ControlEventKind.WARNING, "soon"),
        (ControlEventKind.ERROR, "lapsed"),
    ]


# ── stopping the local vault: exact PID only ──────────────────────────────


def test_stop_signals_only_the_recorded_vault_pid(tmp_path):
    home = tmp_path / "vault-home"
    home.mkdir()
    (home / "service.pid").write_text("4242\n")
    local = HostVaultLocalService(home=home, python=Path(sys.executable))
    signalled = []
    running = {4242}

    def kill(pid, sig):
        signalled.append((pid, sig))
        running.discard(pid)

    stopped = stop_local_service(
        local, probe_host="127.0.0.1", port=7781,
        probe=lambda _h, _p: False,
        process_command=lambda pid: f"/venv/bin/python /src/{VAULT_SERVER_RELATIVE}",
        kill=kill, alive=lambda pid: pid in running,
    )

    assert stopped == 4242
    assert [pid for pid, _sig in signalled] == [4242]
    assert not (home / "service.pid").exists()


def test_stop_refuses_a_listener_it_did_not_start(tmp_path):
    home = tmp_path / "vault-home"
    home.mkdir()
    (home / "service.pid").write_text("4242\n")
    local = HostVaultLocalService(home=home, python=Path(sys.executable))

    with pytest.raises(cli_mod.HostVaultConfigurationError, match="does not stop it"):
        stop_local_service(
            local, probe_host="127.0.0.1", port=7781,
            probe=lambda _h, _p: True,
            process_command=lambda pid: "/usr/sbin/some-other-daemon",  # the PID was reused
            kill=lambda *_a: pytest.fail("an unrelated process must never be signalled"),
            alive=lambda pid: True,
        )


# ── the renewal, end to end through the real hostvaultctl ─────────────────


@pytest.fixture
def vault(tmp_path):
    identity = pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.identity")
    home = tmp_path / "vault-home"
    (home / "tls").mkdir(parents=True)
    (home / "ca").mkdir()
    ca = identity.HostIssuingCA.generate()
    (home / "tls" / "ca.crt").write_bytes(ca.cert_pem)
    (home / "ca" / "ca.key").write_bytes(ca.key_pem)
    key_pem, cert_pem = ca.issue_server(hostnames=["host.docker.internal", "127.0.0.1"], days=10)
    (home / "tls" / "server.key").write_bytes(key_pem)
    (home / "tls" / "server.crt").write_bytes(cert_pem)
    registry = identity.TrustRegistry(home / "trust.json", ca=ca)
    ticket = registry.mint_ticket(deployment_id="demo-deployment", namespaces=["demo-tenant/demo-project/*"])
    deployment = identity.DeploymentKey.generate()
    client_pem, _record = registry.enroll(ticket_id=ticket.ticket_id, csr_pem=deployment.csr(), days=10)
    deployment.write_identity_files(tmp_path / "identity", cert_pem=client_pem, ca_pem=ca.cert_pem)
    return home, tmp_path / "identity", identity


def _snapshot(*directories: Path) -> dict[str, bytes]:
    return {
        str(path): path.read_bytes()
        for directory in directories
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _record(home: Path, fingerprint: str):
    from kdcube_ai_app.infra.secrets.host_vault.identity import TrustRegistry

    return {r.fingerprint: r for r in TrustRegistry(home / "trust.json").records()}[fingerprint]


def _ctl_runner(calls: list[list[str]]):
    def run(command, env):
        calls.append(command)
        return subprocess.run(command, env=dict(env), capture_output=True, text=True, timeout=120, check=False)

    return run


def test_dry_run_reports_expiry_and_changes_nothing(tmp_path, vault):
    home, identity_dir, _ = vault
    assembly = _assembly(tmp_path)
    before = _snapshot(home, identity_dir)

    result = renew_host_vault_certificates(
        config_from_assembly(assembly), assembly, workdir=tmp_path / "workdir", ai_app_root=AI_APP_ROOT,
        days=90, dry_run=True,
        runner=lambda *_a: pytest.fail("a dry run never runs hostvaultctl"),
        restart=lambda *_a, **_k: pytest.fail("a dry run never restarts the vault"),
    )

    assert _snapshot(home, identity_dir) == before
    payload = result.to_dict()
    assert payload["dry_run"] is True and payload["changed"] is False
    assert {row["name"]: row["state"] for row in payload["certificates_before"]} == {
        "server": "expiring", "client": "expiring",
    }
    assert len(payload["planned"]) == 3


def test_renew_replaces_both_certificates_and_restarts_the_vault(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    assembly = _assembly(tmp_path)
    old_server = (home / "tls" / "server.crt").read_bytes()
    old_client = (identity_dir / "host-vault-client.crt").read_bytes()
    old_fp = identity.fingerprint_of(old_client)
    own_expiry = _record(home, old_fp).not_after
    calls: list[list[str]] = []
    restarts = []
    seen_before_retire = []
    run = _ctl_runner(calls)

    def runner(command, env):
        if command[4] == "retire-identity":
            # The old certificate is shortened only after the install, never before.
            assert (identity_dir / "host-vault-client.crt").read_bytes() != old_client
            seen_before_retire.append(_record(home, old_fp).not_after)
        return run(command, env)

    def restart(config, assembly_arg, *, ai_app_root, platform):
        restarts.append(ai_app_root)
        return HostVaultRestartResult(state="restarted", stopped_pid=11, pid=12, probe_host="127.0.0.1", port=7781)

    result = renew_host_vault_certificates(
        config_from_assembly(assembly), assembly, workdir=tmp_path / "workdir", ai_app_root=AI_APP_ROOT,
        days=90, dry_run=False, runner=runner, restart=restart,
    )

    assert [command[4] for command in calls] == [
        "renew-server", "deployment-renew-keygen", "renew-identity", "deployment-renew-install",
        "retire-identity",
    ]
    assert seen_before_retire == [own_expiry]
    retired_until = _record(home, old_fp).not_after
    assert time.time() + ROTATION_OVERLAP_SECONDS - 60 < retired_until <= time.time() + ROTATION_OVERLAP_SECONDS
    new_server = (home / "tls" / "server.crt").read_bytes()
    new_client = (identity_dir / "host-vault-client.crt").read_bytes()
    assert new_server != old_server and new_client != old_client
    assert identity.certificate_names(new_server) == ["host.docker.internal", "127.0.0.1"]
    identity.verify_issued_identity(
        cert_pem=new_client, key_pem=(identity_dir / "host-vault-client.key").read_bytes(),
        ca_cert_pem=(home / "tls" / "ca.crt").read_bytes(),
    )
    assert restarts == [AI_APP_ROOT]
    payload = result.to_dict()
    assert {row["name"]: row["state"] for row in payload["certificates_after"]} == {"server": "ok", "client": "ok"}
    assert payload["client"]["mode"] == "rotated"
    assert payload["vault"]["state"] == "restarted"
    assert any("kdcube stop" in step and "kdcube start" in step for step in payload["next_steps"])
    assert payload["client"]["old_accepted_until"]
    assert any("24 hours after the new one was installed" in step for step in payload["next_steps"])
    assert payload["retire_error"] == ""
    assert "PRIVATE KEY" not in json.dumps(payload)


def test_the_cli_overlap_mirrors_the_vault_default():
    identity = pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.identity")
    assert ROTATION_OVERLAP_SECONDS == identity.ROTATION_OVERLAP_SECONDS == 24 * 3600


def _failing(run, step: str, message: str = "refusing: simulated failure"):
    def runner(command, env):
        if command[4] == step:
            return subprocess.CompletedProcess(command, 2, stdout="", stderr=message + "\n")
        return run(command, env)

    return runner


def _renew(tmp_path, runner):
    assembly = _assembly(tmp_path)
    return renew_host_vault_certificates(
        config_from_assembly(assembly), assembly, workdir=tmp_path / "workdir", ai_app_root=AI_APP_ROOT,
        days=90, dry_run=False, runner=runner,
        restart=lambda *_a, **_k: HostVaultRestartResult(state="restarted", pid=3),
    )


def test_an_install_failure_keeps_the_current_expiry_and_revokes_the_unused_certificate(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    old_fp = identity.fingerprint_of((identity_dir / "host-vault-client.crt").read_bytes())
    own_expiry = _record(home, old_fp).not_after
    calls: list[list[str]] = []

    with pytest.raises(HostVaultRenewError) as caught:
        _renew(tmp_path, _failing(_ctl_runner(calls), "deployment-renew-install"))

    # The vault accepts the current certificate exactly as long as before.
    current = _record(home, old_fp)
    assert current.not_after == own_expiry and current.status == "active"
    result = caught.value.result
    orphan = _record(home, result.orphan_fingerprint)
    assert orphan.supersedes == old_fp and orphan.status == "revoked"
    assert result.orphan_revoked is True
    assert "retire-identity" not in [command[4] for command in calls]
    message = str(caught.value)
    assert "expiry in the vault are unchanged" in message and "has been revoked" in message
    assert "24" not in message and "until" not in message
    assert any("renew --yes" in step and "keeps its own expiry" in step for step in result.next_steps)
    assert not any("kdcube stop" in step for step in result.next_steps)


def test_an_unrevocable_unused_certificate_is_named_with_the_command(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    runner = _failing(_failing(_ctl_runner([]), "deployment-renew-install"), "revoke", "refusing: store busy")

    with pytest.raises(HostVaultRenewError, match="could not be revoked") as caught:
        _renew(tmp_path, runner)

    result = caught.value.result
    assert result.orphan_revoked is False
    assert _record(home, result.orphan_fingerprint).status == "active"
    assert any(f"revoke --fingerprint {result.orphan_fingerprint}" in step for step in result.next_steps)


def test_a_retire_failure_is_reported_and_the_old_certificate_stays_valid(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    old_fp = identity.fingerprint_of((identity_dir / "host-vault-client.crt").read_bytes())
    own_expiry = _record(home, old_fp).not_after

    result = _renew(tmp_path, _failing(_ctl_runner([]), "retire-identity"))

    assert result.client is not None and result.retire_error
    assert _record(home, old_fp).not_after == own_expiry  # safe: its own expiry
    assert any(
        f"retire-identity --fingerprint {old_fp} --overlap {ROTATION_OVERLAP_SECONDS}" in step
        and "stays accepted until its own expiry" in step
        for step in result.next_steps
    )


def test_a_lapsed_identity_is_reissued_without_a_retire_step(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    trust = json.loads((home / "trust.json").read_text())
    for row in trust["records"]:
        row["not_after"] = time.time() - 60
    (home / "trust.json").write_text(json.dumps(trust))
    calls: list[list[str]] = []

    result = _renew(tmp_path, _ctl_runner(calls))

    assert result.client["mode"] == "reissued"
    assert "retire-identity" not in [command[4] for command in calls]
    new_pem = (identity_dir / "host-vault-client.crt").read_bytes()
    assert identity.TrustRegistry(home / "trust.json").identify(new_pem).deployment_id == "demo-deployment"
    assert not any("stays accepted" in step for step in result.next_steps)


def test_a_client_failure_keeps_the_current_identity_and_still_restarts(tmp_path, vault):
    home, identity_dir, identity = vault
    pytest.importorskip("kdcube_ai_app.infra.secrets.host_vault.protocol")
    assembly = _assembly(tmp_path)
    registry = identity.TrustRegistry(home / "trust.json")
    registry.revoke(registry.records()[0].fingerprint)
    old_client = _snapshot(identity_dir)
    restarts = []

    with pytest.raises(HostVaultRenewError, match="client identity was not") as caught:
        renew_host_vault_certificates(
            config_from_assembly(assembly), assembly, workdir=tmp_path / "workdir", ai_app_root=AI_APP_ROOT,
            days=90, dry_run=False, runner=_ctl_runner([]),
            restart=lambda *_a, **_k: restarts.append(1) or HostVaultRestartResult(state="restarted", pid=3),
        )

    current = {k: v for k, v in _snapshot(identity_dir).items() if "renew-staging" not in k}
    assert current == old_client
    assert restarts == [1]
    assert caught.value.result is not None and caught.value.result.server is not None


def test_renew_without_a_local_vault_needs_its_home(tmp_path):
    assembly = _assembly(tmp_path, local_service=False)

    with pytest.raises(cli_mod.HostVaultConfigurationError, match="--vault-home"):
        renew_host_vault_certificates(
            config_from_assembly(assembly), assembly, workdir=tmp_path, ai_app_root=AI_APP_ROOT,
            days=90, dry_run=True,
        )


# ── the CLI command ───────────────────────────────────────────────────────


def _cli(monkeypatch, tmp_path: Path, *argv: str, tty: bool = False) -> None:
    workdir = tmp_path / "demo-tenant__demo-project"
    monkeypatch.setattr(cli_mod, "_load_cli_defaults", lambda: {})
    monkeypatch.setattr(cli_mod, "_resolve_subcommand_workdir", lambda *_a, **_k: workdir)
    monkeypatch.setattr(cli_mod, "_resolve_cli_workdir", lambda path, **_k: Path(path))
    monkeypatch.setattr(cli_mod, "_resolve_subcommand_repo", lambda *_a, **_k: REPO_ROOT)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(sys, "argv", ["kdcube", "secrets", "backend", "host-vault", "renew", *argv])
    cli_mod.main()


def _workdir(tmp_path: Path) -> Path:
    workdir = tmp_path / "demo-tenant__demo-project"
    (workdir / "config").mkdir(parents=True)
    (workdir / "config" / "assembly.yaml").write_text(yaml.safe_dump(_assembly(tmp_path)))
    return workdir


def test_cli_dry_run_changes_nothing(monkeypatch, tmp_path, capsys, vault):
    home, identity_dir, _ = vault
    _workdir(tmp_path)
    before = _snapshot(home, identity_dir)

    _cli(monkeypatch, tmp_path, "--dry-run", "--json")

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True and payload["changed"] is False
    assert _snapshot(home, identity_dir) == before


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_cli_refuses_without_yes_when_not_interactive(monkeypatch, tmp_path, vault, extra):
    home, identity_dir, _ = vault
    _workdir(tmp_path)
    before = _snapshot(home, identity_dir)
    monkeypatch.setattr(cli_mod, "renew_host_vault_certificates",
                        lambda *_a, **_k: pytest.fail("renewal must not run without --yes"))

    with pytest.raises(SystemExit, match="requires --yes"):
        _cli(monkeypatch, tmp_path, *extra)

    assert _snapshot(home, identity_dir) == before


def test_cli_interactive_decline_changes_nothing(monkeypatch, tmp_path, capsys, vault):
    home, identity_dir, _ = vault
    _workdir(tmp_path)
    before = _snapshot(home, identity_dir)
    monkeypatch.setattr(cli_mod.Confirm, "ask", lambda *_a, **_k: False)

    _cli(monkeypatch, tmp_path, tty=True)

    assert "cancelled" in capsys.readouterr().out
    assert _snapshot(home, identity_dir) == before


def test_cli_with_yes_passes_the_options(monkeypatch, tmp_path, vault):
    _workdir(tmp_path)
    seen = {}

    def fake_renew(config, assembly, **kwargs):
        seen.update(kwargs)
        from kdcube_cli.host_vault_renew import HostVaultRenewResult

        return HostVaultRenewResult(dry_run=False, workdir="", vault_home="", identity_dir="", days=kwargs["days"],
                                    before=[])

    monkeypatch.setattr(cli_mod, "renew_host_vault_certificates", fake_renew)

    _cli(monkeypatch, tmp_path, "--yes", "--days", "120", "--json")

    assert seen["days"] == 120 and seen["dry_run"] is False
    assert seen["ai_app_root"] == AI_APP_ROOT
