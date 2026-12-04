# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# # kdcube_ai_app/apps/chat/ingress/opex/routines.py

import asyncio
from typing import Optional
import importlib.util
from pathlib import Path
import uuid, os, logging, json, time
from datetime import datetime, timedelta, date, timezone
from zoneinfo import ZoneInfo
from croniter import croniter

import redis.asyncio as aioredis

from kdcube_ai_app.apps.chat.sdk.config import get_settings, read_plain
from kdcube_ai_app.infra.accounting.aggregator import AccountingAggregator
from kdcube_ai_app.storage.storage import create_storage_backend
from kdcube_ai_app.infra.redis.client import get_async_redis_client

logger = logging.getLogger("Periodical.Routines")

ACCOUNTING_TZ = ZoneInfo("Europe/Berlin")

_scheduler_task: Optional[asyncio.Task] = None
_aggregator: Optional[AccountingAggregator] = None
_agg_redis: Optional[aioredis.Redis] = None
_idp_import_task: Optional[asyncio.Task] = None

def _get_aggregator() -> AccountingAggregator:
    """
    Lazily create a shared AccountingAggregator instance for the scheduler.
    Uses the same STORAGE_PATH logic as _get_calculator.
    """
    global _aggregator
    if _aggregator is not None:
        return _aggregator

    _settings = get_settings()
    kdcube_path = _settings.STORAGE_PATH or "file:///tmp/kdcube_data"
    backend = create_storage_backend(kdcube_path)
    _aggregator = AccountingAggregator(backend,
                                       raw_base="accounting",
                                       agg_base="analytics",)
    return _aggregator


def _idp_import_enabled() -> bool:
    return get_settings().AUTH.IDP.local.IDP_IMPORT_ENABLED


def _idp_import_run_at() -> Optional[datetime]:
    raw = get_settings().AUTH.IDP.local.IDP_IMPORT_RUN_AT
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except Exception:
        logger.exception("[IDP Import] Invalid IDP_IMPORT_RUN_AT: %s", raw)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _idp_import_script_path() -> Optional[Path]:
    raw = get_settings().AUTH.IDP.local.IDP_IMPORT_SCRIPT_PATH
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.exists() else None


