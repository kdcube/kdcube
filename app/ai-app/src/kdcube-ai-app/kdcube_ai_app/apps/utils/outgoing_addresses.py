# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

"""Keep only the host of an outgoing call's address in the logs.

The network libraries write lines with the whole address of a call. The path,
the query and the ``user:password@`` part of an address can hold a secret:
some services are reached at an address that is itself the key. Whoever reads
the log would read it. So the lines of these libraries keep the scheme and the
host, and ``/...`` stands for the rest, also where only a path is written:

    HTTP Request: POST https://mcp.example.com/... "HTTP/1.1 200 OK"

Every log record is made in one place, the record factory, so a logger a
library adds tomorrow is covered as well. Only lines the libraries write
themselves are changed. What an app logs under its own logger is the app's to
keep clean, and so is a secret in the host name.
"""

from __future__ import annotations

import logging
import re

# The first part of a logger's name. ``asyncio`` writes the error of a task
# nobody waited for, and that error can be one of an outgoing call. ``client``
# is the name one file of ``mcp`` gives its logger.
OUTGOING_CALL_LIBRARIES = frozenset({
    "aiohttp",
    "asyncio",
    "botocore",
    "client",
    "httpcore",
    "httpcore2",
    "httpx",
    "httpx2",
    "mcp",
    "requests",
    "urllib3",
    "websockets",
})

# These write whole headers at DEBUG, cookies and keys among them.
_NEVER_AT_DEBUG = ("hpack", "httpcore", "httpcore2", "websockets")

# A service can send words of any length, and they are logged. So each rule
# reads a long word once: a scheme is short, and a host begins at a word's start.
# An apostrophe may stand in a path unescaped, so it does not end an address.
_ADDRESS = re.compile(r"""([a-z][a-z0-9+.\-]{0,20}://)([^\s/?#"<>]*)([/?#][^\s"<>]*)?""", re.IGNORECASE)
# A host with no scheme before it: ``example.com/s/key``, ``example.com:443/s/key``.
_BARE_HOST = re.compile(r"""(?<![\w.\-/:@%])([\w\-]+(?:\.[\w\-]+)+(?::\d+)?)(/[^\s"<>]+)""")
# A path with no host before it: ``GET /s/key``, ``url:/s/key``, ``b'/s/key'``.
_PATH = re.compile(r"""(?:(?<![\w.:/\]\-])/|(?<=:)/(?!/))[^\s"<>]+""")
# A place in the code says where a fault is, and stays: ``/app/service.py:12``.
_CODE_PLACE = re.compile(r"[^?#]+\.py:\d+[,)]?")
_TRACEBACK_FILE = re.compile(r'[\s|+]*File "[^"]+", line \d+(, in .*)?')


def _host_only(found: re.Match[str]) -> str:
    scheme, host, rest = found.groups()
    return f"{scheme}{host.rpartition('@')[2]}{'/...' if rest and rest != '/' else rest or ''}"


def _no_path(found: re.Match[str]) -> str:
    return found[0] if _CODE_PLACE.fullmatch(found[0]) else "/..."


def _bare_host_only(found: re.Match[str]) -> str:
    return found[0] if _CODE_PLACE.fullmatch(found[0]) else f"{found[1]}/..."


def _cut_line(line: str) -> str:
    if _TRACEBACK_FILE.fullmatch(line):
        return line
    return _PATH.sub(_no_path, _BARE_HOST.sub(_bare_host_only, _ADDRESS.sub(_host_only, line)))


def cut_addresses(text: str) -> str:
    """``text`` with every address cut to its scheme and host, and every bare path cut."""
    return "\n".join(_cut_line(line) for line in text.split("\n"))


def _cut_record(record: logging.LogRecord) -> None:
    """Cut the addresses in a record, its traceback included; nothing is dropped."""
    try:
        record.msg, record.args = cut_addresses(record.getMessage()), ()
        if record.exc_info:
            # A formatter prints this text. The error itself goes, so that no
            # handler writes it out anew with the whole address.
            record.exc_text = cut_addresses(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = cut_addresses(record.stack_info)
    except Exception:  # noqa: BLE001 - a log line never breaks the call it is about
        record.msg, record.args = "(a line about an outgoing call could not be read)", ()
        record.exc_info = record.exc_text = record.stack_info = None


def keep_addresses_out_of_logs() -> None:
    """Let every record of the libraries above pass through the cut, once."""
    for name in _NEVER_AT_DEBUG:
        logger = logging.getLogger(name)
        logger.setLevel(max(logger.level, logging.INFO))

    make = logging.getLogRecordFactory()
    if getattr(make, "keeps_addresses_out", False):
        return

    def make_record(name, *args, **kwargs):
        record = make(name, *args, **kwargs)
        if str(name).partition(".")[0] in OUTGOING_CALL_LIBRARIES:
            _cut_record(record)
        return record

    make_record.keeps_addresses_out = True
    logging.setLogRecordFactory(make_record)
