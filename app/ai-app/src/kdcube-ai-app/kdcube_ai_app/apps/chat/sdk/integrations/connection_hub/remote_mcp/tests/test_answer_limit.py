"""An answer of a server a person added is read up to a limit, at every request to it."""

from __future__ import annotations

import json
import time

import httpx2
import pytest

from connection_hub.remote_mcp import RemoteMCPOAuthCredential

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp import host

KEPT = 20_000
LIMIT = host.ANSWER_ROOM * KEPT
PIECE = b" " * 1_000


class _Outside(httpx2.AsyncByteStream):
    """A server's answer that says how much of it was taken."""

    def __init__(self, first: bytes = b"", pieces: int = 1_000) -> None:
        self.first, self.pieces, self.taken = first, pieces, 0

    async def __aiter__(self):
        if self.first:
            self.taken += len(self.first)
            yield self.first
        for _ in range(self.pieces):
            self.taken += len(PIECE)
            yield PIECE


def _transport(monkeypatch, answer):
    asked: list[httpx2.Request] = []

    async def server(request):
        asked.append(request)
        return answer(request)

    transport = host.KDCubeRemoteMCPTransport(
        endpoint_policy=host.remote_mcp_endpoint_policy({}), max_result_bytes=KEPT, server_of_this_release=True
    )
    monkeypatch.setattr(transport, "_guarded_transport", lambda: httpx2.MockTransport(server))
    return transport, asked


def _call(transport, transport_name="streamable-http"):
    return transport.call_tool(
        connector_id="unused", endpoint="https://tools.example.test/mcp", transport=transport_name, headers={},
        tool_name="echo", arguments={},
    )


def _names(error: BaseException) -> str:
    inner = getattr(error, "exceptions", ())
    return " ".join([str(error), *(_names(one) for one in inner)])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 500])
@pytest.mark.parametrize("ask", ["call", "list"])
async def test_a_large_answer_is_not_read_to_its_end(monkeypatch, status, ask):
    body = _Outside()
    transport, _ = _transport(
        monkeypatch,
        lambda _request: httpx2.Response(status, headers={"Content-Type": "application/json"}, stream=body),
    )

    with pytest.raises(Exception):
        if ask == "call":
            await _call(transport)
        else:
            await transport.discover(
                connector_id="mcp_0123456789abcdef01234567", endpoint="https://tools.example.test/mcp",
                transport="streamable-http", headers={},
            )

    assert body.taken <= LIMIT + len(PIECE)


@pytest.mark.asyncio
async def test_many_small_messages_count_together(monkeypatch):
    note = b'data: {"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"a"}}\n\n'

    class _Messages(_Outside):
        async def __aiter__(self):
            for _ in range(20_000):
                self.taken += len(note)
                yield note

    body = _Messages()
    transport, _ = _transport(
        monkeypatch,
        lambda _request: httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=body),
    )

    with pytest.raises(Exception):
        await _call(transport)

    assert body.taken <= LIMIT + len(note)


@pytest.mark.asyncio
async def test_no_packed_answer_is_asked_for_and_none_is_unpacked(monkeypatch):
    body = _Outside()
    transport, asked = _transport(
        monkeypatch,
        lambda _request: httpx2.Response(
            200, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}, stream=body
        ),
    )

    with pytest.raises(Exception) as refused:
        await _call(transport)

    assert "remote_mcp_response_encoding_unsupported" in _names(refused.value)
    assert [request.headers["Accept-Encoding"] for request in asked] == ["identity"]
    assert body.taken == 0


@pytest.mark.asyncio
async def test_a_result_of_the_kept_size_still_arrives_escaped_and_said_twice(monkeypatch):
    text = "ї" * (KEPT // 5)

    def answer(request):
        result = {"content": [{"type": "text", "text": text}], "isError": False, "resultType": "complete"}
        said = {"jsonrpc": "2.0", "id": json.loads(request.content)["id"], "result": result}
        raw = json.dumps(said).encode()
        assert len(raw) > KEPT
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, content=raw)

    transport, _ = _transport(monkeypatch, answer)

    assert text in json.dumps(await _call(transport), ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400])
async def test_a_renewal_reads_no_more_than_the_limit(monkeypatch, status):
    body = _Outside()
    transport, asked = _transport(monkeypatch, lambda _request: httpx2.Response(status, stream=body))

    async def allowed(address):
        return address

    monkeypatch.setattr(host.RemoteMCPEndpointPolicy, "validate", lambda _self, address: allowed(address))
    credential = RemoteMCPOAuthCredential(
        access_token="a", refresh_token="r", token_endpoint="https://tools.example.test/token", client_id="c",
        token_endpoint_auth_method="none", expires_at=int(time.time()) - 1,
    )

    with pytest.raises(ValueError, match="remote_mcp_response_too_large"):
        await transport._refresh_oauth(credential)

    assert len(asked) == 1 and body.taken <= LIMIT + len(PIECE)
