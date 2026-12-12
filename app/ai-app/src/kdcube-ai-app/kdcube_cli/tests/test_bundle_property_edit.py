import os
import sys

import pytest
import yaml

from kdcube_cli import cli


DESCRIPTOR = """# Deployment notes
bundles:
  version: '1'
  items:
    - id: board
      config:
        agent_terminal:
          room_agents: '[]' # Agent selection
          transport: "durable"
      module: entrypoint
    # Another app
    - id: other
      config: { marker: 'unchanged' }
"""


def _run_cli(monkeypatch, workdir, *args):
    monkeypatch.setattr(sys, "argv", ["kdcube", "bundle", "board", "--workdir", str(workdir), *args])
    cli.main()


def test_config_preview_and_write_preserve_unrelated_lines(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "bundles.yaml"
    path.write_text(DESCRIPTOR)
    args = ("--set-config", "agent_terminal.room_agents", '["agent-one", "agent-two"]')

    _run_cli(monkeypatch, tmp_path, "--dry-run", *args)

    output = capsys.readouterr().out
    assert "-          room_agents: '[]' # Agent selection\n" in output
    assert "+          room_agents: [agent-one, agent-two] # Agent selection\n" in output
    assert path.read_text() == DESCRIPTOR

    _run_cli(monkeypatch, tmp_path, *args)
    assert path.read_text() == DESCRIPTOR.replace("'[]'", "[agent-one, agent-two]")

    _run_cli(monkeypatch, tmp_path, "--set-config", "options", "{enabled: true, retry: 3}")
    assert yaml.safe_load(path.read_text())["bundles"]["items"][0]["config"]["options"] == {
        "enabled": True,
        "retry": 3,
    }

    _run_cli(monkeypatch, tmp_path, "--del-config", "options")
    assert path.read_text() == DESCRIPTOR.replace("'[]'", "[agent-one, agent-two]")


def test_secret_edit_preserves_other_entries_and_has_no_diff_preview(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config"
    config.mkdir()
    (config / "bundles.yaml").write_text(DESCRIPTOR)
    path = config / "bundles.secrets.yaml"
    original = DESCRIPTOR.replace("config:", "secrets:")
    path.write_text(original)
    args = ("--set-secret", "agent_terminal.transport", "opaque-sample-value")

    with pytest.raises(SystemExit, match="previews standalone"):
        _run_cli(monkeypatch, tmp_path, "--dry-run", *args)
    assert path.read_text() == original

    _run_cli(monkeypatch, tmp_path, *args)
    assert path.read_text() == original.replace('"durable"', "opaque-sample-value")
    assert "opaque-sample-value" not in capsys.readouterr().out
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
