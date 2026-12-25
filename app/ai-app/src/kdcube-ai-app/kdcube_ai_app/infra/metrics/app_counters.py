"""An application's own load counters, exported beside the platform's.

An application knows load that the platform can't see: how many of its own places are taken, how often it had to say
"busy". It declares those counters in its settings, and publishes one snapshot for each process about once a minute:

    metrics:
      counters: {places_taken: sum, places: sum, oldest_wait_ms: max}
      export_prefix: orders.load        # optional; without it app.<application id>

- **The settings decide** which counters exist, how the processes are added up (``sum`` or ``max``) and under which
  name they are exported. The application gives numbers only.
- **The platform names the application,** in the entrypoint that opens the counters, in the heartbeat and in the key.
- **Every live process is expected to report,** as soon as one process's heartbeat says the settings declare counters:
  also a process that hangs at its start, and one that runs an older version. The exporter reads their snapshots by
  exact key: no key scan.
- A value that is missing is left out, never reported as 0. Unless every live process reported, only the two counts are
  exported: a few quiet processes must never pass for the whole, or scaling would take servers away from full ones.

Server cost: per agent per minute 0, per user 0, per change one read of each application's settings per process (also at the
processor's own periodic look at the registry), per piece of work 0. Per minute: one small write for each process and application that declares counters, and one MGET for
each such application.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

APP_COUNTERS_KEY = "kdcube:metrics:app_counters:v1"
APP_COUNTERS_PROPERTY = "metrics.counters"
SNAPSHOT_TTL_SECONDS = 180
MAX_COUNTERS = 16
_TOTALS = {"sum": sum, "max": max}
_COUNTER_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_EXPORT_PREFIX = re.compile(r"[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}")
# What the platform exports itself, and "app" for the applications without a prefix of their own.
_PLATFORM_PREFIXES = frozenset({"app", "data_bus", "ingress", "proc", "throttling"})
_COUNT_NAMES = ("expected_processes", "reporting_processes")


class AppCountersError(ValueError):
    """A declaration or a snapshot that can't be used. The text names no value."""


@dataclass(frozen=True)
class CounterDeclaration:
    application: str
    prefix: str
    counters: Tuple[Tuple[str, str], ...]

    def to_heartbeat(self) -> Dict[str, Any]:
        return {"application": self.application, "prefix": self.prefix, "counters": dict(self.counters)}


def _default_prefix(application: str) -> str:
    return "app." + re.sub(r"[^a-z0-9_]", "_", application.lower())


def _declaration(application: Any, counters: Any, prefix: Any) -> CounterDeclaration:
    if not isinstance(application, str) or not application.strip():
        raise AppCountersError("the application has no id")
    application = application.strip()
    if not isinstance(counters, Mapping) or not 1 <= len(counters) <= MAX_COUNTERS:
        raise AppCountersError(f"counters must name 1 to {MAX_COUNTERS} counters")
    for name, total in counters.items():
        if not isinstance(name, str) or not _COUNTER_NAME.fullmatch(name) or name in _COUNT_NAMES:
            raise AppCountersError("a counter has a name that can't be used")
        if not isinstance(total, str) or total not in _TOTALS:
            raise AppCountersError(f"counter {name} must be added up by sum or max")
    default = _default_prefix(application)
    if prefix is None:
        prefix = default
    elif prefix != default and (
        not isinstance(prefix, str) or not _EXPORT_PREFIX.fullmatch(prefix)
        or prefix.split(".", 1)[0] in _PLATFORM_PREFIXES
    ):
        raise AppCountersError("export_prefix can't be used")
    return CounterDeclaration(application, prefix, tuple(sorted(counters.items())))


