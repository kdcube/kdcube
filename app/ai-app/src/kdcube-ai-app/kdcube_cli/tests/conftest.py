# SPDX-License-Identifier: MIT
"""Shared test isolation for the CLI tests."""
from __future__ import annotations

import pytest

from kdcube_cli import window_lock


@pytest.fixture(autouse=True)
def _isolated_window_lock_home(monkeypatch, tmp_path_factory):
    """Never touch a real host watch's lock: point the CLI at a folder that does not exist."""
    monkeypatch.setattr(window_lock, "WATCH_HOME", tmp_path_factory.mktemp("no-watch") / "devmain-watch")
