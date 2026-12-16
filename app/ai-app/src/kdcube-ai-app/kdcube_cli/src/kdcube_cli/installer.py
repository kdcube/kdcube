# SPDX-License-Identifier: MIT
from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import json
import subprocess
import yaml
import subprocess
from dataclasses import dataclass
import secrets
import tempfile
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

from rich.console import Console
from rich.control import Control
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from kdcube_cli import secret_records
from kdcube_cli.bundle_paths import normalize_local_bundle_paths
from kdcube_cli.compose_project import compose_command, compose_project, image_tag
from kdcube_cli.compose_profiles import (
    PROXYLOGIN_PROFILE,
    PROXYLOGIN_SERVICE,
    ComposeProfileConfigurationError,
    compose_profile_args,
    proxy_login_enabled,
)
from kdcube_cli.descriptor_files import (
    copy_descriptor_file,
    enforce_secret_descriptor_permissions,
    write_descriptor_text,
)
from kdcube_cli.host_vault import (
    HostVaultConfigurationError,
    compose_environment as host_vault_compose_environment,
    config_from_assembly as host_vault_config_from_assembly,
    default_runtime_scope_policy,
    validate_assembly_for_start as validate_host_vault_assembly_for_start,
)
from kdcube_cli.host_vault_service import ensure_host_vault_running, startup_certificate_messages
from kdcube_cli.management.models import ManagementSecretTarget
from kdcube_cli.secrets_namespace import canonical_global_secret_root
from kdcube_cli.tty_keys import (
    KEY_DOWN,
    KEY_ENTER,
    KEY_EOF,
    KEY_ESCAPE,
    KEY_INTERRUPT,
    KEY_UP,
    read_tty_key,
)


ENV_FILES = [
    ".env",
    ".env.ingress",
    ".env.proc",
    ".env.metrics",
    ".env.postgres.setup",
    ".env.proxylogin",
]

DEFAULT_PG_PASSWORD = "postgres"
DEFAULT_REDIS_PASSWORD = "redispass"
DEFAULT_WORKSPACE_TENANT = "default"
DEFAULT_WORKSPACE_PROJECT = "default"
CANONICAL_DESCRIPTOR_FILENAMES = (
    "assembly.yaml",
    "secrets.yaml",
    "bundles.yaml",
    "bundles.secrets.yaml",
    "gateway.yaml",
)

@dataclass
class EnvFile:
    path: Path
    lines: List[str]
    entries: Dict[str, Tuple[int, str]]


@dataclass
class PathsContext:
    lib_root: Path
    ai_app_root: Path
    docker_dir: Path
    sample_env_dir: Path
    workdir: Path
    config_dir: Path
    data_dir: Path


# Compose's host ports for the three app services. ports.<name> in assembly.yaml is the service's
# IN-CONTAINER listen port (sdk config reads it; compose maps a fixed container side that the web proxy also
# uses). ports.<name>_host, when set, is the host side only, so a runtime can bind other host ports while every
# service still listens where compose maps (an instance from a port base sets it).
SERVICE_PORTS = (("CHAT_APP_PORT", "ingress", "8010"), ("CHAT_PROCESSOR_PORT", "proc", "8020"),
                 ("METRICS_PORT", "metrics", "8090"))
# Host ports of the all-in-one infrastructure services. Compose binds them as "<address>:${KEY:-default}:<container
# port>", so only the host side moves: a runtime whose assembly names none of these keys renders today's ports.
INFRA_HOST_PORTS = (("KDCUBE_POSTGRES_HOST_PORT", "postgres", "5432"), ("KDCUBE_REDIS_HOST_PORT", "redis", "6379"),
                    ("KDCUBE_CLAMAV_HOST_PORT", "clamav", "3310"), ("KDCUBE_PGADMIN_HOST_PORT", "pgadmin", "5050"))


def redis_save_rule(value: object) -> str:
    """``infra.redis.save`` as Redis's ``save`` argument: pairs of "<seconds> <changes>",
    for example "3600 1 300 100". None or absent means Redis's default rule (returns "")."""
    if value is None:
        return ""
    text = " ".join(str(value).split())
    parts = text.split(" ") if text else []
    if not parts or len(parts) % 2 or not all(p.isdigit() and int(p) > 0 for p in parts):
        raise ValueError(
            "infra.redis.save must be pairs of positive integers '<seconds> <changes>', e.g. '3600 1 300 100'"
        )
    return text


def apply_service_host_ports(env_main: "EnvFile", ports_block: Dict[str, Any]) -> None:
    """Write CHAT_APP_PORT, CHAT_PROCESSOR_PORT and METRICS_PORT into config/.env (read by Compose only) from
    assembly ports.<name>_host when set, else ports.<name>, else the default; record the value back under the
    key it came from, never moving the listen port."""
    for env_key, port_key, default_val in SERVICE_PORTS:
        host_key = f"{port_key}_host"
        host_value = ports_block.get(host_key)
        source = host_key if host_value is not None and not is_placeholder(str(host_value)) else port_key
        current = env_main.entries.get(env_key, (None, None))[1]
        value = ports_block.get(source)
        if value is not None and not is_placeholder(str(value)):
            update_env_value(env_main, env_key, str(value))
            current = str(value)
        if is_placeholder(current):
            update_env_value(env_main, env_key, default_val)
            current = default_val
        ports_block[source] = str(current)


def apply_redis_save(env_main: "EnvFile", save: Any) -> None:
    """Write Redis's snapshot rule into config/.env (read by Compose only) as ``REDIS_SAVE`` from assembly
    ``infra.redis.save``. Without it the key is removed, so Compose passes Redis's default rule."""
    rule = redis_save_rule(save)
    if rule:
        update_env_value(env_main, "REDIS_SAVE", rule)
    else:
        remove_env_key(env_main, "REDIS_SAVE")


def apply_infra_host_ports(env_main: "EnvFile", ports_block: Dict[str, Any]) -> None:
    """Write the infrastructure host ports into config/.env (read by Compose only) from assembly ``ports.postgres``,
    ``ports.redis``, ``ports.clamav`` and ``ports.pgadmin``. A key the assembly does not name is removed from
    ``.env``, so Compose falls back to the port it always used."""
    for env_key, port_key, _default_val in INFRA_HOST_PORTS:
        value = ports_block.get(port_key)
        if value is not None and not is_placeholder(str(value)):
            update_env_value(env_main, env_key, str(value).strip())
        else:
            remove_env_key(env_main, env_key)


def is_placeholder(value: Optional[str]) -> bool:
    if value is None:
        return True
    stripped = value.strip().strip("'\"")
    if not stripped:
        return True
    if stripped.upper() in {"TENANT_ID", "PROJECT_ID"}:
        return True
    if "<" in stripped and ">" in stripped:
        return True
    if "/absolute/path" in stripped or "absolute/path" in stripped:
        return True
    if "path/to/" in stripped or stripped.startswith("path/to"):
        return True
    if "relative_path" in stripped.lower():
        return True
    if "platform-repo/" in stripped or "frontend-repo/" in stripped:
        return True
    if "..." in stripped:
        return True
    if "changeme" in stripped.lower():
        return True
    return False


def is_default_tenant_project(value: Optional[str]) -> bool:
    if value is None:
        return True
    stripped = value.strip().strip("'\"").lower()
    return stripped == "default"


def safe_workspace_name(value: Optional[object], *, default: str) -> str:
    text = str(value or "").strip()
    if not text:
        return default
    safe = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return safe or default


def workspace_namespace(tenant: Optional[object], project: Optional[object]) -> str:
    tenant_safe = safe_workspace_name(tenant, default=DEFAULT_WORKSPACE_TENANT)
    project_safe = safe_workspace_name(project, default=DEFAULT_WORKSPACE_PROJECT)
    return f"{tenant_safe}__{project_safe}"


def workspace_runtime_dir(base_workdir: Path, tenant: Optional[object], project: Optional[object]) -> Path:
    return base_workdir / workspace_namespace(tenant, project)


def normalize_secrets_provider(value: Optional[object], *, default: str) -> str:
    raw = str(value or "").strip().lower().replace("_", "-")
    if raw in {"local", "service", "sidecar", "secrets-service"}:
        return "secrets-service"
    if raw in {"aws", "aws-sm", "awssm"}:
        return "aws-sm"
    if raw in {"memory", "in-memory", "inmemory", "none", "env", "disabled"}:
        return "in-memory"
    if raw:
        return raw
    return default


def parse_env(lines: List[str]) -> Dict[str, Tuple[int, str]]:
    entries: Dict[str, Tuple[int, str]] = {}
    for idx, line in enumerate(lines):
        if not line or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2)
        entries[key] = (idx, value)
    return entries


def update_env_value(env_file: EnvFile, key: str, value: str) -> None:
    if key in env_file.entries:
        idx, _ = env_file.entries[key]
        env_file.lines[idx] = f"{key}={value}"
    else:
        env_file.lines.append(f"{key}={value}")
    env_file.entries = parse_env(env_file.lines)


def reset_env_file(env_file: EnvFile, entries: Dict[str, str]) -> None:
    env_file.lines = [f"{key}={value}" for key, value in entries.items()]
    env_file.entries = parse_env(env_file.lines)


def comment_env_key(env_file: EnvFile, key: str, fallback_value: Optional[str] = None) -> None:
    active_re = re.compile(rf"^({re.escape(key)})=(.*)$")
    commented_re = re.compile(rf"^#\s*({re.escape(key)})=(.*)$")
    for idx, line in enumerate(env_file.lines):
        active_match = active_re.match(line)
        if active_match:
            env_file.lines[idx] = f"# {active_match.group(1)}={active_match.group(2)}"
            env_file.entries = parse_env(env_file.lines)
            return
        commented_match = commented_re.match(line)
        if commented_match:
            # Keep an existing commented example line as-is.
            return
    if fallback_value is not None:
        env_file.lines.append(f"# {key}={fallback_value}")
        env_file.entries = parse_env(env_file.lines)


def remove_env_key(env_file: EnvFile, key: str) -> None:
    active_re = re.compile(rf"^({re.escape(key)})=(.*)$")
    commented_re = re.compile(rf"^#\s*({re.escape(key)})=(.*)$")
    env_file.lines = [
        line for line in env_file.lines
        if not active_re.match(line) and not commented_re.match(line)
    ]
    env_file.entries = parse_env(env_file.lines)


def update_if_placeholder(env_file: EnvFile, key: str, value: str) -> None:
    current = env_file.entries.get(key, (None, None))[1]
    if is_placeholder(current):
        update_env_value(env_file, key, value)


def _normalize_path(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return str(Path(value).expanduser().resolve())
    except Exception:
        return value


def _local_storage_uri_to_path(value: Optional[object]) -> Optional[Path]:
    if value is None:
        return None
    text = str(value).strip().strip("'\"")
    if not text or text.startswith("{") or text.startswith("["):
        return None
    parsed = urlparse(text)
    if parsed.scheme and parsed.scheme != "file":
        return None
    if parsed.scheme == "file":
        path_text = unquote(parsed.path or "").strip()
        if not path_text:
            return None
        return Path(path_text).expanduser()
    if text.startswith("/") or text.startswith("~"):
        return Path(text).expanduser()
    return None


def _is_container_storage_path(path: Optional[Path]) -> bool:
    if path is None:
        return False
    return str(path) in {"/kdcube-storage", "/bundle-storage"}


def _as_str(value: object) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return None


def _runtime_storage_env_value(value: object, *, default_container_path: str) -> str:
    if not value:
        return default_container_path
    path = _local_storage_uri_to_path(value)
    if path is not None and _is_container_storage_path(path):
        return str(path)
    return str(value).strip().strip("'\"")


def _resolve_descriptor_path(
    value: Optional[str],
    *,
    repo_root: Optional[Path],
    descriptor_dir: Optional[Path],
) -> Optional[Path]:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    if repo_root is not None:
        repo_candidate = repo_root / candidate
        if repo_candidate.exists():
            return repo_candidate
    if descriptor_dir is not None:
        descriptor_candidate = descriptor_dir / candidate
        if descriptor_candidate.exists():
            return descriptor_candidate
    if repo_root is not None:
        return repo_root / candidate
    if descriptor_dir is not None:
        return descriptor_dir / candidate
    return candidate


def _extract_multiline_value(env: EnvFile, key: str) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    start_idx = None
    for idx, line in enumerate(env.lines):
        if line.startswith(f"{key}="):
            start_idx = idx
            break
    if start_idx is None:
        return None, None, None
    value = env.lines[start_idx].split("=", 1)[1]
    end_idx = start_idx
    if value.count("'") % 2 == 1:
        while end_idx + 1 < len(env.lines):
            end_idx += 1
            value += "\n" + env.lines[end_idx]
            if env.lines[end_idx].count("'") % 2 == 1:
                break
    return value, start_idx, end_idx


def _format_json_multiline(key: str, data: Dict[str, object]) -> List[str]:
    json_text = json.dumps(data, indent=2)
    lines = json_text.splitlines()
    lines[0] = f"{key}='" + lines[0]
    lines[-1] = lines[-1] + "'"
    return lines


def _extract_tenant_project(env: EnvFile) -> Tuple[Optional[str], Optional[str]]:
    raw, _, _ = _extract_multiline_value(env, "GATEWAY_CONFIG_JSON")
    if raw is None:
        return None, None
    stripped = raw.strip()
    if stripped.startswith("'") and stripped.endswith("'"):
        json_text = stripped[1:-1]
    else:
        json_text = stripped
    try:
        data = json.loads(json_text)
        tenant = data.get("tenant")
        project = data.get("project")
        if tenant in {"<TENANT_ID>", "TENANT_ID"}:
            tenant = None
        if project in {"<PROJECT_ID>", "PROJECT_ID"}:
            project = None
        return tenant, project
    except json.JSONDecodeError:
        tenant_match = re.search(r'"tenant"\s*:\s*"([^"]+)"', json_text)
        project_match = re.search(r'"project"\s*:\s*"([^"]+)"', json_text)
        tenant = tenant_match.group(1) if tenant_match else None
        project = project_match.group(1) if project_match else None
        if tenant in {"<TENANT_ID>", "TENANT_ID"}:
            tenant = None
        if project in {"<PROJECT_ID>", "PROJECT_ID"}:
            project = None
        return tenant, project


def patch_gateway_config_json(env: EnvFile, tenant: str, project: str) -> None:
    raw, start_idx, end_idx = _extract_multiline_value(env, "GATEWAY_CONFIG_JSON")
    if raw is None:
        return

    stripped = raw.strip()
    if stripped.startswith("'") and stripped.endswith("'"):
        json_text = stripped[1:-1]
    else:
        json_text = stripped

    try:
        data = json.loads(json_text)
    except json.JSONDecodeError:
        updated = re.sub(r'"tenant"\s*:\s*"[^"]*"', f'"tenant":"{tenant}"', json_text)
        updated = re.sub(r'"project"\s*:\s*"[^"]*"', f'"project":"{project}"', updated)
        if updated != json_text:
            replace_multiline_block(env, "GATEWAY_CONFIG_JSON", [f"GATEWAY_CONFIG_JSON='{updated}'"])
        return

    data["tenant"] = tenant
    data["project"] = project
    replace_multiline_block(env, "GATEWAY_CONFIG_JSON", _format_json_multiline("GATEWAY_CONFIG_JSON", data))


def patch_gateway_descriptor_file(config_dir: Path, tenant: str, project: str) -> None:
    """Substitute tenant/project into the staged gateway.yaml when they are placeholders."""
    path = config_dir / "gateway.yaml"
    if not path.exists():
        return
    data = load_release_descriptor(path)
    gateway = data.get("gateway") if isinstance(data, dict) else None
    if not isinstance(gateway, dict):
        return
    changed = False
    if is_placeholder(_as_str(gateway.get("tenant"))):
        gateway["tenant"] = tenant
        changed = True
    if is_placeholder(_as_str(gateway.get("project"))):
        gateway["project"] = project
        changed = True
    if changed:
        save_release_descriptor(path, data)


def _load_json_file(path: Path) -> Dict[str, object]:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def load_gateway_descriptor(path: Path) -> Dict[str, object]:
    try:
        text = path.read_text()
    except Exception as exc:
        raise SystemExit(f"Failed to read gateway descriptor: {path}\n{exc}") from exc
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
        raise SystemExit(f"Gateway descriptor must contain a JSON object at top level: {path}")
    except json.JSONDecodeError:
        pass
    try:
        data = yaml.safe_load(text)
        if isinstance(data, dict):
            return data
        raise SystemExit(f"Gateway descriptor must contain a YAML mapping at top level: {path}")
    except yaml.YAMLError as exc:
        raise SystemExit(f"Failed to parse gateway descriptor YAML: {path}\n{exc}") from exc


def load_release_descriptor(path: Path) -> Dict[str, object]:
    try:
        data = yaml.safe_load(path.read_text())
        if isinstance(data, dict):
            return data
        raise SystemExit(f"Descriptor must contain a YAML mapping at top level: {path}")
    except yaml.YAMLError as exc:
        raise SystemExit(f"Failed to parse YAML descriptor: {path}\n{exc}") from exc
    except Exception as exc:
        raise SystemExit(f"Failed to read descriptor: {path}\n{exc}") from exc


def save_release_descriptor(path: Path, data: Dict[str, object]) -> None:
    try:
        write_descriptor_text(path, yaml.safe_dump(data, sort_keys=False))
    except Exception:
        pass


def load_release_descriptor_soft(path: Optional[Path]) -> Dict[str, object]:
    if path is None or not path.exists():
        return {}
    try:
        return load_release_descriptor(path)
    except Exception:
        return {}


def descriptor_context_from_assembly(assembly: Dict[str, object] | None) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(assembly, dict):
        return None, None
    tenant = _get_nested(assembly, "context", "tenant")
    project = _get_nested(assembly, "context", "project")
    return (
        str(tenant).strip() if isinstance(tenant, str) and str(tenant).strip() else None,
        str(project).strip() if isinstance(project, str) and str(project).strip() else None,
    )


def descriptor_uses_host_managed_infra(assembly: Dict[str, object] | None) -> bool:
    if not isinstance(assembly, dict):
        return False

    def _is_external_host(value: object, internal_hosts: set[str]) -> bool:
        if value is None:
            return False
        host = str(value).strip().strip("'\"").lower()
        if not host or is_placeholder(host):
            return False
        return host not in internal_hosts

    postgres_external = _is_external_host(
        _get_nested(assembly, "infra", "postgres", "host"),
        {"postgres-db"},
    )
    redis_external = _is_external_host(
        _get_nested(assembly, "infra", "redis", "host"),
        {"redis"},
    )
    return postgres_external or redis_external


def _iter_bundle_specs(payload: Dict[str, object] | None) -> list[Dict[str, object]]:
    if not isinstance(payload, dict):
        return []
    raw_bundles = payload.get("bundles")
    if not isinstance(raw_bundles, dict):
        return []
    items = raw_bundles.get("items")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    specs: list[Dict[str, object]] = []
    for key, value in raw_bundles.items():
        if key in {"version", "default_bundle_id"}:
            continue
        if isinstance(value, dict):
            spec = dict(value)
            spec.setdefault("id", str(key))
            specs.append(spec)
    return specs


def _secret_leaf(node: object) -> object:
    """A secret record's value; anything else (a malformed record included) unchanged."""
    if secret_records.is_record(node):
        try:
            return secret_records.record_value(node)  # type: ignore[arg-type]
        except secret_records.SecretRecordError:
            return node
    return node


def _get_nested(dct: Dict[str, object], *keys: str) -> Optional[object]:
    """The value at ``keys``. A secret record (``_secret: v1``) is one leaf: the path ending at it gives its
    value, a path beneath it gives None. A malformed record is returned as it is, never read as text."""
    cur: object = dct
    for key in keys:
        if not isinstance(cur, dict) or secret_records.is_record(cur):
            return None
        cur = cur.get(key)
    if secret_records.is_record(cur):
        try:
            return secret_records.record_value(cur)  # type: ignore[arg-type]
        except secret_records.SecretRecordError:
            return cur
    return cur


def _set_nested(dct: Dict[str, object], keys: List[str], value: object) -> None:
    """Set ``keys`` to ``value``. A secret record there keeps its metadata and takes the new text value; a
    write beneath a record, or over a malformed one, is refused (``SecretRecordError``)."""
    cur: Dict[str, object] = dct
    for key in keys[:-1]:
        nxt = cur.get(key)
        if secret_records.is_record(nxt):
            raise secret_records.SecretRecordError(f"{secret_records.BENEATH_RECORD}: {'.'.join(keys)}")
        if not isinstance(nxt, dict):
            nxt = {}
            cur[key] = nxt
        cur = nxt
    current = cur.get(keys[-1])
    path = ".".join(keys)
    if secret_records.is_record(current) and isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            secret_records.record_value(current)  # a malformed record is refused, never overwritten blind
        except secret_records.SecretRecordError:
            raise secret_records.SecretRecordError(f"{secret_records.RECORD_INVALID}: {path}") from None
        current["value"] = str(value)  # type: ignore[index]
        current["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # type: ignore[index]
        return
    if secret_records.is_record(current):
        # A record holds one text value: a mapping, list or boolean cannot replace it.
        raise secret_records.SecretRecordError(f"secret_record_value_not_text: {path}")
    cur[keys[-1]] = value


def _delete_nested(dct: Dict[str, object], keys: List[str]) -> None:
    """Delete ``keys`` (a secret record whole); a delete beneath a record is refused."""
    cur: object = dct
    parents: List[Tuple[Dict[str, object], str]] = []
    for key in keys:
        if secret_records.is_record(cur):
            raise secret_records.SecretRecordError(f"{secret_records.BENEATH_RECORD}: {'.'.join(keys)}")
        if not isinstance(cur, dict) or key not in cur:
            return
        parents.append((cur, key))
        cur = cur.get(key)
    parent, last_key = parents[-1]
    parent.pop(last_key, None)
    # Clean up empty parent dicts.
    for parent, key in reversed(parents[:-1]):
        child = parent.get(key)
        if isinstance(child, dict) and not child:
            parent.pop(key, None)
        else:
            break


def _ensure_bundle_item(payload: Dict[str, object], bundle_id: str) -> Dict[str, object]:
    bundles = payload.get("bundles")
    if not isinstance(bundles, dict):
        bundles = {"items": []}
        payload["bundles"] = bundles
    items = bundles.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == bundle_id:
                return item
        item: Dict[str, object] = {"id": bundle_id, "config": {}}
        items.append(item)
        return item
    item = bundles.get(bundle_id)
    if isinstance(item, dict):
        item.setdefault("id", bundle_id)
        item.setdefault("config", {})
        return item
    item = {"id": bundle_id, "config": {}}
    bundles[bundle_id] = item
    return item


def _ensure_connection_hub_cognito_provider(
    bundles_data: Dict[str, object],
    *,
    region: str,
    user_pool_id: str,
    app_client_id: str,
    service_client_id: str,
    providers: object,
    id_token_header_name: str,
    auth_token_cookie_name: str,
    id_token_cookie_name: str,
    masqueraded_token_cookie_name: str,
    jwks_cache_ttl_seconds: object,
) -> None:
    connection_hub = _ensure_bundle_item(bundles_data, "connection-hub@1-0")
    config = connection_hub.get("config")
    if not isinstance(config, dict):
        config = {}
        connection_hub["config"] = config
    provider_type = "multi_cognito" if isinstance(providers, list) and len(providers) > 1 else "cognito"
    authenticator: Dict[str, object] = {
        "type": "cognito_id_token",
        "id_token_header_name": id_token_header_name,
        "region": region,
        "user_pool_id": user_pool_id,
        "app_client_id": app_client_id,
        "service_client_id": service_client_id,
        "jwks_cache_ttl_seconds": jwks_cache_ttl_seconds,
        "cookie": {
            "auth_token_cookie_name": auth_token_cookie_name,
            "id_token_cookie_name": id_token_cookie_name,
            "masqueraded_token_cookie_name": masqueraded_token_cookie_name,
        },
    }
    if providers:
        authenticator["trusted_providers"] = providers
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "label"],
        "KDCube platform authority",
    )
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "platform"],
        True,
    )
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "providers", "cognito"],
        {
            "type": provider_type,
            "enabled": True,
            "label": "KDCube Cognito platform session",
            "authenticator": authenticator,
        },
    )


def _ensure_connection_hub_simple_provider(
    bundles_data: Dict[str, object],
    *,
    id_token_header_name: str,
    auth_token_cookie_name: str,
    id_token_cookie_name: str,
    masqueraded_token_cookie_name: str,
) -> None:
    """Write the SimpleIDP platform authority provider into the Connection Hub descriptor.

    SimpleIDP is a platform-managed token authority: the verifier validates the
    browser's platform token directly, so the provider carries verifier
    configuration only and declares no grants or entrypoints.

    The user-store path is not part of the descriptor: the runtime pins it so
    every service reads the same file.
    """
    connection_hub = _ensure_bundle_item(bundles_data, "connection-hub@1-0")
    config = connection_hub.get("config")
    if not isinstance(config, dict):
        config = {}
        connection_hub["config"] = config
    authenticator: Dict[str, object] = {
        "id_token_header_name": id_token_header_name,
        "cookie": {
            "auth_token_cookie_name": auth_token_cookie_name,
            "id_token_cookie_name": id_token_cookie_name,
            "masqueraded_token_cookie_name": masqueraded_token_cookie_name,
        },
    }
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "label"],
        "KDCube platform authority",
    )
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "platform"],
        True,
    )
    _set_nested(
        config,
        ["authority_registry", "authorities", "kdcube.platform", "providers", _SIMPLE_PLATFORM_PROVIDER_ID],
        {
            "type": "simple_idp",
            "enabled": True,
            "label": "Local SimpleIDP platform identity",
            "authenticator": authenticator,
        },
    )


def _bundle_login_default_grants() -> Dict[str, object]:
    """Default and assignable platform grants for a bundle login provider."""
    return {
        "default": {"roles": ["kdcube:role:registered"], "permissions": []},
        "assignable": {
            "roles": ["kdcube:role:registered", "kdcube:role:super-admin"],
            "permissions": ["kdcube:*:chat:*;read;write", "kdcube:*:*:*"],
        },
    }


def _google_authenticator_spec(client_id: str) -> Dict[str, object]:
    """Authenticator spec that verifies Google OIDC ID tokens.

    Describes the `google.accounts/google_oidc` authenticator the bundle login
    uses and the verified Google claim that can bootstrap an administrator.
    """
    return {
        "authority_id": "google.accounts",
        "authority_label": "Google Accounts",
        "provider_id": "google_oidc",
        "provider_type": "google",
        "authenticator": {"client_id": str(client_id or "")},
        "bootstrap_id": "bootstrap_admin_by_google_email",
        "bootstrap_provider": "google",
        "bootstrap_email_claim": {"email_verified": True},
    }


def _ensure_connection_hub_bundle_login_provider(
    bundles_data: Dict[str, object],
    *,
    connection_hub_bundle_id: str,
    authority_id: str,
    provider_id: str,
    provider_label: str,
    host_bundle_id: str,
    ttl_seconds: int,
    auth_token_cookie_name: str,
    id_token_cookie_name: str,
    masqueraded_token_cookie_name: str,
    authenticator_spec: Dict[str, object],
    admin_bootstrap_email: str = "",
    login_operation: str = "platform_login",
    session_issue_operation: str = "auth_google_session",
    consent_operation: str = "delegated_consent",
) -> None:
    """Write the bundle login lane into the Connection Hub descriptor.

    Registers the platform authority (`platform: true`), its `bundle` provider
    (issuer, grants, and the host-bundle login/session/consent entrypoints), an
    optional admin bootstrap rule, and the referenced authenticator authority.
    """
    connection_hub = _ensure_bundle_item(bundles_data, connection_hub_bundle_id)
    config = connection_hub.get("config")
    if not isinstance(config, dict):
        config = {}
        connection_hub["config"] = config

    authority_path = ["authority_registry", "authorities", authority_id]
    _set_nested(config, authority_path + ["label"], "KDCube platform authority")
    _set_nested(config, authority_path + ["platform"], True)
    _set_nested(config, authority_path + ["grants", "subjects"], {})

    if admin_bootstrap_email:
        claims: Dict[str, object] = {"email": admin_bootstrap_email}
        extra = authenticator_spec.get("bootstrap_email_claim")
        if isinstance(extra, dict):
            claims.update(extra)
        _set_nested(
            config,
            authority_path + ["grants", "bootstrap_rules"],
            [
                {
                    "id": str(authenticator_spec.get("bootstrap_id") or "bootstrap_admin_by_email"),
                    "when": {"provider": str(authenticator_spec.get("bootstrap_provider") or ""), "claims": claims},
                    "roles": ["kdcube:role:super-admin"],
                    "permissions": ["kdcube:*:*:*"],
                }
            ],
        )

    _set_nested(
        config,
        authority_path + ["providers", provider_id],
        {
            "type": "bundle",
            "enabled": True,
            "label": provider_label,
            "input": {
                "authenticator_ref": {
                    "authority_id": str(authenticator_spec.get("authority_id") or ""),
                    "provider_id": str(authenticator_spec.get("provider_id") or ""),
                }
            },
            "issuer": {
                "type": "kdcube_session_token",
                "ttl_seconds": int(ttl_seconds),
                "cookie": {
                    "secure": True,
                    "same_site": "lax",
                    "auth_token_cookie_name": auth_token_cookie_name,
                    "id_token_cookie_name": id_token_cookie_name,
                    "masqueraded_token_cookie_name": masqueraded_token_cookie_name,
                },
            },
            "grants": _bundle_login_default_grants(),
            "entrypoints": {
                "login": {"bundle_id": host_bundle_id, "route": "public", "operation": login_operation},
                "session_issue": {"bundle_id": host_bundle_id, "route": "public", "operation": session_issue_operation},
                "consent": {"bundle_id": host_bundle_id, "route": "public", "operation": consent_operation},
            },
        },
    )

    authenticator_authority = str(authenticator_spec.get("authority_id") or "")
    authenticator_provider = str(authenticator_spec.get("provider_id") or "")
    authenticator_authority_path = ["authority_registry", "authorities", authenticator_authority]
    _set_nested(
        config,
        authenticator_authority_path + ["label"],
        str(authenticator_spec.get("authority_label") or ""),
    )
    _set_nested(config, authenticator_authority_path + ["platform"], False)
    _set_nested(
        config,
        authenticator_authority_path + ["providers", authenticator_provider],
        {
            "type": str(authenticator_spec.get("provider_type") or ""),
            "enabled": True,
            "authenticator": dict(authenticator_spec.get("authenticator") or {}),
        },
    )

    # The delegated-OAuth consent flow authenticates the approving user through the
    # platform login provider. Attach its reference when the delegated connection exists.
    delegated_oauth = _get_nested(config, "connections", "delegated_credentials", "oauth")
    if isinstance(delegated_oauth, dict):
        delegated_oauth["consent_ui"] = {
            "mode": "authority_provider",
            "authority_id": authority_id,
            "provider_id": provider_id,
            "entrypoint": "consent",
        }


# Provider key the cognito auth type writes under the platform authority.
_COGNITO_PLATFORM_PROVIDER_ID = "cognito"

# Provider key the simple auth type writes under the platform authority.
_SIMPLE_PLATFORM_PROVIDER_ID = "simple"

# Development credential seeded into every SimpleIDP store (DEFAULT_SIMPLE_IDP_USERS).
_SIMPLE_DEV_ADMIN_TOKEN = "test-admin-token-123"


def _simple_browser_token(assembly_data: Dict[str, object]) -> str:
    """Browser token declared under frontend.config.auth, or "" when unset.

    Only `simple` uses this block. The other auth types clear it, so a token set
    for `simple` does not survive a switch away and back.
    """
    value = _get_nested(assembly_data, "frontend", "config", "auth", "token")
    return value.strip() if isinstance(value, str) and value.strip() else ""



def _service_declared_idp_stores(services_block: object) -> Dict[str, str]:
    """Map service name -> SimpleIDP store path declared under platform.services."""
    declared: Dict[str, str] = {}
    if not isinstance(services_block, dict):
        return declared
    for service_name, service_cfg in services_block.items():
        if not isinstance(service_cfg, dict):
            continue
        idp_cfg = service_cfg.get("idp")
        if not isinstance(idp_cfg, dict):
            continue
        path = idp_cfg.get("idp_db_path")
        if isinstance(path, str) and path.strip():
            declared[str(service_name)] = path.strip()
    return declared


def _find_bundle_item(payload: Dict[str, object] | None, bundle_id: str) -> Optional[Dict[str, object]]:
    """Return the mutable bundle item for bundle_id, or None when it is absent."""
    if not isinstance(payload, dict):
        return None
    bundles = payload.get("bundles")
    if not isinstance(bundles, dict):
        return None
    items = bundles.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == bundle_id:
                return item
        return None
    item = bundles.get(bundle_id)
    return item if isinstance(item, dict) else None


def _platform_provider_exists(authorities: object, authority_id: object, provider_id: object) -> bool:
    """True when authorities[authority_id].providers[provider_id] resolves."""
    providers = _get_nested(authorities, str(authority_id), "providers") if isinstance(authorities, dict) else None
    return isinstance(providers, dict) and str(provider_id) in providers


def _collect_authenticator_refs(authorities: object) -> set:
    """Authority ids referenced by any provider's authenticator_ref across the registry."""
    refs: set = set()
    if not isinstance(authorities, dict):
        return refs
    for authority in authorities.values():
        providers = authority.get("providers") if isinstance(authority, dict) else None
        if not isinstance(providers, dict):
            continue
        for provider in providers.values():
            ref = _get_nested(provider, "input", "authenticator_ref", "authority_id") if isinstance(provider, dict) else None
            if ref:
                refs.add(str(ref))
    return refs


def _prune_dangling_platform_consent_ui(node: object, authorities: object) -> None:
    """Remove consent_ui blocks whose referenced authority/provider no longer exists."""
    if isinstance(node, dict):
        consent = node.get("consent_ui")
        if isinstance(consent, dict):
            authority_id = consent.get("authority_id")
            provider_id = consent.get("provider_id")
            if (
                authority_id is not None
                and provider_id is not None
                and not _platform_provider_exists(authorities, authority_id, provider_id)
            ):
                node.pop("consent_ui", None)
        for value in node.values():
            _prune_dangling_platform_consent_ui(value, authorities)
    elif isinstance(node, list):
        for item in node:
            _prune_dangling_platform_consent_ui(item, authorities)


