# SPDX-License-Identifier: MIT

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
import json
import subprocess
from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.git import auth as git_auth
from kdcube_ai_app.infra.plugin import git_bundle


@pytest.fixture(autouse=True)
def _clear_git_bundle_fail_state():
    git_bundle._FAIL_STATE.clear()
    yield
    git_bundle._FAIL_STATE.clear()


def _settings_for_roots(*, host_bundles=None, host_managed=None, managed_root="/managed-bundles", always_pull=False):
    return SimpleNamespace(
        HOST_BUNDLES_PATH=host_bundles,
        HOST_MANAGED_BUNDLES_PATH=host_managed,
        PLATFORM=SimpleNamespace(
            APPLICATIONS=SimpleNamespace(
                BUNDLES_ROOT="/bundles",
                MANAGED_BUNDLES_ROOT=managed_root,
                GIT=SimpleNamespace(
                    BUNDLE_GIT_FAIL_BACKOFF_SECONDS=60,
                    BUNDLE_GIT_FAIL_MAX_BACKOFF_SECONDS=300,
                    BUNDLE_GIT_ALWAYS_PULL=always_pull,
                    BUNDLE_GIT_COMMAND_TIMEOUT_SECONDS=120,
                    BUNDLE_GIT_REDIS_LOCK=False,
                    BUNDLE_GIT_REDIS_LOCK_TTL_SECONDS=300,
                    BUNDLE_GIT_REDIS_LOCK_WAIT_SECONDS=60,
                ),
            )
        ),
    )


@pytest.mark.asyncio
async def test_git_redis_lock_renews_the_acquired_value_until_work_finishes(monkeypatch):
    from kdcube_ai_app.infra.redis import client as redis_client

    events = []

    async def close():
        events.append("close")

    client = SimpleNamespace(aclose=close)

    @asynccontextmanager
    async def acquired(**kwargs):
        assert kwargs["client"] is client
        assert kwargs["ttl_seconds"] == 9
        events.append("acquire")
        try:
            yield "encoded-owner-value"
        finally:
            events.append("release")

    @asynccontextmanager
    async def renewed(**kwargs):
        assert kwargs == dict(client=client, key="lease", value="encoded-owner-value", ttl_seconds=9)
        events.append("renew")
        try:
            yield
        finally:
            events.append("stop-renew")

    monkeypatch.setattr(redis_client, "create_async_redis_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(git_bundle, "get_settings", lambda: SimpleNamespace(REDIS_URL="redis://example.invalid"))
    monkeypatch.setattr(git_bundle, "_redis_lock_enabled", lambda: True)
    monkeypatch.setattr(git_bundle, "_redis_lock_ttl", lambda: 9)
    monkeypatch.setattr(git_bundle, "_redis_lock_wait", lambda: 2)
    monkeypatch.setattr(git_bundle, "_redis_lock_key", lambda *args: "lease")
    monkeypatch.setattr(git_bundle, "observed_redis_lock_async", acquired)
    monkeypatch.setattr(git_bundle, "renew_redis_lease", renewed)

    async with git_bundle._async_redis_bundle_lock(bundle_id="example", git_ref="main"):
        events.append("work")

    assert events == ["acquire", "renew", "work", "stop-renew", "release", "close"]


@pytest.mark.asyncio
async def test_ensure_git_bundle_holds_local_lock_during_git_operations(monkeypatch, tmp_path):
    state = {"redis_lock_held": False, "bundle_lock_held": False, "run_git_calls": 0}

    @asynccontextmanager
    async def _fake_redis_lock(*, bundle_id, git_ref):
        del bundle_id, git_ref
        state["redis_lock_held"] = True
        try:
            yield
        finally:
            state["redis_lock_held"] = False

    @asynccontextmanager
    async def _fake_bundle_lock(*, bundle_id, git_ref, bundles_root):
        del bundle_id, git_ref, bundles_root
        state["bundle_lock_held"] = True
        try:
            yield
        finally:
            state["bundle_lock_held"] = False

    async def _fake_build_git_env(*, git_url):
        return {}

    async def _fake_run_git(args, *, logger=None, env=None):
        del logger, env
        state["run_git_calls"] += 1
        assert state["redis_lock_held"] is True
        assert state["bundle_lock_held"] is True
        repo_root = git_bundle.pathlib.Path(args[-1])
        repo_root.mkdir(parents=True, exist_ok=True)
        (repo_root / ".git").mkdir(exist_ok=True)

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _fake_redis_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _fake_bundle_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _fake_build_git_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _fake_run_git)

    paths = await git_bundle.ensure_git_bundle(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        bundles_root=tmp_path,
    )

    assert state["run_git_calls"] == 1
    assert paths.repo_root.exists()


