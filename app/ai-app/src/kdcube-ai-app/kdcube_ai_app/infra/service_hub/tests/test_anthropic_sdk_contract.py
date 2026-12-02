# SPDX-License-Identifier: MIT
"""The installed Anthropic SDK accepts the request the platform builds.

These tests use the real ``anthropic.AsyncAnthropic`` over an ``httpx`` (or ``httpx2``)
``MockTransport``: no network, but the SDK's own signature and request
encoding. A model that takes ``temperature`` must send it; a model the
platform knows does not take it must not. An SDK that rejects the keyword
(``anthropic`` 1.0 removed it from ``messages.stream``) fails the first test,
which is why the chat requirements bound ``anthropic`` below 1.0.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from kdcube_ai_app.apps.chat import reg
from kdcube_ai_app.apps.chat.reg import model_caps, model_request_params
from kdcube_ai_app.infra.service_hub.inventory import anthropic_message_create, anthropic_message_stream

TEMPERATURE_MODEL = "claude-haiku-4-5-20251001"
NO_TEMPERATURE_MODEL = "claude-sonnet-5"


def _sse(events: list[tuple[str, dict]]) -> bytes:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


def _streamed_reply(model: str, text: str) -> bytes:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
               "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 0}}
    return _sse([
        ("message_start", {"type": "message_start", "message": message}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ])


def _sdk_http():
    """The HTTP package the installed SDK accepts a client from (``httpx``, or ``httpx2`` in later SDKs)."""

    try:
        anthropic.AsyncAnthropic(api_key="test-key", http_client=httpx.AsyncClient())
        return httpx
    except TypeError:
        import httpx2

        return httpx2


def _client(requests: list[dict]) -> anthropic.AsyncAnthropic:
    http = _sdk_http()

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        return http.Response(200, headers={"content-type": "text/event-stream"},
                             content=_streamed_reply(body["model"], "hello"))

    return anthropic.AsyncAnthropic(api_key="test-key",
                                    http_client=http.AsyncClient(transport=http.MockTransport(handle)))


def _stream_kwargs(model: str) -> dict:
    # Built as the platform's stream paths build them.
    kwargs = {"model": model, "system": None, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
    kwargs.update(model_request_params(model, temperature=0.3))
    return kwargs


@pytest.fixture(autouse=True)
def _no_learned_caps(monkeypatch):
    monkeypatch.setattr(reg, "_dynamic_caps", {})


@pytest.mark.asyncio
async def test_a_temperature_model_streams_with_temperature_through_the_installed_sdk():
    requests: list[dict] = []

    async with anthropic_message_stream(_client(requests), _stream_kwargs(TEMPERATURE_MODEL)) as stream:
        text = "".join([chunk async for chunk in stream.text_stream])
        final = await stream.get_final_message()

    assert text == "hello" and final.usage.output_tokens == 1
    assert len(requests) == 1 and requests[0]["temperature"] == 0.3 and requests[0]["stream"] is True


@pytest.mark.asyncio
async def test_a_model_without_temperature_streams_without_it():
    requests: list[dict] = []

    async with anthropic_message_stream(_client(requests), _stream_kwargs(NO_TEMPERATURE_MODEL)) as stream:
        text = "".join([chunk async for chunk in stream.text_stream])

    assert text == "hello" and len(requests) == 1 and "temperature" not in requests[0]


class _RefusingMessages:
    """``messages`` whose first call refuses as the given exception does."""

    def __init__(self, refusal: BaseException):
        self.refusal = refusal
        self.calls: list[dict] = []

    def _record(self, kwargs):
        self.calls.append(dict(kwargs))
        if len(self.calls) == 1:
            raise self.refusal

    def stream(self, **kwargs):
        self._record(kwargs)
        return _OpenStream()

    def create(self, **kwargs):
        self._record(kwargs)
        return SimpleNamespace(content=[])


class _OpenStream:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _BadRequest(Exception):
    status_code = 400


@pytest.mark.asyncio
async def test_an_sdk_that_rejects_temperature_is_retried_once_without_it_and_learned():
    messages = _RefusingMessages(TypeError("AsyncMessages.stream() got an unexpected keyword argument 'temperature'"))

    async with anthropic_message_stream(SimpleNamespace(messages=messages), _stream_kwargs(TEMPERATURE_MODEL)):
        pass

    assert [("temperature" in call) for call in messages.calls] == [True, False]
    assert model_caps(TEMPERATURE_MODEL)["temperature"] is False
    assert "temperature" not in model_request_params(TEMPERATURE_MODEL, temperature=0.3)


def test_an_api_refusal_naming_temperature_is_retried_once_without_it():
    messages = _RefusingMessages(_BadRequest("temperature: unsupported for this model"))

    anthropic_message_create(SimpleNamespace(messages=messages), _stream_kwargs(TEMPERATURE_MODEL))

    assert [("temperature" in call) for call in messages.calls] == [True, False]


@pytest.mark.asyncio
async def test_other_refusals_are_not_retried():
    for refusal in (TypeError("unexpected keyword argument 'top_k'"), _BadRequest("max_tokens: too large")):
        messages = _RefusingMessages(refusal)
        with pytest.raises(type(refusal)):
            async with anthropic_message_stream(SimpleNamespace(messages=messages), _stream_kwargs(TEMPERATURE_MODEL)):
                pass
        assert len(messages.calls) == 1
    assert model_caps(TEMPERATURE_MODEL)["temperature"] is True


def test_a_request_without_temperature_is_never_retried():
    messages = _RefusingMessages(TypeError("unexpected keyword argument 'temperature'"))

    with pytest.raises(TypeError):
        anthropic_message_create(SimpleNamespace(messages=messages), _stream_kwargs(NO_TEMPERATURE_MODEL))
    assert len(messages.calls) == 1
