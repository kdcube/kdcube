# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Operator tool for the host vault home (the privileged installer side).

Two roles share one script so the flows stay in one place:

Host side (runs as the vault user against KDCUBE_HOST_VAULT_HOME):
  init --server-name NAME [--server-name NAME ...]
      issuing CA (ca/ca.key 0400 + tls/ca.crt), server certificate for the
      listed names (tls/server.crt, tls/server.key), first root key, empty
      trust registry.
  enroll --deployment-id ID --namespace T/P/APP [...] --csr FILE --out FILE
      one-use enrollment: the operator session IS the provisioning channel in
      this phase (ticket minted and consumed in one step), the CSR's own
      subject is discarded, the issued certificate goes to --out.
  rotate-identity --fingerprint FP --csr FILE --out FILE [--overlap SECONDS]
  revoke --fingerprint FP
  list
  rotate-root-key
      new root key becomes current and every committed record is rewrapped
      (values untouched, still readable).
  renew-server [--days N]
      new server certificate from the existing CA for exactly the names of the
      current tls/server.crt; the old pair is kept in tls/replaced-<UTC time>/.
      The vault reads its certificate when it starts: restart it afterwards.
  renew-identity --cert FILE --csr FILE --out FILE [--days N]
      phase one of a client renewal for the deployment whose current
      certificate is --cert: records the new identity and leaves the current
      one untouched (it keeps its own expiry). A lapsed identity is reissued
      for the same deployment id and namespaces. A revoked or unknown identity
      is refused.
  retire-identity --fingerprint FP [--overlap SECONDS]
      phase two, only after the deployment installed the new identity: the
      superseded certificate stays accepted for at most --overlap more
      seconds (default 86400, 24 hours). If an install fails, revoke the
      unused new identity instead.

Deployment side (runs INSIDE the deployment boundary, never on an operator
laptop):
  deployment-keygen --dir DIR
      private key (host-vault-client.key, 0400) + CSR (host-vault-client.csr)
      generated in place; only the CSR leaves DIR.
  deployment-install --dir DIR --cert FILE --ca FILE
      writes the issued certificate and CA beside the key.
  deployment-renew-keygen --dir DIR
      a new key + CSR in DIR/renew-staging/; the current identity is untouched.
  deployment-renew-install --dir DIR --cert FILE --ca FILE
      checks that the issued certificate matches the staged key and the CA,
      keeps the current files in DIR/replaced-<UTC time>/, then renames the new
      ones into place, one file at a time, rolling back on failure.

Renewal in one step, for a local vault: `kdcube secrets backend host-vault renew`.

No command prints, reads, or accepts a secret value.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
from pathlib import Path

from kdcube_ai_app.infra.secrets.host_vault.identity import (
    DEFAULT_CERT_DAYS,
    ROTATION_OVERLAP_SECONDS,
    DeploymentKey,
    HostIssuingCA,
    TrustRegistry,
    certificate_names,
    certificate_not_after,
    fingerprint_of,
    verify_issued_identity,
)
from kdcube_ai_app.infra.secrets.host_vault.protocol import VaultError
from kdcube_ai_app.infra.secrets.host_vault.keys import FileRootKeyProvider
from kdcube_ai_app.infra.secrets.host_vault.storage import FileDurableSecretStore


def _home(args: argparse.Namespace) -> Path:
    return Path(args.home or os.getenv("KDCUBE_HOST_VAULT_HOME", "/var/lib/kdcube-host-vault"))


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _load_ca(home: Path) -> HostIssuingCA:
    return HostIssuingCA(key_pem=(home / "ca" / "ca.key").read_bytes(), cert_pem=(home / "tls" / "ca.crt").read_bytes())


CLIENT_CERT = "host-vault-client.crt"
CLIENT_KEY = "host-vault-client.key"
CLIENT_CA = "host-vault-ca.crt"
CLIENT_CSR = "host-vault-client.csr"
RENEW_STAGING = "renew-staging"


