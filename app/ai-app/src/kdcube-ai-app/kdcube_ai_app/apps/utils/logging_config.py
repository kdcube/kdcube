# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# logging_config.py
import logging
import os
import re
import errno
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
from kdcube_ai_app.apps.chat.sdk.config import get_settings
from kdcube_ai_app.apps.utils.outgoing_addresses import keep_addresses_out_of_logs
from kdcube_ai_app.apps.utils.private_errors import PrivateErrorFilter


# The default line: time, logger, level, then the app (when inside one) and
# the request trace (when inside a request), then the message. Outside any
# request both segments are empty, so service logs keep their plain shape.
DEFAULT_LOG_FORMAT = (
    "%(asctime)s - %(name)s - %(levelname)s%(bundle_segment)s%(trace_segment)s - %(message)s"
)

# Labels of the trace segment, in print order. The record also carries every
# field under its own name (``%(request_id)s``, ``%(user_id)s``, ...) for a
# custom ``log_format``.
_TRACE_SEGMENT_LABELS = (
    ("request_id", "req"),
    ("user_id", "user"),
    ("session_id", "session"),
    ("conversation_id", "conv"),
    ("turn_id", "turn"),
    ("task_id", "task"),
)


def _to_level(name: str, default: int) -> int:
    try:
        return getattr(logging, (name or "").upper())
    except Exception:
        return default


def _env_text(name: str) -> str | None:
    value = str(os.getenv(name) or "").strip()
    return value or None


