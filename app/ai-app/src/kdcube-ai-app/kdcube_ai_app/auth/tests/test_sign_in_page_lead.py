# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The lead line under the sign-in page's heading.

The sign-in view has none: its email and password fields already say what to
use. Its empty lead is hidden, so the view leaves no gap; every other view keeps
the lead that tells the person what to do next.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from kdcube_ai_app.apps.chat.ingress.sign_in_page import render_sign_in_page


def _page() -> str:
    page, _ = render_sign_in_page(state="s", next_path="/")
    return page


def _leads(page: str) -> dict[str, str]:
    block = re.search(r"var LEADS = \{(.*?)\n  \};", page, re.S)
    assert block, "the page's LEADS table"
    return dict(re.findall(r"'(view-[a-z-]+)': '([^']*)'", block.group(1)))


def test_the_sign_in_view_opens_with_no_lead_and_no_gap() -> None:
    page = _page()
    assert '<p id="lead" hidden></p>' in page
    assert "Sign in with your email and password." not in page


def test_the_other_views_keep_their_leads() -> None:
    leads = _leads(_page())
    assert leads.pop("view-sign-in") == ""
    assert set(leads) == {"view-new-password", "view-code", "view-setup", "view-select", "view-reset",
                          "view-reset-confirm"}
    assert all(leads.values())


@pytest.mark.skipif(shutil.which("node") is None, reason="runs the page's own lead function in node")
def test_the_lead_is_hidden_exactly_when_it_is_empty() -> None:
    page = _page()
    setter = re.search(r"^  function setLead\(text\)\{.*\}$", page, re.M)
    assert setter, "the page's setLead"
    script = (
        "var lead = {textContent: '', hidden: true};\n"
        "var $ = function(id){ if (id !== 'lead') throw new Error(id); return lead; };\n"
        f"{setter.group(0)}\n"
        "var seen = [];\n"
        "setLead('Enter the code we sent.'); seen.push([lead.textContent, lead.hidden]);\n"
        "setLead(''); seen.push([lead.textContent, lead.hidden]);\n"
        "console.log(JSON.stringify(seen));\n"
    )
    out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=30).stdout
    assert json.loads(out) == [["Enter the code we sent.", False], ["", True]]
