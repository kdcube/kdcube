# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Buying credit or a subscription: what the payment provider says when it fails stays in the log."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.ingress.economics import checkout

RAW = "No such customer: 'cus_made_up'; key sk_made_up"


@pytest.fixture
def failing_provider(monkeypatch):
    plans = SimpleNamespace(
        get_plan=AsyncMock(return_value=SimpleNamespace(plan_id="made-up", stripe_price_id="price_made_up")),
        get_subscription=AsyncMock(return_value=None),
        assert_plan_change_allowed=Mock(),
    )
    provider = SimpleNamespace(
        checkout=SimpleNamespace(Session=SimpleNamespace(create=Mock(side_effect=RuntimeError(RAW)))))
    monkeypatch.setattr(checkout, "get_settings", lambda: SimpleNamespace(TENANT="t", PROJECT="p"))
    monkeypatch.setattr(checkout, "_get_control_plane_manager", lambda _router: SimpleNamespace(subscription_mgr=plans))
    monkeypatch.setattr(checkout, "_get_stripe", AsyncMock(return_value=provider))
    monkeypatch.setattr(checkout, "_resolve_stripe_customer", AsyncMock(return_value="cus_made_up"))
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("call, payload", [
    (checkout.create_checkout_topup, checkout.CreateCheckoutTopupRequest(
        amount_usd=5, success_url="https://a.test/ok", cancel_url="https://a.test/no")),
    (checkout.create_checkout_subscription, checkout.CreateCheckoutSubscriptionRequest(
        plan_id="made-up", success_url="https://a.test/ok", cancel_url="https://a.test/no")),
])
async def test_the_providers_words_stay_in_the_log(failing_provider, caplog, call, payload):
    with pytest.raises(HTTPException) as refused:
        await call(payload, session=SimpleNamespace(user_id="u"))

    failing_provider.checkout.Session.create.assert_called_once()
    assert refused.value.status_code == 500
    assert "made_up" not in refused.value.detail
    assert " failed. Request " in refused.value.detail
    assert RAW in caplog.text
