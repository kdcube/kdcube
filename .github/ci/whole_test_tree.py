#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run every backend test file in a process of its own, and say what fails, alone or beside another commit.

  whole_test_tree.py run <out.json> [<share> <shares>]     in the folder the test files are named from;
                                                           TEST_ROOTS names other folders than kdcube_ai_app
  whole_test_tree.py report <new folder> [<old folder>]    the results of all shares of each commit; ends with 1 when
                                                           something fails, or, beside an old commit, fails only now

The files are started as docs/procedures/platform-source-testing-README.md says: collected with
``--import-mode=importlib``, and with the reference app for the shared app tests (BUNDLE_UNDER_TEST, set by the
workflow). No service is started: tests that need PostgreSQL, Redis or Docker have to skip. A file that fails is run
once more, alone, and the second result counts.
"""
import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zlib

FILE_TIMEOUT_SECONDS = 300


def run_file(path):
    with tempfile.TemporaryDirectory() as folder:
        report = pathlib.Path(folder) / "report.xml"
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
                   "--import-mode=importlib",
                   f"--junitxml={report}", path]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=FILE_TIMEOUT_SECONDS,
                                  env={**os.environ, "PYTHONPATH": os.pathsep.join(
                                      p for p in (os.getcwd(), os.environ.get("PYTHONPATH")) if p)})
        except subprocess.TimeoutExpired:
            return {path: "timeout"}, ""
        tests = {}
        if report.is_file():
            for case in ET.parse(report).getroot().iter("testcase"):
                kinds = {child.tag for child in case}
                outcome = next((k for k in ("error", "failure", "skipped") if k in kinds), "passed")
                tests[f"{path}::{case.get('classname', '')}.{case.get('name')}"] = outcome
        if done.returncode not in (0, 5) and not any(v in ("error", "failure") for v in tests.values()):
            tests[path] = f"exit {done.returncode}"
        return tests, done.stdout[-6000:]


def bad(tests):
    return any(v not in ("passed", "skipped") for v in tests.values())


def run(out, share=0, shares=1):
    roots = os.environ.get("TEST_ROOTS", "kdcube_ai_app").split()
    files = sorted(str(p) for root in roots for p in pathlib.Path(root).rglob("*.py")
                   if p.name.startswith("test_") or p.name.endswith("_test.py"))
    files = [f for f in files if zlib.crc32(f.encode()) % shares == share]
    results = {}
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        for path, (tests, _) in zip(files, pool.map(run_file, files)):
            results[path] = tests
    for path in [p for p, tests in results.items() if bad(tests)]:
        results[path], output = run_file(path)
        if bad(results[path]):
            print(f"::group::{path}\n{output}\n::endgroup::", flush=True)
    pathlib.Path(out).write_text(json.dumps(results))
    print(f"{len(files)} files:", counts(flat([results])))


def flat(parts):
    return {name: outcome for part in parts for tests in part.values() for name, outcome in tests.items()}


def counts(tests):
    found = {}
    for outcome in tests.values():
        found[outcome] = found.get(outcome, 0) + 1
    return ", ".join(f"{found[k]} {k}" for k in sorted(found))


def load(folder):
    tests = flat([json.loads(p.read_text()) for p in sorted(pathlib.Path(folder).rglob("*.json"))])
    if not tests:
        raise SystemExit(f"no results in {folder}")
    return tests


def report(new, old=None):
    fine = ("passed", "skipped")
    new = load(new)
    print("tests:", counts(new))
    failing = sorted(n for n, v in new.items() if v not in fine)
    if old is None:
        print(f"\nfailing: {len(failing)}")
        for name in failing:
            print(f"  {new[name]:8} {name}")
        return 1 if failing else 0
    old = load(old)
    print("at the old commit:", counts(old))
    worse = [n for n in failing if old.get(n, "passed") in fine]
    better = sorted(n for n, v in old.items() if v not in fine and new.get(n) in fine)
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
