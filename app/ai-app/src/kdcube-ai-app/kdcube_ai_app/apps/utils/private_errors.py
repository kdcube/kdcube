# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

# kdcube_ai_app/apps/utils/private_errors.py
"""Errors whose own text stays out of the log and out of the answer.

An app says it where it declares a method: ``errors="private"`` on ``@api``,
``@mcp``, ``@ui_widget``, ``@cron``, ``@on_job`` or ``@data_bus_handler``. The
platform runs such a method inside ``app_errors(spec.errors)``. What fails
there is marked, and the mark goes with the error through every layer that
catches it and raises another one from it.

``PrivateErrorFilter`` stands on the log's handlers. For a marked error, for
one chained to or grouped with it, and for every error logged while such a
method runs, it writes the kinds of the errors and the places in the code, and
none of their texts. The line's other words are the writer's own and stay: a
line built as ``f"failed: {error}"`` holds the text before a filter sees it.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import re
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, List

from kdcube_ai_app.apps.utils.request_trace import current_request_id, failed_answer

ERRORS_LOGGED = "logged"
ERRORS_PRIVATE = "private"
ERROR_MODES = (ERRORS_LOGGED, ERRORS_PRIVATE)

_MARK = "__kdcube_private_error__"
_MAX_ERRORS = 20  # written into one line of the log
_SEARCHED = 10_000  # looked at for a mark
_MAX_PLACES = 12

_PRIVATE_CV: ContextVar[bool] = ContextVar("kdcube_private_errors", default=False)


def error_mode(value: Any) -> str:
    """``errors=`` of a declaration, checked: a typo is refused when the app loads."""
    if value not in ERROR_MODES:
        raise ValueError(f"Unsupported errors: {value!r}; expected one of {ERROR_MODES}")
    return value


def mark_private(error: BaseException) -> None:
    """Mark the error and all behind it: any of them may be logged alone later."""
    for item in _related(error, _SEARCHED):
        try:
            setattr(item, _MARK, True)
        except Exception:
            pass  # a kind of error that takes no attribute


@contextmanager
def app_errors(mode: str) -> Iterator[None]:
    """Run an app's method with what it declared about its errors.

    A method that declares nothing keeps what surrounds it: called from a private one, its errors are private too.
    """
    if mode != ERRORS_PRIVATE:
        yield
        return
    token = _PRIVATE_CV.set(True)
    try:
        yield
    except BaseException as error:
        mark_private(error)
        raise
    finally:
        _PRIVATE_CV.reset(token)


def _related(error: BaseException, most: int = _MAX_ERRORS) -> List[BaseException]:
    """The error, those it was raised from or during, and the members of a group, each once."""
    found: List[BaseException] = []
    seen: set[int] = set()
    waiting: List[BaseException] = [error]
    while waiting and len(found) < most:
        item = waiting.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        found.append(item)
        members = getattr(item, "exceptions", None) if isinstance(item, BaseExceptionGroup) else None
        waiting.extend(other for other in (item.__cause__, item.__context__, *(members or ())) if other is not None)
    return found


def is_private(error: BaseException) -> bool:
    return any(getattr(item, _MARK, False) is True for item in _related(error, _SEARCHED))


def error_kinds(error: BaseException) -> str:
    """The kinds of the error and of those behind it, the outermost first."""
    return " < ".join(type(item).__name__ for item in _related(error))


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
_MAX_ORIGINS = 600


def _plain(name: str, suffix: str = "") -> str:
    """A name as code has it. Anything else, such as an address, isn't repeated."""
    return name if name.endswith(suffix) and _NAME.fullmatch(name.removesuffix(suffix)) else "?"


def error_origins(error: BaseException) -> str:
    """For one line of a log: each kind with the file, line and function that raised it, the outermost first.

    Never an error's own text, and no folder: an app's folder can be called anything. It reads no source and never
    raises, because it is used where an error must not stop the work.
    """
    try:
        return " < ".join(_origin(item) for item in _related(error))[:_MAX_ORIGINS]
    except Exception:
        return "?"


def _origin(error: BaseException) -> str:
    kind, raised = _plain(type(error).__name__), error.__traceback__
    while raised is not None and raised.tb_next is not None:
        raised = raised.tb_next
    if raised is None:
        return kind
    code = raised.tb_frame.f_code
    return (f"{kind} at {_plain(os.path.basename(code.co_filename), '.py')}:{raised.tb_lineno} in"
            f" {_plain(code.co_name.strip('<>'))}")


def told_to_caller(error: BaseException, what: str) -> str:
    """The error's text for its caller, or the plain answer with the request's id when it is private."""
    return failed_answer(what) if is_private(error) else str(error)


def _described(error: BaseException) -> str:
    lines = []
    for item in _related(error):
        lines.append(f"  {type(item).__module__}.{type(item).__qualname__}")
        for frame in traceback.extract_tb(item.__traceback__)[-_MAX_PLACES:]:
            lines.append(f"    {frame.filename}:{frame.lineno} in {frame.name}")
    return "\n".join(lines)


