# SPDX-License-Identifier: MIT

"""An app's entrypoint class knows whether the generation it was loaded at is still the app's current one.

The deployment marks the class with a check against the shared resource signature. A reload imports the app again,
so the next generation is a new class with its own mark, and an instance of the older class (a turn that outlived the
reload) reads False once the newer generation's signature is written.
"""

from __future__ import annotations

import pytest

from kdcube_ai_app.apps.chat.proc.app_deployment.coordinator import mark_loaded_generation
from kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control import LOADED_GENERATION_IS_CURRENT


def _entrypoint_class():
    class Entrypoint:
        pass

    return Entrypoint


@pytest.mark.asyncio
async def test_an_older_class_reads_false_once_the_newer_generation_is_written(tmp_path) -> None:
    signature = tmp_path / "app-resources.signature"
    older, newer = _entrypoint_class()(), _entrypoint_class()()
    mark_loaded_generation(older, signature_path=signature, generation="gen-1")
    signature.write_text("gen-1\n", encoding="utf-8")
    assert await getattr(older, LOADED_GENERATION_IS_CURRENT)() is True

    mark_loaded_generation(newer, signature_path=signature, generation="gen-2")
    signature.write_text("gen-2\n", encoding="utf-8")
    assert await getattr(older, LOADED_GENERATION_IS_CURRENT)() is False
    assert await getattr(newer, LOADED_GENERATION_IS_CURRENT)() is True


@pytest.mark.asyncio
async def test_every_instance_of_a_generation_shares_its_mark(tmp_path) -> None:
    signature = tmp_path / "app-resources.signature"
    cls = _entrypoint_class()
    mark_loaded_generation(cls(), signature_path=signature, generation="gen-1")
    signature.write_text("gen-1\n", encoding="utf-8")
    assert await getattr(cls(), LOADED_GENERATION_IS_CURRENT)() is True


@pytest.mark.asyncio
async def test_no_signature_yet_is_not_current(tmp_path) -> None:
    instance = _entrypoint_class()()
    mark_loaded_generation(instance, signature_path=tmp_path / "missing", generation="gen-1")
    assert await getattr(instance, LOADED_GENERATION_IS_CURRENT)() is False
