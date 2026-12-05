# SPDX-License-Identifier: MIT
"""Run the SDK's headless Chromium as an unprivileged user.

Chromium's own sandbox cannot run in KDCube's containers: Docker's default seccomp
profile blocks the namespaces it needs, and Fargate allows neither a custom seccomp
profile nor ``CAP_SYS_ADMIN``. So the browser runs with ``--no-sandbox``, and a
renderer escape would land in the process that started it, with that process's
user, capabilities and environment (chat-proc runs as root, next to its secrets).

The browser is started as ``nobody`` (uid and gid 65534) instead, in one of two ways:

- **The service is not root** (chat-proc runs as ``appuser``: Compose starts it as
  uid 1000, and on ECS the image's entrypoint drops to it with ``gosu``): through
  ``kdcube-browser-launcher``, a small setuid-root program the chat-proc image
  installs mode 4750 root:appuser (``launcher/kdcube_browser_launcher.c``). It can
  only lower privileges: it starts nothing but the image's Playwright browser, and
  hands nothing but the caller's own new profile directory to ``nobody``.
- **The process is root** (a test run, an image without the entrypoint): through
  ``setpriv``.

Either way every browser process runs with no supplementary groups, no
capabilities (effective or bounding), ``no_new_privs`` set, and an environment
that holds only ``HOME``, ``PATH`` and the locale and font variables in
``_PASSED_ENVIRONMENT``: no secret and no cloud credential address. The browser
reads no local file itself: the render request policy serves the files a page may
load from the Playwright driver (``request_policy``).

Where neither is available (a host that runs the containers as another uid, which
is not in appuser's group, or an image without the launcher), the browser starts as
the process user, and that is logged once.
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

# Installed by the chat-proc image (Dockerfile_Chatproc), setuid root, mode 4750 root:appuser.
LAUNCHER_PATH = "/usr/local/libexec/kdcube-browser-launcher"

UNPRIVILEGED_UID = 65534
UNPRIVILEGED_GID = 65534

# Variables the browser keeps: locale, time zone and fonts. Nothing else of the
# starting process's environment reaches it.
_PASSED_ENVIRONMENT = ("LANG", "LC_ALL", "TZ", "FONTCONFIG_FILE", "FONTCONFIG_PATH")

_logged_unavailable = False


def launch_mode() -> str:
    """How the browser can be started unprivileged here: ``setpriv``, ``launcher`` or ``none``."""

    if os.name != "posix" or not hasattr(os, "geteuid"):
        return "none"
    if os.geteuid() == 0 and shutil.which("setpriv"):
        return "setpriv"
    if os.geteuid() != 0 and os.path.isfile(LAUNCHER_PATH) and os.access(LAUNCHER_PATH, os.X_OK):
        return "launcher"
    return "none"


def unavailable_reason() -> Optional[str]:
    """Why the browser cannot be started unprivileged here, or None when it can."""

    if launch_mode() != "none":
        return None
    if os.name != "posix" or not hasattr(os, "geteuid"):
        return "the host is not POSIX"
    if os.geteuid() == 0:
        return "setpriv is not installed"
    return f"the process is not root and cannot run {LAUNCHER_PATH}"


def _log_unavailable_once(reason: str) -> None:
    global _logged_unavailable
    if not _logged_unavailable:
        _logged_unavailable = True
        logger.warning("rendering browser runs as the process user: %s", reason)


def launcher_script(real_executable: str) -> str:
    """The wrapper Playwright starts when the service is not root: it runs the launcher on the browser."""

    return (
        "#!/bin/sh\n"
        "# Started by the KDCube SDK (kdcube_ai_app.infra.rendering.unprivileged_browser).\n"
        f"exec {shlex.quote(LAUNCHER_PATH)} {shlex.quote(real_executable)} \"$@\"\n"
    )


def wrapper_script(real_executable: str, home: Path, environment: dict[str, str]) -> str:
    """The shell wrapper that starts ``real_executable`` as the unprivileged user from a root process."""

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
        "--inh-caps=-all --bounding-set=-all --no-new-privs "
        f"env -i {env_args} {shlex.quote(real_executable)} \"$@\"\n"
    )


def unprivileged_executable(real_executable: str) -> Optional[str]:
    """A wrapper that starts ``real_executable`` unprivileged, or None where that is not possible."""

    mode = launch_mode()
    if mode == "none":
        _log_unavailable_once(unavailable_reason() or "no way to switch users")
        return None
    base = Path(tempfile.mkdtemp(prefix="kdcube-chromium-"))
    wrapper = base / "chromium"
    if mode == "launcher":
        wrapper.write_text(launcher_script(real_executable))
    else:
        base.chmod(0o711)  # the browser user may pass through to its home, and list nothing
        home = base / "home"
        home.mkdir(mode=0o700)
        os.chown(home, UNPRIVILEGED_UID, UNPRIVILEGED_GID)
        environment = {name: os.environ[name] for name in _PASSED_ENVIRONMENT if os.environ.get(name)}
        wrapper.write_text(wrapper_script(real_executable, home, environment))
    wrapper.chmod(0o700)
    return str(wrapper)
