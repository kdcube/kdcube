"""A canvas save must keep the rest of the manifest: the active board, and each board's own flags.

Before the fix, _manifest_update rebuilt the manifest from its "canvases" alone and rebuilt the saved board's entry,
so every save cleared the user's active board and un-archived an archived board (W100)."""
from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasStore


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


if __name__ == "__main__":
    unittest.main()
