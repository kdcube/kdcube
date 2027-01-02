# SPDX-License-Identifier: MIT

from __future__ import annotations

import os
import pathlib
import re
import stat
import subprocess
import tempfile
import uuid
from typing import Callable, Mapping
from urllib.parse import quote, urlsplit

from kdcube_ai_app.apps.chat.sdk.config import get_secret, get_settings
from kdcube_ai_app.infra.service_hub.inventory import AgentLogger


DEFAULT_GIT_HTTP_USER = "x-access-token"
DEFAULT_GIT_HOSTS = ("github.com",)
_WARNED_HTTP_SSH = False


# Git asks this script for the user and the password, each time with the address it is about to send them to, also after
# a redirect. It answers only the questions prepared in KDCUBE_GIT_QUESTIONS, compared as a whole: a host read out of
# the question could be forged through a user name in the address.
_ASKPASS_SCRIPT = """#!/bin/sh
question="$1"
while IFS= read -r known; do
  [ -n "$known" ] && [ "$known" = "$question" ] || continue
  case "$question" in
    Username*) printf '%s\\n' "${GIT_HTTP_USER:-x-access-token}" ;;
    *) printf '%s\\n' "${GIT_HTTP_TOKEN}" ;;
  esac
  exit 0
done <<QUESTIONS
${KDCUBE_GIT_QUESTIONS}
QUESTIONS
echo "The server's git key is not sent to this address. It goes only over https to: ${KDCUBE_GIT_HOSTS:-no host} (setting git_hosts)." >&2
exit 1
"""
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?")
_PLAIN_USER = re.compile(r"[A-Za-z0-9._-]+")
_SSH_PORT = 22
# This process' own folder for the script: under a name others could foresee, they could put a script of theirs there first.
_private_folder: pathlib.Path | None = None


class GitHostNotAllowed(ValueError):
    """The server's SSH key is not used for this host."""


def _clean(value: str | None) -> str | None:
    text = str(value or "").strip()
    return text or None


async def _configured_git_secret(key: str) -> str | None:
    if key == "git.http_token":
        return _clean(await get_secret("platform.services.git.http_token"))
    if key == "git.http_user":
        return _clean(await get_secret("platform.services.git.http_user"))
    return None


def allowed_git_hosts() -> tuple[str, ...]:
    """Hosts the server's git key may be sent to: ``git_hosts`` of the git settings, ``github.com`` when it is not set."""
    try:
        configured = get_settings().PLATFORM.APPLICATIONS.GIT.GIT_HOSTS
    except AttributeError:
        configured = None
    if configured is None:
        return DEFAULT_GIT_HOSTS
    hosts = (str(host or "").strip().lower() for host in configured)
    return tuple(dict.fromkeys(host for host in hosts if _HOST.fullmatch(host)))


def _ssh_host(git_url: str) -> str | None:
    """The host of an SSH address, with its port when that isn't the usual one; None for every other address, "" when it
    cannot be read."""
    raw = str(git_url or "").strip()
    if "://" in raw:
        if raw.split("://", 1)[0].lower() not in {"ssh", "git+ssh", "ssh+git"}:
            return None
        try:
            parts = urlsplit(raw)
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:
            return ""
        return f"{host}:{port}" if host and port not in (None, _SSH_PORT) else host
    head, colon, _path = raw.partition(":")
    if not colon or "/" in head:
        return None
    return head.rsplit("@", 1)[-1].lower()


def _https_host_and_user(git_url: str) -> tuple[str, str] | None:
    """Host (with its port, if named) and user of an https address; None for every other address."""
    raw = str(git_url or "").strip()
    if not raw.lower().startswith("https://"):
        return None
    try:
        user, _at, host = urlsplit(raw).netloc.rpartition("@")
    except ValueError:
        return "", ""
    return host.lower(), user.partition(":")[0]


def _is_ours(path: pathlib.Path, kind: Callable[[int], bool]) -> bool:
    """A real file or folder of this user that nobody else can change; a link is neither."""
    try:
        found = path.lstat()
    except OSError:
        return False
    return kind(found.st_mode) and found.st_uid == os.geteuid() and not found.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _write_askpass(path: pathlib.Path | None) -> pathlib.Path:
    """Put the script there, replaced as a whole, because another process may be running it, and say where it is.

    Without a path it goes into this process' own folder. Raises OSError when what stands there isn't surely ours.
    """
    global _private_folder
    if path is None:
        if _private_folder is None or not _is_ours(_private_folder, stat.S_ISDIR):
            _private_folder = pathlib.Path(tempfile.mkdtemp(prefix="kdcube-git-"))
        path = _private_folder / "askpass.sh"
    if not (_is_ours(path, stat.S_ISREG) and os.access(path, os.X_OK) and path.read_text(encoding="utf-8") == _ASKPASS_SCRIPT):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fresh = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700), "w", encoding="utf-8") as script:
            script.write(_ASKPASS_SCRIPT)
        fresh.replace(path)
    if not _is_ours(path.parent, stat.S_ISDIR):
        raise PermissionError(f"others can change the folder of {path.name}")
    return path