@pytest.mark.asyncio
async def test_git_bundle_cache_status_requires_success_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(git_bundle, "normalize_git_remote_url", lambda url: git_bundle.asyncio.sleep(0, result=url))
    repo_root = tmp_path / "repo__demo__main"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    status = await git_bundle.git_bundle_cache_status(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="main",
        bundles_root=tmp_path,
    )

    assert status.current is False
    assert status.reason == "missing_marker"


@pytest.mark.asyncio
async def test_git_bundle_cache_status_validates_marker_and_commit(monkeypatch, tmp_path):
    monkeypatch.setattr(git_bundle, "normalize_git_remote_url", lambda url: git_bundle.asyncio.sleep(0, result=url))
    repo_root = tmp_path / "repo__demo__main"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()

    git_bundle._write_cache_marker(
        repo_root=repo_root,
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        normalized_git_url="https://example.com/repo.git",
        git_ref="main",
        git_subdir=None,
        commit="abc123",
    )

    async def _capture(args, **kwargs):
        del args, kwargs
        return subprocess.CompletedProcess([], 0, stdout="abc123\n", stderr="")

    monkeypatch.setattr(git_bundle, "_run_git_capture_async", _capture)

    status = await git_bundle.git_bundle_cache_status(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="main",
        bundles_root=tmp_path,
    )

    assert status.current is True
    assert status.reason == "current"

    stale = await git_bundle.git_bundle_cache_status(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="other",
        bundles_root=tmp_path,
    )

    assert stale.current is False
    assert stale.reason == "repo_missing"


def test_resolve_managed_bundles_root_prefers_dedicated_managed_root(monkeypatch, tmp_path):
    host_git_root = tmp_path / "host-git"
    host_git_root.mkdir()
    fallback_root = tmp_path / "fallback"
    fallback_root.mkdir()

    monkeypatch.setattr(
        git_bundle,
        "get_settings",
        lambda: _settings_for_roots(host_managed=str(host_git_root), managed_root=str(fallback_root)),
    )

    assert git_bundle.resolve_managed_bundles_root() == host_git_root.resolve()


def test_resolve_managed_bundles_root_defaults_to_container_root(monkeypatch):
    container_root = "/managed-bundles"

    monkeypatch.setattr(
        git_bundle,
        "get_settings",
        lambda: _settings_for_roots(host_managed=None, managed_root=container_root),
    )

    assert git_bundle.resolve_managed_bundles_root() == git_bundle.pathlib.Path(container_root).resolve()


