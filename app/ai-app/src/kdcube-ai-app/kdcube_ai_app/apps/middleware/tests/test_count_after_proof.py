# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A call that proves its Card counts on that Card's budget; whatever proves nothing stays in the visitor's."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.request_auth import CONNECTION_HUB_DELEGATED_BEARER_ONLY
from kdcube_ai_app.apps.middleware.count_after_proof import (
    count_if_not_counted, count_on_card, count_on_visitor,
)
from kdcube_ai_app.apps.middleware.gateway import FastAPIGatewayAdapter
from kdcube_ai_app.apps.middleware.gateway_policy import GatewayPolicyResolver
from kdcube_ai_app.auth.sessions import UserSession, UserType
from kdcube_ai_app.infra.gateway.gateway import RequestGateway
from kdcube_ai_app.infra.gateway.rate_limiter import RateLimitError, rate_limit_subject

APP = "/api/integrations/bundles/demo/project/records@1-0"
MCP, TOKEN = f"{APP}/public/mcp/records", f"{APP}/public/oauth/token"


class _Limiter:
    """Counts by subject and refuses the call after the third."""

    def __init__(self):
        self.counted: dict[str, int] = {}

    async def check_and_record(self, session, _context, _endpoint):
        subject = rate_limit_subject(session)
        if self.counted.get(subject, 0) >= 3:
            raise RateLimitError("Hourly limit exceeded", retry_after=37, session=session)
        self.counted[subject] = self.counted.get(subject, 0) + 1


class _Circuit:
    async def check_request_allowed(self, _session):
        return None

    async def record_success(self):
        return None

    async def record_failure(self, _reason):
        return None


def _nothing():
    async def call(*_args, **_kwargs):
        return None

    return SimpleNamespace(check_capacity=call, record_request=call)


@pytest.fixture
def server(monkeypatch):
    """The real gateway, adapter and policy of the processor, before an address that proves ``card-…`` bearers."""
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")
    gateway = RequestGateway.__new__(RequestGateway)
    gateway.auth_manager = None
    gateway.circuit_manager = SimpleNamespace(get_circuit_breaker=lambda _name: _Circuit())
    gateway.rate_limiter = _Limiter()
    gateway.backpressure_manager = gateway.throttling_monitor = _nothing()

    async def session(_context, user_type, _user_data):
        return UserSession(session_id="visitor", user_type=user_type)

    gateway.get_or_create_session_with_econ_role = session
    adapter = FastAPIGatewayAdapter(gateway, GatewayPolicyResolver())
    app = FastAPI()

    @app.middleware("http")
    async def through_the_gateway(request: Request, call_next):
        try:
            await adapter.process_by_policy(
                request, header_only_auth=True, connection_hub=CONNECTION_HUB_DELEGATED_BEARER_ONLY)
            try:
                return await call_next(request)
            finally:
                await count_if_not_counted(request)
        except HTTPException as exc:
            return JSONResponse(exc.detail, status_code=exc.status_code, headers=exc.headers)

    @app.post(MCP)
    async def mcp(request: Request):
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        if bearer.startswith("card-"):
            request.state.delegated_credential = {"grant_record": {"registry_access_id": bearer}}
            await count_on_card(request, user_type=UserType.EXTERNAL if "external" in bearer else UserType.REGISTERED)
            return {"ok": True}
        await count_on_card(request)
        return JSONResponse({"error": "invalid_token"}, status_code=401)

    @app.post(TOKEN)
    async def token(request: Request, card: str = ""):
        await (count_on_card(request, access_id=card) if card else count_on_visitor(request))
        return {"ok": bool(card)}

    @app.post(f"{APP}/public/mcp/forgets")
    async def forgets():
        return {"ok": True}

    return SimpleNamespace(client=TestClient(app), counted=gateway.rate_limiter.counted)


def _call(server, bearer=None, path=MCP):
    return server.client.post(path, headers={"authorization": f"Bearer {bearer}"} if bearer else {})


def test_a_proven_card_is_counted_once_on_its_own_budget(server):
    assert _call(server, "card-a").status_code == 200
    assert server.counted == {"card:card-a": 1}


def test_many_cards_behind_one_address_dont_refuse_each_other(server):
    for card in ("card-a", "card-b", "card-c"):
        assert [_call(server, card).status_code for _ in range(3)] == [200] * 3
    assert server.counted == {"card:card-a": 3, "card:card-b": 3, "card:card-c": 3}

    refused = _call(server, "card-a")
    assert (refused.status_code, refused.headers["retry-after"]) == (429, "37")
    assert refused.headers["cache-control"] == "no-store"
    assert _call(server, "card-d").status_code == 200


def test_a_card_without_a_registered_role_isnt_refused_for_its_calls_elsewhere(server):
    server.counted["card:card-external"] = 60  # its other channels count it as registered, with a larger limit
    assert _call(server, "card-external").status_code == 200
    assert server.counted == {"card:card-external": 60, "card:card-external:external": 1}


def test_made_up_credentials_use_up_the_visitors_budget_and_nobody_elses(server):
    assert [_call(server, f"made-up-{n}").status_code for n in range(5)] == [401, 401, 401, 429, 429]
    assert server.counted == {"visitor": 3}
    assert _call(server, "card-a").status_code == 200


def test_without_a_bearer_the_gateway_refuses_before_the_address_is_reached(server):
    assert [_call(server).status_code for _ in range(4)] == [401, 401, 401, 429]
    assert server.counted == {"visitor": 3}
    assert "session_id" not in _call(server).text


def test_renewals_count_on_their_card(server):
    for card in ("card-a", "card-b"):
        assert [_call(server, path=f"{TOKEN}?card={card}").status_code for _ in range(4)] == [200, 200, 200, 429]
    assert [_call(server, path=TOKEN).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert server.counted == {"card:card-a:role-unknown": 3, "card:card-b:role-unknown": 3, "visitor": 3}


def test_a_busy_card_still_gets_its_renewal(server):
    assert [_call(server, "card-a").status_code for _ in range(4)] == [200, 200, 200, 429]
    assert _call(server, path=f"{TOKEN}?card=card-a").status_code == 200


def test_an_address_that_forgets_to_count_leaves_the_call_with_the_visitor(server):
    assert _call(server, "card-a", f"{APP}/public/mcp/forgets").status_code == 200
    assert server.counted == {"visitor": 1}