def _prune_foreign_platform_login(
    bundles_data: Dict[str, object],
    *,
    connection_hub_bundle_id: str,
    authority_id: str,
    keep_provider_ids: set,
    keep_bootstrap_rules: bool,
) -> None:
    """Reconcile the platform authority to the target auth type's login artifacts.

    Keeps only the platform providers in keep_provider_ids (the provider the target auth
    type just wrote), garbage-collects authenticator authorities no longer referenced by any
    surviving provider, optionally removes the admin bootstrap rules, and drops consent_ui
    blocks left without a provider. Platform grants.subjects, the telegram authority, and
    delegated connectors are preserved.
    """
    item = _find_bundle_item(bundles_data, connection_hub_bundle_id)
    if not isinstance(item, dict):
        return
    config = item.get("config")
    if not isinstance(config, dict):
        return
    authorities = _get_nested(config, "authority_registry", "authorities")
    if not isinstance(authorities, dict):
        return
    platform = authorities.get(authority_id)
    if not isinstance(platform, dict):
        return

    providers = platform.get("providers")
    removed_authenticator_authorities: set = set()
    if isinstance(providers, dict):
        for provider_id in list(providers.keys()):
            if provider_id in keep_provider_ids:
                continue
            provider = providers.get(provider_id)
            ref = _get_nested(provider, "input", "authenticator_ref", "authority_id") if isinstance(provider, dict) else None
            if ref:
                removed_authenticator_authorities.add(str(ref))
            providers.pop(provider_id, None)

    surviving_refs = _collect_authenticator_refs(authorities)
    for orphan in removed_authenticator_authorities - surviving_refs - {authority_id}:
        authorities.pop(orphan, None)

    if not keep_bootstrap_rules:
        _delete_nested(platform, ["grants", "bootstrap_rules"])
        # Drop the empty grant scaffolding left by the bundle-login default,
        # while preserving any real per-subject grants.
        grants = platform.get("grants")
        if isinstance(grants, dict):
            subjects = grants.get("subjects")
            if isinstance(subjects, dict) and not subjects:
                grants.pop("subjects", None)
            if not grants:
                platform.pop("grants", None)

    _prune_dangling_platform_consent_ui(config, authorities)


SUPPORTED_BUNDLE_AUTH_PROVIDERS = ("google",)


def validate_bundle_auth_provider(console: Console, provider: str) -> str:
    """Return the normalized provider, or abort if it is not supported."""
    normalized = str(provider or "").strip().lower() or "google"
    if normalized not in SUPPORTED_BUNDLE_AUTH_PROVIDERS:
        supported = ", ".join(SUPPORTED_BUNDLE_AUTH_PROVIDERS)
        console.print(
            f"[yellow]WARNING: Application-hosted authentication provider '{provider}' "
            f"is not supported.\nCurrently supported provider: {supported}.[/yellow]"
        )
        raise SystemExit(1)
    return normalized


def _bundle_login_existing_values(
    bundles_data: Dict[str, object],
    connection_hub_bundle_id: str,
    authority_id: str,
) -> Tuple[str, str]:
    """Read the current authenticator client_id and bootstrap admin email."""
    config: Dict[str, object] = {}
    for spec in _iter_bundle_specs(bundles_data):
        if str(spec.get("id") or "").strip() == connection_hub_bundle_id:
            cfg = spec.get("config")
            config = cfg if isinstance(cfg, dict) else {}
            break
    authenticator = _google_authenticator_spec("")
    client_id = _as_str(
        _get_nested(
            config, "authority_registry", "authorities", str(authenticator["authority_id"]),
            "providers", str(authenticator["provider_id"]), "authenticator", "client_id",
        )
    ) or ""
    admin_email = ""
    rules = _get_nested(config, "authority_registry", "authorities", authority_id, "grants", "bootstrap_rules")
    if isinstance(rules, list):
        for rule in rules:
            email = _get_nested(rule, "when", "claims", "email") if isinstance(rule, dict) else None
            if email:
                admin_email = str(email)
                break
    return client_id, admin_email


def apply_bundle_auth(
    *,
    assembly_data: Dict[str, object],
    bundles_data: Dict[str, object],
    env_targets: list,
    client_id: str,
    provider: str = "google",
    bootstrap_admin_email: str = "",
    connection_hub_bundle_id: str = "connection-hub@1-0",
    authority_id: str = "kdcube.platform",
    provider_id: str = "workspace_google_session",
    host_bundle_id: str = "workspace@2026-03-31-13-36",
    provider_label: str = "Workspace Google platform session",
    ttl_seconds: int = 43200,
    auth_token_cookie_name: str = "__Secure-LATC",
    id_token_cookie_name: str = "__Secure-LITC",
    masqueraded_token_cookie_name: str = "__Secure-LMTC",
    id_token_header_name: str = "X-ID-Token",
) -> None:
    """Apply the server-side bundle auth topology to descriptors and env.

    Writes assembly.auth (Connection Hub provider selection), the Connection Hub
    authority registry, cookie/AUTH_PROVIDER env, and clears leftover cognito/proxy
    fields. Shared by `kdcube init` and `kdcube config apply`.
    """
    for env in env_targets:
        # Selection is driven by assembly.auth.connection_hub; AUTH_PROVIDER is cleared.
        update_env_value(env, "AUTH_PROVIDER", "")
        update_env_value(env, "AUTH_TOKEN_COOKIE_NAME", auth_token_cookie_name)
        update_env_value(env, "ID_TOKEN_COOKIE_NAME", id_token_cookie_name)
        update_env_value(env, "ID_TOKEN_HEADER_NAME", id_token_header_name)

    _set_nested(assembly_data, ["auth", "type"], "bundle")
    _delete_nested(assembly_data, ["auth", "idp"])
    _set_nested(
        assembly_data,
        ["auth", "connection_hub"],
        {
            "bundle_id": connection_hub_bundle_id,
            "authority_id": authority_id,
            "provider_id": provider_id,
            "entrypoint": "login",
        },
    )
    _set_nested(
        assembly_data,
        ["auth", "authenticators", "connection_hub"],
        {"enabled": True, "app_id": connection_hub_bundle_id, "operation": "request_authenticate"},
    )
    for legacy_path in (
        ["auth", "cognito"],
        ["auth", "providers"],
        ["auth", "jwks_cache_ttl_seconds"],
        ["auth", "proxy_login"],
        ["auth", "bundle"],
        ["auth", "id_token_header_name"],
        ["auth", "auth_token_cookie_name"],
        ["auth", "id_token_cookie_name"],
        ["auth", "masqueraded_token_cookie_name"],
        ["frontend", "config", "auth"],
    ):
        _delete_nested(assembly_data, legacy_path)

    _ensure_connection_hub_bundle_login_provider(
        bundles_data,
        connection_hub_bundle_id=connection_hub_bundle_id,
        authority_id=authority_id,
        provider_id=provider_id,
        provider_label=provider_label,
        host_bundle_id=host_bundle_id,
        ttl_seconds=ttl_seconds,
        auth_token_cookie_name=auth_token_cookie_name,
        id_token_cookie_name=id_token_cookie_name,
        masqueraded_token_cookie_name=masqueraded_token_cookie_name,
        authenticator_spec=_google_authenticator_spec(client_id),
        admin_bootstrap_email=bootstrap_admin_email,
    )

    _prune_foreign_platform_login(
        bundles_data,
        connection_hub_bundle_id=connection_hub_bundle_id,
        authority_id=authority_id,
        keep_provider_ids={provider_id},
        keep_bootstrap_rules=True,
    )


# Stable, non-secret Telegram companion id used in webhook URLs, widget
# auth-context headers, and Connection Hub identity/authority records.
TELEGRAM_INTEGRATION_ID = "telegram.kdcube_ref"
TELEGRAM_SECRET_STEM = "telegram_kdcube_ref"


def _origin_from_url(url: str) -> str:
    """Return the scheme://host[:port] origin of a URL, or empty when it has none."""
    from urllib.parse import urlsplit

    parts = urlsplit(str(url or "").strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _ensure_cors_allow_origin(assembly_data: Dict[str, object], url: str) -> bool:
    """Add the URL's origin to assembly cors.allow_origins when missing.

    An externally reachable origin (e.g. a tunnel used by a Telegram Mini App) must be
    allow-listed so its cross-origin WebSocket/HTTP requests are accepted. Returns True
    when the origin was added.
    """
    origin = _origin_from_url(url)
    if not origin:
        return False
    origins = _get_nested(assembly_data, "cors", "allow_origins")
    if not isinstance(origins, list):
        origins = []
        _set_nested(assembly_data, ["cors", "allow_origins"], origins)
    if "*" in origins or origin in origins:
        return False
    origins.append(origin)
    return True


def telegram_webhook_url(external_https_url: str, tenant: str, project: str, host_bundle_id: str) -> str:
    base = str(external_https_url or "").strip().rstrip("/")
    return (
        f"{base}/api/integrations/bundles/{tenant}/{project}/{host_bundle_id}"
        f"/public/telegram_webhook?integration_id={TELEGRAM_INTEGRATION_ID}"
    )


def telegram_mini_app_url(external_https_url: str, tenant: str, project: str, host_bundle_id: str) -> str:
    base = str(external_https_url or "").strip().rstrip("/")
    return (
        f"{base}/api/integrations/bundles/{tenant}/{project}/{host_bundle_id}"
        f"/public/widgets/telegram_miniapp"
    )


def _telegram_api_call(bot_token: str, method: str, params: Optional[Dict[str, str]] = None, timeout: int = 15) -> Dict[str, object]:
    """Call one Telegram Bot API method. Returns the parsed response or an {ok: false} error dict."""
    import urllib.request
    import urllib.error
    from urllib.parse import urlencode

    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = urlencode(params).encode() if params else None
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode())
        except Exception:
            return {"ok": False, "description": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


def telegram_get_me(bot_token: str) -> Dict[str, object]:
    return _telegram_api_call(bot_token, "getMe")


def telegram_set_webhook(bot_token: str, url: str, secret_token: str) -> Dict[str, object]:
    return _telegram_api_call(bot_token, "setWebhook", {"url": url, "secret_token": secret_token})


def telegram_get_webhook_info(bot_token: str) -> Dict[str, object]:
    return _telegram_api_call(bot_token, "getWebhookInfo")


# Commands shown in the Telegram client's command menu. These mirror the
# continuation commands the bot processes in `telegram_command_kind_and_text`
# (apps/chat/sdk/integrations/telegram/chat_submit.py). Aliases (/s, /f) are
# still parsed but omitted here to keep the menu compact.
_TELEGRAM_BOT_COMMANDS = [
    {"command": "stop", "description": "Stop the current turn"},
    {"command": "steer", "description": "Steer the current turn (optionally add new focus)"},
    {"command": "followup", "description": "Add to the current turn"},
]


def telegram_set_my_commands(bot_token: str, commands: List[Dict[str, str]]) -> Dict[str, object]:
    return _telegram_api_call(bot_token, "setMyCommands", {"commands": json.dumps(commands)})


def _upsert_telegram_identity_authenticator(ch_config: Dict[str, object]) -> None:
    identity = ch_config.setdefault("identity", {})
    if not isinstance(identity, dict):
        identity = {}
        ch_config["identity"] = identity
    identity["enabled"] = True
    # Edge projection resolves platform roles/economics from the linked platform
    # user. Set the resolver defaults without clobbering an existing configuration.
    identity.setdefault("authenticator_selector_cache", {"enabled": True, "ttl_seconds": 30})
    identity.setdefault("role_resolver", {"mode": "platform"})
    identity.setdefault("role_bindings", {})
    authenticators = identity.setdefault("authenticators", [])
    if not isinstance(authenticators, list):
        authenticators = []
        identity["authenticators"] = authenticators
    entry = {
        "id": TELEGRAM_INTEGRATION_ID,
        "provider": "telegram",
        "where": "built-in",
        "enabled": True,
        "role_providing": False,
        "secret_ref": f"identity.authenticators.{TELEGRAM_SECRET_STEM}.bot_token",
        "definition": {"label": "KDCube Telegram bot", "web_app_auth_max_age_seconds": 86400},
    }
    for index, existing in enumerate(authenticators):
        if isinstance(existing, dict) and str(existing.get("id") or "") == TELEGRAM_INTEGRATION_ID:
            authenticators[index] = entry
            return
    authenticators.append(entry)


def apply_telegram_companion(
    *,
    bundles_data: Dict[str, object],
    bundles_secrets_data: Dict[str, object],
    tenant: str,
    project: str,
    bot_token: str,
    external_https_url: str,
    webhook_secret: str,
    bot_name: str = "",
    bot_username: str = "",
    host_bundle_id: str = "workspace@2026-03-31-13-36",
    connection_hub_bundle_id: str = "connection-hub@1-0",
    web_app_auth_max_age_seconds: int = 86400,
    link_challenge_ttl_seconds: int = 600,
) -> None:
    """Configure the Telegram companion channel on a server-side login runtime.

    Adds the Telegram webhook integration and Mini App on the login host bundle,
    the Connection Hub identity authenticator, authority, and link flow, and writes
    the bot token and webhook secret into the bundle secrets.
    """
    webhook_url = telegram_webhook_url(external_https_url, tenant, project, host_bundle_id)

    host = _ensure_bundle_item(bundles_data, host_bundle_id)
    host_config = host.get("config")
    if not isinstance(host_config, dict):
        host_config = {}
        host["config"] = host_config
    _set_nested(
        host_config,
        ["integrations", TELEGRAM_INTEGRATION_ID],
        {
            "provider": "telegram",
            "where": "built-in",
            "enabled": True,
            "secret_refs": {
                "bot_token": f"integrations.{TELEGRAM_SECRET_STEM}.definition.bot_token",
                "webhook_secret": f"integrations.{TELEGRAM_SECRET_STEM}.definition.webhook_secret",
            },
            "definition": {
                "bot_name": bot_name,
                "bot_username": bot_username,
                "webhook": {"url": webhook_url, "send_responses": True, "stream_activity": True},
                "web_app_auth_max_age_seconds": web_app_auth_max_age_seconds,
            },
        },
    )
    _set_nested(host_config, ["ui", "widgets", "telegram_miniapp", "enabled"], True)

    connection_hub = _ensure_bundle_item(bundles_data, connection_hub_bundle_id)
    ch_config = connection_hub.get("config")
    if not isinstance(ch_config, dict):
        ch_config = {}
        connection_hub["config"] = ch_config
    _upsert_telegram_identity_authenticator(ch_config)
    _set_nested(
        ch_config,
        ["identity", "link_flows", "telegram"],
        {"enabled": True, "challenge_ttl_seconds": link_challenge_ttl_seconds, "platform_claim_url": ""},
    )
    _set_nested(
        ch_config,
        ["authority_registry", "authorities", TELEGRAM_INTEGRATION_ID],
        {
            "label": "KDCube Telegram identity",
            "platform": False,
            "providers": {
                "telegram_bot_init_data": {
                    "type": "telegram_init_data",
                    "enabled": True,
                    "authenticator": {"secret_ref": f"identity.authenticators.{TELEGRAM_SECRET_STEM}.bot_token"},
                }
            },
        },
    )

    _upsert_bundle_secret(
        bundles_secrets_data,
        bundle_id=connection_hub_bundle_id,
        secret_path=["identity", "authenticators", TELEGRAM_SECRET_STEM, "bot_token"],
        value=bot_token,
    )
    _upsert_bundle_secret(
        bundles_secrets_data,
        bundle_id=host_bundle_id,
        secret_path=["integrations", TELEGRAM_SECRET_STEM, "definition", "bot_token"],
        value=bot_token,
    )
    _upsert_bundle_secret(
        bundles_secrets_data,
        bundle_id=host_bundle_id,
        secret_path=["integrations", TELEGRAM_SECRET_STEM, "definition", "webhook_secret"],
        value=webhook_secret,
    )


def configure_telegram_companion(
    console: Console,
    *,
    bundles_data: Dict[str, object],
    bundles_secrets_data: Dict[str, object],
    tenant: str,
    project: str,
    bot_token: str,
    external_https_url: str,
    host_bundle_id: str = "workspace@2026-03-31-13-36",
    connection_hub_bundle_id: str = "connection-hub@1-0",
) -> bool:
    """Validate the bot, stage the Telegram companion descriptors, and register the webhook.

    Calls getMe to validate the token and read the bot name, generates the webhook
    secret, writes the companion descriptors and secrets, then setWebhook and
    getWebhookInfo to register and verify. Returns True on success.
    """
    bot_token = str(bot_token or "").strip()
    external_https_url = str(external_https_url or "").strip()
    if not bot_token or not external_https_url:
        console.print("[yellow]Telegram companion: bot token and external HTTPS URL are required; skipping.[/yellow]")
        return False

    me = telegram_get_me(bot_token)
    if not me.get("ok"):
        console.print(f"[red]Telegram companion: getMe failed: {me.get('description') or me}[/red]")
        return False
    result = me.get("result") if isinstance(me.get("result"), dict) else {}
    bot_username = str(result.get("username") or "")
    bot_name = str(result.get("first_name") or bot_username)
    console.print(f"[dim]Telegram companion: bot @{bot_username} verified.[/dim]")

    webhook_secret = secrets.token_urlsafe(32)
    apply_telegram_companion(
        bundles_data=bundles_data,
        bundles_secrets_data=bundles_secrets_data,
        tenant=tenant,
        project=project,
        bot_token=bot_token,
        external_https_url=external_https_url,
        webhook_secret=webhook_secret,
        bot_name=bot_name,
        bot_username=bot_username,
        host_bundle_id=host_bundle_id,
        connection_hub_bundle_id=connection_hub_bundle_id,
    )

    webhook_url = telegram_webhook_url(external_https_url, tenant, project, host_bundle_id)
    set_result = telegram_set_webhook(bot_token, webhook_url, webhook_secret)
    if not set_result.get("ok"):
        console.print(f"[red]Telegram companion: setWebhook failed: {set_result.get('description') or set_result}[/red]")
        return False
    info = telegram_get_webhook_info(bot_token)
    info_url = str((info.get("result") or {}).get("url") or "") if isinstance(info.get("result"), dict) else ""
    if info_url != webhook_url:
        console.print(
            f"[yellow]Telegram companion: webhook registered but getWebhookInfo url mismatch "
            f"(expected {webhook_url}, got {info_url or '<empty>'}).[/yellow]"
        )
    else:
        console.print("[green]Telegram companion: webhook registered and verified.[/green]")
    commands_result = telegram_set_my_commands(bot_token, _TELEGRAM_BOT_COMMANDS)
    if commands_result.get("ok"):
        console.print(
            "[dim]Telegram companion: bot commands registered ("
            + ", ".join(f"/{cmd['command']}" for cmd in _TELEGRAM_BOT_COMMANDS)
            + ").[/dim]"
        )
    else:
        console.print(
            f"[yellow]Telegram companion: setMyCommands failed: "
            f"{commands_result.get('description') or commands_result}[/yellow]"
        )
    console.print(
        "[dim]Telegram Mini App URL (set as BotFather Main Mini App + menu button):[/dim] "
        + telegram_mini_app_url(external_https_url, tenant, project, host_bundle_id)
    )
    return True


def _connection_hub_provider_config(
    assembly_data: Dict[str, object],
    bundles_data: Dict[str, object],
) -> Dict[str, object]:
    ref = _get_nested(assembly_data, "auth", "connection_hub")
    if not isinstance(ref, dict):
        ref = _get_nested(assembly_data, "auth", "connectionHub")
    if not isinstance(ref, dict):
        ref = {}
    bundle_id = str(ref.get("bundle_id") or ref.get("bundleId") or "connection-hub@1-0").strip()
    authority_id = str(ref.get("authority_id") or ref.get("authorityId") or "kdcube.platform").strip()
    provider_id = str(ref.get("provider_id") or ref.get("providerId") or "cognito").strip()

    for spec in _iter_bundle_specs(bundles_data):
        if str(spec.get("id") or "").strip() != bundle_id:
            continue
        config = spec.get("config")
        if not isinstance(config, dict):
            return {}
        provider = _get_nested(
            config,
            "authority_registry",
            "authorities",
            authority_id,
            "providers",
            provider_id,
        )
        return dict(provider) if isinstance(provider, dict) else {}
    return {}


def _upsert_bundle_secret(
    bundles_secrets_data: Dict[str, object],
    *,
    bundle_id: str,
    secret_path: List[str],
    value: object,
) -> None:
    bundles_block = bundles_secrets_data.setdefault("bundles", {})
    if not isinstance(bundles_block, dict):
        bundles_block = {}
        bundles_secrets_data["bundles"] = bundles_block
    items = bundles_block.setdefault("items", [])
    if not isinstance(items, list):
        items = []
        bundles_block["items"] = items

    bundle_item: Optional[Dict[str, object]] = None
    for raw in items:
        if isinstance(raw, dict) and str(raw.get("id") or "") == bundle_id:
            bundle_item = raw
            break
    if bundle_item is None:
        bundle_item = {"id": bundle_id, "secrets": {}}
        items.append(bundle_item)

    secrets_block = bundle_item.setdefault("secrets", {})
    if not isinstance(secrets_block, dict):
        secrets_block = {}
        bundle_item["secrets"] = secrets_block
    _set_nested(secrets_block, secret_path, value)


def apply_runtime_secrets_to_file_descriptors(
    *,
    config_dir: Path,
    runtime_secrets: Dict[str, str],
) -> None:
    if not runtime_secrets:
        return

    secrets_path = config_dir / "secrets.yaml"
    bundles_secrets_path = config_dir / "bundles.secrets.yaml"

    secrets_data = load_release_descriptor(secrets_path) if secrets_path.exists() else {}
    bundles_secrets_data = (
        load_release_descriptor(bundles_secrets_path)
        if bundles_secrets_path.exists()
        else {"bundles": {"items": []}}
    )
    global_root = canonical_global_secret_root(secrets_data)

    for key, value in runtime_secrets.items():
        parts = [part for part in str(key or "").split(".") if part]
        if not parts:
            continue
        if key.endswith(".__keys"):
            if not (
                key in {"platform.__keys", "bundles.__keys", "users.__keys"}
                or key.startswith("bundles.")
                or key.startswith("users.")
            ):
                raise ValueError("Runtime secret inventory key is not canonical")
            continue
        target = ManagementSecretTarget.from_provider_key(key)
        if target.scope == "bundle":
            _upsert_bundle_secret(
                bundles_secrets_data,
                bundle_id=target.bundle_id,
                secret_path=target.key.split("."),
                value=value,
            )
            continue
        _set_nested(global_root, target.provider_key.split("."), value)

    save_release_descriptor(secrets_path, secrets_data)
    save_release_descriptor(bundles_secrets_path, bundles_secrets_data)


def ensure_generated_runtime_secrets(config_dir: Path) -> Dict[str, str]:
    """Backfill generated platform secrets in an initialized descriptor set.

    Existing runtimes can predate generated secrets introduced by newer platform
    versions. `kdcube refresh` intentionally reuses staged descriptors, so it
    must repair this small class of generated local secrets before restart.
    """
    from kdcube_cli.hub_signers import prepare_hub_signing_refs

    prepare_hub_signing_refs(config_dir)
    secrets_path = config_dir / "secrets.yaml"
    secrets_data = load_release_descriptor(secrets_path) if secrets_path.exists() else {}
    global_root = canonical_global_secret_root(secrets_data)
    generated: Dict[str, str] = {}

    federated_token_secret = _get_nested(
        global_root,
        "platform",
        "services",
        "federated_token",
        "secret",
    )
    if not isinstance(federated_token_secret, str) or is_placeholder(federated_token_secret):
        federated_token_secret = secrets.token_urlsafe(32)
        _set_nested(
            global_root,
            ["platform", "services", "federated_token", "secret"],
            federated_token_secret,
        )
        generated["platform.services.federated_token.secret"] = federated_token_secret

    session_token_secret = _get_nested(
        global_root,
        "platform",
        "services",
        "session_token",
        "secret",
    )
    if not isinstance(session_token_secret, str) or is_placeholder(session_token_secret):
        session_token_secret = secrets.token_urlsafe(32)
        _set_nested(
            global_root,
            ["platform", "services", "session_token", "secret"],
            session_token_secret,
        )
        generated["platform.services.session_token.secret"] = session_token_secret

    if generated:
        save_release_descriptor(secrets_path, secrets_data)

    bundles_secrets_path = config_dir / "bundles.secrets.yaml"
    if bundles_secrets_path.exists():
        bundles_secrets_data = load_release_descriptor(bundles_secrets_path)
        changed_bundles_secrets = False
        for item in _iter_bundle_specs(bundles_secrets_data):
            secrets_block = item.get("secrets")
            if not isinstance(secrets_block, dict):
                continue
            bundle_id = str(item.get("id") or "")
            for secret_path in (
                ["connections", "oauth_state_secret"],
                ["connections", "delegated_to_kdcube", "oauth_state_secret"],
            ):
                current = _get_nested(secrets_block, *secret_path)
                if isinstance(current, str) and is_placeholder(current):
                    value = secrets.token_hex(32)
                    _set_nested(secrets_block, secret_path, value)
                    changed_bundles_secrets = True
                    generated[f"bundles.{bundle_id}.secrets.{'.'.join(secret_path)}"] = value
        if changed_bundles_secrets:
            save_release_descriptor(bundles_secrets_path, bundles_secrets_data)

    return generated


def _has_nested(dct: Dict[str, object], *keys: str) -> bool:
    """True when ``keys`` names a node; nothing lies beneath a secret record."""
    cur: object = dct
    for key in keys:
        if not isinstance(cur, dict) or secret_records.is_record(cur) or key not in cur:
            return False
        cur = cur.get(key)
    return True


def is_git_repo(path: Path) -> bool:
    """Return True when path is exactly a Git working tree root.

    Git worktrees and submodules store .git as a pointer file, not a directory,
    so filesystem checks on .git reject valid local checkouts. Ask Git for the
    top-level worktree and require it to match the requested path so callers do
    not accidentally accept arbitrary subdirectories inside a repo.
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    top = (proc.stdout or "").strip()
    if not top:
        return False
    return Path(top).expanduser().resolve() == resolved


def normalize_git_repo_source(repo: str) -> str:
    cleaned = (repo or "").strip()
    if not cleaned:
        return cleaned

    repo_path = Path(cleaned).expanduser()
    if repo_path.exists():
        return cleaned

    if cleaned.startswith(("git@", "ssh://", "http://", "https://")):
        return cleaned

    if re.match(r"^[^/\s]+/[^/\s]+(?:\.git)?$", cleaned):
        return f"https://github.com/{cleaned}" if cleaned.endswith(".git") else f"https://github.com/{cleaned}.git"

    # Backward compatibility for older descriptors that used a single repo name
    # such as "kdcube-ai-app" for the default KDCube platform source.
    if re.match(r"^[A-Za-z0-9_.-]+$", cleaned):
        return f"https://github.com/kdcube/{cleaned}.git"

    return cleaned


def git_clone_or_update(console: Console, repo: str, ref: Optional[str], dest: Path) -> Path:
    normalized_repo = normalize_git_repo_source(repo)
    repo_path = Path(normalized_repo).expanduser()
    if repo_path.exists():
        console.print(f"[dim]Using local frontend repo:[/dim] {repo_path}")
        return repo_path.resolve()

    dest.mkdir(parents=True, exist_ok=True)
    if is_git_repo(dest):
        try:
            subprocess.run(["git", "fetch", "--all", "--tags"], cwd=dest, check=True)
        except Exception:
            pass
    else:
        subprocess.run(["git", "clone", normalized_repo, str(dest)], check=True)
    if ref:
        try:
            subprocess.run(["git", "checkout", ref], cwd=dest, check=True)
        except Exception:
            try:
                subprocess.run(["git", "checkout", f"origin/{ref}"], cwd=dest, check=True)
            except Exception:
                console.print(f"[yellow]Warning: failed to checkout ref {ref} in {dest}[/yellow]")
    return dest.resolve()


def normalize_routes_prefix(value: Optional[str]) -> str:
    prefix = (value or "").strip()
    if not prefix:
        return "/platform"
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    if prefix != "/" and prefix.endswith("/"):
        prefix = prefix.rstrip("/")
    return prefix


def ui_entry_path(routes_prefix: Optional[str]) -> str:
    prefix = normalize_routes_prefix(routes_prefix)
    return f"{prefix}/chat" if prefix != "/" else "/chat"


def build_ui_url(proxy_http_port: Optional[str], routes_prefix: Optional[str]) -> str:
    entry_path = ui_entry_path(routes_prefix)
    port = (proxy_http_port or "80").strip()
    if port == "80":
        return f"http://localhost{entry_path}"
    return f"http://localhost:{port}{entry_path}"


def resolve_frontend_routes_prefix(config_path: Optional[str]) -> Optional[str]:
    if not config_path:
        return None
    path = Path(config_path).expanduser()
    if not path.exists():
        return None
    try:
        data = _load_json_file(path)
    except Exception:
        return None
    return normalize_routes_prefix(data.get("routesPrefix"))


def normalize_domain_host(value: Optional[str], *, keep_port: bool = False) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        from urllib.parse import urlparse

        parsed = urlparse(raw)
        host = parsed.netloc or parsed.path
    else:
        host = raw
    host = host.split("/")[0].strip()
    if not keep_port and host.startswith("[") and "]" in host:
        closing = host.find("]")
        return host[: closing + 1]
    if not keep_port and ":" in host:
        return host.split(":", 1)[0]
    return host


_FRAME_EMBEDDING_BLOCK_RE = re.compile(
    r"(?P<indent>[ \t]*)# KDCUBE_FRAME_EMBEDDING:(?P<kind>SHELL|FRAMEABLE)\n"
    r"(?P<body>.*?)\n"
    r"(?P=indent)# /KDCUBE_FRAME_EMBEDDING:(?P=kind)",
    re.DOTALL,
)

_FORWARDED_PROTO_SOURCE_RE = re.compile(
    r"(?P<indent>[ \t]*)# KDCUBE_FORWARDED_PROTO_SOURCE: [^\n]+\n"
    r"(?P=indent)map \$[A-Za-z0-9_]+ \$forwarded_proto_last \{\n"
    r"(?P<default_indent>[ \t]*)default[ \t]+\$[A-Za-z0-9_]+;",
)


def _forwarded_proto_source(assembly: Optional[Dict[str, object]]) -> tuple[str, str]:
    proxy = assembly.get("proxy") if isinstance(assembly, dict) else {}
    raw = proxy.get("forwarded_proto") if isinstance(proxy, dict) else {}
    cfg = raw if isinstance(raw, dict) else {}
    source = str(cfg.get("source") or "request").strip().lower().replace("-", "_")
    if source == "trusted_x_forwarded_proto":
        return source, "$http_x_forwarded_proto"
    return "request", "$scheme"


def render_nginx_forwarded_proto_config(
    text: str,
    assembly: Optional[Dict[str, object]],
) -> str:
    """Select the descriptor-declared source for downstream request scheme."""
    source_name, nginx_variable = _forwarded_proto_source(assembly)

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        default_indent = match.group("default_indent")
        return (
            f"{indent}# KDCUBE_FORWARDED_PROTO_SOURCE: {source_name}\n"
            f"{indent}map {nginx_variable} $forwarded_proto_last {{\n"
            f"{default_indent}default {nginx_variable};"
        )

    return _FORWARDED_PROTO_SOURCE_RE.sub(_replace, text)


def _normalize_frame_origin(value: object) -> str:
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw == "'self'":
        return raw
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _frame_embedding_policy(assembly: Optional[Dict[str, object]]) -> dict[str, object]:
    proxy = assembly.get("proxy") if isinstance(assembly, dict) else {}
    raw = proxy.get("frame_embedding") if isinstance(proxy, dict) else {}
    cfg = raw if isinstance(raw, dict) else {}

    raw_origins = cfg.get("allowed_origins", cfg.get("allow_origins", []))
    if isinstance(raw_origins, str):
        origin_values = [part.strip() for part in raw_origins.split(",")]
    elif isinstance(raw_origins, list):
        origin_values = raw_origins
    else:
        origin_values = []
    origins: list[str] = []
    seen: set[str] = set()
    for item in origin_values:
        origin = _normalize_frame_origin(item)
        if origin and origin != "'self'" and origin not in seen:
            origins.append(origin)
            seen.add(origin)

    mode = str(cfg.get("mode") or "").strip().lower().replace("-", "_")
    enabled = cfg.get("enabled")
    if not mode:
        enabled_bool = parse_bool(str(enabled)) if enabled is not None else False
        if enabled_bool:
            mode = "allowlist" if origins else "same_origin"
        else:
            mode = "standalone"
    if mode in {"deny", "disabled", "off", "none"}:
        mode = "standalone"
    if mode in {"sameorigin", "same_origin_only", "self"}:
        mode = "same_origin"
    if mode in {"external", "external_allowlist", "cross_origin"}:
        mode = "allowlist"
    if mode not in {"standalone", "same_origin", "allowlist"}:
        mode = "standalone"
    if mode == "allowlist" and not origins:
        mode = "same_origin"

    return {"mode": mode, "allowed_origins": origins}


def _frame_embedding_headers(policy: dict[str, object], kind: str) -> list[str]:
    mode = str(policy.get("mode") or "standalone")
    origins = [str(origin) for origin in policy.get("allowed_origins", []) if str(origin).strip()]
    if mode == "allowlist":
        ancestors = " ".join(["'self'", *origins])
        return [
            'more_clear_headers "X-Frame-Options";',
            f'more_set_headers "Content-Security-Policy: frame-ancestors {ancestors}";',
        ]
    if mode == "same_origin":
        return [
            'more_clear_headers "X-Frame-Options";',
            'more_set_headers "X-Frame-Options: SAMEORIGIN";',
        ]
    if kind == "FRAMEABLE":
        return [
            'more_clear_headers "X-Frame-Options";',
            'more_set_headers "X-Frame-Options: SAMEORIGIN";',
        ]
    return [
        'more_clear_headers "X-Frame-Options";',
        'more_set_headers "X-Frame-Options: DENY";',
    ]


def render_nginx_frame_embedding_config(text: str, assembly: Optional[Dict[str, object]]) -> str:
    policy = _frame_embedding_policy(assembly)

    def _replace(match: re.Match[str]) -> str:
        indent = match.group("indent")
        kind = match.group("kind")
        lines = _frame_embedding_headers(policy, kind)
        body = "\n".join(f"{indent}{line}" for line in lines)
        return (
            f"{indent}# KDCUBE_FRAME_EMBEDDING:{kind}\n"
            f"{body}\n"
            f"{indent}# /KDCUBE_FRAME_EMBEDDING:{kind}"
        )

    return _FRAME_EMBEDDING_BLOCK_RE.sub(_replace, text)


def apply_nginx_frame_embedding_config(path: Path, assembly: Optional[Dict[str, object]]) -> None:
    if not path.exists():
        return
    try:
        current = path.read_text()
    except Exception:
        return
    updated = render_nginx_frame_embedding_config(current, assembly)
    if updated != current:
        path.write_text(updated)


def sync_nginx_proxy_config(
    target_path: Path,
    ai_app_root: Path,
    template_rel: str,
    *,
    assembly: Optional[Dict[str, object]] = None,
) -> None:
    repo_root = ai_app_root.parent.parent
    src = repo_root / template_rel
    if not src.exists():
        return
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target_path)
        current = target_path.read_text()
        target_path.write_text(render_nginx_forwarded_proto_config(current, assembly))
        apply_nginx_frame_embedding_config(target_path, assembly)
    except Exception:
        return


def update_nginx_routes_prefix(path: Path, routes_prefix: str) -> None:
    routes_prefix = normalize_routes_prefix(routes_prefix)
    if not path.exists():
        return
    try:
        current = path.read_text()
    except Exception:
        return
    route_prefix_token = "${ROUTE_PREFIX}"
    if route_prefix_token in current:
        updated = current.replace(route_prefix_token, routes_prefix)
    else:
        # Compatibility for custom proxy templates created before the
        # descriptor-rendered route marker was introduced.
        updated = current.replace("/chatbot", routes_prefix)

    if route_prefix_token not in current and routes_prefix != "/":
        exact_location = f"location = {routes_prefix} {{"
        if exact_location not in updated:
            root_redirect_re = re.compile(
                r"(^[ \t]*location = / \{\s*(?:\n[ \t]*)?return 301 (?P<target>[^;]+);\s*(?:\n[ \t]*)?\})",
                re.MULTILINE,
            )

            def _insert_prefix_redirect(match: re.Match[str]) -> str:
                target = match.group("target")
                redirect_block = (
                    f"{match.group(1)}\n\n"
                    f"        location = {routes_prefix} {{\n"
                    f"            return 301 {target};\n"
                    f"        }}"
                )
                return redirect_block

            updated = root_redirect_re.sub(_insert_prefix_redirect, updated, count=1)
    if updated != current:
        path.write_text(updated)


_NGINX_ORIGIN_HEADER_RE = re.compile(
    r"^(?P<pre>\s*proxy_set_header\s+(?:Host|X-Forwarded-Host)\s+)\$host;",
)


def ensure_nginx_origin_forwarding(path: Path) -> None:
    """Forward the browser's Host header (including port) to the backends.

    Rewrites active ``proxy_set_header Host`` / ``X-Forwarded-Host`` directives
    to use ``$http_host`` so the backend sees the request authority and port
    the browser used (localhost:PORT, an ngrok host, HTTPS). Commented lines are
    left as-is. Intended for the base HTTP proxy config; SSL configs keep
    ``$host`` because they pin ``server_name`` and use it in redirects.
    """
    if not path.exists():
        return
    try:
        lines = path.read_text().split("\n")
    except Exception:
        return
    changed = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        match = _NGINX_ORIGIN_HEADER_RE.match(line)
        if match:
            lines[i] = match.group("pre") + "$http_host;"
            changed = True
    if changed:
        path.write_text("\n".join(lines))


def update_nginx_ssl_domain(path: Path, domain: str) -> None:
    domain = normalize_domain_host(domain)
    if not domain or not path.exists():
        return
    try:
        current = path.read_text()
    except Exception:
        return
    updated = current.replace("YOUR_DOMAIN_NAME", domain)
    if updated != current:
        path.write_text(updated)


def _write_frontend_config_file(path: Path, **kwargs):
    from kdcube_cli.frontend_config import write_frontend_config_file
    return write_frontend_config_file(path, **kwargs)


def _dev_ui_frontend_config_dir(ctx: "PathsContext") -> Path:
    """Folder of the dev UI's own (gitignored) frontend configuration copies."""
    return ctx.ai_app_root / "ui/chat-web-app/public/private"


def write_frontend_config(
    path: Path,
    tenant: str,
    project: str,
    token: str = "test-admin-token-123",
    *,
    template_path: Optional[Path] = None,
    cognito_region: Optional[str] = None,
    cognito_user_pool_id: Optional[str] = None,
    cognito_app_client_id: Optional[str] = None,
    routes_prefix: Optional[str] = None,
    company_name: Optional[str] = None,
    turnstile_development_token: Optional[str] = None,
    auth_token_cookie_name: Optional[str] = None,
    id_token_cookie_name: Optional[str] = None,
    assembly: Optional[Dict[str, object]] = None,
) -> None:
    _write_frontend_config_file(
        path,
        tenant=tenant,
        project=project,
        token=token,
        template_path=template_path,
        cognito_region=cognito_region,
        cognito_user_pool_id=cognito_user_pool_id,
        cognito_app_client_id=cognito_app_client_id,
        routes_prefix=routes_prefix,
        company_name=company_name,
        turnstile_development_token=turnstile_development_token,
        auth_token_cookie_name=auth_token_cookie_name,
        id_token_cookie_name=id_token_cookie_name,
        assembly=assembly,
    )


def replace_multiline_block(env_file: EnvFile, key: str, new_lines: List[str]) -> None:
    start_idx = None
    for idx, line in enumerate(env_file.lines):
        if line.startswith(f"{key}="):
            start_idx = idx
            break
    if start_idx is None:
        if env_file.lines and env_file.lines[-1].strip():
            env_file.lines.append("")
        env_file.lines.extend(new_lines)
        env_file.entries = parse_env(env_file.lines)
        return

    end_idx = start_idx
    quote_open = env_file.lines[start_idx].count("'") % 2 == 1
    while quote_open and end_idx + 1 < len(env_file.lines):
        end_idx += 1
        if env_file.lines[end_idx].count("'") % 2 == 1:
            quote_open = False
    env_file.lines[start_idx : end_idx + 1] = new_lines
    env_file.entries = parse_env(env_file.lines)


def ensure_env_files(target_dir: Path, sample_env_dir: Path) -> None:
    for env_name in ENV_FILES:
        target = target_dir / env_name
        if target.exists():
            continue
        sample = sample_env_dir / env_name
        if not sample.exists():
            raise FileNotFoundError(f"Missing sample env file: {sample}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sample, target)


def ensure_assembly_template(target_path: Path, ai_app_root: Path) -> bool:
    if target_path.exists():
        return True
    src = ai_app_root / "deployment/assembly.yaml"
    if not src.exists():
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target_path)
    return True


def stage_assembly_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> bool:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, target_path)
        return True
    return ensure_assembly_template(target_path, ai_app_root)