@pytest.mark.asyncio
async def test_build_git_env_uses_known_hosts_without_explicit_key(monkeypatch):
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH_KEY_PATH", raising=False)
    monkeypatch.setenv("GIT_SSH_KNOWN_HOSTS", "/run/secrets/git_known_hosts")
    monkeypatch.setenv("GIT_SSH_STRICT_HOST_KEY_CHECKING", "yes")
    monkeypatch.delenv("GIT_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("GIT_HTTP_USER", raising=False)
    monkeypatch.setattr(
        git_auth,
        "get_settings",
        lambda: SimpleNamespace(
            GIT_HTTP_TOKEN=None,
            GIT_HTTP_USER=None,
            PLATFORM=SimpleNamespace(
                APPLICATIONS=SimpleNamespace(
                    GIT=SimpleNamespace(
                        GIT_SSH_KEY_PATH=None,
                        GIT_SSH_KNOWN_HOSTS="/run/secrets/git_known_hosts",
                        GIT_SSH_STRICT_HOST_KEY_CHECKING="yes",
                    )
                )
            ),
        ),
    )

    env = await git_bundle._build_git_env()

    assert env["GIT_SSH_COMMAND"] == (
        "ssh -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/run/secrets/git_known_hosts"
    )


@pytest.mark.asyncio
async def test_build_git_env_still_includes_key_when_present(monkeypatch):
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setenv("GIT_SSH_KEY_PATH", "/run/secrets/git_ssh_key")
    monkeypatch.setenv("GIT_SSH_KNOWN_HOSTS", "/run/secrets/git_known_hosts")
    monkeypatch.setenv("GIT_SSH_STRICT_HOST_KEY_CHECKING", "yes")
    monkeypatch.delenv("GIT_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("GIT_HTTP_USER", raising=False)
    monkeypatch.setattr(
        git_auth,
        "get_settings",
        lambda: SimpleNamespace(
            GIT_HTTP_TOKEN=None,
            GIT_HTTP_USER=None,
            PLATFORM=SimpleNamespace(
                APPLICATIONS=SimpleNamespace(
                    GIT=SimpleNamespace(
                        GIT_SSH_KEY_PATH="/run/secrets/git_ssh_key",
                        GIT_SSH_KNOWN_HOSTS="/run/secrets/git_known_hosts",
                        GIT_SSH_STRICT_HOST_KEY_CHECKING="yes",
                    )
                )
            ),
        ),
    )

    env = await git_bundle._build_git_env()

    assert env["GIT_SSH_COMMAND"] == (
        "ssh -i /run/secrets/git_ssh_key -o IdentitiesOnly=yes "
        "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/run/secrets/git_known_hosts"
    )


def test_atomic_dir_name_is_unique_tmp_workspace(monkeypatch):
    monkeypatch.setattr(git_bundle.os, "getpid", lambda: 42)
    sequence = iter([1001, 1002])
    monkeypatch.setattr(git_bundle.time, "time_ns", lambda: next(sequence))

    first = git_bundle._atomic_dir_name("bundle-root")
    second = git_bundle._atomic_dir_name("bundle-root")

    assert first == ".bundle-root.tmp-42-1001"
    assert second == ".bundle-root.tmp-42-1002"
    assert first != second


@pytest.mark.asyncio
async def test_ensure_git_bundle_skips_pull_for_detached_ref(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    @asynccontextmanager
    async def _fake_redis_lock(*, bundle_id, git_ref):
        del bundle_id, git_ref
        yield

    @asynccontextmanager
    async def _fake_bundle_lock(*, bundle_id, git_ref, bundles_root):
        del bundle_id, git_ref, bundles_root
        yield

    async def _fake_build_git_env(*, git_url):
        return {}

    async def _fake_run_git(args, *, logger=None, env=None):
        del logger, env
        calls.append(list(args))

    async def _fake_run_git_capture(args, *, check=True, env=None):
        del check, env
        cmd = list(args)
        if cmd[-4:] == ["config", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://example.com/repo.git\n", stderr="")
        if cmd[-2:] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef\n", stderr="")
        raise AssertionError(f"Unexpected git capture call: {cmd}")

    async def _fake_current_branch_name(repo_root, *, env=None):
        del repo_root, env
        return None

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _fake_redis_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _fake_bundle_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _fake_build_git_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _fake_run_git)
    monkeypatch.setattr(git_bundle, "_run_git_capture_async", _fake_run_git_capture)
    monkeypatch.setattr(git_bundle, "_current_branch_name_async", _fake_current_branch_name)
    monkeypatch.setattr(git_bundle, "get_settings", lambda: _settings_for_roots(always_pull=True))

    paths = git_bundle.compute_git_bundle_paths(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="2026.4.02.115",
        bundles_root=tmp_path,
    )
    paths.repo_root.mkdir(parents=True, exist_ok=True)
    (paths.repo_root / ".git").mkdir(exist_ok=True)

    await git_bundle.ensure_git_bundle(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="2026.4.02.115",
        bundles_root=tmp_path,
    )

    assert any(cmd[-3:] == ["checkout", "--force", "2026.4.02.115"] for cmd in calls)
    assert not any("pull" in cmd for cmd in calls)
    assert not any("reset" in cmd for cmd in calls)


@pytest.mark.asyncio
async def test_ensure_git_bundle_pulls_for_attached_branch(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    @asynccontextmanager
    async def _fake_redis_lock(*, bundle_id, git_ref):
        del bundle_id, git_ref
        yield

    @asynccontextmanager
    async def _fake_bundle_lock(*, bundle_id, git_ref, bundles_root):
        del bundle_id, git_ref, bundles_root
        yield

    async def _fake_build_git_env(*, git_url):
        return {}

    async def _fake_run_git(args, *, logger=None, env=None):
        del logger, env
        calls.append(list(args))

    async def _fake_run_git_capture(args, *, check=True, env=None):
        del check, env
        cmd = list(args)
        if cmd[-4:] == ["config", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://example.com/repo.git\n", stderr="")
        if cmd[-2:] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cafebabe\n", stderr="")
        raise AssertionError(f"Unexpected git capture call: {cmd}")

    async def _fake_current_branch_name(repo_root, *, env=None):
        del repo_root, env
        return "release-2026.4.02.115"

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _fake_redis_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _fake_bundle_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _fake_build_git_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _fake_run_git)
    monkeypatch.setattr(git_bundle, "_run_git_capture_async", _fake_run_git_capture)
    monkeypatch.setattr(git_bundle, "_current_branch_name_async", _fake_current_branch_name)
    monkeypatch.setattr(git_bundle, "get_settings", lambda: _settings_for_roots(always_pull=True))

    paths = git_bundle.compute_git_bundle_paths(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="release-2026.4.02.115",
        bundles_root=tmp_path,
    )
    paths.repo_root.mkdir(parents=True, exist_ok=True)
    (paths.repo_root / ".git").mkdir(exist_ok=True)

    await git_bundle.ensure_git_bundle(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="release-2026.4.02.115",
        bundles_root=tmp_path,
    )

    assert any(cmd[-3:] == ["checkout", "--force", "release-2026.4.02.115"] for cmd in calls)
    assert any(cmd[-3:] == ["reset", "--hard", "origin/release-2026.4.02.115"] for cmd in calls)


@pytest.mark.asyncio
async def test_ensure_git_bundle_raises_when_branch_reset_fails(monkeypatch, tmp_path):
    @asynccontextmanager
    async def _fake_redis_lock(*, bundle_id, git_ref):
        del bundle_id, git_ref
        yield

    @asynccontextmanager
    async def _fake_bundle_lock(*, bundle_id, git_ref, bundles_root):
        del bundle_id, git_ref, bundles_root
        yield

    async def _fake_build_git_env(*, git_url):
        return {}

    async def _fake_run_git(args, *, logger=None, env=None):
        del logger, env
        cmd = list(args)
        if cmd[-3:] == ["reset", "--hard", "origin/release-2026.4.02.115"]:
            raise RuntimeError("reset failed")

    async def _fake_run_git_capture(args, *, check=True, env=None):
        del check, env
        cmd = list(args)
        if cmd[-4:] == ["config", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://example.com/repo.git\n", stderr="")
        if cmd[-2:] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cafebabe\n", stderr="")
        raise AssertionError(f"Unexpected git capture call: {cmd}")

    async def _fake_current_branch_name(repo_root, *, env=None):
        del repo_root, env
        return "release-2026.4.02.115"

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _fake_redis_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _fake_bundle_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _fake_build_git_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _fake_run_git)
    monkeypatch.setattr(git_bundle, "_run_git_capture_async", _fake_run_git_capture)
    monkeypatch.setattr(git_bundle, "_current_branch_name_async", _fake_current_branch_name)
    monkeypatch.setattr(git_bundle, "get_settings", lambda: _settings_for_roots(always_pull=True))

    paths = git_bundle.compute_git_bundle_paths(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="release-2026.4.02.115",
        bundles_root=tmp_path,
    )
    paths.repo_root.mkdir(parents=True, exist_ok=True)
    (paths.repo_root / ".git").mkdir(exist_ok=True)

    with pytest.raises(RuntimeError, match="reset failed"):
        await git_bundle.ensure_git_bundle(
            bundle_id="demo",
            git_url="https://example.com/repo.git",
            git_ref="release-2026.4.02.115",
            bundles_root=tmp_path,
        )


@pytest.mark.asyncio
async def test_ensure_git_bundle_raises_when_fetch_fails(monkeypatch, tmp_path):
    @asynccontextmanager
    async def _fake_redis_lock(*, bundle_id, git_ref):
        del bundle_id, git_ref
        yield

    @asynccontextmanager
    async def _fake_bundle_lock(*, bundle_id, git_ref, bundles_root):
        del bundle_id, git_ref, bundles_root
        yield

    async def _fake_build_git_env(*, git_url):
        return {}

    async def _fake_run_git(args, *, logger=None, env=None):
        del logger, env
        cmd = list(args)
        if cmd[-4:] == ["fetch", "--all", "--tags", "--prune"] or cmd[-5:] == ["fetch", "--all", "--tags", "--prune", "--force"]:
            raise RuntimeError("fetch failed")

    async def _fake_run_git_capture(args, *, check=True, env=None):
        del check, env
        cmd = list(args)
        if cmd[-4:] == ["config", "--get", "remote.origin.url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://example.com/repo.git\n", stderr="")
        raise AssertionError(f"Unexpected git capture call: {cmd}")

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _fake_redis_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _fake_bundle_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _fake_build_git_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _fake_run_git)
    monkeypatch.setattr(git_bundle, "_run_git_capture_async", _fake_run_git_capture)
    monkeypatch.setattr(git_bundle, "get_settings", lambda: _settings_for_roots(always_pull=True))

    paths = git_bundle.compute_git_bundle_paths(
        bundle_id="demo",
        git_url="https://example.com/repo.git",
        git_ref="release-2026.4.02.115",
        bundles_root=tmp_path,
    )
    paths.repo_root.mkdir(parents=True, exist_ok=True)
    (paths.repo_root / ".git").mkdir(exist_ok=True)

    with pytest.raises(RuntimeError, match="fetch failed"):
        await git_bundle.ensure_git_bundle(
            bundle_id="demo",
            git_url="https://example.com/repo.git",
            git_ref="release-2026.4.02.115",
            bundles_root=tmp_path,
        )


def test_redis_lock_key_uses_shared_scope_not_instance(monkeypatch):
    settings = _settings_for_roots()
    settings.TENANT = "demo"
    settings.PROJECT = "demo-march"
    settings.INSTANCE_ID = "proc-a"
    monkeypatch.setattr(git_bundle, "get_settings", lambda: settings)
    monkeypatch.setenv("INSTANCE_ID", "proc-b")

    key = git_bundle._redis_lock_key("bundle@1-0", "2026.5.13")

    assert key == "kdcube:bundles:git-lock:demo:demo-march:shared:bundle@1-0:2026.5.13"
    assert "proc-a" not in key
    assert "proc-b" not in key


def test_bundle_file_lock_writes_observable_metadata(monkeypatch, tmp_path):
    settings = _settings_for_roots()
    settings.INSTANCE_ID = "proc-test"
    monkeypatch.setattr(git_bundle, "get_settings", lambda: settings)

    with git_bundle._bundle_lock(bundle_id="demo", git_ref="v1", bundles_root=tmp_path):
        lock_files = list((tmp_path / ".bundle-locks").glob("*.lock"))
        assert len(lock_files) == 1
        metadata = json.loads(lock_files[0].read_text(encoding="utf-8"))
        assert metadata["resource_id"] == "git-bundle:demo:v1"
        assert metadata["operation"] == "git.bundle.materialize"
        assert metadata["instance_id"] == "proc-test"
        assert metadata["created_ts"] > 0

    lock_files = list((tmp_path / ".bundle-locks").glob("*.lock"))
    assert len(lock_files) == 1
    assert lock_files[0].read_text(encoding="utf-8") == ""


@pytest.mark.asyncio
async def test_ensure_git_bundle_logs_the_allow_listed_fields_when_it_reuses_a_current_cache(monkeypatch, tmp_path):
    """A cache hit writes no "cache marker written" line; a deployment's log must still name the app's ref and commit
    after a restart or a scale-out that reused the shared cache."""
    lines = []

    class _Logger:
        def log(self, message, level="INFO"):
            lines.append((level, message))

    @asynccontextmanager
    async def _no_lock(**kwargs):
        del kwargs
        yield

    async def _no_env(*, git_url):
        return {}

    async def _git_must_not_run(*args, **kwargs):
        raise AssertionError("a current cache must not run git")

    commit = "b88847b028da0e69a742f9009a7879bf96d9de0f"

    async def _current(**kwargs):
        paths = git_bundle.compute_git_bundle_paths(
            bundle_id=kwargs["bundle_id"], git_url=kwargs["git_url"], git_ref=kwargs["git_ref"],
            git_subdir=kwargs["git_subdir"], bundles_root=kwargs["bundles_root"], sparse=kwargs["sparse"])
        return git_bundle.GitBundleCacheStatus(True, "current", paths, marker={"commit": commit, "token": "x"})

    monkeypatch.setattr(git_bundle, "_async_redis_bundle_lock", _no_lock)
    monkeypatch.setattr(git_bundle, "_async_bundle_lock", _no_lock)
    monkeypatch.setattr(git_bundle, "_build_git_env", _no_env)
    monkeypatch.setattr(git_bundle, "_run_git_async", _git_must_not_run)
    monkeypatch.setattr(git_bundle, "git_bundle_cache_status", _current)
    paths = git_bundle.compute_git_bundle_paths(
        bundle_id="board@1-0", git_url="https://example.com/apps.git", git_ref="2026.12.04.0302",
        git_subdir="apps/board", bundles_root=tmp_path)
    (paths.repo_root / ".git").mkdir(parents=True)

    await git_bundle.ensure_git_bundle(
        bundle_id="board@1-0", git_url="https://example.com/apps.git", git_ref="2026.12.04.0302",
        git_subdir="apps/board", bundles_root=tmp_path, logger=_Logger())

    reused = [message for level, message in lines if "cache marker reused" in message]
    assert reused == [f"[git.bundle] cache marker reused bundle=board@1-0 ref=2026.12.04.0302 subdir=apps/board "
                      f"commit={commit} cache=reused"]
    assert "token" not in reused[0]
