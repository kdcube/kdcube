# SPDX-License-Identifier: MIT
"""Renew both host-vault certificates in one command.

``kdcube secrets backend host-vault renew`` runs, in order:

1. ``hostvaultctl renew-server``: a new server certificate from the vault's
   existing CA, for exactly the names of the current one;
2. the client identity, in two phases, without ever leaving the deployment
   without a valid one:
   ``deployment-renew-keygen`` (a new key and CSR in a staging folder),
   ``renew-identity`` (the host side records the new identity; the current one
   keeps its own expiry; a lapsed identity is reissued for the same deployment
   and namespaces), ``deployment-renew-install`` (checked, then renamed into
   place), and only then ``retire-identity``, which shortens the superseded
   certificate to now + the overlap (``ROTATION_OVERLAP_SECONDS``, 24 hours).
   If the install fails, the new record is revoked instead and the current
   identity, its expiry included, is exactly as before;
3. a restart of the vault's ``local_service``, so it loads the new server
   certificate.

The CLI is a standalone distribution without the X.509 code, so the steps run
``hostvaultctl.py`` from the platform source with the vault environment's
interpreter, the same way the CLI starts the vault service itself. Old files
are kept in ``replaced-<UTC time>/`` folders, never deleted. No step prints,
reads back, or returns key material.

What stays for the operator: the ``kdcube-secrets`` container binds each
identity file by path (docker-compose.yaml), and renewal replaces the files by
rename, so a running container keeps the old files until it is recreated:
``kdcube stop`` then ``kdcube start``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from kdcube_cli.host_vault import (
    IDENTITY_FILENAMES,
    CertificateExpiry,
    HostVaultConfigurationError,
    HostVaultRuntimeConfig,
    host_vault_certificate_status,
)
from kdcube_cli.host_vault_service import (
    VAULT_SOURCE_RELATIVE,
    HostVaultRestartResult,
    local_service_from_assembly,
    restart_local_service,
)

HOSTVAULTCTL_RELATIVE = Path(
    "deployment/docker/all_in_one_kdcube/secrets/host_vault/hostvaultctl.py"
)
RENEW_STAGING = "renew-staging"
CTL_TIMEOUT_SECONDS = 120.0
# How long the superseded client certificate stays accepted once the new one is
# installed. Mirrors the SDK's identity.ROTATION_OVERLAP_SECONDS (the CLI does
# not import the SDK).
ROTATION_OVERLAP_SECONDS = 24 * 3600

Runner = Callable[[list[str], Mapping[str, str]], "subprocess.CompletedProcess[str]"]
Restart = Callable[..., HostVaultRestartResult]


class HostVaultRenewError(Exception):
    def __init__(self, message: str, *, result: "HostVaultRenewResult | None" = None) -> None:
        super().__init__(message)
        self.result = result


@dataclass
class HostVaultRenewResult:
    dry_run: bool
    workdir: str
    vault_home: str
    identity_dir: str
    days: int
    before: list[CertificateExpiry]
    after: list[CertificateExpiry] = field(default_factory=list)
    planned: list[str] = field(default_factory=list)
    server: dict[str, object] | None = None
    client: dict[str, object] | None = None
    client_error: str = ""
    # A certificate issued during a failed client renewal and never installed.
    orphan_fingerprint: str = ""
    orphan_revoked: bool | None = None
    orphan_error: str = ""
    # The final phase (shortening the superseded certificate) failed: safe.
    retire_error: str = ""
    ctl_command: str = ""
    vault: dict[str, object] | None = None
    next_steps: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.server is not None or self.client is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": "kdcube_cli.host_vault_renew.v1",
            "dry_run": self.dry_run,
            "changed": self.changed,
            "workdir": self.workdir,
            "vault_home": self.vault_home,
            "identity_dir": self.identity_dir,
            "days": self.days,
            "certificates_before": [item.to_dict() for item in self.before],
            "certificates_after": [item.to_dict() for item in self.after],
            "planned": list(self.planned),
            "server": self.server,
            "client": self.client,
            "client_error": self.client_error,
            "orphan_fingerprint": self.orphan_fingerprint,
            "orphan_revoked": self.orphan_revoked,
            "retire_error": self.retire_error,
            "vault": self.vault,
            "next_steps": list(self.next_steps),
        }


def _default_runner(command: list[str], env: Mapping[str, str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(  # noqa: S603 - argv built from the descriptor and the source tree
        command,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=CTL_TIMEOUT_SECONDS,
        check=False,
    )


def _run_ctl(
    argv: list[str],
    *,
    python: Path,
    ctl: Path,
    home: Path,
    ai_app_root: Path,
    runner: Runner,
) -> dict[str, object]:
    env = dict(os.environ)
    env.update(
        {
            "KDCUBE_HOST_VAULT_HOME": str(home),
            "PYTHONPATH": str(Path(ai_app_root) / VAULT_SOURCE_RELATIVE),
        }
    )
    try:
        result = runner([str(python), str(ctl), "--home", str(home), *argv], env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostVaultRenewError(f"hostvaultctl {argv[0]} could not run: {type(exc).__name__}") from exc
    if result.returncode != 0:
        lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
        detail = lines[-1] if lines else f"exit code {result.returncode}"
        raise HostVaultRenewError(f"hostvaultctl {argv[0]} failed: {detail}")
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    try:
        payload = json.loads(lines[-1]) if lines else {}
    except ValueError:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _resolve_vault(
    config: HostVaultRuntimeConfig,
    assembly: Mapping[str, object],
    *,
    vault_home: Path | None,
    vault_python: Path | None,
    platform: str,
) -> tuple[Path, Path, bool]:
    local = local_service_from_assembly(assembly, platform=platform)
    home = Path(vault_home).expanduser() if vault_home else (local.home if local else None)
    python = Path(vault_python).expanduser() if vault_python else (local.python if local else None)
    if home is None or python is None:
        raise HostVaultConfigurationError(
            "the vault home is unknown: secrets.service.host_vault.local_service is not "
            "declared. On the host that holds the vault home, pass --vault-home and "
            "--vault-python, or renew there with `hostvaultctl.py renew-server` and "
            "`renew-identity` (see the host-vault README)"
        )
    if not home.is_absolute() or not python.is_absolute():
        raise HostVaultConfigurationError("--vault-home and --vault-python must be absolute paths")
    managed = local is not None and home.resolve() == local.home.resolve()
    return home, python, managed


def renew_host_vault_certificates(
    config: HostVaultRuntimeConfig,
    assembly: Mapping[str, object],
    *,
    workdir: Path,
    ai_app_root: Path,
    days: int,
    dry_run: bool,
    vault_home: Path | None = None,
    vault_python: Path | None = None,
    runner: Runner = _default_runner,
    restart: Restart = restart_local_service,
    now: float | None = None,
    platform: str = sys.platform,
) -> HostVaultRenewResult:
    if not config.enabled:
        raise HostVaultConfigurationError(
            "certificate renewal requires secrets.service.backend 'host-vault'"
        )
    if days < 1 or days > 825:
        raise HostVaultConfigurationError("--days must be between 1 and 825")
    if config.identity_dir is None:
        raise HostVaultConfigurationError("secrets.service.host_vault.identity_dir is required")
    home, python, managed = _resolve_vault(
        config, assembly, vault_home=vault_home, vault_python=vault_python, platform=platform
    )
    identity_dir = config.identity_dir
    result = HostVaultRenewResult(
        dry_run=dry_run,
        workdir=str(workdir),
        vault_home=str(home),
        identity_dir=str(identity_dir),
        days=days,
        before=host_vault_certificate_status(config, vault_home=home, now=now),
    )
    result.planned = [
        f"renew the server certificate in {home / 'tls'} from the vault's CA, for the same names, valid {days} days",
        (
            f"renew the client identity in {identity_dir} (new key and certificate, valid {days} days); "
            "the old certificate keeps its own expiry until the new one is installed, then stays "
            f"accepted for {ROTATION_OVERLAP_SECONDS // 3600} hours"
        ),
        (
            "restart the vault's local service so it loads the new server certificate"
            if managed
            else "the vault is not this runtime's local service: restart it yourself afterwards"
        ),
    ]
    if dry_run:
        return result

    ctl = Path(ai_app_root) / HOSTVAULTCTL_RELATIVE
    if not ctl.is_file():
        raise HostVaultConfigurationError(
            f"the host vault operator tool is missing: {ctl}. Renewal runs it from a KDCube "
            "source checkout; pass the checkout with --path"
        )
    if not python.is_file():
        raise HostVaultConfigurationError(f"the vault interpreter does not exist: {python}")
    client_cert = identity_dir / IDENTITY_FILENAMES[0]
    if not client_cert.is_file():
        raise HostVaultConfigurationError(
            f"the deployment has no client certificate to renew: {client_cert}"
        )

    def ctl_step(argv: list[str]) -> dict[str, object]:
        return _run_ctl(argv, python=python, ctl=ctl, home=home, ai_app_root=ai_app_root, runner=runner)

    # 1. Server certificate. Nothing else runs if this fails.
    result.server = ctl_step(["renew-server", "--days", str(days)])

    # 2. Client identity, two-phase. The current files AND the current trust
    #    record stay as they are until the new identity is installed; only then
    #    is the superseded certificate shortened to the overlap.
    result.ctl_command = f'"{python}" "{ctl}" --home "{home}"'
    staging = identity_dir / RENEW_STAGING
    staged_cert = staging / IDENTITY_FILENAMES[0]
    issued: dict[str, object] = {}
    try:
        ctl_step(["deployment-renew-keygen", "--dir", str(identity_dir)])
        issued = ctl_step([
            "renew-identity",
            "--cert", str(client_cert),
            "--csr", str(staging / "host-vault-client.csr"),
            "--out", str(staged_cert),
            "--days", str(days),
        ])
        installed = ctl_step([
            "deployment-renew-install",
            "--dir", str(identity_dir),
            "--cert", str(staged_cert),
            "--ca", str(home / "tls" / "ca.crt"),
        ])
        result.client = {**issued, "replaced": installed.get("replaced", "")}
    except HostVaultRenewError as exc:
        result.client_error = str(exc)
        orphan = str(issued.get("fingerprint") or "")
        if issued and not orphan:
            # Issued, but the summary named no fingerprint: it cannot be revoked by name.
            result.orphan_revoked = False
        elif orphan:
            # Issued but never installed: nobody holds that certificate. Revoke it.
            result.orphan_fingerprint = orphan
            try:
                ctl_step(["revoke", "--fingerprint", orphan])
                result.orphan_revoked = True
            except HostVaultRenewError as revoke_exc:
                result.orphan_revoked = False
                result.orphan_error = str(revoke_exc)

    if result.client is not None and result.client.get("mode") == "rotated":
        superseded = str(result.client.get("supersedes") or "")
        try:
            retired = ctl_step([
                "retire-identity",
                "--fingerprint", superseded,
                "--overlap", str(ROTATION_OVERLAP_SECONDS),
            ])
            result.client["old_accepted_until"] = retired.get("accepted_until", "")
        except HostVaultRenewError as exc:
            result.retire_error = str(exc)

    # 3. The vault loads its server certificate at start: restart it.
    if managed:
        try:
            restarted = restart(config, assembly, ai_app_root=ai_app_root, platform=platform)
            result.vault = restarted.to_dict()
        except HostVaultConfigurationError as exc:
            result.vault = {"state": "restart-failed", "detail": str(exc)}
    else:
        result.vault = {"state": "not-local"}

    result.after = host_vault_certificate_status(config, vault_home=home, now=now)
    result.next_steps = _next_steps(result, workdir=workdir)
    if result.client_error:
        if result.orphan_revoked is False:
            orphan_note = (
                " The certificate issued for it could not be revoked; it is unused, see the next steps."
            )
        elif result.orphan_revoked:
            orphan_note = " The certificate issued for it was never installed and has been revoked."
        else:
            orphan_note = ""
        raise HostVaultRenewError(
            "The server certificate was renewed, but the client identity was not "
            f"({result.client_error}). The current client certificate, key and their "
            f"expiry in the vault are unchanged.{orphan_note}",
            result=result,
        )
    return result


def _next_steps(result: HostVaultRenewResult, *, workdir: Path) -> list[str]:
    steps: list[str] = []
    if result.client_error:
        if result.orphan_revoked is False and result.orphan_fingerprint:
            steps.append(
                "Revoke the unused certificate issued during this run: "
                f"`{result.ctl_command} revoke --fingerprint {result.orphan_fingerprint}`"
                + (f" ({result.orphan_error})." if result.orphan_error else ".")
            )
        elif result.orphan_revoked is False:
            steps.append(
                "A certificate was issued but not installed and could not be identified for "
                f"revocation: list the identities with `{result.ctl_command} list` and revoke the "
                "newest record of this deployment with `revoke --fingerprint <fingerprint>`."
            )
        steps.append(
            "Fix the cause above, then renew the client identity again with "
            "`kdcube secrets backend host-vault renew --yes` (the server certificate is "
            "renewed again too, harmlessly). The current client certificate keeps its own "
            "expiry until then."
        )
    if result.retire_error:
        superseded = str((result.client or {}).get("supersedes") or "")
        steps.append(
            "The new client identity is installed, but shortening the old certificate's "
            f"acceptance failed ({result.retire_error}). That is safe: the old certificate "
            "stays accepted until its own expiry. To finish, run "
            f"`{result.ctl_command} retire-identity --fingerprint {superseded} "
            f"--overlap {ROTATION_OVERLAP_SECONDS}`."
        )
    vault_state = str((result.vault or {}).get("state") or "")
    if vault_state == "not-local":
        steps.append(
            "Restart the host vault service on its host: it reads its server certificate "
            "only when it starts."
        )
    elif vault_state == "restart-failed":
        steps.append(
            "Restart the host vault service yourself: it reads its server certificate "
            f"only when it starts ({(result.vault or {}).get('detail', '')})."
        )
    if result.client is not None:
        step = (
            f"Restart the runtime so kdcube-secrets uses the new client certificate: "
            f"`kdcube stop --workdir {workdir}` then `kdcube start --workdir {workdir}`. "
            "Compose mounts each identity file by path and renewal replaced the files, "
            "so a running kdcube-secrets keeps the old ones until it is recreated."
        )
        if result.client.get("mode") == "rotated" and result.client.get("old_accepted_until"):
            step += (
                f" The old client certificate stays accepted until "
                f"{result.client['old_accepted_until']} ({ROTATION_OVERLAP_SECONDS // 3600} hours "
                "after the new one was installed); restart before then."
            )
        elif result.client.get("mode") == "rotated":
            step += (
                " The old client certificate stays accepted until its own expiry "
                f"({result.client.get('old_not_after', '')}); restart before then."
            )
        steps.append(step)
    return steps


__all__ = [
    "HOSTVAULTCTL_RELATIVE",
    "HostVaultRenewError",
    "HostVaultRenewResult",
    "renew_host_vault_certificates",
]