async def _run_idp_import_once(*, actor: str = "scheduler") -> dict:
    if not _idp_import_enabled():
        return {"status": "disabled"}

    run_at = _idp_import_run_at()
    if not run_at:
        return {"status": "error", "message": "IDP_IMPORT_RUN_AT not set"}

    script_path = _idp_import_script_path()
    if not script_path:
        return {"status": "error", "message": "IDP_IMPORT_SCRIPT_PATH not found"}

    settings = get_settings()
    tenant = settings.TENANT
    project = settings.PROJECT

    redis = await _get_agg_redis()
    lock_key = f"idp_import:lock:{tenant}:{project}:{run_at.isoformat()}"
    done_key = f"idp_import:done:{tenant}:{project}:{run_at.isoformat()}"
    token = str(uuid.uuid4())

    if redis:
        if await redis.get(done_key):
            logger.info("[IDP Import] Already completed; skipping (%s)", done_key)
            return {"status": "skipped", "message": "already_completed"}

        got_lock = await redis.set(lock_key, token, ex=3600, nx=True)
        if not got_lock:
            logger.info("[IDP Import] Another instance holds lock; skipping")
            return {"status": "skipped", "message": "lock_held"}

    try:
        dotenv_path = os.environ.get("IDP_IMPORT_DOTENV_PATH")
        if dotenv_path:
            try:
                from dotenv import load_dotenv
                load_dotenv(dotenv_path)
            except Exception:
                logger.exception("[IDP Import] Failed to load dotenv at %s", dotenv_path)

        def _run() -> None:
            spec = importlib.util.spec_from_file_location("idp_import_users", str(script_path))
            if not spec or not spec.loader:
                raise RuntimeError(f"Unable to load script: {script_path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not hasattr(mod, "process_users"):
                raise RuntimeError("import_users.py has no process_users()")
            mod.process_users()

        await asyncio.to_thread(_run)
        if redis:
            await redis.set(done_key, datetime.now(timezone.utc).isoformat())
        logger.info("[IDP Import] Completed successfully by %s", actor)
        return {"status": "ok"}
    except Exception as e:
        logger.exception("[IDP Import] Failed")
        return {"status": "error", "message": str(e)}
    finally:
        if redis:
            try:
                current_val = await redis.get(lock_key)
                if current_val is not None and current_val.decode() == token:
                    await redis.delete(lock_key)
            except Exception:
                logger.exception("[IDP Import] Failed to release lock %s", lock_key)


async def idp_import_scheduler_once() -> None:
    """
    One-time scheduler for the IDP import script.
    Controlled by env:
      - IDP_IMPORT_ENABLED=1
      - IDP_IMPORT_RUN_AT=ISO-8601 timestamp (UTC if no tz)
      - IDP_IMPORT_SCRIPT_PATH=/abs/path/to/import_users.py
      - optional IDP_IMPORT_DOTENV_PATH=/abs/path/to/.env
    """
    if not _idp_import_enabled():
        logger.info("[IDP Import] Scheduler disabled (IDP_IMPORT_ENABLED=0)")
        return

    run_at = _idp_import_run_at()
    if not run_at:
        logger.warning("[IDP Import] Missing IDP_IMPORT_RUN_AT; scheduler not started")
        return

    now = datetime.now(timezone.utc)
    if run_at > now:
        sleep_seconds = (run_at - now).total_seconds()
        logger.info(
            "[IDP Import] Sleeping %.0f seconds until %s",
            sleep_seconds,
            run_at.isoformat(),
        )
        try:
            await asyncio.sleep(sleep_seconds)
        except asyncio.CancelledError:
            logger.info("[IDP Import] Scheduler cancelled before run")
            return

    await _run_idp_import_once(actor="scheduler")


async def _get_agg_redis() -> Optional[aioredis.Redis]:
    """
    Redis connection for distributed locks between API instances.

    Configure via REDIS_URL, e.g.:
      REDIS_URL=redis://redis:6379/0
    """
    global _agg_redis
    if _agg_redis is not None:
        return _agg_redis

    _settings = get_settings()
    redis_url = _settings.REDIS_URL
    if not redis_url:
        logger.warning(
            "[OPEX Aggregator] REDIS_URL is not set; "
            "scheduled aggregation will run *without* distributed locking."
        )
        _agg_redis = None
        return None

    _agg_redis = get_async_redis_client(redis_url)
    return _agg_redis

def _get_cron_expression() -> str:
    return get_settings().OPEX_AGG_CRON


def _get_today_refresh_cron() -> str:
    """Cron for the intra-day today-refresh; '' means disabled.

    Values like off/false/none/disabled (any case) disable it — including the
    strings YAML produces when an unquoted `off`/`no` was parsed as a boolean.
    """
    raw = str(get_settings().OPEX_TODAY_REFRESH_CRON or "").strip()
    if raw.lower() in ("", "off", "false", "no", "none", "disabled", "0"):
        return ""
    return raw


def _bundle_cleanup_enabled() -> bool:
    return bool(get_settings().PLATFORM.APPLICATIONS.BUNDLE_CLEANUP_ENABLED)

def _bundle_cleanup_interval_seconds() -> int:
    return int(get_settings().PLATFORM.APPLICATIONS.BUNDLE_CLEANUP_INTERVAL_SECONDS)

def _bundle_cleanup_lock_ttl_seconds() -> int:
    return int(get_settings().PLATFORM.APPLICATIONS.BUNDLE_CLEANUP_LOCK_TTL_SECONDS)


def _compute_next_run(now: datetime) -> datetime:
    """
    Compute next run datetime in ACCOUNTING_TZ from cron expression.
    Falls back to '0 3 * * *' if the configured cron is invalid.
    """
    expr = _get_cron_expression()
    try:
        it = croniter(expr, now)
        return it.get_next(datetime)
    except Exception:
        logger.exception(
            "[OPEX Aggregator] Invalid cron expression '%s', "
            "falling back to '0 3 * * *'",
            expr,
        )
        it = croniter("0 3 * * *", now)
        return it.get_next(datetime)


async def _update_spend_rollup(tenant: str, project: str, day: str) -> None:
    """Write the day's derived spend-rollup rows (DB reporting index).

    Skips silently when no Postgres pool is configured — the file aggregates
    stay authoritative either way.
    """
    import json as _json

    from kdcube_ai_app.apps.chat.ingress.resolvers import get_pg_pool
    from kdcube_ai_app.apps.chat.ingress.opex import spend_rollup
    from kdcube_ai_app.infra.accounting.calculator import RateCalculator

    pool = await get_pg_pool()
    if pool is None:
        logger.info("[OPEX Aggregator] No PG pool; skipping spend-rollup for %s", day)
        return

    settings = get_settings()
    backend = create_storage_backend(settings.STORAGE_PATH or "file:///tmp/kdcube_data")
    calc = RateCalculator(backend, base_path="accounting", agg_base="analytics")

    try:
        services_config = _json.loads(settings.PLATFORM.ACCOUNTING.ACCOUNTING_SERVICES or "{}")
    except Exception:
        services_config = {}

    await spend_rollup.upsert_day(
        pool, tenant=tenant, project=project, day=day,
        calc=calc, services_config=services_config,
    )


async def run_aggregation_range(start: date, end: date) -> None:
    """
    Run daily + monthly aggregation for each date in [start, end], inclusive.

    Uses the same Redis-locking logic as the scheduler, so multiple
    API instances can safely call this at the same time.
    """
    if end < start:
        return

    current = start
    while current <= end:
        await _run_daily_and_monthly_for_date(current)
        current += timedelta(days=1)


# =============================================================================
# Range-rebuild job: observable completion state for the admin backfill.
# =============================================================================
# The admin rebuild used to be answered by the HTTP response itself, which
# breaks under proxy timeouts on large windows (the work survives, the signal
# does not). Completion is now STATE, not a held connection: a job record in
# Redis (any instance can serve status; falls back to a process-local record
# when Redis is unconfigured), updated day by day, read by a status endpoint.
# The run itself stays resumable and per-day locked, so re-starting after a
# stall never double-works a day.

RANGE_JOB_TTL_SECONDS = 24 * 3600
RANGE_JOB_STALL_SECONDS = 30 * 60  # no heartbeat for this long => flagged stalled

# Project data-bus event type carrying the job record; widgets subscribed to
# project events (SSE `project_events=1`) receive live progress — no polling.
RANGE_JOB_EVENT_TYPE = "kdcube.opex.aggregation_job"

_local_range_job: Optional[dict] = None  # fallback store when Redis is off
_range_job_relay = None  # lazily built ChatRelayCommunicator for bus emits


async def _emit_range_job_event(record: dict) -> None:
    """Broadcast the job record on the project data bus. Fire-and-forget: a
    bus failure never fails the job — the status endpoint stays authoritative."""
    global _range_job_relay
    try:
        from kdcube_ai_app.apps.chat.emitters import ChatRelayCommunicator, PROJECT_BROADCAST_ROOM

        settings = get_settings()
        tenant, project = settings.TENANT, settings.PROJECT
        if _range_job_relay is None:
            _range_job_relay = ChatRelayCommunicator()
        payload = {
            "type": RANGE_JOB_EVENT_TYPE,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": {
                "request_id": f"agg-range-{record.get('job_id')}",
                "tenant": tenant,
                "project": project,
                "user": "opex-aggregator",
            },
            "conversation": {"session_id": PROJECT_BROADCAST_ROOM, "conversation_id": "", "turn_id": ""},
            "event": {
                "agent": "opex-aggregator",
                "title": "Spend aggregates rebuild",
                "status": record.get("status"),
                "step": "opex.aggregation.range",
            },
            "data": {"job": dict(record)},
            "route": "chat_service",
        }
        await _range_job_relay.emit_project(
            event="chat_service", data=payload, tenant=tenant, project=project,
        )
    except Exception:
        logger.debug(
            "[OPEX Aggregator] range-job bus emit failed (status endpoint still authoritative)",
            exc_info=True,
        )


