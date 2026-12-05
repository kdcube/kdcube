"""A canvas save must keep the rest of the manifest: the active board, and each board's own flags.

Before the fix, _manifest_update rebuilt the manifest from its "canvases" alone and rebuilt the saved board's entry,
so every save cleared the user's active board and un-archived an archived board."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasStore
from kdcube_ai_app.storage.observed_file_locks import observed_file_lock


class ManifestKeptOnSave(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        settings = SimpleNamespace(STORAGE_PATH=f"file://{self.tmp.name}/artifacts")  # a local store, no deployment
        with mock.patch("kdcube_ai_app.apps.chat.sdk.storage.ai_bundle_storage.get_settings", return_value=settings):
            self.store = CanvasStore(tenant="t", project="p", bundle_id="b", user_id="u", storage_root=self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, name: str) -> None:
        canvas_id = self.store.canvas_id(canvas_name=name)
        self.store.write_document(canvas={"cards": []}, canvas_id=canvas_id, canvas_name=name)

    def manifest(self) -> dict:
        return self.store._read_json(self.store.manifest_relpath())[1]

    def test_a_save_keeps_the_active_board(self):
        self.save("main")
        self.save("work")
        self.store.set_active_canvas(canvas_name="work")
        self.save("main")  # a save of another board
        self.assertEqual(self.store.active_canvas_name(), "work")

    def test_a_save_keeps_the_board_archived(self):
        self.save("old")
        self.store.archive_canvas(canvas_name="old")
        self.save("old")
        entry = next(e for e in self.manifest()["canvases"].values() if e.get("canvas_name") == "old")
        self.assertTrue(entry.get("archived"))

    def test_a_save_still_records_the_new_revision(self):
        self.save("main")
        first = next(iter(self.manifest()["canvases"].values()))["latest_revision"]
        self.save("main")
        second = next(iter(self.manifest()["canvases"].values()))["latest_revision"]
        self.assertGreaterEqual(second, first)

    def test_a_delete_removes_the_board_and_reports_ok(self):
        self.save("gone")
        self.assertTrue(self.store.delete_canvas(canvas_name="gone")["ok"])
        self.assertFalse(any(e.get("canvas_name") == "gone" for e in self.manifest()["canvases"].values()))
        again = self.store.delete_canvas(canvas_name="gone")  # F1: "not found" is a result, not an error status,
        self.assertEqual((again["ok"], again["error"]), (False, "canvas not found"))  # so callers must read ok


    def test_a_delete_during_a_save_waits_and_the_board_ends_deleted(self):
        # Two writers: a save in progress (it holds the board's lock, as the store's write path does) and a delete.
        # The delete must wait for the save to finish, then remove the board; it must not run first and be undone by
        # the save's manifest update.
        self.save("save-then-delete")
        canvas_id = self.store.canvas_id(canvas_name="save-then-delete")
        outcome = {}
        with observed_file_lock(lock_path=self.store.lock_path(canvas_id=canvas_id), resource_id="test",
                                operation="test.save", wait_seconds=5):
            deleter = threading.Thread(target=lambda: outcome.update(self.store.delete_canvas(canvas_name="save-then-delete")))
            deleter.start()
            time.sleep(0.5)
            self.assertTrue(deleter.is_alive())  # waiting for the save
            self.store.write_document(canvas={"cards": []}, canvas_id=canvas_id, canvas_name="save-then-delete")  # the save lands
        deleter.join(5)
        self.assertTrue(outcome.get("ok"))
        self.assertFalse(any(e.get("canvas_name") == "save-then-delete" for e in self.manifest()["canvases"].values()))


    def pin(self, name: str, text: str) -> dict:
        canvas_id = self.store.canvas_id(canvas_name=name)
        return self.store.patch(canvas_name=name, canvas_id=canvas_id, actor="test",
                                patch={"operations": [{"op": "new_card", "card": {"kind": "text", "text": text}}]})

    def texts(self, name: str) -> tuple[bool, list[str], int]:
        canvas_id = self.store.canvas_id(canvas_name=name)
        found, doc = self.store.read_document(canvas_id=canvas_id, canvas_name=name)
        return found, [str(c.get("text") or "") for c in doc.get("cards") or []], int(doc.get("revision") or 0)

    def test_a_delete_purges_the_board_and_a_later_pin_starts_fresh(self):
        # The deleted board must not come back with its old pins on the next pin to that name.
        self.pin("x", "old pin")
        self.assertTrue(self.store.delete_canvas(canvas_name="x")["ok"])
        found, _, _ = self.texts("x")
        self.assertFalse(found)  # the document is gone, not only the list entry
        self.pin("x", "new pin")
        found, texts, revision = self.texts("x")
        self.assertTrue(found)
        self.assertEqual([t for t in texts if t], ["new pin"])
        self.assertEqual(revision, 1)


    def test_a_failed_purge_is_not_success_and_the_next_pin_starts_fresh(self):
        self.pin("y", "old pin")
        original = self.store.artifacts.delete

        def failing(key):
            if key.endswith("/"):
                raise OSError("simulated purge failure")
            return original(key)
        self.store.artifacts.delete = failing
        try:
            result = self.store.delete_canvas(canvas_name="y")
        finally:
            self.store.artifacts.delete = original
        self.assertFalse(result["ok"])
        self.assertIn("not purged", result["error"])
        self.pin("y", "new pin")  # the leftover document of the deleted board is not continued
        _, texts, revision = self.texts("y")
        self.assertEqual([t for t in texts if t], ["new pin"])
        self.assertEqual(revision, 1)

    def orphaned(self) -> list[str]:
        return self.store._walk_files(self.store.orphaned_relpath()) if self.store.artifacts.exists(
            self.store.orphaned_relpath() + "/") else []

    def drop_from_list(self, name: str) -> None:
        # Leaves the board's files but no list entry and no delete mark: what an earlier unserialised write left
        # (a live board dropped from the list), or a delete by an earlier version that never purged.
        self.store._mutate_manifest(lambda m: m["canvases"].pop(self.store.canvas_id(canvas_name=name), None))

    def test_a_pre_fix_leftover_is_moved_aside_and_the_board_starts_fresh(self):
        self.pin("old", "old pin")
        before = self.store._walk_files(self.store.base_relpath(canvas_id=self.store.canvas_id(canvas_name="old")).as_posix())
        self.drop_from_list("old")
        self.pin("old", "new pin")
        _, texts, revision = self.texts("old")
        self.assertEqual(([t for t in texts if t], revision), (["new pin"], 1))
        copied = self.orphaned()
        self.assertEqual(len(copied), len(before) + 1)  # every file, plus the COMPLETE marker written last
        self.assertEqual(sum(key.endswith("/COMPLETE") for key in copied), 1)
        self.assertTrue(all("/orphaned/old-" in key for key in copied))

    def test_a_dropped_live_board_keeps_its_pins_in_the_orphaned_copy(self):
        self.pin("z", "kept pin")
        self.drop_from_list("z")
        self.pin("z", "new pin")
        latest = [k for k in self.orphaned() if k.endswith("latest.json")]
        self.assertEqual(len(latest), 1)
        self.assertIn("kept pin", self.store.artifacts.read(latest[0], as_text=True))
        _, texts, _ = self.texts("z")
        self.assertEqual([t for t in texts if t], ["new pin"])

    def test_a_failed_move_refuses_the_save_and_leaves_the_leftover(self):
        from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasQuarantineError
        self.pin("q", "kept pin")
        self.drop_from_list("q")
        original = self.store.artifacts.write

        def failing(key, data, **kw):
            if "/orphaned/" in key:
                raise OSError("simulated copy failure")
            return original(key, data, **kw)
        self.store.artifacts.write = failing
        try:
            with self.assertRaises(CanvasQuarantineError):
                self.pin("q", "new pin")
        finally:
            self.store.artifacts.write = original
        found, texts, _ = self.texts("q")
        self.assertTrue(found)
        self.assertEqual([t for t in texts if t], ["kept pin"])  # untouched, not continued, not replaced

    def test_a_recorded_delete_takes_the_fast_path_without_a_copy(self):
        self.pin("r", "old pin")
        original = self.store.artifacts.delete
        self.store.artifacts.delete = lambda key: (_ for _ in ()).throw(OSError("purge failure")) \
            if key.endswith("/") else original(key)
        try:
            self.assertFalse(self.store.delete_canvas(canvas_name="r")["ok"])
        finally:
            self.store.artifacts.delete = original
        self.pin("r", "new pin")
        self.assertEqual(self.orphaned(), [])
        _, texts, revision = self.texts("r")
        self.assertEqual(([t for t in texts if t], revision), (["new pin"], 1))

    def test_concurrent_saves_of_different_boards_keep_both(self):
        names = ["b1", "b2", "b3", "b4"]
        threads = [threading.Thread(target=self.save, args=(n,)) for n in names]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        listed = {e.get("canvas_name") for e in self.manifest()["canvases"].values()}
        self.assertTrue(set(names) <= listed, listed)


    def test_a_failed_purge_leftover_never_reads_back_as_the_board(self):
        self.pin("rp", "old pin")
        original = self.store.artifacts.delete
        self.store.artifacts.delete = lambda key: (_ for _ in ()).throw(OSError("purge failure")) \
            if key.endswith("/") else original(key)
        try:
            self.assertFalse(self.store.delete_canvas(canvas_name="rp")["ok"])
        finally:
            self.store.artifacts.delete = original
        read = self.store.read(canvas_name="rp", canvas_id=self.store.canvas_id(canvas_name="rp"))
        self.assertFalse(read["found"])
        self.assertNotIn("old pin", str(read))

    def test_a_copy_failing_partway_leaves_the_source_whole_and_starts_nothing(self):
        from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasQuarantineError
        self.pin("pw", "kept pin")
        self.pin("pw", "second pin")  # more than one file to copy
        source = self.store.base_relpath(canvas_id=self.store.canvas_id(canvas_name="pw")).as_posix()
        before = self.store._walk_files(source)
        self.drop_from_list("pw")
        original, writes = self.store.artifacts.write, []

        def second_fails(key, data, **kw):
            if "/orphaned/" in key:
                writes.append(key)
                if len(writes) == 2:
                    raise OSError("simulated failure on the second file")
            return original(key, data, **kw)
        self.store.artifacts.write = second_fails
        try:
            with self.assertRaises(CanvasQuarantineError):
                self.pin("pw", "new pin")
        finally:
            self.store.artifacts.write = original
        self.assertEqual(self.store._walk_files(source), before)
        self.assertEqual(self.orphaned(), [])  # the partial copy is removed, nothing to restore by mistake
        _, texts, _ = self.texts("pw")
        self.assertEqual([t for t in texts if t], ["kept pin", "second pin"])

    def test_two_moves_in_the_same_second_never_share_a_folder(self):
        fixed = time.gmtime()
        with mock.patch("kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage.time.gmtime", return_value=fixed):
            self.pin("tc", "first life")
            self.drop_from_list("tc")
            self.pin("tc", "second life")
            self.drop_from_list("tc")
            self.pin("tc", "third life")
        folders = {key.split("/orphaned/", 1)[1].split("/", 1)[0] for key in self.orphaned()}
        self.assertEqual(len(folders), 2)

    def test_orphaned_folders_stay_out_of_the_board_list(self):
        self.pin("ol", "kept pin")
        self.drop_from_list("ol")
        self.pin("ol", "new pin")
        names = [c.get("canvas_name") for c in self.store.list_canvases(include_archived=True).get("canvases", [])]
        self.assertEqual(sorted(n for n in names if n), ["ol"])

    def test_the_move_warning_names_the_board_only(self):
        self.pin("wn", "kept pin")
        self.drop_from_list("wn")
        with self.assertLogs("kdcube.sdk.solutions.canvas.storage", level="WARNING") as logs:
            self.pin("wn", "new pin")
        line = "\n".join(logs.output)
        self.assertIn("leftover board wn", line)
        self.assertNotIn("cnv:", line)
        self.assertNotIn("users/", line)  # no user path segment, only the orphaned folder's own name

    def test_a_failed_prefix_delete_falls_back_to_file_by_file_and_no_old_revision_lingers(self):
        self.pin("sd", "kept pin")
        self.pin("sd", "second pin")
        self.drop_from_list("sd")
        source = self.store.base_relpath(canvas_id=self.store.canvas_id(canvas_name="sd")).as_posix()
        original = self.store.artifacts.delete

        def prefix_fails(key):
            if key.endswith("/") and "/canvases/" in key:
                raise OSError("simulated prefix delete failure")
            return original(key)
        self.store.artifacts.delete = prefix_fails
        try:
            with self.assertLogs("kdcube.sdk.solutions.canvas.storage", level="WARNING") as logs:
                self.pin("sd", "new pin")
        finally:
            self.store.artifacts.delete = original
        self.assertEqual(sum(key.endswith("/COMPLETE") for key in self.orphaned()), 1)
        _, texts, revision = self.texts("sd")
        self.assertEqual(([t for t in texts if t], revision), (["new pin"], 1))
        files = self.store._walk_files(source)
        self.assertFalse(any("/revisions/" in f and not f.endswith("000001.json") for f in files), files)
        self.assertEqual(sum("moved a leftover board sd" in line for line in logs.output), 1)

    def test_a_source_that_cannot_be_removed_refuses_the_save_with_a_complete_copy(self):
        from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasQuarantineError
        self.pin("nd", "kept pin")
        self.drop_from_list("nd")
        original = self.store.artifacts.delete

        def never_on_source(key):
            if "/canvases/" in key:
                raise OSError("simulated source delete failure")
            return original(key)
        self.store.artifacts.delete = never_on_source
        try:
            with self.assertLogs("kdcube.sdk.solutions.canvas.storage", level="WARNING") as logs:
                with self.assertRaises(CanvasQuarantineError):
                    self.pin("nd", "new pin")
        finally:
            self.store.artifacts.delete = original
        self.assertEqual(sum(key.endswith("/COMPLETE") for key in self.orphaned()), 1)
        line = "\n".join(logs.output)
        self.assertIn("source files remain", line)
        self.assertNotIn("moved a leftover board nd", line)  # no overstated second warning

    def test_warnings_never_carry_the_user(self):
        # A recognisable user id: neither the move warning nor the failed-purge warning may contain it.
        settings = SimpleNamespace(STORAGE_PATH=f"file://{self.tmp.name}/artifacts2")
        with mock.patch("kdcube_ai_app.apps.chat.sdk.storage.ai_bundle_storage.get_settings", return_value=settings):
            store = CanvasStore(tenant="t", project="p", bundle_id="b", user_id="user-SECRET-42",
                                storage_root=self.tmp.name)
        self.store = store
        with self.assertLogs("kdcube.sdk.solutions.canvas.storage", level="WARNING") as logs:
            self.pin("lv", "kept pin")
            self.drop_from_list("lv")
            self.pin("lv", "new pin")  # the move warning
            original = store.artifacts.delete
            store.artifacts.delete = lambda key: (_ for _ in ()).throw(OSError("purge failure")) \
                if key.endswith("/") else original(key)
            try:
                store.delete_canvas(canvas_name="lv")  # the failed-purge warning
            finally:
                store.artifacts.delete = original
        line = "\n".join(logs.output)
        self.assertIn("[canvas.orphaned]", line)
        self.assertIn("[canvas.delete] unable to purge board lv", line)
        self.assertNotIn("user-SECRET-42", line)
        self.assertNotIn("users/", line)
        self.assertNotIn("cnv:", line)


if __name__ == "__main__":
    unittest.main()
