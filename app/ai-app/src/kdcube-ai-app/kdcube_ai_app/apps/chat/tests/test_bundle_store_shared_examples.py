from pathlib import Path

from kdcube_ai_app.infra.plugin import bundle_store


def _write_example_bundle(root: Path, *, marker: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "entrypoint.py").write_text(f'BUNDLE_ID = "{marker}"\n', encoding="utf-8")
    (root / "skills_descriptor.py").write_text("SKILLS = []\n", encoding="utf-8")


def test_ensure_example_bundle_shared_uses_versioned_path(monkeypatch, tmp_path):
    src = tmp_path / "kdcube.copilot@2026-04-03-19-05"
    shared = tmp_path / "shared"
    _write_example_bundle(src, marker="v1")

    monkeypatch.setattr(bundle_store, "_shared_bundles_root", lambda: shared)
    monkeypatch.setattr(bundle_store, "_is_running_in_docker", lambda: True)
    monkeypatch.setattr(bundle_store, "_shared_example_timestamp_suffix", lambda _now=None: "20260522024112003")
    monkeypatch.setenv("PLATFORM_REF", "2026.3.21.410")

    first = bundle_store._ensure_example_bundle_shared(src)
    second = bundle_store._ensure_example_bundle_shared(src)

    assert first == second
    assert first != src
    assert first.parent == shared
    assert first.name.startswith(f"{src.name}__2026.3.21.410__")
    assert first.name.endswith("__20260522024112003")
    assert (first / ".kdcube-managed-bundle.json").exists()
    assert (first / "entrypoint.py").read_text(encoding="utf-8") == 'BUNDLE_ID = "v1"\n'


def test_ensure_example_bundle_shared_keeps_old_version_when_source_changes(monkeypatch, tmp_path):
    src = tmp_path / "kdcube.copilot@2026-04-03-19-05"
    shared = tmp_path / "shared"
    _write_example_bundle(src, marker="v1")

    monkeypatch.setattr(bundle_store, "_shared_bundles_root", lambda: shared)
    monkeypatch.setattr(bundle_store, "_is_running_in_docker", lambda: True)
    monkeypatch.setattr(bundle_store, "_shared_example_timestamp_suffix", lambda _now=None: "20260522024112003")
    monkeypatch.setenv("PLATFORM_REF", "2026.3.21.410")

    # The source tree is looked at again only after this many seconds.
    monkeypatch.setattr(bundle_store, "EXAMPLE_SHARE_RECHECK_SECONDS", 0.0)

    first = bundle_store._ensure_example_bundle_shared(src)
    _write_example_bundle(src, marker="v2")
    second = bundle_store._ensure_example_bundle_shared(src)

    assert first != second
    assert (first / "entrypoint.py").read_text(encoding="utf-8") == 'BUNDLE_ID = "v1"\n'
    assert (second / "entrypoint.py").read_text(encoding="utf-8") == 'BUNDLE_ID = "v2"\n'


def test_cleanup_old_shared_example_bundles_keeps_active_version(monkeypatch, tmp_path):
    root = tmp_path / "shared"
    old_dir = root / "kdcube.copilot@2026-04-03-19-05__2026.3.20.111__aaaaaaaaaaaa"
    new_dir = root / "kdcube.copilot@2026-04-03-19-05__2026.3.21.410__bbbbbbbbbbbb"
    old_dir.mkdir(parents=True, exist_ok=True)
    new_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "entrypoint.py").write_text("old\n", encoding="utf-8")
    (new_dir / "entrypoint.py").write_text("new\n", encoding="utf-8")
    monkeypatch.setattr(
        bundle_store,
        "get_settings",
        lambda: type(
            "S",
            (),
            {
                "PLATFORM": type(
                    "P",
                    (),
                    {
                        "APPLICATIONS": type(
                            "A",
                            (),
                            {"GIT": type("G", (), {"BUNDLE_GIT_KEEP": 3, "BUNDLE_GIT_TTL_HOURS": 0})()},
                        )()
                    },
                )()
            },
        )(),
    )

    removed = bundle_store.cleanup_old_shared_example_bundles(
        bundle_id="kdcube.copilot@2026-04-03-19-05",
        bundles_root=root,
        keep=1,
        active_paths=[str(new_dir)],
    )

    assert removed == 1
    assert not old_dir.exists()
    assert new_dir.exists()


def test_discover_example_bundle_ids_is_disabled_when_examples_are_disabled(monkeypatch, tmp_path):
    src = tmp_path / "kdcube.copilot@2026-04-03-19-05"
    _write_example_bundle(src, marker="v1")

    monkeypatch.setattr(bundle_store, "_examples_enabled", lambda: False)
    monkeypatch.setattr(bundle_store, "_examples_root", lambda: tmp_path)
    monkeypatch.setattr(
        bundle_store,
        "_ensure_example_bundle_shared",
        lambda _path: (_ for _ in ()).throw(AssertionError("should not materialize example bundle")),
    )

    assert bundle_store._discover_example_bundle_ids() == set()


def test_ensure_example_bundle_shared_falls_back_when_lock_dir_cannot_be_created(monkeypatch, tmp_path):
    src = tmp_path / "kdcube.copilot@2026-04-03-19-05"
    _write_example_bundle(src, marker="v1")

    monkeypatch.setattr(bundle_store, "_is_running_in_docker", lambda: True)
    monkeypatch.setattr(
        bundle_store,
        "_example_bundle_lock_path",
        lambda _bundle_name: (_ for _ in ()).throw(PermissionError("read-only managed bundles root")),
    )

    assert bundle_store._ensure_example_bundle_shared(src) == src
