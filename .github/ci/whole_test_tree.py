#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run every backend test file in a process of its own, and say what fails, alone or beside another commit.

  whole_test_tree.py run <out.json> [<share> <shares>]     in the folder the test files are named from;
                                                           TEST_ROOTS names other folders than kdcube_ai_app
  whole_test_tree.py report <new folder> [<old folder>]    the results of all shares of each commit; ends with 1 when
                                                           something fails, or, beside an old commit, fails only now

The files are started as docs/procedures/platform-source-testing-README.md says: collected with
``--import-mode=importlib`` (TEST_IMPORT_MODE names another), and with the reference app for the shared app tests
(BUNDLE_UNDER_TEST, set by the workflow). A file that fails is run once more, alone, and the second result counts.

With TEST_SERVICES=1, on a machine with Docker, the tests that need PostgreSQL or Redis get them: every file a database
of its own, and a Redis that is emptied before it and that no other file uses at that time, since many of these tests
empty the Redis they are given. Without it they have to skip. TEST_POSTGRES_NAMES and TEST_REDIS_NAMES name further
settings under which tests of another repository look for the two. The report counts the skipped tests by their reason.
"""
import atexit
import concurrent.futures
import itertools
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib

FILE_TIMEOUT_SECONDS = 300
POSTGRES_IMAGE = "pgvector/pgvector:pg16"
REDIS_IMAGE = "redis:7-alpine"


def docker(*arguments, check=True):
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=check)


class Services:
    """One PostgreSQL, and one Redis for each file that runs at the same time."""

    def __init__(self, lanes):
        self.numbers = itertools.count(1)
        self.postgres = self.start(
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "--shm-size", "2g", "-p", "127.0.0.1::5432", POSTGRES_IMAGE,
            "-c", "max_connections=600", "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off")
        # Over TCP: the image's first server, which only prepares the database, answers on its socket alone.
        self.wait(self.postgres, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
        self.sql("CREATE EXTENSION IF NOT EXISTS vector", database="template1")
        self.postgres_port = self.port(self.postgres, 5432)
        self.lanes = queue.Queue()
        for _ in range(lanes):
            redis = self.start("-p", "127.0.0.1::6379", REDIS_IMAGE, "redis-server", "--databases", "32", "--save", "")
            self.wait(redis, "redis-cli", "ping")
            self.lanes.put((redis, self.port(redis, 6379)))

    @staticmethod
    def start(*arguments):
        container = docker("run", "--rm", "--detach", *arguments).stdout.strip()
        atexit.register(docker, "rm", "--force", "--volumes", container, check=False)
        return container

    @staticmethod
    def port(container, inside):
        return docker("port", container, f"{inside}/tcp").stdout.split()[0].rsplit(":", 1)[1]

    @staticmethod
    def wait(container, *command):
        for _ in range(60):
            if docker("exec", container, *command, check=False).returncode == 0:
                return
            time.sleep(1)
        raise SystemExit(f"{command[0]}: no answer after a minute")

    def sql(self, statement, database="postgres"):
        docker("exec", self.postgres, "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", database,
               "-v", "ON_ERROR_STOP=1", "-c", statement)

    def run(self, path):
        redis, port = lane = self.lanes.get()
        database = f"file_{next(self.numbers)}"
        try:
            docker("exec", redis, "redis-cli", "flushall")
            self.sql(f"CREATE DATABASE {database}")
            url = f"redis://127.0.0.1:{port}/0"
            dsn = f"postgresql://postgres:tests@127.0.0.1:{self.postgres_port}/{database}"
            return run_file(path, {
                "W812_LEASE_TEST_REDIS_PORT": port, "CONNECTION_HUB_TEST_DISPOSABLE_REDIS": "1",
                **dict.fromkeys(["REDIS_URL", "KDCUBE_TEST_REDIS_URL", "DATA_BUS_TEST_REDIS_URL",
                                 *os.environ.get("TEST_REDIS_NAMES", "").split()], url),
                **dict.fromkeys(["KDCUBE_TEST_POSTGRES_DSN", *os.environ.get("TEST_POSTGRES_NAMES", "").split()], dsn)})
        finally:
            self.lanes.put(lane)  # first, or a PostgreSQL that is gone would leave the other files waiting for a Redis
            self.sql(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")


def run_file(path, services=None):
    with tempfile.TemporaryDirectory() as folder:
        report = pathlib.Path(folder) / "report.xml"
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                   f"--import-mode={os.environ.get('TEST_IMPORT_MODE', 'importlib')}",
                   f"--junitxml={report}", path]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=FILE_TIMEOUT_SECONDS,
                                  env={**os.environ, **(services or {}), "PYTHONPATH": os.pathsep.join(
                                      p for p in (os.getcwd(), os.environ.get("PYTHONPATH")) if p)})
        except subprocess.TimeoutExpired:
            return {path: "timeout"}, ""
        tests = {}
        if report.is_file():
            for case in ET.parse(report).getroot().iter("testcase"):
                kinds = {child.tag: child for child in case}
                outcome = next((k for k in ("error", "failure", "skipped") if k in kinds), "passed")
                if outcome == "skipped":
                    outcome = f"skipped: {kinds['skipped'].get('message') or 'no reason'}"
                tests[f"{path}::{case.get('classname', '')}.{case.get('name')}"] = outcome
        if done.returncode not in (0, 5) and not any(v in ("error", "failure") for v in tests.values()):
            tests[path] = f"exit {done.returncode}"
        return tests, done.stdout[-6000:]


def fine(outcome):
    return outcome == "passed" or outcome.startswith("skipped")


def bad(tests):
    return not all(map(fine, tests.values()))


def run(out, share=0, shares=1):
    roots = os.environ.get("TEST_ROOTS", "kdcube_ai_app").split()
    files = sorted(str(p) for root in roots for p in pathlib.Path(root).rglob("*.py")
                   if p.name.startswith("test_") or p.name.endswith("_test.py"))
    files = [f for f in files if zlib.crc32(f.encode()) % shares == share]
    results = {}
    lanes = min(os.cpu_count() or 2, len(files) or 1)
    start = Services(lanes).run if os.environ.get("TEST_SERVICES") == "1" else run_file
    with concurrent.futures.ThreadPoolExecutor(lanes) as pool:
        for path, (tests, _) in zip(files, pool.map(start, files)):
            results[path] = tests
    for path in [p for p, tests in results.items() if bad(tests)]:
        results[path], output = start(path)
        if bad(results[path]):
            print(f"::group::{path}\n{output}\n::endgroup::", flush=True)
    pathlib.Path(out).write_text(json.dumps(results))
    print(f"{len(files)} files:", counts(flat([results])))


def flat(parts):
    return {name: outcome for part in parts for tests in part.values() for name, outcome in tests.items()}


def counts(tests):
    found = {}
    for outcome in tests.values():
        kind = outcome.split(":")[0]
        found[kind] = found.get(kind, 0) + 1
    return ", ".join(f"{found[k]} {k}" for k in sorted(found))


def skipped(tests):
    """The skipped tests by reason, most first. Addresses and numbers in a reason are left out, so that alike ones meet."""
    reasons = {}
    for outcome in tests.values():
        if outcome.startswith("skipped"):
            reason = re.sub(r"\d+", "N", outcome.partition(": ")[2])[:150]
            reasons[reason] = reasons.get(reason, 0) + 1
    for reason, number in sorted(reasons.items(), key=lambda item: (-item[1], item[0])):
        print(f"  {number:5} {reason}")


def load(folder):
    tests = flat([json.loads(p.read_text()) for p in sorted(pathlib.Path(folder).rglob("*.json"))])
    if not tests:
        raise SystemExit(f"no results in {folder}")
    return tests


def report(new, old=None):
    new = load(new)
    print("tests:", counts(new))
    print("\nskipped, by reason:")
    skipped(new)
    failing = sorted(n for n, v in new.items() if not fine(v))
    if old is None:
        print(f"\nfailing: {len(failing)}")
        for name in failing:
            print(f"  {new[name]:8} {name}")
        return 1 if failing else 0
    old = load(old)
    print("at the old commit:", counts(old))
    worse = [n for n in failing if fine(old.get(n, "passed"))]
    better = sorted(n for n, v in old.items() if not fine(v) and fine(new.get(n, "gone")))
    print(f"\nfail only at the new commit: {len(worse)}")
    for name in worse:
        print(f"  {new[name]:8} (old: {old.get(name, 'not there')}) {name}")
    print(f"\nfail only at the old commit: {len(better)}")
    for name in better:
        print("  " + name)
    print(f"\nfail at both: {len(failing) - len(worse)}")
    gone = [n for n in old if n not in new]
    print(f"only at the old commit: {len(gone)} tests; only at the new one: {len([n for n in new if n not in old])}")
    return 1 if worse else 0


if __name__ == "__main__":
    if sys.argv[1] == "run":
        run(sys.argv[2], *map(int, sys.argv[3:5]))
    else:
        raise SystemExit(report(*sys.argv[2:4]))
