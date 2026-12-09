"""The runtime-window lock a host watch reads, held by the CLI around its runtime actions.

A host may run a watch that checks the local runtime and may restart it (for example the dev-main watch
in App Ecosystem, ``products/kdcube/tools/devmain_watch``). While ``~/.kdcube/devmain-watch/WINDOW``
exists, such a watch only observes. ``kdcube start``, ``refresh``, ``reload`` and ``bundle reload`` hold
that lock for as long as they run, so the watch never acts in the middle of one.

The rules:

- **Only where a watch is installed.** The lock is written only when ``~/.kdcube/devmain-watch/``
  already exists; the CLI never creates that folder.
- **Never someone else's lock.** When a lock already exists (an installer's window spanning several
  commands, or another CLI process), the CLI leaves it alone: it neither overwrites nor removes it.
- **Removed on exit, success or failure,** and only while it still holds the exact line this process
  wrote. A process killed outright leaves its lock behind; the watch treats a lock 30 minutes past its
  expected end as stale and alerts.
- **The agreed one-line format:** ``<project> <item or correlation id> <start ISO> <expected-end ISO>``,
  here ``kdcube-cli <command>:<workdir name>:pid<pid> <start> <expected end>``.
"""
from __future__ import annotations

import datetime as _dt
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

WATCH_HOME = Path("~/.kdcube/devmain-watch")
LOCK_NAME = "WINDOW"

# How long each action is expected to take at most; the watch reads the lock as stale 30 minutes later.
EXPECTED_MINUTES = {
    "start": 30,
    "reload": 20,
    "bundle-reload": 20,
    "refresh": 30,
    "refresh-build": 120,
}


def _iso(moment: _dt.datetime) -> str:
    return moment.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def lock_line(command: str, workdir: Path, *, now: _dt.datetime, pid: int) -> str:
    minutes = EXPECTED_MINUTES.get(command, 30)
    ident = f"{command}:{Path(workdir).name or 'runtime'}:pid{pid}".replace(" ", "_")
    return f"kdcube-cli {ident} {_iso(now)} {_iso(now + _dt.timedelta(minutes=minutes))}\n"


@dataclass
class WindowLock:
    path: Path
    line: str

    def release(self) -> bool:
        """Remove the lock if it still holds this process's line. True when it was removed."""
        try:
            if self.path.read_text() != self.line:
                return False
            self.path.unlink()
            return True
        except OSError:
            return False


def hold(command: str, workdir: Path, *, watch_home: Optional[Path] = None,
         now: Optional[_dt.datetime] = None, pid: Optional[int] = None) -> Optional[WindowLock]:
    """Write the lock for ``command`` unless no watch is installed or a lock already exists.

    Returns the held lock (release it when the command ends), or None when nothing was written.
    Never raises for a filesystem problem: the lock is a courtesy to the watch, not a precondition.
    """
    home = Path(os.path.expanduser(str(watch_home or WATCH_HOME)))
    if not home.is_dir():
        return None
    path = home / LOCK_NAME
    line = lock_line(command, workdir, now=now or _dt.datetime.now(_dt.timezone.utc), pid=pid or os.getpid())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return None
    except OSError:
        return None
    try:
        os.write(fd, line.encode("utf-8"))
    except OSError:
        # A partial or empty lock would hold the watch for hours as malformed: take back what this call created.
        os.close(fd)
        try:
            path.unlink()
        except OSError:
            pass
        return None
    os.close(fd)
    return WindowLock(path=path, line=line)
