# SPDX-License-Identifier: MIT

"""
Regression tests for the generic ContextVar snapshot and restore.

The snapshot (snapshot._encode_value) stores each value as plain JSON; the
restore (bootstrap._decode_value) read an older packed form and returned
``value.get("data")``. Every dict-valued ContextVar therefore came back as
``None``. In-memory tool execution snapshots and restores in the same process
(ToolSubsystem.prebind_for_in_memory), so the request trace became ``None`` and
every named-service tool call on a chat processor failed in
``request_trace.bind_trace`` with ``TypeError: 'NoneType' object is not iterable``.

The generic snapshot finds ContextVars through ``gc.get_objects()``, and CPython
tracks a ContextVar only when its name or default is a tracked object, so only
dict- or list-default variables are in it (the request trace, Connection Hub's
account scope, comm_ctx's discovery and call context). Those are the ones the
decoding bug turned into ``None``.
"""

import sys
import types
from contextvars import ContextVar, copy_context

import pytest

from kdcube_ai_app.apps.chat.sdk.runtime import bootstrap
from kdcube_ai_app.apps.chat.sdk.runtime import comm_ctx, run_ctx
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import bind_current_request_context
from kdcube_ai_app.apps.chat.sdk.runtime.snapshot import _encode_value, snapshot_all_contextvars
from kdcube_ai_app.apps.utils import request_trace as rt


def _in_fresh_context(fn):
    return copy_context().run(fn)


@pytest.mark.parametrize("value", [None, True, 3, 2.5, "text", [1, "a", None], {"a": {"b": [1, 2]}, "c": None}, {}])
def test_decode_is_the_inverse_of_the_snapshot_encoding(value):
    ok, encoded = _encode_value(value)
    assert ok
    assert bootstrap._decode_value(encoded) == value


def test_a_tuple_is_written_as_a_list():
    ok, encoded = _encode_value({"acct": ("repo:read", "repo:write"), "nested": [("a", 1)]})
    assert ok and encoded == {"acct": ["repo:read", "repo:write"], "nested": [["a", 1]]}


def test_an_in_process_snapshot_and_restore_keeps_the_request_trace():
    """The in-memory tool path: snapshot, restore into the same process, then bind the request context."""

    def run():
        rt.set_trace(request_id="req-1", user_id="u-1")
        stats = bootstrap.restore_all_contextvars(snapshot_all_contextvars())
        assert stats["restored"] >= 1
        assert rt.current_trace() == {"request_id": "req-1", "user_id": "u-1"}
        with bind_current_request_context(None):
            assert rt.current_request_id() == "req-1"

    _in_fresh_context(run)


def test_a_dict_valued_contextvar_from_any_module_is_restored_as_a_dict():
    module = types.ModuleType("cv_restore_probe_dicts")
    module.PROBE_CV = ContextVar("cv_restore_probe_dict_cv", default={})
    sys.modules[module.__name__] = module
    try:
        def run():
            module.PROBE_CV.set({"scope": "acct-1"})
            snapshot = snapshot_all_contextvars()
            module.PROBE_CV.set({"scope": "changed"})
            bootstrap.restore_all_contextvars(snapshot)
            assert module.PROBE_CV.get() == {"scope": "acct-1"}

        _in_fresh_context(run)
    finally:
        sys.modules.pop(module.__name__, None)


def test_contextvars_with_a_dedicated_restore_are_left_to_it():
    """run_ctx and comm_ctx restore their own variables first; the generic restore must not overwrite them."""

    def run():
        run_ctx.OUTDIR_CV.set("/parent/out")
        comm_ctx.NAMED_SERVICE_DISCOVERY_CV.set({"namespaces": ["parent"]})
        snapshot = snapshot_all_contextvars()
        # what the dedicated restores set in the child
        run_ctx.OUTDIR_CV.set("/child/out")
        comm_ctx.NAMED_SERVICE_DISCOVERY_CV.set({"namespaces": ["child"]})
        bootstrap.restore_all_contextvars(snapshot)
        assert run_ctx.OUTDIR_CV.get() == "/child/out"
        assert comm_ctx.NAMED_SERVICE_DISCOVERY_CV.get() == {"namespaces": ["child"]}

    _in_fresh_context(run)


def test_a_delegated_agents_account_scope_survives_an_in_process_restore():
    """Connection Hub stores the scope as {provider: {account: (claims, ...)}}; a dropped
    tuple emptied it, and the broker then denied a grant the user had already given."""
    scope_mod = pytest.importorskip("connection_hub.agent_account_scope")

    def run():
        scope_mod.set_agent_identity(client_id="agent-1", resource="res-1")
        scope_mod.set_agent_account_scope({"github": {"acct-1": ["repo:read"]}})
        bound = scope_mod.account_claim_scope_for("github")
        assert bound == {"acct-1": ("repo:read",)}
        bootstrap.restore_all_contextvars(snapshot_all_contextvars())
        assert scope_mod.account_claim_scope_for("github") == bound
        assert scope_mod.agent_identity() == {"client_id": "agent-1", "resource": "res-1"}

    _in_fresh_context(run)


def test_a_planted_entry_for_a_dedicated_variable_is_skipped():
    """No run_ctx or accounting variable reaches the snapshot today (string or None
    defaults, non-portable values); pin the skip anyway with hand-made entries."""
    from kdcube_ai_app.infra import accounting

    def run():
        run_ctx.OUTDIR_CV.set("/child/out")
        snapshot = {"entries": [
            {"name": "OUTDIR_CV", "module": run_ctx.__name__, "attr": "OUTDIR_CV", "value": "/parent/out"},
        ]}
        accounting_cvs = [n for n, v in vars(accounting).items() if isinstance(v, ContextVar)]
        for attr in accounting_cvs:
            snapshot["entries"].append({"name": attr, "module": accounting.__name__, "attr": attr, "value": {"planted": True}})
        before = {attr: getattr(accounting, attr).get() for attr in accounting_cvs}
        bootstrap.restore_all_contextvars(snapshot)
        assert run_ctx.OUTDIR_CV.get() == "/child/out"
        assert {attr: getattr(accounting, attr).get() for attr in accounting_cvs} == before

    _in_fresh_context(run)