class PrivateErrorFilter(logging.Filter):
    """Takes the texts of private errors off a record. It never drops a record and never raises."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._clean(record)
        except Exception as problem:
            # Unknown whether it was private, so nothing of the error is written but its kind.
            info = record.exc_info
            kind = getattr(info[0], "__name__", "?") if isinstance(info, tuple) and info else "?"
            record.msg = "An error could not be described (%s). Kind of the error: %s. Request %s. Written at %s:%s"
            record.args = (type(problem).__name__, kind, current_request_id() or "-", record.pathname, record.lineno)
            record.exc_info = record.exc_text = None
        return True

    @staticmethod
    def _clean(record: logging.LogRecord) -> None:
        def hidden(value: Any) -> bool:
            return isinstance(value, BaseException) and (_PRIVATE_CV.get() or is_private(value))

        def cleaned(value: Any, depth: int = 0) -> Any:
            """The value, with each private error in it, also inside plain collections, as the name of its kinds."""
            if hidden(value):
                return error_kinds(value)
            if depth < 4 and type(value) in (tuple, list, set, frozenset):
                items = [cleaned(item, depth + 1) for item in value]
                return value if all(new is old for new, old in zip(items, value)) else type(value)(items)
            if depth < 4 and type(value) is dict:
                words = {key: cleaned(item, depth + 1) for key, item in value.items()}
                return value if all(words[key] is value[key] for key in value) else words
            return value

        record.args = cleaned(record.args)
        record.msg = cleaned(record.msg)

        error = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        if hidden(error):
            # A handler's formatter writes exc_text as it stands.
            record.exc_text = "Private error, its text is left out:\n" + _described(error)
            record.exc_info = None


def keep_stream_errors_private(result: Any) -> Any:
    """Mark what fails while an answer is still being sent, after the method itself has returned.

    ``result`` is what the method returned: a ``BundleStreamResponse`` (``chunks``), a streaming HTTP response
    (``body_iterator``), or anything else, which stays as it is.
    """
    if dataclasses.is_dataclass(result) and hasattr(result, "chunks"):
        return dataclasses.replace(result, chunks=_private_stream(result.chunks))
    if hasattr(result, "body_iterator"):
        result.body_iterator = _private_stream(result.body_iterator)
    return result


def _private_stream(chunks: Any) -> Any:
    # Each piece is made as part of the private method; between two pieces the reader's own errors are its own.
    if hasattr(chunks, "__aiter__"):
        async def passed() -> Any:
            source = chunks.__aiter__()
            try:
                while True:
                    with app_errors(ERRORS_PRIVATE):
                        try:
                            chunk = await source.__anext__()
                        except StopAsyncIteration:
                            return
                    yield chunk
            finally:
                close = getattr(source, "aclose", None)
                if close is not None:
                    with app_errors(ERRORS_PRIVATE):
                        await close()
        return passed()

    def passed_sync() -> Any:
        source = iter(chunks)
        try:
            while True:
                with app_errors(ERRORS_PRIVATE):
                    try:
                        chunk = next(source)
                    except StopIteration:
                        return
                yield chunk
        finally:
            close = getattr(source, "close", None)
            if close is not None:
                with app_errors(ERRORS_PRIVATE):
                    close()
    return passed_sync()


def _worded_for_caller(error: BaseException, tool_error: type) -> bool:
    """A tool's own refusal, an unknown tool or arguments that don't fit: the caller needs the text to do better."""
    cause = error.__cause__
    if not isinstance(error, tool_error):
        return False
    return cause is None or isinstance(cause, tool_error) or (
        type(cause).__name__ == "ValidationError" and str(getattr(cause, "title", "")).endswith("Arguments"))


def keep_server_errors_private(server: Any) -> None:
    """Give an MCP server's tools and prompts the plain answer for an unexpected error.

    The MCP library writes the error's text into the answer itself, before the platform sees it. What is worded for the
    caller stays as it is: ``ToolError`` and ``MCPError``, an unknown tool or prompt, and what is wrong with the arguments.
    Resources need nothing: the library keeps their errors' texts to itself. A server without these methods, such as a bare ASGI app, answers as its own code does.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    def prompt_worded(name: str, error: BaseException) -> bool:
        # The library's own two refusals; it puts "Error rendering prompt" before everything the prompt itself raises.
        return str(error) == f"Unknown prompt: {name}" or str(error).startswith("Missing required arguments: ")

    _keep_private(server, "call_tool", "tool", ToolError, lambda _name, error: _worded_for_caller(error, ToolError))
    _keep_private(server, "get_prompt", "prompt", ValueError, prompt_worded)


def _keep_private(server: Any, method: str, what: str, refusal: type, worded: Callable[[str, BaseException], bool]) -> None:
    from mcp.shared.exceptions import MCPError

    asked = getattr(server, method, None)
    if asked is None or getattr(asked, _MARK, False):
        return

    async def ask_private(name: str, *args: Any, **kwargs: Any) -> Any:
        try:
            with app_errors(ERRORS_PRIVATE):
                return await asked(name, *args, **kwargs)
        except MCPError:
            raise
        except Exception as error:
            if worded(name, error):
                raise
            logging.getLogger(__name__).exception("A %s of an app failed: %s", what, name)
            raise refusal(failed_answer(name)) from error

    setattr(ask_private, _MARK, True)
    setattr(server, method, ask_private)
