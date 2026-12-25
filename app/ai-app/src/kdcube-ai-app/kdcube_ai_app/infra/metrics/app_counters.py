"""An application's own load counters, exported beside the platform's.

An application knows load that the platform can't see: how many of its own places are taken, how often it had to say
"busy". It declares those counters in its settings, and publishes one snapshot for each process about once a minute:

    metrics:
      counters: {places_taken: sum, places: sum, oldest_wait_ms: max}
      export_prefix: orders.load        # optional; without it app.<application id>

- **The settings decide** which counters exist, how the processes are added up (``sum`` or ``max``) and under which
  name they are exported. The application gives numbers only.
- **The platform names the application,** in the entrypoint that opens the counters, in the heartbeat and in the key.
- A process that opened its counters is expected to report. The heartbeat says so, and the exporter reads exactly those
  snapshots by their key: no key scan.
- A value that is missing is left out, never reported as 0. Unless every expected process reported, only the two
  counts are exported, so a partial minute is recognised as one.

Server cost: per agent per minute 0, per user 0, per change one deploy, per piece of work 0. Per minute: one small write
for each process and application that declares counters, and one MGET for each such application.
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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


# The applications of this process that opened their counters: what the heartbeat tells the exporter to expect.
_OPENED: Dict[str, CounterDeclaration] = {}


def opened_counters() -> List[Dict[str, Any]]:
    return [_OPENED[application].to_heartbeat() for application in sorted(_OPENED)]


def forget_other_applications(registered: Iterable[str]) -> None:
    """Applications that are registered no longer aren't expected to report any more."""
    for application in set(_OPENED) - {str(one) for one in registered}:
        del _OPENED[application]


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
    """The application's counters as its settings declare them now; from here on this process is expected to report.

    A declaration that can't be used counts as none, with a warning: a wrong setting never stops the application, and
    its missing series is seen."""
    application = str(application or "").strip()
    try:
        declaration = declared_counters(application, props)
    except AppCountersError as exc:
        logger.warning("[metrics.app_counters] Declaration ignored: application=%s reason=%s", application, exc)
        declaration = None
    if declaration is None:
        _OPENED.pop(application, None)
    else:
        _OPENED[application] = declaration
    return AppCounters(declaration)


def _expected(processes: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, CounterDeclaration]]:
    """For each application the live processes that opened its counters, each with what it declared."""
    expected: Dict[str, Dict[str, CounterDeclaration]] = {}
    for process in processes:
        metadata = process.get("metadata") or {}
        ref = str(metadata.get("process_ref") or "")
        if str(process.get("status") or "") == "stale" or not ref:
            continue
        for item in metadata.get("app_counters") or []:
            if not isinstance(item, Mapping):
                continue
            try:
                declaration = _declaration(item.get("application"), item.get("counters"), item.get("prefix"))
            except AppCountersError as exc:
                logger.warning("[metrics.app_counters] Heartbeat entry ignored: reason=%s", exc)
                continue
            expected.setdefault(declaration.application, {})[ref] = declaration
    return expected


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
    """Every declaring application's counters over the live processes that opened them."""
    readings: List[Dict[str, Any]] = []
    for application, by_process in sorted(_expected(processes).items()):
        refs = sorted(by_process)
        declarations = set(by_process.values())
        reading: Dict[str, Any] = {
            "application": application,
            "prefix": by_process[refs[0]].prefix,
            "expected_processes": len(refs),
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
        if len(samples) == len(refs):
            reading["values"] = {name: _TOTALS[total](sample[name] for sample in samples)
                                 for name, total in declaration.counters}
    return readings


def app_counter_metrics(readings: Any, metrics: Mapping[str, float]) -> Dict[str, float]:
    """The exported metrics with the applications' counters in them.

    Where a prefix is exported already by an older way, the application's own reading replaces it as soon as one of its
    processes reports. Two applications with one prefix: neither is exported."""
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
        if older and not row["reporting_processes"]:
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
    "forget_other_applications",
    "open_app_counters",
    "opened_counters",
    "read_app_counters",
]