async def _publish_range_job(record: dict) -> None:
    """Persist the record, then broadcast it — every state change is one call."""
    await _save_range_job(record)
    await _emit_range_job_event(record)


def _range_job_key() -> str:
    settings = get_settings()
    return f"acct:agg:rangejob:{settings.TENANT}:{settings.PROJECT}"


async def _save_range_job(record: dict) -> None:
    global _local_range_job
    redis = await _get_agg_redis()
    if redis:
        await redis.set(_range_job_key(), json.dumps(record), ex=RANGE_JOB_TTL_SECONDS)
    else:
        _local_range_job = record


async def read_range_job() -> Optional[dict]:
    """Current job record, with `stalled` computed from the heartbeat."""
    redis = await _get_agg_redis()
    record = None
    if redis:
        raw = await redis.get(_range_job_key())
        if raw:
            try:
                record = json.loads(raw)
            except Exception:
                record = None
    else:
        record = _local_range_job
    if record and record.get("status") == "running":
        record = dict(record)
        record["stalled"] = (time.time() - float(record.get("heartbeat", 0))) > RANGE_JOB_STALL_SECONDS
    return record


async def _run_range_job(record: dict) -> None:
    start = date.fromisoformat(record["start_date"])
    end = date.fromisoformat(record["end_date"])
    try:
        current = start
        while current <= end:
            record["current_day"] = current.isoformat()
            record["heartbeat"] = time.time()
            await _publish_range_job(record)

            await _run_daily_and_monthly_for_date(current)

            record["days_done"] += 1
            record["heartbeat"] = time.time()
            await _publish_range_job(record)
            current += timedelta(days=1)

        record["status"] = "done"
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        await _publish_range_job(record)
        logger.info("[OPEX Aggregator] Range job %s done (%s..%s)",
                    record["job_id"], record["start_date"], record["end_date"])
    except Exception as e:
        logger.exception("[OPEX Aggregator] Range job %s failed", record["job_id"])
        record["status"] = "failed"
        record["error"] = str(e)
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        try:
            await _publish_range_job(record)
        except Exception:
            logger.exception("[OPEX Aggregator] Could not persist failure for job %s", record["job_id"])


