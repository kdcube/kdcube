# SPDX-License-Identifier: MIT
"""KDCube instances: a prepared seed environment, copied under its own name (K2a, the capacity-1 first cut).

An instance is a copy of a seed workdir that a person prepared with ``kdcube init`` / ``kdcube config``.
Provision copies only what the configuration export copies (``kdcube config export
--include-platform-descriptors`` without user data): the descriptors, the platform secrets and the app secrets.
It never copies the seed's data, its per-user secrets, the tokens Connection Hub acquired, or the runtime-record
folders under ``config/secrets/`` (see ``runtime_secrets_export``). Then it applies only what makes the instance
separate and pinned: its name, its ports from one base, the platform ref and app refs, and its lease.

This module holds the parts that need no Docker and no network: names and paths, the instance record, port
derivation and the port check, detection of other runtimes, the staged-input overrides and their fingerprint.
The commands that run Docker are in ``instances_lifecycle``.

The first cut runs one instance per host: it still uses today's compose project name, image tags and lock, so
provision refuses while any other KDCube runtime exists on the host. Instance identity for several instances per
host is the next item (K1a).
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import socket
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

import yaml

RECORD_SCHEMA = "kdcube.instance.v1"
RECORD_FILENAME = "instance.json"
STAGING_DIRNAME = "seed-export"
DEFAULT_INSTANCES_BASE = Path.home() / ".kdcube" / "instances"

INSTANCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

# Host ports with an assembly ``ports.*`` key, as offsets from the instance's port base.
PORT_OFFSETS: Mapping[str, int] = {
    "ui": 0,
    "ui_ssl": 1,
    "ingress": 10,
    "proc": 20,
    "metrics": 90,
}
# Host ports the all-in-one compose file binds without a descriptor key (K1b gives them keys). They are
# checked, never moved.
FIXED_HOST_PORTS: Mapping[str, int] = {
    "postgres": 5432,
    "redis": 6379,
    "clamav": 3310,
    "pgadmin": 5050,
}
# How each derived port reaches Compose (trial 4 on spark1). assembly.yaml's ports.ingress / ports.proc /
# ports.metrics are the services' IN-CONTAINER listen ports (sdk config reads them), and compose maps
# "${CHAT_APP_PORT}:8010" etc. with a fixed container side that the web proxy's upstreams also use
# (chat-ingress:8010, chat-proc:8020). So an instance pins those three to the container ports in assembly.yaml
# and moves only the host side, through the host-only config/.env variables below. ports.ui / ports.ui_ssl are
# host-only already (the proxy listens on 80 inside), so they stay in assembly.yaml.
CONTAINER_LISTEN_PORTS: Mapping[str, int] = {"ingress": 8010, "proc": 8020, "metrics": 8090}
HOST_PORT_ENV: Mapping[str, str] = {"ingress": "CHAT_APP_PORT", "proc": "CHAT_PROCESSOR_PORT",
                                    "metrics": "METRICS_PORT"}
ASSEMBLY_HOST_PORTS = ("ui", "ui_ssl")
PORT_BASE_MIN = 1024
PORT_BASE_MAX = 65535 - max(PORT_OFFSETS.values())

DESCRIPTOR_FILES = ("assembly.yaml", "bundles.yaml", "gateway.yaml", "economics.yaml")
SECRET_DESCRIPTOR_FILES = ("secrets.yaml", "bundles.secrets.yaml")
SECRETS_FOLDER = "secrets"
ALL_IN_ONE_MODE = "all-in-one"


class InstanceError(Exception):
    """A refusal with a message that names what to change. It never carries a secret value."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_instance_name(name: str) -> str:
    value = str(name or "").strip()
    if not INSTANCE_NAME_RE.match(value):
        raise InstanceError(
            "instance_name_invalid",
            f"Instance name {value!r} is not valid: use 1-40 lowercase letters, digits and hyphens, "
            "starting with a letter or digit.",
        )
    return value


