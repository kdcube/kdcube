"""The Connection Hub's device-approval page stays framable by the same origin, and nothing else changes.

A board can show the Hub's device-approval page (`verification_uri_complete`) in a dialog on the same host. That
works because nginx serves every `/api/integrations/bundles/` path with a FRAMEABLE block, which the installer renders
as `X-Frame-Options: SAMEORIGIN` (standalone and same_origin modes) or `frame-ancestors 'self' <origins>` (allowlist
mode), while the server-wide default stays DENY. These tests pin that for every proxy config, so a later edit cannot
silently make the page unframable or open the shell.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from kdcube_cli.installer import render_nginx_frame_embedding_config

REPO_APP = Path(__file__).resolve().parents[4]
NGINX_CONF = REPO_APP / "deployment" / "docker" / "all_in_one_kdcube" / "nginx" / "conf"
PROXY_CONFIGS = ["nginx_proxy.conf", "nginx_proxy_delegated.conf", "nginx_proxy_ssl.conf", "nginx_proxy_ssl_delegated_auth.conf"]
DEVICE_PAGE = REPO_APP / "src" / "kdcube-ai-app" / "kdcube_ai_app" / "apps" / "chat" / "sdk" / "integrations" / "connection_hub" / "delegated_credentials" / "oauth" / "http" / "device.py"
DEVICE_PATH = "/api/integrations/bundles/demo-tenant/demo-project/connection-hub@1-0/public/oauth/device"
MODES = {
    "standalone": {"proxy": {"frame_embedding": {"mode": "standalone"}}},
    "same_origin": {"proxy": {"frame_embedding": {"mode": "same_origin"}}},
    "allowlist": {"proxy": {"frame_embedding": {"mode": "allowlist", "allowed_origins": ["https://host.example.com"]}}},
}
_LOCATION = re.compile(r"^[ \t]*location[ \t]+(?P<modifier>=|\^~|~\*?)?[ \t]*(?P<pattern>\S+)[ \t]*\{", re.MULTILINE)


def _locations(text: str) -> list[tuple[str, str, str]]:
    """Every location block as (modifier, pattern, body), the body found by brace counting."""
    found = []
    for match in _LOCATION.finditer(text):
        depth, i = 1, match.end()
        while depth and i < len(text):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        found.append((match.group("modifier") or "", match.group("pattern"), text[match.end():i - 1]))
    return found


def _serving_location(text: str, path: str) -> tuple[str, str, str]:
    """The location nginx picks for path: an exact match; else the longest prefix if it is ^~; else the first
    matching regex in file order; else that longest prefix."""
    blocks = _locations(text)
    exact = [b for b in blocks if b[0] == "=" and b[1] == path]
    if exact:
        return exact[0]
    prefixes = [b for b in blocks if b[0] in ("", "^~") and path.startswith(b[1])]
    best = max(prefixes, key=lambda b: len(b[1])) if prefixes else None
    if best is not None and best[0] == "^~":
        return best
    for block in blocks:
        if block[0].startswith("~") and re.search(block[1], path, re.I if block[0] == "~*" else 0):
            return block
    assert best is not None, f"no location serves {path}"
    return best


def _server_default(text: str) -> str:
    """The server-wide frame header block (KDCUBE_FRAME_EMBEDDING:SHELL)."""
    match = re.search(r"# KDCUBE_FRAME_EMBEDDING:SHELL\n(.*?)# /KDCUBE_FRAME_EMBEDDING:SHELL", text, re.DOTALL)
    assert match, "the config has no server-wide frame header block"
    return match.group(1)


@pytest.mark.parametrize("config", PROXY_CONFIGS)
@pytest.mark.parametrize("mode", list(MODES))
def test_device_page_is_framable_by_the_same_origin_in_every_proxy_config_and_mode(config: str, mode: str):
    rendered = render_nginx_frame_embedding_config((NGINX_CONF / config).read_text(), MODES[mode])
    modifier, pattern, body = _serving_location(rendered, DEVICE_PATH)
    assert "KDCUBE_FRAME_EMBEDDING:FRAMEABLE" in body, f"{config}: {pattern} carries no FRAMEABLE block"
    assert "X-Frame-Options: DENY" not in body
    if mode == "allowlist":
        assert "Content-Security-Policy: frame-ancestors 'self' https://host.example.com" in body
    else:
        assert 'more_clear_headers "X-Frame-Options";' in body
        assert "X-Frame-Options: SAMEORIGIN" in body
    assert "frame-ancestors *" not in rendered, "no mode frames from any origin"


@pytest.mark.parametrize("config", PROXY_CONFIGS)
def test_the_server_wide_default_stays_deny_in_standalone_mode(config: str):
    rendered = render_nginx_frame_embedding_config((NGINX_CONF / config).read_text(), MODES["standalone"])
    assert "X-Frame-Options: DENY" in _server_default(rendered)


def test_the_device_page_sends_no_frame_header_of_its_own():
    # An app-level X-Frame-Options or frame-ancestors would override the proxy's same-origin permission.
    tree = ast.parse(DEVICE_PAGE.read_text())
    headers = next(node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == "_NO_STORE_HEADERS" for t in node.targets))
    names = {key.value.lower() for key in headers.keys if isinstance(key, ast.Constant)}
    assert names and not names & {"x-frame-options", "content-security-policy"}, names