def ensure_secrets_template(target_path: Path, ai_app_root: Path) -> bool:
    if target_path.exists():
        enforce_secret_descriptor_permissions(target_path)
        return True
    src = ai_app_root / "deployment/secrets.yaml"
    if not src.exists():
        return False
    copy_descriptor_file(src, target_path)
    return True


def stage_secrets_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> bool:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            copy_descriptor_file(source_path, target_path)
        else:
            enforce_secret_descriptor_permissions(target_path)
        return True
    return ensure_secrets_template(target_path, ai_app_root)


def ensure_bundles_template(target_path: Path, ai_app_root: Path) -> bool:
    if target_path.exists():
        return True
    src = ai_app_root / "deployment/bundles.yaml"
    if not src.exists():
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target_path)
    return True


def stage_bundles_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> bool:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, target_path)
        return True
    return ensure_bundles_template(target_path, ai_app_root)


def ensure_bundles_secrets_template(target_path: Path, ai_app_root: Path) -> bool:
    if target_path.exists():
        enforce_secret_descriptor_permissions(target_path)
        return True
    src = ai_app_root / "deployment/bundles.secrets.yaml"
    if not src.exists():
        return False
    copy_descriptor_file(src, target_path)
    return True


def stage_bundles_secrets_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> bool:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            copy_descriptor_file(source_path, target_path)
        else:
            enforce_secret_descriptor_permissions(target_path)
        return True
    return ensure_bundles_secrets_template(target_path, ai_app_root)


# Placeholders the runtime resolves later; the installer must leave them.
_RUNTIME_RESOLVED_PLACEHOLDERS = {"<VI_BUILD_DEST_ABSOLUTE_PATH>", "<VITE_BUILD_DEST_ABSOLUTE_PATH>"}
_PLACEHOLDER_RE = re.compile(r"<[A-Z][A-Z0-9_]*>")


def parameterize_default_bundle_descriptors(
    config_dir: Path,
    *,
    tenant: Optional[str],
    project: Optional[str],
    public_host: Optional[str] = None,
    admin_email: Optional[str] = None,
) -> List[str]:
    """Fill install-scoped placeholders in the DEFAULT-staged bundle descriptors.

    Runs only on the default-descriptor bootstrap path (never on
    operator-supplied files). Substitutes <TENANT>/<PROJECT> from the install
    context and <PUBLIC_HOST> when known; returns the sorted list of
    placeholders still unfilled (minus runtime-resolved ones) so init can
    print a loud first-run checklist instead of failing mysteriously later.
    """
    replacements: Dict[str, str] = {}
    if tenant:
        replacements["<TENANT>"] = str(tenant)
    if project:
        replacements["<PROJECT>"] = str(project)
    if public_host:
        replacements["<PUBLIC_HOST>"] = str(public_host).replace("https://", "").replace("http://", "").strip("/")
    if admin_email:
        replacements["<ADMIN_EMAIL>"] = str(admin_email).strip()
    remaining: Set[str] = set()
    for name in ("bundles.yaml", "bundles.secrets.yaml"):
        path = config_dir / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        for placeholder, value in replacements.items():
            text = text.replace(placeholder, value)
        path.write_text(text, encoding="utf-8")
        for match in _PLACEHOLDER_RE.findall(text):
            if match not in _RUNTIME_RESOLVED_PLACEHOLDERS:
                remaining.add(match)
    return sorted(remaining)


def report_unfilled_descriptor_slots(
    config_dir: Path,
    unfilled: List[str],
    *,
    console: Optional[Console] = None,
) -> None:
    if not unfilled:
        return
    selected_console = console or Console()
    selected_console.print(
        "\n[bold yellow]First-run checklist — descriptor slots to fill:[/bold yellow]"
    )
    selected_console.print(
        f"[yellow]The staged defaults in {config_dir} still carry placeholders: "
        f"{', '.join(unfilled)}.[/yellow]"
    )
    selected_console.print(
        "[yellow]Fill them in bundles.yaml / bundles.secrets.yaml (each slot has a comment saying "
        "where the value comes from), or via the AI Bundles dashboard after start. "
        "Affected features stay inactive until their slots are filled; everything else runs.[/yellow]"
    )


def ensure_gateway_template(target_path: Path, ai_app_root: Path) -> None:
    if target_path.exists():
        return
    src = ai_app_root / "deployment/gateway.yaml"
    if not src.exists():
        raise FileNotFoundError(f"Missing gateway template: {src}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target_path)


def stage_gateway_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> None:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, target_path)
        return
    ensure_gateway_template(target_path, ai_app_root)


def ensure_economics_template(target_path: Path, ai_app_root: Path) -> bool:
    if target_path.exists():
        return True
    src = ai_app_root / "deployment/economics.yaml"
    if not src.exists():
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target_path)
    return True


def stage_economics_descriptor(
    target_path: Path,
    *,
    source_path: Optional[Path],
    ai_app_root: Path,
) -> bool:
    if source_path and source_path.exists():
        if target_path.resolve() != source_path.resolve():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, target_path)
        return True
    return ensure_economics_template(target_path, ai_app_root)


def stage_descriptor_directory(
    target_dir: Path,
    *,
    source_dir: Optional[Path],
    ai_app_root: Path,
    require_complete: bool = False,
) -> Dict[str, object]:
    target_dir = target_dir.expanduser().resolve()
    source_dir_resolved = source_dir.expanduser().resolve() if source_dir is not None else None
    target_dir.mkdir(parents=True, exist_ok=True)

    if source_dir_resolved is not None:
        if not source_dir_resolved.exists():
            raise SystemExit(f"Descriptor directory not found: {source_dir_resolved}")
        if not source_dir_resolved.is_dir():
            raise SystemExit(f"Descriptor location must be a directory: {source_dir_resolved}")
        if require_complete:
            missing = [
                name for name in CANONICAL_DESCRIPTOR_FILENAMES
                if not (source_dir_resolved / name).exists()
            ]
            if missing:
                missing_rendered = ", ".join(missing)
                raise SystemExit(
                    "Descriptor directory must contain the canonical descriptor set. "
                    f"Missing under {source_dir_resolved}: {missing_rendered}"
                )

    def _source(name: str) -> Optional[Path]:
        if source_dir_resolved is None:
            return None
        candidate = source_dir_resolved / name
        return candidate if candidate.exists() else None

    assembly_target = target_dir / "assembly.yaml"
    if not stage_assembly_descriptor(
        assembly_target,
        source_path=_source("assembly.yaml"),
        ai_app_root=ai_app_root,
    ):
        raise SystemExit(f"assembly.yaml is required but could not be staged into {assembly_target}")

    secrets_target = target_dir / "secrets.yaml"
    have_secrets = stage_secrets_descriptor(
        secrets_target,
        source_path=_source("secrets.yaml"),
        ai_app_root=ai_app_root,
    )

    bundles_target = target_dir / "bundles.yaml"
    have_bundles = stage_bundles_descriptor(
        bundles_target,
        source_path=_source("bundles.yaml"),
        ai_app_root=ai_app_root,
    )

    bundles_secrets_target = target_dir / "bundles.secrets.yaml"
    have_bundles_secrets = stage_bundles_secrets_descriptor(
        bundles_secrets_target,
        source_path=_source("bundles.secrets.yaml"),
        ai_app_root=ai_app_root,
    )

    gateway_target = target_dir / "gateway.yaml"
    stage_gateway_descriptor(
        gateway_target,
        source_path=_source("gateway.yaml"),
        ai_app_root=ai_app_root,
    )
    have_gateway = gateway_target.exists()

    economics_target = target_dir / "economics.yaml"
    have_economics = stage_economics_descriptor(
        economics_target,
        source_path=_source("economics.yaml"),
        ai_app_root=ai_app_root,
    )

    assembly = load_release_descriptor(assembly_target)
    bundles = load_release_descriptor(bundles_target) if have_bundles and bundles_target.exists() else {}
    bundles_secrets = (
        load_release_descriptor(bundles_secrets_target)
        if have_bundles_secrets and bundles_secrets_target.exists()
        else {}
    )
    secrets = load_release_descriptor(secrets_target) if have_secrets and secrets_target.exists() else {}
    gateway = load_gateway_descriptor(gateway_target) if have_gateway and gateway_target.exists() else {}
    return {
        "source_dir": source_dir_resolved,
        "assembly_path": assembly_target,
        "secrets_path": secrets_target if have_secrets else None,
        "bundles_path": bundles_target if have_bundles else None,
        "bundles_secrets_path": bundles_secrets_target if have_bundles_secrets else None,
        "gateway_path": gateway_target if have_gateway else None,
        "economics_path": economics_target if have_economics else None,
        "assembly": assembly,
        "bundles_data": bundles,
        "bundles_secrets_data": bundles_secrets,
        "secrets_data": secrets,
        "gateway_data": gateway,
        "have_assembly": True,
        "have_secrets": have_secrets,
        "have_bundles": have_bundles,
        "have_bundles_secrets": have_bundles_secrets,
        "have_gateway": have_gateway,
        "have_economics": have_economics,
    }


def ensure_nginx_configs(target_dir: Path, ai_app_root: Path, docker_dir: Path) -> None:
    if docker_dir.name == "custom-ui-managed-infra":
        src_dir = ai_app_root / "deployment/docker/custom-ui-managed-infra/nginx/conf"
        names = (
            "nginx_ui.conf",
            "nginx_proxy.conf",
            "nginx_proxy_delegated.conf",
            "nginx_proxy_ssl_hardcoded.conf",
            "nginx_proxy_ssl_cognito.conf",
            "nginx_proxy_ssl_delegated_auth.conf",
        )
    else:
        src_dir = ai_app_root / "deployment/docker/all_in_one_kdcube/nginx/conf"
        names = ("nginx_ui.conf", "nginx_proxy.conf", "nginx_proxy_delegated.conf")
    for name in names:
        target = target_dir / name
        if target.exists():
            continue
        src = src_dir / name
        if not src.exists():
            # Older repos may not ship delegated/ssl variants; fall back to base proxy config if available.
            fallback = None
            if "ssl" in name:
                candidate = src_dir / "nginx_proxy_ssl_hardcoded.conf"
                if candidate.exists():
                    fallback = candidate
            if fallback is None:
                candidate = src_dir / "nginx_proxy.conf"
                if candidate.exists():
                    fallback = candidate
            if fallback is None:
                # No usable template in this repo; skip without failing.
                print(f"[kdcube-cli] Missing nginx config template: {src} (skipped)")
                continue
            src = fallback
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)


def ensure_local_dirs(data_dir: Path, logs_dir: Path) -> None:
    for path in [
        data_dir / "kdcube-storage",
        data_dir / "exec-workspace",
        data_dir / "react-debug",
        data_dir / "managed-bundles",
        data_dir / "bundle-storage",
        data_dir / "bundles",
        data_dir / "postgres",
        data_dir / "redis",
        data_dir / "clamav-db",
    ]:
        path.mkdir(parents=True, exist_ok=True)
    ensure_compose_log_dirs(logs_dir)


def ensure_compose_log_dirs(logs_dir: Path) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    for subdir in ("chat-ingress", "chat-proc", "metrics"):
        (logs_dir / subdir).mkdir(parents=True, exist_ok=True)
    for path in (logs_dir, logs_dir / "chat-ingress", logs_dir / "chat-proc", logs_dir / "metrics"):
        try:
            os.chmod(path, 0o777)
        except Exception:
            pass


def compose_env(env_file: Path) -> Dict[str, str]:
    env = os.environ.copy()
    for key in (*RUNTIME_PROJECTION_KEYS, "KDCUBE_SECRETS_RUNTIME_ROOT", "HOST_KDCUBE_RUNTIME_SECRETS_ROOT"):
        env.pop(key, None)
    env["COMPOSE_ENV_FILES"] = str(env_file)
    try:
        entries = parse_env(env_file.read_text().splitlines())
        for key, (_idx, value) in entries.items():
            env[key] = value.strip().strip("'\"")
    except Exception:
        pass
    return env


def list_compose_services(
    ctx: PathsContext,
    env_file: Path,
    *,
    profile_args: Sequence[str] = (),
) -> List[str]:
    try:
        output = subprocess.check_output(
            [
                *compose_command(env_file),
                *profile_args,
                "config",
                "--services",
            ],
            cwd=ctx.docker_dir,
            env=compose_env(env_file),
            text=True,
        )
        return [line.strip() for line in output.splitlines() if line.strip()]
    except Exception as exc:
        print(f"[kdcube-cli] Unable to list compose services: {exc}")
        return []


def remove_proxy_login_if_running(
    console: Console,
    ctx: PathsContext,
    env_file: Path,
) -> None:
    base_command = [*compose_command(env_file)]
    running = subprocess.run(
        [
            *base_command,
            "--profile",
            PROXYLOGIN_PROFILE,
            "ps",
            "--services",
            "--filter",
            "status=running",
        ],
        cwd=ctx.docker_dir,
        env=compose_env(env_file),
        check=True,
        capture_output=True,
        text=True,
    )
    services = {line.strip() for line in running.stdout.splitlines() if line.strip()}
    if PROXYLOGIN_SERVICE not in services:
        return
    subprocess.run(
        [
            *base_command,
            "--profile",
            PROXYLOGIN_PROFILE,
            "rm",
            "--stop",
            "--force",
            PROXYLOGIN_SERVICE,
        ],
        cwd=ctx.docker_dir,
        env=compose_env(env_file),
        check=True,
    )
    console.print("[dim]Stopped proxylogin because auth.proxy_login.enabled is false.[/dim]")


def apply_runtime_secrets(console: Console, ctx: PathsContext, secrets: Dict[str, str], env_file: Path) -> None:
    if not secrets:
        return
    if not wait_for_secrets_ready(console, ctx, env_file):
        console.print("[red]Secrets service not ready. Skipping secret injection.[/red]")
        return
    console.print("[dim]Injecting runtime secrets into secrets service...[/dim]")
    for key, value in secrets.items():
        try:
            subprocess.run(
                [
                    *compose_command(env_file),
                    "exec",
                    "-T",
                    "kdcube-secrets",
                    "python",
                    "/app/secretsctl.py",
                    "set",
                    key,
                    "--stdin",
                ],
                cwd=ctx.docker_dir,
                check=True,
                env=compose_env(env_file),
                input=value,
                text=True,
            )
        except FileNotFoundError:
            console.print("[red]Docker not found. Please install Docker and rerun.[/red]")
            return
        except subprocess.CalledProcessError:
            console.print("[red]Failed to inject secrets. Ensure kdcube-secrets is running.[/red]")
            return


def wait_for_secrets_ready(console: Console, ctx: PathsContext, env_file: Path, timeout_seconds: int = 30) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            subprocess.run(
                [
                    *compose_command(env_file),
                    "exec",
                    "-T",
                    "kdcube-secrets",
                    "python",
                    "-c",
                    (
                        "import sys,urllib.request\n"
                        "try:\n"
                        "    r=urllib.request.urlopen('http://127.0.0.1:7777/health',timeout=1)\n"
                        "    sys.exit(0 if r.status==200 else 1)\n"
                        "except Exception:\n"
                        "    sys.exit(1)\n"
                    ),
                ],
                cwd=ctx.docker_dir,
                check=True,
                env=compose_env(env_file),
            )
            return True
        except Exception:
            time.sleep(1)
    console.print("[yellow]Timed out waiting for secrets service.[/yellow]")
    return False


def generate_runtime_tokens() -> Dict[str, str]:
    admin = secrets.token_urlsafe(24)
    ingress = secrets.token_urlsafe(16)
    proc = secrets.token_urlsafe(16)
    return {
        "SECRETS_ADMIN_TOKEN": admin,
        "SECRETS_READ_TOKENS": f"{ingress},{proc}",
        "SECRETS_TOKEN_INGRESS": ingress,
        "SECRETS_TOKEN_PROC": proc,
    }


def write_env_overlay(base_env: Path, overrides: Dict[str, str]) -> Path:
    env = load_env_file(base_env)
    assembly = load_release_descriptor(base_env.parent / "assembly.yaml")
    from . import host_vault

    # Old init projections must not select namespaces or survive an explicit
    # closed descriptor. Even ambient Compose interpolation gets an empty policy.
    for key in RUNTIME_PROJECTION_KEYS:
        remove_env_key(env, key)
    runtime = host_vault.runtime_compose_environment(assembly, host_config_dir=base_env.parent.resolve())
    for key in ("KDCUBE_SECRETS_RUNTIME_ROOT", "HOST_KDCUBE_RUNTIME_SECRETS_ROOT"):
        remove_env_key(env, key)
    for key, value in {**overrides, **runtime, **_default_runtime_scope_overrides(assembly, overrides)}.items():
        update_env_value(env, key, value)
    # The overlay is Compose's --env-file only (never a service's env_file), so it can carry the project name an
    # existing runtime recorded in install-meta.json without changing any container's environment.
    update_env_value(env, "KDCUBE_COMPOSE_PROJECT", compose_project(base_env))
    fd, tmp_path = tempfile.mkstemp(prefix="kdcube-env-", suffix=".env")
    os.close(fd)
    env.path = Path(tmp_path)
    save_env_file(env)
    return env.path


RUNTIME_PROJECTION_KEYS = (
    "KDCUBE_SECRETS_RUNTIME_NAMESPACES",
    "KDCUBE_SECRETS_RUNTIME_SCOPE_POLICY",
    "KDCUBE_SECRETS_RUNTIME_DEFAULTED",
)


def _default_runtime_scope_overrides(assembly: dict, overrides: Dict[str, str]) -> Dict[str, str]:
    """Grant defaults to this launch's proc reader and admin writer only."""
    from .host_vault import runtime_configuration_from_assembly

    config = runtime_configuration_from_assembly(assembly)
    result = {"KDCUBE_SECRETS_RUNTIME_SCOPE_POLICY": ""}
    if not config.get("runtime_defaulted"):
        return result
    read_token, write_token = overrides.get("SECRETS_TOKEN_PROC"), overrides.get("SECRETS_ADMIN_TOKEN")
    if not read_token or not write_token:
        return result
    result["KDCUBE_SECRETS_RUNTIME_SCOPE_POLICY"] = default_runtime_scope_policy(
        read_token=read_token, write_token=write_token, namespaces=config["runtime_namespaces"])
    return result


# The uid KDCube's service images create ``appuser`` with.
CONTAINER_APP_UID = 1000
RUN_IDENTITY_KEYS = ("KDCUBE_RUN_UID", "KDCUBE_RUN_GID", "KDCUBE_RUN_HOME")


def run_identity_environment(
    *,
    platform: Optional[str] = None,
    uid: Optional[int] = None,
    gid: Optional[int] = None,
) -> Dict[str, str]:
    """The Compose variables that run the containers as the host user.

    On a Linux host whose user is neither root nor the images' ``appuser`` (uid 1000), the files the CLI creates
    (``config/``, the secret descriptors at 0600, ``config/secrets`` at 0700, the storage paths) are that user's,
    and a uid-1000 container can neither read nor write them. The services then run as the host user: Compose
    ``user:`` for the services without a root entrypoint, and chat-proc's entrypoint re-maps ``appuser``. Nothing
    on the host is re-owned, so the host CLI keeps reading and writing its own config after a start. Elsewhere
    (macOS, where Docker Desktop maps ownership; uid 1000; root) this returns nothing, and the images' default
    applies.
    """
    platform = sys.platform if platform is None else platform
    if not platform.startswith("linux"):
        return {}
    uid = os.getuid() if uid is None else int(uid)
    gid = os.getgid() if gid is None else int(gid)
    if uid in (0, CONTAINER_APP_UID):
        return {}
    return {"KDCUBE_RUN_UID": str(uid), "KDCUBE_RUN_GID": str(gid), "KDCUBE_RUN_HOME": "/tmp"}


def prepare_runtime_secrets(config_dir: Path) -> dict:
    """Migrate local runtime composition before refresh stops any service."""
    from . import host_vault

    assembly_path = config_dir / "assembly.yaml"
    assembly = load_release_descriptor(assembly_path)
    # Validate only custody composition here; actual start owns vault identity
    # and network checks. Fixed digest policies still refuse before any write.
    runtime = host_vault.runtime_compose_environment(assembly, host_config_dir=config_dir.resolve())
    _, root = host_vault.runtime_secrets_paths(assembly, host_config_dir=config_dir.resolve())
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if host_vault.materialize_service_url(assembly):
        write_descriptor_text(assembly_path, yaml.safe_dump(assembly, sort_keys=False))
    for name in (".env", ".env.ingress", ".env.proc", ".env.metrics"):
        path = config_dir / name
        if not path.exists():
            continue
        env = load_env_file(path)
        for key in (*RUNTIME_PROJECTION_KEYS, "SECRETS_PROVIDER", "SECRETS_URL"):
            remove_env_key(env, key)
        if name == ".env":
            for key in ("KDCUBE_SECRETS_RUNTIME_ROOT", "HOST_KDCUBE_RUNTIME_SECRETS_ROOT"):
                remove_env_key(env, key)
            for key, value in runtime.items():
                update_env_value(env, key, value)
            # Every start re-derives the run identity from the user running it.
            for key in RUN_IDENTITY_KEYS:
                remove_env_key(env, key)
            for key, value in run_identity_environment().items():
                update_env_value(env, key, value)
        save_env_file(env)
    return assembly


def load_env_file(path: Path) -> EnvFile:
    lines = path.read_text().splitlines()
    entries = parse_env(lines)
    return EnvFile(path=path, lines=lines, entries=entries)


def save_env_file(env_file: EnvFile) -> None:
    text = "\n".join(env_file.lines).rstrip() + "\n"
    env_file.path.write_text(text)

def missing_build_keys(env_main: EnvFile) -> List[str]:
    ui_image = env_main.entries.get("KDCUBE_UI_IMAGE", (None, None))[1]
    skip_ui = bool(ui_image and not is_placeholder(ui_image))
    keys = [
        "UI_BUILD_CONTEXT",
        "UI_DOCKERFILE_PATH",
        "UI_SOURCE_PATH",
        "NGINX_UI_CONFIG_FILE_PATH",
        "PROXY_BUILD_CONTEXT",
        "PROXY_DOCKERFILE_PATH",
        "NGINX_PROXY_CONFIG_FILE_PATH",
    ]
    if skip_ui:
        keys = [key for key in keys if not key.startswith("UI_") and key != "NGINX_UI_CONFIG_FILE_PATH"]
    missing = []
    for key in keys:
        val = env_main.entries.get(key, (None, None))[1]
        if is_placeholder(val):
            missing.append(key)
    return missing


def discover_lib_root() -> Optional[Path]:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "kdcube_ai_app").is_dir():
            return parent
    return None


def find_ai_app_root(lib_root: Optional[Path]) -> Optional[Path]:
    if lib_root is not None:
        candidate = lib_root.parent.parent
        compose = candidate / "deployment/docker/all_in_one_kdcube/docker-compose.yaml"
        if compose.exists():
            return candidate

    cwd = Path.cwd().resolve()
    for parent in [cwd, *cwd.parents]:
        compose = parent / "deployment/docker/all_in_one_kdcube/docker-compose.yaml"
        if compose.exists():
            return compose.parents[3]
    return None


def prompt_for_ai_app_root(console: Console) -> Path:
    while True:
        raw = ask(console, "Path to ai-app root (contains deployment/docker/all_in_one_kdcube)")
        candidate = Path(raw).expanduser().resolve()
        compose = candidate / "deployment/docker/all_in_one_kdcube/docker-compose.yaml"
        if compose.exists():
            return candidate
        console.print("[red]Could not find docker-compose.yaml under that path.[/red]")


def _label(text: str) -> str:
    return f"[bold blue]{text}[/]"


def _mask(value: str) -> str:
    return "*" * len(value)


def _noninteractive_enabled() -> bool:
    raw = os.getenv("KDCUBE_CLI_NONINTERACTIVE", "").strip().lower()
    return raw in {"1", "true", "yes", "y", "on"}


def _abort_if_quit(value: str) -> None:
    if value.strip().lower() in {"q", "quit", "exit"}:
        raise SystemExit("Setup cancelled by user.")


def ask(console: Console, label: str, default: Optional[str] = None, secret: bool = False) -> str:
    if _noninteractive_enabled():
        if default is None:
            raise SystemExit(f"Non-interactive setup requires a default for: {label}")
        return str(default)
    value = Prompt.ask(_label(label), default=default or "", password=secret)
    _abort_if_quit(value)
    return value


def ask_confirm(console: Console, label: str, default: bool = False) -> bool:
    if _noninteractive_enabled():
        return default
    default_hint = "y" if default else "n"
    while True:
        try:
            raw = console.input(f"{label} [y/n] ({default_hint}): ").strip().lower()
        except UnicodeDecodeError:
            console.print("[yellow]Input encoding error (keyboard shortcut?). Please try again.[/yellow]")
            continue
        if not raw:
            return default
        if raw in {"q", "quit", "exit"}:
            raise SystemExit("Setup cancelled by user.")
        if raw in {"y", "yes"}:
            return True
        if raw in {"n", "no"}:
            return False
        console.print("[red]Please enter y/n or q to quit.[/red]")


def prompt_optional(console: Console, label: str, secret: bool = False) -> str:
    if _noninteractive_enabled():
        return ""
    console.print(f"{_label(label)} [dim](leave blank to skip)[/dim]")
    while True:
        try:
            value = console.input("> ", password=secret).strip()
        except UnicodeDecodeError:
            console.print("[yellow]Input encoding error (keyboard shortcut?). Please try again.[/yellow]")
            continue
        break
    _abort_if_quit(value)
    return value


def prompt_optional_keep(console: Console, label: str, current: Optional[str]) -> Optional[str]:
    if _noninteractive_enabled():
        return current if current and not is_placeholder(current) else None
    if current and not is_placeholder(current):
        console.print(f"{_label(label)} [dim](press Enter to keep current)[/dim]")
    else:
        console.print(f"{_label(label)} [dim](leave blank to skip)[/dim]")
    while True:
        try:
            value = console.input("> ").strip()
        except UnicodeDecodeError:
            console.print("[yellow]Input encoding error (keyboard shortcut?). Please try again.[/yellow]")
            continue
        break
    _abort_if_quit(value)
    if not value:
        return current if current and not is_placeholder(current) else None
    return value


def ensure_absolute(
    console: Console,
    label: str,
    current: Optional[str],
    default: Optional[str],
    *,
    force_prompt: bool = False,
) -> str:
    current_value = None if is_placeholder(current) else current
    if not force_prompt and current_value and Path(current_value).is_absolute():
        return current_value
    while True:
        value = ask(console, label, default=current_value or default or "")
        if not value:
            console.print("[red]Please provide a value.[/red]")
            continue
        resolved = Path(value).expanduser().resolve()
        return str(resolved)


def ensure_existing_file_path(path_value: str, *, label: str) -> str:
    path = Path(path_value).expanduser().resolve()
    if not path.exists():
        raise SystemExit(f"{label} does not exist: {path}")
    if not path.is_file():
        raise SystemExit(f"{label} must be a file path, got: {path}")
    return str(path)


