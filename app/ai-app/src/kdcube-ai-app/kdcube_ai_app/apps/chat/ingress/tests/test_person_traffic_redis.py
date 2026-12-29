# SPDX-License-Identifier: MIT

"""What is sent to each person is added up by the hour, and an application may limit the pages a person keeps open. It never
refuses by mistake: without an entry, or without Redis, the page opens."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from types import SimpleNamespace

import pytest
import socketio
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.ingress import person_traffic as module
from kdcube_ai_app.apps.chat.ingress.person_traffic import (
    ALLOWED, SENT, SENT_MACHINES, SENT_PAGES, PageRefused, PersonTraffic,
)
from kdcube_ai_app.apps.chat.ingress.sse import chat as sse_chat
from kdcube_ai_app.auth.sessions import UserSession, UserType

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("CONNECTION_HUB_TEST_DISPOSABLE_REDIS") != "1" or not os.environ.get("REDIS_URL"),
    reason="needs a disposable Redis: CONNECTION_HUB_TEST_DISPOSABLE_REDIS=1 and REDIS_URL",
)]


class _World:
    def __init__(self, redis):
        self.redis, self.tenant, self.now = redis, f"t{uuid.uuid4().hex[:10]}", [1_800_000_000.0]
        self.a, self.b = self.process(), self.process()

    def process(self):
        return PersonTraffic(self.redis, clock=lambda: self.now[0])

    async def allow(self, person="ann", **entry):
        await self.redis.hset(ALLOWED.format(tenant=self.tenant, project="p"), person, json.dumps(entry))

    async def open(self, page, traffic=None, person="ann"):
        return await (traffic or self.a).open_page(self.tenant, "p", person, page)

    async def refused(self, page, traffic=None):
        with pytest.raises(PageRefused) as exc:
            await self.open(page, traffic)
        return exc.value

    async def sent(self, kind=SENT):
        key = kind.format(tenant=self.tenant, project="p", hour=int(self.now[0]) // 3600 * 3600)
        return {one.decode(): int(size) for one, size in (await self.redis.hgetall(key)).items()}


@pytest.fixture
async def world():
    import redis.asyncio as redis_asyncio

    redis = redis_asyncio.from_url(os.environ["REDIS_URL"])
    await redis.delete(module.PROCESSES)
    yield _World(redis)
    await redis.aclose()


async def test_two_processes_add_up_and_write_once_a_minute(world):
    for traffic, size in ((world.a, 5), (world.a, 7), (world.b, 100)):
        traffic.sent(world.tenant, "p", "ann", size)
    world.a.sent(world.tenant, "p", "bob", 1)
    world.a.sent(world.tenant, "p", None, 1000)
    assert await world.sent() == {}
    await asyncio.gather(world.a.flush(), world.b.flush())
    assert await world.sent() == {"ann": 112, "bob": 1}
    await world.a.flush()
    assert await world.sent() == {"ann": 112, "bob": 1}
    key = SENT.format(tenant=world.tenant, project="p", hour=1_800_000_000)
    assert 0 < await world.redis.ttl(key) <= module.KEEP_SECONDS


async def test_one_person_with_a_page_and_machine_has_two_sums_and_the_compatible_total(world):
    class Counting:
        def __init__(self, redis):
            self.redis, self.packages = redis, 0

        def pipeline(self, **kwargs):
            self.packages += 1
            return self.redis.pipeline(**kwargs)

    world.a.redis = counting = Counting(world.redis)
    for _ in range(20):
        world.a.sent(world.tenant, "p", "ann", 5)
        world.a.sent(world.tenant, "p", "ann", 7, delegated=True)
    world.b.sent(world.tenant, "p", "ann", 11, delegated=True)
    world.a.sent(world.tenant, "p", "bob", 3)
    assert counting.packages == 0 and await world.sent() == {}
    await asyncio.gather(world.a.flush(), world.b.flush())
    assert counting.packages == 1
    assert await world.sent(SENT_PAGES) == {"ann": 100, "bob": 3}
    assert await world.sent(SENT_MACHINES) == {"ann": 151}
    assert await world.sent() == {"ann": 251, "bob": 3}
    for kind in (SENT, SENT_PAGES, SENT_MACHINES):
        key = kind.format(tenant=world.tenant, project="p", hour=int(world.now[0]))
        assert 0 < await world.redis.ttl(key) <= module.KEEP_SECONDS
    await world.a.flush()
    assert counting.packages == 1 and await world.sent() == {"ann": 251, "bob": 3}


async def test_a_retry_keeps_both_kinds_and_writes_them_into_the_new_hour(world):
    class Away:
        def pipeline(self, **_):
            raise ConnectionError("away")

    world.a.sent(world.tenant, "p", "ann", 5)
    world.a.sent(world.tenant, "p", "ann", 7, delegated=True)
    world.a.redis = Away()
    await world.a.flush()
    world.a.redis = world.redis
    world.now[0] += 3600
    await world.a.flush()
    assert await world.sent() == {"ann": 12}
    assert await world.sent(SENT_PAGES) == {"ann": 5}
    assert await world.sent(SENT_MACHINES) == {"ann": 7}
    world.now[0] -= 3600
    for kind in (SENT, SENT_PAGES, SENT_MACHINES):
        assert await world.sent(kind) == {}


async def test_an_older_hour_keeps_its_total_without_inventing_a_split(world):
    before = int(world.now[0]) - 3600
    old = dict(tenant=world.tenant, project="p", hour=before)
    await world.redis.hset(SENT.format(**old), "ann", 99)
    world.a.sent(world.tenant, "p", "ann", 5)
    await world.a.flush()
    assert await world.redis.hget(SENT.format(**old), "ann") == b"99"
    for kind in (SENT_PAGES, SENT_MACHINES):
        assert await world.redis.hget(kind.format(**old), "ann") is None, "unknown, never a manufactured zero"


async def test_machine_traffic_keeps_quiet_page_bytes_pending_until_the_page_ends(world):
    world.a.sent(world.tenant, "p", "ann", 14, keepalive=True)
    world.a.sent(world.tenant, "p", "ann", 100, delegated=True)
    await world.a.flush()
    assert await world.sent(SENT_MACHINES) == {"ann": 100}
    assert await world.sent(SENT_PAGES) == {}
    world.a.ended(world.tenant, "p", "ann", delegated=True)
    await world.a.flush()
    assert await world.sent(SENT_PAGES) == {}
    world.a.ended(world.tenant, "p", "ann")
    await world.a.flush()
    assert await world.sent(SENT_PAGES) == {"ann": 14}
    assert await world.sent() == {"ann": 114}


async def test_what_redis_did_not_take_is_written_later_into_the_hour_of_writing(world):
    class Away:
        def pipeline(self, **_):
            raise ConnectionError("away")

    world.a.sent(world.tenant, "p", "ann", 5)
    world.a.redis = Away()
    await world.a.flush()
    world.a.sent(world.tenant, "p", "ann", 6)
    world.a.redis = world.redis
    world.now[0] += 3600
    await world.a.flush()
    assert await world.sent() == {"ann": 11}
    world.now[0] -= 3600
    assert await world.sent() == {}


async def test_people_who_only_keep_a_page_open_cost_no_write(world):
    class Counting:
        def __init__(self, redis):
            self.redis, self.packages = redis, 0

        def pipeline(self, **kwargs):
            self.packages += 1
            return self.redis.pipeline(**kwargs)

    world.a.redis = counting = Counting(world.redis)
    people = [f"p{n}" for n in range(200)]
    for _ in range(10):                           # ten minutes, a keepalive every three seconds
        for person in people:
            for _ in range(20):
                world.a.sent(world.tenant, "p", person, 14, keepalive=True)
        world.now[0] += module.FLUSH_SECONDS
        await world.a.flush()
    assert counting.packages == 0 and await world.sent() == {}
    world.a.sent(world.tenant, "p", "p0", 1000)    # something real takes its keepalives along
    world.a.ended(world.tenant, "p", "p1")          # and so does the end of a connection
    world.now[0] += 3600
    await world.a.flush()
    assert counting.packages == 1 and await world.sent() == {"p0": 1000 + 2800, "p1": 2800}
    for _ in range(module.QUIET_BYTES // 14 + 1):   # or enough of them, over any number of hours
        world.a.sent(world.tenant, "p", "p1", 14, keepalive=True)
    await world.a.flush()
    assert (await world.sent())["p1"] > 2800 + module.QUIET_BYTES
    world.a.redis = world.redis
    await world.a.stop()
    assert len(await world.sent()) == 200 and world.a._sent == {}


async def test_a_page_more_than_allowed_is_refused_and_a_returning_one_keeps_its_place(world):
    await world.allow(pages=2)
    first, _ = await world.open("one"), await world.open("two", world.b)
    assert (await world.refused("three")).code == "too_many_pages"
    again = await world.open("one", world.b)       # reconnected elsewhere before its old stream was seen to end
    await first()
    await world.refused("three")
    await again()
    assert await world.open("three") is not None
    assert await world.open("x", person="bob") is None, "nobody limited Bob"


async def test_a_page_that_returns_to_the_same_process_is_not_freed_by_its_old_stream(world):
    await world.allow(pages=1)
    old, new = await world.open("one"), await world.open("one")
    await old()
    await world.refused("two")
    await new()
    await new()
    assert await world.open("two") is not None


async def test_two_pages_at_once_never_take_the_last_place_twice(world):
    await world.allow(pages=3)
    opened = await asyncio.gather(*(world.open(f"p{n}", (world.a, world.b)[n % 2]) for n in range(12)), return_exceptions=True)
    assert sum(callable(one) for one in opened) == 3 and sum(isinstance(one, PageRefused) for one in opened) == 9


async def test_the_pages_of_a_dead_process_are_free_after_its_silence_and_a_living_one_keeps_them(world):
    await world.allow(pages=1)
    await world.open("one")
    for _ in range(10):
        world.now[0] += module.FLUSH_SECONDS
        await world.a.flush()                      # alive, though it sent nothing
    await world.refused("two", world.b)
    world.now[0] += module.GONE_AFTER + 1          # dead
    assert await world.open("two", world.b) is not None


async def test_a_process_that_stops_frees_its_pages_at_once_and_writes_the_rest(world):
    await world.allow(pages=1)
    await world.open("one")
    world.a.sent(world.tenant, "p", "ann", 9)
    await world.a.stop()
    assert await world.open("two", world.b) is not None and await world.sent() == {"ann": 9}


async def test_the_refusal_says_the_applications_words(world):
    await world.allow(pages=1, code="app_code", message="Said by the app.")
    await world.open("one")
    assert (await world.refused("two")).detail() == {"error": "Said by the app.", "code": "app_code"}


@pytest.mark.parametrize("entry", ["", "no json", "[]", '{"pages": 0}', '{"pages": "2"}', '{"pages": true}'])
async def test_an_entry_that_cannot_be_read_refuses_nobody(world, entry):
    await world.redis.hset(ALLOWED.format(tenant=world.tenant, project="p"), "ann", entry)
    assert await world.open("one") is None


async def test_without_redis_every_page_opens(world):
    class Away:
        def __getattr__(self, _name):
            async def fail(*_args, **_kwargs):
                raise ConnectionError("away")
            return fail

    world.a.redis = Away()
    assert await world.open("one") is None


class _Flaky:
    """Redis whose next script fails: before it runs, or after it ran and only the answer is lost."""

    def __init__(self, redis, *, ran, error=ConnectionError):
        self.redis, self.ran, self.error = redis, ran, error

    async def eval(self, *args):
        error, self.error = self.error, None
        if error is None:
            return await self.redis.eval(*args)
        if self.ran:
            await self.redis.eval(*args)
        raise error("away")

    def __getattr__(self, name):
        return getattr(self.redis, name)


@pytest.mark.parametrize("ran", [False, True])
async def test_a_place_that_could_not_be_given_back_is_given_back_with_the_next_minute(world, ran):
    await world.allow(pages=1)
    close = await world.open("one")
    world.a.redis = _Flaky(world.redis, ran=ran)
    await close()
    if not ran:
        await world.refused("two", world.b)
    await world.a.flush()
    assert await world.open("two", world.b) is not None and world.a._owed == set()


@pytest.mark.parametrize("error", [ConnectionError, asyncio.CancelledError])
async def test_a_place_taken_without_an_answer_is_given_back(world, error):
    await world.allow(pages=1)
    world.a.redis = _Flaky(world.redis, ran=True, error=error)
    if error is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await world.open("one")
    else:
        assert await world.open("one") is None, "it opens all the same"
    await world.refused("two", world.b)
    await world.a.flush()
    assert await world.open("two", world.b) is not None


async def test_a_page_open_again_is_not_freed_by_what_was_owed(world):
    await world.allow(pages=1)
    close = await world.open("one")
    world.a.redis = _Flaky(world.redis, ran=False)
    await close()
    await world.open("one")
    await world.a.flush()
    await world.refused("two", world.b)


@pytest.mark.parametrize("delegated", [False, True])
async def test_every_packet_of_a_known_socket_counts_and_pings_and_strangers_do_not(world, delegated):
    server = socketio.AsyncServer(async_mode="asgi")
    out = []

    class Socket:
        closed, connected, upgraded = False, True, True

        async def send(self, packet):
            out.append(packet.data)

    world.a.watch(server.eio)
    for engine_sid in ("e1", "e2"):
        server.eio.sockets[engine_sid] = Socket()
        sid = await server.manager.connect(engine_sid, "/")
        if engine_sid == "e1":
            world.a.connected(sid, engine_sid, world.tenant, "p", "ann", delegated=delegated)
            known = sid
    await server.emit("hello", {"text": "grüße"}, to=known)
    await server.emit("hello", b"\x00" * 100, to=known)
    size = sum(len(one) if isinstance(one, bytes) else len(one.encode()) for one in out)
    assert size > 130 and len(out) == 3
    await server.emit("hello", "all")
    await world.a.flush()
    assert await world.sent() == {"ann": size + len('2["hello","all"]')}
    assert await world.sent(SENT_MACHINES if delegated else SENT_PAGES) == await world.sent()
    assert await world.sent(SENT_PAGES if delegated else SENT_MACHINES) == {}
    world.a.disconnected(known)
    await server.emit("hello", "all")
    await world.a.flush()
    assert (await world.sent())["ann"] == size + len('2["hello","all"]') and world.a._sockets == {}


# ---------- /sse/stream, through the route's own endpoint ----------


ANN = UserSession(session_id="s", user_type=UserType.REGISTERED, fingerprint="f", user_id="ann")


class _Hub:
    chat_comm = SimpleNamespace()

    def __init__(self):
        self.clients, self.full = [], False

    async def register(self, client):
        if self.full:
            raise sse_chat.SSECapacityError("full")
        self.clients.append(client)

    async def unregister(self, client):
        self.clients.remove(client)


@pytest.fixture
def route(world, monkeypatch):
    async def same(*, session, **_):
        return session

    monkeypatch.setattr(sse_chat, "require_auth", lambda *requirements: (lambda: None))
    monkeypatch.setattr(sse_chat, "build_sse_request_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(sse_chat, "upgrade_session_from_tokens", same)
    hub, state = _Hub(), SimpleNamespace(person_traffic=world.a, chat_comm=None)
    state.sse_hub = hub
    router = sse_chat.create_sse_router(app=SimpleNamespace(state=state), gateway_adapter=None, chat_queue_manager=None,
                                        instance_id="i", redis_url="redis://127.0.0.1:1/0")
    endpoint = next(one.endpoint for one in router.routes if one.path == "/stream")

    async def connected():
        return False

    async def open_(page):
        return await endpoint(request=SimpleNamespace(is_disconnected=connected), stream_id=page, session=ANN,
                              tenant=world.tenant, project="p")
    return SimpleNamespace(open=open_, hub=hub, state=state)


async def _serve(answer, got, *, gone):
    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        got.append(message.get("body") or b"")
    await answer({"type": "http", "asgi": {"spec_version": "2.0"}}, receive, send)


async def test_the_stream_counts_what_it_sends_and_frees_its_place_when_the_page_goes(world, route):
    await world.allow(pages=1)
    got, gone = [], asyncio.Event()
    serving = asyncio.create_task(_serve(await route.open("one"), got, gone=gone))
    async with asyncio.timeout(5):
        while not route.hub.clients:
            await asyncio.sleep(0.01)
        route.hub.clients[0].queue.put_nowait("event: x\ndata: grüße\n\n")
        while len(got) < 3:
            await asyncio.sleep(0.01)
    with pytest.raises(HTTPException) as exc:
        await route.open("two")
    assert exc.value.status_code == 429 and exc.value.detail["code"] == "too_many_pages" and len(route.hub.clients) == 1
    gone.set()
    await asyncio.wait_for(serving, 5)
    await asyncio.sleep(0.05)
    assert route.hub.clients == []
    await world.a.flush()
    assert await world.sent() == {"ann": len(b"".join(got))} and "grüße".encode() in b"".join(got)
    assert (await route.open("two")).status_code == 200


async def test_a_quiet_stream_writes_its_keepalives_when_it_ends(world, route, monkeypatch):
    monkeypatch.setattr(sse_chat, "KEEPALIVE_SECONDS", 0.02)
    got, gone = [], asyncio.Event()
    serving = asyncio.create_task(_serve(await route.open("one"), got, gone=gone))
    async with asyncio.timeout(5):
        while len(got) < 4:
            await asyncio.sleep(0.01)
        await world.a.flush()                     # the greeting is something real
        first, seen = await world.sent(), len(got)
        while len(got) < seen + 3:
            await asyncio.sleep(0.01)
        await world.a.flush()
        assert first and await world.sent() == first
        gone.set()
        await serving
    await world.a.flush()
    assert await world.sent() == {"ann": len(b"".join(got))} and got[-2] == sse_chat.KEEPALIVE.encode()


async def test_a_full_server_and_an_answer_never_begun_give_the_place_back(world, route):
    await world.allow(pages=1)
    route.hub.full = True

    class Slow:
        def __getattr__(self, name):
            return getattr(world.redis, name)

        async def eval(self, script, *args):
            if script == module._CLOSE:
                await asyncio.sleep(0.05)
            return await world.redis.eval(script, *args)

    world.a.redis = Slow()
    with pytest.raises(HTTPException) as exc:
        await route.open("one")
    assert exc.value.status_code == 429
    route.hub.full, gone = False, asyncio.Event()
    gone.set()
    answer = await route.open("two")               # at once, though Redis is slow
    world.a.redis = world.redis
    serving = asyncio.create_task(_serve(answer, [], gone=gone))
    await asyncio.sleep(0)
    serving.cancel()                               # gone before the first frame
    await asyncio.gather(serving, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert (await route.open("three")).status_code == 200


async def test_a_registration_that_is_cancelled_gives_the_place_back(world, route):
    await world.allow(pages=1)

    async def never(_client):
        await asyncio.Event().wait()

    register, route.hub.register = route.hub.register, never
    opening = asyncio.create_task(route.open("one"))
    await asyncio.sleep(0.1)
    opening.cancel()
    await asyncio.gather(opening, return_exceptions=True)
    await asyncio.sleep(0.05)
    route.hub.register = register
    assert (await route.open("two")).status_code == 200


async def test_switched_off_the_stream_is_as_before(world, route):
    route.state.person_traffic = None
    await world.allow(pages=1)
    assert [(await route.open(page)).status_code for page in ("one", "two", "three")] == [200] * 3


@pytest.mark.parametrize(("value", "on"), [(True, True), (False, False), (None, False), ("on", False), (1, False)])
async def test_the_setting_is_on_only_for_an_exact_true(value, on):
    from kdcube_ai_app.infra.gateway import config as gateway

    read = gateway._config_from_dict({"limits": {"ingress": {"max_sse_connections_per_instance": 7, "person_traffic": value}}},
                                     component_override="ingress")
    assert (read.limits.person_traffic, read.limits.max_sse_connections_per_instance) == (on, 7)
    kept = gateway._config_from_dict(read.to_dict(), component_override="ingress")
    assert kept.limits.person_traffic is on
