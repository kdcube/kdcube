import os
import threading
from pathlib import Path

import pytest

from kdcube_cli.descriptor_files import copy_descriptor_file, write_descriptor_text


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes are required")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_write_secret_descriptor_repairs_mode_and_keeps_atomic_temp_private(tmp_path: Path):
    target = tmp_path / "secrets.yaml"
    target.write_text("platform:\n  services: {}\n", encoding="utf-8")
    target.chmod(0o644)

    write_descriptor_text(target, "platform:\n  services:\n    demo: value\n")

    assert _mode(target) == 0o600
    assert target.read_text(encoding="utf-8") == (
        "platform:\n  services:\n    demo: value\n"
    )
    assert list(tmp_path.glob(".secrets.yaml.tmp-*")) == []


def test_copy_bundle_secret_descriptor_creates_owner_only_target(tmp_path: Path):
    source = tmp_path / "source.yaml"
    source.write_text("bundles:\n  items: []\n", encoding="utf-8")
    target = tmp_path / "bundles.secrets.yaml"

    copy_descriptor_file(source, target)

    assert _mode(target) == 0o600
    assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("by_copy", [False, True], ids=["written", "copied"])
def test_a_reader_never_finds_half_a_file_while_it_is_replaced(tmp_path: Path, by_copy: bool):
    live = tmp_path / "bundles.yaml"
    texts = {name: name * 400_000 + "\n" for name in ("a", "b")}
    for name, text in texts.items():
        (tmp_path / f"{name}.yaml").write_text(text, encoding="utf-8")
    write_descriptor_text(live, texts["a"])
    whole, broken, done = set(texts.values()), [], threading.Event()

    def read_all_the_time():
        while not done.is_set():
            if (found := live.read_text(encoding="utf-8")) not in whole:
                broken.append(len(found))

    reader = threading.Thread(target=read_all_the_time)
    reader.start()
    try:
        for turn in range(40):
            name = "ab"[turn % 2]
            if by_copy:
                copy_descriptor_file(tmp_path / f"{name}.yaml", live)
            else:
                write_descriptor_text(live, texts[name])
    finally:
        done.set()
        reader.join()

    assert broken == []
    assert list(tmp_path.glob(".*")) == []


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o664])
def test_a_replaced_file_keeps_its_rights_and_owner(tmp_path: Path, mode: int):
    live = tmp_path / "assembly.yaml"
    live.write_text("old", encoding="utf-8")
    live.chmod(mode)
    before = live.stat()

    write_descriptor_text(live, "new")

    after = live.stat()
    assert live.read_text(encoding="utf-8") == "new"
    assert (after.st_mode, after.st_uid, after.st_gid) == (before.st_mode, before.st_uid, before.st_gid)


def test_a_new_file_gets_the_usual_rights_and_a_link_stays_a_link(tmp_path: Path):
    usual = tmp_path / "usual"
    usual.write_text("", encoding="utf-8")
    kept = tmp_path / "elsewhere" / "gateway.yaml"
    write_descriptor_text(kept, "old")
    assert _mode(kept) == _mode(usual)
    link = tmp_path / "gateway.yaml"
    link.symlink_to(kept)

    write_descriptor_text(link, "new")

    assert link.is_symlink() and kept.read_text(encoding="utf-8") == "new"


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 0)() == 0, reason="root may write everywhere")
def test_a_file_in_a_folder_the_user_may_not_change_is_written_in_place(tmp_path: Path):
    folder = tmp_path / "config"
    live = folder / "economics.yaml"
    write_descriptor_text(live, "old")
    folder.chmod(0o500)
    try:
        write_descriptor_text(live, "new")
    finally:
        folder.chmod(0o700)
    assert live.read_text(encoding="utf-8") == "new"
