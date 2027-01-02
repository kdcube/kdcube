# SPDX-License-Identifier: MIT
"""The log lines of the OAuth addresses have a fixed form."""

from __future__ import annotations

import asyncio
import logging

import pytest
from starlette.requests import Request

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub import authentication_surface
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth import surface_guard
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.http import routes


def test_each_value_is_one_line_of_a_set_size(caplog):
    with caplog.at_level(logging.WARNING, logger=routes.LOGGER.name):
        routes.LOGGER.warning("client_id=%s form_keys=%s", "ab\ncd", ["state"] * 1000)
        routes.LOGGER.warning("client_id=%s tools=%d", "https://app.example.com/client.json", 3)
    first, second = caplog.records
    assert first.getMessage().startswith("client_id=ab?cd form_keys=['state', ")
    assert all(len(str(arg).encode()) <= 256 for arg in first.args)
    assert second.getMessage() == "client_id=https://app.example.com/client.json tools=3"


def _request(path):
    return Request({
        "type": "http", "method": "POST", "scheme": "https", "path": path, "raw_path": b"", "query_string": b"",
        "root_path": "", "headers": [(b"host", b"app.example.com")], "server": ("app.example.com", 443),
    })


@pytest.mark.parametrize("logger, label", [(surface_guard.LOGGER, "mcp"), (surface_guard.REST_LOGGER, "rest")])
@pytest.mark.parametrize("end, as_logged", [("", True), ("\x1b\u2028" + "a" * 1000, False)])
def test_a_refused_call_is_logged_in_the_same_form(caplog, logger, label, end, as_logged):
    request = _request("/api/shop/orders" + end)
    with caplog.at_level(logging.INFO, logger=logger.name):
        refused, *_ = asyncio.run(surface_guard._authorize_delegated_managed_request(
            request=request, auth=None, authority_id="shop", roles=(), permissions=(),
            logger=logger, surface_label=label,
        ))
    assert refused.status_code == 401
    [record] = [record for record in caplog.records if record.name == logger.name]
    line = record.getMessage()
    head = f"[connection-hub.oauth.{label}_guard] denied reason=missing_bearer resource="
    assert line.startswith(head) and "/api/shop/orders" in line
    assert line.isprintable()
    assert len(line.encode()) <= len(head) + 256
    if as_logged:
        assert line == head + surface_guard._request_resource(request)


def test_the_authentication_surface_logs_in_the_same_form(caplog):
    with caplog.at_level(logging.INFO, logger=authentication_surface.logger.name):
        authentication_surface.logger.info("method=%s path=%s include_body=%s", "POST", "/a\x1b\u2028" + "b" * 1000, False)
    [record] = caplog.records
    assert record.getMessage().startswith("method=POST path=/a??b")
    assert record.getMessage().endswith("... include_body=False")
    assert len(record.args[1].encode()) <= 256
