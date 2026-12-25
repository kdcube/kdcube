"""KDCube serves every application, so its core names none.

What one application needs comes into the core as a general mechanism, and the application is named in its own
settings. This test reads the platform's code, settings templates and pages, comments included, for the name, the
operations and the scopes of an application.

``KNOWN`` lists what stood there when the test was written, as occurrences per file. It can only become shorter: a new
occurrence fails, and so does a number that is higher than what is left.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]  # .../kdcube-ai-app
PLACES = (ROOT, ROOT.parent.parent / "deployment", ROOT.parent.parent / "ui")  # the last two only in a repository

# The name in any spelling, the operations and counters built for that application, and its scopes and references
# (``work:<kind>:...``). A bare "board" is KDCube's own canvas board; ``/workspace/work:rw`` is a mounted folder.
PRODUCT_WORDS = re.compile(
    r"problem[ _.-]?board|project[ _.-]?board|board_launch|board[_.]pressure|(?<![\w/.-])work:[a-z]+:", re.I)

READ = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".html", ".css", ".yaml", ".yml", ".json", ".toml", ".cfg", ".conf",
        ".env", ".sh", ".sql", ".tpl", ".txt", ".example", ".sample", ".setup", ".proc", ".ingress", ".metrics",
        ".proxylogin", ".frontend"}
LEFT_OUT = {"tests", "docs", "node_modules", "dist", "build", "__pycache__", "venv"}

SOURCE = "src/kdcube-ai-app"
CHAT = f"{SOURCE}/kdcube_ai_app/apps/chat"
OAUTH = f"{CHAT}/sdk/integrations/connection_hub/delegated_credentials/oauth"
KNOWN: dict[str, int] = {
    f"{CHAT}/proc/web_app.py": 1,
    f"{CHAT}/sdk/runtime/data_bus/size_report.py": 1,
    f"{OAUTH}/card_labels.py": 1,
    f"{OAUTH}/http/device.py": 2,
    f"{OAUTH}/http/routes.py": 14,
    f"{SOURCE}/kdcube_ai_app/apps/metrics/export_metrics.py": 4,
    f"{SOURCE}/kdcube_ai_app/infra/gateway/asset_routes.py": 4,
    f"{SOURCE}/kdcube_ai_app/infra/metrics/pressure.py": 10,
    f"{SOURCE}/kdcube_ai_app/infra/metrics/system_monitoring.py": 3,
    f"{SOURCE}/kdcube_cli/src/kdcube_cli/aws_sm_secrets.py": 4,
    f"{SOURCE}/requirements-chat-ingress.txt": 1,
    f"{SOURCE}/requirements-metric-service.txt": 1,
}


def occurrences(source: str) -> list[tuple[int, str]]:
    """Every occurrence with its line."""
    return [(number, line.strip()) for number, line in enumerate(source.split("\n"), 1)
            for _ in PRODUCT_WORDS.finditer(line)]


def files() -> Iterator[Path]:
    for place in PLACES:
        for folder, inner, names in os.walk(place):
            inner[:] = sorted(name for name in inner if name not in LEFT_OUT and not name.startswith("."))
            for name in sorted(names):
                path = Path(folder, name)
                if (path.suffix in READ or name.startswith("Dockerfile")) and not (
                        name.startswith("test_") or ".test." in name or path.is_symlink()):
                    yield path


def found() -> dict[str, list[tuple[int, str]]]:
    result = {}
    for path in files():
        if places := occurrences(path.read_text(encoding="utf-8", errors="replace")):
            result[path.relative_to(ROOT.parent.parent).as_posix()] = places
    return result


def test_no_new_product_name_comes_into_the_core() -> None:
    now, too_many, too_few = found(), [], []
    for name in sorted(set(now) | set(KNOWN)):
        places, known = now.get(name, []), KNOWN.get(name, 0)
        if len(places) > known:
            too_many.append(f"{name}: {len(places)}, known {known}\n"
                            + "\n".join(f"  {line}: {text[:120]}" for line, text in places))
        elif len(places) < known:
            too_few.append(f"{name}: {len(places)}, known {known}")
    assert not too_many, (
        "The core names an application. Build the general mechanism, and name the application in its own settings:\n"
        + "\n".join(too_many))
    assert not too_few, "Fewer names than KNOWN says, good. Lower these numbers in KNOWN:\n" + "\n".join(too_few)


def test_the_places_are_read() -> None:
    kinds = {path.suffix for path in files()}
    assert {".py", ".ts", ".tsx", ".yaml"} <= kinds


@pytest.mark.parametrize("source, count", [
    ('CALLER = "problem-board@1-0"', 1),
    ("# Problem Board and Project Board", 2),
    ("async def approve_board_launch_device(): ...", 1),
    ('key = "board.pressure.busy_refusals"', 1),
    ('scope = "work:profile:worker"', 1),
    ("volumes: /srv/host:/workspace/work:rw", 0),
    ("the canvas board, a dashboard and board_id", 0),
    ("network:off, framework:python:3", 0),
])
def test_what_counts_as_a_product_name(source: str, count: int) -> None:
    assert len(occurrences(source)) == count
