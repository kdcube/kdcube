"""`kdcube bundle status` keeps each label and its value on one line.

A verifier read "Widget deployment signature:" as empty: at the console's width the 64-character value wrapped onto the
next line. The text output must not wrap, at any width; --json is unchanged.
"""

from io import StringIO

from rich.console import Console

from kdcube_cli.cli import print_bundle_status

SIGNATURE = "f518aa52d32c633f3ae4f90cbe5f8e0439f821f5447307d719ada065a31bddd2"
LONG_PATH = "/bundles/kdcube/deploy/applications/playground/domain-solution/apps/problem-board@1-0"


def _render(status: dict, width: int = 40) -> list[str]:
    out = StringIO()
    print_bundle_status(Console(file=out, width=width, force_terminal=False, color_system=None), status)
    return out.getvalue().splitlines()


def _status(widget):
    return {"bundle_id": "problem-board@1-0", "runtime": {}, "live": {"available": True, "widget": widget, "process": {}}}


def test_the_signature_stays_on_its_label_line_at_a_narrow_width():
    lines = _render(_status({"deployment_signature": SIGNATURE, "source": {"path": LONG_PATH}}))
    assert f"Widget deployment signature: {SIGNATURE}" in lines
    assert f"widget source.path: {LONG_PATH}" in lines


def test_no_published_widget_says_so_without_reading_as_a_failure():
    lines = _render(_status(None), width=200)
    line = next(item for item in lines if item.startswith("Widget publication:"))
    assert "none published" in line and "reload" in line and "UI deploy log" in line
