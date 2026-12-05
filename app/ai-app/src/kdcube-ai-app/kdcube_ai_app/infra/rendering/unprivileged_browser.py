# SPDX-License-Identifier: MIT
"""Run the SDK's headless Chromium as an unprivileged user.

Chromium's own sandbox cannot run in KDCube's containers: Docker's default seccomp
profile blocks the namespaces it needs, and Fargate allows neither a custom seccomp
profile nor ``CAP_SYS_ADMIN``. So the browser runs with ``--no-sandbox``, and a
renderer escape would land in the process that started it, with that process's
user, capabilities and environment (chat-proc runs as root, next to its secrets).

When the process runs as root and ``setpriv`` is installed, the browser is started
through a small wrapper instead:

- every browser process runs as ``nobody`` (uid and gid 65534) with no
  supplementary groups and no capabilities, effective or bounding;
- its environment is empty apart from ``HOME``, ``PATH`` and the locale and font
  variables in ``_PASSED_ENVIRONMENT``, so it holds no secret and no cloud
  credential address;
- the profile directory Playwright creates (as root) is handed to that user just
  before the switch.

The browser then reads no local file itself: the render request policy serves the
files a page may load from the Playwright driver (``request_policy``).

Where the process does not run as root (a host whose user is not uid 1000 runs the
containers as that user), it cannot switch users: the browser starts as before,
and that is logged once.
"""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

UNPRIVILEGED_UID = 65534
UNPRIVILEGED_GID = 65534

# Variables the browser keeps: locale, time zone and fonts. Nothing else of the
# starting process's environment reaches it.
_PASSED_ENVIRONMENT = ("LANG", "LC_ALL", "TZ", "FONTCONFIG_FILE", "FONTCONFIG_PATH")

_logged_unavailable = False


def unavailable_reason() -> Optional[str]:
    """Why the browser cannot be started unprivileged here, or None when it can."""

    if os.name != "posix" or not hasattr(os, "geteuid"):
        return "the host is not POSIX"
    if os.geteuid() != 0:
        return "the process does not run as root, so it cannot switch the browser to another user"
    if not shutil.which("setpriv"):
        return "setpriv is not installed"
    return None


def _log_unavailable_once(reason: str) -> None:
    global _logged_unavailable
    if not _logged_unavailable:
        _logged_unavailable = True
        logger.warning("rendering browser runs as the process user: %s", reason)


def wrapper_script(real_executable: str, home: Path, environment: dict[str, str]) -> str:
    """The shell wrapper that starts ``real_executable`` as the unprivileged user."""

    owner = f"{UNPRIVILEGED_UID}:{UNPRIVILEGED_GID}"
    env_args = " ".join(
        shlex.quote(f"{name}={value}")
        for name, value in [("HOME", str(home)), ("PATH", "/usr/bin:/bin"), *sorted(environment.items())]
    )
    return (
        "#!/bin/sh\n"
        "# Started by the KDCube SDK (kdcube_ai_app.infra.rendering.unprivileged_browser).\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in\n"
        f"    --user-data-dir=*) chown -R {owner} -- \"${{arg#--user-data-dir=}}\" ;;\n"
        "  esac\n"
        "done\n"
        f"exec setpriv --reuid={UNPRIVILEGED_UID} --regid={UNPRIVILEGED_GID} --clear-groups "
        "--inh-caps=-all --bounding-set=-all "
        f"env -i {env_args} {shlex.quote(real_executable)} \"$@\"\n"
    )


def unprivileged_executable(real_executable: str) -> Optional[str]:
    """A wrapper that starts ``real_executable`` unprivileged, or None where that is not possible."""

    reason = unavailable_reason()
    if reason is not None:
        _log_unavailable_once(reason)
        return None
    base = Path(tempfile.mkdtemp(prefix="kdcube-chromium-"))
    base.chmod(0o711)  # the browser user may pass through to its home, and list nothing
    home = base / "home"
    home.mkdir(mode=0o700)
    os.chown(home, UNPRIVILEGED_UID, UNPRIVILEGED_GID)
    environment = {name: os.environ[name] for name in _PASSED_ENVIRONMENT if os.environ.get(name)}
    wrapper = base / "chromium"
    wrapper.write_text(wrapper_script(real_executable, home, environment))
    wrapper.chmod(0o700)
    return str(wrapper)
