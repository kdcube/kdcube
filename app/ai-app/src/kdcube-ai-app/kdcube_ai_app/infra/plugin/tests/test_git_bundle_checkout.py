# SPDX-License-Identifier: MIT
"""Local Git regressions for narrow app checkout, with no network or services."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kdcube_ai_app.infra.plugin.git_bundle_checkout import (
    clone_checkout, configure_checkout, refresh_checkout, source_sparse,
)


class Log:
    def __init__(self):
        self.lines = []

    def log(self, message, level="INFO"):
        self.lines.append((level, message))


class GitRepositoryFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.git("config", "uploadpack.allowFilter", "true")
        (self.repo / "apps/wanted").mkdir(parents=True)
        (self.repo / "apps/other").mkdir()
        (self.repo / "apps/wanted/entry.py").write_text("value = 1\n")
        (self.repo / "apps/other/large.bin").write_bytes(b"other" * 1024)
        (self.repo / "README.md").write_text("repository root\n")
        self.commit("first")
        self.first = self.git("rev-parse", "HEAD")
        self.git("tag", "release-one")
        (self.repo / "apps/wanted/entry.py").write_text("value = 2\n")
        self.commit("second")
        self.dest = self.root / "clone"
        self.log = Log()
        self.commands = []

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.repo, stderr=subprocess.PIPE, text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)

    async def run_git(self, args, *, logger=None, env=None):
        self.commands.append(args)
        result = subprocess.run(args, capture_output=True, text=True,
                                env=env or {**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        result.check_returncode()
        return result


class CheckoutTests(GitRepositoryFixture):
    def clone(self, *, ref="main", sparse=True, subdir="apps/wanted", run=None):
        asyncio.run(clone_checkout(git_url=self.repo.as_uri(), dest=self.dest,
            git_subdir=subdir, git_ref=ref, depth=None, sparse=sparse,
            run=run or self.run_git, env=None, logger=self.log))

    def test_only_app_directory_is_materialized(self):
        self.clone()
        self.assertEqual((self.dest / "apps/wanted/entry.py").read_text(), "value = 2\n")
        self.assertFalse((self.dest / "apps/other").exists())
        self.assertFalse((self.dest / "README.md").exists())
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=self.dest), "1")
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=self.dest), "true")

    def test_tag_on_an_older_commit_is_selected_shallowly(self):
        self.clone(ref="release-one")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), self.first)
        self.assertEqual((self.dest / "apps/wanted/entry.py").read_text(), "value = 1\n")
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=self.dest), "1")

    def test_bare_commit_fetch(self):
        self.clone(ref=self.first)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), self.first)
        self.assertFalse((self.dest / "apps/other").exists())

    def test_explicit_opt_out_keeps_sibling_imports_available(self):
        self.clone(sparse=source_sparse("apps/wanted", False))
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())
        self.assertTrue((self.dest / "README.md").is_file())
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=self.dest), "2")

    def test_no_subdir_keeps_full_checkout_and_history(self):
        self.clone(subdir=None, sparse=source_sparse(None))
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=self.dest), "2")

    def test_filter_refusal_falls_back_to_complete_clone(self):
        self.git("config", "uploadpack.allowFilter", "false")
        self.clone()
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())
        self.assertTrue(any("unavailable" in line for _, line in self.log.lines))

    def test_failed_sparse_command_cleans_partial_clone(self):
        async def reject(args, **kwargs):
            if "sparse-checkout" in args:
                raise subprocess.CalledProcessError(1, args)
            return await self.run_git(args, **kwargs)
        self.clone(run=reject)
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())

    def test_bare_commit_refusal_falls_back_to_full_history(self):
        async def reject(args, **kwargs):
            if "fetch" in args and self.first in args:
                raise subprocess.CalledProcessError(1, args)
            return await self.run_git(args, **kwargs)
        self.clone(ref=self.first, run=reject)
        self.git("checkout", "--detach", self.first, cwd=self.dest)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), self.first)
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())

    def test_existing_full_cache_can_switch_to_sparse_then_opt_out(self):
        self.clone(sparse=False)
        asyncio.run(configure_checkout(repo=self.dest, subdir="apps/wanted", sparse=True,
            run=self.run_git, env=None, logger=self.log))
        self.assertFalse((self.dest / "apps/other").exists())
        asyncio.run(configure_checkout(repo=self.dest, subdir="apps/wanted", sparse=False,
            run=self.run_git, env=None, logger=self.log))
        self.assertTrue((self.dest / "apps/other/large.bin").is_file())

    def test_refresh_fetches_only_requested_ref(self):
        self.clone()
        (self.repo / "apps/wanted/entry.py").write_text("value = 3\n")
        self.commit("third")
        self.commands.clear()
        fetched = asyncio.run(refresh_checkout(repo=self.dest, git_ref="main", depth=1,
            run=self.run_git, env=None, logger=self.log))
        self.assertTrue(fetched)
        self.git("checkout", "--force", "--detach", "FETCH_HEAD", cwd=self.dest)
        self.assertEqual((self.dest / "apps/wanted/entry.py").read_text(), "value = 3\n")
        self.assertFalse((self.dest / "apps/other").exists())
        self.assertTrue(all("--all" not in args and "--tags" not in args for args in self.commands))

    def test_unknown_ref_fails(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.clone(ref="not-a-published-ref")

    def test_source_policy_does_not_read_environment(self):
        with patch.dict(os.environ, {"BUNDLE_GIT_SPARSE": "0"}):
            self.assertTrue(source_sparse("apps/wanted"))
        self.assertFalse(source_sparse("apps/wanted", False))
        self.assertFalse(source_sparse(None, True))
        with self.assertRaises(ValueError):
            source_sparse("apps/wanted", "false")


class MaterializerTests(GitRepositoryFixture):
    def setUp(self):
        super().setUp()
        from kdcube_ai_app.infra.plugin import git_bundle

        self.materializer = git_bundle

        @asynccontextmanager
        async def local_lock(**kwargs):
            yield

        async def git_env(*, git_url):
            return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

        async def normalize(url):
            return url

        settings = SimpleNamespace(PLATFORM=SimpleNamespace(
            APPLICATIONS=SimpleNamespace(GIT=SimpleNamespace(BUNDLE_GIT_ALWAYS_PULL=False))))
        for name, value in {
            "_async_redis_bundle_lock": local_lock,
            "_async_bundle_lock": local_lock,
            "_build_git_env": git_env,
            "normalize_git_remote_url": normalize,
            "get_settings": lambda: settings,
            "_FAIL_STATE": {},
        }.items():
            replacement = patch.object(git_bundle, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def materialize(self, *, sparse):
        return asyncio.run(self.materializer.ensure_git_bundle(
            bundle_id="example", git_url=self.repo.as_uri(), git_ref="main",
            git_subdir="apps/wanted", bundles_root=self.root / "cache",
            sparse=sparse, depth=None, logger=self.log,
        ))

    def test_sparse_branch_refresh_stays_attached_and_moves(self):
        paths = self.materialize(sparse=True)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=paths.repo_root), "main")
        (self.repo / "apps/wanted/entry.py").write_text("value = 3\n")
        self.commit("third")
        latest = self.git("rev-parse", "HEAD")

        (paths.repo_root / self.materializer._CACHE_MARKER_FILE).unlink()
        refreshed = self.materialize(sparse=True)

        self.assertEqual(refreshed.repo_root, paths.repo_root)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=refreshed.repo_root), latest)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=refreshed.repo_root), "main")
        self.assertEqual((refreshed.bundle_root / "entry.py").read_text(), "value = 3\n")
        self.assertFalse((refreshed.repo_root / "apps/other").exists())

    def test_full_subdir_materialization_keeps_history(self):
        paths = self.materialize(sparse=False)

        self.assertEqual(self.git("rev-parse", "--is-shallow-repository", cwd=paths.repo_root), "false")
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=paths.repo_root), "2")
        self.assertTrue((paths.repo_root / "apps/other/large.bin").is_file())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=paths.repo_root), self.git("rev-parse", "HEAD"))

    def _assert_policy_refresh(self, *, missing):
        for sparse in (True, False):
            with self.subTest(sparse=sparse):
                paths = self.materialize(sparse=sparse)
                git_inode = (paths.repo_root / ".git").stat().st_ino
                marker_path = paths.repo_root / self.materializer._CACHE_MARKER_FILE
                marker = json.loads(marker_path.read_text())
                if missing:
                    marker.pop("requested_sparse")
                else:
                    marker["requested_sparse"] = not sparse
                marker_path.write_text(json.dumps(marker))
                status_args = dict(
                    bundle_id="example", git_url=self.repo.as_uri(), git_ref="main",
                    git_subdir="apps/wanted", bundles_root=self.root / "cache", sparse=sparse,
                )
                status = asyncio.run(self.materializer.git_bundle_cache_status(**status_args))
                self.assertFalse(status.current)
                self.assertEqual(status.reason, "sparse_policy_mismatch")

                content = f"missing={missing}, sparse={sparse}\n"
                (self.repo / "apps/wanted/entry.py").write_text(content)
                self.commit("advance after policy mismatch")
                latest = self.git("rev-parse", "HEAD")
                commands = []
                original_run = self.materializer._run_git_async

                async def capture(args, **kwargs):
                    commands.append(args)
                    return await original_run(args, **kwargs)

                with patch.object(self.materializer, "_run_git_async", capture), patch.object(
                    self.materializer, "_clone_maybe_sparse",
                    side_effect=AssertionError("an existing Git directory must be reused"),
                ):
                    refreshed = self.materialize(sparse=sparse)
                self.assertEqual(refreshed.repo_root, paths.repo_root)
                self.assertEqual((refreshed.repo_root / ".git").stat().st_ino, git_inode)
                self.assertTrue(any("fetch" in command for command in commands))
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=refreshed.repo_root), latest)
                self.assertEqual((refreshed.bundle_root / "entry.py").read_text(), content)
                self.assertTrue(asyncio.run(self.materializer.git_bundle_cache_status(**status_args)).current)

    def test_different_marker_policy_revalidates_and_fetches_existing_repo(self):
        self._assert_policy_refresh(missing=False)

    def test_legacy_marker_without_policy_revalidates_and_fetches_existing_repo(self):
        self._assert_policy_refresh(missing=True)

    def _cache_dir(self, root, name, *, age=0):
        directory = root / name
        directory.mkdir(parents=True)
        timestamp = time.time() - age
        os.utime(directory, (timestamp, timestamp))
        return directory

    def test_full_cleanup_retention_never_counts_sparse_shapes(self):
        root = self.root / "cleanup"
        base = self.materializer.bundle_dir_for_git("example", "main", self.repo.as_uri())
        newest = self._cache_dir(root, base + "__20260102-000000")
        oldest = self._cache_dir(root, base + "__20260101-000000")
        sparse = self._cache_dir(root, base + "__sparse-0123456789ab")
        sparse_version = self._cache_dir(root, sparse.name + "__20270101-000000")

        removed = self.materializer.cleanup_old_git_bundles(
            bundle_id=base, bundles_root=root, keep=1, ttl_hours=0, logger=self.log,
        )

        self.assertEqual(removed, 1)
        self.assertTrue(newest.exists())
        self.assertFalse(oldest.exists())
        self.assertTrue(sparse.exists())
        self.assertTrue(sparse_version.exists())

    def test_full_cleanup_ttl_leaves_sparse_shapes_and_active_versions(self):
        root = self.root / "cleanup"
        base = self.materializer.bundle_dir_for_git("example", "main", self.repo.as_uri())
        stale = self._cache_dir(root, base + "__20260101-000000", age=7200)
        active = self._cache_dir(root, base + "__20260102-000000", age=7200)
        sparse = self._cache_dir(root, base + "__sparse-0123456789ab", age=7200)
        sparse_version = self._cache_dir(root, sparse.name + "__20260101-000000", age=7200)

        removed = self.materializer.cleanup_old_git_bundles(
            bundle_id=base, bundles_root=root, keep=0, ttl_hours=1,
            active_paths=[str(active / "apps/wanted")], logger=self.log,
        )

        self.assertEqual(removed, 1)
        self.assertFalse(stale.exists())
        self.assertTrue(active.exists())
        self.assertTrue(sparse.exists())
        self.assertTrue(sparse_version.exists())

    def test_source_cleanup_selects_repository_ref_and_descriptor_shape(self):
        for policy in (None, False, True):
            with self.subTest(sparse=policy):
                root = self.root / f"cleanup-{policy}"
                paths = self.materializer.compute_git_bundle_paths(
                    bundle_id="example", git_url=self.repo.as_uri(), git_ref="main",
                    git_subdir="apps/wanted", bundles_root=root,
                    sparse=source_sparse("apps/wanted", policy),
                )
                current = self._cache_dir(root, paths.repo_root.name)
                old = self._cache_dir(root, paths.repo_root.name + "__20260101-000000")
                other_shape = self.materializer.compute_git_bundle_paths(
                    bundle_id="example", git_url=self.repo.as_uri(), git_ref="main",
                    git_subdir="apps/wanted", bundles_root=root,
                    sparse=not source_sparse("apps/wanted", policy),
                )
                sibling = self._cache_dir(root, other_shape.repo_root.name + "__20260101-000000")
                other_ref = self._cache_dir(root, "source__example__release-one__20260101-000000")

                removed = asyncio.run(self.materializer.cleanup_git_bundle_versions_async(
                    bundle_id="example", git_url=self.repo.as_uri(), git_ref="main",
                    git_subdir="apps/wanted", sparse=policy, bundles_root=root,
                    keep=0, ttl_hours=0, logger=self.log,
                ))

                self.assertEqual(removed, 1)
                self.assertFalse(old.exists())
                self.assertTrue(current.exists())
                self.assertTrue(sibling.exists())
                self.assertTrue(other_ref.exists())

    def test_cleanup_resolves_symlinked_root_before_checking_active_paths(self):
        target = self.root / "actual-cache"
        target.mkdir()
        root = self.root / "linked-cache"
        root.symlink_to(target, target_is_directory=True)
        base = self.materializer.bundle_dir_for_git("example", "main", self.repo.as_uri())
        active = self._cache_dir(root, base + "__20260102-000000", age=7200)
        stale = self._cache_dir(root, base + "__20260101-000000", age=7200)

        removed = self.materializer.cleanup_old_git_bundles(
            bundle_id=base, bundles_root=root, keep=0, ttl_hours=1,
            active_paths=[str(active / "apps/wanted")], logger=self.log,
        )

        self.assertEqual(removed, 1)
        self.assertTrue(active.exists())
        self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