def _key_questions(hosts: tuple[str, ...], users: tuple[str, ...]) -> str:
    """Every question of git that the key may answer, one in a line."""
    lines = []
    for host in hosts:
        lines.append(f"Username for 'https://{host}': ")
        # Newer versions of git write the user percent-encoded.
        for user in dict.fromkeys(form for name in users for form in (name, quote(name, safe=""))):
            lines += [f"Username for 'https://{user}@{host}': ", f"Password for 'https://{user}@{host}': "]
    return "\n".join(line for line in lines if line.isprintable())


def ssh_url_to_https_url(git_url: str) -> str:
    raw = str(git_url or "").strip()
    if raw.startswith("git@") and ":" in raw:
        host_and_path = raw.split("git@", 1)[1]
        host, path = host_and_path.split(":", 1)
        return f"https://{host}/{path}"
    if raw.startswith("ssh://git@"):
        rest = raw.split("ssh://git@", 1)[1]
        if "/" not in rest:
            return raw
        host, path = rest.split("/", 1)
        if ":" in host:
            return raw
        return f"https://{host}/{path}"
    return raw


async def _resolved_http_credentials(
    *,
    git_http_token: str | None,
    git_http_user: str | None,
    base_env: Mapping[str, str],
) -> tuple[str | None, str]:
    token = (
        _clean(git_http_token)
        or _clean(await _configured_git_secret("git.http_token"))
        or _clean(base_env.get("GIT_HTTP_TOKEN"))
    )
    user = (
        _clean(git_http_user)
        or _clean(await _configured_git_secret("git.http_user"))
        or _clean(base_env.get("GIT_HTTP_USER"))
        or DEFAULT_GIT_HTTP_USER
    )
    return token, user


def _resolved_ssh_config(
    *,
    git_ssh_key_path: str | None,
    git_ssh_known_hosts: str | None,
    git_ssh_strict_host_key_checking: str | None,
    base_env: Mapping[str, str],
) -> tuple[str | None, str | None, str | None, str | None]:
    settings = get_settings()
    inherited_ssh_command = _clean(base_env.get("GIT_SSH_COMMAND"))
    key_path = (
        _clean(git_ssh_key_path)
        or _clean(getattr(settings, "GIT_SSH_KEY_PATH", None))
        or _clean(base_env.get("GIT_SSH_KEY_PATH"))
    )
    known_hosts = (
        _clean(git_ssh_known_hosts)
        or _clean(getattr(settings, "GIT_SSH_KNOWN_HOSTS", None))
        or _clean(base_env.get("GIT_SSH_KNOWN_HOSTS"))
    )
    strict = (
        _clean(git_ssh_strict_host_key_checking)
        or _clean(getattr(settings, "GIT_SSH_STRICT_HOST_KEY_CHECKING", None))
        or _clean(base_env.get("GIT_SSH_STRICT_HOST_KEY_CHECKING"))
    )
    return inherited_ssh_command, key_path, known_hosts, strict


def _build_git_env_from_values(
    *,
    token: str | None,
    user: str,
    git_ssh_key_path: str | None,
    git_ssh_known_hosts: str | None,
    git_ssh_strict_host_key_checking: str | None,
    askpass_script_path: pathlib.Path | None,
    base_env: Mapping[str, str],
    logger: AgentLogger | None,
    git_url: str | None = None,
) -> dict[str, str]:
    env = dict(base_env)
    hosts = allowed_git_hosts()
    inherited_ssh_command, key_path, known_hosts, strict = _resolved_ssh_config(
        git_ssh_key_path=git_ssh_key_path,
        git_ssh_known_hosts=git_ssh_known_hosts,
        git_ssh_strict_host_key_checking=git_ssh_strict_host_key_checking,
        base_env=env,
    )

    # By the address alone: an SSH key never leaves this machine, so there is nothing to take from it as from a token.
    ssh_host = _ssh_host(git_url) if git_url is not None else None
    if ssh_host is not None and (inherited_ssh_command or key_path) and ssh_host not in hosts:
        raise GitHostNotAllowed(
            f"The server's git key is not used for {ssh_host or 'this address'}. It is used only for: "
            f"{', '.join(hosts) or 'no host'} (setting git_hosts)."
        )

    if token:
        global _WARNED_HTTP_SSH
        if not _WARNED_HTTP_SSH and (inherited_ssh_command or key_path or known_hosts or strict):
            (logger or AgentLogger("git.auth")).log(
                "Both HTTPS token auth and SSH git settings are configured. HTTPS token auth will be used.",
                level="WARNING",
            )
            _WARNED_HTTP_SSH = True
        users = [user]
        for name in ("GIT_HTTP_TOKEN", "GIT_HTTP_USER", "GIT_ASKPASS"):
            env.pop(name, None)
        if git_url is not None:
            address = _https_host_and_user(git_url)
            if address is None or address[0] not in hosts:
                if "://" in git_url and not git_url.strip().lower().startswith("file:"):
                    (logger or AgentLogger("git.auth")).log(
                        "The server's git key is not used for this repository: it goes only over https to "
                        f"{', '.join(hosts) or 'no host'} (setting git_hosts). Git continues without it.",
                        level="WARNING",
                    )
                hosts_for_key: tuple[str, ...] = ()
            else:
                hosts_for_key = (address[0],)
                if _PLAIN_USER.fullmatch(address[1]):
                    users.append(address[1])
        else:
            hosts_for_key = hosts
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            askpass_path = _write_askpass(askpass_script_path)
        except OSError as exc:
            # Whatever stands there is not this script, so git gets no key at all.
            (logger or AgentLogger("git.auth")).log(
                f"The script that hands git its key can't be written safely ({type(exc).__name__}). Git continues without it.",
                level="ERROR",
            )
            return env
        if hosts_for_key:
            env["GIT_HTTP_TOKEN"] = token
            env["GIT_HTTP_USER"] = user
        env["KDCUBE_GIT_QUESTIONS"] = _key_questions(hosts_for_key, tuple(users))
        env["KDCUBE_GIT_HOSTS"] = ", ".join(hosts)
        env["GIT_ASKPASS_REQUIRE"] = "force"
        env["GIT_ASKPASS"] = str(askpass_path)
        return env

    if inherited_ssh_command:
        env["GIT_SSH_COMMAND"] = inherited_ssh_command
        return env

    if not key_path and not known_hosts and not strict:
        return env

    cmd = ["ssh"]
    if key_path:
        cmd += ["-i", key_path, "-o", "IdentitiesOnly=yes"]
    if strict:
        cmd += ["-o", f"StrictHostKeyChecking={strict}"]
    if known_hosts:
        cmd += ["-o", f"UserKnownHostsFile={known_hosts}"]
    env["GIT_SSH_COMMAND"] = " ".join(cmd)
    return env