def _iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _replaced_dir(parent: Path) -> Path:
    """A new ``replaced-<UTC time>`` folder (0700) beside the files it keeps."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = parent / f"replaced-{stamp}"
    suffix = 1
    while candidate.exists():
        suffix += 1
        candidate = parent / f"replaced-{stamp}-{suffix}"
    candidate.mkdir(mode=0o700)
    return candidate


def _keep(source: Path, target: Path) -> None:
    """Keep ``source`` at ``target`` without moving it: a hard link (same
    inode and mode), or a copy with its mode where a link is not possible."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _swap_in(directory: Path, replacements: list[tuple[str, Path]], replaced: Path) -> None:
    """Install new files over the current ones with no moment where a name is
    missing: each current file is first kept in ``replaced``, then the new one
    is renamed over it. A failure puts back the files already swapped and
    re-raises, so the current set stays in place."""
    for name, _new in replacements:
        if (directory / name).exists():
            _keep(directory / name, replaced / name)
    swapped: list[str] = []
    try:
        for name, new in replacements:
            os.replace(new, directory / name)
            swapped.append(name)
    except BaseException:
        for name in reversed(swapped):
            if (replaced / name).exists():
                os.replace(replaced / name, directory / name)
        raise


def cmd_init(args: argparse.Namespace) -> int:
    home = _home(args)
    if (home / "ca" / "ca.key").exists():
        print(f"refusing: {home}/ca/ca.key already exists", file=sys.stderr)
        return 2
    ca = HostIssuingCA.generate()
    (home / "tls").mkdir(parents=True, exist_ok=True)
    (home / "tls" / "ca.crt").write_bytes(ca.cert_pem)
    key_pem, cert_pem = ca.issue_server(hostnames=list(args.server_name))
    _write_private(home / "tls" / "server.key", key_pem)
    (home / "tls" / "server.crt").write_bytes(cert_pem)
    _write_private(home / "ca" / "ca.key", ca.key_pem)
    key_id = FileRootKeyProvider(home / "root-keys").rotate()
    TrustRegistry(home / "trust.json", ca=ca)
    (home / "store").mkdir(parents=True, exist_ok=True)
    os.chmod(home / "store", 0o700)
    print(json.dumps({"home": str(home), "root_key": key_id, "server_names": list(args.server_name)}))
    return 0


def cmd_enroll(args: argparse.Namespace) -> int:
    home = _home(args)
    registry = TrustRegistry(home / "trust.json", ca=_load_ca(home))
    ticket = registry.mint_ticket(deployment_id=args.deployment_id, namespaces=list(args.namespace), ttl_seconds=60)
    cert_pem, record = registry.enroll(ticket_id=ticket.ticket_id, csr_pem=Path(args.csr).read_bytes(), days=args.days)
    Path(args.out).write_bytes(cert_pem)
    print(json.dumps(record.to_dict()))
    return 0


def cmd_rotate_identity(args: argparse.Namespace) -> int:
    home = _home(args)
    registry = TrustRegistry(home / "trust.json", ca=_load_ca(home))
    cert_pem, record = registry.rotate(
        current_fingerprint=args.fingerprint, csr_pem=Path(args.csr).read_bytes(), days=args.days,
        overlap_seconds=args.overlap,
    )
    Path(args.out).write_bytes(cert_pem)
    print(json.dumps(record.to_dict()))
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    TrustRegistry(_home(args) / "trust.json").revoke(args.fingerprint)
    print(json.dumps({"revoked": args.fingerprint}))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    for record in TrustRegistry(_home(args) / "trust.json").records():
        print(json.dumps(record.to_dict()))
    return 0


def cmd_rotate_root_key(args: argparse.Namespace) -> int:
    home = _home(args)
    keys = FileRootKeyProvider(home / "root-keys")
    key_id = keys.rotate()
    rewrapped = FileDurableSecretStore(home / "store", keys).rewrap_all()
    print(json.dumps({"root_key": key_id, "rewrapped": rewrapped}))
    return 0