@dataclass(frozen=True)
class InstancePaths:
    """Where one instance lives: ``<base>/<name>/``, with its record, its staged seed export and its workdir."""

    base: Path
    name: str

    @property
    def root(self) -> Path:
        return self.base / self.name

    @property
    def record(self) -> Path:
        return self.root / RECORD_FILENAME

    @property
    def staging(self) -> Path:
        return self.root / STAGING_DIRNAME

    def workdir(self, tenant: str, project: str) -> Path:
        """The runtime workdir keeps the CLI's contract: its folder name is ``<tenant>__<project>``."""
        return self.root / f"{tenant}__{project}"


def instance_paths(name: str, base: Optional[Path] = None) -> InstancePaths:
    return InstancePaths(base=Path(base or DEFAULT_INSTANCES_BASE).expanduser().resolve(),
                         name=validate_instance_name(name))


@dataclass
class InstanceRecord:
    """What provision recorded about one instance; the source for ``instances list`` and deprovision."""

    name: str
    seed: str
    inputs_fingerprint: str
    tenant: str
    project: str
    workdir: str
    port_base: int
    ports: dict[str, int]
    refs: dict[str, str]
    lease_until: str = ""
    state: str = "provisioning"
    created_at: str = ""
    updated_at: str = ""
    schema: str = RECORD_SCHEMA
    extra: dict[str, object] = field(default_factory=dict)

    def to_json(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> "InstanceRecord":
        if data.get("schema") != RECORD_SCHEMA:
            raise InstanceError("instance_record_invalid", "The instance record has an unknown schema.")
        known = {name for name in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{key: value for key, value in data.items() if key in known})


def load_record(paths: InstancePaths) -> Optional[InstanceRecord]:
    try:
        data = json.loads(paths.record.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise InstanceError("instance_record_unreadable",
                            f"The instance record {paths.record} cannot be read: {type(exc).__name__}.") from exc
    return InstanceRecord.from_json(data)


def save_record(paths: InstancePaths, record: InstanceRecord) -> None:
    paths.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = paths.record.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, paths.record)


def list_records(base: Optional[Path] = None) -> list[InstanceRecord]:
    root = Path(base or DEFAULT_INSTANCES_BASE).expanduser()
    if not root.is_dir():
        return []
    records = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not INSTANCE_NAME_RE.match(child.name):
            continue
        record = load_record(InstancePaths(base=root.resolve(), name=child.name))
        if record is not None:
            records.append(record)
    return records


# --- ports -----------------------------------------------------------------------------------------------


def derive_ports(port_base: int) -> dict[str, int]:
    """Every keyed host port from one base: ``base + offset`` (W45 design note, section 4.5)."""
    try:
        base = int(port_base)
    except (TypeError, ValueError) as exc:
        raise InstanceError("port_base_invalid", f"--port-base must be a number, got {port_base!r}.") from exc
    if not PORT_BASE_MIN <= base <= PORT_BASE_MAX:
        raise InstanceError("port_base_invalid",
                            f"--port-base must be between {PORT_BASE_MIN} and {PORT_BASE_MAX}, got {base}.")
    return {key: base + offset for key, offset in PORT_OFFSETS.items()}


PortProbe = Callable[[int], bool]


def port_is_free(port: int) -> bool:
    """True when nothing listens on ``port`` on all interfaces or on loopback."""
    for host in ("0.0.0.0", "127.0.0.1"):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((host, port))
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                    return False
                raise
    return True


def taken_ports(ports: Mapping[str, int], probe: PortProbe = port_is_free) -> list[tuple[str, int]]:
    """The ``(name, port)`` pairs, keyed and fixed, that something already holds."""
    wanted = {**{name: int(port) for name, port in ports.items()}, **dict(FIXED_HOST_PORTS)}
    return [(name, port) for name, port in sorted(wanted.items(), key=lambda item: item[1]) if not probe(port)]


def refuse_taken_ports(ports: Mapping[str, int], probe: PortProbe = port_is_free) -> None:
    taken = taken_ports(ports, probe)
    if taken:
        listed = ", ".join(f"{name} {port}" for name, port in taken)
        raise InstanceError(
            "ports_taken",
            f"These host ports are already in use: {listed}. Choose another --port-base, or stop what holds them. "
            "The postgres, redis, clamav and pgadmin ports are fixed until instances get their own (K1b).",
        )


# --- other runtimes --------------------------------------------------------------------------------------


def other_runtimes(
    *,
    local_workdirs: Iterable[Path],
    running_projects: Iterable[str],
    own_workdir: Optional[Path] = None,
) -> list[str]:
    """What blocks a capacity-1 instance: any other initialized runtime workdir, or any running compose project.

    The first cut uses today's compose project name and image tags, so a second KDCube on the host would collide
    with it (W45 design note, section 1.6). ``own_workdir`` is this instance's own, on a repeated provision.
    """
    own = Path(own_workdir).resolve() if own_workdir is not None else None
    found = []
    for workdir in local_workdirs:
        path = Path(workdir).resolve()
        if own is not None and path == own:
            continue
        found.append(f"runtime workdir {path}")
    for project in running_projects:
        if project in ("all_in_one_kdcube", "custom-ui-managed-infra"):
            found.append(f"running compose project {project}")
    return found


def refuse_other_runtimes(blockers: Sequence[str]) -> None:
    if blockers:
        raise InstanceError(
            "other_runtime_on_host",
            "This first version runs one KDCube per host, and the host already has: "
            + "; ".join(blockers)
            + ". Provision on a host with no other KDCube, or wait for several instances per host (K1a).",
        )


# --- the staged seed export ------------------------------------------------------------------------------


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise InstanceError("seed_descriptor_invalid", f"{path.name} in the seed is not a mapping.")
    return data


def _write_yaml(path: Path, data: Mapping[str, object]) -> None:
    path.write_text(yaml.safe_dump(dict(data), sort_keys=False), encoding="utf-8")


def seed_context(staging: Path) -> tuple[str, str]:
    """The seed's tenant and project, from its staged ``assembly.yaml``."""
    context = _load_yaml(staging / "assembly.yaml").get("context") or {}
    tenant = str((context or {}).get("tenant") or "").strip()
    project = str((context or {}).get("project") or "").strip()
    if not tenant or not project:
        raise InstanceError("seed_context_missing",
                            "The seed's assembly.yaml does not name context.tenant and context.project.")
    return tenant, project


def parse_refs(raw: str) -> dict[str, str]:
    """``kdcube=<ref>,connection-hub@1-0=<ref>`` into a mapping. ``kdcube`` is the platform."""
    refs: dict[str, str] = {}
    for part in [item.strip() for item in str(raw or "").split(",") if item.strip()]:
        name, sep, ref = part.partition("=")
        if not sep or not name.strip() or not ref.strip():
            raise InstanceError("refs_invalid", f"--refs entry {part!r} must be <name>=<ref>.")
        refs[name.strip()] = ref.strip()
    if "kdcube" not in refs:
        raise InstanceError("refs_invalid", "--refs must name the platform: kdcube=<ref>.")
    return refs


def apply_overrides(staging: Path, *, ports: Mapping[str, int], refs: Mapping[str, str]) -> None:
    """Write the instance's own values into the staged descriptors, and nothing else.

    ``assembly.yaml``: the host-only ports (``ui``, ``ui_ssl``), the in-container listen ports pinned to the
    compose container side (``ingress``, ``proc``, ``metrics``; their host side goes to ``config/.env`` after init,
    see ``host_port_env``), and ``platform.ref``. ``bundles.yaml``: the ``ref`` of each named app, which must be a
    git app (an app given by a local path has no ref to pin; W45 decision D9 is a later step).
    """
    assembly_path = staging / "assembly.yaml"
    assembly = _load_yaml(assembly_path)
    ports_block = dict(assembly.get("ports") or {})
    for name, port in ports.items():
        if name in ASSEMBLY_HOST_PORTS:
            ports_block[name] = str(port)
    for name, port in CONTAINER_LISTEN_PORTS.items():
        ports_block[name] = str(port)
    assembly["ports"] = ports_block
    platform = dict(assembly.get("platform") or {})
    platform["ref"] = refs["kdcube"]
    assembly["platform"] = platform
    _write_yaml(assembly_path, assembly)

    app_refs = {name: ref for name, ref in refs.items() if name != "kdcube"}
    if not app_refs:
        return
    bundles_path = staging / "bundles.yaml"
    bundles = _load_yaml(bundles_path)
    items = list(((bundles.get("bundles") or {}).get("items")) or [])
    by_id = {str(item.get("id")): item for item in items if isinstance(item, dict)}
    for app_id, ref in app_refs.items():
        item = by_id.get(app_id)
        if item is None:
            raise InstanceError("app_not_in_seed", f"--refs names {app_id!r}, which the seed's bundles.yaml lacks.")
        if not item.get("repo"):
            raise InstanceError(
                "app_ref_needs_git_app",
                f"{app_id!r} is a local path app in the seed, so it has no ref to pin. Make it a git app "
                "(repo, ref, subdir) in the seed, or leave it out of --refs.",
            )
        item["ref"] = ref
    _write_yaml(bundles_path, bundles)


def host_port_env(ports: Mapping[str, int]) -> dict[str, str]:
    """The config/.env values that move only the host side of the ingress, proc and metrics mappings."""
    return {HOST_PORT_ENV[name]: str(port) for name, port in ports.items() if name in HOST_PORT_ENV}


def compose_mode_of(seed_workdir: Path) -> str:
    """The seed's compose mode, read as the CLI reads it (``KDCUBE_COMPOSE_MODE`` in ``config/.env``)."""
    env_path = Path(seed_workdir) / "config" / ".env"
    if not env_path.exists():
        return ALL_IN_ONE_MODE
    for line in env_path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "KDCUBE_COMPOSE_MODE":
            return value.strip().strip("'\"") or ALL_IN_ONE_MODE
    return ALL_IN_ONE_MODE


def refuse_non_all_in_one(seed_workdir: Path) -> None:
    mode = compose_mode_of(seed_workdir)
    if mode != ALL_IN_ONE_MODE:
        raise InstanceError(
            "seed_not_all_in_one",
            f"The seed's KDCUBE_COMPOSE_MODE is {mode!r}; an instance needs an all-in-one seed, which brings its "
            "own Postgres and Redis (W45 decision D8).",
        )


def _key_paths(node: object, prefix: str = "") -> list[str]:
    if isinstance(node, Mapping):
        paths: list[str] = []
        for key in sorted(node, key=str):
            paths.extend(_key_paths(node[key], f"{prefix}.{key}" if prefix else str(key)))
        return paths
    if isinstance(node, list):
        paths = []
        for index, item in enumerate(node):
            paths.extend(_key_paths(item, f"{prefix}[{index}]"))
        return paths
    return [prefix]


def inputs_fingerprint(staging: Path) -> str:
    """sha256 over the staged inputs, with secrets reduced to their key names (W45 decision D6).

    The descriptors count by content; ``secrets.yaml``, ``bundles.secrets.yaml`` and the ``secrets/`` folder
    count by key name only, so adding or removing a secret changes the fingerprint and a value never enters it.
    """
    digest = hashlib.sha256()
    for name in DESCRIPTOR_FILES:
        digest.update(f"\0file:{name}\0".encode("utf-8"))
        digest.update(yaml.safe_dump(_load_yaml(staging / name), sort_keys=True).encode("utf-8"))
    for name in SECRET_DESCRIPTOR_FILES:
        digest.update(f"\0keys:{name}\0".encode("utf-8"))
        for path in _key_paths(_load_yaml(staging / name)):
            digest.update(path.encode("utf-8") + b"\n")
    folder = staging / SECRETS_FOLDER
    digest.update(b"\0folder:secrets\0")
    if folder.is_dir():
        for path in sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()):
            digest.update(path.encode("utf-8") + b"\n")
    return digest.hexdigest()


