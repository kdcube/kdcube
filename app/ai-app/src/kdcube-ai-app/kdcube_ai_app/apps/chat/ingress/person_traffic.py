"""What this server sends to each person, and how many pages each may keep open.

Two things an application can't see, because the platform holds the connections:

- **Bytes sent.** Every frame of a person's event streams and every packet of their sockets is added up in this process
  and written once a minute into one hash per hour, ``kdcube:sent-bytes:{tenant}:{project}:{hour}``: user id to bytes, kept
  48 hours. A delegated Card's socket counts for the person who granted the Card. Counted before the web server packs it.
  Two further hashes, :data:`SENT_PAGES` and :data:`SENT_MACHINES`, split that total by verified sign-in: a delegated Card
  belongs to machines; other sign-ins belong to pages, including their sockets. The total stays readable for existing
  consumers. Each sum is added to the hour in which it is written. **Keepalives alone write nothing:** they wait in the
  sum until something real is sent, until it reaches :data:`QUIET_BYTES`, or until a connection of the person ends. A process
  that dies loses at most that much for each person's kind, and what the last minute held.
- **Open pages.** An application may write, for a person, how many event streams they may have open into
  ``kdcube:person-pages:{tenant}:{project}`` (:data:`ALLOWED`): user id to a JSON object with ``pages`` (a whole number from 1)
  and, in the application's own words, ``code`` and ``message``. A person without an entry is refused nothing. A browser's
  ``EventSource`` doesn't show why it was refused; the page reads it by asking the same address once with ``fetch``.

**It never refuses by mistake.** Without the entry, with one it can't read, or without Redis, the stream opens. Only a new
page is refused: a page that comes back under its ``stream_id`` keeps its place, and sockets are never refused.

**A process that dies frees its pages.** A page's place names the process that holds it, and each process says once a
minute that it is alive; a place whose process has been silent for :data:`GONE_AFTER` counts no more.

**Cost:** one package per process and minute, with one entry for each person something real was sent to in it; nothing for
whoever only keeps a page open. For a stream that opens one read, and one step more, as at its end, only for a person whose
pages are limited.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger("kdcube.ingress.person_traffic")

SENT = "kdcube:sent-bytes:{tenant}:{project}:{hour}"
SENT_PAGES = "kdcube:sent-page-bytes:{tenant}:{project}:{hour}"
SENT_MACHINES = "kdcube:sent-machine-bytes:{tenant}:{project}:{hour}"
ALLOWED = "kdcube:person-pages:{tenant}:{project}"
PAGES = "kdcube:open-pages:{tenant}:{project}:{person}"
PROCESSES = "kdcube:open-pages:processes"
KEEP_SECONDS = 48 * 3600
PAGES_KEEP_SECONDS = 7 * 24 * 3600   # a list nobody touched for so long is forgotten, and refuses nobody
FLUSH_SECONDS = 60
GONE_AFTER = 3 * FLUSH_SECONDS + 10
QUIET_BYTES = 64 * 1024              # keepalives add up to this much in about four hours
PEOPLE_MAX = 100_000                 # person/kind sums held while Redis is away; beyond it no new sum is counted

# KEYS: the person's pages, the processes. ARGV: page, process, how many, now, silent since, keep. One step, so two pages
# that open at once can't both take the last place.
_OPEN = """
local alive = {}
for _, one in ipairs(redis.call('ZRANGEBYSCORE', KEYS[2], ARGV[5], '+inf')) do alive[one] = true end
alive[ARGV[2]] = true
local open = 0
local held = redis.call('HGETALL', KEYS[1])
for i = 1, #held, 2 do
  if held[i] ~= ARGV[1] then
    if alive[held[i + 1]] then open = open + 1 else redis.call('HDEL', KEYS[1], held[i]) end
  end
