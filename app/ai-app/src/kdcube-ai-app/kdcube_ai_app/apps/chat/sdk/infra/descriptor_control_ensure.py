# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Keep an application's descriptor Controls current after it becomes ready.

An application's deployment publishes its agents' shared descriptor Controls
once per source and configuration generation. A platform-only restart or
refresh keeps that generation, so nothing publishes then, and a Control that
Connection Hub does not hold yet stays missing until a user's sync. The
*ensure* closes that gap: every load of an application that declares agents
(``surfaces.as_consumer.agents``) schedules one background publication from
its ``on_bundle_load``. Connection Hub answers ``unchanged`` when it already
holds the current descriptor, so a repeated ensure is cheap.

The application never waits for it: ``on_bundle_load`` only schedules it,
through the loader's background-task registry, so the Hub's readiness never
gates the application's. The registry cancels it when the application is
reloaded or the process shuts down.

The platform registers the implementation in the processes that prepare
applications; elsewhere nothing is registered and no ensure is scheduled.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

DescriptorControlEnsure = Callable[..., Awaitable[Any]]

_ENSURE: Optional[DescriptorControlEnsure] = None


def register_descriptor_control_ensure(ensure: Optional[DescriptorControlEnsure]) -> None:
    """Register (or clear, with ``None``) this process's ensure implementation."""
    global _ENSURE
    _ENSURE = ensure


def get_descriptor_control_ensure() -> Optional[DescriptorControlEnsure]:
    """This process's ensure implementation, or ``None`` where applications are not prepared."""
    return _ENSURE


__all__ = [
    "DescriptorControlEnsure",
    "get_descriptor_control_ensure",
    "register_descriptor_control_ensure",
]
