"""One board name is one board-list entry (W100 B3).

The store keyed an entry by the id its caller gave: an explicit canvas_id, or the derived cnv:<user>:<name>. One name
could therefore hold two entries; a delete removed the first and answered ok, and the other kept the board listed
(a live run saw: before the delete rev 1, after it rev 5 with an older updated_at)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage import CanvasStore


class OneEntryPerName(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        settings = SimpleNamespace(STORAGE_PATH=f"file://{self.tmp.name}/artifacts")  # a local store, no deployment
        with mock.patch("kdcube_ai_app.apps.chat.sdk.storage.ai_bundle_storage.get_settings", return_value=settings):
            self.store = CanvasStore(tenant="t", project="p", bundle_id="b", user_id="u", storage_root=self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def manifest(self) -> dict:
        return self.store._read_json(self.store.manifest_relpath())[1]

    def entries(self, name: str) -> list[tuple[str, int]]:
        return sorted((key, int(e.get("latest_revision") or 0)) for key, e in self.manifest()["canvases"].items()
                      if e.get("canvas_name") == name)

    def listed(self, name: str) -> list[int]:
        return [int(e["latest_revision"]) for e in self.store.list_canvases()["canvases"] if e["canvas_name"] == name]

    def pin(self, name: str, text: str, canvas_id: str = "") -> dict:
        cid = canvas_id or self.store.canvas_id(canvas_name=name)
        return self.store.patch(canvas_name=name, canvas_id=cid, actor="test",
                                patch={"operations": [{"op": "new_card", "card": {"kind": "text", "text": text}}]})

    def legacy_duplicate(self, name: str, key: str, revision: int, texts: list[str], updated_at: int) -> None:
        """What an earlier version left: a second entry for the name under another key, with its own documents."""
        doc = self.store.normalize_document({"cards": [{"card_id": f"c{i}", "kind": "text", "text": t}
                                                       for i, t in enumerate(texts)], "revision": revision},
                                            canvas_id=key, canvas_name=name)
        body = json.dumps(doc).encode("utf-8")
        self.store.artifacts.write(self.store.latest_relpath(canvas_id=key), body)
        self.store.artifacts.write(self.store.revision_relpath(canvas_id=key, revision=revision), body)

        def add(m):
            m["canvases"][key] = {"canvas_name": name, "canvas_id": key, "owner_user_id": "u",
                                  "latest_revision": revision, "updated_at": updated_at}
        self.store._mutate_manifest(add)

    def files_under(self, key: str) -> list[str]:
        prefix = self.store.base_relpath(canvas_id=key).as_posix()
        return self.store._walk_files(prefix) if self.store._lists_children(prefix) else []

    def orphaned_latest(self) -> list[str]:
        root = self.store.orphaned_relpath()
        if not self.store._lists_children(root):
            return []
        return [self.store.artifacts.read(k, as_text=True) for k in self.store._walk_files(root) if k.endswith("latest.json")]

    # -- the observed case -------------------------------------------------------------------------------------------

    def test_a_delete_removes_every_entry_of_the_name_and_nothing_stays_listed(self):
        now = int(time.time())
        self.legacy_duplicate("W68-demo", "explicit-board", 5, ["scenario pin"], now - 341)
        self.legacy_duplicate("W68-demo", "cnv:u:W68-demo", 1, [], now - 145)  # the derived id
        self.assertEqual(len(self.entries("W68-demo")), 2)
        result = self.store.delete_canvas(canvas_name="W68-demo")
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed_entries"], 2)
        self.assertEqual((self.entries("W68-demo"), self.listed("W68-demo")), ([], []))
        self.assertEqual((self.files_under("explicit-board"), self.files_under("cnv:u:W68-demo")), ([], []))
        self.pin("W68-demo", "new pin")  # a later pin starts a new board, not either old one
        found, doc = self.store.read_document(canvas_id=self.store.canvas_id(canvas_name="W68-demo"),
                                              canvas_name="W68-demo")
        self.assertEqual(([c.get("text") for c in doc["cards"]], doc["revision"]), (["new pin"], 1))

    def test_the_list_shows_a_duplicated_name_once_as_its_highest_revision(self):
        now = int(time.time())
        self.legacy_duplicate("dup", "explicit-board", 5, ["a"], now - 300)
        self.legacy_duplicate("dup", "cnv:u:dup", 1, [], now - 100)
        self.assertEqual(self.listed("dup"), [5])

    # -- no new duplicates, whichever id a caller gives ----------------------------------------------------------------

    def test_explicit_then_derived_id_is_one_board(self):
        self.pin("b1", "first", canvas_id="explicit-b1")
        self.pin("b1", "second")  # the derived id
        self.assertEqual(self.entries("b1"), [("explicit-b1", 2)])
        _, doc = self.store.read_document(canvas_id="explicit-b1", canvas_name="b1")
        self.assertEqual([c.get("text") for c in doc["cards"]], ["first", "second"])

    def test_derived_then_explicit_id_is_one_board(self):
        self.pin("b2", "first")
        self.pin("b2", "second", canvas_id="explicit-b2")
        self.assertEqual(self.entries("b2"), [("cnv:u:b2", 2)])

    def test_a_write_with_an_echoed_document_id_stays_on_the_board(self):
        self.pin("b3", "first")
        stale = {"canvas_id": "some-other-id", "cards": [{"card_id": "k", "kind": "text", "text": "written"}]}
        result = self.store.write(canvas_name="b3", canvas_id="some-other-id", canvas_input=stale)
        self.assertTrue(result["ok"])
        self.assertEqual(self.entries("b3"), [("cnv:u:b3", 2)])
        self.assertEqual(result["canvas"]["canvas_id"], "cnv:u:b3")  # the document records the key it is stored under

    def test_canvas_id_resolves_an_explicit_id_to_the_listed_board(self):
        self.pin("b4", "first")
        self.assertEqual(self.store.canvas_id(canvas_name="b4", canvas_id="explicit-b4"), "cnv:u:b4")
        self.assertEqual(self.store.canvas_id(canvas_name="unlisted", canvas_id="explicit-x"), "explicit-x")

    # -- repairing an existing duplicate never loses a pin -------------------------------------------------------------

    def test_the_next_save_folds_a_duplicate_and_keeps_every_pin(self):
        now = int(time.time())
        self.legacy_duplicate("r", "explicit-r", 5, ["kept on the board"], now - 300)
        self.legacy_duplicate("r", "cnv:u:r", 2, ["moved aside"], now - 100)
        self.pin("r", "after the fix")  # resolves to the primary (rev 5) and folds the other entry
        self.assertEqual(self.entries("r"), [("explicit-r", 6)])
        _, doc = self.store.read_document(canvas_id="explicit-r", canvas_name="r")
        self.assertEqual([c.get("text") for c in doc["cards"]], ["kept on the board", "after the fix"])
        moved = self.orphaned_latest()
        self.assertEqual(len(moved), 1)
        self.assertIn("moved aside", moved[0])
        self.assertEqual(self.files_under("cnv:u:r"), [])
        self.assertEqual(self.manifest()["merged"]["cnv:u:r"]["into"], "explicit-r")

    def test_a_failed_move_of_a_folded_duplicate_keeps_its_files_and_the_save(self):
        now = int(time.time())
        self.legacy_duplicate("f", "explicit-f", 3, ["board"], now - 300)
        self.legacy_duplicate("f", "cnv:u:f", 1, ["still on disk"], now - 100)
        original = self.store.artifacts.write

        def failing(key, *args, **kwargs):
            if "/orphaned/" in key:
                raise OSError("simulated copy failure")
            return original(key, *args, **kwargs)
        self.store.artifacts.write = failing
        try:
            result = self.pin("f", "saved")
        finally:
            self.store.artifacts.write = original
        self.assertTrue(result["ok"])
        self.assertEqual(self.entries("f"), [("explicit-f", 4)])
        self.assertTrue(self.files_under("cnv:u:f"))  # not moved, not lost

    def test_archive_flags_every_entry_of_the_name(self):
        now = int(time.time())
        self.legacy_duplicate("a", "explicit-a", 2, [], now - 300)
        self.legacy_duplicate("a", "cnv:u:a", 1, [], now - 100)
        self.assertTrue(self.store.archive_canvas(canvas_name="a")["ok"])
        self.assertTrue(all(e.get("archived") for e in self.manifest()["canvases"].values()
                            if e.get("canvas_name") == "a"))
        self.assertEqual(self.listed("a"), [])


if __name__ == "__main__":
    unittest.main()