def _env_int(name: str) -> int | None:
    raw = _env_text(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except Exception:
        return None


class BundleContextFilter(logging.Filter):
    """Attach the app and the request trace to every log record.

    Fields set on every record (``-`` when unknown): ``bundle_id``, ``tenant``,
    ``project``, ``request_id``, ``user_id``, ``session_id``,
    ``conversation_id``, ``turn_id``, ``task_id``; plus the two preformatted
    segments ``bundle_segment`` and ``trace_segment`` used by the default
    format (empty outside an app or a request).

    Sources, best effort: the request trace bound by ingress or any other
    entry point (``request_trace``), then the task payload bound while a
    worker runs it (``comm_ctx`` request context), which wins for the fields
    it carries. A field already set on the record (``extra=``) is kept.
    """

    _MISSING = "-"
    _FIELDS = (
        "tenant",
        "project",
        "request_id",
        "user_id",
        "session_id",
        "conversation_id",
        "turn_id",
        "task_id",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        context = self._current_context()
        bundle_id = context.get("bundle_id") or ""
        if not getattr(record, "bundle_id", None):
            setattr(record, "bundle_id", bundle_id)
        if not getattr(record, "bundle_segment", None):
            segment = f" - [bundle={bundle_id}]" if bundle_id else ""
            setattr(record, "bundle_segment", segment)

        for field in self._FIELDS:
            if not getattr(record, field, None):
                setattr(record, field, context.get(field) or self._MISSING)

        if getattr(record, "trace_segment", None) is None:
            parts = []
            for field, label in _TRACE_SEGMENT_LABELS:
                value = getattr(record, field, None)
                if value and value != self._MISSING:
                    parts.append(f"{label}={value}")
            setattr(record, "trace_segment", f" - [{' '.join(parts)}]" if parts else "")
        return True

    @classmethod
    def _current_context(cls) -> dict[str, str]:
        context: dict[str, str] = {}

        try:
            from kdcube_ai_app.apps.utils.request_trace import current_trace  # noqa: WPS433

            context.update(current_trace())
        except Exception:
            pass

        try:
            from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import (  # noqa: WPS433
                get_current_bundle_id,
                get_current_request_context,
            )

            bundle_id = get_current_bundle_id()
            if bundle_id:
                context["bundle_id"] = str(bundle_id)

            request_context = get_current_request_context()
            if request_context is not None:
                routing = getattr(request_context, "routing", None)
                actor = getattr(request_context, "actor", None)
                user = getattr(request_context, "user", None)
                meta = getattr(request_context, "meta", None)
                request = getattr(request_context, "request", None)
                values = {
                    "bundle_id": getattr(routing, "bundle_id", None),
                    "tenant": getattr(actor, "tenant_id", None),
                    "project": getattr(actor, "project_id", None),
                    "user_id": getattr(user, "user_id", None),
                    "session_id": getattr(routing, "session_id", None),
                    "conversation_id": getattr(routing, "conversation_id", None),
                    "turn_id": getattr(routing, "turn_id", None),
                    "task_id": getattr(meta, "task_id", None),
                    "request_id": getattr(request, "request_id", None),
                }
                from kdcube_ai_app.apps.utils.request_trace import sanitize_trace_value  # noqa: WPS433

                for key, value in values.items():
                    # Payload fields can carry client input: the same
                    # validation as the bound trace, so a malformed value is
                    # dropped instead of reaching the log line.
                    safe = value if key == "bundle_id" else sanitize_trace_value(key, value)
                    if safe:
                        context[key] = str(safe)
        except Exception:
            pass

        return context


class HttpxQueryFilter(logging.Filter):
    """httpx logs each request with its whole address. What stands behind the ``?`` can be somebody's search words or a
    key, so the line keeps method, host, path and status only."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > 1 and "?" in str(args[1]):
            record.args = (args[0], str(args[1]).split("?", 1)[0], *args[2:])
        return True


class FileLinkAccessFilter(logging.Filter):
    """Uvicorn's access line carries each address. A link to a stored file keeps its name in the address; the line
    keeps the route only (the path goes through logged_request_path)."""

    def filter(self, record: logging.LogRecord) -> bool:
        from kdcube_ai_app.apps.utils.request_trace import FILE_CAPABILITY_PATH, logged_request_path

        def hide(value):
            if not isinstance(value, str) or FILE_CAPABILITY_PATH not in value:
                return value
            if value.startswith(FILE_CAPABILITY_PATH):
                return logged_request_path(value)
            return re.sub(re.escape(FILE_CAPABILITY_PATH) + r"[^\s?]*", FILE_CAPABILITY_PATH + "{address}", value)

        if isinstance(record.args, tuple):
            record.args = tuple(hide(a) for a in record.args)
        if isinstance(getattr(record, "request_line", None), str):
            record.request_line = hide(record.request_line)
        return True


class SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler variant that tolerates concurrent rollover races."""

    def doRollover(self):
        try:
            super().doRollover()
        except OSError as exc:
            if getattr(exc, "errno", None) != errno.ENOENT:
                raise
            # Another worker rotated or removed the file between exists() and
            # rename(). Keep logging alive; losing one rollover race is better
            # than emitting logging tracebacks into the service log stream.
            if self.stream:
                try:
                    self.stream.close()
                except Exception:
                    pass
                self.stream = None
            if not self.delay:
                self.stream = self._open()


def configure_logging():
    # A child process (the code sandbox) receives the request trace of the
    # turn that started it as KDCUBE_TRACE_* variables; bind it so every log
    # line of the child carries the same ids.
    if any(key.startswith("KDCUBE_TRACE_") for key in os.environ):
        try:
            from kdcube_ai_app.apps.utils.request_trace import bind_trace_from_env  # noqa: WPS433

            bind_trace_from_env()
        except Exception:
            pass
    # --- Global settings from config ---
    _log = get_settings().PLATFORM.LOG
    log_level_name = (_env_text("LOG_LEVEL") or _log.LOG_LEVEL or "INFO").upper()
    log_format = _env_text("LOG_FORMAT") or getattr(_log, "LOG_FORMAT", None) or DEFAULT_LOG_FORMAT
    level = _to_level(log_level_name, logging.INFO)
    context_filter = BundleContextFilter()

    # ---- Console handler ----
    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.addFilter(context_filter)
    console_handler.addFilter(PrivateErrorFilter())
    console_handler.setFormatter(logging.Formatter(log_format))

    # ---- File handler with rotation ----
    log_dir = Path(_env_text("LOG_DIR") or _log.LOG_DIR or "logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    file_prefix = _env_text("LOG_FILE_PREFIX") or _log.LOG_FILE_PREFIX or "kdcube"
    base_log_path = log_dir / f"{file_prefix}.log"

    max_mb = _env_int("LOG_MAX_MB") or _log.LOG_MAX_MB
    backup_count = _env_int("LOG_BACKUP_COUNT") or _log.LOG_BACKUP_COUNT

    file_handler = SafeRotatingFileHandler(
        base_log_path,
        maxBytes=max_mb * 1024 * 1024,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.addFilter(context_filter)
    file_handler.addFilter(PrivateErrorFilter())
    file_handler.setFormatter(logging.Formatter(log_format))

    # ---- Root logger as single source of truth ----
    root = logging.getLogger()
    root.setLevel(level)

    # Clear any existing handlers (important when reloading / in tests)
    for h in list(root.handlers):
        root.removeHandler(h)

    # Install our handlers
    root.addHandler(console_handler)
    root.addHandler(file_handler)
    _ensure_exec_banner(file_handler)

    # Route warnings.warn(...) into logging
    logging.captureWarnings(True)

    # --- Normalize noisy / framework loggers ---
    # You can tune these via env if needed.
    desired_levels = {
        # uvicorn (you run with log_config=None, but set levels anyway)
        "uvicorn": os.getenv("UVICORN_LEVEL", log_level_name),
        "uvicorn.error": os.getenv("UVICORN_ERROR_LEVEL", log_level_name),
        "uvicorn.access": os.getenv("UVICORN_ACCESS_LEVEL", "WARNING"),

        # python-socketio / python-engineio
        "socketio": os.getenv("SOCKETIO_LEVEL", "INFO"),
        "socketio.server": os.getenv("SOCKETIO_LEVEL", "INFO"),
        "socketio.client": os.getenv("SOCKETIO_LEVEL", "INFO"),
        "engineio": os.getenv("ENGINEIO_LEVEL", "WARNING"),
        "engineio.server": os.getenv("ENGINEIO_LEVEL", "WARNING"),
        "engineio.client": os.getenv("ENGINEIO_LEVEL", "WARNING"),


        # asyncio, etc.
        "asyncio": os.getenv("ASYNCIO_LEVEL", "WARNING"),
        "watchfiles": os.getenv("WATCHFILES_LEVEL", "WARNING"),
        "aiohttp.access": os.getenv("AIOHTTP_ACCESS_LEVEL", "WARNING"),

        # 🧊 quiet AWS creds noise
        "aiobotocore.credentials": os.getenv("AIOBOTOCORE_CREDENTIALS_LEVEL", "WARNING"),
        # (optional, sometimes botocore itself also logs similarly)
        "botocore.credentials": os.getenv("BOTOCORE_CREDENTIALS_LEVEL", "WARNING"),
    }

    for name, lvl_name in desired_levels.items():
        lg = logging.getLogger(name)
        # Remove any handlers these libs may have attached (causes duplicates)
        for h in list(lg.handlers):
            lg.removeHandler(h)
        lg.propagate = True                 # bubble up to root only
        lg.setLevel(_to_level(lvl_name, level))

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(existing, FileLinkAccessFilter) for existing in access_logger.filters):
        access_logger.addFilter(FileLinkAccessFilter())

    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(existing, HttpxQueryFilter) for existing in httpx_logger.filters):
        httpx_logger.addFilter(HttpxQueryFilter())

    # Mute noisy socket.io chatter
    logging.getLogger("socketio").setLevel(logging.WARNING)
    logging.getLogger("socketio.server").setLevel(logging.WARNING)
    # (optional) also quiet engineio ping/pong
    logging.getLogger("engineio").setLevel(logging.WARNING)
    logging.getLogger("engineio.server").setLevel(logging.WARNING)

    # An address can hold a secret: the network libraries' lines keep its host only
    keep_addresses_out_of_logs()


def _ensure_exec_banner(handler: logging.Handler) -> None:
    if not os.getenv("EXECUTION_SANDBOX"):
        return
    exec_id = os.getenv("EXECUTION_ID")
    if not exec_id:
        return
    base = getattr(handler, "baseFilename", None)
    if not base:
        return
    path = Path(base)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        banner = f"===== EXECUTION {exec_id} START {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} =====\n"
        if path.exists():
            try:
                with open(path, "rb") as f:
                    f.seek(max(0, path.stat().st_size - 2048))
                    tail = f.read().decode("utf-8", errors="ignore")
                if f"===== EXECUTION {exec_id} START" in tail:
                    return
            except Exception:
                pass
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n" + banner)
    except Exception:
        pass
