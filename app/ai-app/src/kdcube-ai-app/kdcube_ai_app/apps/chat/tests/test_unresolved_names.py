"""Every name a platform function reads is bound somewhere it can see.

A name read in a function that is bound neither in that function, in an enclosing function, at module level,
nor in builtins raises NameError when the line runs. Inside a service lifespan that means the service never
starts (chat-proc, kdcube main 79d1152d: ``redis=redis_async`` after the local alias was removed); inside a
``try`` it fails silently. The check uses the interpreter's own symbol tables (``symtable``), so enclosing
scopes, comprehensions and class bodies resolve exactly as at run time, with no third-party linter.
"""
from __future__ import annotations

import builtins
import symtable
from pathlib import Path

import pytest

SDK = Path(__file__).resolve().parents[3]  # .../kdcube_ai_app
MODULE_DUNDERS = {"__file__", "__name__", "__builtins__", "__spec__", "__loader__", "__package__", "__path__",
                  "__doc__", "__annotations__"}

# Findings that existed before this check, each listed for its own fix. A finding not listed here fails the
# test, and so does a listed one that no longer occurs (remove it from this list in the same change).
KNOWN = {
    ("apps/chat/ingress/resources/resources.py", "chatbot_content_by_rn", "_pick_namespace_exists"),
    ("apps/chat/sdk/solutions/react/v2/runtime.py", "_run_cancellable_phase", "blocks"),
    ("apps/chat/sdk/solutions/react/v2/runtime.py", "_run_cancellable_phase", "event"),
    ("apps/chat/sdk/solutions/react/v3/runtime.py", "_run_cancellable_phase", "blocks"),
    ("apps/chat/sdk/solutions/react/v3/runtime.py", "_run_cancellable_phase", "event"),
    ("apps/knowledge_base/api/web_app.py", "lifespan", "allowed_origins"),
    ("infra/service_hub/inventory.py", "stream_model_text_old", "logger"),
    ("tools/adaptive_extract.py", "<module>", "<syntax error>"),
}


def unresolved_names(source: str, filename: str) -> set[tuple[str, str]]:
    """(function, name) pairs for every name a function reads that nothing it can see binds."""
    top = symtable.symtable(source, filename, "exec")
    module = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported()}
    found: set[tuple[str, str]] = set()

    def walk(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            name = symbol.get_name()
            if (table.get_type() != "module" and symbol.is_referenced() and symbol.is_global()
                    and not symbol.is_declared_global() and name not in module and name not in MODULE_DUNDERS
                    and not hasattr(builtins, name)):
                found.add((table.get_name(), name))
        for child in table.get_children():
            walk(child)

    walk(top)
    return found


def platform_findings() -> set[tuple[str, str, str]]:
    findings: set[tuple[str, str, str]] = set()
    for path in sorted(SDK.rglob("*.py")):
        relative = path.relative_to(SDK).as_posix()
        if "/tests/" in f"/{relative}" or path.name.startswith("test_") or path.name == "conftest.py":
            continue
        try:
            names = unresolved_names(path.read_text(encoding="utf-8"), str(path))
        except SyntaxError:
            findings.add((relative, "<module>", "<syntax error>"))
            continue
        findings.update((relative, function, name) for function, name in names)
    return findings


@pytest.mark.parametrize("component", ["proc", "ingress"])
def test_service_lifespans_bind_every_name_they_read(component):
    """chat-proc and chat-ingress start through their lifespan; an unbound name there stops the service."""
    path = SDK / "apps" / "chat" / component / "web_app.py"
    assert unresolved_names(path.read_text(encoding="utf-8"), str(path)) == set()


def test_the_check_finds_the_redis_async_crash():
    """The shape that took chat-proc down: a lifespan alias removed while later lines still read it."""
    source = (
        "async def lifespan(app):\n"
        "    try:\n"
        "        health = app.state.redis_health\n"
        "        lifecycle = make(redis=redis_async)\n"
        "    finally:\n"
        "        pass\n"
        "def make(**kw):\n"
        "    return kw\n"
    )
    assert unresolved_names(source, "web_app.py") == {("lifespan", "redis_async")}
    restored = source.replace("        health =", "        redis_async = app.state.redis_async\n        health =")
    assert unresolved_names(restored, "web_app.py") == set()


def test_enclosing_scopes_comprehensions_and_dunders_resolve():
    source = (
        "import os\n"
        "def outer(items):\n"
        "    prefix = os.sep\n"
        "    def inner():\n"
        "        return [prefix + str(i) for i in items], __file__\n"
        "    return inner\n"
    )
    assert unresolved_names(source, "m.py") == set()


def test_platform_modules_have_no_new_unresolved_names():
    findings = platform_findings()
    assert findings - KNOWN == set(), "new unresolved names (NameError when the line runs)"
    assert KNOWN - findings == set(), "listed findings that no longer occur: remove them from KNOWN"