async def build_git_env(
    *,
    git_http_token: str | None = None,
    git_http_user: str | None = None,
    git_ssh_key_path: str | None = None,
    git_ssh_known_hosts: str | None = None,
    git_ssh_strict_host_key_checking: str | None = None,
    askpass_script_path: pathlib.Path | None = None,
    base_env: Mapping[str, str] | None = None,
    logger: AgentLogger | None = None,
    git_url: str | None = None,
) -> dict[str, str]:
    """
    Build a git subprocess environment from descriptor-backed settings, with
    compatibility fallback to inherited process env when necessary.

    The token goes only to the hosts of ``allowed_git_hosts``, over https, also after a redirect. Name ``git_url``, the
    address git will use: for another host the environment then holds no token at all. An SSH key or command is refused
    with ``GitHostNotAllowed`` when that address names another host or port; where an SSH configuration leads is not checked.
    """
    env = dict(base_env if base_env is not None else os.environ)
    token, user = await _resolved_http_credentials(
        git_http_token=git_http_token,
        git_http_user=git_http_user,
        base_env=env,
    )
    return _build_git_env_from_values(
        token=token,
        user=user,
        git_ssh_key_path=git_ssh_key_path,
        git_ssh_known_hosts=git_ssh_known_hosts,
        git_ssh_strict_host_key_checking=git_ssh_strict_host_key_checking,
        base_env=env,
        askpass_script_path=askpass_script_path,
        logger=logger,
        git_url=git_url,
    )


async def normalize_git_remote_url(
    git_url: str,
    *,
    git_http_token: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> str:
    env = dict(base_env if base_env is not None else os.environ)
    token, _user = await _resolved_http_credentials(
        git_http_token=git_http_token,
        git_http_user=None,
        base_env=env,
    )
    if not token:
        return str(git_url or "").strip()
    return ssh_url_to_https_url(str(git_url or "").strip())


def _git_repo_cmd(repo_root: pathlib.Path, args: list[str]) -> list[str]:
    repo = str(pathlib.Path(repo_root).resolve())
    return ["git", "-c", f"safe.directory={repo}", "-C", repo, *args]


def ensure_git_commit_identity(
    *,
    repo_root: pathlib.Path,
    name: str,
    email: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """
    Ensure repo-local git commit identity without mutating process-global git config.
    """
    repo_root = pathlib.Path(repo_root).resolve()
    git_env = dict(env if env is not None else os.environ)

    def _git_config_get(key: str) -> str:
        proc = subprocess.run(
            _git_repo_cmd(repo_root, ["config", "--get", key]),
            capture_output=True,
            text=True,
            env=git_env,
        )
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    current_name = _git_config_get("user.name")
    if current_name != name:
        subprocess.run(
            _git_repo_cmd(repo_root, ["config", "user.name", name]),
            check=True,
            capture_output=True,
            env=git_env,
        )

    current_email = _git_config_get("user.email")
    if current_email != email:
        subprocess.run(
            _git_repo_cmd(repo_root, ["config", "user.email", email]),
            check=True,
            capture_output=True,
            env=git_env,
        )