def ensure_directory_root(path_value: str, *, label: str) -> str:
    path = Path(path_value).expanduser().resolve()
    if path.exists() and not path.is_dir():
        raise ValueError(f"{label} must be a directory path, got existing file: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def prompt_secret(
    console: Console,
    env_file: EnvFile,
    key: str,
    label: str,
    *,
    required: bool = False,
    force_prompt: bool = False,
) -> Optional[str]:
    current = env_file.entries.get(key, (None, None))[1]
    if not force_prompt and not is_placeholder(current):
        return current
    while True:
        if force_prompt and current and not is_placeholder(current):
            console.print(f"{_label(label)} [dim](press Enter to keep current)[/dim]")
            value = console.input("> ", password=True).strip()
            _abort_if_quit(value)
            if not value:
                return current
        elif required:
            value = ask(console, label, secret=True)
        else:
            value = prompt_optional(console, label, secret=True)
        if value:
            update_env_value(env_file, key, value)
            console.print(f"{_label(label)}: [dim]{_mask(value)}[/]")
            return value
        if required:
            console.print("[red]This value is required. Please enter a value.[/red]")
            continue
        return current if force_prompt else None


def prompt_secret_value(
    console: Console,
    label: str,
    *,
    required: bool = False,
    current: Optional[str] = None,
    force_prompt: bool = False,
    echo: bool = True,
) -> Optional[str]:
    current_value = None if is_placeholder(current) else current
    if not force_prompt and current_value:
        return current_value
    while True:
        if force_prompt and current_value:
            console.print(f"{_label(label)} [dim](press Enter to keep current)[/dim]")
            value = console.input("> ", password=True).strip()
            _abort_if_quit(value)
            if not value:
                return current_value
        elif required:
            value = ask(console, label, secret=True)
        else:
            value = prompt_optional(console, label, secret=True)
        if value:
            if echo:
                console.print(f"{_label(label)}: [dim]{_mask(value)}[/]")
            return value
        if required:
            console.print("[red]This value is required. Please enter a value.[/red]")
            continue
        return current_value if force_prompt else None


def prompt_choice(console: Console, label: str, choices: List[str], default: str) -> str:
    value = Prompt.ask(_label(label), choices=choices, default=default)
    _abort_if_quit(value)
    return value


def maybe_remove_legacy_containers(console: Console) -> None:
    legacy_names = [
        "kdcube-secrets",
        "kdcube-postgres",
        "kdcube-postgres-setup",
        "kdcube-redis",
        "kdcube-clamav",
        "kdcube-chat-ingress",
        "kdcube-chat-proc",
        "kdcube-metrics",
        "kdcube-web-ui",
        "kdcube-web-proxy",
        "pgadmin4",
    ]
    try:
        result = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return
    existing = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    to_remove = [name for name in legacy_names if name in existing]
    if not to_remove:
        return
    if ask_confirm(
        console,
        "Found legacy fixed-name containers from older installs. Remove them to avoid conflicts?",
        default=True,
    ):
        try:
            subprocess.run(["docker", "rm", "-f", *to_remove], check=True)
        except (FileNotFoundError, subprocess.CalledProcessError):
            console.print("[yellow]Could not remove one or more legacy containers.[/yellow]")


def normalize_env_build_relative(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip().strip("'\"")
    if not cleaned:
        return None
    if cleaned.startswith("/") and not (len(cleaned) > 2 and cleaned[1] == ":" and cleaned[2] in {"/", "\\"}):
        cleaned = cleaned.lstrip("/")
    if is_placeholder(cleaned) or "path/to/" in cleaned:
        return ".env.ui.build"
    return cleaned


def parse_bool(value: Optional[object]) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in {"1", "true", "yes", "y", "on"}:
            return True
        if raw in {"0", "false", "no", "n", "off"}:
            return False
    return None


def ensure_ui_env_build_file(console: Console, build_context: Optional[str], env_build_relative: Optional[str]) -> None:
    if not build_context or not env_build_relative:
        return
    try:
        rel_path = Path(env_build_relative)
        if rel_path.is_absolute():
            return
        root = Path(build_context).expanduser().resolve()
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root)):
            return
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
        console.print(f"[yellow]Created empty UI build env file at {target}[/yellow]")
    except Exception:
        return


def ensure_ui_nginx_config_file(
    console: Console,
    build_context: Optional[str],
    nginx_config_relative: Optional[str],
    source_path: Optional[Path],
) -> None:
    if not build_context or not nginx_config_relative or source_path is None:
        return
    try:
        rel_path = Path(nginx_config_relative)
        if rel_path.is_absolute():
            return
        root = Path(build_context).expanduser().resolve()
        source = source_path.expanduser().resolve()
        if not source.exists():
            console.print(f"[yellow]UI nginx config source missing: {source}[/yellow]")
            return
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root)):
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    except Exception:
        return


def normalize_docker_host(console: Console, host: Optional[str], label: str) -> Optional[str]:
    if not host:
        return host
    host_str = str(host).strip()
    if host_str in {"localhost", "127.0.0.1"}:
        console.print(
            f"[yellow]{label} host '{host_str}' resolves to the container itself. "
            "Using host.docker.internal instead.[/yellow]"
        )
        return "host.docker.internal"
    return host_str