def cmd_deployment_keygen(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    if (directory / "host-vault-client.key").exists():
        print(f"refusing: {directory}/host-vault-client.key already exists", file=sys.stderr)
        return 2
    key = DeploymentKey.generate()
    _write_private(directory / "host-vault-client.key", key.pem)
    (directory / "host-vault-client.csr").write_bytes(key.csr())
    print(json.dumps({"csr": str(directory / "host-vault-client.csr")}))
    return 0


def cmd_deployment_install(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    (directory / "host-vault-client.crt").write_bytes(Path(args.cert).read_bytes())
    (directory / "host-vault-ca.crt").write_bytes(Path(args.ca).read_bytes())
    print(json.dumps({"identity": str(directory)}))
    return 0


def cmd_renew_server(args: argparse.Namespace) -> int:
    home = _home(args)
    tls = home / "tls"
    required = (home / "ca" / "ca.key", tls / "ca.crt", tls / "server.crt", tls / "server.key")
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        print(
            "refusing: renew-server needs the vault's CA and current server certificate; "
            f"missing: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 2
    old_pem = (tls / "server.crt").read_bytes()
    names = certificate_names(old_pem)
    if not names:
        print(f"refusing: {tls / 'server.crt'} names no host", file=sys.stderr)
        return 2
    key_pem, cert_pem = _load_ca(home).issue_server(hostnames=names, days=args.days)
    new_key = tls / ".server.key.new"
    new_cert = tls / ".server.crt.new"
    for stale in (new_key, new_cert):
        stale.unlink(missing_ok=True)
    replaced = None
    try:
        _write_private(new_key, key_pem)
        new_cert.write_bytes(cert_pem)
        replaced = _replaced_dir(tls)
        _swap_in(tls, [("server.key", new_key), ("server.crt", new_cert)], replaced)
    finally:
        for leftover in (new_key, new_cert):
            leftover.unlink(missing_ok=True)
    print(json.dumps({
        "renewed": "server",
        "names": names,
        "old_not_after": _iso(certificate_not_after(old_pem)),
        "new_not_after": _iso(certificate_not_after(cert_pem)),
        "replaced": str(replaced),
    }))
    return 0


def cmd_renew_identity(args: argparse.Namespace) -> int:
    home = _home(args)
    current_pem = Path(args.cert).read_bytes()
    registry = TrustRegistry(home / "trust.json", ca=_load_ca(home))
    try:
        cert_pem, record, mode = registry.renew(
            current_fingerprint=fingerprint_of(current_pem), csr_pem=Path(args.csr).read_bytes(),
            days=args.days,
        )
    except VaultError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2
    try:
        Path(args.out).write_bytes(cert_pem)
    except OSError:
        # Never leave an issued certificate active that nobody holds.
        registry.revoke(record.fingerprint)
        raise
    print(json.dumps({
        "renewed": "identity",
        "mode": mode,
        "deployment_id": record.deployment_id,
        "fingerprint": record.fingerprint,
        "supersedes": record.supersedes,
        "old_not_after": _iso(certificate_not_after(current_pem)),
        "new_not_after": _iso(certificate_not_after(cert_pem)),
    }))
    return 0


def cmd_retire_identity(args: argparse.Namespace) -> int:
    registry = TrustRegistry(_home(args) / "trust.json")
    try:
        record = registry.retire(args.fingerprint, overlap_seconds=args.overlap)
    except VaultError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "retired": record.fingerprint,
        "status": record.status,
        "accepted_until": _iso(dt.datetime.fromtimestamp(record.not_after, tz=dt.timezone.utc)),
    }))
    return 0


