# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A server that leaves goes on answering until nobody is sent to it any more.

Two servers run side by side during an update. The proxy learns from DNS which of them are there, and keeps an address
for a while after the old one got its stop signal. Uvicorn closes a worker's door first and tidies up afterwards, and
the main process of several workers keeps its own copy of the listening socket until the last one has ended: the system
then takes connections nobody answers, and each such visitor waits.

``AnswerWhileLeaving`` keeps the worker answering for some seconds after the signal. ``close_listeners_with_workers``
lets the main process give its copy of the socket away, so that a caller who comes later still is refused at once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

_INSTALLED = "_kdcube_answer_while_leaving"


class AnswerWhileLeaving:
    """Hold Uvicorn's shutdown of this process back for ``seconds``; ``on_leaving`` runs when the signal arrives.

    One instance serves one application. Install it from the application's startup: that runs in every worker, which the
    main module of the server does not.
    """

    def __init__(self, *, seconds: float, on_leaving: Callable[[], None], logger: logging.Logger) -> None:
        self.seconds = max(0.0, float(seconds))
        self.on_leaving = on_leaving
        self.logger = logger

    def install(self) -> None:
        from uvicorn.server import Server

        if getattr(Server, _INSTALLED, None) is None:
            original = Server.shutdown

            async def shutdown(server: Any, *args: Any, **kwargs: Any) -> None:
                leaving = getattr(Server, _INSTALLED, None)
                if leaving is not None:
                    await leaving.answer(server)
                await original(server, *args, **kwargs)

            Server.shutdown = shutdown
        setattr(Server, _INSTALLED, self)

    def uninstall(self) -> None:
        """Hold no later shutdown back. The application calls it when it has ended."""
        from uvicorn.server import Server

        if getattr(Server, _INSTALLED, None) is self:
            setattr(Server, _INSTALLED, None)

    async def answer(self, server: Any) -> None:
        try:
            self.on_leaving()
        except Exception:
            self.logger.exception("A step at the start of leaving failed; the server goes on answering")
        if not self.seconds:
            return
        self.logger.info("Leaving: answering for %.0f more seconds", self.seconds)
        end = time.monotonic() + self.seconds
        tick = getattr(server, "on_tick", None)  # keeps the Date header of the answers right
        counter = 0
        while time.monotonic() < end and not server.force_exit:
            if tick is not None:
                await tick(counter)
            counter = (counter + 1) % 864000
            await asyncio.sleep(0.1)


def close_listeners_with_workers(logger: logging.Logger) -> None:
    """The main process closes its listening sockets once its workers were told to end. Theirs stay open."""
    from uvicorn.supervisors.multiprocess import Multiprocess

    original = Multiprocess.terminate_all
    if getattr(original, _INSTALLED, False):
        return

    def terminate_all(supervisor: Any) -> None:
        original(supervisor)
        for listener in supervisor.sockets:
            try:
                listener.close()
            except OSError:
                logger.warning("A listening socket of the main process could not be closed", exc_info=True)

    setattr(terminate_all, _INSTALLED, True)
    Multiprocess.terminate_all = terminate_all
