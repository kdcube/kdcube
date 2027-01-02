from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="runs the workspace Vite config in Node")
def test_missing_scene_source_names_the_setting_to_fix(tmp_path):
    scene = Path(__file__).resolve().parents[1] / "ui" / "scene"
    config = tmp_path / "vite.config.mjs"
    shutil.copyfile(scene / "vite.config.js", config)
    for package, code in {
        "vite": "export const defineConfig = config => config;",
        "@vitejs/plugin-react": "export default () => ({});",
    }.items():
        module = tmp_path / "node_modules" / package
        module.mkdir(parents=True)
        (module / "package.json").write_text('{"exports":"./index.mjs"}', encoding="utf-8")
        (module / "index.mjs").write_text(code, encoding="utf-8")

    run = subprocess.run(["node", str(config)], capture_output=True, text=True, timeout=10)

    assert run.returncode == 1
    assert "Workspace scene source is missing." in run.stderr
    assert "ui.main_view.shared_sources.components_react_scene" in run.stderr
    assert "npm://components-react/src/scene" in run.stderr
    assert "_shared/components-react/scene" in run.stderr
