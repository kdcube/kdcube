# SPDX-License-Identifier: MIT
"""The log lines of the sign-in check have a fixed form."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.hub import authenticators
from kdcube_ai_app.infra.log_values import FixedFormValues, fixed_form

LIMIT = 128
TOKEN = "123:test"
ROW = {"provider": "telegram", "authority_id": "telegram.shop", "authenticator_id": "telegram.shop.app"}


def _signed(user):
    values = {"auth_date": str(int(time.time())), "user": json.dumps(user)}
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    text = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    return urlencode({**values, "hash": hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()})


def _check(monkeypatch, caplog, envelope):
    async def authority(*args, **kwargs):
        return {}

    async def secret(**kwargs):
        return TOKEN

    monkeypatch.setattr(authenticators, "resolve_platform_authority", authority)
    monkeypatch.setattr(authenticators, "matching_authenticator_rows", lambda *args, **kwargs: [dict(ROW)])
    monkeypatch.setattr(authenticators, "_telegram_token_for_row", lambda *args, **kwargs: secret())
    with caplog.at_level(logging.INFO, logger=authenticators.LOGGER.name):
        answer = asyncio.run(authenticators.authenticate_request(
            SimpleNamespace(), request_envelope=envelope, identity_config={},
            edge_store=SimpleNamespace(resolve_edge=lambda **kwargs: None),
        ))
    records = [record for record in caplog.records if record.name == authenticators.LOGGER.name]
    assert records
    return answer, records


def _envelope(value, **headers):
    return {
        "method": value, "path": value,
        "headers": {
            "x-kdcube-auth-provider": value, "x-kdcube-auth-authority-id": value,
            "x-kdcube-auth-authenticator-id": value, **headers,
        },
    }


@pytest.mark.parametrize("value", ["ab\ncd", "ab\r\ncd", "ab\x1bcd", "ab\u2028cd", "ab\x85cd", "ab\x00cd", "é\n" * 1000])
@pytest.mark.parametrize("headers", [{}, {"x-telegram-init-data": "hash=1"}])
def test_each_value_is_one_line_of_a_set_size(monkeypatch, caplog, value, headers):
    envelope = _envelope(value, **headers)
    if headers:
        envelope["headers"]["x-kdcube-auth-provider"] = "telegram"
    _, records = _check(monkeypatch, caplog, envelope)
    for record in records:
        line = record.getMessage()
        assert line.isprintable()
        assert all(len(str(arg).encode()) <= LIMIT for arg in record.args)
    assert sum(len(record.getMessage().encode()) for record in records) < 2048


def test_a_sign_in_is_logged_with_its_names(monkeypatch, caplog):
    answer, records = _check(monkeypatch, caplog, {
        "method": "POST", "path": "/api/shop/orders",
        "headers": {
            "x-kdcube-auth-provider": "telegram", "x-kdcube-auth-authority-id": "telegram.shop",
            "x-kdcube-auth-authenticator-id": "telegram.shop.app",
            "x-telegram-init-data": _signed({"id": 42, "first_name": "Ana"}),
        },
    })
    assert answer["authenticated"] is True
    head = "[connection-hub.request_authenticate] "
    names = "authority_id=telegram.shop authenticator_id=telegram.shop.app"
    assert [record.getMessage() for record in records] == [
        f"{head}start method=POST path=/api/shop/orders provider_hint=telegram {names} has_telegram_init_data=True",
        f"{head}candidate_rows provider=telegram {names} count=1",
        f"{head}accepted provider=telegram authority_id=telegram.shop selected_authenticator=telegram.shop.app "
        "actor_user_id=telegram_42 platform_user_present=False linked=False edge_grants=[] delegated_roles=[] "
        "budget_bypass=None",
    ]


def test_the_fixed_form_of_a_value():
    assert fixed_form("telegram.shop", 128) == "telegram.shop"
    assert fixed_form("x" * 128, 128) == "x" * 128
    assert fixed_form("x" * 129, 128) == "x" * 125 + "..."
    assert fixed_form("Zoë Müller", 128) == "Zoë Müller"
    cut = fixed_form("é" * 100, 128)
    assert cut.endswith("...") and len(cut.encode()) <= 128


def test_numbers_and_named_values_keep_their_place():
    record = logging.LogRecord("x", logging.INFO, "", 0, "%d %s %s %s", (3, None, True, ["a\nb"]), None)
    assert FixedFormValues().filter(record)
    assert record.getMessage() == "3 None True ['a\\nb']"
    record = logging.LogRecord("x", logging.INFO, "", 0, "%(name)s", ({"name": "a\nb"},), None)
    FixedFormValues().filter(record)
    assert record.getMessage() == "a?b"