async def start_range_job(start: date, end: date) -> tuple[dict, bool]:
    """Start a background rebuild for [start, end].

    Returns (record, started). started=False means a live (non-stalled) job is
    already running — its record is returned instead. A done/failed/stalled
    record is replaced; per-day Redis locks make an overlap with a stalled but
    still-working task safe (days are skipped, not repeated).
    """
    existing = await read_range_job()
    if existing and existing.get("status") == "running" and not existing.get("stalled"):
        return existing, False

    record = {
        "job_id": str(uuid.uuid4()),
        "status": "running",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days_total": (end - start).days + 1,
        "days_done": 0,
        "current_day": None,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "error": None,
        "heartbeat": time.time(),
    }

    redis = await _get_agg_redis()
    if redis:
        # Atomic claim: NX wins the slot; on loss re-check whether the winner
        # (or a pre-existing record) is live, and only replace a finished or
        # stalled one. Per-day locks keep even a lost race double-work-safe.
        claimed = await redis.set(_range_job_key(), json.dumps(record), ex=RANGE_JOB_TTL_SECONDS, nx=True)
        if not claimed:
            current = await read_range_job()
            if current and current.get("status") == "running" and not current.get("stalled"):
                return current, False
            await redis.set(_range_job_key(), json.dumps(record), ex=RANGE_JOB_TTL_SECONDS)
    else:
        await _save_range_job(record)

    await _emit_range_job_event(record)
    asyncio.create_task(_run_range_job(record))
    return record, True

