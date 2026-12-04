# SPDX-License-Identifier: MIT
"""Git checkout policy and materialization, independent of process settings."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
import shutil


def source_sparse(subdir: str | None, sparse: bool | None = None) -> bool:
    """A directory source selects sparse checkout unless it explicitly opts out."""
    if sparse is not None and not isinstance(sparse, bool):
        raise ValueError("bundle sparse must be a boolean")
    if subdir and (PurePosixPath(str(subdir).strip()).is_absolute() or ".." in PurePosixPath(str(subdir).strip()).parts):
        raise ValueError("bundle subdir must be a relative directory")
    clean = str(subdir or "").strip().strip("/")
    return bool(clean) and clean != "." and sparse is not False


def _pattern(subdir: str) -> str:
    path = PurePosixPath(str(subdir).strip())
    if path.is_absolute() or ".." in path.parts or any(c in str(path) for c in "\r\n"):
        raise ValueError("bundle subdir must be a relative directory")
    # Non-cone mode selects the app itself, including paths with gitignore
    # metacharacters, without materializing parent-level sibling files.
    value = str(path).replace("\\", "\\\\")
    for char in "*?[]":
        value = value.replace(char, "\\" + char)
    return "/" + value.strip("/") + "/"


def _filter_refused(result) -> bool:
    text = str(getattr(result, "stderr", "") or "").lower()
    return any(s in text for s in (
        "filtering not recognized", "filtering is not recognized",
        "does not support filter", "filtering not supported",
        "--filter is ignored in local clones",
    ))


async def configure_checkout(*, repo: Path, subdir: str | None, sparse: bool,
                             run, env, logger) -> None:
    if sparse and subdir:
        await run(["git", "-C", str(repo), "sparse-checkout", "set", "--no-cone", "--", _pattern(subdir)],
                  logger=logger, env=env)
    else:
        # These plumbing commands also work on Git versions predating the
        # sparse-checkout command, so the complete-checkout fallback can refresh.
        await run(["git", "-C", str(repo), "config", "core.sparseCheckout", "false"], logger=logger, env=env)
        await run(["git", "-C", str(repo), "checkout", "--ignore-skip-worktree-bits", "--force", "--", "."], logger=logger, env=env)


async def clone_checkout(*, git_url: str, dest: Path, git_subdir: str | None,
                         git_ref: str | None, depth: int | None, sparse: bool,
                         run, env, logger) -> None:
    """Fetch one named ref shallowly; retain a full-clone compatibility lane.

    A bare commit is fetched directly when the server permits it. Servers
    refusing that request, partial clones or sparse checkout use the ordinary
    full checkout. The caller still verifies the requested commit and subdir.
    """
    sparse = bool(sparse and git_subdir)
    bare_commit = bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", git_ref or ""))
    wanted_depth = depth if depth is not None else (1 if sparse and git_subdir and git_ref else None)
    base = ["git", "clone"]
    if wanted_depth and not bare_commit:
        base += ["--depth", str(wanted_depth)]
        if git_ref:
            base += ["--branch", git_ref, "--single-branch"]

    async def attempt(use_sparse: bool):
        if bare_commit and wanted_depth:
            await run(["git", "init", str(dest)], logger=logger, env=env)
            await run(["git", "-C", str(dest), "remote", "add", "origin", git_url], logger=logger, env=env)
            if use_sparse:
                for key, value in [("remote.origin.promisor", "true"), ("remote.origin.partialclonefilter", "blob:none")]:
                    await run(["git", "-C", str(dest), "config", key, value], logger=logger, env=env)
            command = ["git", "-C", str(dest), "fetch", "--depth", str(wanted_depth), "--no-tags"]
            if use_sparse:
                command += ["--filter=blob:none"]
            result = await run(command + ["origin", git_ref], logger=logger, env=env)
        else:
            options = ["--filter=blob:none", "--no-checkout"] if use_sparse else []
            result = await run(base + options + [git_url, str(dest)], logger=logger, env=env)
        if use_sparse:
            if _filter_refused(result):
                raise RuntimeError("remote filtering unavailable")
            await configure_checkout(repo=dest, subdir=git_subdir, sparse=True, run=run, env=env, logger=logger)
            await run(["git", "-C", str(dest), "checkout", "--force", "--detach", "FETCH_HEAD" if bare_commit else "HEAD"],
                      logger=logger, env=env)
        elif bare_commit and wanted_depth:
            await run(["git", "-C", str(dest), "checkout", "--force", "--detach", "FETCH_HEAD"], logger=logger, env=env)

    try:
        await attempt(sparse)
        if sparse:
            logger.log(f"[git.bundle] sparse clone: {git_url} -> {dest} (subdir={git_subdir})", level="INFO")
        return
    except Exception:
        # A failed attempt is private to the materializer's existing file and
        # Redis lock. Do not leave a half-clone for the next process to trust.
        shutil.rmtree(dest, ignore_errors=True)
        logger.log("[git.bundle] sparse/shallow clone unavailable; cloning in full", level="WARNING")
    # In particular, --branch cannot address a bare commit. The full fallback
    # leaves checkout of that commit to ensure_git_bundle.
    fallback = ["git", "clone"]
    if depth and not bare_commit:
        fallback += ["--depth", str(depth)]
        if git_ref:
            fallback += ["--branch", git_ref, "--single-branch"]
    await run(fallback + [git_url, str(dest)], logger=logger, env=env)
    if git_ref:
        await run(["git", "-C", str(dest), "checkout", "--force", git_ref], logger=logger, env=env)


async def refresh_checkout(*, repo: Path, git_ref: str | None, depth: int | None,
                           run, env, logger) -> bool:
    """Return whether FETCH_HEAD names the requested ref after a narrow fetch."""
    if depth and git_ref:
        try:
            await run(["git", "-C", str(repo), "fetch", "--depth", str(depth), "--no-tags", "--force", "origin", git_ref],
                      logger=logger, env=env)
            return True
        except Exception:
            # A server may refuse an unadvertised commit. Widen only this
            # compatibility case; normal tag/branch refreshes stay depth-one.
            logger.log("[git.bundle] shallow ref fetch unavailable; fetching full refs", level="WARNING")
    await run(["git", "-C", str(repo), "fetch", "--all", "--tags", "--prune", "--force"], logger=logger, env=env)
    return False
