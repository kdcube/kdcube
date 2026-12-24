# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Many changes of one app in a row, at arbitrary moments: a call is always answered, and by a version that serves.

Each seed is one sequence of new versions, versions that can't start and changed settings, told or written by hand.
Going back to the version that serves is left out: it loads afresh on purpose, and the app is away meanwhile.
More sequences, by hand: ``KDCUBE_TEST_SEQUENCES=60 pytest <this file>``.
"""
import asyncio
import os
import random
from pathlib import Path

import pytest

from kdcube_ai_app.apps.chat.proc.app_lifecycle import runtime
from kdcube_ai_app.apps.chat.proc.app_lifecycle.tests.test_serving_while_preparing import APP, world  # noqa: F401

STEPS = 16


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(int(os.environ.get("KDCUBE_TEST_SEQUENCES", "8"))))
async def test_no_call_fails_in_a_sequence_of_changes(world, monkeypatch, seed):  # noqa: F811
    chance = random.Random(seed)
    settings = {"n": 0}
    load = runtime.preload_bundle_async

    async def read_settings(**_):
        await asyncio.sleep(0)
        return dict(settings)

    async def load_slowly(*args, **options):
        await asyncio.sleep(chance.random() * 0.01)
        loaded = await load(*args, **options)
        await asyncio.sleep(chance.random() * 0.005)
        return loaded

    monkeypatch.setattr(runtime, "REPLACED_VERSION_GRACE_SECONDS", chance.choice([0.0, 0.003, 0.02]))
    monkeypatch.setattr(runtime, "get_bundle_props_from_authority", read_settings)
    monkeypatch.setattr(runtime, "preload_bundle_async", load_slowly)
    life = world.lifecycle

    async def pause():
        await asyncio.sleep(chance.choice([0, 0, 0.001, 0.004, 0.012]))

    def serving() -> str | None:
        version = life.serving_version(APP)
        return Path(version.path).name if version else None

    async def reload(version: str) -> None:
        before = Path(world.registry.bundles[APP].path).name if world.registry.bundles else None
        world.announce(version)
        kept = await life.versions_kept_serving(world.registry, {APP})
        await pause()
        for named in filter(None, (version, before)):
            life.evict_unless_serving(world.spec(named))
        await pause()
        await life.reconcile(world.registry, force={APP}, keep_serving=kept)

    async def change_settings(told: bool) -> None:
        settings["n"] += 1
        kept = await life.versions_kept_serving(world.registry, {APP}, settings_only=True) if told else ()
        await life.reconcile(world.registry, force={APP} if told else (), keep_serving=kept)

    await reload("v1")
    await world.settled()
    steps, trouble, done = [], [], asyncio.Event()

    async def call_all_the_time():
        while not done.is_set():
            before = serving()
            try:
                answered = await world.call()
                if answered not in {before, serving()}:
                    trouble.append((f"{answered} answered, {before} served", steps[-3:]))
            except Exception as error:  # noqa: BLE001 - every failed call is told, with what led to it
                trouble.append((repr(error), steps[-3:]))
            await asyncio.sleep(0.001)

    caller = asyncio.create_task(call_all_the_time())
    for _ in range(STEPS):
        kind = chance.random()
        if kind < 0.2:
            world.broken ^= {chance.choice(["v2", "v3"])}
            steps.append(f"can't start: {sorted(world.broken)}")
        elif kind < 0.6:
            told = chance.random() < 0.5
            steps.append("settings, told" if told else "settings, by hand")
            await change_settings(told)
        elif (version := chance.choice(["v1", "v2", "v3"])) != serving():
            steps.append(f"{serving()} -> {version}")
            await reload(version)
        await pause()

    world.broken.clear()
    last = Path(world.registry.bundles[APP].path).name
    if last != serving():
        last = next(version for version in ("v3", "v2") if version != serving())
        steps.append(f"{serving()} -> {last}")
        await reload(last)
    await world.settled()
    await asyncio.sleep(0.03)  # the longest grace has passed
    done.set()
    await caller

    state = world.snapshot()
    assert trouble[:3] == [], steps
    assert state.ready and state.desired_generation == state.serving_generation, steps
    assert await world.call() == last, steps
    assert not life._replaced, steps
    await life.shutdown()