async def _run_daily_and_monthly_for_date(run_date: date, *, recompute: bool = False) -> None:
    """
    Compute daily aggregate for run_date and monthly aggregate for its month.

    Uses a Redis lock so only one instance per (tenant, project, date)
    actually does the work.

    ``recompute=True`` re-aggregates even when the day's aggregate files exist —
    the intra-day today-refresh needs it, because today's aggregate is partial
    by definition and must be overwritten on every refresh.
    """
    agg = _get_aggregator()
    redis = await _get_agg_redis()

    from kdcube_ai_app.apps.chat.sdk.config import get_settings
    settings = get_settings()
    tenant = settings.TENANT
    project = settings.PROJECT

    lock_key = f"acct:agg:{tenant}:{project}:{run_date.isoformat()}"
    token = str(uuid.uuid4())
    lock_ttl_seconds = 4 * 3600  # 4 hours

    # Acquire distributed lock if Redis is available
    if redis:
        got_lock = await redis.set(lock_key, token, ex=lock_ttl_seconds, nx=True)
        if not got_lock:
            logger.info(
                "[OPEX Aggregator] Another instance holds lock %s, "
                "skipping aggregation for %s/%s on %s",
                lock_key, tenant, project, run_date.isoformat()
            )
            return
    else:
        logger.info(
            "[OPEX Aggregator] Redis not configured, running aggregation for %s/%s "
            "on %s without distributed lock",
            tenant, project, run_date.isoformat()
        )

    try:
        date_str = run_date.isoformat()

        # Daily (only this date, skip_existing=True so reruns are safe)
        logger.info(
            "[OPEX Aggregator] Aggregating daily for %s/%s on %s",
            tenant, project, date_str
        )
        await agg.aggregate_daily_range_for_project(
            tenant_id=tenant,
            project_id=project,
            date_from=date_str,
            date_to=date_str,
            skip_existing=not recompute,
        )

        # Monthly
        logger.info(
            "[OPEX Aggregator] Aggregating monthly for %s/%s year=%d month=%d",
            tenant, project, run_date.year, run_date.month
        )
        await agg.aggregate_monthly_from_daily(
            tenant_id=tenant,
            project_id=project,
            year=run_date.year,
            month=run_date.month,
            require_full_coverage=False,
        )

        logger.info(
            "[OPEX Aggregator] Aggregation done for %s/%s on %s",
            tenant, project, run_date.isoformat()
        )

        # Refresh the derived spend-rollup index from the aggregates just
        # written. Failure here never fails aggregation: the files are the
        # source of truth and the reader falls back to them.
        try:
            await _update_spend_rollup(tenant, project, date_str)
        except Exception:
            logger.exception(
                "[OPEX Aggregator] spend-rollup update failed for %s/%s on %s "
                "(reports fall back to file aggregates)",
                tenant, project, date_str
            )

    except Exception:
        logger.exception(
            "[OPEX Aggregator] Failed to aggregate for %s/%s on %s",
            tenant, project, run_date.isoformat()
        )
    finally:
        if redis:
            try:
                current_val = await redis.get(lock_key)
                if current_val is not None and current_val.decode() == token:
                    await redis.delete(lock_key)
            except Exception:
                logger.exception(
                    "[OPEX Aggregator] Failed to release lock %s", lock_key
                )

async def aggregation_scheduler_loop() -> None:
    """
    Background loop:

      - reads cron from assembly.yaml routines.opex.agg_cron
      - falls back to settings/env only for compatibility
      - waits until the next scheduled time in Europe/Berlin
      - runs aggregation for *yesterday* (Berlin date)
      - repeats forever
    """
    logger.info(
        "[OPEX Aggregator] Scheduler loop started (tz=%s, cron=%s)",
        ACCOUNTING_TZ,
        _get_cron_expression(),
    )

    while True:
        now = datetime.now(ACCOUNTING_TZ)
        next_run = _compute_next_run(now)

        sleep_seconds = (next_run - now).total_seconds()
        logger.info(
            "[OPEX Aggregator] Sleeping %.0f seconds until next run at %s",
            sleep_seconds,
            next_run.isoformat(),
        )

        try:
            await asyncio.sleep(sleep_seconds)
        except asyncio.CancelledError:
            logger.info("[OPEX Aggregator] Scheduler loop cancelled")
            break

        # Semantics: always aggregate "yesterday" in Berlin time.
        run_date = (datetime.now(ACCOUNTING_TZ) - timedelta(days=1)).date()
        logger.info(
            "[OPEX Aggregator] Running scheduled aggregation for date %s (trigger=%s)",
            run_date.isoformat(),
            next_run.isoformat(),
        )
        await _run_daily_and_monthly_for_date(run_date)


