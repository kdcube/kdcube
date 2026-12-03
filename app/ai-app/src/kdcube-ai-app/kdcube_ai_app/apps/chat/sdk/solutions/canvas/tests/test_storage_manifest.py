"""A canvas save must keep the rest of the manifest: the active board, and each board's own flags.

Before the fix, _manifest_update rebuilt the manifest from its "canvases" alone and rebuilt the saved board's entry,
so every save cleared the user's active board and un-archived an archived board (W100)."""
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
        self.save("w68")
        canvas_id = self.store.canvas_id(canvas_name="w68")
        outcome = {}
        with observed_file_lock(lock_path=self.store.lock_path(canvas_id=canvas_id), resource_id="test",
                                operation="test.save", wait_seconds=5):
            deleter = threading.Thread(target=lambda: outcome.update(self.store.delete_canvas(canvas_name="w68")))
            deleter.start()
            time.sleep(0.5)
            self.assertTrue(deleter.is_alive())  # waiting for the save
            self.store.write_document(canvas={"cards": []}, canvas_id=canvas_id, canvas_name="w68")  # the save lands
        deleter.join(5)
        self.assertTrue(outcome.get("ok"))
        self.assertFalse(any(e.get("canvas_name") == "w68" for e in self.manifest()["canvases"].values()))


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

    def test_a_board_missing_from_the_list_without_a_delete_keeps_its_pins(self):
        # A board dropped from the list by an earlier unserialised write was never deleted: its pins must survive.
        self.pin("z", "kept pin")
        self.store._mutate_manifest(lambda m: m["canvases"].pop(self.store.canvas_id(canvas_name="z"), None))
        self.pin("z", "new pin")
        _, texts, _ = self.texts("z")
        self.assertEqual([t for t in texts if t], ["kept pin", "new pin"])
        self.assertTrue(any(e.get("canvas_name") == "z" for e in self.manifest()["canvases"].values()))

    def test_concurrent_saves_of_different_boards_keep_both(self):
        names = ["b1", "b2", "b3", "b4"]
        threads = [threading.Thread(target=self.save, args=(n,)) for n in names]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        listed = {e.get("canvas_name") for e in self.manifest()["canvases"].values()}
        self.assertTrue(set(names) <= listed, listed)


if __name__ == "__main__":
    unittest.main()