end
if open >= tonumber(ARGV[3]) and redis.call('HEXISTS', KEYS[1], ARGV[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[6])
redis.call('ZADD', KEYS[2], ARGV[4], ARGV[2])
return 1
"""
# Only its own place: a page that came back on another process has written that one's name.
_CLOSE = "if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then return redis.call('HDEL', KEYS[1], ARGV[1]) end return 0"


class PageRefused(Exception):
    """This person has as many pages open as they may. ``code`` and ``message`` are for the page."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code, self.message = code, message

    def detail(self) -> dict[str, str]:
        return {"error": self.message, "code": self.code}


class PersonTraffic:
    def __init__(self, redis: Any, *, process: str = "", clock: Callable[[], float] = time.time) -> None:
        self.redis, self.clock = redis, clock
        self.process = process or uuid.uuid4().hex   # new at each start: a restarted process holds no old page
        self._sent: dict[tuple[str, str, str, bool], int] = {}  # tenant, project, person, delegated: pending bytes
        self._due: set[tuple[str, str, str, bool]] = set()     # which sum the next minute writes
        self._sockets: dict[str, tuple[str, str, str, bool]] = {}
        self._engine_sid: dict[str, str] = {}
        self._pages: dict[tuple[str, str], int] = {}  # the places this process holds, and by how many streams
        self._owed: set[tuple[str, str]] = set()      # places to give back that Redis hasn't confirmed; each flush asks again
        self._task: asyncio.Task[None] | None = None

    # ---- bytes ---------------------------------------------------------------------------------------------------

    def sent(self, tenant: Any, project: Any, person: Any, size: int, *, keepalive: bool = False,
             delegated: bool = False) -> None:
        """Add up in memory; never raises and never waits."""
        if not person or size <= 0:
            return
        who = (str(tenant or ""), str(project or ""), str(person), delegated)
        if who not in self._sent and len(self._sent) >= PEOPLE_MAX:
            return
        self._sent[who] = self._sent.get(who, 0) + size
        if not keepalive or self._sent[who] >= QUIET_BYTES:
            self._due.add(who)

    def ended(self, tenant: Any, project: Any, person: Any, *, delegated: bool = False) -> None:
        """A connection of this person ended: the next minute writes what is left."""
        who = (str(tenant or ""), str(project or ""), str(person), delegated)
        if who in self._sent:
            self._due.add(who)

    def watch(self, engine: Any) -> None:
        """Count every packet the socket server sends to a socket whose person is known (:meth:`connected`)."""
        send = engine.send_packet

        async def counted(sid: str, packet: Any) -> Any:
            who = self._sockets.get(sid)
            if who is not None:
                self.sent(*who[:3], _size(getattr(packet, "data", None)), delegated=who[3])
            return await send(sid, packet)

        engine.send_packet = counted

    def connected(self, sid: str, engine_sid: Any, tenant: Any, project: Any, person: Any, *,
                  delegated: bool = False) -> None:
        if engine_sid and person:
            self._engine_sid[sid] = str(engine_sid)
            self._sockets[str(engine_sid)] = (str(tenant or ""), str(project or ""), str(person), delegated)

    def disconnected(self, sid: str) -> None:
        who = self._sockets.pop(self._engine_sid.pop(sid, ""), None)
        if who is not None:
            self.ended(*who[:3], delegated=who[3])

    async def flush(self) -> None:
        """Write what was sent since the last time. What can't be written stays for the next minute."""
        await self._give_back()
        now, due, self._due = self.clock(), self._due, set()
        sent = {who: self._sent.pop(who) for who in due}
        if not sent and not self._pages:
            return
        hour = int(now) // 3600 * 3600
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                for (tenant, project, person, delegated), size in sent.items():
                    pipe.hincrby(SENT.format(tenant=tenant, project=project, hour=hour), person, size)
                    split = SENT_MACHINES if delegated else SENT_PAGES
                    pipe.hincrby(split.format(tenant=tenant, project=project, hour=hour), person, size)
                for tenant, project in {who[:2] for who in sent}:
                    pipe.expire(SENT.format(tenant=tenant, project=project, hour=hour), KEEP_SECONDS)
                for tenant, project, delegated in {(who[0], who[1], who[3]) for who in sent}:
                    split = SENT_MACHINES if delegated else SENT_PAGES
                    pipe.expire(split.format(tenant=tenant, project=project, hour=hour), KEEP_SECONDS)
                if self._pages:
                    pipe.zadd(PROCESSES, {self.process: now})
                    pipe.zremrangebyscore(PROCESSES, "-inf", now - KEEP_SECONDS)
                await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - serving goes on
            logger.warning("[person-traffic] outcome=not_written error=%s", type(exc).__name__)
            for who, size in sent.items():
                self.sent(*who[:3], size, delegated=who[3])

    # ---- open pages ------------------------------------------------------------------------------------------------

    async def open_page(self, tenant: Any, project: Any, person: Any, page: Any) -> Callable[[], Any] | None:
        """Take a place for this page, or raise :class:`PageRefused`. Returns what gives the place back; None: it took none."""
        if not person:
            return None
        try:
            raw = await self.redis.hget(ALLOWED.format(tenant=tenant or "", project=project or ""), str(person))
            said = json.loads(raw) if raw else {}
            allowed = said.get("pages") if isinstance(said, dict) else None
        except Exception as exc:  # noqa: BLE001 - unknown is never refused
            logger.warning("[person-traffic] outcome=allowed_unread error=%s", type(exc).__name__)
            return None
        if type(allowed) is not int or allowed < 1:
            return None
        page, now = str(page or uuid.uuid4().hex), self.clock()
        key = PAGES.format(tenant=tenant or "", project=project or "", person=person)
        self._owed.discard((key, page))
        try:
            taken = await self.redis.eval(_OPEN, 2, key, PROCESSES, page, self.process, allowed, now, now - GONE_AFTER,
                                          PAGES_KEEP_SECONDS)
        except asyncio.CancelledError:
            self._owe(key, page)
            raise
        except Exception as exc:  # noqa: BLE001 - it may have been taken all the same
            self._owe(key, page)
            logger.warning("[person-traffic] outcome=pages_unread error=%s", type(exc).__name__)
            return None
        if not int(taken):
            raise PageRefused(str(said.get("code") or "too_many_pages"), str(
                said.get("message") or f"You have {allowed} pages open, as many as you may. Close one to open another."))
        self._pages[(key, page)] = self._pages.get((key, page), 0) + 1

        async def close() -> None:
            left = self._pages.get((key, page), 0) - 1
            if left > 0:   # the page came back here before its old stream was seen to end
                self._pages[(key, page)] = left
                return
            if self._pages.pop((key, page), None) is None:
                return
            self._owe(key, page)
            await self._give_back((key, page))

        return close

    def _owe(self, key: str, page: str) -> None:
        if (key, page) not in self._pages:
            self._owed.add((key, page))

    async def _give_back(self, *places: tuple[str, str]) -> None:
        """Free these places, or all that are owed. What Redis doesn't confirm stays owed; a page open here again is kept."""
        for key, page in places or tuple(self._owed):
            if (key, page) in self._pages:
                self._owed.discard((key, page))
                continue
            try:
                await self.redis.eval(_CLOSE, 1, key, page, self.process)
            except Exception as exc:  # noqa: BLE001 - the next minute asks again
                logger.warning("[person-traffic] outcome=pages_not_freed_yet count=%s error=%s", len(self._owed),
                               type(exc).__name__)
                return
            self._owed.discard((key, page))

    # ---- the process -------------------------------------------------------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="person-traffic")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            await self.flush()

    async def stop(self) -> None:
        """Write the rest and free this process's pages at once."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._pages.clear()
        self._due.update(self._sent)
        await self.flush()
        try:
            await self.redis.zrem(PROCESSES, self.process)
        except Exception as exc:  # noqa: BLE001 - silence frees them too
            logger.warning("[person-traffic] outcome=pages_not_freed error=%s", type(exc).__name__)


def _size(data: Any) -> int:
    if isinstance(data, (bytes, bytearray)):
        return len(data)
    if isinstance(data, str):
        return len(data) if data.isascii() else len(data.encode("utf-8"))
    return 0 if data is None else len(json.dumps(data, separators=(",", ":")))


__all__ = ["ALLOWED", "PageRefused", "PersonTraffic", "SENT", "SENT_PAGES", "SENT_MACHINES"]