async def today_refresh_scheduler_loop() -> None:
    """
    Intra-day refresh loop: re-aggregates TODAY (Berlin date) on its own cron
    (routines.opex.today_refresh_cron / OPEX_TODAY_REFRESH_CRON, default hourly).

    With this running, spend reports for windows that include the current day
    are served from aggregates that are at most one refresh interval stale,
    instead of raw-scanning today's per-event files on every request. Today's
    aggregate is partial by definition, so each run recomputes it
    (skip_existing=False) and refolds the month; the nightly run remains the
    final word for a completed day. Shares the per-(tenant, project, date)
    Redis lock with the nightly runner, so concurrent instances never duplicate
    the work.
    """
    expr = _get_today_refresh_cron()
    if not expr:
        logger.info("[OPEX Today-Refresh] Disabled by configuration")
        return
    logger.info(
        "[OPEX Today-Refresh] Scheduler loop started (tz=%s, cron=%s)",
        ACCOUNTING_TZ, expr,
    )

    while True:
        now = datetime.now(ACCOUNTING_TZ)
        try:
            next_run = croniter(expr, now).get_next(datetime)
        except Exception:
            logger.exception(
                "[OPEX Today-Refresh] Invalid cron expression '%s', "
                "falling back to '7 * * * *'", expr,
            )
            next_run = croniter("7 * * * *", now).get_next(datetime)

        try:
            await asyncio.sleep((next_run - now).total_seconds())
        except asyncio.CancelledError:
            logger.info("[OPEX Today-Refresh] Scheduler loop cancelled")
            break

        run_date = datetime.now(ACCOUNTING_TZ).date()
        logger.info(
            "[OPEX Today-Refresh] Refreshing aggregates for today %s",
            run_date.isoformat(),
        )
        await _run_daily_and_monthly_for_date(run_date, recompute=True)


async def _run_bundle_cleanup_once() -> None:
    if not _bundle_cleanup_enabled():
        return
    settings = get_settings()
    tenant = settings.TENANT
    project = settings.PROJECT
    redis = await _get_agg_redis()
    lock_key = f"bundles:cleanup:{tenant}:{project}"
    token = str(uuid.uuid4())
    lock_ttl = _bundle_cleanup_lock_ttl_seconds()

    if redis:
        got_lock = await redis.set(lock_key, token, ex=lock_ttl, nx=True)
        if not got_lock:
            logger.info(
                "[Bundles] Cleanup lock held by another instance: %s", lock_key
            )
            return
    else:
        logger.info("[Bundles] Redis not configured; running cleanup without lock")

    try:
        from kdcube_ai_app.infra.plugin.bundle_store import (
            _discover_example_bundle_ids,
            cleanup_old_shared_example_bundles,
            load_registry,
        )
        from kdcube_ai_app.infra.plugin.git_bundle import (
            cleanup_git_bundle_versions_async,
            resolve_managed_bundles_root,
        )
        from kdcube_ai_app.infra.plugin.bundle_refs import get_active_paths

        active_paths = await get_active_paths(redis, tenant=tenant, project=project)
        total_removed = 0
        reg = await load_registry(redis, tenant, project)
        bundles = reg.bundles or {}
        for bid, entry in bundles.items():
            repo = getattr(entry, "repo", None)
            if not repo:
                continue
            removed = await cleanup_git_bundle_versions_async(
                bundle_id=bid,
                git_url=repo,
                git_ref=getattr(entry, "ref", None),
                git_subdir=getattr(entry, "subdir", None),
                sparse=getattr(entry, "sparse", None),
                bundles_root=resolve_managed_bundles_root(),
                active_paths=active_paths,
            )
            total_removed += removed
        for bid in _discover_example_bundle_ids():
            total_removed += cleanup_old_shared_example_bundles(
                bundle_id=bid,
                bundles_root=resolve_managed_bundles_root(),
                active_paths=active_paths,
            )
        if total_removed:
            logger.info("[Bundles] Cleanup removed %d old bundle dirs", total_removed)
    except Exception:
        logger.exception("[Bundles] Cleanup failed")
    finally:
        if redis:
            try:
                current_val = await redis.get(lock_key)
                if current_val is not None and current_val.decode() == token:
                    await redis.delete(lock_key)
            except Exception:
                logger.exception("[Bundles] Failed to release cleanup lock %s", lock_key)


async def bundle_cleanup_loop() -> None:
    """
    Periodic cleanup loop for git bundles (safe across workers via Redis lock).
    """
    if not _bundle_cleanup_enabled():
        logger.info("[Bundles] Cleanup loop disabled (BUNDLE_CLEANUP_ENABLED=0)")
        return

    interval = _bundle_cleanup_interval_seconds()
    logger.info("[Bundles] Cleanup loop started (interval=%ss)", interval)
    while True:
        try:
            await _run_bundle_cleanup_once()
        except asyncio.CancelledError:
            logger.info("[Bundles] Cleanup loop cancelled")
            break
        except Exception:
            logger.exception("[Bundles] Cleanup loop error")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            logger.info("[Bundles] Cleanup loop cancelled")
            break