def cmd_deployment_renew_keygen(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    if not (directory / CLIENT_KEY).is_file() or not (directory / CLIENT_CERT).is_file():
        print(
            f"refusing: {directory} has no current identity to renew; use deployment-keygen and enroll",
            file=sys.stderr,
        )
        return 2
    staging = directory / RENEW_STAGING
    staging.mkdir(mode=0o700, exist_ok=True)
    # Files left by an earlier attempt that stopped half-way; never installed.
    for name in (CLIENT_KEY, CLIENT_CSR, CLIENT_CERT, CLIENT_CA):
        (staging / name).unlink(missing_ok=True)
    key = DeploymentKey.generate()
    _write_private(staging / CLIENT_KEY, key.pem)
    (staging / CLIENT_CSR).write_bytes(key.csr())
    print(json.dumps({"csr": str(staging / CLIENT_CSR), "staging": str(staging)}))
    return 0


def cmd_deployment_renew_install(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    staging = directory / RENEW_STAGING
    if not (staging / CLIENT_KEY).is_file():
        print(f"refusing: no staged key in {staging}; run deployment-renew-keygen first", file=sys.stderr)
        return 2
    missing = [name for name in (CLIENT_CERT, CLIENT_KEY, CLIENT_CA) if not (directory / name).is_file()]
    if missing:
        print(f"refusing: the current identity in {directory} is incomplete: {', '.join(missing)}", file=sys.stderr)
        return 2
    cert_pem = Path(args.cert).read_bytes()
    ca_pem = Path(args.ca).read_bytes()
    try:
        verify_issued_identity(cert_pem=cert_pem, key_pem=(staging / CLIENT_KEY).read_bytes(), ca_cert_pem=ca_pem)
    except VaultError as exc:
        print(f"refusing: {exc}", file=sys.stderr)
        return 2
    (staging / CLIENT_CERT).write_bytes(cert_pem)
    (staging / CLIENT_CA).write_bytes(ca_pem)
    replaced = _replaced_dir(directory)
    # Certificate and key move together; the CA copy last (the same CA on a renewal).
    _swap_in(
        directory,
        [(CLIENT_CERT, staging / CLIENT_CERT), (CLIENT_KEY, staging / CLIENT_KEY), (CLIENT_CA, staging / CLIENT_CA)],
        replaced,
    )
    (staging / CLIENT_CSR).unlink(missing_ok=True)
    try:
        staging.rmdir()
    except OSError:
        pass
    print(json.dumps({
        "identity": str(directory),
        "fingerprint": fingerprint_of(cert_pem),
        "not_after": _iso(certificate_not_after(cert_pem)),
        "replaced": str(replaced),
    }))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hostvaultctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", help="vault home (default $KDCUBE_HOST_VAULT_HOME or /var/lib/kdcube-host-vault)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init")
    p.add_argument("--server-name", action="append", required=True, help="DNS name or IP the vault answers on (repeatable)")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("enroll")
    p.add_argument("--deployment-id", required=True)
    p.add_argument("--namespace", action="append", required=True, help="tenant/project/application or tenant/project/* (repeatable)")
    p.add_argument("--csr", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--days", type=int, default=90)
    p.set_defaults(func=cmd_enroll)

    p = sub.add_parser("rotate-identity")
    p.add_argument("--fingerprint", required=True)
    p.add_argument("--csr", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--overlap", type=int, default=24 * 3600)
    p.set_defaults(func=cmd_rotate_identity)

    p = sub.add_parser("revoke")
    p.add_argument("--fingerprint", required=True)
    p.set_defaults(func=cmd_revoke)

    sub.add_parser("list").set_defaults(func=cmd_list)
    sub.add_parser("rotate-root-key").set_defaults(func=cmd_rotate_root_key)

    p = sub.add_parser("renew-server")
    p.add_argument("--days", type=int, default=DEFAULT_CERT_DAYS)
    p.set_defaults(func=cmd_renew_server)

    p = sub.add_parser("renew-identity")
    p.add_argument("--cert", required=True, help="the deployment's current client certificate")
    p.add_argument("--csr", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--days", type=int, default=DEFAULT_CERT_DAYS)
    p.set_defaults(func=cmd_renew_identity)

    p = sub.add_parser("retire-identity")
    p.add_argument("--fingerprint", required=True, help="the superseded certificate's fingerprint")
    p.add_argument("--overlap", type=int, default=ROTATION_OVERLAP_SECONDS,
                   help="seconds it stays accepted (default %(default)s)")
    p.set_defaults(func=cmd_retire_identity)

    p = sub.add_parser("deployment-keygen")
    p.add_argument("--dir", required=True)
    p.set_defaults(func=cmd_deployment_keygen)

    p = sub.add_parser("deployment-install")
    p.add_argument("--dir", required=True)
    p.add_argument("--cert", required=True)
    p.add_argument("--ca", required=True)
    p.set_defaults(func=cmd_deployment_install)

    p = sub.add_parser("deployment-renew-keygen")
    p.add_argument("--dir", required=True)
    p.set_defaults(func=cmd_deployment_renew_keygen)

    p = sub.add_parser("deployment-renew-install")
    p.add_argument("--dir", required=True)
    p.add_argument("--cert", required=True)
    p.add_argument("--ca", required=True)
    p.set_defaults(func=cmd_deployment_renew_install)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
