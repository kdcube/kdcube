# SPDX-License-Identifier: MIT
"""Local Git regressions for narrow app checkout, with no network or services."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import subprocess
import tempfile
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

        async def git_env():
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


if __name__ == "__main__":
    unittest.main()