def declared_counters(application: str, props: Optional[Mapping[str, Any]]) -> Optional[CounterDeclaration]:
    """What the application's settings declare, or None when they declare no counters."""
    metrics = props.get("metrics") if isinstance(props, Mapping) else None
    if metrics is None:
        return None
    if not isinstance(metrics, Mapping):
        raise AppCountersError("metrics must be a mapping")
    if metrics.get("counters") is None:
        if metrics.get("export_prefix") is not None:
            raise AppCountersError("export_prefix stands there without counters")
        return None
    return _declaration(application, metrics["counters"], metrics.get("export_prefix"))


# What the settings of this process's registered applications declare, for its heartbeat.
_DECLARED: Dict[str, CounterDeclaration] = {}


def _usable_declaration(application: str, props: Optional[Mapping[str, Any]]) -> Optional[CounterDeclaration]:
    """A declaration that can't be used counts as none, with a warning: a wrong setting never stops anything, and its
    missing series is seen."""
    try:
        return declared_counters(application, props)
    except AppCountersError as exc:
        logger.warning("[metrics.app_counters] Declaration ignored: application=%s reason=%s", application, exc)
        return None


def heartbeat_declarations() -> List[Dict[str, Any]]:
    return [_DECLARED[application].to_heartbeat() for application in sorted(_DECLARED)]


async def refresh_declared_counters(registered: Iterable[str], read_props: Callable[[str], Awaitable[Any]]) -> None:
    """Read again what the registered applications declare; called whenever the registry or a setting changed.

    It doesn't matter whether an application has started here or opened its counters. When its settings can't be read,
    what was known stays."""
    from kdcube_ai_app.apps.chat.sdk.runtime.bundle_scheduler import is_bundle_enabled

    current: Dict[str, CounterDeclaration] = {}
    for application in {str(one) for one in registered}:
        try:
            props = dict(await read_props(application) or {})
        except Exception as exc:
            logger.warning("[metrics.app_counters] Settings unreadable, the last known count: application=%s error=%s",
                           application, type(exc).__name__)
            declaration = _DECLARED.get(application)
        else:
            declaration = _usable_declaration(application, props) if is_bundle_enabled(props) else None
        if declaration is not None:
            current[application] = declaration
    _DECLARED.clear()
    _DECLARED.update(current)


def _snapshot_key(prefix: str, application: str, process_ref: str) -> str:
    return f"{prefix}:{APP_COUNTERS_KEY}:{application}:{process_ref}"


async def _write_snapshot(application: str, payload: str) -> None:
    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    from kdcube_ai_app.infra.namespaces import tp_prefix
    from kdcube_ai_app.infra.redis.client import get_async_redis_client
    from kdcube_ai_app.infra.redis.factory import redis_client_name_prefix

    settings = get_settings()
    redis = get_async_redis_client(settings.REDIS_URL)
    key = _snapshot_key(tp_prefix(settings.TENANT, settings.PROJECT), application, redis_client_name_prefix())
    await redis.set(key, payload, ex=SNAPSHOT_TTL_SECONDS)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class AppCounters:
    """One application's counters in this process. Open them with ``BaseEntrypoint.app_counters()``."""

    def __init__(self, declaration: Optional[CounterDeclaration]) -> None:
        self._declaration = declaration

    @property
    def names(self) -> Tuple[str, ...]:
        """The declared counters; empty when none are declared, or the declaration can't be used."""
        return tuple(name for name, _total in self._declaration.counters) if self._declaration else ()

    async def publish(self, values: Mapping[str, float]) -> bool:
        """Replace this process's snapshot with one number for every declared counter.

        False when the application declares none. Call it about once a minute: a snapshot lives for three."""
        if self._declaration is None:
            return False
        if set(values) != set(self.names):
            raise AppCountersError("a snapshot needs exactly the declared counters")
        if not all(_is_number(value) for value in values.values()):
            raise AppCountersError("a counter must be a finite number")
        await _write_snapshot(self._declaration.application, json.dumps(dict(values), separators=(",", ":")))
        return True


def open_app_counters(application: str, props: Optional[Mapping[str, Any]]) -> AppCounters:
    """The application's counters as its settings declare them now."""
    return AppCounters(_usable_declaration(str(application or "").strip(), props))


