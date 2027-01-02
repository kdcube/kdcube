# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Every app is asked; who says nothing is named; an app that can't be loaded stops it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kdcube_ai_app.infra.plugin.bundle_store import BundleEntry, BundlesRegistry
from kdcube_ai_app.ops.person_data import Declaration, runtime
from kdcube_ai_app.ops.person_data.part import Part, PersonDataContext

CONTEXT = PersonDataContext("t", "p", "s", None, None, None)


def _deployment(monkeypatch, apps):
    async def own(context):
        return Part(Declaration("the platform", ()))

    async def registry(redis, tenant, project):
        return BundlesRegistry(bundles={name: BundleEntry(id=name, path="/x", module="entrypoint") for name in apps})

    async def as_it_is(name, entry, **_):
        return entry

    async def load(spec, *_, **__):
        if isinstance(apps[spec.id], Exception):
            raise apps[spec.id]
        return apps[spec.id], None

    for name, value in (("platform_part", own), ("load_registry", registry),
                        ("resolve_git_bundle_entry_async", as_it_is), ("load_bundle_for_deprovision_async", load)):
        monkeypatch.setattr(runtime, name, value)


def _app(answer):
    async def person_data(context):
        assert context is CONTEXT
        return answer

    return SimpleNamespace(person_data=person_data)


@pytest.mark.asyncio
async def test_each_app_hands_in_its_part_and_the_silent_ones_are_named(monkeypatch):
    _deployment(monkeypatch, {"b": _app(Part(Declaration("b", ()), more_schemas=("b_own",))), "a": SimpleNamespace()})
    parts = await runtime.open_parts(CONTEXT, elsewhere={"other_": "another command"})
    assert [one.owner for one in parts.places["s"]] == ["the platform", "elsewhere", "b"]
    assert (list(parts.places), parts.silent) == (["s", "b_own"], ("a",))


@pytest.mark.asyncio
@pytest.mark.parametrize("app, error", [(ImportError("gone"), ImportError), (_app(None), TypeError)])
async def test_an_app_nobody_can_ask_stops_it(monkeypatch, app, error):
    _deployment(monkeypatch, {"a": app})
    with pytest.raises(error):
        await runtime.open_parts(CONTEXT, elsewhere={})
