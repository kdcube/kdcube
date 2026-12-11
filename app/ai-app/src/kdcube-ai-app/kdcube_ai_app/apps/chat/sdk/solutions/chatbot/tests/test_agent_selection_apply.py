# SPDX-License-Identifier: MIT

"""BaseWorkflow.apply_user_agent_selection: live Card narrowing + preferences."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

import kdcube_ai_app.apps.chat.sdk.runtime.agent_capability_control as agent_capability_control
import kdcube_ai_app.apps.chat.sdk.solutions.user_settings as user_settings_module
from kdcube_ai_app.apps.chat.sdk.runtime.skill_config import AgentSkillConfig
from kdcube_ai_app.apps.chat.sdk.runtime.tool_config import AgentToolConfig
from kdcube_ai_app.apps.chat.sdk.solutions.user_settings import agent_selection_key
from kdcube_ai_app.apps.chat.sdk.solutions.chatbot.base_workflow import (
    BaseWorkflow,
    _instruction_profile_runtime_options,
)
from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
    denied_named_service_namespaces,
    set_denied_named_service_namespaces,
)


class _Logger:
    def __init__(self):
        self.lines = []

    def log(self, message, level=None, **kwargs):
        self.lines.append((level, str(message)))


class _FakeConnection:
    def __init__(self, rows):
        self._rows = rows

    async def fetchrow(self, sql, *args):
        return self._rows.get((args[0], args[1], args[2]))

    async def execute(self, sql, *args):
        return None


class _FakeAcquire:
    def __init__(self, con):
        self._con = con

    async def __aenter__(self):
        return self._con

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, rows=None):
        self._con = _FakeConnection(rows or {})

    def acquire(self):
        return _FakeAcquire(self._con)


class _BrokenPool:
    def acquire(self):
        raise RuntimeError("db down")


def _workflow_stub(*, pg_pool, user_id="u1", bundle_id="bundle@1-0", agent_id="main", bundle_props=None):
    stub = SimpleNamespace()
    stub.pg_pool = pg_pool
    stub.logger = _Logger()
    stub.bundle_props = dict(bundle_props or {})
    stub.runtime_ctx = SimpleNamespace(
        tenant="acme",
        project="demo",
        user_id=user_id,
        bundle_id=bundle_id,
        agent_id=agent_id,
        conversation_id="conv-1",
        cold_turn_marker=None,
    )
    # Cold-cache governance collaborators: no loaded timeline in unit stubs
    # (reads as a fresh/cold conversation), warmness helper bound explicitly.
    stub.ctx_browser = SimpleNamespace(timeline=None)
    stub._conversation_cache_is_warm = lambda timeline: False
    return stub


def _tool_cfg() -> AgentToolConfig:
    return AgentToolConfig(
        tool_specs=[{"alias": "gmail", "module": "missing.gmail_mod", "use_sk": True}],
        allowed_plugins=["io_tools", "gmail"],
        allowed_tool_names_by_alias={"io_tools": ["tool_call"], "gmail": ["search_gmail"]},
    )


def _gmail_props() -> dict:
    return {
        "surfaces": {
            "as_consumer": {
                "agents": {
                    "main": {
                        "tools": [
                            {
                                "name": "io",
                                "kind": "python",
                                "module": "missing.io_mod",
                                "alias": "io_tools",
                                "allowed": ["tool_call"],
                            },
                            {
                                "name": "gmail",
                                "kind": "python",
                                "module": "missing.gmail_mod",
                                "alias": "gmail",
                                "allowed": ["search_gmail"],
                            },
                        ]
                    }
                }
            }
        }
    }


def _selection_row(disabled) -> dict:
    return {
        "value_json": json.dumps({"schema_version": 1, "disabled": disabled}),
        "created_at": "",
        "updated_at": "",
    }


@pytest.fixture(autouse=True)
def _reset_namespace_deny():
    set_denied_named_service_namespaces(None)
    yield
    set_denied_named_service_namespaces(None)


@pytest.fixture(autouse=True)
def _legacy_selection_as_card_projection(monkeypatch):
    """Keep selection/cache tests focused while Card behavior has its own suite."""

    async def _sync(_entrypoint, *, initial_disabled=None, **_kwargs):
        return {
            "authority": {"test_disabled": {}},
            "projection": {"test_disabled": dict(initial_disabled or {})},
        }

    def _disabled(_catalog, projection):
        return dict(projection.get("test_disabled") or {})

    def _conversation_projection(
        _control_authority,
        card_projection,
        _conversation_selection,
    ):
        return card_projection, card_projection

    monkeypatch.setattr(agent_capability_control, "sync_agent_capability_projection", _sync)
    monkeypatch.setattr(agent_capability_control, "disabled_from_projection", _disabled)
    monkeypatch.setattr(
        agent_capability_control,
        "conversation_capability_projections",
        _conversation_projection,
    )
    monkeypatch.setattr(
        agent_capability_control,
        "capability_preferences_from_projection",
        lambda _catalog, _projection: {"model": None, "instructions": None},
    )


@pytest.mark.asyncio
async def test_absent_row_returns_configs_unchanged():
    stub = _workflow_stub(pg_pool=_FakePool())
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)
    assert out_tools is tool_cfg
    assert out_skills is skill_cfg


@pytest.mark.asyncio
async def test_conversation_store_error_closes_selectable_capabilities(monkeypatch):
    stub = _workflow_stub(pg_pool=_BrokenPool(), bundle_props=_gmail_props())
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()

    async def _sync(*_args, **_kwargs):
        return {
            "authority": {"test_disabled": {}},
            "projection": {"test_disabled": {"tools": {"gmail": True}}},
        }

    monkeypatch.setattr(agent_capability_control, "sync_agent_capability_projection", _sync)
    monkeypatch.setattr(
        agent_capability_control,
        "deny_all_capabilities",
        lambda **_kwargs: {"tools": {"gmail": True}},
    )
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)
    assert "gmail" not in out_tools.allowed_plugins
    assert "io_tools" in out_tools.allowed_plugins
    assert out_skills is skill_cfg
    assert any("conversation projection unavailable" in line for _, line in stub.logger.lines)


@pytest.mark.asyncio
async def test_missing_conversation_store_closes_selectable_capabilities(monkeypatch):
    stub = _workflow_stub(pg_pool=None, bundle_props=_gmail_props())
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()

    async def _sync(*_args, **_kwargs):
        return {
            "authority": {"test_disabled": {}},
            "projection": {"test_disabled": {}},
        }

    monkeypatch.setattr(agent_capability_control, "sync_agent_capability_projection", _sync)
    monkeypatch.setattr(
        agent_capability_control,
        "deny_all_capabilities",
        lambda **_kwargs: {"tools": {"gmail": True}},
    )
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(
        stub,
        tool_cfg,
        skill_cfg,
    )

    assert "gmail" not in out_tools.allowed_plugins
    assert "io_tools" in out_tools.allowed_plugins
    assert out_skills is skill_cfg


@pytest.mark.asyncio
async def test_preference_materialization_failure_keeps_capability_narrowing(monkeypatch):
    class _PreferenceStore:
        reads = 0

        def __init__(self, **_kwargs):
            pass

        async def get_legacy_capability_seed(self, **_kwargs):
            return {"tools": {"gmail": True}}

        async def get_selection(self, **_kwargs):
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("preference materialization unavailable")
            return {"schema_version": 1}

    class _CapabilityStore:
        def __init__(self, **_kwargs):
            pass

        async def get_selection(self, **_kwargs):
            return {"base_projection": {}, "projection": {}}

    monkeypatch.setattr(user_settings_module, "UserAgentSelectionStore", _PreferenceStore)
    monkeypatch.setattr(
        user_settings_module,
        "ConversationCapabilitySelectionStore",
        _CapabilityStore,
    )
    stub = _workflow_stub(pg_pool=object(), bundle_props=_gmail_props())

    out_tools, _out_skills = await BaseWorkflow.apply_user_agent_selection(
        stub,
        _tool_cfg(),
        AgentSkillConfig(),
    )

    assert "gmail" not in out_tools.allowed_plugins
    assert any("preference materialization unavailable" in line for _, line in stub.logger.lines)


@pytest.mark.asyncio
async def test_turn_materialization_records_agent_card_revision(monkeypatch):
    calls = []

    class _CapabilityStore:
        def __init__(self, **_kwargs):
            pass

        async def get_selection(self, **kwargs):
            calls.append(kwargs)
            projection = copy.deepcopy(kwargs["base_projection"])
            return {
                "base_projection": projection,
                "base_card_revision": kwargs["base_card_revision"],
                "projection": projection,
            }

    async def _sync(*_args, **_kwargs):
        return {
            "authority": {"test_disabled": {}},
            "projection": {"test_disabled": {}},
            "card": {"card_revision": 9},
        }

    monkeypatch.setattr(
        user_settings_module,
        "ConversationCapabilitySelectionStore",
        _CapabilityStore,
    )
    monkeypatch.setattr(
        agent_capability_control,
        "sync_agent_capability_projection",
        _sync,
    )

    await BaseWorkflow.apply_user_agent_selection(
        _workflow_stub(pg_pool=_FakePool()),
        _tool_cfg(),
        AgentSkillConfig(),
    )

    assert calls[0]["base_card_revision"] == 9


@pytest.mark.asyncio
async def test_missing_preference_pool_still_resolves_the_card():
    stub = _workflow_stub(pg_pool=None)
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)
    assert out_tools is tool_cfg
    assert out_skills is skill_cfg


@pytest.mark.asyncio
async def test_unavailable_card_closes_selectable_tools(monkeypatch):
    stub = _workflow_stub(pg_pool=None, bundle_props=_gmail_props())

    async def _unavailable(*_args, **_kwargs):
        raise RuntimeError("card unavailable")

    monkeypatch.setattr(
        agent_capability_control,
        "sync_agent_capability_projection",
        _unavailable,
    )
    monkeypatch.setattr(
        agent_capability_control,
        "deny_all_capabilities",
        lambda **_kwargs: {"tools": {"gmail": True}},
    )

    out_tools, _out_skills = await BaseWorkflow.apply_user_agent_selection(
        stub,
        _tool_cfg(),
        AgentSkillConfig(),
    )

    assert "gmail" not in out_tools.allowed_plugins
    assert "io_tools" in out_tools.allowed_plugins


@pytest.mark.asyncio
async def test_each_turn_uses_the_current_card_projection(monkeypatch):
    stub = _workflow_stub(pg_pool=_FakePool(), bundle_props=_gmail_props())
    projections = iter(({}, {"tools": {"gmail": True}}))

    async def _sync(*_args, **_kwargs):
        return {
            "authority": {"test_disabled": {}},
            "projection": {"test_disabled": next(projections)},
        }

    monkeypatch.setattr(agent_capability_control, "sync_agent_capability_projection", _sync)

    first, _ = await BaseWorkflow.apply_user_agent_selection(
        stub,
        _tool_cfg(),
        AgentSkillConfig(),
    )
    second, _ = await BaseWorkflow.apply_user_agent_selection(
        stub,
        _tool_cfg(),
        AgentSkillConfig(),
    )

    assert "gmail" in first.allowed_plugins
    assert "gmail" not in second.allowed_plugins


@pytest.mark.asyncio
async def test_saved_selection_narrows_and_sets_namespace_deny():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row(
            {
                "tools": {"gmail": True},
                "named_services": {"task": True},
                "skills": ["public.web_search"],
            }
        ),
    }
    stub = _workflow_stub(pg_pool=_FakePool(rows))
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig(agents_config={})

    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)

    assert "gmail" not in out_tools.allowed_plugins
    assert "io_tools" in out_tools.allowed_plugins  # system group immune
    assert out_skills.agents_config["*"]["disabled"] == ["public.web_search"]
    assert denied_named_service_namespaces() == frozenset({"task"})
    assert any("agent_selection.applied" in line for _, line in stub.logger.lines)


@pytest.mark.asyncio
async def test_the_turn_records_what_the_conversation_started_without(monkeypatch):
    """The refusal's wording ("not enabled in this conversation" against "you
    have turned off") reads which denials the conversation inherited from its
    starting value. The turn binds them from the conversation's base, beside
    the deny-set, and resets them on the next turn."""
    from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers.client_tools import (
        inherited_denied_named_service_entries,
        inherited_named_service_namespace_denied,
    )

    base = {"test_disabled": {"named_services": {"task": ["object.get"], "cnv": True}}}
    current = {"test_disabled": {"named_services": {"task": ["object.get", "object.search"], "cnv": True}}}
    monkeypatch.setattr(
        agent_capability_control,
        "conversation_capability_projections",
        lambda _authority, _card, _selection: (base, current),
    )
    stub = _workflow_stub(pg_pool=_FakePool())
    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())

    assert inherited_denied_named_service_entries("task") == frozenset({"object.get"})
    assert inherited_named_service_namespace_denied("cnv") is True

    monkeypatch.setattr(
        agent_capability_control,
        "conversation_capability_projections",
        lambda _authority, card, _selection: (card, card),
    )
    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())
    assert inherited_denied_named_service_entries("task") == frozenset()
    assert inherited_named_service_namespace_denied("cnv") is False


@pytest.mark.asyncio
async def test_apply_resets_stale_namespace_deny():
    set_denied_named_service_namespaces({"mem"})
    stub = _workflow_stub(pg_pool=_FakePool())
    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())
    assert denied_named_service_namespaces() == frozenset()


@pytest.mark.asyncio
async def test_disabling_memory_namespace_clears_preloaded_hotset():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row(
            {"named_services": {"mem": True}}
        ),
    }
    stub = _workflow_stub(pg_pool=_FakePool(rows))
    stub.runtime_ctx.memory_hotset = [{"text": "must not leak into this turn"}]
    stub.runtime_ctx.memory_hotset_error = "stale"

    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())

    assert denied_named_service_namespaces() == frozenset({"mem"})
    assert stub.runtime_ctx.memory_hotset == []
    assert stub.runtime_ctx.memory_hotset_error is None


def test_instruction_profile_runtime_options_make_extra_lite_single_action():
    tools, skills, mode = _instruction_profile_runtime_options(
        {
            "include_tool_catalog": True,
            "include_skill_gallery": False,
            "multi_action_mode": "off",
        },
        applied=True,
        include_tool_catalog=None,
        include_skill_gallery=None,
        configured_multi_action_mode="safe_fanout",
    )
    assert tools is True
    assert skills is False
    assert mode == "off"


def test_instruction_profile_does_not_override_explicit_catalog_arguments():
    tools, skills, mode = _instruction_profile_runtime_options(
        {
            "include_tool_catalog": False,
            "include_skill_gallery": False,
            "multi_action_mode": "off",
        },
        applied=True,
        include_tool_catalog=True,
        include_skill_gallery=True,
        configured_multi_action_mode="safe_fanout",
    )
    assert tools is True
    assert skills is True
    assert mode == "off"


# ── per-user model pick → strong decision role override ──────────────────────

from kdcube_ai_app.apps.chat.sdk.runtime.agent_inventory import (  # noqa: E402
    USER_MODEL_TARGET_ROLE,
)

_MODEL_PROPS = {
    "react": {
        "default_agent": {
            "supported_models": [
                {"model": "claude-sonnet-4-6", "provider": "anthropic", "label": "Sonnet 4.6"},
                {"model": "claude-haiku-4-5-20251001", "provider": "anthropic", "label": "Haiku 4.5"},
                {
                    "model": "qwen3:8b",
                    "provider": "custom",
                    "label": "Qwen3 8B",
                    "num_ctx": 40960,
                },
            ],
        },
    },
    "role_models": {
        USER_MODEL_TARGET_ROLE: {"provider": "anthropic", "model": "claude-sonnet-4-6"},
    },
}


def _selection_row_with_model(model, disabled=None) -> dict:
    return {
        "value_json": json.dumps({"schema_version": 1, "disabled": disabled or {}, "model": model}),
        "created_at": "",
        "updated_at": "",
    }


def _model_stub(rows):
    stub = _workflow_stub(pg_pool=_FakePool(rows), bundle_props=_MODEL_PROPS)
    stub.runtime_ctx.agent_role_models = {"seeded": {"provider": "x", "model": "y"}}
    return stub


@pytest.mark.asyncio
async def test_model_pick_overrides_strong_decision_role():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row_with_model(
            {"provider": "anthropic", "model": "claude-haiku-4-5-20251001"},
        ),
    }
    stub = _model_stub(rows)
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)

    # Configs untouched (no deny-list), yet the role override landed on the
    # channel the ReAct runtimes bind into the request role_models.
    assert out_tools is tool_cfg and out_skills is skill_cfg
    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE] == {
        "provider": "anthropic", "model": "claude-haiku-4-5-20251001",
    }
    assert any("agent_selection.applied" in line for _, line in stub.logger.lines)


@pytest.mark.asyncio
async def test_model_pick_carries_current_admin_context_window_to_runtime():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row_with_model(
            {"provider": "custom", "model": "qwen3:8b", "num_ctx": 1},
        ),
    }
    stub = _model_stub(rows)

    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())

    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE] == {
        "provider": "custom",
        "model": "qwen3:8b",
        "num_ctx": 40960,
    }


@pytest.mark.asyncio
async def test_stale_model_pick_falls_back_to_configured_default():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row_with_model(
            {"provider": "anthropic", "model": "claude-3-retired"},
        ),
    }
    stub = _model_stub(rows)
    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())
    # Rebased from config; the stale pick added no override (and the stale
    # seeded map from a previous turn is gone).
    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE] == {
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
    }
    assert "seeded" not in stub.runtime_ctx.agent_role_models


@pytest.mark.asyncio
async def test_no_pick_resets_agent_role_models_to_config_base():
    stub = _model_stub({})
    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())
    assert stub.runtime_ctx.agent_role_models == {
        USER_MODEL_TARGET_ROLE: {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        },
    }


@pytest.mark.asyncio
async def test_agent_card_model_and_instructions_are_runtime_defaults(monkeypatch):
    props = copy.deepcopy(_MODEL_PROPS)
    props["react"]["default_agent"]["instruction_profiles"] = {
        "default": "full",
        "options": [
            {"id": "full", "label": "Full"},
            {"id": "lite", "label": "Lite", "body": "Keep it concise."},
        ],
    }
    stub = _workflow_stub(pg_pool=_FakePool(), bundle_props=props)
    monkeypatch.setattr(
        agent_capability_control,
        "capability_preferences_from_projection",
        lambda _catalog, _projection: {
            "model": {
                "provider": "anthropic",
                "model": "claude-haiku-4-5-20251001",
            },
            "instructions": "lite",
        },
    )

    await BaseWorkflow.apply_user_agent_selection(
        stub,
        _tool_cfg(),
        AgentSkillConfig(),
    )

    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE] == {
        "provider": "anthropic",
        "model": "claude-haiku-4-5-20251001",
    }
    assert stub.runtime_ctx.agent_instruction_profile == {
        "id": "lite",
        "label": "Lite",
        "body": "Keep it concise.",
    }


@pytest.mark.asyncio
async def test_configured_default_uses_its_current_picker_context_window():
    props = copy.deepcopy(_MODEL_PROPS)
    props["role_models"][USER_MODEL_TARGET_ROLE] = {
        "provider": "custom",
        "model": "qwen3:8b",
    }
    stub = _workflow_stub(pg_pool=_FakePool(), bundle_props=props)

    await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())

    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE] == {
        "provider": "custom",
        "model": "qwen3:8b",
        "num_ctx": 40960,
    }


@pytest.mark.asyncio
async def test_model_pick_applies_alongside_deny_list():
    rows = {
        ("u1", "bundle@1-0", agent_selection_key("main")): _selection_row_with_model(
            {"provider": "anthropic", "model": "claude-haiku-4-5-20251001"},
            disabled={"tools": {"gmail": True}},
        ),
    }
    stub = _model_stub(rows)
    out_tools, _ = await BaseWorkflow.apply_user_agent_selection(stub, _tool_cfg(), AgentSkillConfig())
    assert "gmail" not in out_tools.allowed_plugins
    assert stub.runtime_ctx.agent_role_models[USER_MODEL_TARGET_ROLE]["model"] == "claude-haiku-4-5-20251001"


@pytest.mark.asyncio
async def test_model_store_error_restores_the_configured_role():
    stub = _workflow_stub(pg_pool=_BrokenPool(), bundle_props=_MODEL_PROPS)
    stub.runtime_ctx.agent_role_models = {"seeded": {"provider": "x", "model": "y"}}
    tool_cfg, skill_cfg = _tool_cfg(), AgentSkillConfig()
    out_tools, out_skills = await BaseWorkflow.apply_user_agent_selection(stub, tool_cfg, skill_cfg)
    assert out_tools is tool_cfg and out_skills is skill_cfg
    assert stub.runtime_ctx.agent_role_models == {
        USER_MODEL_TARGET_ROLE: {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        }
    }
