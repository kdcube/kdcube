import logging
import os
import time
from datetime import datetime
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings
from kdcube_ai_app.infra.secrets import records
from kdcube_ai_app.infra.redis.policy import DEFAULT_REDIS_MONITOR_PROBE_TIMEOUT_SEC
from kdcube_ai_app.apps.chat.sdk.data_bus_transient_config import DataBusTransientConfig  # noqa: F401

def _descriptors_dir() -> Path | None:
    raw = str(os.getenv("PLATFORM_DESCRIPTORS_DIR") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _descriptor_path(*, env_name: str, filename: str, default: str) -> Path:
    explicit = str(os.getenv(env_name) or "").strip()
    if explicit:
        if explicit.startswith("file://"):
            parsed = urlparse(explicit)
            return Path(unquote(parsed.path)).expanduser()
        return Path(explicit).expanduser()
    descriptors_dir = _descriptors_dir()
    if descriptors_dir is not None:
        return descriptors_dir / filename
    return Path(default)


# SimpleIDP keeps its users in this file while Redis holds only a cache-version
# counter keyed by a hash of the path. Two services resolving different paths, or
# the same path on unshared volumes, would silently keep separate user sets, so
# the location is pinned here instead of being configurable per service.
SIMPLE_IDP_STORE_PATH = "/config/idp_users.json"


# ─── YAML helpers ─────────────────────────────────────────────────────────────

def _descriptor_cache_token(path: Path) -> tuple[str, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return str(path), stat.st_mtime_ns, stat.st_size


def _load_plain_yaml(path: Path) -> Any:
    token = _descriptor_cache_token(path)
    if token is None:
        return None
    return _load_plain_yaml_cached(*token)


@lru_cache(maxsize=8)
def _load_plain_yaml_cached(path_str: str, _mtime_ns: int, _size: int) -> Any:
    path = Path(path_str)
    try:
        return yaml.safe_load(path.read_text()) if path.exists() else None
    except Exception:
        return None


def _resolve_dotted_value(data: Any, dotted_path: str, *, secret_records: bool = False) -> Any:
    """The value at ``dotted_path`` (dotted keys and list ``id``s may contain dots).

    With ``secret_records``, a secret record (``_secret: v1``) is one leaf: the path ends at it with its
    value, and nothing lies beneath it."""
    if not dotted_path:
        return _secret_leaf(data) if secret_records else data
    cur: Any = data
    segments = [part for part in dotted_path.split(".") if part]
    idx = 0
    while idx < len(segments):
        if secret_records and records.is_record(cur):
            return None
        segment = segments[idx]
        if isinstance(cur, dict):
            if segment in cur:
                cur = cur.get(segment)
                idx += 1
                continue
            matched = False
            for end in range(len(segments), idx, -1):
                compound = ".".join(segments[idx:end])
                if compound in cur:
                    cur = cur.get(compound)
                    idx = end
                    matched = True
                    break
            if not matched:
                return None
            continue
        if isinstance(cur, list):
            if segment.isdigit():
                list_idx = int(segment)
                if list_idx < 0 or list_idx >= len(cur):
                    return None
                cur = cur[list_idx]
                idx += 1
                continue
            # Search list items by "id" field, supporting compound ids with dots
            found = None
            next_idx = idx
            for end in range(len(segments), idx, -1):
                compound = ".".join(segments[idx:end])
                for item in cur:
                    if isinstance(item, dict) and item.get("id") == compound:
                        found = item
                        next_idx = end
                        break
                if found is not None:
                    break
            if found is None:
                return None
            # Navigate into "config" section if present — b:<bundle_id>.<key>
            # resolves as bundle["config"]["<key>"], not bundle["<key>"]
            cur = found.get("config", found)
            idx = next_idx
            continue
        return None
    return _secret_leaf(cur) if secret_records else cur


def _secret_leaf(node: Any) -> Any:
    """A secret record's value; a malformed record reads as absent (never as its mapping), and is logged."""
    try:
        return records.leaf_value(node)
    except records.SecretRecordError:
        logging.getLogger(__name__).warning("code=secret_record_invalid step=global_secrets_descriptor")
        return None


def _load_assembly_plain(dotted_path: str) -> Any:
    return _resolve_dotted_value(
        _load_plain_yaml(
            _descriptor_path(
                env_name="ASSEMBLY_YAML_DESCRIPTOR_PATH",
                filename="assembly.yaml",
                default="/config/assembly.yaml",
            )
        ),
        dotted_path,
    )


def _load_bundles_plain(dotted_path: str) -> Any:
    data = _load_plain_yaml(
        _descriptor_path(
            env_name="BUNDLES_YAML_DESCRIPTOR_PATH",
            filename="bundles.yaml",
            default="/config/bundles.yaml",
        )
    )
    direct = _resolve_dotted_value(data, dotted_path)
    if direct is not None or not dotted_path:
        return direct
    for prefix in ("bundles.items", "bundles"):
        resolved = _resolve_dotted_value(data, f"{prefix}.{dotted_path}")
        if resolved is not None:
            return resolved
    return None


def _load_economics_plain(dotted_path: str) -> Any:
    return _resolve_dotted_value(
        _load_plain_yaml(
            _descriptor_path(
                env_name="ECONOMICS_YAML_DESCRIPTOR_PATH",
                filename="economics.yaml",
                default="/config/economics.yaml",
            )
        ),
        dotted_path,
    )


def economics_reservation_default(floor: str = "chat") -> float | None:
    """
    Platform reservation floor default (USD) from economics.yaml. Cached by file
    mtime (via _load_plain_yaml), so descriptor edits are picked up without a
    restart.

    A scalar is the canonical form (`reservation.<floor>: 2.0`); a `{amount: ...}`
    mapping is tolerated. Returns the amount only when it is a positive number;
    a value <= 0, missing, or unparseable means "no floor" (None).
    """
    node = _load_economics_plain(f"reservation.{floor}")
    if isinstance(node, dict):
        node = node.get("amount")
    try:
        amount = float(node) if node is not None else None
    except (TypeError, ValueError):
        return None
    return amount if (amount is not None and amount > 0) else None


def economics_price_tables() -> dict | None:
    """`price_tables:` section from economics.yaml — a runtime-read pricing
    catalog. Returns the mapping, or None when the section/file is absent."""
    node = _load_economics_plain("price_tables")
    return node if isinstance(node, dict) else None


def economics_llm_reference_service() -> dict | None:
    """`llm_reference_service:` section from economics.yaml — the single
    provider/service that anchors the token economy's USD<->token unit. Returns
    the mapping (e.g. {"provider": ..., "service_name": ...}), or None when the
    section/file is absent. Runtime-read, mtime-cached; never seeded."""
    node = _load_economics_plain("llm_reference_service")
    return node if isinstance(node, dict) else None


def economics_stripe_checkout() -> dict:
    """`stripe.checkout:` section from economics.yaml -- Stripe Checkout Session
    options (`automatic_tax`, `tax_id_collection`). Returns {} when the
    section/file is absent. Runtime-read, mtime-cached; never seeded."""
    node = _load_economics_plain("stripe.checkout")
    return dict(node) if isinstance(node, dict) else {}


def _load_global_secret_plain(dotted_path: str) -> Any:
    data = _load_plain_yaml(
        _descriptor_path(
            env_name="GLOBAL_SECRETS_YAML",
            filename="secrets.yaml",
            default="/config/secrets.yaml",
        )
    )
    if isinstance(data, dict) and isinstance(data.get("secrets"), dict):
        data = data.get("secrets")
    return _resolve_dotted_value(data, dotted_path, secret_records=True)


def _parse_plain_key(key: str) -> tuple[Path, str]:
    raw = str(key or "").strip()
    assembly_path = _descriptor_path(
        env_name="ASSEMBLY_YAML_DESCRIPTOR_PATH",
        filename="assembly.yaml",
        default="/config/assembly.yaml",
    )
    bundles_path = _descriptor_path(
        env_name="BUNDLES_YAML_DESCRIPTOR_PATH",
        filename="bundles.yaml",
        default="/config/bundles.yaml",
    )
    if not raw:
        return assembly_path, ""
    for prefix, path in {
        "a:": assembly_path,
        "assembly:": assembly_path,
        "b:": bundles_path,
        "bundles:": bundles_path,
    }.items():
        if raw.startswith(prefix):
            return path, raw[len(prefix):]
    return assembly_path, raw


# ─── PLATFORM_CONFIG — base class with assembly + env helpers ─────────────────
# Inherits BaseSettings to preserve backward compat: for cloud deployments env
# vars are injected directly and BaseSettings picks them up automatically for
# all flat attrs on Settings.  The _resolve_* helpers below implement the
# canonical priority order:  assembly.yaml  >  env var  >  hard-coded default.

class PLATFORM_CONFIG(BaseSettings):
    GATEWAY_COMPONENT: str | None = None

    # ── low-level env readers (typed, None when absent / unparseable) ─────────

    def _env_present(self, name: str) -> bool:
        return bool(str(os.getenv(name) or "").strip())

    def _env_str(self, name: str) -> str | None:
        val = os.getenv(name)
        return val.strip() if val and val.strip() else None

    def _env_int(self, name: str) -> int | None:
        val = os.getenv(name)
        if not val or not val.strip():
            return None
        try:
            return int(val.strip())
        except (ValueError, TypeError):
            return None

    def _env_float(self, name: str) -> float | None:
        val = os.getenv(name)
        if not val or not val.strip():
            return None
        try:
            return float(val.strip())
        except (ValueError, TypeError):
            return None

    def _env_bool(self, name: str) -> bool | None:
        val = os.getenv(name)
        if not val or not val.strip():
            return None
        return val.strip().lower() in {"1", "true", "yes", "y", "on"}

    # ── low-level assembly readers ────────────────────────────────────────────

    def _assembly_str(self, path: str) -> str | None:
        val = _load_assembly_plain(path)
        s = str(val).strip() if val is not None else ""
        return s or None

    def _assembly_int(self, path: str) -> int | None:
        val = _load_assembly_plain(path)
        if val is None:
            return None
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    def _assembly_float(self, path: str) -> float | None:
        val = _load_assembly_plain(path)
        if val is None:
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None

    def _assembly_bool(self, path: str) -> bool | None:
        val = _load_assembly_plain(path)
        if val is None:
            return None
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in {"1", "true", "yes", "y", "on"}

    def _assembly_str_list(self, path: str) -> list[str]:
        """A list of names, or one name; empty entries and repeats are left out."""
        value = _load_assembly_plain(path)
        items = value if isinstance(value, list) else [value]
        return list(dict.fromkeys(str(item).strip() for item in items if item is not None and str(item).strip()))

    def _assembly_bundle_allowlist(self, path: str) -> list[str] | None:
        value = _load_assembly_plain(path)
        if value is None:
            return None
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() or item != item.strip()
            for item in value
        ) or len(set(value)) != len(value):
            raise ValueError(f"{path} must be null or a list of distinct non-empty app IDs")
        return value

    # ── high-level resolvers: assembly > env > default ────────────────────────
    # Assembly descriptor wins when present; env var is the fallback for cloud
    # deployments that inject env vars without a mounted descriptor; hard-coded
    # default is the last resort.  This mirrors the old BaseSettings behaviour
    # where model_post_init would override the env-read value with the assembly
    # value whenever the key was present in the descriptor.

    def _resolve_str(self, env_name: str, assembly_path: str, default: str | None = None) -> str | None:
        v = self._assembly_str(assembly_path)
        if v is not None:
            return v
        v = self._env_str(env_name)
        return v if v is not None else default

    def _resolve_int(self, env_name: str, assembly_path: str, default: int) -> int:
        v = self._assembly_int(assembly_path)
        if v is not None:
            return v
        v = self._env_int(env_name)
        return v if v is not None else default

    def _resolve_float(self, env_name: str, assembly_path: str, default: float) -> float:
        v = self._assembly_float(assembly_path)
        if v is not None:
            return v
        v = self._env_float(env_name)
        return v if v is not None else default

    def _resolve_bool(self, env_name: str, assembly_path: str, default: bool) -> bool:
        # Check assembly first; only fall back to env when no assembly value is set.
        # _env_present guard is required so that False from env is not skipped.
        v = self._assembly_bool(assembly_path)
        if v is not None:
            return v
        if self._env_present(env_name):
            ev = self._env_bool(env_name)
            return ev if ev is not None else default
        return default


# ─── PLATFORM.LOG ─────────────────────────────────────────────────────────────

class LOGConfig(BaseModel):
    LOG_LEVEL: str = "INFO"
    LOG_MAX_MB: int = 20
    LOG_BACKUP_COUNT: int = 10
    LOG_DIR: str | None = None
    LOG_FILE_PREFIX: str | None = None
    # Python logging format; None means the platform default, which prints the
    # request trace (see kdcube_ai_app/apps/utils/logging_config.py).
    LOG_FORMAT: str | None = None
    # Diagnostics, in seconds; 0 turns each off (see
    # docs/service/observability/request-tracing-README.md).
    # One "Slow request" line when a response starts this long after arrival.
    SLOW_REQUEST_SEC: float = 1.0
    # One "Event loop lag" warning when the loop wakes a timer this late.
    LOOP_LAG_WARN_SEC: float = 0.5


# ─── PLATFORM.SERVICE ─────────────────────────────────────────────────────────
# Per-service runtime knobs (read from platform.services.<component>.service.*)

class DataBusTimingConfig(BaseModel):
    """Descriptor-owned opt-in diagnostics, never a hidden environment knob."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = Field(default=False, strict=True)
    expires_at: str = Field(default="", strict=True)

    @classmethod
    def from_descriptor(cls, path: str):
        value = _load_assembly_plain(path)
        return cls.model_validate({} if value is None else value)

    @model_validator(mode="after")
    def bounded_expiry(self):
        if self.enabled:
            try:
                expiry = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
                if expiry.tzinfo is None or expiry.utcoffset().total_seconds() != 0 or expiry.timestamp() > time.time() + 900:
                    raise ValueError
            except (ValueError, OverflowError, AttributeError):
                raise ValueError("Data Bus timing requires a UTC expiry within 15 minutes") from None
        return self


class DataBusPresenceConfig(BaseModel):
    """Data Bus presence knobs of the ingress service (``...service.data_bus_presence``).

    ``seen_ttl_seconds`` is how long a principal's "last seen" key lives after
    its latest registration or renewal; ``heard_seconds`` is the period of the
    ``data_bus.presence.heard`` batches each ingress replica publishes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    seen_ttl_seconds: int = Field(default=3600, gt=0, strict=True)
    heard_seconds: int = Field(default=5, gt=0, strict=True)

    @classmethod
    def from_descriptor(cls, path: str):
        value = _load_assembly_plain(path)
        return cls.model_validate({} if value is None else value)


class SocketIOConnectionRightsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = Field(default=False, strict=True)
    confirm_within_seconds: int = Field(default=5, gt=0, le=30, strict=True)
    max_client_silence_seconds: int = Field(default=45, ge=2, le=45, strict=True)


class SocketIOConfig(BaseModel):
    """Engine.IO heartbeat of the ingress Socket.IO server (``...service.socketio``).

    The defaults are Engine.IO's own (25 s and 20 s), so a deployment changes
    nothing until its descriptor sets them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    ping_interval_seconds: int = Field(default=25, gt=0, strict=True)
    ping_timeout_seconds: int = Field(default=20, gt=0, strict=True)
    connection_rights: SocketIOConnectionRightsConfig = Field(default_factory=SocketIOConnectionRightsConfig)

    @classmethod
    def from_descriptor(cls, path: str):
        value = _load_assembly_plain(path)
        return cls.model_validate({} if value is None else value)


class ServiceConfig(BaseModel):
    DATA_BUS_TIMING: DataBusTimingConfig = Field(default_factory=DataBusTimingConfig)
    DATA_BUS_TRANSIENT: DataBusTransientConfig = Field(default_factory=DataBusTransientConfig)
    DATA_BUS_PRESENCE: DataBusPresenceConfig = Field(default_factory=DataBusPresenceConfig)
    SOCKETIO: SocketIOConfig = Field(default_factory=SocketIOConfig)
    DATA_BUS_EXACT_DELIVERY_ENABLED: bool = False
    # How long an acknowledged message stays on its Data Bus stream, in seconds; 0 removes it with its
    # acknowledgement.
    # Descriptor `platform.services.<svc>.service.data_bus_message_retention_seconds`; the environment variable
    # DATA_BUS_MESSAGE_RETENTION_SECONDS is the fallback when the descriptor has no value.
    DATA_BUS_MESSAGE_RETENTION_SECONDS: int = 0
    # Data Bus rooms: descriptor-only (no environment fallback), off by default.
    DATA_BUS_ROOMS_ENABLED: bool = False
    # Data Bus links (two members the server introduces): descriptor-only, off by default.
    DATA_BUS_LINKS_ENABLED: bool = False
    # Ingress: tell a socket that signed in with a Card when Connection Hub announces a change of it; descriptor-only,
    # off by default.
    DATA_BUS_ACCESS_CHANGED_ENABLED: bool = False
    # Origins whose page sockets may join a room or a link: exact values, never "*"; empty refuses every page member.
    DATA_BUS_ROOM_ALLOWED_ORIGINS: tuple[str, ...] = ()
    # Ingress: one sampled timing line per room for sends and deliveries; descriptor-only, off by default.
    DATA_BUS_ROOM_TIMING_ENABLED: bool = False
    # Proxies in front of the platform's nginx that append to X-Forwarded-For
    # (a load balancer, a tunnel). Descriptor only, 0..10; 0 trusts none.
    TRUSTED_PROXY_HOPS: int = Field(default=0, ge=0, le=10, strict=True)
    # How long a worker goes on answering after its stop signal; 0: it closes its door at once. Used by chat-proc.
    ANSWER_WHILE_LEAVING_SEC: float = Field(default=25.0, ge=0)
    REDIS_POOL_WAIT_TIMEOUT_SEC: float = Field(default=5.0, gt=0, allow_inf_nan=False, strict=True)
    REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC: float = Field(
        default=0.25, gt=0, lt=DEFAULT_REDIS_MONITOR_PROBE_TIMEOUT_SEC, allow_inf_nan=False, strict=True,
    )
    REDIS_HEALTH_POOL_MAX_CONNECTIONS: int = Field(default=2, ge=1, strict=True)
    UVICORN_RELOAD: bool = False
    HEARTBEAT_INTERVAL: int = 5
    CB_RELAY_IDENTITY: str | None = None
    # Force a re-read of gateway config from the descriptor/env on startup,
    # overwriting the cached Redis config (descriptor-driven equivalent of the
    # GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP env var).
    GATEWAY_CONFIG_FORCE_ENV_ON_STARTUP: bool = False
    # Proc scheduler backend selector (legacy_lists | kafka | …)
    CHAT_SCHEDULER_BACKEND: str = "legacy_lists"
    # Task timeout knobs (proc)
    CHAT_TASK_TIMEOUT_SEC: int = 600
    CHAT_TASK_IDLE_TIMEOUT_SEC: int = 600
    CHAT_TASK_MAX_WALL_TIME_SEC: int = 2400
    CHAT_TASK_WATCHDOG_POLL_INTERVAL_SEC: float = 1.0


# ─── PLATFORM.HOSTED_SERVICES ─────────────────────────────────────────────────
# Component-hosted sidecar services (ingress: AV scanner, …)

UncheckedChatAttachmentPolicy = Literal["refuse", "accept_and_mark"]


class ChatAttachmentScanConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    on_unchecked: UncheckedChatAttachmentPolicy | None = None
    by_bundle: dict[str, UncheckedChatAttachmentPolicy] = Field(default_factory=dict)

    def policy_for(self, bundle_id: str) -> UncheckedChatAttachmentPolicy | None:
        return self.by_bundle.get(bundle_id, self.on_unchecked)


class AVConfig(BaseModel):
    APP_AV_SCAN: bool = True
    APP_AV_TIMEOUT_S: float = 3.0
    CLAMAV_HOST: str = "localhost"
    CLAMAV_PORT: int = 3310
    CHAT_ATTACHMENT_SCAN: ChatAttachmentScanConfig = Field(default_factory=ChatAttachmentScanConfig)

    @model_validator(mode="after")
    def _chat_attachment_timeout(self) -> "AVConfig":
        policy = self.CHAT_ATTACHMENT_SCAN
        if (policy.on_unchecked is not None or policy.by_bundle) and (
            self.APP_AV_TIMEOUT_S <= 0 or not isfinite(self.APP_AV_TIMEOUT_S)
        ):
            raise ValueError("Chat attachment scanning requires a finite, positive timeout.")
        return self


class HostedServicesConfig(BaseModel):
    AV: AVConfig = Field(default_factory=AVConfig)


# ─── PLATFORM.MONITORING ──────────────────────────────────────────────────────

class MonitoringConfig(BaseModel):
    MONITORING_BURST_ENABLE: bool = True


# ─── PLATFORM.METRICS ─────────────────────────────────────────────────────────

class MetricsRuntimeConfig(BaseModel):
    METRICS_MODE: str = "redis"
    METRICS_REQUEST_TIMEOUT_SEC: float = 5.0
    METRICS_ENABLE_PG_POOL: bool = False


class MetricsProxyConfig(BaseModel):
    METRICS_INGRESS_BASE_URL: str | None = None
    METRICS_PROC_BASE_URL: str | None = None
    METRICS_AUTH_HEADER_NAME: str | None = None
    METRICS_AUTH_HEADER_VALUE: str | None = None
    METRICS_HEADERS_JSON: str | None = None


class MetricsCloudWatchConfig(BaseModel):
    METRICS_EXPORT_CLOUDWATCH: bool = False
    METRICS_CLOUDWATCH_NAMESPACE: str = "KDCube/Metrics"
    METRICS_CLOUDWATCH_REGION: str | None = None
    METRICS_CLOUDWATCH_DIMENSIONS_JSON: str | None = None
    ALSO_REGIONS: list[str] = Field(default_factory=list)   # descriptor only


class MetricsServiceUpConfig(BaseModel):
    """How many processes must report for ``service.up`` to be 1; 0 leaves a service out. Descriptor only."""
    MIN_INGRESS_PROCESSES: int = 0
    MIN_PROC_PROCESSES: int = 0


class MetricsPrometheusConfig(BaseModel):
    METRICS_EXPORT_PROMETHEUS_PUSH: bool = False
    METRICS_PROM_PUSHGATEWAY_URL: str | None = None
    METRICS_PROM_JOB_NAME: str = "kdcube_metrics"
    METRICS_PROM_GROUPING_LABELS_JSON: str | None = None
    METRICS_PROM_SCRAPE_TTL_SEC: float = 10.0


class MetricsExportConfig(BaseModel):
    METRICS_SCHEDULER_ENABLED: bool = False
    METRICS_EXPORT_INTERVAL_SEC: float = 30.0
    METRICS_EXPORT_ON_START: bool = True
    METRICS_RUN_ONCE: bool = False
    METRICS_MAPPING_JSON: str | None = None
    CLOUDWATCH: MetricsCloudWatchConfig = Field(default_factory=MetricsCloudWatchConfig)
    PROMETHEUS: MetricsPrometheusConfig = Field(default_factory=MetricsPrometheusConfig)
    SERVICE_UP: MetricsServiceUpConfig = Field(default_factory=MetricsServiceUpConfig)


class MetricsConfig(BaseModel):
    LOG: LOGConfig = Field(default_factory=LOGConfig)
    SERVICE: MetricsRuntimeConfig = Field(default_factory=MetricsRuntimeConfig)
    PROXY: MetricsProxyConfig = Field(default_factory=MetricsProxyConfig)
    EXPORT: MetricsExportConfig = Field(default_factory=MetricsExportConfig)


# ─── PLATFORM.EXEC ────────────────────────────────────────────────────────────

class PyExecConfig(BaseModel):
    """Python sandboxed code execution settings (get_settings().PLATFORM.EXEC.PY)."""
    PY_CODE_EXEC_IMAGE: str = "py-code-exec:latest"
    PY_CODE_EXEC_TIMEOUT: int = 600
    PY_CODE_EXEC_NETWORK_MODE: str = "host"
    PY_CODE_EXEC_CONTAINER_STRATEGY: str = "split"
    EXEC_MAX_FILE_BYTES: str = "100m"
    EXEC_MAX_WORKSPACE_DELTA_BYTES: str = "250m"
    EXEC_MAX_WORKSPACE_BYTES: str | None = None
    EXEC_WORKSPACE_MONITOR_INTERVAL_S: float = 0.5


class ExecConfig(BaseModel):
    EXEC_WORKSPACE_ROOT: str | None = None
    PY: PyExecConfig = Field(default_factory=PyExecConfig)


class ReactDebugConfig(BaseModel):
    REACT_DEBUG_ROOT: str | None = None
    REACT_DEBUG_KEEP_FILES: int = 100


# ─── PLATFORM.ACCOUNTING ──────────────────────────────────────────────────────

class AccountingConfig(BaseModel):
    # JSON string: per-tool tier metadata, e.g. {"web_search": {"brave": {"tier": "free"}}}
    ACCOUNTING_SERVICES: str | None = None


# ─── PLATFORM.APPLICATIONS ────────────────────────────────────────────────────

class GitBundlesConfig(BaseModel):
    BUNDLE_GIT_RESOLUTION_ENABLED: bool = True
    BUNDLE_GIT_ATOMIC: bool = True
    BUNDLE_GIT_ALWAYS_PULL: bool = False
    BUNDLE_GIT_REDIS_LOCK: bool = True
    BUNDLE_GIT_REDIS_LOCK_TTL_SECONDS: int = 300
    BUNDLE_GIT_REDIS_LOCK_WAIT_SECONDS: int = 60
    BUNDLE_GIT_PREFETCH_ENABLED: bool = True
    BUNDLE_GIT_PREFETCH_INTERVAL_SECONDS: int = 15
    BUNDLE_GIT_FAIL_BACKOFF_SECONDS: int = 60
    BUNDLE_GIT_FAIL_MAX_BACKOFF_SECONDS: int = 300
    BUNDLE_GIT_KEEP: int = 3
    BUNDLE_GIT_TTL_HOURS: int = 0
    BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS: int = 120
    GIT_SSH_KEY_PATH: str | None = None
    GIT_SSH_KNOWN_HOSTS: str | None = None
    GIT_SSH_STRICT_HOST_KEY_CHECKING: str = "yes"


class ApplicationsConfig(BaseModel):
    BUNDLES_ROOT: str = "/bundles"
    MANAGED_BUNDLES_ROOT: str = "/managed-bundles"
    BUNDLE_STORAGE_ROOT: str | None = None
    BUNDLES_DESCRIPTOR_PROVIDER: str | None = None
    BUNDLES_INCLUDE_EXAMPLES: bool = True
    # Descriptor-only deployment inventory. None keeps the existing inventory;
    # [] permits only the internal platform administration implementation.
    ALLOWED_BUNDLE_IDS: list[str] | None = None
    BUNDLE_CLEANUP_ENABLED: bool = True
    BUNDLE_CLEANUP_INTERVAL_SECONDS: int = 3600
    BUNDLE_CLEANUP_LOCK_TTL_SECONDS: int = 900
    BUNDLE_REF_TTL_SECONDS: int = 3600
    BUNDLES_FORCE_ENV_ON_STARTUP: bool = False
    BUNDLES_FORCE_ENV_LOCK_TTL_SECONDS: int = 60
    BUNDLES_PRELOAD_ON_START: bool = False
    STATIC_WIDGET_DELIVERY_MODE: Literal["legacy", "shadow", "deployed"] = "legacy"
    BUNDLES_PRELOAD_LOCK_TTL_SECONDS: int = 900
    BUNDLES_PRELOAD_BUNDLE_LOCK_TTL_SECONDS: int = 300
    APPLICATION_PREPARATION_CONCURRENCY: int = 4
    APPLICATION_PREPARATION_RETRY_INITIAL_SECONDS: int = 2
    APPLICATION_PREPARATION_RETRY_MAX_SECONDS: int = 60
    BUNDLE_SCHEDULER_RECONCILE_INTERVAL_SECONDS: int = 60
    GIT: GitBundlesConfig = Field(default_factory=GitBundlesConfig)


# ─── PLATFORM (top-level nested config) ───────────────────────────────────────
# Access via get_settings().PLATFORM.<sub>.<attr>

class PlatformConfig(BaseModel):
    LOG: LOGConfig = Field(default_factory=LOGConfig)
    SERVICE: ServiceConfig = Field(default_factory=ServiceConfig)
    HOSTED_SERVICES: HostedServicesConfig = Field(default_factory=HostedServicesConfig)
    MONITORING: MonitoringConfig = Field(default_factory=MonitoringConfig)
    METRICS: MetricsConfig = Field(default_factory=MetricsConfig)
    EXEC: ExecConfig = Field(default_factory=ExecConfig)
    REACT_DEBUG: ReactDebugConfig = Field(default_factory=ReactDebugConfig)
    ACCOUNTING: AccountingConfig = Field(default_factory=AccountingConfig)
    APPLICATIONS: ApplicationsConfig = Field(default_factory=ApplicationsConfig)


# ─── AUTH ─────────────────────────────────────────────────────────────────────

class IDPLocalConfig(BaseModel):
    """Local (simple-auth) identity provider settings."""
    IDP_DB_PATH: str | None = None
    """Resolved SimpleIDP user store. Pinned to SIMPLE_IDP_STORE_PATH for `simple`."""
    IDP_IMPORT_ENABLED: bool = False
    IDP_IMPORT_RUN_AT: str | None = None
    IDP_IMPORT_SCRIPT_PATH: str | None = None


class IDPConfig(BaseModel):
    local: IDPLocalConfig = Field(default_factory=IDPLocalConfig)


class CognitoTrustedProviderConfig(BaseModel):
    """Trusted Cognito/OIDC provider accepted by the runtime auth verifier."""
    alias: str
    kind: str = "cognito"
    region: str
    user_pool_id: str
    app_client_id: str
    hosted_ui_domain: str | None = None


class SessionAuthorityConfig(BaseModel):
    """Descriptor-selected authority generation for session families."""

    BACKEND: str = ""
    GENERATION_ID: str = ""


class PlatformSessionsConfig(BaseModel):
    """Browser session storage, independently of durable bundle credentials."""

    BACKEND: Literal["authority", "redis"] = "authority"


class SessionsConfig(BaseModel):
    AUTHORITY: SessionAuthorityConfig = Field(
        default_factory=SessionAuthorityConfig
    )
    PLATFORM: PlatformSessionsConfig = Field(default_factory=PlatformSessionsConfig)


class AuthConfig(BaseModel):
    """Auth settings.  Access via get_settings().AUTH.<attr>."""
    COGNITO_REGION: str | None = None
    COGNITO_USER_POOL_ID: str | None = None
    COGNITO_APP_CLIENT_ID: str | None = None
    COGNITO_SERVICE_CLIENT_ID: str | None = None
    COGNITO_TRUSTED_PROVIDERS: list[CognitoTrustedProviderConfig] = Field(default_factory=list)
    ID_TOKEN_HEADER_NAME: str = "X-ID-Token"
    AUTH_TOKEN_COOKIE_NAME: str = "__Secure-LATC"
    ID_TOKEN_COOKIE_NAME: str = "__Secure-LITC"
    MASQUERADED_TOKEN_COOKIE_NAME: str = "__Secure-LMTC"
    JWKS_CACHE_TTL_SECONDS: int = 86400
    OIDC_SERVICE_USER_EMAIL: str | None = None
    OIDC_SERVICE_ADMIN_USERNAME: str | None = None
    OIDC_SERVICE_ADMIN_PASSWORD: str | None = None
    IDP: IDPConfig = Field(default_factory=IDPConfig)
    SESSIONS: SessionsConfig = Field(default_factory=SessionsConfig)


# ─── SERVICES ─────────────────────────────────────────────────────────────────

class ServicesConfig(BaseModel):
    """External-service / model settings.  Access via get_settings().SERVICES.<attr>.
    Gemini cache knobs are plain config — use get_plain("services.llm.gemini.<attr>").
    """
    DEFAULT_EMBEDDING_MODEL_ID: str | None = None


# ─── RUNTIME_CONFIG (request-context headers — misc runtime wiring) ──────────
# Access via get_settings().RUNTIME_CONFIG.<attr>.
# Inherits PLATFORM_CONFIG (BaseSettings) so env vars are picked up automatically
# as backward compat for cloud deployments.

class RUNTIME_CONFIG(PLATFORM_CONFIG):
    STREAM_ID_HEADER_NAME: str | None = Field(default="KDC-Stream-ID", alias="STREAM_ID_HEADER_NAME")
    USER_TIMEZONE_HEADER_NAME: str | None = Field(default="X-User-Timezone", alias="USER_TIMEZONE_HEADER_NAME")
    USER_UTC_OFFSET_MIN_HEADER_NAME: str | None = Field(default="X-User-UTC-Offset", alias="USER_UTC_OFFSET_MIN_HEADER_NAME")