def _declarations(live: Sequence[Mapping[str, Any]]) -> Dict[str, Set[CounterDeclaration]]:
    declared: Dict[str, Set[CounterDeclaration]] = {}
    for metadata in live:
        for item in metadata.get("app_counters") or []:
            if not isinstance(item, Mapping):
                continue
            try:
                declaration = _declaration(item.get("application"), item.get("counters"), item.get("prefix"))
            except AppCountersError as exc:
                logger.warning("[metrics.app_counters] Heartbeat entry ignored: reason=%s", exc)
                continue
            declared.setdefault(declaration.application, set()).add(declaration)
    return declared


def _sample(raw: Any, declaration: CounterDeclaration) -> Optional[Dict[str, float]]:
    if raw is None:
        return None
    try:
        sample = json.loads(raw)
    except ValueError:
        return None
    names = [name for name, _total in declaration.counters]
    if not isinstance(sample, dict) or not all(_is_number(sample.get(name)) for name in names):
        return None
    return {name: float(sample[name]) for name in names}


async def read_app_counters(
    redis: Any, processes: Sequence[Mapping[str, Any]], *, prefix: str
) -> List[Dict[str, Any]]:
    """Every declaring application's counters over all live processes."""
    readings: List[Dict[str, Any]] = []
    live = [process.get("metadata") or {} for process in processes if str(process.get("status") or "") != "stale"]
    refs = sorted({str(metadata["process_ref"]) for metadata in live if metadata.get("process_ref")})
    for application, declarations in sorted(_declarations(live).items()):
        reading: Dict[str, Any] = {
            "application": application,
            "prefix": min(declaration.prefix for declaration in declarations),
            "expected_processes": len(live),
            "reporting_processes": 0,
        }
        readings.append(reading)
        if len(declarations) != 1:
            # Two versions of the settings run side by side for a moment: their numbers don't belong together.
            continue
        declaration = declarations.pop()
        try:
            raw = await redis.mget([_snapshot_key(prefix, application, ref) for ref in refs])
        except Exception:
            logger.warning("[metrics.app_counters] Read failed: application=%s", application, exc_info=True)
            continue
        samples = [sample for sample in (_sample(value, declaration) for value in raw or []) if sample is not None]
        reading["reporting_processes"] = len(samples)
        if len(samples) == len(live):
            reading["values"] = {name: _TOTALS[total](sample[name] for sample in samples)
                                 for name, total in declaration.counters}
    return readings


def app_counter_metrics(readings: Any, metrics: Mapping[str, float]) -> Dict[str, float]:
    """The exported metrics with the applications' counters in them.

    Where a prefix is exported already by an older way, that reading stays until the application's own one is complete.
    Two applications with one prefix: neither is exported."""
    exported = dict(metrics)
    rows = [row for row in readings or [] if isinstance(row, Mapping) and row.get("prefix")]
    prefixes = [row["prefix"] for row in rows]
    for row in rows:
        prefix = row["prefix"]
        if prefixes.count(prefix) > 1:
            logger.warning("[metrics.app_counters] Prefix used twice, not exported: prefix=%s application=%s",
                           prefix, row.get("application"))
            continue
        older = [name for name in exported if name.startswith(f"{prefix}.")]
        if older and not row.get("values"):
            continue
        for name in older:
            del exported[name]
        for name in _COUNT_NAMES:
            exported[f"{prefix}.{name}"] = float(row[name])
        for name, value in (row.get("values") or {}).items():
            exported[f"{prefix}.{name}"] = float(value)
    return exported


__all__ = [
    "APP_COUNTERS_KEY",
    "APP_COUNTERS_PROPERTY",
    "AppCounters",
    "AppCountersError",
    "CounterDeclaration",
    "app_counter_metrics",
    "declared_counters",
    "heartbeat_declarations",
    "open_app_counters",
    "read_app_counters",
    "refresh_declared_counters",
]