def select_option(console: Console, title: str, options: List[str], default_index: int = 0) -> str:
    if _noninteractive_enabled():
        idx = max(0, min(default_index, len(options) - 1))
        return options[idx]

    def _debug_enabled() -> bool:
        raw = os.environ.get("KDCUBE_CLI_DEBUG_SELECTOR", "").strip().lower()
        return raw not in {"", "0", "false", "no"}

    def _debug(msg: str) -> None:
        if _debug_enabled():
            try:
                debug_path = Path(
                    os.environ.get("KDCUBE_CLI_DEBUG_SELECTOR_PATH", "/tmp/kdcube-cli-selector.log")
                )
                debug_path.parent.mkdir(parents=True, exist_ok=True)
                with debug_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[installer] {msg}\n")
            except Exception:
                pass

    def _plain_prompt_enabled() -> bool:
        raw = os.environ.get("KDCUBE_CLI_PLAIN_PROMPTS", "").strip().lower()
        return raw not in {"", "0", "false", "no"}

    def _use_alt_screen() -> bool:
        raw = os.environ.get("KDCUBE_CLI_ALT_SCREEN", "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        return any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))

    def _use_manual_redraw() -> bool:
        raw = os.environ.get("KDCUBE_CLI_MANUAL_REDRAW", "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        term = os.environ.get("TERM", "").lower()
        return bool(os.environ.get("STY") or os.environ.get("TMUX") or term.startswith("screen"))

    def _prompt_numbered() -> str:
        console.print(f"[bold]{title}[/bold]")
        for i, option in enumerate(options, start=1):
            marker = " (default)" if i - 1 == default_index else ""
            console.print(f"  {i}. {option}{marker}")
        choice = Prompt.ask(
            "Select option number",
            choices=[str(i) for i in range(1, len(options) + 1)],
            default=str(default_index + 1),
        )
        _abort_if_quit(choice)
        return options[int(choice) - 1]

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        _debug("path=numbered reason=non-tty")
        return _prompt_numbered()
    if _plain_prompt_enabled():
        _debug("path=numbered reason=forced-plain")
        return _prompt_numbered()
    if not console.is_terminal or console.is_jupyter or os.environ.get("TERM", "").lower() == "dumb":
        _debug("path=numbered reason=terminal-capability")
        return _prompt_numbered()

    idx = max(0, min(default_index, len(options) - 1))

    def _render() -> Panel:
        text = Text()
        text.append(title + "\n\n", style="bold")
        for i, option in enumerate(options):
            if i == idx:
                text.append("➤ ", style="bold cyan")
                text.append(option, style="bold cyan")
            else:
                text.append("  " + option)
            text.append("\n")
        text.append("\nUse ↑/↓ and Enter. Press q to exit.", style="dim")
        return Panel(text, title="Select")

    if _use_manual_redraw():
        _debug(
            "path=manual-redraw "
            f"TERM={os.environ.get('TERM','')} "
            f"SSH_TTY={bool(os.environ.get('SSH_TTY'))} "
            f"STY={bool(os.environ.get('STY'))} "
            f"TMUX={bool(os.environ.get('TMUX'))}"
        )
        def _capture() -> tuple[str, int]:
            with console.capture() as capture:
                console.print(_render())
            rendered = capture.get()
            lines = rendered.splitlines()
            return rendered, max(1, len(lines))

        def _rewrite(rendered: str, line_count: int) -> None:
            if line_count > 0:
                sys.stdout.write(f"\x1b[{line_count}F")
            sys.stdout.write(rendered)
            sys.stdout.flush()

        rendered, line_count = _capture()
        sys.stdout.write(rendered)
        sys.stdout.flush()

        while True:
            k = read_tty_key()
            _debug(f"key={k!r}")
            if k in (KEY_UP, "k"):
                idx = (idx - 1) % len(options)
            elif k in (KEY_DOWN, "j"):
                idx = (idx + 1) % len(options)
            elif k == KEY_EOF:
                raise KeyboardInterrupt
            elif k == KEY_ENTER:
                return options[idx]
            elif k in ("q", KEY_ESCAPE):
                raise KeyboardInterrupt
            elif k == KEY_INTERRUPT:
                raise KeyboardInterrupt
            rendered, _ = _capture()
            _rewrite(rendered, line_count)

    with Live(
        _render(),
        console=console,
        screen=_use_alt_screen(),
        transient=True,
        auto_refresh=False,
        redirect_stdout=False,
        redirect_stderr=False,
    ) as live:
        _debug(
            "path=live "
            f"screen={_use_alt_screen()} "
            f"TERM={os.environ.get('TERM','')} "
            f"SSH_TTY={bool(os.environ.get('SSH_TTY'))} "
            f"STY={bool(os.environ.get('STY'))} "
            f"TMUX={bool(os.environ.get('TMUX'))}"
        )
        while True:
            k = read_tty_key()
            _debug(f"key={k!r}")
            if k in (KEY_UP, "k"):
                idx = (idx - 1) % len(options)
            elif k in (KEY_DOWN, "j"):
                idx = (idx + 1) % len(options)
            elif k == KEY_EOF:
                raise KeyboardInterrupt
            elif k == KEY_ENTER:
                return options[idx]
            elif k in ("q", KEY_ESCAPE):
                raise KeyboardInterrupt
            elif k == KEY_INTERRUPT:
                raise KeyboardInterrupt
            live.update(_render(), refresh=True)


def compute_paths(ai_app_root: Path, lib_root: Path, workdir: Path, compose_mode: str) -> Dict[str, str]:
    if compose_mode == "custom-ui-managed-infra":
        docker_dir = ai_app_root / "deployment/docker/custom-ui-managed-infra"
    else:
        docker_dir = ai_app_root / "deployment/docker/all_in_one_kdcube"
    repo_root = ai_app_root.parent.parent
    repo_src_root = repo_root.parent.parent
    home_src = Path.home() / "src"
    if repo_src_root.name == "src" and repo_src_root.exists():
        host_bundles_default = str(repo_src_root.resolve())
    elif home_src.exists():
        host_bundles_default = str(home_src.resolve())
    else:
        host_bundles_default = str(workdir / "data/bundles")
    defaults: Dict[str, str] = {
        "docker_dir": str(docker_dir),
        "host_kb_storage": str(workdir / "data/kdcube-storage"),
        "host_bundle_storage": str(workdir / "data/bundle-storage"),
        "host_exec_workspace": str(workdir / "data/exec-workspace"),
        "host_react_debug": str(workdir / "data/react-debug"),
        "host_bundles": host_bundles_default,
        "host_managed_bundles": str(workdir / "data/managed-bundles"),
        "ui_dockerfile_path": "",
        "ui_source_path": "",
        "ui_env_build_relative": "",
        "nginx_ui_config": "",
        "frontend_config_json": str((workdir / "config/frontend.config.hardcoded.json").resolve()),
    }
    if compose_mode == "custom-ui-managed-infra":
        # custom-ui-managed-infra changes the service topology, not the OSS UI
        # build recipe. The UI Dockerfile lives with the platform UI assets.
        defaults["ui_dockerfile_path"] = "deployment/docker/all_in_one_kdcube/Dockerfile_UI"
        defaults["ui_source_path"] = "ui/chat-web-app"
        defaults["ui_env_build_relative"] = "ui/chat-web-app/.env.sample"
        defaults["nginx_ui_config"] = "deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_ui.conf"
        defaults["nginx_proxy_config"] = "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_ssl_cognito.conf"
    else:
        defaults["ui_dockerfile_path"] = "deployment/docker/all_in_one_kdcube/Dockerfile_UI"
        defaults["ui_source_path"] = "ui/chat-web-app"
        defaults["ui_env_build_relative"] = "ui/chat-web-app/.env.sample"
        defaults["nginx_ui_config"] = "deployment/docker/all_in_one_kdcube/nginx/conf/nginx_ui.conf"
        defaults["nginx_proxy_config"] = "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy.conf"

    common_parent = repo_root
    defaults["proxy_build_context"] = str(common_parent)
    if compose_mode == "custom-ui-managed-infra":
        defaults["proxy_dockerfile_path"] = str(
            (ai_app_root / "deployment/docker/custom-ui-managed-infra/Dockerfile_ProxyOpenResty").relative_to(common_parent)
        )
    else:
        defaults["proxy_dockerfile_path"] = str(
            (ai_app_root / "deployment/docker/all_in_one_kdcube/Dockerfile_ProxyOpenResty").relative_to(common_parent)
        )
    defaults["ui_build_context"] = str(ai_app_root)
    defaults["ui_env_file_path"] = str(ai_app_root / "ui/chat-web-app/.env")
    return defaults


def gather_configuration(
    console: Console,
    ctx: PathsContext,
    *,
    release_descriptor_path: Optional[str] = None,
    release_descriptor: Optional[Dict[str, object]] = None,
    secrets_descriptor_path: Optional[str] = None,
    bundles_descriptor_path: Optional[str] = None,
    bundles_secrets_path: Optional[str] = None,
    bundles_descriptor: Optional[Dict[str, object]] = None,
    bundles_secrets_descriptor: Optional[Dict[str, object]] = None,
    gateway_descriptor: Optional[Dict[str, object]] = None,
    secrets_descriptor: Optional[Dict[str, object]] = None,
    compose_mode: str = "all-in-one",
    use_descriptor_bundles: Optional[bool] = None,
    use_descriptor_frontend: Optional[bool] = None,
    use_bundles_descriptor: Optional[bool] = None,
    use_bundles_secrets: Optional[bool] = None,
    runtime_workdir: Optional[Path] = None,
    path_warnings: Optional[list[str]] = None,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    force_prompt = os.getenv("KDCUBE_RESET_CONFIG", "").lower() in {"1", "true", "yes", "on"}
    env_main = load_env_file(ctx.config_dir / ".env")
    env_ingress = load_env_file(ctx.config_dir / ".env.ingress")
    env_proc = load_env_file(ctx.config_dir / ".env.proc")
    env_metrics = load_env_file(ctx.config_dir / ".env.metrics")
    env_pg = load_env_file(ctx.config_dir / ".env.postgres.setup")
    env_proxy = load_env_file(ctx.config_dir / ".env.proxylogin")
    runtime_secrets: Dict[str, str] = {}
    assembly_path = Path(release_descriptor_path).expanduser().resolve() if release_descriptor_path else None
    assembly_data: Dict[str, object] = dict(release_descriptor or {})
    bundles_path = Path(bundles_descriptor_path).expanduser().resolve() if bundles_descriptor_path else None
    bundles_data: Dict[str, object] = dict(bundles_descriptor or {})
    bundles_secrets_data: Dict[str, object] = dict(bundles_secrets_descriptor or {})
    secrets_data: Dict[str, object] = dict(secrets_descriptor or {})
    secrets_root = canonical_global_secret_root(secrets_data)
    platform_secrets_data = secrets_root.get("platform")
    if not isinstance(platform_secrets_data, dict):
        platform_secrets_data = {}
    gateway_data: Dict[str, object] = dict(gateway_descriptor or {})
    if isinstance(gateway_data, dict) and isinstance(gateway_data.get("gateway"), dict):
        gateway_data = dict(gateway_data.get("gateway") or {})
    if bundles_path and not bundles_path.exists():
        bundles_path = None
    autosave_envs = (env_main, env_ingress, env_proc, env_metrics, env_pg, env_proxy)
    workspace_assembly_path = (ctx.config_dir / "assembly.yaml").resolve()
    workspace_bundles_path = (ctx.config_dir / "bundles.yaml").resolve()
    descriptor_workspace_mode = bool(
        assembly_path is not None
        and assembly_path == workspace_assembly_path
        and workspace_assembly_path.exists()
        and workspace_bundles_path.exists()
    )
    default_local_bootstrap_mode = os.getenv("KDCUBE_DEFAULT_DESCRIPTOR_BOOTSTRAP", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    def _secret_pick(*paths: object) -> Optional[str]:
        for path in paths:
            if isinstance(path, str):
                val = _secret_leaf(platform_secrets_data.get(path))
            elif isinstance(path, (list, tuple)):
                val = _get_nested(platform_secrets_data, *path)
            else:
                continue
            if isinstance(val, str):
                val = val.strip()
                if val and not is_placeholder(val):
                    return val
        return None

    def _secret_raw(*paths: object) -> tuple[bool, object]:
        for path in paths:
            if isinstance(path, str):
                if path in platform_secrets_data:
                    return True, _secret_leaf(platform_secrets_data.get(path))
            elif isinstance(path, (list, tuple)):
                if _has_nested(platform_secrets_data, *path):
                    return True, _get_nested(platform_secrets_data, *path)
        return False, None

    def _flatten_bundle_secrets(data: Dict[str, object]) -> Dict[str, str]:
        flattened: Dict[str, str] = {}

        def _walk(prefix: str, node: object) -> None:
            if node is None:
                return
            node = _secret_leaf(node)
            if secret_records.is_record(node):
                raise ValueError(f"The secret {prefix.lstrip('.')!r} is an invalid secret record.")
            if isinstance(node, dict):
                for key, value in node.items():
                    if key is None:
                        continue
                    _walk(f"{prefix}.{key}", value)
                return
            if isinstance(node, list):
                for idx, value in enumerate(node):
                    _walk(f"{prefix}.{idx}", value)
                return
            value_str = str(node).strip()
            if not value_str or is_placeholder(value_str):
                return
            flattened[prefix] = value_str

        root = data
        if isinstance(data, dict) and isinstance(data.get("bundles"), dict):
            root = data.get("bundles")
        items = root.get("items") if isinstance(root, dict) else None
        if not isinstance(items, list):
            return flattened
        for item in items:
            if not isinstance(item, dict):
                continue
            bundle_id = item.get("id")
            if not bundle_id:
                continue
            secrets_block = item.get("secrets")
            if secrets_block is None:
                continue
            _walk(f"bundles.{bundle_id}.secrets", secrets_block)
        return flattened

    def _autosave() -> None:
        if assembly_path:
            save_release_descriptor(assembly_path, assembly_data)
        if bundles_path:
            save_release_descriptor(bundles_path, bundles_data)
        for env in autosave_envs:
            try:
                save_env_file(env)
            except Exception:
                pass

    def _set_env(env: EnvFile, key: str, value: str) -> None:
        if assembly_path:
            update_env_value(env, key, value)
        else:
            update_if_placeholder(env, key, value)

    topology_workdir = runtime_workdir or ctx.workdir
    defaults = compute_paths(ctx.ai_app_root, ctx.lib_root, topology_workdir, compose_mode)
    if runtime_workdir is not None:
        defaults["host_bundles"] = str(topology_workdir / "data/bundles")
    preview_paths = runtime_workdir is not None and runtime_workdir.resolve() != ctx.workdir.resolve()

    def _directory_root(value: str, *, label: str) -> str:
        if not preview_paths:
            return ensure_directory_root(value, label=label)
        path = Path(value).expanduser().resolve()
        if path.exists() and not path.is_dir():
            raise ValueError(f"{label} must be a directory path, got existing file: {path}")
        return str(path)

    def _preserved_host_path(key: str, fallback: object) -> str:
        value = _get_nested(assembly_data, "paths", key) if runtime_workdir is not None else None
        if isinstance(value, str) and value.strip() and not is_placeholder(value):
            if not Path(value).expanduser().is_absolute():
                raise ValueError(f"assembly.paths.{key} must be an absolute host directory")
            return value
        return str(fallback)

    def _normalize_local_path_bundles_for_workspace(host_bundles_fallback: str) -> str:
        if runtime_workdir is None and not any(
            spec.get("path") and not spec.get("repo")
            for spec in _iter_bundle_specs(bundles_data if bundles_path else {})
        ):
            # A new empty/git-only installation stages its own workspace;
            # existing runtimes retain their explicit mount even without apps.
            return _directory_root(host_bundles_fallback, label="Host bundles root")
        seed = _get_nested(assembly_data, "paths", "host_bundles_path")
        seed_path = Path(seed).expanduser() if isinstance(seed, str) and seed.strip() and not is_placeholder(seed) else None
        if seed_path is not None and not seed_path.is_absolute():
            raise ValueError("assembly.paths.host_bundles_path must be an absolute host directory")
        bundles_root = str(_get_nested(assembly_data, "platform", "services", "proc", "bundles", "bundles_root") or "/bundles").strip() or "/bundles"
        managed_root = str(_get_nested(assembly_data, "platform", "services", "proc", "bundles", "managed_bundles_root") or "/managed-bundles").strip() or "/managed-bundles"
        root, warnings = normalize_local_bundle_paths(
            bundles_data if bundles_path else {}, host_root=seed_path,
            fallback_root=Path(host_bundles_fallback),
            descriptor_dir=bundles_path.parent if bundles_path else ctx.config_dir,
            bundles_root=bundles_root, managed_root=managed_root,
            allow_root_inference=runtime_workdir is None,
        )
        for warning in warnings:
            console.print(warning, markup=False)
        if path_warnings is not None:
            path_warnings.extend(warnings)
        return _directory_root(str(root), label="Host bundles root")

    def _apply_workspace_local_topology() -> Tuple[str, str, str, str, str, str]:
        """Stage init defaults; preserve explicit host mounts when applying an existing runtime."""
        storage_kdcube_value = _get_nested(assembly_data, "storage", "kdcube")
        storage_bundles_value = _get_nested(assembly_data, "storage", "bundles")
        storage_kdcube_path = _local_storage_uri_to_path(storage_kdcube_value)
        storage_bundles_path = _local_storage_uri_to_path(storage_bundles_value)

        def host_directory(
            key: str, fallback: object, label: str, *, storage_uri_path: Optional[Path] = None,
        ) -> str:
            # A host file URI is an explicit mount change. Canonical container
            # storage URIs instead reuse the runtime's configured host mount.
            value = (
                str(storage_uri_path)
                if storage_uri_path is not None and not _is_container_storage_path(storage_uri_path)
                else _preserved_host_path(key, fallback)
            )
            return _directory_root(value, label=label)

        storage_default = (
            storage_kdcube_path
            if storage_kdcube_path and not _is_container_storage_path(storage_kdcube_path)
            else defaults.get("host_kb_storage") or (topology_workdir / "data/kdcube-storage")
        )
        bundle_storage_default = (
            storage_bundles_path
            if storage_bundles_path and not _is_container_storage_path(storage_bundles_path)
            else defaults.get("host_bundle_storage") or (topology_workdir / "data/bundle-storage")
        )
        host_storage_local = host_directory(
            "host_kdcube_storage_path", storage_default, "Host system storage path",
            storage_uri_path=storage_kdcube_path,
        )
        host_bundles_default = str(defaults.get("host_bundles") or (topology_workdir / "data/bundles"))
        host_bundles_descriptor_value = _get_nested(assembly_data, "paths", "host_bundles_path")
        host_bundles_descriptor_default = host_bundles_descriptor_value or host_bundles_default
        if runtime_workdir is None and default_local_bootstrap_mode and not force_prompt:
            host_bundles_seed = ensure_absolute(
                console, "Host bundles root (local path bundles)",
                _as_str(host_bundles_descriptor_default), host_bundles_default, force_prompt=True,
            )
        else:
            host_bundles_seed = host_bundles_default
        host_bundles_local = _normalize_local_path_bundles_for_workspace(host_bundles_seed)
        host_managed_bundles_local = host_directory(
            "host_managed_bundles_path",
            defaults.get("host_managed_bundles") or (topology_workdir / "data/managed-bundles"),
            "Host managed bundles root",
        )
        host_bundle_storage_local = host_directory(
            "host_bundle_storage_path", bundle_storage_default, "Host bundle local storage path",
            storage_uri_path=storage_bundles_path,
        )
        host_exec_local = host_directory(
            "host_exec_workspace_path",
            defaults.get("host_exec_workspace") or (topology_workdir / "data/exec-workspace"),
            "Host exec workspace path",
        )
        host_react_debug_local = host_directory(
            "host_react_debug_path",
            defaults.get("host_react_debug") or (topology_workdir / "data/react-debug"),
            "Host React debug path",
        )
        _set_nested(assembly_data, ["paths", "host_kdcube_storage_path"], host_storage_local)
        _set_nested(assembly_data, ["paths", "host_bundles_path"], host_bundles_local)
        _set_nested(assembly_data, ["paths", "host_managed_bundles_path"], host_managed_bundles_local)
        _set_nested(assembly_data, ["paths", "host_bundle_storage_path"], host_bundle_storage_local)
        _set_nested(assembly_data, ["paths", "host_exec_workspace_path"], host_exec_local)
        _set_nested(assembly_data, ["paths", "host_react_debug_path"], host_react_debug_local)
        _set_nested(assembly_data, ["platform", "services", "ingress", "log", "log_dir"], "/logs")
        _set_nested(assembly_data, ["platform", "services", "proc", "log", "log_dir"], "/logs")
        _set_nested(assembly_data, ["platform", "services", "proc", "exec", "exec_workspace_root"], "/exec-workspace")
        _set_nested(assembly_data, ["platform", "services", "proc", "react_debug", "debug_root"], "/react-debug")
        if _get_nested(assembly_data, "platform", "services", "proc", "react_debug", "keep_files") is None:
            _set_nested(assembly_data, ["platform", "services", "proc", "react_debug", "keep_files"], 100)
        for key, default in (("bundles_root", "/bundles"), ("managed_bundles_root", "/managed-bundles")):
            if runtime_workdir is None or not _get_nested(assembly_data, "platform", "services", "proc", "bundles", key):
                _set_nested(assembly_data, ["platform", "services", "proc", "bundles", key], default)
        _set_nested(assembly_data, ["platform", "services", "proc", "bundles", "bundle_storage_root"], "/bundle-storage")
        if storage_kdcube_path is not None or not storage_kdcube_value:
            _set_nested(assembly_data, ["storage", "kdcube"], "file:///kdcube-storage")
        if storage_bundles_path is not None or not storage_bundles_value:
            _set_nested(assembly_data, ["storage", "bundles"], "file:///bundle-storage")
        return (
            host_storage_local, host_bundles_local, host_managed_bundles_local,
            host_bundle_storage_local, host_exec_local, host_react_debug_local,
        )

    if gateway_data:
        for env in (env_ingress, env_proc, env_metrics):
            replace_multiline_block(env, "GATEWAY_CONFIG_JSON", _format_json_multiline("GATEWAY_CONFIG_JSON", gateway_data))

    # Persist bundle descriptor selection early so Ctrl+C still keeps it.
    existing_tenant, existing_project = _extract_tenant_project(env_ingress)
    if not existing_tenant or not existing_project:
        alt_tenant, alt_project = _extract_tenant_project(env_proc)
        existing_tenant = existing_tenant or alt_tenant
        existing_project = existing_project or alt_project
    if not existing_tenant or not existing_project:
        alt_tenant, alt_project = _extract_tenant_project(env_metrics)
        existing_tenant = existing_tenant or alt_tenant
        existing_project = existing_project or alt_project

    descriptor_tenant = _get_nested(assembly_data, "context", "tenant")
    descriptor_project = _get_nested(assembly_data, "context", "project")
    tenant_default = str(descriptor_tenant) if descriptor_tenant else existing_tenant or "default"
    project_default = str(descriptor_project) if descriptor_project else existing_project or "default"
    preset_tenant = os.getenv("KDCUBE_PRESET_TENANT", "").strip()
    preset_project = os.getenv("KDCUBE_PRESET_PROJECT", "").strip()
    if preset_tenant and preset_project and not force_prompt:
        tenant = preset_tenant
        project = preset_project
    elif default_local_bootstrap_mode and not force_prompt:
        tenant = tenant_default
        project = project_default
    else:
        tenant = ask(console, "Tenant ID", default=tenant_default)
        project = ask(console, "Project name", default=project_default)
    if is_placeholder(tenant):
        tenant = "default"
    if is_placeholder(project):
        project = "default"
    _set_nested(assembly_data, ["context", "tenant"], tenant)
    _set_nested(assembly_data, ["context", "project"], project)
    for env in (env_ingress, env_proc, env_metrics):
        patch_gateway_config_json(env, tenant, project)
    patch_gateway_descriptor_file(ctx.config_dir, tenant, project)
    if is_placeholder(env_pg.entries.get("TENANT_ID", (None, None))[1]) or is_default_tenant_project(
        env_pg.entries.get("TENANT_ID", (None, None))[1]
    ):
        update_env_value(env_pg, "TENANT_ID", tenant)
    if is_placeholder(env_pg.entries.get("PROJECT_ID", (None, None))[1]) or is_default_tenant_project(
        env_pg.entries.get("PROJECT_ID", (None, None))[1]
    ):
        update_env_value(env_pg, "PROJECT_ID", project)
    _autosave()

    secrets_provider = normalize_secrets_provider(
        _get_nested(assembly_data, "secrets", "provider"),
        default="secrets-service",
    )
    _set_nested(assembly_data, ["secrets", "provider"], secrets_provider)
    from .host_vault import materialize_service_url

    materialize_service_url(assembly_data)
    for env in (env_main, env_ingress, env_proc, env_metrics):
        for key in ("SECRETS_PROVIDER", "SECRETS_URL", *RUNTIME_PROJECTION_KEYS):
            remove_env_key(env, key)
    if secrets_provider == "secrets-file":
        for env in (env_ingress, env_proc, env_metrics):
            update_env_value(env, "GLOBAL_SECRETS_YAML", "file:///config/secrets.yaml")
            update_env_value(env, "BUNDLE_SECRETS_YAML", "file:///config/bundles.secrets.yaml")
    if secrets_provider == "secrets-service":
        # Ensure proc can set secrets (bundle secrets admin flow).
        proc_admin = env_proc.entries.get("SECRETS_ADMIN_TOKEN", (None, None))[1]
        if is_placeholder(proc_admin) or not (proc_admin or "").strip():
            update_env_value(env_proc, "SECRETS_ADMIN_TOKEN", "${SECRETS_ADMIN_TOKEN}")
    try:
        host_vault_config = host_vault_config_from_assembly(assembly_data)
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Invalid host-vault descriptor configuration: {exc}") from exc
    _set_nested(
        assembly_data,
        ["secrets", "service", "backend"],
        host_vault_config.backend,
    )
    for key, value in host_vault_compose_environment(host_vault_config).items():
        update_env_value(env_main, key, value)
    update_if_placeholder(env_ingress, "LINK_PREVIEW_ENABLED", "0")

    # Auth provider selection
    existing_auth = env_ingress.entries.get("AUTH_PROVIDER", (None, None))[1] or env_proc.entries.get("AUTH_PROVIDER", (None, None))[1]
    auth_descriptor: Dict[str, Any] = {}
    if isinstance(release_descriptor, dict):
        raw_auth = release_descriptor.get("auth")
        if isinstance(raw_auth, dict):
            auth_descriptor = raw_auth
    descriptor_auth_type = (auth_descriptor.get("type") or "").strip().lower()
    auth_options = ["bundle", "cognito", "simple", "delegated"]
    auth_option_labels = {
        "bundle": "Application-hosted login (recommended)",
        "cognito": "cognito",
        "simple": "simple",
        "delegated": "delegated",
    }
    if descriptor_auth_type in auth_options:
        default_auth = descriptor_auth_type
    else:
        default_auth = "cognito" if (existing_auth or "").strip().lower() == "cognito" else "simple"
    current_proxy_cfg = env_main.entries.get("NGINX_PROXY_RUNTIME_CONFIG_PATH", (None, None))[1] or ""
    if descriptor_auth_type not in auth_options and "delegated" in current_proxy_cfg:
        default_auth = "delegated"
    # The shipped descriptor and the fresh-install picker both select server-side
    # login by default. Keep the picker recommendation for older staged defaults, while an
    # explicit user descriptor or --auth-type choice remains authoritative via default_auth.
    recommend_bundle_auth = os.getenv("KDCUBE_RECOMMEND_BUNDLE_AUTH", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    interactive_default_auth = default_auth
    if (
        recommend_bundle_auth
        and descriptor_auth_type not in ("cognito", "delegated")
        and (existing_auth or "").strip().lower() != "cognito"
        and "delegated" not in current_proxy_cfg
    ):
        interactive_default_auth = "bundle"
    if default_local_bootstrap_mode and not force_prompt:
        auth_choice = default_auth
    else:
        console.print("[bold]Authentication[/bold]")
        # Delegated is not offered as a new interactive choice. It stays selectable only
        # when it is already the configured mode, so a delegated runtime is preserved.
        picker_options = [
            opt for opt in auth_options
            if opt != "delegated" or interactive_default_auth == "delegated"
        ]
        display_options = [auth_option_labels[opt] for opt in picker_options]
        picker_default = interactive_default_auth if interactive_default_auth in picker_options else "cognito"
        selected_label = select_option(
            console,
            "Auth type",
            options=display_options,
            default_index=picker_options.index(picker_default),
        )
        auth_choice = picker_options[display_options.index(selected_label)]
    auth_mode = auth_choice
    _set_nested(assembly_data, ["auth", "type"], auth_mode)
    _set_nested(
        assembly_data,
        ["auth", "proxy_login", "enabled"],
        auth_mode == "delegated",
    )
    if auth_choice == "simple":
        auth_provider = "simple"
    elif auth_choice == "bundle":
        auth_provider = "bundle"
    else:
        auth_provider = "cognito"
    # Bundle login is resolved through Connection Hub; simple/cognito set the
    # legacy process hint while those readers still consume it.
    auth_provider_env = "" if auth_provider == "bundle" else auth_provider
    update_env_value(env_ingress, "AUTH_PROVIDER", auth_provider_env)
    update_env_value(env_proc, "AUTH_PROVIDER", auth_provider_env)
    proxy_ssl_env = parse_bool(os.getenv("KDCUBE_PROXY_SSL"))
    proxy_ssl_descriptor = parse_bool(_get_nested(assembly_data, "proxy", "ssl"))
    proxy_ssl_enabled = proxy_ssl_env if proxy_ssl_env is not None else (proxy_ssl_descriptor or False)
    _set_nested(assembly_data, ["proxy", "ssl"], proxy_ssl_enabled)

    # Telegram companion host defaults; the bundle branch overrides them with the
    # server-side login's own host/connection-hub bundle ids.
    telegram_host_bundle_id = "workspace@2026-03-31-13-36"
    telegram_connection_hub_bundle_id = "connection-hub@1-0"

    if auth_provider == "bundle":
        # Server-side login: collect the environment-specific inputs, then
        # apply_bundle_auth writes the Workspace/Google topology.
        bundle_seed = auth_descriptor.get("bundle") if isinstance(auth_descriptor.get("bundle"), dict) else {}
        ch_ref = auth_descriptor.get("connection_hub") if isinstance(auth_descriptor.get("connection_hub"), dict) else {}

        provider = validate_bundle_auth_provider(console, str(bundle_seed.get("provider") or "google"))
        connection_hub_bundle_id = (
            str(ch_ref.get("bundle_id") or ch_ref.get("bundleId") or "").strip() or "connection-hub@1-0"
        )
        authority_id = (
            str(ch_ref.get("authority_id") or ch_ref.get("authorityId") or "").strip() or "kdcube.platform"
        )
        # The provider id is the bundle login lane key. It comes from the
        # bundle seed or the default, not from auth.connection_hub, whose provider_id
        # reflects whatever auth type is currently active (e.g. cognito).
        provider_id = (
            str(bundle_seed.get("provider_id") or bundle_seed.get("providerId") or "").strip()
            or "workspace_google_session"
        )
        host_bundle_id = str(bundle_seed.get("host_bundle_id") or "").strip() or "workspace@2026-03-31-13-36"

        existing_client_id, existing_admin_email = _bundle_login_existing_values(
            bundles_data, connection_hub_bundle_id, authority_id
        )

        console.print("[bold]Application-hosted login[/bold]")
        console.print(f"[dim]Application-hosted authentication provider: {provider}[/dim]")

        client_id = str(bundle_seed.get("client_id") or "").strip()
        if not client_id or force_prompt:
            client_id = ask(
                console,
                "Google OAuth client_id (Web application)",
                default=client_id or existing_client_id or None,
            )
        client_id = (client_id or "").strip()

        admin_email = str(bundle_seed.get("bootstrap_admin_email") or "").strip()
        if not admin_email or force_prompt:
            admin_email = ask(
                console,
                "Bootstrap admin email (verified Google email; blank to skip)",
                default=admin_email or existing_admin_email or "",
            )
        admin_email = (admin_email or "").strip()

        try:
            ttl_seconds = int(bundle_seed.get("session_ttl") or bundle_seed.get("ttl_seconds") or 43200)
        except (TypeError, ValueError):
            ttl_seconds = 43200

        apply_bundle_auth(
            assembly_data=assembly_data,
            bundles_data=bundles_data,
            env_targets=[env_main, env_ingress, env_proc],
            client_id=client_id,
            provider=provider,
            bootstrap_admin_email=admin_email,
            connection_hub_bundle_id=connection_hub_bundle_id,
            authority_id=authority_id,
            provider_id=provider_id,
            host_bundle_id=host_bundle_id,
            ttl_seconds=ttl_seconds,
        )
        telegram_host_bundle_id = host_bundle_id
        telegram_connection_hub_bundle_id = connection_hub_bundle_id

    if auth_provider == "cognito":
        def _pick(dct: Dict[str, Any], *keys: str) -> str:
            for key in keys:
                val = dct.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            return ""

        cognito_descriptor: Dict[str, Any] = {}
        raw_cognito = auth_descriptor.get("cognito") if auth_descriptor else None
        if isinstance(raw_cognito, dict):
            cognito_descriptor = dict(raw_cognito)
        registry_provider = _connection_hub_provider_config(assembly_data, bundles_data)
        registry_authenticator = (
            registry_provider.get("authenticator")
            if isinstance(registry_provider.get("authenticator"), dict)
            else {}
        )

        def _normalize_cognito_block(block: Dict[str, Any]) -> None:
            legacy_map = {
                "user_pool": "user_pool_id",
                "user_pool_name": "user_pool_id",
                "app_client": "app_client_id",
                "app_client_name": "app_client_id",
                "service_client": "service_client_id",
                "service_client_name": "service_client_id",
            }
            for legacy_key, canonical_key in legacy_map.items():
                legacy_val = block.get(legacy_key)
                canonical_val = block.get(canonical_key)
                if (not canonical_val or is_placeholder(str(canonical_val))) and legacy_val and not is_placeholder(str(legacy_val)):
                    block[canonical_key] = legacy_val
            for legacy_key in legacy_map:
                if legacy_key != legacy_map[legacy_key]:
                    block.pop(legacy_key, None)
            block.pop("client_secret", None)

        if cognito_descriptor:
            _normalize_cognito_block(cognito_descriptor)
        descriptor_region = _pick(cognito_descriptor, "region") or _pick(registry_authenticator, "region")
        descriptor_pool = _pick(cognito_descriptor, "user_pool_id") or _pick(registry_authenticator, "user_pool_id")
        descriptor_app = _pick(cognito_descriptor, "app_client_id") or _pick(registry_authenticator, "app_client_id")
        descriptor_service = _pick(cognito_descriptor, "service_client_id") or _pick(registry_authenticator, "service_client_id")
        registry_cookie = registry_authenticator.get("cookie") if isinstance(registry_authenticator.get("cookie"), dict) else {}
        id_token_header_name = (
            _pick(auth_descriptor, "id_token_header_name")
            or _pick(registry_authenticator, "id_token_header_name")
            or "X-ID-Token"
        )
        auth_token_cookie_name = (
            _pick(auth_descriptor, "auth_token_cookie_name")
            or _pick(registry_cookie, "auth_token_cookie_name")
            or "__Secure-LATC"
        )
        id_token_cookie_name = (
            _pick(auth_descriptor, "id_token_cookie_name")
            or _pick(registry_cookie, "id_token_cookie_name")
            or "__Secure-LITC"
        )
        masqueraded_token_cookie_name = (
            _pick(auth_descriptor, "masqueraded_token_cookie_name")
            or _pick(registry_cookie, "masqueraded_token_cookie_name")
            or "__Secure-LMTC"
        )
        jwks_cache_ttl = str(
            auth_descriptor.get("jwks_cache_ttl_seconds")
            or registry_authenticator.get("jwks_cache_ttl_seconds")
            or "86400"
        )
        for auth_env in (env_main, env_ingress, env_proc):
            update_env_value(auth_env, "ID_TOKEN_HEADER_NAME", id_token_header_name)
            update_env_value(auth_env, "AUTH_TOKEN_COOKIE_NAME", auth_token_cookie_name)
            update_env_value(auth_env, "ID_TOKEN_COOKIE_NAME", id_token_cookie_name)
            update_env_value(auth_env, "JWKS_CACHE_TTL_SECONDS", jwks_cache_ttl)
        _set_nested(assembly_data, ["auth", "id_token_header_name"], id_token_header_name)
        _set_nested(assembly_data, ["auth", "auth_token_cookie_name"], auth_token_cookie_name)
        _set_nested(assembly_data, ["auth", "id_token_cookie_name"], id_token_cookie_name)
        _set_nested(assembly_data, ["auth", "jwks_cache_ttl_seconds"], int(jwks_cache_ttl) if jwks_cache_ttl.isdigit() else jwks_cache_ttl)
        use_descriptor_auth = False
        if descriptor_region or descriptor_pool or descriptor_app or descriptor_service:
            use_descriptor_auth = ask_confirm(
                console,
                "Use Cognito settings from assembly descriptor?",
                default=True,
            )

        if auth_mode == "delegated":
            console.print("[dim]Delegated auth uses Cognito for token validation and proxylogin for delegation.[/dim]")
        cognito_region = env_ingress.entries.get("COGNITO_REGION", (None, None))[1]
        if use_descriptor_auth and descriptor_region and not is_placeholder(descriptor_region):
            cognito_region = descriptor_region
            update_env_value(env_ingress, "COGNITO_REGION", cognito_region)
            update_env_value(env_proc, "COGNITO_REGION", cognito_region)
        elif force_prompt or is_placeholder(cognito_region):
            cognito_region = ask(console, "COGNITO_REGION", default="eu-west-1")
        update_env_value(env_ingress, "COGNITO_REGION", cognito_region or "eu-west-1")
        update_env_value(env_proc, "COGNITO_REGION", cognito_region or "eu-west-1")
        _set_nested(assembly_data, ["auth", "cognito", "region"], cognito_region or "eu-west-1")

        for key in ("COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_SERVICE_CLIENT_ID"):
            current_val = env_ingress.entries.get(key, (None, None))[1]
            descriptor_applied = False
            if use_descriptor_auth:
                if key == "COGNITO_USER_POOL_ID" and descriptor_pool and not is_placeholder(descriptor_pool):
                    current_val = descriptor_pool
                    descriptor_applied = True
                elif key == "COGNITO_APP_CLIENT_ID" and descriptor_app and not is_placeholder(descriptor_app):
                    current_val = descriptor_app
                    descriptor_applied = True
                elif key == "COGNITO_SERVICE_CLIENT_ID" and descriptor_service and not is_placeholder(descriptor_service):
                    current_val = descriptor_service
                    descriptor_applied = True
            if (force_prompt and not descriptor_applied) or is_placeholder(current_val):
                current_val = ask(console, key, default=current_val or "")
            update_env_value(env_ingress, key, current_val or "")
            update_env_value(env_proc, key, current_val or "")
            if key == "COGNITO_USER_POOL_ID":
                _set_nested(assembly_data, ["auth", "cognito", "user_pool_id"], current_val or "")
            elif key == "COGNITO_APP_CLIENT_ID":
                _set_nested(assembly_data, ["auth", "cognito", "app_client_id"], current_val or "")
            elif key == "COGNITO_SERVICE_CLIENT_ID":
                _set_nested(assembly_data, ["auth", "cognito", "service_client_id"], current_val or "")

        registry_trusted_providers = auth_descriptor.get("providers")
        if not registry_trusted_providers and isinstance(cognito_descriptor.get("providers"), (list, dict)):
            registry_trusted_providers = cognito_descriptor.get("providers")
        if not registry_trusted_providers and isinstance(registry_authenticator.get("trusted_providers"), (list, dict)):
            registry_trusted_providers = registry_authenticator.get("trusted_providers")
        cognito_user_pool_id = env_ingress.entries.get("COGNITO_USER_POOL_ID", (None, None))[1] or ""
        cognito_app_client_id = env_ingress.entries.get("COGNITO_APP_CLIENT_ID", (None, None))[1] or ""
        cognito_service_client_id = env_ingress.entries.get("COGNITO_SERVICE_CLIENT_ID", (None, None))[1] or cognito_app_client_id
        _ensure_connection_hub_cognito_provider(
            bundles_data,
            region=cognito_region or "eu-west-1",
            user_pool_id=cognito_user_pool_id,
            app_client_id=cognito_app_client_id,
            service_client_id=cognito_service_client_id,
            providers=registry_trusted_providers,
            id_token_header_name=id_token_header_name,
            auth_token_cookie_name=auth_token_cookie_name,
            id_token_cookie_name=id_token_cookie_name,
            masqueraded_token_cookie_name=masqueraded_token_cookie_name,
            jwks_cache_ttl_seconds=int(jwks_cache_ttl) if jwks_cache_ttl.isdigit() else jwks_cache_ttl,
        )
        _set_nested(assembly_data, ["auth", "idp"], "cognito")
        _set_nested(
            assembly_data,
            ["auth", "connection_hub"],
            {
                "bundle_id": "connection-hub@1-0",
                "authority_id": "kdcube.platform",
                "provider_id": "cognito",
            },
        )
        _set_nested(
            assembly_data,
            ["auth", "authenticators", "connection_hub"],
            {"enabled": True, "app_id": "connection-hub@1-0", "operation": "request_authenticate"},
        )
        _prune_foreign_platform_login(
            bundles_data,
            connection_hub_bundle_id="connection-hub@1-0",
            authority_id="kdcube.platform",
            keep_provider_ids={_COGNITO_PLATFORM_PROVIDER_ID},
            keep_bootstrap_rules=False,
        )
        for legacy_path in (
            ["auth", "cognito"],
            ["auth", "providers"],
            ["auth", "id_token_header_name"],
            ["auth", "auth_token_cookie_name"],
            ["auth", "id_token_cookie_name"],
            ["auth", "masqueraded_token_cookie_name"],
            ["auth", "jwks_cache_ttl_seconds"],
            # The frontend derives authType from assembly.auth; drop the stale override.
            ["frontend", "config", "auth"],
        ):
            _delete_nested(assembly_data, legacy_path)

        proxy_client_secret = _secret_pick(("auth", "cognito", "client_secret"))
        if auth_mode == "delegated" and not proxy_client_secret:
            proxy_client_secret = ask(
                console,
                "COGNITO_CLIENT_SECRET (leave blank to skip)",
                default="",
            )
        if proxy_client_secret and not is_placeholder(proxy_client_secret):
            update_env_value(env_proxy, "COGNITO_CLIENTSECRET", proxy_client_secret)
            runtime_secrets["platform.auth.cognito.client_secret"] = proxy_client_secret
        elif auth_mode == "delegated":
            update_env_value(env_proxy, "COGNITO_CLIENTSECRET", "")

        proxy_client_id = env_proxy.entries.get("COGNITO_CLIENTID", (None, None))[1]
        if use_descriptor_auth and descriptor_app and not is_placeholder(descriptor_app):
            proxy_client_id = descriptor_app
        if is_placeholder(proxy_client_id):
            proxy_client_id = env_ingress.entries.get("COGNITO_APP_CLIENT_ID", (None, None))[1]
        if proxy_client_id:
            update_env_value(env_proxy, "COGNITO_CLIENTID", proxy_client_id)

        proxy_user_pool = env_proxy.entries.get("COGNITO_USERPOOLID", (None, None))[1]
        if use_descriptor_auth and descriptor_pool and not is_placeholder(descriptor_pool):
            proxy_user_pool = descriptor_pool
        if is_placeholder(proxy_user_pool):
            proxy_user_pool = env_ingress.entries.get("COGNITO_USER_POOL_ID", (None, None))[1]
        if proxy_user_pool:
            update_env_value(env_proxy, "COGNITO_USERPOOLID", proxy_user_pool)

        issuer_region = (cognito_region or "").strip()
        issuer_pool = (proxy_user_pool or "").strip()
        if issuer_region and issuer_pool:
            issuer = f"https://cognito-idp.{issuer_region}.amazonaws.com/{issuer_pool}"
            update_env_value(env_proxy, "COGNITO_JWKSISSUER", issuer)
            update_env_value(env_proxy, "COGNITO_JWKSSIGNINGKEYURL", f"{issuer}/.well-known/jwks.json")

        # Ensure legacy keys are removed from the assembly descriptor after normalization.
        auth_block = assembly_data.get("auth")
        if isinstance(auth_block, dict):
            cognito_block = auth_block.get("cognito")
            if isinstance(cognito_block, dict):
                _normalize_cognito_block(cognito_block)

        if auth_mode == "delegated":
            proxy_login_cfg: Dict[str, Any] = {}
            raw_proxy_login = _get_nested(assembly_data, "auth", "proxy_login")
            if isinstance(raw_proxy_login, dict):
                proxy_login_cfg = dict(raw_proxy_login)

            def _proxy_pick(*keys: str) -> str:
                for key in keys:
                    val = proxy_login_cfg.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                return ""

            domain_raw = _get_nested(assembly_data, "domain")
            proxy_domain = normalize_domain_host(domain_raw, keep_port=False) if isinstance(domain_raw, str) else ""
            has_explicit_domain = bool(proxy_domain)

            if not proxy_domain:
                ui_port = str(
                    _get_nested(assembly_data, "ports", "ui")
                    or env_main.entries.get("KDCUBE_UI_PORT", (None, None))[1]
                    or "5173"
                ).strip()
                if ui_port in ("80", "443"):
                    proxy_domain = "localhost"
                else:
                    proxy_domain = f"localhost:{ui_port}"

            def _apply_domain(value: str) -> str:
                if not value:
                    return value
                return value.replace("<YOUR_DOMAIN>", proxy_domain).replace("YOUR_DOMAIN", proxy_domain)

            keyprefix = _proxy_pick("redis_key_prefix") or env_proxy.entries.get("REDIS_KEYPREFIX", (None, None))[1] or "proxylogin:<TENANT>:<PROJECT>:"
            if "<TENANT>" in keyprefix or "<PROJECT>" in keyprefix:
                keyprefix = keyprefix.replace("<TENANT>", tenant).replace("<PROJECT>", project)
            update_env_value(env_proxy, "REDIS_KEYPREFIX", keyprefix)
            _set_nested(assembly_data, ["auth", "proxy_login", "redis_key_prefix"], keyprefix)

            if has_explicit_domain:
                # Keep the sample localhost line only as a commented example when a real DNS name is configured.
                comment_env_key(env_proxy, "TOKEN_COOKIES_DOMAIN", fallback_value="localhost")

            token_masq = proxy_login_cfg.get("token_masquerade")
            if token_masq is None:
                token_masq = proxy_login_cfg.get("token_mascarade")
            if token_masq is not None:
                update_env_value(env_proxy, "TOKEN_MASQUERADE", str(token_masq).lower())
                _set_nested(assembly_data, ["auth", "proxy_login", "token_masquerade"], token_masq)

            enforce_mfa = parse_bool(proxy_login_cfg.get("enforce_mfa"))
            if enforce_mfa is not None:
                update_env_value(env_proxy, "COGNITO_ENFORCEMFA", str(enforce_mfa).lower())
                _set_nested(assembly_data, ["auth", "proxy_login", "enforce_mfa"], enforce_mfa)

            reset_cfg = proxy_login_cfg.get("password_reset") if isinstance(proxy_login_cfg.get("password_reset"), dict) else {}
            reset_company = str(reset_cfg.get("company") or env_proxy.entries.get("PASSWORD_RESET_COMPANY", (None, None))[1] or "")
            reset_sender = str(reset_cfg.get("sender") or env_proxy.entries.get("PASSWORD_RESET_SENDER", (None, None))[1] or "")
            reset_template = str(reset_cfg.get("template_name") or env_proxy.entries.get("PASSWORD_RESET_TEMPLATENAME", (None, None))[1] or "")
            reset_redirect = str(reset_cfg.get("redirect_url") or env_proxy.entries.get("PASSWORD_RESET_REDIRECTURL", (None, None))[1] or "")
            reset_redirect = _apply_domain(reset_redirect)
            if reset_company:
                update_env_value(env_proxy, "PASSWORD_RESET_COMPANY", reset_company)
            if reset_sender:
                update_env_value(env_proxy, "PASSWORD_RESET_SENDER", reset_sender)
            if reset_template:
                update_env_value(env_proxy, "PASSWORD_RESET_TEMPLATENAME", reset_template)
            if reset_redirect:
                update_env_value(env_proxy, "PASSWORD_RESET_REDIRECTURL", reset_redirect)
            if any((reset_company, reset_sender, reset_template, reset_redirect)):
                if reset_company:
                    _set_nested(assembly_data, ["auth", "proxy_login", "password_reset", "company"], reset_company)
                if reset_sender:
                    _set_nested(assembly_data, ["auth", "proxy_login", "password_reset", "sender"], reset_sender)
                if reset_template:
                    _set_nested(assembly_data, ["auth", "proxy_login", "password_reset", "template_name"], reset_template)
                if reset_redirect:
                    _set_nested(assembly_data, ["auth", "proxy_login", "password_reset", "redirect_url"], reset_redirect)

            http_urlbase = _proxy_pick("http_urlbase") or env_proxy.entries.get("HTTP_URLBASE", (None, None))[1] or ""
            http_urlbase = _apply_domain(http_urlbase)
            if not http_urlbase:
                scheme = "https" if proxy_ssl_enabled else "http"
                http_urlbase = f"{scheme}://{proxy_domain}/auth"
            update_env_value(env_proxy, "HTTP_URLBASE", http_urlbase)
            _set_nested(assembly_data, ["auth", "proxy_login", "http_urlbase"], http_urlbase)

    if auth_provider == "simple":
        auth_block_simple = _get_nested(assembly_data, "auth")
        auth_block_simple = auth_block_simple if isinstance(auth_block_simple, dict) else {}
        registry_simple = _get_nested(
            bundles_data,
            "connection-hub@1-0",
            "config",
            "authority_registry",
            "authorities",
            "kdcube.platform",
            "providers",
            _SIMPLE_PLATFORM_PROVIDER_ID,
            "authenticator",
        )
        registry_simple = registry_simple if isinstance(registry_simple, dict) else {}
        registry_simple_cookie = (
            registry_simple.get("cookie") if isinstance(registry_simple.get("cookie"), dict) else {}
        )

        def _simple_pick(*candidates: object) -> str:
            for candidate in candidates:
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
            return ""

        _ensure_connection_hub_simple_provider(
            bundles_data,
            id_token_header_name=_simple_pick(
                auth_block_simple.get("id_token_header_name"),
                registry_simple.get("id_token_header_name"),
            )
            or "X-ID-Token",
            auth_token_cookie_name=_simple_pick(
                auth_block_simple.get("auth_token_cookie_name"),
                registry_simple_cookie.get("auth_token_cookie_name"),
            )
            or "__Secure-LATC",
            id_token_cookie_name=_simple_pick(
                auth_block_simple.get("id_token_cookie_name"),
                registry_simple_cookie.get("id_token_cookie_name"),
            )
            or "__Secure-LITC",
            masqueraded_token_cookie_name=_simple_pick(
                auth_block_simple.get("masqueraded_token_cookie_name"),
                registry_simple_cookie.get("masqueraded_token_cookie_name"),
            )
            or "__Secure-LMTC",
        )
        _set_nested(assembly_data, ["auth", "idp"], "simple")
        _set_nested(
            assembly_data,
            ["auth", "connection_hub"],
            {
                "bundle_id": "connection-hub@1-0",
                "authority_id": "kdcube.platform",
                "provider_id": _SIMPLE_PLATFORM_PROVIDER_ID,
            },
        )
        _set_nested(
            assembly_data,
            ["auth", "authenticators", "connection_hub"],
            {"enabled": True, "app_id": "connection-hub@1-0", "operation": "request_authenticate"},
        )
        _prune_foreign_platform_login(
            bundles_data,
            connection_hub_bundle_id="connection-hub@1-0",
            authority_id="kdcube.platform",
            keep_provider_ids={_SIMPLE_PLATFORM_PROVIDER_ID},
            keep_bootstrap_rules=False,
        )
        # The store path is pinned by the runtime, so per-service declarations are
        # dead config; drop them rather than leave a key that no longer applies.
        for service_name in _service_declared_idp_stores(
            _get_nested(assembly_data, "platform", "services")
        ):
            _delete_nested(assembly_data, ["platform", "services", service_name, "idp", "idp_db_path"])
        for legacy_path in (
            # Token transport now belongs to the Connection Hub provider, which was
            # seeded from these values above and is read ahead of the assembly.
            ["auth", "id_token_header_name"],
            ["auth", "auth_token_cookie_name"],
            ["auth", "id_token_cookie_name"],
            ["auth", "masqueraded_token_cookie_name"],
            # Cognito-only settings; the proxy_login inputs stay in .env.proxylogin,
            # which the delegated branch reads when reconciling back to that type.
            ["auth", "jwks_cache_ttl_seconds"],
            ["auth", "cognito"],
            ["auth", "providers"],
            ["auth", "proxy_login"],
        ):
            _delete_nested(assembly_data, legacy_path)
        _set_nested(assembly_data, ["auth", "proxy_login", "enabled"], False)
        # Write the browser auth block explicitly rather than letting the frontend
        # builder substitute a token that appears nowhere in the descriptor.
        _set_nested(assembly_data, ["frontend", "config", "auth", "authType"], "simple")
        _set_nested(
            assembly_data,
            ["frontend", "config", "auth", "token"],
            _simple_browser_token(assembly_data) or _SIMPLE_DEV_ADMIN_TOKEN,
        )

    # Optional Telegram companion, offered for every auth type. The browser login
    # origin is request-derived; the external HTTPS URL is only how Telegram reaches
    # the runtime. The telegram authority is independent of the platform login provider.
    telegram_bot_token = os.getenv("KDCUBE_TELEGRAM_BOT_TOKEN", "").strip()
    telegram_external_url = os.getenv("KDCUBE_TELEGRAM_EXTERNAL_HTTPS_URL", "").strip()
    telegram_wanted = parse_bool(os.getenv("KDCUBE_ENABLE_TELEGRAM", "")) is True
    if not telegram_wanted and not _noninteractive_enabled():
        telegram_wanted = ask_confirm(console, "Configure Telegram Companion now?", default=False)
    if telegram_wanted:
        if not telegram_bot_token:
            telegram_bot_token = ask(console, "Telegram bot token", default=None, secret=True).strip()
        if not telegram_external_url:
            telegram_external_url = ask(console, "Externally reachable HTTPS URL", default=None).strip()
        # The Mini App is served from this external origin; allow-list it so its
        # cross-origin WebSocket (Connection Hub link flow) and requests are accepted.
        if _ensure_cors_allow_origin(assembly_data, telegram_external_url):
            console.print(f"[dim]Added {_origin_from_url(telegram_external_url)} to cors.allow_origins.[/dim]")
        if configure_telegram_companion(
            console,
            bundles_data=bundles_data,
            bundles_secrets_data=bundles_secrets_data,
            tenant=tenant,
            project=project,
            bot_token=telegram_bot_token,
            external_https_url=telegram_external_url,
            host_bundle_id=telegram_host_bundle_id,
            connection_hub_bundle_id=telegram_connection_hub_bundle_id,
        ):
            try:
                save_release_descriptor(
                    (ctx.config_dir / "bundles.secrets.yaml").resolve(), bundles_secrets_data
                )
            except Exception as exc:
                console.print(f"[yellow]Telegram companion: failed to persist bundle secrets: {exc}[/yellow]")

    _autosave()

    aws_region = _get_nested(assembly_data, "aws", "aws_region")
    if aws_region is None:
        aws_region = _get_nested(assembly_data, "aws", "region")
    aws_profile = _get_nested(assembly_data, "aws", "aws_profile")
    if aws_profile is None:
        aws_profile = _get_nested(assembly_data, "aws", "profile")
    aws_sdk_load_config = _get_nested(assembly_data, "aws", "aws_sdk_load_config")
    aws_ec2_metadata_disabled = _get_nested(assembly_data, "aws", "aws_ec2_metadata_disabled")
    aws_no_proxy = _get_nested(assembly_data, "aws", "no_proxy")
    aws_ec2_flag = _get_nested(assembly_data, "aws", "ec2")
    aws_region_val = aws_region.strip() if isinstance(aws_region, str) else ""
    aws_profile_val = aws_profile.strip() if isinstance(aws_profile, str) else ""
    aws_no_proxy_val = aws_no_proxy.strip() if isinstance(aws_no_proxy, str) else ""
    aws_ec2_enabled = parse_bool(str(aws_ec2_flag)) if aws_ec2_flag is not None else False
    aws_sdk_load_config_enabled = (
        parse_bool(str(aws_sdk_load_config)) if aws_sdk_load_config is not None else aws_ec2_enabled
    )
    aws_ec2_metadata_disabled_val = (
        str(aws_ec2_metadata_disabled).strip().lower()
        if aws_ec2_metadata_disabled is not None
        else ("false" if aws_ec2_enabled else "")
    )
    if aws_region_val:
        update_env_value(env_ingress, "AWS_REGION", aws_region_val)
        update_env_value(env_ingress, "AWS_DEFAULT_REGION", aws_region_val)
        update_env_value(env_proc, "AWS_REGION", aws_region_val)
        update_env_value(env_proc, "AWS_DEFAULT_REGION", aws_region_val)
        update_env_value(env_metrics, "AWS_REGION", aws_region_val)
        update_env_value(env_metrics, "AWS_DEFAULT_REGION", aws_region_val)
        update_env_value(env_proxy, "AWS_REGION", aws_region_val)
        update_env_value(env_proxy, "AWS_DEFAULT_REGION", aws_region_val)
    if aws_profile_val:
        update_env_value(env_ingress, "AWS_PROFILE", aws_profile_val)
        update_env_value(env_proc, "AWS_PROFILE", aws_profile_val)
        update_env_value(env_metrics, "AWS_PROFILE", aws_profile_val)
        update_env_value(env_proxy, "AWS_PROFILE", aws_profile_val)

    if aws_sdk_load_config_enabled:
        update_env_value(env_ingress, "AWS_SDK_LOAD_CONFIG", "1")
        update_env_value(env_proc, "AWS_SDK_LOAD_CONFIG", "1")
        update_env_value(env_metrics, "AWS_SDK_LOAD_CONFIG", "1")
        update_env_value(env_proxy, "AWS_SDK_LOAD_CONFIG", "1")
    if aws_ec2_metadata_disabled_val:
        update_env_value(env_ingress, "AWS_EC2_METADATA_DISABLED", aws_ec2_metadata_disabled_val)
        update_env_value(env_proc, "AWS_EC2_METADATA_DISABLED", aws_ec2_metadata_disabled_val)
        update_env_value(env_metrics, "AWS_EC2_METADATA_DISABLED", aws_ec2_metadata_disabled_val)
        update_env_value(env_proxy, "AWS_EC2_METADATA_DISABLED", aws_ec2_metadata_disabled_val)
    if aws_no_proxy_val:
        update_env_value(env_ingress, "NO_PROXY", aws_no_proxy_val)
        update_env_value(env_proc, "NO_PROXY", aws_no_proxy_val)
        update_env_value(env_metrics, "NO_PROXY", aws_no_proxy_val)
        update_env_value(env_proxy, "NO_PROXY", aws_no_proxy_val)


    pg_user = env_pg.entries.get("POSTGRES_USER", (None, None))[1]
    pg_user_from_assembly = _get_nested(assembly_data, "infra", "postgres", "user")
    pg_db_from_assembly = _get_nested(assembly_data, "infra", "postgres", "database")
    pg_pass_from_assembly = _get_nested(assembly_data, "infra", "postgres", "password")
    pg_pass_from_secrets = _secret_pick(("infra", "postgres", "password"), ("postgres_password",))
    pg_host_from_assembly = _get_nested(assembly_data, "infra", "postgres", "host")
    pg_port_from_assembly = _get_nested(assembly_data, "infra", "postgres", "port")
    pg_ssl_from_assembly = _get_nested(assembly_data, "infra", "postgres", "ssl")
    has_pg_descriptor = bool(
        (pg_user_from_assembly and not is_placeholder(str(pg_user_from_assembly)))
        or (pg_db_from_assembly and not is_placeholder(str(pg_db_from_assembly)))
        or (pg_pass_from_assembly and not is_placeholder(str(pg_pass_from_assembly)))
        or (pg_host_from_assembly and not is_placeholder(str(pg_host_from_assembly)))
        or (pg_port_from_assembly and not is_placeholder(str(pg_port_from_assembly)))
        or pg_ssl_from_assembly is not None
    )
    use_pg_secret = bool(pg_pass_from_secrets) if descriptor_workspace_mode else False
    if pg_pass_from_secrets and not descriptor_workspace_mode:
        use_pg_secret = ask_confirm(console, "Use Postgres password from secrets descriptor?", default=True)
    use_pg_descriptor = False
    if assembly_path and has_pg_descriptor:
        if descriptor_workspace_mode or use_pg_secret:
            use_pg_descriptor = True
        else:
            use_pg_descriptor = ask_confirm(console, "Use Postgres settings from assembly descriptor?", default=True)

    if use_pg_descriptor:
        if pg_user_from_assembly and not is_placeholder(str(pg_user_from_assembly)):
            update_env_value(env_pg, "POSTGRES_USER", str(pg_user_from_assembly))
            update_env_value(env_main, "POSTGRES_USER", str(pg_user_from_assembly))
        if pg_db_from_assembly and not is_placeholder(str(pg_db_from_assembly)):
            update_env_value(env_pg, "POSTGRES_DATABASE", str(pg_db_from_assembly))
        if pg_pass_from_assembly and not is_placeholder(str(pg_pass_from_assembly)) and not use_pg_secret:
            update_env_value(env_pg, "POSTGRES_PASSWORD", str(pg_pass_from_assembly))
            update_env_value(env_main, "POSTGRES_PASSWORD", str(pg_pass_from_assembly))
        if pg_host_from_assembly and not is_placeholder(str(pg_host_from_assembly)):
            update_env_value(env_ingress, "POSTGRES_HOST", str(pg_host_from_assembly))
            update_env_value(env_proc, "POSTGRES_HOST", str(pg_host_from_assembly))
        if pg_port_from_assembly and not is_placeholder(str(pg_port_from_assembly)):
            update_env_value(env_pg, "POSTGRES_PORT", str(pg_port_from_assembly))
        if pg_ssl_from_assembly is not None:
            update_env_value(env_ingress, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())
            update_env_value(env_proc, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())
            update_env_value(env_pg, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())

    pg_user = env_pg.entries.get("POSTGRES_USER", (None, None))[1]
    if force_prompt or is_placeholder(pg_user):
        pg_user_default = (
            str(pg_user_from_assembly)
            if pg_user_from_assembly and not is_placeholder(str(pg_user_from_assembly))
            else (pg_user if not is_placeholder(pg_user) else "postgres")
        )
        if default_local_bootstrap_mode and not force_prompt:
            pg_user = pg_user_default
        else:
            pg_user = ask(console, "Postgres user", default=pg_user_default)
        update_env_value(env_pg, "POSTGRES_USER", pg_user)
    if force_prompt:
        update_env_value(env_ingress, "POSTGRES_USER", pg_user or "postgres")
        update_env_value(env_proc, "POSTGRES_USER", pg_user or "postgres")
        if use_pg_descriptor:
            update_env_value(env_main, "POSTGRES_USER", pg_user or "postgres")
    else:
        _set_env(env_ingress, "POSTGRES_USER", pg_user or "postgres")
        _set_env(env_proc, "POSTGRES_USER", pg_user or "postgres")
        if use_pg_descriptor:
            update_env_value(env_main, "POSTGRES_USER", pg_user or "postgres")

    # If .env.postgres.setup is empty, fall back to .env values
    if use_pg_secret and pg_pass_from_secrets:
        update_env_value(env_pg, "POSTGRES_PASSWORD", pg_pass_from_secrets)
    pg_pass_env = env_pg.entries.get("POSTGRES_PASSWORD", (None, None))[1]
    if is_placeholder(pg_pass_env):
        fallback_pg = env_main.entries.get("POSTGRES_PASSWORD", (None, None))[1]
        if is_placeholder(fallback_pg):
            fallback_pg = env_main.entries.get("PGPASSWORD", (None, None))[1]
        if not is_placeholder(fallback_pg):
            update_env_value(env_pg, "POSTGRES_PASSWORD", fallback_pg)
    if (not use_pg_secret) and is_placeholder(env_pg.entries.get("POSTGRES_PASSWORD", (None, None))[1]) and pg_pass_from_assembly:
        update_env_value(env_pg, "POSTGRES_PASSWORD", str(pg_pass_from_assembly))

    if use_pg_secret and pg_pass_from_secrets:
        pg_pass = pg_pass_from_secrets
    else:
        current_pass = env_pg.entries.get("POSTGRES_PASSWORD", (None, None))[1]
        if is_placeholder(current_pass):
            current_pass = None
        if current_pass and current_pass.strip().lower() == DEFAULT_PG_PASSWORD:
            current_pass = None
        if default_local_bootstrap_mode and not force_prompt:
            pg_pass = current_pass or (
                str(pg_pass_from_assembly)
                if pg_pass_from_assembly and not is_placeholder(str(pg_pass_from_assembly))
                else DEFAULT_PG_PASSWORD
            )
        else:
            if current_pass:
                options = ["Use existing password", "Unset (no password)", "Enter new password"]
                default_index = 0
            else:
                options = [f"Use default password ({DEFAULT_PG_PASSWORD})", "Unset (no password)", "Enter new password"]
                default_index = 0
            choice = select_option(console, "Postgres password", options, default_index)
            if choice.startswith("Use existing") and current_pass:
                pg_pass = current_pass
            elif choice.startswith("Use default"):
                pg_pass = DEFAULT_PG_PASSWORD
            elif choice.startswith("Unset"):
                pg_pass = ""
            else:
                pg_pass = prompt_secret_value(
                    console,
                    "Postgres password",
                    required=True,
                    current=current_pass,
                    force_prompt=True,
                ) or ""
        update_env_value(env_pg, "POSTGRES_PASSWORD", pg_pass)
    if not pg_pass:
        pg_pass = env_pg.entries.get("POSTGRES_PASSWORD", (None, None))[1] or ""
        if not pg_pass and pg_pass_from_assembly:
            pg_pass = str(pg_pass_from_assembly)
    if use_pg_descriptor and pg_pass:
        update_env_value(env_main, "POSTGRES_PASSWORD", pg_pass)
    if force_prompt:
        update_env_value(env_ingress, "POSTGRES_PASSWORD", pg_pass or "postgres")
        update_env_value(env_proc, "POSTGRES_PASSWORD", pg_pass or "postgres")
    else:
        _set_env(env_ingress, "POSTGRES_PASSWORD", pg_pass or "postgres")
        _set_env(env_proc, "POSTGRES_PASSWORD", pg_pass or "postgres")

    pg_db = env_pg.entries.get("POSTGRES_DATABASE", (None, None))[1]
    if force_prompt or is_placeholder(pg_db):
        pg_db_default = (
            str(pg_db_from_assembly)
            if pg_db_from_assembly and not is_placeholder(str(pg_db_from_assembly))
            else (pg_db if not is_placeholder(pg_db) else "kdcube")
        )
        if default_local_bootstrap_mode and not force_prompt:
            pg_db = pg_db_default
        else:
            pg_db = ask(console, "Postgres database", default=pg_db_default)
        update_env_value(env_pg, "POSTGRES_DATABASE", pg_db)
    if force_prompt:
        update_env_value(env_ingress, "POSTGRES_DATABASE", pg_db or "kdcube")
        update_env_value(env_proc, "POSTGRES_DATABASE", pg_db or "kdcube")
        update_env_value(env_main, "PGUSER", pg_user or "postgres")
        update_env_value(env_main, "PGPASSWORD", pg_pass or "postgres")
        update_env_value(env_main, "PGDATABASE", pg_db or "kdcube")
    else:
        _set_env(env_ingress, "POSTGRES_DATABASE", pg_db or "kdcube")
        _set_env(env_proc, "POSTGRES_DATABASE", pg_db or "kdcube")
        _set_env(env_main, "PGUSER", pg_user or "postgres")
        _set_env(env_main, "PGPASSWORD", pg_pass or "postgres")
        _set_env(env_main, "PGDATABASE", pg_db or "kdcube")

    _set_nested(assembly_data, ["infra", "postgres", "user"], pg_user or "postgres")
    if not use_pg_secret:
        _set_nested(assembly_data, ["infra", "postgres", "password"], pg_pass or "")
    _set_nested(assembly_data, ["infra", "postgres", "database"], pg_db or "kdcube")

    redis_pass_from_assembly = _get_nested(assembly_data, "infra", "redis", "password")
    redis_pass_from_secrets = _secret_pick(("infra", "redis", "password"), ("redis_password",))
    redis_secret_declared, redis_pass_raw_from_secrets = _secret_raw(
        ("infra", "redis", "password"),
        "redis_password",
    )
    redis_host_from_assembly = _get_nested(assembly_data, "infra", "redis", "host")
    redis_port_from_assembly = _get_nested(assembly_data, "infra", "redis", "port")
    has_redis_descriptor = bool(
        _has_nested(assembly_data, "infra", "redis", "password")
        or (redis_host_from_assembly and not is_placeholder(str(redis_host_from_assembly)))
        or (redis_port_from_assembly and not is_placeholder(str(redis_port_from_assembly)))
    )
    use_redis_secret = bool(redis_secret_declared) if descriptor_workspace_mode else False
    if redis_secret_declared and not descriptor_workspace_mode:
        use_redis_secret = ask_confirm(console, "Use Redis password from secrets descriptor?", default=True)

    use_redis_descriptor = False
    if assembly_path and has_redis_descriptor:
        if descriptor_workspace_mode or use_redis_secret:
            use_redis_descriptor = True
        else:
            use_redis_descriptor = ask_confirm(console, "Use Redis settings from assembly descriptor?", default=True)

    if use_redis_descriptor:
        if _has_nested(assembly_data, "infra", "redis", "password") and not use_redis_secret:
            if redis_pass_from_assembly is not None and str(redis_pass_from_assembly).strip():
                update_env_value(env_main, "REDIS_PASSWORD", str(redis_pass_from_assembly))
        if redis_host_from_assembly and not is_placeholder(str(redis_host_from_assembly)):
            update_env_value(env_ingress, "REDIS_HOST", str(redis_host_from_assembly))
            update_env_value(env_proc, "REDIS_HOST", str(redis_host_from_assembly))
            update_env_value(env_metrics, "REDIS_HOST", str(redis_host_from_assembly))
        if redis_port_from_assembly and not is_placeholder(str(redis_port_from_assembly)):
            update_env_value(env_ingress, "REDIS_PORT", str(redis_port_from_assembly))
            update_env_value(env_proc, "REDIS_PORT", str(redis_port_from_assembly))
            update_env_value(env_metrics, "REDIS_PORT", str(redis_port_from_assembly))

    apply_redis_save(env_main, _get_nested(assembly_data, "infra", "redis", "save"))

    if use_redis_secret:
        if redis_pass_raw_from_secrets is None:
            update_env_value(env_main, "REDIS_PASSWORD", "")
        else:
            redis_secret_value = str(redis_pass_raw_from_secrets).strip()
            if not redis_secret_value or is_placeholder(redis_secret_value):
                redis_secret_value = ""
            update_env_value(env_main, "REDIS_PASSWORD", redis_secret_value)
    if (not use_redis_secret) and is_placeholder(env_main.entries.get("REDIS_PASSWORD", (None, None))[1]) and redis_pass_from_assembly:
        update_env_value(env_main, "REDIS_PASSWORD", str(redis_pass_from_assembly))

    if use_redis_secret:
        if redis_pass_raw_from_secrets is None:
            redis_pass = ""
        else:
            redis_pass = str(redis_pass_raw_from_secrets).strip()
            if not redis_pass or is_placeholder(redis_pass):
                redis_pass = ""
    elif use_redis_descriptor and _has_nested(assembly_data, "infra", "redis", "password"):
        if redis_pass_from_assembly is None or str(redis_pass_from_assembly).strip() == "":
            redis_pass = ""
        else:
            redis_pass = env_main.entries.get("REDIS_PASSWORD", (None, None))[1]
            if is_placeholder(redis_pass):
                redis_pass = str(redis_pass_from_assembly)
            redis_pass = redis_pass or ""
    else:
        current_pass = env_main.entries.get("REDIS_PASSWORD", (None, None))[1]
        if is_placeholder(current_pass):
            current_pass = None
        if current_pass and current_pass.strip().lower() == DEFAULT_REDIS_PASSWORD:
            current_pass = None
        if default_local_bootstrap_mode and not force_prompt:
            redis_pass = current_pass or (
                str(redis_pass_from_assembly)
                if redis_pass_from_assembly and not is_placeholder(str(redis_pass_from_assembly))
                else DEFAULT_REDIS_PASSWORD
            )
        else:
            if current_pass:
                options = ["Use existing password", "Unset (no password)", "Enter new password"]
                default_index = 0
            else:
                options = [f"Use default password ({DEFAULT_REDIS_PASSWORD})", "Unset (no password)", "Enter new password"]
                default_index = 0
            choice = select_option(console, "Redis password", options, default_index)
            if choice.startswith("Use existing") and current_pass:
                redis_pass = current_pass
            elif choice.startswith("Use default"):
                redis_pass = DEFAULT_REDIS_PASSWORD
            elif choice.startswith("Unset"):
                redis_pass = ""
            else:
                redis_pass = prompt_secret_value(
                    console,
                    "Redis password",
                    required=False,
                    current=current_pass,
                    force_prompt=True,
                ) or ""
        update_env_value(env_main, "REDIS_PASSWORD", redis_pass)

    redis_host = (
        env_ingress.entries.get("REDIS_HOST", (None, None))[1]
        or env_proc.entries.get("REDIS_HOST", (None, None))[1]
        or str(redis_host_from_assembly or "redis")
    )
    redis_host = normalize_docker_host(console, redis_host, "Redis")
    redis_port = (
        env_ingress.entries.get("REDIS_PORT", (None, None))[1]
        or env_proc.entries.get("REDIS_PORT", (None, None))[1]
        or str(redis_port_from_assembly or "6379")
    )
    if redis_pass:
        redis_url = f"redis://:{redis_pass}@{redis_host}:{redis_port}/0"
    else:
        redis_url = f"redis://{redis_host}:{redis_port}/0"

    if force_prompt:
        update_env_value(env_ingress, "REDIS_PASSWORD", redis_pass)
        update_env_value(env_proc, "REDIS_PASSWORD", redis_pass)
        update_env_value(env_metrics, "REDIS_PASSWORD", redis_pass)
        update_env_value(env_ingress, "REDIS_URL", redis_url)
        update_env_value(env_proc, "REDIS_URL", redis_url)
        update_env_value(env_metrics, "REDIS_URL", redis_url)
        update_env_value(env_proxy, "REDIS_URL", redis_url)
    else:
        _set_env(env_ingress, "REDIS_PASSWORD", redis_pass)
        _set_env(env_proc, "REDIS_PASSWORD", redis_pass)
        _set_env(env_metrics, "REDIS_PASSWORD", redis_pass)
        _set_env(env_ingress, "REDIS_URL", redis_url)
        _set_env(env_proc, "REDIS_URL", redis_url)
        _set_env(env_metrics, "REDIS_URL", redis_url)
        _set_env(env_proxy, "REDIS_URL", redis_url)

    if not use_redis_secret:
        if redis_pass and str(redis_pass).strip():
            _set_nested(assembly_data, ["infra", "redis", "password"], redis_pass)
        else:
            _delete_nested(assembly_data, ["infra", "redis", "password"])
    _set_nested(assembly_data, ["infra", "redis", "host"], redis_host)
    _set_nested(assembly_data, ["infra", "redis", "port"], str(redis_port))

    if is_placeholder(env_ingress.entries.get("POSTGRES_HOST", (None, None))[1]):
        update_env_value(env_ingress, "POSTGRES_HOST", "postgres-db")
    if is_placeholder(env_proc.entries.get("POSTGRES_HOST", (None, None))[1]):
        update_env_value(env_proc, "POSTGRES_HOST", "postgres-db")

    pg_host_val = env_ingress.entries.get("POSTGRES_HOST", (None, None))[1] or "postgres-db"
    pg_host_val = normalize_docker_host(console, pg_host_val, "Postgres")
    pg_port_val = env_pg.entries.get("POSTGRES_PORT", (None, None))[1] or env_main.entries.get("POSTGRES_PORT", (None, None))[1] or "5432"
    update_env_value(env_pg, "POSTGRES_HOST", pg_host_val)
    update_env_value(env_pg, "POSTGRES_PORT", str(pg_port_val))
    if assembly_path:
        update_env_value(env_ingress, "POSTGRES_HOST", pg_host_val)
        update_env_value(env_proc, "POSTGRES_HOST", pg_host_val)
    if pg_ssl_from_assembly is not None and assembly_path:
        update_env_value(env_ingress, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())
        update_env_value(env_proc, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())
        update_env_value(env_pg, "POSTGRES_SSL", str(pg_ssl_from_assembly).lower())
    _set_nested(assembly_data, ["infra", "postgres", "host"], pg_host_val)
    _set_nested(assembly_data, ["infra", "postgres", "port"], str(pg_port_val))
    if pg_ssl_from_assembly is not None:
        _set_nested(assembly_data, ["infra", "postgres", "ssl"], bool(pg_ssl_from_assembly))
    _autosave()

    openai_from_secrets = _secret_pick(
        ("services", "openai", "api_key"),
        ("openai_api_key",),
        ("openai", "api_key"),
        ("providers", "openai", "api_key"),
    )
    anthropic_from_secrets = _secret_pick(
        ("services", "anthropic", "api_key"),
        ("anthropic_api_key",),
        ("anthropic", "api_key"),
        ("providers", "anthropic", "api_key"),
    )
    brave_from_secrets = _secret_pick(
        ("services", "brave", "api_key"),
        ("brave_api_key",),
        ("brave", "api_key"),
        ("search", "brave_api_key"),
    )
    openrouter_from_secrets = _secret_pick(
        ("services", "openrouter", "api_key"),
        ("openrouter_api_key",),
    )
    google_from_secrets = _secret_pick(
        ("services", "google", "api_key"),
        ("google_api_key",),
        ("gemini_api_key",),
    )
    huggingface_from_secrets = _secret_pick(
        ("services", "huggingface", "api_key"),
        ("hugging_face_api_key",),
        ("huggingface_api_key",),
        ("hugging_face_key",),
    )
    aws_access_key_from_secrets = _secret_pick(
        ("aws", "access_key_id"),
        ("aws_access_key_id",),
    )
    aws_secret_key_from_secrets = _secret_pick(
        ("aws", "secret_access_key"),
        ("aws_secret_access_key",),
    )
    stripe_secret_from_secrets = _secret_pick(
        ("services", "stripe", "secret_key"),
        ("stripe_secret_key",),
    )
    stripe_webhook_from_secrets = _secret_pick(
        ("services", "stripe", "webhook_secret"),
        ("stripe_webhook_secret",),
    )
    claude_code_from_secrets = _secret_pick(
        ("services", "anthropic", "claude_code_key"),
        ("anthropic_claude_code_key",),
        ("claude_code_key",),
    )
    federated_token_secret = _secret_pick(("services", "federated_token", "secret"))
    if not federated_token_secret:
        federated_token_secret = secrets.token_urlsafe(32)
        _set_nested(
            secrets_root,
            ["platform", "services", "federated_token", "secret"],
            federated_token_secret,
        )
    runtime_secrets["platform.services.federated_token.secret"] = federated_token_secret
    session_token_secret = _secret_pick(("services", "session_token", "secret"))
    if not session_token_secret:
        session_token_secret = secrets.token_urlsafe(32)
        _set_nested(
            secrets_root,
            ["platform", "services", "session_token", "secret"],
            session_token_secret,
        )
    runtime_secrets["platform.services.session_token.secret"] = session_token_secret
    openai_key = prompt_secret_value(
        console,
        "OpenAI API key",
        required=False,
        current=openai_from_secrets or env_proc.entries.get("OPENAI_API_KEY", (None, None))[1],
        force_prompt=force_prompt,
    )
    anthropic_key = prompt_secret_value(
        console,
        "Anthropic API key",
        required=False,
        current=anthropic_from_secrets or env_proc.entries.get("ANTHROPIC_API_KEY", (None, None))[1],
        force_prompt=force_prompt,
    )
    if openai_key:
        runtime_secrets["platform.services.openai.api_key"] = openai_key
    if anthropic_key:
        runtime_secrets["platform.services.anthropic.api_key"] = anthropic_key
    if brave_from_secrets:
        runtime_secrets["platform.services.brave.api_key"] = brave_from_secrets
    if openrouter_from_secrets:
        runtime_secrets["platform.services.openrouter.api_key"] = openrouter_from_secrets
    if google_from_secrets:
        runtime_secrets["platform.services.google.api_key"] = google_from_secrets
    if huggingface_from_secrets:
        runtime_secrets["platform.services.huggingface.api_key"] = huggingface_from_secrets
    if aws_access_key_from_secrets:
        runtime_secrets["platform.aws.access_key_id"] = aws_access_key_from_secrets
        update_env_value(env_proxy, "AWS_ACCESS_KEY_ID", aws_access_key_from_secrets)
    if aws_secret_key_from_secrets:
        runtime_secrets["platform.aws.secret_access_key"] = aws_secret_key_from_secrets
        update_env_value(env_proxy, "AWS_SECRET_ACCESS_KEY", aws_secret_key_from_secrets)
    if stripe_secret_from_secrets:
        runtime_secrets["platform.services.stripe.secret_key"] = stripe_secret_from_secrets
    if stripe_webhook_from_secrets:
        runtime_secrets["platform.services.stripe.webhook_secret"] = stripe_webhook_from_secrets
    if claude_code_from_secrets:
        runtime_secrets["platform.services.anthropic.claude_code_key"] = claude_code_from_secrets
    if use_bundles_secrets is None:
        use_bundles_secrets = bool(bundles_secrets_data)
    if use_bundles_secrets and bundles_secrets_data:
        flat_bundle_secrets = _flatten_bundle_secrets(bundles_secrets_data)
        runtime_secrets.update(flat_bundle_secrets)
    if force_prompt or is_placeholder(env_proc.entries.get("OPENAI_API_KEY", (None, None))[1]):
        update_env_value(env_proc, "OPENAI_API_KEY", "")
    if force_prompt or is_placeholder(env_proc.entries.get("ANTHROPIC_API_KEY", (None, None))[1]):
        update_env_value(env_proc, "ANTHROPIC_API_KEY", "")
    if force_prompt or is_placeholder(env_proc.entries.get("BRAVE_API_KEY", (None, None))[1]):
        update_env_value(env_proc, "BRAVE_API_KEY", "")

    _autosave()

    if descriptor_workspace_mode:
        (
            host_storage,
            host_bundles,
            host_managed_bundles,
            host_bundle_storage,
            host_exec,
            host_react_debug,
        ) = _apply_workspace_local_topology()
    else:
        host_storage_default = _get_nested(assembly_data, "paths", "host_kdcube_storage_path") or defaults.get("host_kb_storage")
        host_storage = ensure_absolute(
            console,
            "Host system storage path",
            env_main.entries.get("HOST_KDCUBE_STORAGE_PATH", (None, None))[1],
            str(host_storage_default) if host_storage_default else None,
            force_prompt=force_prompt,
        )
        host_bundles_current = env_main.entries.get("HOST_BUNDLES_PATH", (None, None))[1]
        bundles_root = env_main.entries.get("BUNDLES_ROOT", (None, None))[1] or "/bundles"
        if host_bundles_current:
            normalized = str(host_bundles_current).strip()
            if normalized.startswith("/bundles") or normalized.startswith("/app/") or normalized == bundles_root:
                console.print(
                    "[yellow]HOST_BUNDLES_PATH points to a container path; "
                    "resetting to the local workdir bundles folder.[/yellow]"
                )
                host_bundles_current = None
        host_bundles_default = _get_nested(assembly_data, "paths", "host_bundles_path") or defaults.get("host_bundles")
        if force_prompt or not is_placeholder(host_bundles_current):
            host_bundles = ensure_absolute(
                console,
                "Host bundles root (local path bundles)",
                host_bundles_current,
                str(host_bundles_default) if host_bundles_default else None,
                force_prompt=force_prompt,
            )
        else:
            host_bundles = str(host_bundles_default or "")
        host_managed_bundles_current = env_main.entries.get("HOST_MANAGED_BUNDLES_PATH", (None, None))[1]
        managed_root = env_main.entries.get("MANAGED_BUNDLES_ROOT", (None, None))[1] or "/managed-bundles"
        if host_managed_bundles_current:
            normalized = str(host_managed_bundles_current).strip()
            if normalized.startswith("/managed-bundles") or normalized.startswith("/app/") or normalized == managed_root:
                console.print(
                    "[yellow]HOST_MANAGED_BUNDLES_PATH points to a container path; "
                    "resetting to the local workdir managed-bundles folder.[/yellow]"
                )
                host_managed_bundles_current = None
        host_managed_bundles_default = (
            _get_nested(assembly_data, "paths", "host_managed_bundles_path")
            or defaults.get("host_managed_bundles")
        )
        if force_prompt or not is_placeholder(host_managed_bundles_current):
            host_managed_bundles = ensure_absolute(
                console,
                "Host managed bundles root",
                host_managed_bundles_current,
                str(host_managed_bundles_default) if host_managed_bundles_default else None,
                force_prompt=force_prompt,
            )
        else:
            host_managed_bundles = str(host_managed_bundles_default or "")
        host_bundle_storage = ensure_absolute(
            console,
            "Host bundle local storage path",
            env_main.entries.get("HOST_BUNDLE_STORAGE_PATH", (None, None))[1],
            str(_get_nested(assembly_data, "paths", "host_bundle_storage_path") or defaults.get("host_bundle_storage")),
            force_prompt=force_prompt,
        )
        host_exec = ensure_absolute(
            console,
            "Host exec workspace path",
            env_main.entries.get("HOST_EXEC_WORKSPACE_PATH", (None, None))[1],
            str(_get_nested(assembly_data, "paths", "host_exec_workspace_path") or defaults.get("host_exec_workspace")),
            force_prompt=force_prompt,
        )
        host_react_debug = ensure_absolute(
            console,
            "Host React debug path",
            env_main.entries.get("HOST_REACT_DEBUG_PATH", (None, None))[1],
            str(_get_nested(assembly_data, "paths", "host_react_debug_path") or defaults.get("host_react_debug")),
            force_prompt=force_prompt,
        )

        host_storage = ensure_directory_root(host_storage, label="Host system storage path")
        host_bundles = ensure_directory_root(host_bundles, label="Host bundles root")
        host_managed_bundles = ensure_directory_root(host_managed_bundles, label="Host managed bundles root")
        host_bundle_storage = ensure_directory_root(host_bundle_storage, label="Host bundle local storage path")
        host_exec = ensure_directory_root(host_exec, label="Host exec workspace path")
        host_react_debug = ensure_directory_root(host_react_debug, label="Host React debug path")

    update_env_value(env_main, "HOST_KDCUBE_STORAGE_PATH", host_storage)
    update_env_value(env_main, "HOST_BUNDLES_PATH", host_bundles)
    # The runtime-secrets folder, on every provider: /config/secrets in the containers (or the
    # declared secrets.runtime.root inside /config), <host config folder>/secrets on the host.
    from . import host_vault as _host_vault

    try:
        runtime_env = _host_vault.runtime_compose_environment(
            assembly_data, host_config_dir=Path(ctx.config_dir).expanduser().resolve())
        _, host_runtime_root = _host_vault.runtime_secrets_paths(
            assembly_data, host_config_dir=Path(ctx.config_dir).expanduser().resolve())
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Invalid secrets.runtime configuration: {exc}") from exc
    # Created private (0700), as the runtime store requires; an existing folder is never re-moded here.
    if host_runtime_root.exists() and not host_runtime_root.is_dir():
        raise ValueError(f"Host runtime secrets root must be a directory path, got existing file: {host_runtime_root}")
    host_runtime_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for key in ("KDCUBE_SECRETS_RUNTIME_ROOT", "HOST_KDCUBE_RUNTIME_SECRETS_ROOT"):
        remove_env_key(env_main, key)
    for key, value in runtime_env.items():
        update_env_value(env_main, key, value)
    update_env_value(env_main, "HOST_MANAGED_BUNDLES_PATH", host_managed_bundles)
    update_env_value(env_main, "HOST_BUNDLE_STORAGE_PATH", host_bundle_storage)
    update_env_value(env_main, "HOST_EXEC_WORKSPACE_PATH", host_exec)
    update_env_value(env_main, "HOST_REACT_DEBUG_PATH", host_react_debug)
    update_env_value(env_main, "REACT_DEBUG_ROOT", "/react-debug")
    update_env_value(env_main, "REACT_DEBUG_KEEP_FILES", "100")
    _set_nested(assembly_data, ["paths", "host_kdcube_storage_path"], host_storage)
    _set_nested(assembly_data, ["paths", "host_bundles_path"], host_bundles)
    _set_nested(assembly_data, ["paths", "host_managed_bundles_path"], host_managed_bundles)
    _set_nested(assembly_data, ["paths", "host_bundle_storage_path"], host_bundle_storage)
    _set_nested(assembly_data, ["paths", "host_exec_workspace_path"], host_exec)
    _set_nested(assembly_data, ["paths", "host_react_debug_path"], host_react_debug)
    _set_nested(assembly_data, ["platform", "services", "proc", "react_debug", "debug_root"], "/react-debug")
    if _get_nested(assembly_data, "platform", "services", "proc", "react_debug", "keep_files") is None:
        _set_nested(assembly_data, ["platform", "services", "proc", "react_debug", "keep_files"], 100)
    # Always align compose paths to the selected workdir.
    update_env_value(env_main, "KDCUBE_CONFIG_DIR", str(ctx.config_dir))
    update_env_value(env_main, "KDCUBE_DATA_DIR", str(ctx.data_dir))
    # Always keep logs in the workdir for compose mounts.
    update_env_value(env_main, "KDCUBE_LOGS_DIR", str(ctx.workdir / "logs"))
    for obsolete_key in (
        "KDCUBE_ASSEMBLY_DESCRIPTOR_PATH",
        "HOST_ASSEMBLY_YAML_DESCRIPTOR_PATH",
        "HOST_BUNDLE_DESCRIPTOR_PATH",
        "HOST_BUNDLES_DESCRIPTOR_PATH",
        "HOST_SECRETS_YAML_DESCRIPTOR_PATH",
        "HOST_BUNDLES_SECRETS_YAML_DESCRIPTOR_PATH",
        "HOST_GATEWAY_YAML_DESCRIPTOR_PATH",
    ):
        remove_env_key(env_main, obsolete_key)
    if descriptor_workspace_mode:
        update_env_value(env_main, "BUNDLES_ROOT", str(_get_nested(assembly_data, "platform", "services", "proc", "bundles", "bundles_root") or "/bundles"))
        update_env_value(env_main, "MANAGED_BUNDLES_ROOT", str(_get_nested(assembly_data, "platform", "services", "proc", "bundles", "managed_bundles_root") or "/managed-bundles"))
        update_env_value(env_main, "BUNDLE_STORAGE_ROOT", "/bundle-storage")
    elif is_placeholder(env_main.entries.get("BUNDLES_ROOT", (None, None))[1]):
        update_env_value(env_main, "BUNDLES_ROOT", "/bundles")
    if not descriptor_workspace_mode and is_placeholder(env_main.entries.get("MANAGED_BUNDLES_ROOT", (None, None))[1]):
        update_env_value(env_main, "MANAGED_BUNDLES_ROOT", "/managed-bundles")
    if not descriptor_workspace_mode and is_placeholder(env_main.entries.get("BUNDLE_STORAGE_ROOT", (None, None))[1]):
        update_env_value(env_main, "BUNDLE_STORAGE_ROOT", "/bundle-storage")
    update_env_value(env_ingress, "HOST_MANAGED_BUNDLES_PATH", host_managed_bundles)
    update_env_value(env_ingress, "HOST_BUNDLE_STORAGE_PATH", host_bundle_storage)
    if is_placeholder(env_ingress.entries.get("MANAGED_BUNDLES_ROOT", (None, None))[1]):
        update_env_value(env_ingress, "MANAGED_BUNDLES_ROOT", "/managed-bundles")
    if is_placeholder(env_ingress.entries.get("BUNDLE_STORAGE_ROOT", (None, None))[1]):
        update_env_value(env_ingress, "BUNDLE_STORAGE_ROOT", "/bundle-storage")

    ports_block = _get_nested(assembly_data, "ports")
    if not isinstance(ports_block, dict):
        ports_block = {}

    def _set_port(env_key: str, port_key: str, default_val: str) -> None:
        current_env = env_main.entries.get(env_key, (None, None))[1]
        asm_val = ports_block.get(port_key)
        if asm_val is not None and not is_placeholder(str(asm_val)):
            update_env_value(env_main, env_key, str(asm_val))
            current_env = str(asm_val)
        if is_placeholder(current_env):
            update_env_value(env_main, env_key, default_val)
            current_env = default_val
        ports_block[port_key] = str(current_env)

    apply_service_host_ports(env_main, ports_block)
    apply_infra_host_ports(env_main, ports_block)
    ui_port_current = env_main.entries.get("KDCUBE_UI_PORT", (None, None))[1]
    ui_port_from_assembly = ports_block.get("ui")
    if descriptor_workspace_mode and ui_port_from_assembly is not None and not is_placeholder(str(ui_port_from_assembly)):
        update_env_value(env_main, "KDCUBE_UI_PORT", str(ui_port_from_assembly))
        ui_port_current = str(ui_port_from_assembly)
    else:
        ui_default = str(ui_port_current or ui_port_from_assembly or "80")
        if default_local_bootstrap_mode and not force_prompt:
            ui_port_current = ui_default
        else:
            ui_port_current = ask(console, "UI port", default=ui_default)
        update_env_value(env_main, "KDCUBE_UI_PORT", str(ui_port_current))
    ports_block["ui"] = str(ui_port_current)
    _set_port("KDCUBE_UI_SSL_PORT", "ui_ssl", "443")

    proxy_http_port = ports_block.get("proxy_http")
    if proxy_http_port is not None and not is_placeholder(str(proxy_http_port)):
        update_env_value(env_main, "KDCUBE_PROXY_HTTP_PORT", str(proxy_http_port))
        ports_block["proxy_http"] = str(proxy_http_port)

    proxy_https_port = ports_block.get("proxy_https")
    if proxy_https_port is not None and not is_placeholder(str(proxy_https_port)):
        update_env_value(env_main, "KDCUBE_PROXY_HTTPS_PORT", str(proxy_https_port))
        ports_block["proxy_https"] = str(proxy_https_port)

    _set_nested(assembly_data, ["ports"], ports_block)

    _autosave()

    if use_bundles_descriptor is None and bundles_path:
        use_bundles_descriptor = True

    bundles_descriptor_selected = bool(use_bundles_descriptor and bundles_path)
    if bundles_descriptor_selected:
        update_env_value(env_proc, "BUNDLES_YAML_DESCRIPTOR_PATH", "/config/bundles.yaml")
        update_env_value(env_proc, "BUNDLES_FORCE_ENV_ON_STARTUP", "1")
        update_env_value(env_proc, "BUNDLE_GIT_RESOLUTION_ENABLED", "1")
    else:
        update_env_value(env_proc, "BUNDLES_YAML_DESCRIPTOR_PATH", "")
        update_env_value(env_proc, "BUNDLES_FORCE_ENV_ON_STARTUP", "0")

    # Bundle secrets can be requested long after startup. Disable sidecar token expiry
    # so get_secret() keeps working during runtime/admin updates.
    if use_bundles_secrets or use_bundles_descriptor:
        update_env_value(env_main, "SECRETS_TOKEN_TTL_SECONDS", "0")
        update_env_value(env_main, "SECRETS_TOKEN_MAX_USES", "0")

    _autosave()

    git_token_from_secrets = _secret_pick(
        ("services", "git", "http_token"),
        ("git", "http_token"),
        ("git_http_token",),
    )
    git_cfg = _get_nested(assembly_data, "platform", "services", "proc", "bundles", "git")
    if not isinstance(git_cfg, dict):
        # Backward compatibility for older drafts that used the wrong path.
        git_cfg = _get_nested(assembly_data, "platform", "applications", "bundles", "git")
    descriptor_git_ssh_key_target = ""
    descriptor_git_known_hosts_target = ""
    if isinstance(git_cfg, dict):
        raw_key_target = git_cfg.get("git_ssh_key_path")
        if raw_key_target and not is_placeholder(str(raw_key_target)):
            descriptor_git_ssh_key_target = str(raw_key_target).strip()
        raw_known_hosts_target = git_cfg.get("git_ssh_known_hosts")
        if raw_known_hosts_target and not is_placeholder(str(raw_known_hosts_target)):
            descriptor_git_known_hosts_target = str(raw_known_hosts_target).strip()

    if descriptor_workspace_mode:
        host_git_ssh_key = _get_nested(assembly_data, "paths", "host_git_ssh_key_path")
        host_git_known_hosts = _get_nested(assembly_data, "paths", "host_git_ssh_known_hosts_path")
        if descriptor_git_ssh_key_target:
            if not host_git_ssh_key or is_placeholder(str(host_git_ssh_key)):
                raise SystemExit(
                    "assembly paths.host_git_ssh_key_path is required when "
                    "platform.services.proc.bundles.git.git_ssh_key_path is set."
                )
            update_env_value(
                env_main,
                "HOST_GIT_SSH_KEY_PATH",
                ensure_existing_file_path(str(host_git_ssh_key), label="Host git SSH key path"),
            )
            _set_nested(
                assembly_data,
                ["paths", "host_git_ssh_key_path"],
                env_main.entries.get("HOST_GIT_SSH_KEY_PATH", (None, None))[1],
            )
        else:
            update_env_value(env_main, "HOST_GIT_SSH_KEY_PATH", "/dev/null")

        if descriptor_git_known_hosts_target:
            if not host_git_known_hosts or is_placeholder(str(host_git_known_hosts)):
                raise SystemExit(
                    "assembly paths.host_git_ssh_known_hosts_path is required when "
                    "platform.services.proc.bundles.git.git_ssh_known_hosts is set."
                )
            update_env_value(
                env_main,
                "HOST_GIT_KNOWN_HOSTS_PATH",
                ensure_existing_file_path(str(host_git_known_hosts), label="Host git known_hosts path"),
            )
            _set_nested(
                assembly_data,
                ["paths", "host_git_ssh_known_hosts_path"],
                env_main.entries.get("HOST_GIT_KNOWN_HOSTS_PATH", (None, None))[1],
            )
        else:
            update_env_value(env_main, "HOST_GIT_KNOWN_HOSTS_PATH", "/dev/null")

        if git_token_from_secrets and not is_placeholder(git_token_from_secrets):
            runtime_secrets["platform.services.git.http_token"] = git_token_from_secrets
        elif default_local_bootstrap_mode:
            token = prompt_secret_value(
                console,
                "Git HTTPS token",
                required=False,
                current=None,
                force_prompt=force_prompt,
            )
            if token:
                runtime_secrets["platform.services.git.http_token"] = token
    else:
        env_http = env_proc.entries.get("GIT_HTTP_TOKEN", (None, None))[1]
        existing_ssh = env_proc.entries.get("GIT_SSH_KEY_PATH", (None, None))[1]
        if env_http and not is_placeholder(env_http):
            console.print(
                "[yellow]Found GIT_HTTP_TOKEN in .env.proc; it will be cleared and treated as runtime-only.[/yellow]"
            )
            update_env_value(env_proc, "GIT_HTTP_TOKEN", "")
            env_http = None
        if git_token_from_secrets and not is_placeholder(git_token_from_secrets):
            default_auth = "https-token"
        elif not is_placeholder(existing_ssh):
            default_auth = "ssh"
        else:
            default_auth = "skip"

        auth_options = ["ssh", "https-token", "skip"]
        try:
            default_idx = auth_options.index(default_auth)
        except ValueError:
            default_idx = 0
        if default_local_bootstrap_mode and not force_prompt:
            auth_choice = "https-token"
        else:
            console.print("[bold]Git bundle authentication[/bold]")
            auth_choice = select_option(
                console,
                "Git auth method for private bundles",
                options=auth_options,
                default_index=default_idx,
            )
        if auth_choice == "ssh":
            if force_prompt or is_placeholder(env_main.entries.get("HOST_GIT_SSH_KEY_PATH", (None, None))[1]):
                ssh_key = prompt_optional(console, "Host SSH key path for git bundles")
                update_env_value(env_main, "HOST_GIT_SSH_KEY_PATH", ssh_key or "/dev/null")
            if force_prompt or is_placeholder(env_main.entries.get("HOST_GIT_KNOWN_HOSTS_PATH", (None, None))[1]):
                known_hosts = prompt_optional(console, "Host known_hosts path for git bundles")
                update_env_value(env_main, "HOST_GIT_KNOWN_HOSTS_PATH", known_hosts or "/dev/null")

            update_if_placeholder(env_proc, "GIT_SSH_KEY_PATH", "/run/secrets/git_ssh_key")
            update_if_placeholder(env_proc, "GIT_SSH_KNOWN_HOSTS", "/run/secrets/git_known_hosts")
            update_if_placeholder(env_proc, "GIT_SSH_STRICT_HOST_KEY_CHECKING", "yes")
            # Clear HTTPS token if placeholder
            if is_placeholder(env_proc.entries.get("GIT_HTTP_TOKEN", (None, None))[1]):
                update_env_value(env_proc, "GIT_HTTP_TOKEN", "")
            if is_placeholder(env_proc.entries.get("GIT_HTTP_USER", (None, None))[1]):
                update_env_value(env_proc, "GIT_HTTP_USER", "")
        elif auth_choice == "https-token":
            console.print("[dim]Create a GitHub token at https://github.com/settings/tokens[/dim]")
            use_git_secret = False
            if git_token_from_secrets and not is_placeholder(git_token_from_secrets):
                use_git_secret = ask_confirm(
                    console,
                    "Use Git HTTPS token from secrets descriptor?",
                    default=True,
                )
            if use_git_secret:
                runtime_secrets["platform.services.git.http_token"] = git_token_from_secrets
            else:
                token = prompt_secret_value(
                    console,
                    "Git HTTPS token",
                    required=not default_local_bootstrap_mode,
                    current=None,
                    force_prompt=force_prompt,
                )
                if token:
                    runtime_secrets["platform.services.git.http_token"] = token
            # Never store the token in env files.
            update_env_value(env_proc, "GIT_HTTP_TOKEN", "")
            # Avoid dangling SSH placeholders if user chose token
            if is_placeholder(env_proc.entries.get("GIT_SSH_KEY_PATH", (None, None))[1]):
                update_env_value(env_proc, "GIT_SSH_KEY_PATH", "")
            if is_placeholder(env_proc.entries.get("GIT_SSH_KNOWN_HOSTS", (None, None))[1]):
                update_env_value(env_proc, "GIT_SSH_KNOWN_HOSTS", "")
            if is_placeholder(env_proc.entries.get("GIT_SSH_STRICT_HOST_KEY_CHECKING", (None, None))[1]):
                update_env_value(env_proc, "GIT_SSH_STRICT_HOST_KEY_CHECKING", "")
            if is_placeholder(env_proc.entries.get("GIT_HTTP_USER", (None, None))[1]):
                update_env_value(env_proc, "GIT_HTTP_USER", "")
            # If host SSH paths are placeholders, disable mounts to avoid missing-path binds.
            if is_placeholder(env_main.entries.get("HOST_GIT_SSH_KEY_PATH", (None, None))[1]):
                update_env_value(env_main, "HOST_GIT_SSH_KEY_PATH", "/dev/null")
            if is_placeholder(env_main.entries.get("HOST_GIT_KNOWN_HOSTS_PATH", (None, None))[1]):
                update_env_value(env_main, "HOST_GIT_KNOWN_HOSTS_PATH", "/dev/null")

    _autosave()

    storage_kdcube_descriptor = _get_nested(assembly_data, "storage", "kdcube")
    storage_bundles_descriptor = _get_nested(assembly_data, "storage", "bundles")
    if storage_kdcube_descriptor is None or (
        isinstance(storage_kdcube_descriptor, str) and is_placeholder(storage_kdcube_descriptor)
    ):
        _set_nested(assembly_data, ["storage", "kdcube"], "file:///kdcube-storage")
        storage_kdcube_descriptor = "file:///kdcube-storage"
    if storage_bundles_descriptor is None or (
        isinstance(storage_bundles_descriptor, str) and is_placeholder(storage_bundles_descriptor)
    ):
        _set_nested(assembly_data, ["storage", "bundles"], "file:///bundle-storage")
        storage_bundles_descriptor = "file:///bundle-storage"

    storage_kdcube_runtime = _runtime_storage_env_value(
        storage_kdcube_descriptor,
        default_container_path="/kdcube-storage",
    )
    storage_bundles_runtime = _runtime_storage_env_value(
        storage_bundles_descriptor,
        default_container_path="/bundle-storage",
    )
    if descriptor_workspace_mode or is_placeholder(env_proc.entries.get("KDCUBE_STORAGE_PATH", (None, None))[1]):
        update_env_value(env_proc, "KDCUBE_STORAGE_PATH", storage_kdcube_runtime)
    if descriptor_workspace_mode or is_placeholder(env_proc.entries.get("CB_BUNDLE_STORAGE_URL", (None, None))[1]):
        update_env_value(env_proc, "CB_BUNDLE_STORAGE_URL", storage_bundles_runtime)
    workspace_type = _get_nested(assembly_data, "storage", "workspace", "type")
    if workspace_type and not is_placeholder(str(workspace_type)):
        update_env_value(env_proc, "REACT_WORKSPACE_IMPLEMENTATION", str(workspace_type))
    workspace_git_repo = _get_nested(assembly_data, "storage", "workspace", "repo")
    if workspace_git_repo and not is_placeholder(str(workspace_git_repo)):
        update_env_value(env_proc, "REACT_WORKSPACE_GIT_REPO", str(workspace_git_repo))
    claude_session_store_type = _get_nested(assembly_data, "storage", "claude_code_session", "type")
    if claude_session_store_type and not is_placeholder(str(claude_session_store_type)):
        update_env_value(env_proc, "CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION", str(claude_session_store_type))
    claude_session_git_repo = _get_nested(assembly_data, "storage", "claude_code_session", "repo")
    if claude_session_git_repo and not is_placeholder(str(claude_session_git_repo)):
        update_env_value(env_proc, "CLAUDE_CODE_SESSION_GIT_REPO", str(claude_session_git_repo))
    if is_placeholder(env_proc.entries.get("BUNDLE_STORAGE_ROOT", (None, None))[1]):
        update_env_value(env_proc, "BUNDLE_STORAGE_ROOT", "/bundle-storage")
    if is_placeholder(env_proc.entries.get("BUNDLES_ROOT", (None, None))[1]):
        update_env_value(env_proc, "BUNDLES_ROOT", "/bundles")
    if is_placeholder(env_proc.entries.get("MANAGED_BUNDLES_ROOT", (None, None))[1]):
        update_env_value(env_proc, "MANAGED_BUNDLES_ROOT", "/managed-bundles")
    if is_placeholder(env_proc.entries.get("HOST_BUNDLE_STORAGE_PATH", (None, None))[1]):
        update_env_value(env_proc, "HOST_BUNDLE_STORAGE_PATH", host_bundle_storage)
    if is_placeholder(env_proc.entries.get("HOST_MANAGED_BUNDLES_PATH", (None, None))[1]):
        update_env_value(env_proc, "HOST_MANAGED_BUNDLES_PATH", host_managed_bundles)

    _autosave()

    ui_build_context = env_main.entries.get("UI_BUILD_CONTEXT", (None, None))[1]
    default_ui_context = defaults.get("ui_build_context", "")
    if is_placeholder(ui_build_context):
        update_env_value(env_main, "UI_BUILD_CONTEXT", default_ui_context)
    else:
        normalized_current = _normalize_path(ui_build_context)
        normalized_default = _normalize_path(default_ui_context)
        if normalized_default and normalized_current and normalized_current != normalized_default:
            if ".kdcube/kdcube-ai-app" in normalized_current:
                update_env_value(env_main, "UI_BUILD_CONTEXT", default_ui_context)

    for key, default_key in [
        ("UI_DOCKERFILE_PATH", "ui_dockerfile_path"),
        ("UI_SOURCE_PATH", "ui_source_path"),
        ("UI_ENV_BUILD_RELATIVE", "ui_env_build_relative"),
        ("NGINX_UI_CONFIG_FILE_PATH", "nginx_ui_config"),
    ]:
        value = env_main.entries.get(key, (None, None))[1]
        if is_placeholder(value):
            update_env_value(env_main, key, defaults.get(default_key, ""))

    # If the assembly descriptor includes frontend configuration, use it.
    frontend_descriptor: Dict[str, object] = {}
    if use_descriptor_frontend is not False and isinstance(release_descriptor, dict):
        frontend_descriptor = release_descriptor.get("frontend") or {}

    descriptor_dir = None
    if release_descriptor_path:
        try:
            descriptor_dir = Path(release_descriptor_path).expanduser().resolve().parent
        except Exception:
            descriptor_dir = None

    frontend_template_override: Optional[Path] = None
    frontend_root: Optional[Path] = None
    frontend_build: Optional[Dict[str, object]] = None
    frontend_image: Optional[str] = None
    frontend_config_value: Optional[str] = None
    nginx_ui_config_value: Optional[str] = None
    nginx_ui_template_override: Optional[Path] = None
    env_build_value: Optional[str] = None

    if isinstance(frontend_descriptor, dict):
        build_section = frontend_descriptor.get("build")
        if isinstance(build_section, dict):
            frontend_build = build_section
        else:
            for legacy_key in ("repo", "dockerfile", "src", "ref"):
                if legacy_key in frontend_descriptor:
                    frontend_build = frontend_descriptor
                    break

        frontend_image = _as_str(frontend_descriptor.get("image"))
        if frontend_image is not None:
            update_env_value(env_main, "KDCUBE_UI_IMAGE", frontend_image.strip())
        elif frontend_build is not None:
            update_env_value(env_main, "KDCUBE_UI_IMAGE", "")

        frontend_config_value = _as_str(frontend_descriptor.get("frontend_config"))
        if not frontend_config_value and isinstance(frontend_build, dict):
            frontend_config_value = _as_str(frontend_build.get("frontend_config"))
        nginx_ui_config_value = _as_str(frontend_descriptor.get("nginx_ui_config"))
        if not nginx_ui_config_value and isinstance(frontend_build, dict):
            nginx_ui_config_value = _as_str(frontend_build.get("nginx_ui_config"))
        env_build_value = _as_str(frontend_descriptor.get("ui_env_build_relative") or frontend_descriptor.get("env_build"))
        if not env_build_value and isinstance(frontend_build, dict):
            env_build_value = _as_str(frontend_build.get("ui_env_build_relative") or frontend_build.get("env_build"))

    if isinstance(frontend_build, dict) and frontend_build.get("repo"):
        frontend_repo = str(frontend_build.get("repo"))
        frontend_ref = frontend_build.get("ref")
        frontend_root = git_clone_or_update(
            console,
            frontend_repo,
            frontend_ref if isinstance(frontend_ref, str) else None,
            ctx.workdir / "frontend",
        )

        update_env_value(env_main, "UI_BUILD_CONTEXT", str(frontend_root))

        dockerfile_path = frontend_build.get("dockerfile")
        if isinstance(dockerfile_path, str) and dockerfile_path:
            update_env_value(env_main, "UI_DOCKERFILE_PATH", dockerfile_path)
        source_path = frontend_build.get("src")
        if isinstance(source_path, str) and source_path:
            update_env_value(env_main, "UI_SOURCE_PATH", source_path)
        if isinstance(env_build_value, str) and env_build_value:
            if is_placeholder(env_build_value) or "path/to/" in env_build_value:
                env_build_value = ".env.ui.build"
            update_env_value(env_main, "UI_ENV_BUILD_RELATIVE", env_build_value)
        else:
            update_env_value(env_main, "UI_ENV_BUILD_RELATIVE", ".env.ui.build")

    if isinstance(frontend_config_value, str) and frontend_config_value:
        frontend_template_override = _resolve_descriptor_path(
            frontend_config_value,
            repo_root=frontend_root,
            descriptor_dir=descriptor_dir,
        )
    if isinstance(nginx_ui_config_value, str) and nginx_ui_config_value:
        nginx_ui_template_override = _resolve_descriptor_path(
            nginx_ui_config_value,
            repo_root=frontend_root,
            descriptor_dir=descriptor_dir,
        )

    ui_image_final = env_main.entries.get("KDCUBE_UI_IMAGE", (None, None))[1]
    ui_build_context_final = env_main.entries.get("UI_BUILD_CONTEXT", (None, None))[1]
    ui_dockerfile_final = env_main.entries.get("UI_DOCKERFILE_PATH", (None, None))[1]
    if not ui_image_final and ui_build_context_final and ui_dockerfile_final:
        try:
            ui_context_path = Path(ui_build_context_final).expanduser().resolve()
            dockerfile_path = Path(str(ui_dockerfile_final).strip().strip("'\""))
            dockerfile_candidate = (
                dockerfile_path.expanduser().resolve()
                if dockerfile_path.is_absolute()
                else (ui_context_path / dockerfile_path).resolve()
            )
            platform_ui_context = ctx.ai_app_root.expanduser().resolve()
            fallback_ui_dockerfile = "deployment/docker/all_in_one_kdcube/Dockerfile_UI"
            fallback_candidate = (platform_ui_context / fallback_ui_dockerfile).resolve()
            if (
                ui_context_path == platform_ui_context
                and not dockerfile_candidate.exists()
                and fallback_candidate.exists()
            ):
                console.print(
                    "[yellow]UI Dockerfile path did not exist in the platform UI build context; "
                    f"using {fallback_ui_dockerfile}.[/yellow]"
                )
                update_env_value(env_main, "UI_DOCKERFILE_PATH", fallback_ui_dockerfile)
                ui_dockerfile_final = fallback_ui_dockerfile
        except Exception:
            pass
    if not ui_image_final and ui_build_context_final:
        try:
            ui_context_path = Path(ui_build_context_final).expanduser().resolve()
            source_path_value = env_main.entries.get("UI_SOURCE_PATH", (None, None))[1]
            source_path = Path(str(source_path_value or "").strip().strip("'\""))
            source_candidate = (
                source_path.expanduser().resolve()
                if source_path.is_absolute()
                else (ui_context_path / source_path).resolve()
            )
            fallback_ui_source = defaults.get("ui_source_path", "")
            fallback_source_candidate = (
                ui_context_path / fallback_ui_source
            ).resolve() if fallback_ui_source else None
            platform_ui_context = ctx.ai_app_root.expanduser().resolve()
            if (
                ui_context_path == platform_ui_context
                and fallback_source_candidate is not None
                and not source_candidate.exists()
                and fallback_source_candidate.exists()
            ):
                console.print(
                    "[yellow]UI source path did not exist in the UI build context; "
                    f"using {fallback_ui_source}.[/yellow]"
                )
                update_env_value(env_main, "UI_SOURCE_PATH", fallback_ui_source)
        except Exception:
            pass

    ui_env_build_rel_final = env_main.entries.get("UI_ENV_BUILD_RELATIVE", (None, None))[1]
    ui_env_build_rel_final = normalize_env_build_relative(ui_env_build_rel_final)
    if ui_env_build_rel_final:
        update_env_value(env_main, "UI_ENV_BUILD_RELATIVE", ui_env_build_rel_final)
    ensure_ui_env_build_file(console, ui_build_context_final, ui_env_build_rel_final)

    ui_nginx_rel_final = ".kdcube/nginx_ui.conf"
    ui_nginx_source: Optional[Path] = nginx_ui_template_override
    if ui_nginx_source is None:
        ui_nginx_source = (ctx.ai_app_root / defaults["nginx_ui_config"]).resolve()
    update_env_value(env_main, "NGINX_UI_CONFIG_FILE_PATH", ui_nginx_rel_final)
    ensure_ui_nginx_config_file(console, ui_build_context_final, ui_nginx_rel_final, ui_nginx_source)

    company_name_raw = _get_nested(assembly_data, "company")
    company_name = company_name_raw.strip() if isinstance(company_name_raw, str) else None

    if auth_provider in {"simple", "bundle"}:
        # Bundle login reuses the base proxy config and the hardcoded frontend
        # template; the frontend authType is derived from assembly.auth when the
        # config is generated.
        frontend_template = ctx.ai_app_root / "deployment/docker/all_in_one_kdcube/frontend/config.hardcoded.json"
        compose_ui_config = ctx.config_dir / "frontend.config.hardcoded.json"
        if ctx.docker_dir.name == "custom-ui-managed-infra":
            defaults["nginx_proxy_config"] = (
                "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_ssl_hardcoded.conf"
                if proxy_ssl_enabled
                else "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy.conf"
            )
        else:
            defaults["nginx_proxy_config"] = (
                "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy_ssl.conf"
                if proxy_ssl_enabled
                else "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy.conf"
            )
    else:
        if auth_mode == "delegated":
            frontend_template = ctx.ai_app_root / "deployment/docker/all_in_one_kdcube/frontend/config.delegated.json"
            compose_ui_config = ctx.config_dir / "frontend.config.delegated.json"
        else:
            frontend_template = ctx.ai_app_root / "deployment/docker/all_in_one_kdcube/frontend/config.cognito.json"
            compose_ui_config = ctx.config_dir / "frontend.config.cognito.json"
        if ctx.docker_dir.name == "custom-ui-managed-infra":
            if auth_mode == "delegated":
                defaults["nginx_proxy_config"] = (
                    "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_ssl_delegated_auth.conf"
                    if proxy_ssl_enabled
                    else "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_delegated.conf"
                )
            else:
                defaults["nginx_proxy_config"] = (
                    "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy_ssl_cognito.conf"
                    if proxy_ssl_enabled
                    else "app/ai-app/deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_proxy.conf"
                )
        else:
            if auth_mode == "delegated":
                defaults["nginx_proxy_config"] = (
                    "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy_ssl_delegated_auth.conf"
                    if proxy_ssl_enabled
                    else "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy_delegated.conf"
                )
            else:
                defaults["nginx_proxy_config"] = (
                    "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy_ssl.conf"
                    if proxy_ssl_enabled
                    else "app/ai-app/deployment/docker/all_in_one_kdcube/nginx/conf/nginx_proxy.conf"
                )
    if frontend_template_override and frontend_template_override.exists():
        frontend_template = frontend_template_override
    cognito_region_val = env_ingress.entries.get("COGNITO_REGION", (None, None))[1]
    cognito_user_pool_id_val = env_ingress.entries.get("COGNITO_USER_POOL_ID", (None, None))[1]
    cognito_app_client_id_val = env_ingress.entries.get("COGNITO_APP_CLIENT_ID", (None, None))[1]
    auth_token_cookie_name_val = env_ingress.entries.get("AUTH_TOKEN_COOKIE_NAME", (None, None))[1]
    id_token_cookie_name_val = env_ingress.entries.get("ID_TOKEN_COOKIE_NAME", (None, None))[1]
    proxy_route_prefix_raw = _get_nested(assembly_data, "proxy", "route_prefix")
    proxy_route_prefix = normalize_routes_prefix(proxy_route_prefix_raw) if proxy_route_prefix_raw else ""
    if proxy_route_prefix:
        _set_nested(assembly_data, ["proxy", "route_prefix"], proxy_route_prefix)
    turnstile_development_token = _as_str(_get_nested(assembly_data, "auth", "turnstile_development_token"))

    # The dev UI reads its own copy of the selected mode file.
    dev_ui_dir = _dev_ui_frontend_config_dir(ctx)
    if auth_provider in {"simple", "bundle"}:
        dev_ui_config = dev_ui_dir / "config.hardcoded.json"
    elif auth_mode == "delegated":
        dev_ui_config = dev_ui_dir / "config.delegated.json"
    else:
        dev_ui_config = dev_ui_dir / "config.cognito.demo.json"
    # Check every retained inactive frontend file of both sets before any
    # frontend file is rendered: an unreadable one stops the apply while every
    # frontend configuration file is still as it was.
    from kdcube_cli.frontend_config import (
        DEV_UI_FRONTEND_MODE_FILES,
        check_inactive_frontend_configs,
        scrub_inactive_frontend_tokens,
    )
    try:
        check_inactive_frontend_configs(ctx.config_dir, compose_ui_config)
        check_inactive_frontend_configs(dev_ui_dir, dev_ui_config, DEV_UI_FRONTEND_MODE_FILES)
    except ValueError as exc:
        raise SystemExit(
            f"{exc}. No frontend configuration file was changed; "
            "fix or remove that file, then run the apply again."
        ) from exc

    write_frontend_config(
        compose_ui_config,
        tenant,
        project,
        template_path=frontend_template,
        cognito_region=cognito_region_val,
        cognito_user_pool_id=cognito_user_pool_id_val,
        cognito_app_client_id=cognito_app_client_id_val,
        routes_prefix=proxy_route_prefix or None,
        company_name=company_name,
        turnstile_development_token=turnstile_development_token,
        auth_token_cookie_name=auth_token_cookie_name_val,
        id_token_cookie_name=id_token_cookie_name_val,
        assembly=assembly_data,
    )
    # Keep other bind sources in place while removing their inactive credential.
    scrub_inactive_frontend_tokens(ctx.config_dir, compose_ui_config)
    routes_prefix = proxy_route_prefix or normalize_routes_prefix(_load_json_file(compose_ui_config).get("routesPrefix"))
    runtime_proxy_path = env_main.entries.get("NGINX_PROXY_RUNTIME_CONFIG_PATH", (None, None))[1]
    desired_runtime_path = str((ctx.config_dir / Path(defaults["nginx_proxy_config"]).name).resolve())
    if is_placeholder(runtime_proxy_path) or not runtime_proxy_path:
        runtime_proxy_path = desired_runtime_path
        update_env_value(env_main, "NGINX_PROXY_RUNTIME_CONFIG_PATH", runtime_proxy_path)
    else:
        normalized_current = _normalize_path(runtime_proxy_path)
        normalized_desired = _normalize_path(desired_runtime_path)
        if normalized_current and normalized_desired and normalized_current != normalized_desired:
            runtime_proxy_path = desired_runtime_path
            update_env_value(env_main, "NGINX_PROXY_RUNTIME_CONFIG_PATH", runtime_proxy_path)
    runtime_proxy = Path(runtime_proxy_path).expanduser()
    sync_nginx_proxy_config(runtime_proxy, ctx.ai_app_root, defaults["nginx_proxy_config"], assembly=assembly_data)
    update_nginx_routes_prefix(runtime_proxy, routes_prefix)
    # The base HTTP proxy config forwards the browser Host (with port); SSL
    # configs keep $host for their pinned server_name and redirects.
    if Path(defaults["nginx_proxy_config"]).name == "nginx_proxy.conf":
        ensure_nginx_origin_forwarding(runtime_proxy)
    apply_nginx_frame_embedding_config(runtime_proxy, assembly_data)
    if proxy_ssl_enabled:
        ssl_domain = normalize_domain_host(_as_str(_get_nested(assembly_data, "domain")))
        if ssl_domain:
            update_nginx_ssl_domain(runtime_proxy, ssl_domain)
        else:
            console.print(
                "[yellow]proxy.ssl is enabled but assembly.domain is empty; "
                "the generated nginx SSL config will keep YOUR_DOMAIN_NAME placeholders.[/yellow]"
            )
    desired_frontend_path = str(compose_ui_config)
    current_frontend_path = env_main.entries.get("PATH_TO_FRONTEND_CONFIG_JSON", (None, None))[1]
    if is_placeholder(current_frontend_path) or not current_frontend_path:
        current_frontend_path = desired_frontend_path
        update_env_value(env_main, "PATH_TO_FRONTEND_CONFIG_JSON", current_frontend_path)
    else:
        normalized_current = _normalize_path(current_frontend_path)
        normalized_desired = _normalize_path(desired_frontend_path)
        if normalized_current and normalized_desired and normalized_current != normalized_desired:
            current_frontend_path = desired_frontend_path
            update_env_value(env_main, "PATH_TO_FRONTEND_CONFIG_JSON", current_frontend_path)

    # Keep the configured frontend config in sync.
    try:
        write_frontend_config(
            Path(current_frontend_path).expanduser(),
            tenant,
            project,
            template_path=frontend_template,
            cognito_region=cognito_region_val,
            cognito_user_pool_id=cognito_user_pool_id_val,
            cognito_app_client_id=cognito_app_client_id_val,
            routes_prefix=proxy_route_prefix or None,
            company_name=company_name,
            turnstile_development_token=turnstile_development_token,
            auth_token_cookie_name=auth_token_cookie_name_val,
            id_token_cookie_name=id_token_cookie_name_val,
            assembly=assembly_data,
        )
    except Exception:
        pass

    write_frontend_config(
        dev_ui_config,
        tenant,
        project,
        template_path=frontend_template,
        cognito_region=cognito_region_val,
        cognito_user_pool_id=cognito_user_pool_id_val,
        cognito_app_client_id=cognito_app_client_id_val,
        routes_prefix=proxy_route_prefix or None,
        company_name=company_name,
        turnstile_development_token=turnstile_development_token,
        auth_token_cookie_name=auth_token_cookie_name_val,
        id_token_cookie_name=id_token_cookie_name_val,
        assembly=assembly_data,
    )
    # The dev-UI copies follow the same rule as the runtime bind sources.
    scrub_inactive_frontend_tokens(dev_ui_dir, dev_ui_config, DEV_UI_FRONTEND_MODE_FILES)

    proxy_build_context = env_main.entries.get("PROXY_BUILD_CONTEXT", (None, None))[1]
    default_proxy_context = defaults.get("proxy_build_context", "")
    if is_placeholder(proxy_build_context):
        update_env_value(env_main, "PROXY_BUILD_CONTEXT", default_proxy_context)
    else:
        normalized_current = _normalize_path(proxy_build_context)
        normalized_default = _normalize_path(default_proxy_context)
        if normalized_default and normalized_current and normalized_current != normalized_default:
            if ".kdcube/kdcube-ai-app" in normalized_current:
                update_env_value(env_main, "PROXY_BUILD_CONTEXT", default_proxy_context)

    for key, default_key in [
        ("PROXY_DOCKERFILE_PATH", "proxy_dockerfile_path"),
        ("NGINX_PROXY_CONFIG_FILE_PATH", "nginx_proxy_config"),
    ]:
        value = env_main.entries.get(key, (None, None))[1]
        if is_placeholder(value):
            default_value = defaults.get(default_key, "")
            if default_value:
                update_env_value(env_main, key, default_value)
            else:
                update_env_value(env_main, key, ask(console, f"{key} (relative to PROXY_BUILD_CONTEXT)"))

    _autosave()

    update_env_value(env_main, "KDCUBE_COMPOSE_MODE", compose_mode)

    if descriptor_workspace_mode:
        reset_env_file(
            env_ingress,
            {
                "GATEWAY_COMPONENT": "ingress",
                "PLATFORM_DESCRIPTORS_DIR": "/config",
            },
        )
        reset_env_file(
            env_proc,
            {
                "GATEWAY_COMPONENT": "proc",
                "PLATFORM_DESCRIPTORS_DIR": "/config",
            },
        )
        reset_env_file(
            env_metrics,
            {
                "GATEWAY_COMPONENT": "proc",
                "PLATFORM_DESCRIPTORS_DIR": "/config",
            },
        )
        if compose_mode != "all-in-one":
            for key in (
                "POSTGRES_HOST",
                "POSTGRES_PORT",
                "POSTGRES_USER",
                "POSTGRES_PASSWORD",
                "POSTGRES_DATABASE",
                "POSTGRES_SSL",
                "POSTGRES_SSL_MODE",
                "POSTGRES_SSL_ROOT_CERT",
                "PGUSER",
                "PGPASSWORD",
                "PGDATABASE",
                "REDIS_HOST",
                "REDIS_PORT",
                "REDIS_PASSWORD",
                "REDIS_DB",
                "REDIS_URL",
            ):
                remove_env_key(env_main, key)

    save_env_file(env_main)
    save_env_file(env_ingress)
    save_env_file(env_proc)
    save_env_file(env_metrics)
    save_env_file(env_pg)
    save_env_file(env_proxy)

    return {
        ".env": str(env_main.path),
        ".env.ingress": str(env_ingress.path),
        ".env.proc": str(env_proc.path),
        ".env.metrics": str(env_metrics.path),
        ".env.postgres.setup": str(env_pg.path),
        ".env.proxylogin": str(env_proxy.path),
    }, runtime_secrets


def _report_hub_signer_bootstrap(console: Console, result: subprocess.CompletedProcess) -> None:
    from kdcube_cli.hub_signers import public_bootstrap_created_lines, public_bootstrap_failure

    if result.returncode != 0:
        raise SystemExit(
            "Connection Hub signing secret bootstrap failed; application startup refused."
            + public_bootstrap_failure(result.stdout)
        )
    for line in public_bootstrap_created_lines(result.stdout):
        console.print(line)
    console.print("Connection Hub signing secrets verified in the selected provider.")


def run_setup(
    console: Console,
    *,
    repo_root: Optional[Path] = None,
    workdir: Optional[Path] = None,
    install_mode: Optional[str] = None,
    release_ref: Optional[str] = None,
    docker_namespace: Optional[str] = None,
    dry_run: bool = False,
    runtime_workdir: Optional[Path] = None,
    path_warnings: Optional[list[str]] = None,
) -> None:
    install_mode = (install_mode or os.getenv("KDCUBE_INSTALL_MODE", "upstream")).strip().lower()
    if not dry_run:
        dry_run = parse_bool(os.getenv("KDCUBE_DRY_RUN", "")) is True
    env_release_ref = os.getenv("KDCUBE_RELEASE_REF", "").strip()
    env_docker_namespace = os.getenv("KDCUBE_DOCKER_NAMESPACE", "").strip()
    if not release_ref and env_release_ref:
        release_ref = env_release_ref
    if not docker_namespace and env_docker_namespace:
        docker_namespace = env_docker_namespace

    if repo_root is not None:
        repo_root = repo_root.expanduser().resolve()
        ai_app_root = repo_root / "app/ai-app"
        if not (ai_app_root / "deployment/docker/all_in_one_kdcube/docker-compose.yaml").exists():
            raise FileNotFoundError(
                f"Could not find deployment/docker/all_in_one_kdcube under {ai_app_root}"
            )
        lib_root = ai_app_root / "src/kdcube-ai-app"
        if not (lib_root / "kdcube_ai_app").exists():
            raise FileNotFoundError(f"Could not locate kdcube_ai_app under {lib_root}")
    else:
        lib_root = discover_lib_root()
        ai_app_root = find_ai_app_root(lib_root)
        if ai_app_root is None:
            ai_app_root = prompt_for_ai_app_root(console)
        if lib_root is None:
            console.print("[yellow]Could not infer lib root; using ai-app root instead.[/yellow]")
            lib_root = ai_app_root

    if workdir is None:
        workdir_env = os.getenv("KDCUBE_WORKDIR", "").strip()
        if workdir_env:
            workdir = Path(workdir_env).expanduser().resolve()
            console.print(f"[dim]Using workdir from environment:[/dim] {workdir}")
        else:
            default_workdir = str(Path.home() / ".kdcube" / "kdcube-runtime")
            workdir = Path(
                ask(console, "Compose workdir (config+data root)", default=default_workdir)
            ).expanduser().resolve()
    else:
        workdir = workdir.expanduser().resolve()

    env_descriptors_location = os.getenv("KDCUBE_DESCRIPTORS_LOCATION", "").strip()
    env_descriptor = os.getenv("KDCUBE_ASSEMBLY_DESCRIPTOR_PATH", "").strip()
    base_workdir = workdir
    tenant_hint: Optional[str] = None
    project_hint: Optional[str] = None
    if env_descriptors_location:
        source_assembly = load_release_descriptor_soft(Path(env_descriptors_location).expanduser().resolve() / "assembly.yaml")
        tenant_hint, project_hint = descriptor_context_from_assembly(source_assembly)
    elif env_descriptor:
        source_assembly = load_release_descriptor_soft(Path(env_descriptor).expanduser().resolve())
        tenant_hint, project_hint = descriptor_context_from_assembly(source_assembly)

    concrete_workdir = bool((workdir / "config").exists() or (workdir / "data").exists() or (workdir / "logs").exists())
    namespaced_name = workspace_namespace(tenant_hint, project_hint)
    if not concrete_workdir and workdir.name != namespaced_name and "__" not in workdir.name:
        workdir = workspace_runtime_dir(workdir, tenant_hint, project_hint).resolve()

    config_dir = workdir / "config"
    data_dir = workdir / "data"
    logs_dir = workdir / "logs"

    # Resolve compose mode before generating env files.
    compose_mode_env = os.getenv("KDCUBE_COMPOSE_MODE", "").strip()
    compose_mode = compose_mode_env
    release_descriptor_path = None
    release_descriptor = {}
    secrets_descriptor_path = None
    secrets_descriptor: Dict[str, object] = {}
    bundles_descriptor_path = None
    bundles_descriptor: Dict[str, object] = {}
    bundles_secrets_path = None
    bundles_secrets: Dict[str, object] = {}
    gateway_descriptor_path = None
    gateway_descriptor: Dict[str, object] = {}
    env_secrets_descriptor = os.getenv("KDCUBE_SECRETS_DESCRIPTOR_PATH", "").strip()
    env_bundles_descriptor = os.getenv("KDCUBE_BUNDLES_DESCRIPTOR_PATH", "").strip()
    env_bundles_secrets = os.getenv("KDCUBE_BUNDLES_SECRETS_PATH", "").strip()
    env_gateway_descriptor = os.getenv("KDCUBE_GATEWAY_DESCRIPTOR_PATH", "").strip()
    skip_assembly_prompt = parse_bool(os.getenv("KDCUBE_ASSEMBLY_SKIP", "")) is True
    def _env_flag(name: str) -> Optional[bool]:
        raw = os.getenv(name, "").strip().lower()
        if not raw:
            return None
        if raw in {"1", "true", "yes", "y", "on"}:
            return True
        if raw in {"0", "false", "no", "n", "off"}:
            return False
        return None
    env_use_frontend = _env_flag("KDCUBE_ASSEMBLY_USE_FRONTEND")
    use_descriptor_bundles = _env_flag("KDCUBE_ASSEMBLY_USE_BUNDLES")
    use_descriptor_frontend = _env_flag("KDCUBE_ASSEMBLY_USE_FRONTEND")
    use_descriptor_platform = _env_flag("KDCUBE_ASSEMBLY_USE_PLATFORM")
    use_bundles_descriptor = _env_flag("KDCUBE_USE_BUNDLES_DESCRIPTOR")
    use_bundles_secrets = _env_flag("KDCUBE_USE_BUNDLES_SECRETS")
    default_descriptor_bootstrap = os.getenv(
        "KDCUBE_DEFAULT_DESCRIPTOR_BOOTSTRAP", ""
    ).lower() in {"1", "true", "yes", "on"}
    if env_descriptors_location:
        staged_descriptors = stage_descriptor_directory(
            config_dir,
            source_dir=Path(env_descriptors_location),
            ai_app_root=ai_app_root,
            require_complete=True,
        )
        staged_assembly = staged_descriptors.get("assembly") or {}
        env_descriptor = str(staged_descriptors["assembly_path"])
        env_secrets_descriptor = str(staged_descriptors["secrets_path"] or "")
        env_bundles_descriptor = str(staged_descriptors["bundles_path"] or "")
        env_bundles_secrets = str(staged_descriptors["bundles_secrets_path"] or "")
        env_gateway_descriptor = str(staged_descriptors["gateway_path"] or "")
        use_descriptor_bundles = bool(_get_nested(staged_assembly, "bundles"))
        _staged_fd = _get_nested(staged_assembly, "frontend")
        use_descriptor_frontend = bool(
            isinstance(_staged_fd, dict)
            and (_get_nested(_staged_fd, "build", "repo") or _staged_fd.get("image"))
        )
        use_descriptor_platform = False
        use_bundles_descriptor = bool(staged_descriptors["bundles_path"])
        use_bundles_secrets = bool(staged_descriptors["bundles_secrets_path"])
        os.environ["KDCUBE_ASSEMBLY_DESCRIPTOR_PATH"] = env_descriptor
        os.environ["KDCUBE_SECRETS_DESCRIPTOR_PATH"] = env_secrets_descriptor
        os.environ["KDCUBE_BUNDLES_DESCRIPTOR_PATH"] = env_bundles_descriptor
        os.environ["KDCUBE_BUNDLES_SECRETS_PATH"] = env_bundles_secrets
        os.environ["KDCUBE_GATEWAY_DESCRIPTOR_PATH"] = env_gateway_descriptor
        os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "1" if use_descriptor_bundles else "0"
        os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "1" if use_descriptor_frontend else "0"
        os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
        os.environ["KDCUBE_USE_BUNDLES_DESCRIPTOR"] = "1" if use_bundles_descriptor else "0"
        os.environ["KDCUBE_USE_BUNDLES_SECRETS"] = "1" if use_bundles_secrets else "0"
    if (config_dir / ".env").exists():
        env_existing = load_env_file(config_dir / ".env")
        existing_mode = env_existing.entries.get("KDCUBE_COMPOSE_MODE", (None, None))[1]
        if existing_mode:
            compose_mode = existing_mode.strip()
        existing_assembly = (config_dir / "assembly.yaml").resolve()
        existing_secrets = (config_dir / "secrets.yaml").resolve()
        existing_bundles = (config_dir / "bundles.yaml").resolve()
        existing_bundles_secrets = (config_dir / "bundles.secrets.yaml").resolve()
        existing_gateway = (config_dir / "gateway.yaml").resolve()
        if existing_assembly.exists():
            release_descriptor_path = str(existing_assembly)
        if existing_secrets.exists():
            secrets_descriptor_path = str(existing_secrets)
        if existing_bundles.exists():
            bundles_descriptor_path = str(existing_bundles)
        if existing_bundles_secrets.exists():
            bundles_secrets_path = str(existing_bundles_secrets)
        if existing_gateway.exists():
            gateway_descriptor_path = str(existing_gateway)
    if env_descriptor and (use_descriptor_bundles or use_descriptor_frontend or use_descriptor_platform):
        release_descriptor_path = env_descriptor

    if (
        not skip_assembly_prompt
        and not env_descriptors_location
        and not env_descriptor
        and not release_descriptor_path
    ):
        staged_defaults = stage_descriptor_directory(
            config_dir,
            source_dir=None,
            ai_app_root=ai_app_root,
            require_complete=False,
        )
        release_descriptor_path = str(staged_defaults["assembly_path"])
        secrets_descriptor_path = str(staged_defaults["secrets_path"])
        bundles_descriptor_path = str(staged_defaults["bundles_path"])
        bundles_secrets_path = str(staged_defaults["bundles_secrets_path"])
        gateway_descriptor_path = str(staged_defaults["gateway_path"])
        release_descriptor = dict(staged_defaults.get("assembly") or {})
        secrets_descriptor = dict(staged_defaults.get("secrets") or {})
        bundles_descriptor = dict(staged_defaults.get("bundles") or {})
        bundles_secrets = dict(staged_defaults.get("bundles_secrets") or {})
        gateway_descriptor = dict(staged_defaults.get("gateway") or {})
        use_bundles_descriptor = True
        use_bundles_secrets = True
        default_descriptor_bootstrap = True
        os.environ["KDCUBE_DEFAULT_DESCRIPTOR_BOOTSTRAP"] = "1"
        os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "0"

    if skip_assembly_prompt:
        release_descriptor_path = None
    elif (
        not default_descriptor_bootstrap
        and not compose_mode
        and (not env_descriptor or (use_descriptor_bundles is None and use_descriptor_frontend is None and use_descriptor_platform is None))
    ):
        default_assembly = str((workdir / "config" / "assembly.yaml").resolve())
        release_descriptor_path = ask(console, "Assembly descriptor path (assembly.yaml)", default=default_assembly)
        source_path_obj = Path(release_descriptor_path).expanduser()
        release_descriptor_path = str(source_path_obj)
        staged = stage_assembly_descriptor(
            Path(default_assembly),
            source_path=source_path_obj,
            ai_app_root=ai_app_root,
        )
        if os.getenv("KDCUBE_ASSEMBLY_USER_SUPPLIED", "") == "":
            user_supplied = source_path_obj.resolve() != Path(default_assembly).resolve()
            os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "1" if user_supplied else "0"
        if staged and Path(default_assembly).exists():
            release_descriptor_path = default_assembly
            # Defer compose mode selection until after descriptor is loaded.
        else:
            release_descriptor_path = None
            compose_mode = "all-in-one"
    elif env_descriptor and not skip_assembly_prompt:
        default_assembly = str((workdir / "config" / "assembly.yaml").resolve())
        staged = stage_assembly_descriptor(
            Path(default_assembly),
            source_path=Path(env_descriptor),
            ai_app_root=ai_app_root,
        )
        if os.getenv("KDCUBE_ASSEMBLY_USER_SUPPLIED", "") == "":
            user_supplied = Path(env_descriptor).expanduser().resolve() != Path(default_assembly).resolve()
            os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "1" if user_supplied else "0"
        if staged and Path(default_assembly).exists():
            release_descriptor_path = default_assembly
        else:
            release_descriptor_path = None

    if env_secrets_descriptor:
        default_secrets = str((workdir / "config" / "secrets.yaml").resolve())
        staged = stage_secrets_descriptor(
            Path(default_secrets),
            source_path=Path(env_secrets_descriptor),
            ai_app_root=ai_app_root,
        )
        if staged and Path(default_secrets).exists():
            secrets_descriptor_path = default_secrets
        else:
            secrets_descriptor_path = None

    if env_bundles_descriptor:
        default_bundles = str((workdir / "config" / "bundles.yaml").resolve())
        staged = stage_bundles_descriptor(
            Path(default_bundles),
            source_path=Path(env_bundles_descriptor),
            ai_app_root=ai_app_root,
        )
        if staged and Path(default_bundles).exists():
            bundles_descriptor_path = default_bundles
        else:
            bundles_descriptor_path = None

    if env_bundles_secrets:
        default_bundles_secrets = str((workdir / "config" / "bundles.secrets.yaml").resolve())
        staged = stage_bundles_secrets_descriptor(
            Path(default_bundles_secrets),
            source_path=Path(env_bundles_secrets),
            ai_app_root=ai_app_root,
        )
        if staged and Path(default_bundles_secrets).exists():
            bundles_secrets_path = default_bundles_secrets
        else:
            bundles_secrets_path = None

    if env_gateway_descriptor:
        gateway_descriptor_path = str(Path(env_gateway_descriptor).expanduser().resolve())

    descriptor_host_managed_infra = False
    if release_descriptor_path:
        descriptor_path = Path(release_descriptor_path).expanduser()
        if descriptor_path.exists():
            release_descriptor = load_release_descriptor(descriptor_path)
            descriptor_host_managed_infra = descriptor_uses_host_managed_infra(release_descriptor)
            if use_descriptor_frontend is True:
                compose_mode = "custom-ui-managed-infra"
            elif use_descriptor_frontend is False:
                if descriptor_host_managed_infra and not compose_mode_env:
                    compose_mode = "custom-ui-managed-infra"
                elif not compose_mode_env:
                    compose_mode = "all-in-one"
            elif isinstance(release_descriptor, dict):
                _fd = release_descriptor.get("frontend")
                _has_ui_source = isinstance(_fd, dict) and bool(
                    _get_nested(_fd, "build", "repo") or _fd.get("image")
                )
                if _has_ui_source or (descriptor_host_managed_infra and not compose_mode_env):
                    compose_mode = "custom-ui-managed-infra"
                elif not compose_mode_env:
                    compose_mode = "all-in-one"
            elif not compose_mode_env:
                compose_mode = "all-in-one"
            if isinstance(release_descriptor, dict) and use_descriptor_frontend is not True:
                _fd = release_descriptor.get("frontend")
                _has_ui_source = isinstance(_fd, dict) and bool(
                    _get_nested(_fd, "build", "repo") or _fd.get("image")
                )
                if not _has_ui_source and not (descriptor_host_managed_infra and not compose_mode_env):
                    compose_mode = "all-in-one"
            if descriptor_host_managed_infra and compose_mode == "custom-ui-managed-infra" and not compose_mode_env:
                console.print(
                    "[dim]Assembly uses host-managed Postgres/Redis; selecting custom-ui-managed-infra compose mode.[/dim]"
                )
    if env_use_frontend is False and not compose_mode_env and not descriptor_host_managed_infra:
        compose_mode = "all-in-one"

    if bundles_descriptor_path:
        bundles_path = Path(bundles_descriptor_path).expanduser()
        if bundles_path.exists():
            bundles_descriptor = load_release_descriptor(bundles_path)
        else:
            bundles_descriptor_path = None

    if bundles_secrets_path:
        bundles_secrets_file = Path(bundles_secrets_path).expanduser()
        if bundles_secrets_file.exists():
            bundles_secrets = load_release_descriptor(bundles_secrets_file)
        else:
            bundles_secrets_path = None

    if secrets_descriptor_path:
        secrets_path = Path(secrets_descriptor_path).expanduser()
        if secrets_path.exists():
            secrets_descriptor = load_release_descriptor(secrets_path)

    if gateway_descriptor_path:
        gateway_path = Path(gateway_descriptor_path).expanduser()
        if gateway_path.exists():
            gateway_descriptor = load_gateway_descriptor(gateway_path)

    if compose_mode == "custom-ui-managed-infra":
        docker_dir = ai_app_root / "deployment/docker/custom-ui-managed-infra"
    else:
        docker_dir = ai_app_root / "deployment/docker/all_in_one_kdcube"

    sample_env_dir = docker_dir / "sample_env"
    if not sample_env_dir.exists():
        raise FileNotFoundError(f"Missing sample_env at {sample_env_dir}")

    ctx = PathsContext(
        lib_root=lib_root,
        ai_app_root=ai_app_root,
        docker_dir=docker_dir,
        sample_env_dir=sample_env_dir,
        workdir=workdir,
        config_dir=config_dir,
        data_dir=data_dir,
    )

    ensure_env_files(config_dir, sample_env_dir)
    ensure_nginx_configs(config_dir, ai_app_root, docker_dir)
    ensure_local_dirs(data_dir, logs_dir)
    console.print("Launching setup wizard...")
    env_paths, runtime_secrets = gather_configuration(
        console,
        ctx,
        release_descriptor_path=release_descriptor_path,
        release_descriptor=release_descriptor,
        secrets_descriptor_path=secrets_descriptor_path,
        bundles_descriptor_path=bundles_descriptor_path,
        bundles_secrets_path=bundles_secrets_path,
        bundles_descriptor=bundles_descriptor,
        bundles_secrets_descriptor=bundles_secrets,
        gateway_descriptor=gateway_descriptor,
        secrets_descriptor=secrets_descriptor,
        compose_mode=compose_mode,
        use_descriptor_bundles=use_descriptor_bundles,
        use_descriptor_frontend=use_descriptor_frontend,
        use_bundles_descriptor=use_bundles_descriptor,
        use_bundles_secrets=use_bundles_secrets,
        runtime_workdir=runtime_workdir,
        path_warnings=path_warnings,
    )
    env_main = load_env_file(config_dir / ".env")
    env_proc = load_env_file(config_dir / ".env.proc")
    runtime_assembly = load_release_descriptor(config_dir / "assembly.yaml")
    try:
        use_proxy_login = proxy_login_enabled(runtime_assembly)
        profile_args = compose_profile_args(runtime_assembly)
    except ComposeProfileConfigurationError as exc:
        raise SystemExit(f"Invalid proxy-login descriptor configuration: {exc}") from exc

    try:
        final_assembly = load_release_descriptor_soft(Path(release_descriptor_path).expanduser()) if release_descriptor_path else {}
        install_tenant, install_project = descriptor_context_from_assembly(final_assembly)
        if default_descriptor_bootstrap:
            # Only the installer-staged defaults get parameterized — never an
            # operator-supplied descriptor set.
            unfilled = parameterize_default_bundle_descriptors(
                config_dir,
                tenant=install_tenant,
                project=install_project,
                public_host=os.getenv("KDCUBE_PUBLIC_HOST", "").strip() or None,
                admin_email=os.getenv("KDCUBE_ADMIN_EMAIL", "").strip() or None,
            )
            report_unfilled_descriptor_slots(config_dir, unfilled, console=console)
        meta = {
            "install_mode": install_mode or "upstream",
            "platform_ref": release_ref or "",
            "dockerhub_namespace": docker_namespace or "",
            "repo_root": str(repo_root),
            "tenant": install_tenant or DEFAULT_WORKSPACE_TENANT,
            "project": install_project or DEFAULT_WORKSPACE_PROJECT,
            "workspace_namespace": workspace_namespace(install_tenant, install_project),
            "workspace_root": str(base_workdir),
            "runtime_workdir": str(workdir),
        }
        # Keep the compose project name an earlier start recorded (compose_project.record_project).
        try:
            previous = json.loads((config_dir / "install-meta.json").read_text())
        except (OSError, ValueError):
            previous = {}
        if isinstance(previous, dict) and previous.get("compose_project"):
            meta["compose_project"] = previous["compose_project"]
        (config_dir / "install-meta.json").write_text(json.dumps(meta, indent=2))
    except Exception:
        pass

    console.print("\n[bold]Env files:[/bold]")
    for name, path in env_paths.items():
        console.print(f"  {name}: {path}")
    console.print("\n[dim]Review/edit these files before building images if needed.[/dim]")
    console.print("[dim]Build contexts (from .env):[/dim]")
    ui_ctx = env_main.entries.get("UI_BUILD_CONTEXT", (None, None))[1]
    proxy_ctx = env_main.entries.get("PROXY_BUILD_CONTEXT", (None, None))[1]
    console.print(f"  UI_BUILD_CONTEXT={ui_ctx}")
    console.print(f"  PROXY_BUILD_CONTEXT={proxy_ctx}")

    console.print("\n[dim]Workspace descriptors:[/dim]")
    for name in CANONICAL_DESCRIPTOR_FILENAMES:
        path = config_dir / name
        if path.exists():
            console.print(f"  {name}: {path}")

    console.print("\n[dim]Small coffee break:[/dim] ☕\n")

    if dry_run:
        prepare_only = parse_bool(os.getenv("KDCUBE_INIT_PREPARE_ONLY", "")) is True
        if prepare_only:
            console.print(f"[bold]Init prepared runtime:[/bold] Docker start was not executed. Workdir: {workdir}")
            if install_tenant and install_project:
                console.print(
                    "[bold]Next:[/bold] "
                    f"kdcube start --tenant {shlex.quote(install_tenant)} "
                    f"--project {shlex.quote(install_project)}"
                )
            else:
                console.print(f"[bold]Next:[/bold] kdcube start --workdir {shlex.quote(str(workdir))}")
        else:
            console.print(f"[bold]Dry run:[/bold] no Docker actions will be executed. Workdir: {workdir}")
        console.print("\n[bold]Env files:[/bold]")
        for name, path in env_paths.items():
            console.print(f"  {name}: {path}")
        if parse_bool(os.getenv("KDCUBE_DRY_RUN_PRINT_ENV", "")) is True:
            for name, path in env_paths.items():
                try:
                    content = Path(path).read_text()
                except Exception as exc:
                    console.print(f"[red]Failed to read {name} ({path}): {exc}[/red]")
                    continue
                console.print(f"\n[bold]{name}[/bold] — {path}\n")
                console.print(content.rstrip())
        if runtime_secrets:
            console.print("\n[bold]Runtime secrets to inject:[/bold]")
            for key in sorted(runtime_secrets.keys()):
                console.print(f"  - {key}")
            apply_runtime_secrets_to_file_descriptors(
                config_dir=config_dir,
                runtime_secrets=runtime_secrets,
            )
            console.print("[dim]Secrets persisted to staged descriptors.[/dim]")
        ensure_generated_runtime_secrets(config_dir)
        return

    if install_mode == "release":
        console.print("[bold]Release mode[/bold]: pull prebuilt images from DockerHub.")
        if not docker_namespace:
            docker_namespace = "kdcube"
        tag = release_ref or ask(console, "Release version (platform.ref)")
        if ask_confirm(console, f"Pull platform images ({docker_namespace}, tag {tag})?", default=True):
            images = [
                "kdcube-chat-ingress",
                "kdcube-chat-proc",
                "kdcube-metrics",
                "kdcube-postgres-setup",
                "kdcube-web-ui",
                "kdcube-web-proxy",
                "kdcube-secrets",
                "py-code-exec",
            ]
            if use_proxy_login:
                images.append(PROXYLOGIN_SERVICE)
            try:
                for image in images:
                    subprocess.run(
                        ["docker", "pull", f"{docker_namespace}/{image}:{tag}"],
                        check=True,
                    )
                    subprocess.run(
                        ["docker", "tag", f"{docker_namespace}/{image}:{tag}",
                         f"{image}:{image_tag(config_dir / '.env')}"],
                        check=True,
                    )
            except FileNotFoundError:
                console.print("[red]Docker not found. Please install Docker and rerun.[/red]")
            except subprocess.CalledProcessError:
                console.print("[red]Docker pull/tag failed. Check the output and retry.[/red]")
            else:
                from kdcube_cli.deployment_provenance import (
                    DeploymentProvenanceError,
                    record_compose_image_receipts,
                    release_source_identity,
                )

                release_services = [
                    "chat-ingress",
                    "chat-proc",
                    "metrics",
                    "postgres-setup",
                    "web-ui",
                    "web-proxy",
                    "kdcube-secrets",
                ]
                if use_proxy_login:
                    release_services.append(PROXYLOGIN_SERVICE)
                try:
                    record_compose_image_receipts(
                        workdir=ctx.workdir,
                        docker_dir=ctx.docker_dir,
                        env_file=config_dir / ".env",
                        source=release_source_identity(
                            repository=docker_namespace,
                            ref=tag,
                        ),
                        services=release_services,
                        profile_args=profile_args,
                        extra_images={"py-code-exec": f"py-code-exec:{image_tag(config_dir / '.env')}"},
                    )
                except DeploymentProvenanceError as exc:
                    raise SystemExit(
                        f"Platform images were pulled, but their deployment source receipt failed: {exc}"
                    ) from exc
    else:
        if ask_confirm(
            console,
            "Build core platform images (includes py-code-exec)?",
            default=True,
        ):
            compose_build_succeeded = False
            exec_build_succeeded = False
            build_services: list[str] = []
            missing = missing_build_keys(env_main)
            if missing:
                console.print("[yellow]Skipping build — missing required build settings in .env:[/yellow]")
                for key in missing:
                    console.print(f"  - {key}")
                console.print("[yellow]Fill these in .env and rerun the build step.[/yellow]")
            else:
                try:
                    ui_image_override = env_main.entries.get("KDCUBE_UI_IMAGE", (None, None))[1]
                    build_services = [
                        "chat-ingress",
                        "chat-proc",
                        "metrics",
                        "web-proxy",
                        "postgres-setup",
                        "kdcube-secrets",
                    ]
                    if use_proxy_login:
                        build_services.append(PROXYLOGIN_SERVICE)
                    if not (ui_image_override and not is_placeholder(ui_image_override)):
                        build_services.append("web-ui")
                    subprocess.run(
                        [
                            *compose_command(config_dir / ".env"),
                            *profile_args,
                            "build",
                            *build_services,
                        ],
                        cwd=ctx.docker_dir,
                        check=True,
                        env=compose_env(config_dir / ".env"),
                    )
                    compose_build_succeeded = True
                except FileNotFoundError:
                    console.print("[red]Docker not found. Please install Docker and rerun the build step.[/red]")
                except subprocess.CalledProcessError:
                    console.print("[red]Docker compose build failed. Check the output and retry.[/red]")
                from kdcube_cli.docker_storage import (
                    KDCUBE_BUILT_IMAGE_LABEL,
                    image_id,
                    remove_superseded_image,
                )

                exec_image = f"py-code-exec:{image_tag(config_dir / '.env')}"
                previous_exec_image_id = image_id(exec_image)
                try:
                    subprocess.run(
                        ["docker", "build", "--label", KDCUBE_BUILT_IMAGE_LABEL, "-t", exec_image,
                         "-f", "Dockerfile_Exec", "../../.."],
                        cwd=ctx.docker_dir,
                        check=True,
                    )
                    exec_build_succeeded = True
                    remove_superseded_image(exec_image, previous_exec_image_id)
                except FileNotFoundError:
                    console.print("[red]Docker not found. Please install Docker and rerun the build step.[/red]")
                except subprocess.CalledProcessError:
                    console.print("[red]Docker build failed. Check the output and retry.[/red]")
                if compose_build_succeeded and exec_build_succeeded:
                    from kdcube_cli.deployment_provenance import (
                        DeploymentProvenanceError,
                        record_compose_image_receipts,
                    )

                    try:
                        record_compose_image_receipts(
                            workdir=ctx.workdir,
                            docker_dir=ctx.docker_dir,
                            env_file=config_dir / ".env",
                            repo_root=repo_root,
                            services=build_services,
                            profile_args=profile_args,
                            extra_images={"py-code-exec": f"py-code-exec:{image_tag(config_dir / '.env')}"},
                        )
                    except DeploymentProvenanceError as exc:
                        raise SystemExit(
                            f"Platform images were built, but their deployment source receipt failed: {exc}"
                        ) from exc

    if ask_confirm(console, "Run docker compose now?", default=True):
        runtime_env = None
        try:
            try:
                start_assembly = load_release_descriptor(config_dir / "assembly.yaml")
                vault_config = validate_host_vault_assembly_for_start(
                    start_assembly,
                    workdir=ctx.workdir,
                )
                # A configured vault is a startup dependency: Compose leaves every
                # service behind kdcube-secrets in Created while it is unreachable.
                vault_state = ensure_host_vault_running(
                    vault_config,
                    start_assembly,
                    ai_app_root=ctx.ai_app_root,
                )
            except HostVaultConfigurationError as exc:
                raise SystemExit(f"Host-vault startup preflight failed: {exc}") from exc
            if vault_state.describe():
                console.print(f"[dim]{vault_state.describe()}[/dim]")
            # Advisory only: a certificate near or past expiry never fails the start.
            for level, message in startup_certificate_messages(vault_config, start_assembly):
                console.print(
                    message,
                    style="bold red" if level == "error" else "yellow",
                    markup=False,
                    highlight=False,
                )
            maybe_remove_legacy_containers(console)
            token_overrides = generate_runtime_tokens()
            runtime_env = write_env_overlay(config_dir / ".env", token_overrides)
            runtime_secrets_provider = normalize_secrets_provider(
                _get_nested(start_assembly, "secrets", "provider"),
                default="secrets-service",
            )
            use_secrets_service_runtime = runtime_secrets_provider == "secrets-service"
            base_cmd = [
                *compose_command(runtime_env),
                *profile_args,
            ]
            if not use_proxy_login:
                remove_proxy_login_if_running(console, ctx, runtime_env)
            build_flag = ["--build"] if install_mode != "release" else []
            force_recreate_flag = ["--force-recreate"] if install_mode != "release" else []
            if runtime_secrets and use_secrets_service_runtime:
                # Start secrets service first so secrets are available before ingress/proc boot.
                subprocess.run(
                    [*base_cmd, "up", "-d", "--force-recreate", *build_flag, "kdcube-secrets"],
                    cwd=ctx.docker_dir,
                    check=True,
                    env=compose_env(runtime_env),
                )
                apply_runtime_secrets(console, ctx, runtime_secrets, runtime_env)
            elif runtime_secrets and runtime_secrets_provider == "secrets-file":
                apply_runtime_secrets_to_file_descriptors(
                    config_dir=config_dir,
                    runtime_secrets=runtime_secrets,
                )
                ensure_generated_runtime_secrets(config_dir)
                console.print("[dim]Applied runtime secrets to staged secrets-file descriptors.[/dim]")
            elif runtime_secrets:
                console.print(
                    f"[yellow]Runtime secret injection is only supported for the secrets-service provider; "
                    f"provider is '{runtime_secrets_provider}', so CLI sidecar injection is skipped.[/yellow]"
                )

            services = list_compose_services(
                ctx,
                runtime_env,
                profile_args=profile_args,
            )
            if services:
                console.print(f"[dim]Compose services:[/dim] {', '.join(sorted(services))}")
            if runtime_secrets and use_secrets_service_runtime and services:
                filtered = [svc for svc in services if "secret" not in svc.lower()]
                excluded = [svc for svc in services if svc not in filtered]
                services = filtered
                if excluded:
                    console.print(f"[yellow]Excluding services:[/yellow] {', '.join(sorted(excluded))}")
                if services:
                    console.print(f"[dim]Compose services (filtered):[/dim] {', '.join(sorted(services))}")
            no_deps_flag: List[str] = ["--no-deps"] if (runtime_secrets and use_secrets_service_runtime and services) else []
            no_recreate_flag: List[str] = []
            if runtime_secrets and use_secrets_service_runtime and not services:
                console.print(
                    "[yellow]Could not resolve compose services; running without --force-recreate to avoid restarting kdcube-secrets.[/yellow]"
                )
                force_recreate_flag = []
                no_recreate_flag = ["--no-recreate"]
            from kdcube_cli.hub_signers import (
                hub_signer_bootstrap_command, prepare_hub_signing_refs,
            )

            if prepare_hub_signing_refs(config_dir):
                bootstrapped = subprocess.run(
                    hub_signer_bootstrap_command(base_cmd, build=bool(build_flag)),
                    cwd=ctx.docker_dir, env=compose_env(runtime_env), capture_output=True,
                    check=False, text=True,
                )
                _report_hub_signer_bootstrap(console, bootstrapped)
            up_cmd = [*base_cmd, "up", "-d", *force_recreate_flag, *build_flag]
            if services:
                up_cmd = [*base_cmd, "up", "-d", *no_deps_flag, *force_recreate_flag, *build_flag, *services]
            elif no_recreate_flag:
                # Avoid rebuilding/recreating secrets when service list is unknown.
                up_cmd = [*base_cmd, "up", "-d", *no_recreate_flag]
            subprocess.run(
                up_cmd,
                cwd=ctx.docker_dir,
                check=True,
                env=compose_env(runtime_env),
            )
            if install_mode != "release":
                from kdcube_cli.deployment_provenance import (
                    DeploymentProvenanceError,
                    record_compose_image_receipts,
                )

                try:
                    record_compose_image_receipts(
                        workdir=ctx.workdir,
                        docker_dir=ctx.docker_dir,
                        env_file=config_dir / ".env",
                        repo_root=repo_root,
                        profile_args=profile_args,
                        running_only=True,
                    )
                except DeploymentProvenanceError as exc:
                    raise SystemExit(
                        f"Docker started the rebuilt stack, but its deployment source receipt failed: {exc}"
                    ) from exc
            console.print("[green]Docker compose started.[/green]")
            console.print("Open the UI:")
            proxy_http_port = (
                env_main.entries.get("KDCUBE_PROXY_HTTP_PORT", (None, None))[1]
                or env_main.entries.get("KDCUBE_UI_PORT", (None, None))[1]
                or "80"
            )
            routes_prefix = resolve_frontend_routes_prefix(
                env_main.entries.get("PATH_TO_FRONTEND_CONFIG_JSON", (None, None))[1]
            )
            proxy_url = build_ui_url(proxy_http_port, routes_prefix)
            console.print(f"  [link={proxy_url}]{proxy_url}[/link]")
        except FileNotFoundError:
            console.print("[red]Docker not found. Please install Docker and rerun.[/red]")
        except subprocess.CalledProcessError:
            console.print("[red]Docker compose up failed. Check the output and retry.[/red]")
        finally:
            if runtime_env and runtime_env.exists():
                runtime_env.unlink(missing_ok=True)
    elif runtime_secrets:
        console.print(
            "[yellow]LLM secrets were provided but docker compose was not started. "
            "If your assembly uses the secrets-service provider, start compose and inject secrets via the sidecar.[/yellow]"
        )


def main() -> None:
    console = Console()
    console.print(
        Panel.fit(
            "KDCube Platform Setup\nQuick-start Docker Compose wizard",
            title="kdcube-cli",
        )
    )
    console.print("[dim]Tip: type 'q' at any prompt to exit.[/dim]\n")

    try:
        run_setup(console)
    except SystemExit as exc:
        console.print(f"[yellow]{exc}[/yellow]")
    except KeyboardInterrupt:
        console.print("\n[yellow]Setup cancelled.[/yellow]")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