# --- the host-independent configuration digest (the receipt's config_digest) ---------------------------

CONFIG_DIGEST_SCHEME = "kdcube.config-digest.v1"
# assembly.yaml keys that only say where this deployment runs, never what it is.
HOST_SPECIFIC_ASSEMBLY_KEYS = ("ports", "paths", "domain", "cors")
_URL_AUTHORITY = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/?#]+", re.IGNORECASE)


def _host_independent(node: object, *, key: str = "") -> object:
    """Drop the refs (recorded apart) and reduce URL hosts and absolute paths to placeholders."""
    if isinstance(node, Mapping):
        return {name: _host_independent(value, key=str(name)) for name, value in node.items() if str(name) != "ref"}
    if isinstance(node, list):
        return [_host_independent(item, key=key) for item in node]
    if isinstance(node, str):
        text = _URL_AUTHORITY.sub(lambda match: f"{match.group(1)}<host>", node)
        if text.startswith(("/", "~/")) and key not in ("module", "subdir"):
            return "<path>"
        return text
    return node


def config_digest(directory: Path) -> str:
    """sha256 of a deployment's effective configuration, the same for one configuration on any host.

    It reads a descriptor directory (a runtime's ``config/`` or a configuration export) and hashes, in this order
    and as canonical YAML (sorted keys): ``assembly.yaml`` without ``ports``, ``paths``, ``domain`` and ``cors``;
    ``bundles.yaml``, ``gateway.yaml`` and ``economics.yaml``; with every ``ref`` removed (the requested refs are in
    the receipt apart from it), every URL's host reduced to ``<host>`` and every absolute path to ``<path>``. Secrets
    count by key name only: the key paths of ``secrets.yaml`` and ``bundles.secrets.yaml`` and the relative names in
    ``secrets/``. So the digest changes when, and only when, the configuration changes, and never with the host,
    the ports or the folder it runs from (W45 decision D6; the operator's remote-ready receipt, W48).
    """
    digest = hashlib.sha256(f"{CONFIG_DIGEST_SCHEME}\n".encode("utf-8"))
    for name in DESCRIPTOR_FILES:
        document = _load_yaml(Path(directory) / name)
        if name == "assembly.yaml":
            document = {key: value for key, value in document.items() if key not in HOST_SPECIFIC_ASSEMBLY_KEYS}
        digest.update(f"\0file:{name}\0".encode("utf-8"))
        digest.update(yaml.safe_dump(_host_independent(document), sort_keys=True).encode("utf-8"))
    for name in SECRET_DESCRIPTOR_FILES:
        digest.update(f"\0keys:{name}\0".encode("utf-8"))
        for path in _key_paths(_load_yaml(Path(directory) / name)):
            digest.update(path.encode("utf-8") + b"\n")
    folder = Path(directory) / SECRETS_FOLDER
    digest.update(b"\0folder:secrets\0")
    if folder.is_dir():
        for path in sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()):
            digest.update(path.encode("utf-8") + b"\n")
    return f"sha256:{digest.hexdigest()}"


__all__ = [
    "ALL_IN_ONE_MODE",
    "CONFIG_DIGEST_SCHEME",
    "config_digest",
    "DEFAULT_INSTANCES_BASE",
    "FIXED_HOST_PORTS",
    "InstanceError",
    "InstancePaths",
    "InstanceRecord",
    "PORT_OFFSETS",
    "apply_overrides",
    "compose_mode_of",
    "derive_ports",
    "inputs_fingerprint",
    "instance_paths",
    "list_records",
    "load_record",
    "other_runtimes",
    "parse_refs",
    "port_is_free",
    "refuse_non_all_in_one",
    "refuse_other_runtimes",
    "refuse_taken_ports",
    "save_record",
    "seed_context",
    "taken_ports",
    "validate_instance_name",
]
