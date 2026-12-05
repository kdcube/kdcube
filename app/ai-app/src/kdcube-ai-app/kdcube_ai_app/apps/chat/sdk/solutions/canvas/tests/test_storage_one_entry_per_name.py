"""One board name is one board-list entry.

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

    def legacy_duplicate(self, name: str, key: str, revision: int, texts: list[str], updated_at: int,
                         card_ids: list[str] | None = None) -> None:
        """What an earlier version left: a second entry for the name under another key, with its own documents."""
        doc = self.store.normalize_document({"cards": [{"id": (card_ids or [])[i] if card_ids else f"{key}-c{i}",
                                                        "kind": "text", "text": t}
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

    # -- the observed case -------------------------------------------------------------------------------------------

    def test_a_delete_removes_every_entry_of_the_name_and_nothing_stays_listed(self):
        now = int(time.time())
        self.legacy_duplicate("duplicate-demo", "explicit-board", 5, ["scenario pin"], now - 341)
        self.legacy_duplicate("duplicate-demo", "cnv:u:duplicate-demo", 1, [], now - 145)  # the derived id
        self.assertEqual(len(self.entries("duplicate-demo")), 2)
        result = self.store.delete_canvas(canvas_name="duplicate-demo")
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed_entries"], 2)
        self.assertEqual((self.entries("duplicate-demo"), self.listed("duplicate-demo")), ([], []))
        self.assertEqual((self.files_under("explicit-board"), self.files_under("cnv:u:duplicate-demo")), ([], []))
        self.pin("duplicate-demo", "new pin")  # a later pin starts a new board, not either old one
        found, doc = self.store.read_document(canvas_id=self.store.canvas_id(canvas_name="duplicate-demo"),
                                              canvas_name="duplicate-demo")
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

    # -- repairing an existing duplicate never hides or loses a pin ----------------------------------------------------

    def test_the_next_save_folds_a_duplicate_and_carries_its_pins_onto_the_board(self):
        now = int(time.time())
        self.legacy_duplicate("r", "explicit-r", 5, ["kept on the board"], now - 300)
        self.legacy_duplicate("r", "cnv:u:r", 2, ["carried over"], now - 100)
        self.pin("r", "after the fix")  # resolves to the primary (rev 5) and folds the other entry
        self.assertEqual(self.entries("r"), [("explicit-r", 6)])
        _, doc = self.store.read_document(canvas_id="explicit-r", canvas_name="r")
        self.assertEqual(sorted(c.get("text") for c in doc["cards"]),
                         ["after the fix", "carried over", "kept on the board"])
        self.assertTrue(self.files_under("cnv:u:r"))  # left in place: carried cards' objects live there
        self.assertEqual(self.manifest()["merged"]["cnv:u:r"]["into"], "explicit-r")

    def test_a_newer_pin_on_the_lower_revision_entry_stays_on_the_board(self):
        # The fold keeps the higher revision as the board; the other entry was written last and holds the newest pin.
        now = int(time.time())
        self.legacy_duplicate("n", "explicit-n", 4, ["older"], now - 300)
        self.legacy_duplicate("n", "cnv:u:n", 1, ["derived newest"], now - 10)
        self.pin("n", "next")
        _, doc = self.store.read_document(canvas_id="explicit-n", canvas_name="n")
        self.assertIn("derived newest", [c.get("text") for c in doc["cards"]])

    def test_the_same_card_on_both_entries_keeps_the_later_edit(self):
        now = int(time.time())
        self.legacy_duplicate("c", "explicit-c", 3, ["old text"], now - 300, card_ids=["shared"])
        self.legacy_duplicate("c", "cnv:u:c", 1, ["new text"], now - 10, card_ids=["shared"])

        def touch(key, updated):
            _, doc = self.store.read_document(canvas_id=key, canvas_name="c")
            doc["cards"][0]["updated_at"] = updated
            self.store.artifacts.write(self.store.latest_relpath(canvas_id=key), json.dumps(doc).encode("utf-8"))
        touch("explicit-c", now - 300)
        touch("cnv:u:c", now - 10)
        self.pin("c", "other")
        _, doc = self.store.read_document(canvas_id="explicit-c", canvas_name="c")
        texts = [c.get("text") for c in doc["cards"]]
        self.assertIn("new text", texts)
        self.assertNotIn("old text", texts)  # one card id, the later edit

    def test_a_delete_after_a_fold_purges_the_folded_entry_too(self):
        now = int(time.time())
        self.legacy_duplicate("d", "explicit-d", 3, ["board"], now - 300)
        self.legacy_duplicate("d", "cnv:u:d", 1, ["folded"], now - 100)
        self.pin("d", "save")  # folds
        result = self.store.delete_canvas(canvas_name="d")
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed_entries"], 1)  # one listed entry; the folded one goes with it
        self.assertEqual((self.files_under("explicit-d"), self.files_under("cnv:u:d")), ([], []))
        self.assertNotIn("cnv:u:d", self.manifest().get("merged") or {})

    # -- the id-name mapping in the other direction -------------------------------------------------------------------

    def test_an_id_of_another_board_never_renames_it(self):
        self.pin("N", "n pin")
        n_id = self.store.canvas_id(canvas_name="N")
        self.pin("Q", "q pin", canvas_id=n_id)
        self.assertEqual(self.entries("N"), [(n_id, 1)])
        self.assertEqual(self.entries("Q"), [("cnv:u:Q", 1)])
        _, q = self.store.read_document(canvas_id="cnv:u:Q", canvas_name="Q")
        self.assertEqual([c.get("text") for c in q["cards"]], ["q pin"])

    def test_two_saves_with_an_empty_id_land_on_one_board(self):
        for text in ("one", "two"):
            self.store.patch(canvas_name="e", canvas_id="", actor="test",
                             patch={"operations": [{"op": "new_card", "card": {"kind": "text", "text": text}}]})
        self.assertEqual(self.entries("e"), [("cnv:u:e", 2)])
        self.assertNotIn("", self.manifest()["canvases"])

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
