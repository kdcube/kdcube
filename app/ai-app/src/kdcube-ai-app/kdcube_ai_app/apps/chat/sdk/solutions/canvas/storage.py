from __future__ import annotations

import json
import os
import logging
import pathlib
import re
import time
from typing import Any, Dict, Mapping

from kdcube_ai_app.apps.chat.sdk.storage.bundle_artifact_storage import BundleArtifactStorage
from kdcube_ai_app.storage.observed_file_locks import observed_file_lock

from kdcube_ai_app.apps.chat.sdk.solutions.canvas.ids import timestamp_id, timestamp_slug_id
from kdcube_ai_app.apps.chat.sdk.solutions.canvas.storage_utils import safe_storage_segment


CANVAS_SCHEMA = "kdcube.canvas.v1"
CANVAS_PATCH_SCHEMA = "kdcube.canvas.patch.v1"
CANVAS_MIME = "application/vnd.kdcube.canvas+json;version=1"
CANVAS_PATCH_MIME = "application/vnd.kdcube.canvas.patch+json;version=1"
DEFAULT_CANVAS_NAME = "main"
LOGGER = logging.getLogger("kdcube.sdk.solutions.canvas.storage")


def _decode_json(raw: Any) -> Dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
    except Exception:
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def parse_canvas_uri(uri: Any) -> Dict[str, Any]:
    raw = str(uri or "").strip()
    if not raw:
        return {}
    if raw.startswith("cnv:"):
        body = raw.split(":", 1)[1].strip()
        revision: int | None = None
        if "@" in body:
            name, revision_text = body.rsplit("@", 1)
            revision_text = revision_text.strip().lower()
            if revision_text and revision_text != "latest":
                revision = int(revision_text)
        else:
            name = body
        return {
            "scheme": "cnv",
            "uri": raw,
            "canvas_name": safe_storage_segment(name or DEFAULT_CANVAS_NAME, default=DEFAULT_CANVAS_NAME),
            "revision": revision,
        }
    return {"scheme": "", "uri": raw}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _canvas_map(
    *,
    legend: list[Dict[str, Any]],
    bounds: Mapping[str, Any],
    cols: int = 24,
    rows: int = 12,
) -> list[str]:
    bx = _num(bounds.get("x"), 0.0)
    by = _num(bounds.get("y"), 0.0)
    bw = max(1.0, _num(bounds.get("w"), 1600.0))
    bh = max(1.0, _num(bounds.get("h"), 1000.0))
    grid = [[".." for _ in range(cols)] for _ in range(rows)]
    for row in legend:
        if not isinstance(row, Mapping) or str(row.get("placement") or "") != "placed":
            continue
        rect = row.get("rect") if isinstance(row.get("rect"), Mapping) else {}
        if not rect:
            continue
        token = str(row.get("map_label") or row.get("label") or row.get("id") or "??").strip() or "??"
        x = _num(rect.get("x"), bx)
        y = _num(rect.get("y"), by)
        w = max(1.0, _num(rect.get("w"), 1.0))
        h = max(1.0, _num(rect.get("h"), 1.0))
        c0 = max(0, min(cols - 1, int(((x - bx) / bw) * cols)))
        r0 = max(0, min(rows - 1, int(((y - by) / bh) * rows)))
        c1 = max(c0 + 1, min(cols, int(((x + w - bx) / bw) * cols) + 1))
        r1 = max(r0 + 1, min(rows, int(((y + h - by) / bh) * rows) + 1))
        for rr in range(r0, r1):
            for cc in range(c0, c1):
                grid[rr][cc] = token
    return [" ".join(row) for row in grid]


def _legend_text_lines(legend: list[Dict[str, Any]], *, limit: int = 80) -> list[str]:
    lines: list[str] = []
    for row in legend[:limit]:
        if not isinstance(row, Mapping):
            continue
        if row.get("trashed"):
            continue
        label = str(row.get("map_label") or row.get("label") or row.get("id") or "?").strip() or "?"
        card_id = str(row.get("id") or "").strip()
        placement = str(row.get("placement") or "placed").strip() or "placed"
        title = str(row.get("title") or "").strip()
        mime = str(row.get("mime") or "").strip()
        ref = str(row.get("logical_path") or "").strip()
        bits = [
            f"- {label}",
            str(row.get("kind") or "note"),
        ]
        if card_id and card_id != label:
            bits.append(f"card_id={card_id}")
        if placement != "placed":
            bits.append(placement)
        if row.get("selected"):
            bits.append("selected")
        if row.get("suggested") or row.get("placement") == "suggested":
            bits.append("pending_suggestion")
        if row.get("locked"):
            bits.append("locked")
        if row.get("agent_avoid"):
            bits.append("avoid")
        if title:
            bits.append(f"title={title}")
        if mime:
            bits.append(f"mime={mime}")
        description = str(row.get("description") or "").strip().replace("\n", " ")
        if description:
            bits.append("has_description")
        try:
            comments_count = int(row.get("comments_count") or 0)
        except Exception:
            comments_count = 0
        if comments_count > 0:
            bits.append(f"comments={comments_count}")
        if ref:
            bits.append(f"ref={ref}")
        lines.append(" ".join(bits))
        preview = str(row.get("content_preview") or "").strip().replace("\n", " ")
        if preview:
            lines.append(f"  visible: {preview[:500]}")
        if description:
            lines.append(f"  description: {description[:500]}")
    if len(legend) > limit:
        lines.append(f"- ... {len(legend) - limit} more cards")
    return lines


def _changed_cards(canvas: Mapping[str, Any], changed: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    ids: set[str] = set()
    for row in changed:
        if not isinstance(row, Mapping):
            continue
        for key in ("card_id", "created_card_id"):
            value = str(row.get(key) or "").strip()
            if value:
                ids.add(value)
    if not ids:
        return []
    cards: list[Dict[str, Any]] = []
    for card in canvas.get("cards") or []:
        if not isinstance(card, Mapping):
            continue
        if str(card.get("id") or "").strip() in ids:
            cards.append(dict(card))
    return cards


def _string_card_value(card: Mapping[str, Any], key: str) -> str:
    value = card.get(key)
    return str(value or "").strip()


def _card_identity_ref(card: Mapping[str, Any]) -> str:
    """Stable identity for proxy/ref cards.

    For proxy cards the target object ref is also the durable card id. Canvas
    stores opaque namespace refs verbatim; the owning namespace decides how to
    canonicalize and resolve them. Inline `content` cards intentionally return
    empty here because they create new canvas-hosted objects on write.
    """

    if "content" in card:
        return ""
    for key in ("logical_path", "storage_ref", "artifact_ref", "ref", "hosted_uri"):
        ref = _string_card_value(card, key)
        if not ref:
            continue
        return ref
    source_refs = card.get("source_refs") if isinstance(card.get("source_refs"), list) else []
    for raw_ref in source_refs:
        ref = str(raw_ref or "").strip()
        if not ref:
            continue
        return ref
    return ""


def _validate_canvas_proxy_ref(ref: str) -> None:
    del ref


def _canvas_owned_card_prefix(kind: Any) -> str:
    value = str(kind or "").strip()
    if value == "user.text":
        return "ut"
    if value == "provided.text":
        return "pt"
    if value == "user.attachment":
        return "ua"
    if value == "agent.text":
        return "at"
    return "obj"


def _is_canvas_owned_kind(kind: Any) -> bool:
    return str(kind or "").strip() in {"user.text", "provided.text", "user.attachment", "agent.text"}


def _canvas_object_kind(kind: Any) -> str:
    value = str(kind or "").strip()
    if value == "user.text":
        return "cnv:user:text"
    if value == "provided.text":
        return "cnv:provided:text"
    if value == "user.attachment":
        return "cnv:user:attachment"
    if value == "agent.text":
        return "cnv:agent:text"
    return "cnv:object"


def _new_card_id(kind: Any) -> str:
    return timestamp_slug_id(_canvas_owned_card_prefix(kind))


def _map_label_prefix(row: Mapping[str, Any]) -> str:
    for key in ("object_kind", "namespace"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        parts = [part for part in re.split(r"[^A-Za-z0-9]+", raw) if part]
        if not parts:
            continue
        if len(parts) == 1:
            return parts[0][:3].upper()
        return "".join(part[:1].upper() for part in parts)[:4] or "O"
    return "O"


def _assign_map_labels(legend: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    counters: dict[str, int] = {}
    labelled: list[Dict[str, Any]] = []
    for row in legend:
        if not isinstance(row, Mapping):
            continue
        copy = dict(row)
        existing = str(copy.get("map_label") or copy.get("label") or "").strip()
        if existing:
            copy["map_label"] = existing
            labelled.append(copy)
            continue
        prefix = _map_label_prefix(copy)
        counters[prefix] = counters.get(prefix, 0) + 1
        copy["map_label"] = f"{prefix}{counters[prefix]}"
        labelled.append(copy)
    return labelled


class CanvasQuarantineError(RuntimeError):
    """A leftover board folder could not be moved aside; the save is refused and the leftover is left untouched."""


class CanvasStore:
    """Bundle-owned, user-scoped canvas storage.

    Canvas revisions are documents of pins/cards only. Any supplied text or
    object bytes are stored as separate versioned canvas objects and referenced
    from cards through `cnv:` logical paths.
    """

    def __init__(
        self,
        *,
        tenant: str,
        project: str,
        bundle_id: str,
        user_id: str,
        storage_root: str | pathlib.Path,
        revision_retention: int = 80,
        artifact_prefix: str = "canvas",
        origin_prefix: str = "sdk.canvas",
        state_event_source_id: str = "canvas.state",
        ui_event_type: str = "canvas.patch.applied",
        artifact_resolver_name: str = "sdk.canvas.artifact_storage",
    ) -> None:
        tenant = str(tenant or "").strip()
        project = str(project or "").strip()
        if not tenant or not project:
            raise RuntimeError("tenant/project context is unavailable")
        self.tenant = tenant
        self.project = project
        self.bundle_id = str(bundle_id or "").strip()
        self.user_id = str(user_id or "anonymous").strip() or "anonymous"
        self.storage_root = pathlib.Path(storage_root)
        self.artifacts = BundleArtifactStorage(tenant=tenant, project=project, bundle_id=self.bundle_id)
        self.revision_retention = max(1, int(revision_retention or 80))
        self.artifact_prefix = safe_storage_segment(artifact_prefix or "canvas", default="canvas")
        self.origin_prefix = str(origin_prefix or "sdk.canvas").strip() or "sdk.canvas"
        self.state_event_source_id = str(state_event_source_id or "canvas.state").strip() or "canvas.state"
        self.ui_event_type = str(ui_event_type or "canvas.patch.applied").strip() or "canvas.patch.applied"
        self.artifact_resolver_name = (
            str(artifact_resolver_name or "sdk.canvas.artifact_storage").strip()
            or "sdk.canvas.artifact_storage"
        )

    @classmethod
    def from_scope(
        cls,
        scope: Any,
        *,
        bundle_id: str,
        user_id: str | None = None,
        artifact_prefix: str = "canvas",
        origin_prefix: str = "sdk.canvas",
        state_event_source_id: str = "canvas.state",
        ui_event_type: str = "canvas.patch.applied",
        artifact_resolver_name: str = "sdk.canvas.artifact_storage",
        revision_retention: int | None = None,
    ) -> "CanvasStore":
        if isinstance(scope, Mapping):
            getter = scope.get
        else:
            getter = lambda key, default=None: getattr(scope, key, default)
        return cls(
            tenant=str(getter("tenant", "") or ""),
            project=str(getter("project", "") or ""),
            bundle_id=bundle_id,
            user_id=str(user_id or getter("user_id", None) or "anonymous"),
            storage_root=str(getter("storage_root", "") or "."),
            revision_retention=int(revision_retention if revision_retention is not None else (getter("revision_retention", 80) or 80)),
            artifact_prefix=artifact_prefix,
            origin_prefix=origin_prefix,
            state_event_source_id=state_event_source_id,
            ui_event_type=ui_event_type,
            artifact_resolver_name=artifact_resolver_name,
        )

    def canvas_name(self, value: Any = None) -> str:
        # When no canvas is named, prefer the user's last-active board (set
        # when they switch/create a board in the UI), then fall back to main.
        # This makes an omitted canvas — from the UI or an agent pin — land on
        # the user's current board instead of always "main".
        if not (value and str(value).strip()):
            active = self.active_canvas_name()
            if active:
                return safe_storage_segment(active, default=DEFAULT_CANVAS_NAME)
        return safe_storage_segment(value or DEFAULT_CANVAS_NAME, default=DEFAULT_CANVAS_NAME)

    def canvas_id(self, *, canvas_name: str, canvas_id: Any = None) -> str:
        """The board's key: the listed key for this name when the board list has one (an explicit id and the derived
        id must never become two entries for one name, W100 B3), else the explicit id, else the derived one."""
        key = str(canvas_id or "").strip() or f"cnv:{self.user_id}:{self.canvas_name(canvas_name)}"
        return self.resolve_canvas_id(canvas_name=canvas_name, canvas_id=key)

    def storage_id(self, canvas_id: str) -> str:
        return safe_storage_segment(canvas_id, default=timestamp_id("canvas"))

    def canvas_uri(self, *, canvas_name: str, revision: int | None = None) -> str:
        uri = f"cnv:{self.canvas_name(canvas_name)}"
        if revision is not None:
            uri = f"{uri}@{max(0, int(revision or 0))}"
        return uri

    def base_relpath(self, *, canvas_id: str) -> pathlib.PurePosixPath:
        safe_user = safe_storage_segment(self.user_id, default="anonymous")
        safe_canvas = self.storage_id(canvas_id)
        return pathlib.PurePosixPath(self.artifact_prefix) / "users" / safe_user / "canvases" / safe_canvas

    def orphaned_relpath(self) -> str:
        """Where leftover folders of boards missing from the board list are moved (beside the boards, never among
        them). An admin restores one by moving it back under canvases/ and re-adding its board-list entry."""
        safe_user = safe_storage_segment(self.user_id, default="anonymous")
        return (pathlib.PurePosixPath(self.artifact_prefix) / "users" / safe_user / "orphaned").as_posix()

    def manifest_relpath(self) -> str:
        safe_user = safe_storage_segment(self.user_id, default="anonymous")
        return (pathlib.PurePosixPath(self.artifact_prefix) / "users" / safe_user / "canvases" / "index.json").as_posix()

    def latest_relpath(self, *, canvas_id: str) -> str:
        return (self.base_relpath(canvas_id=canvas_id) / "latest.json").as_posix()

    def revision_relpath(self, *, canvas_id: str, revision: int) -> str:
        rev = max(0, int(revision or 0))
        return (self.base_relpath(canvas_id=canvas_id) / "revisions" / f"{rev:06d}.json").as_posix()

    def object_relpath(
        self,
        *,
        canvas_id: str,
        card_id: str,
        version: int,
        kind: str,
        extension: str,
    ) -> str:
        safe_card = safe_storage_segment(card_id, default=timestamp_id("card"))
        safe_kind = safe_storage_segment(kind, default="object")
        safe_ext = safe_storage_segment(extension, default="bin").lstrip(".") or "bin"
        return (
            self.base_relpath(canvas_id=canvas_id)
            / "objects"
            / safe_kind
            / safe_card
            / f"v{max(1, int(version or 1)):06d}.{safe_ext}"
        ).as_posix()

    def lock_path(self, *, canvas_id: str) -> pathlib.Path:
        safe_user = safe_storage_segment(self.user_id, default="anonymous")
        safe_canvas = self.storage_id(canvas_id)
        safe_prefix = safe_storage_segment(self.artifact_prefix, default="canvas")
        return self.storage_root / ".locks" / safe_prefix / "canvas" / safe_user / f"{safe_canvas}.lock"

    def manifest_lock_path(self) -> pathlib.Path:
        safe_prefix = safe_storage_segment(self.artifact_prefix, default="canvas")
        safe_user = safe_storage_segment(self.user_id, default="anonymous")
        return self.storage_root / ".locks" / safe_prefix / "canvas" / safe_user / "manifest.lock"

    def _read_current(self, *, canvas_id: str, canvas_name: str) -> tuple[bool, Dict[str, Any]]:
        """The board's latest document for a save (called under the board's lock). A save never continues a board
        that is not in the board list:
        - a leftover of a board this store deleted (a recorded delete mark at that revision or later) is ignored;
        - any other leftover (a board deleted by an earlier version, or one an earlier unserialised write dropped
          from the list, with real pins) is first moved aside to the orphaned folder, copy-verified, so nothing is
          lost; if that fails, the save is refused and the leftover stays where it is.
        Either way the save starts a new board at revision 1."""
        found, current = self.read_document(canvas_id=canvas_id, canvas_name=canvas_name)
        if not found:
            return found, current
        _, manifest = self._read_json(self.manifest_relpath())
        if not (isinstance(manifest, dict) and isinstance(manifest.get("canvases"), dict)):
            return found, current  # no board list yet (an older store): nothing to compare with
        if self._find_canvas_key(manifest, canvas_name, canvas_id):
            extra = self._duplicate_cards(manifest, canvas_id=canvas_id, canvas_name=canvas_name)
            if extra:
                current = dict(current)
                current["cards"] = self._merge_cards(list(current.get("cards") or []), extra)
            return found, current
        fresh = self.normalize_document({}, canvas_id=canvas_id, canvas_name=canvas_name)
        deleted = manifest.get("deleted") if isinstance(manifest.get("deleted"), dict) else {}
        mark = deleted.get(canvas_id)
        if isinstance(mark, dict) and int(current.get("revision") or 0) <= int(mark.get("revision") or 0):
            return False, fresh
        self._quarantine_leftover(canvas_id=canvas_id)
        return False, fresh

    def _duplicate_cards(self, manifest: Mapping[str, Any], *, canvas_id: str, canvas_name: str) -> list[Dict[str, Any]]:
        """The cards of the name's other list entries (an earlier version's duplicates, W100 B3), which the save that
        folds them carries onto the board, so a repair never hides a pin the user saw."""
        canvases = manifest.get("canvases") if isinstance(manifest.get("canvases"), Mapping) else {}
        name = str((canvases.get(canvas_id) or {}).get("canvas_name") or self.canvas_name(canvas_name))
        cards: list[Dict[str, Any]] = []
        for other in self._keys_named(canvases, name):
            if other == canvas_id:
                continue
            found, doc = self.read_document(canvas_id=other, canvas_name=name)
            if found:
                cards.extend(dict(c) for c in doc.get("cards") or [] if isinstance(c, Mapping))
        return cards

    @staticmethod
    def _merge_cards(cards: list, extra: list) -> list:
        """Cards by id: a card only in `extra` is added; for one in both, the later updated_at wins."""
        merged = [dict(c) for c in cards if isinstance(c, Mapping)]
        index = {str(c.get("id") or ""): i for i, c in enumerate(merged) if c.get("id")}
        for card in extra:
            cid = str(card.get("id") or "")
            if cid and cid in index:
                if int(card.get("updated_at") or 0) > int(merged[index[cid]].get("updated_at") or 0):
                    merged[index[cid]] = dict(card)
            else:
                index[cid] = len(merged)
                merged.append(dict(card))
        return merged

    def _is_listed(self, *, canvas_id: str, canvas_name: str) -> bool:
        """True when the board is in the board list, or when there is no board list yet to compare with."""
        _, manifest = self._read_json(self.manifest_relpath())
        if not (isinstance(manifest, dict) and isinstance(manifest.get("canvases"), dict)):
            return True
        return bool(self._find_canvas_key(manifest, canvas_name, canvas_id))

    def _is_file(self, key: str) -> bool:
        """An empty folder also 'exists' on a local backend; only a file can be read."""
        try:
            self.artifacts.read(key)
            return True
        except Exception:
            return False

    def _lists_children(self, folder: str) -> bool:
        try:
            return bool(self.artifacts.list(folder.rstrip("/") + "/"))
        except Exception:
            return False

    def _walk_files(self, prefix: str) -> list[str]:
        """Every file key under a bundle-relative folder, recursively (list() returns immediate children only)."""
        files: list[str] = []
        pending = [prefix.strip("/")]
        while pending:
            folder = pending.pop()
            for name in self.artifacts.list(folder + "/"):
                child = f"{folder}/{str(name).strip('/')}"
                # exists() is true for folders too on a local backend, so a folder is what lists children.
                try:
                    children = self.artifacts.list(child + "/")
                except Exception:
                    children = []
                if children:
                    pending.append(child)
                elif self.artifacts.exists(child) and self._is_file(child):
                    files.append(child)
        return sorted(files)

    def _quarantine_leftover(self, *, canvas_id: str) -> str:
        """Move a leftover board folder to the orphaned folder: copy every file, verify the copy holds the same files
        and byte sizes, write a COMPLETE marker last, then delete the source. Raises CanvasQuarantineError, leaving the
        source untouched and removing the partial copy, if any step before the source delete fails. If the source cannot
        be removed (as one subtree, then file by file), the copy stays complete and marked, and the save is refused
        rather than starting the new board beside the old revisions."""
        source = self.base_relpath(canvas_id=canvas_id).as_posix().rstrip("/")
        name_part = safe_storage_segment(str(canvas_id).rsplit(":", 1)[-1], default="board")
        folder = f"{name_part}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.urandom(3).hex()}"
        while self._lists_children(f"{self.orphaned_relpath()}/{folder}"):  # never write into an earlier copy
            folder = f"{name_part}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.urandom(3).hex()}"
        target = f"{self.orphaned_relpath()}/{folder}"
        sizes: Dict[str, int] = {}
        try:
            files = self._walk_files(source)
            if not files:
                raise CanvasQuarantineError("the leftover board folder lists no files")
            for key in files:
                data = self.artifacts.read(key)
                data = data if isinstance(data, bytes) else str(data).encode("utf-8")
                relative = key[len(source):]
                self.artifacts.write(target + relative, data, meta={"origin": f"{self.origin_prefix}.orphaned"})
                sizes[relative] = len(data)
            copied = {key[len(target):] for key in self._walk_files(target)}
            if copied != set(sizes):
                raise CanvasQuarantineError(f"the orphaned copy holds {len(copied)} of {len(sizes)} files")
            for relative, size in sizes.items():
                back = self.artifacts.read(target + relative)
                if len(back if isinstance(back, bytes) else str(back).encode("utf-8")) != size:
                    raise CanvasQuarantineError("the orphaned copy differs from the leftover")
            # Written last: only a folder with this marker is a complete copy to restore from.
            self.artifacts.write(f"{target}/COMPLETE", json.dumps({"files": len(sizes)}).encode("utf-8"),
                                 meta={"origin": f"{self.origin_prefix}.orphaned"})
        except Exception as exc:
            try:
                self.artifacts.delete(target + "/")  # no partial copy left behind to restore by mistake
            except Exception:
                LOGGER.warning("[canvas.orphaned] could not remove a partial copy %s", folder)
            if isinstance(exc, CanvasQuarantineError):
                raise
            raise CanvasQuarantineError(f"could not move the leftover board aside ({type(exc).__name__})") from exc
        try:
            self.artifacts.delete(source + "/")
        except Exception:
            # The prefix delete failed: remove the copied files one by one, so no old revision lingers beside the
            # new board (a read at an explicit revision would show it).
            for key in self._walk_files(source):
                try:
                    self.artifacts.delete(key)
                except Exception:
                    pass
        remaining = self._walk_files(source) if self._lists_children(source) else []
        if remaining:
            LOGGER.warning("[canvas.orphaned] leftover board %s copied to orphaned/%s, but %d source files remain",
                           name_part, folder, len(remaining))
            raise CanvasQuarantineError("the leftover board was copied aside but could not be removed; the save "
                                        "was refused so the new board never sits beside its old revisions")
        LOGGER.warning("[canvas.orphaned] moved a leftover board %s aside to orphaned/%s (%d files)",
                       name_part, folder, len(sizes))
        return target

    def _read_json(self, relpath: str) -> tuple[bool, Dict[str, Any]]:
        try:
            raw = self.artifacts.read(relpath)
        except Exception:
            return False, {}
        return True, _decode_json(raw)

    def default_document(self, *, canvas_id: str, canvas_name: str) -> Dict[str, Any]:
        now = int(time.time())
        return {
            "schema": CANVAS_SCHEMA,
            "owner_user_id": self.user_id,
            "canvas_name": self.canvas_name(canvas_name),
            "canvas_id": canvas_id,
            "revision": 0,
            "created_at": now,
            "updated_at": now,
            "bounds": {"x": 0, "y": 0, "w": 1600, "h": 1000},
            "cards": [],
            "history": [],
        }

    def normalize_document(
        self,
        raw: Mapping[str, Any],
        *,
        canvas_id: str,
        canvas_name: str,
    ) -> Dict[str, Any]:
        doc = dict(raw or {})
        normalized_canvas_name = self.canvas_name(doc.get("canvas_name") or canvas_name)
        doc["schema"] = str(doc.get("schema") or CANVAS_SCHEMA)
        doc["owner_user_id"] = str(doc.get("owner_user_id") or self.user_id)
        doc["canvas_name"] = normalized_canvas_name
        # The key the document is stored under wins over an id the input carries: a caller that echoes a document's
        # canvas_id back must name the same board, never a second key for the same name (W100 B3).
        doc["canvas_id"] = str(canvas_id or doc.get("canvas_id") or f"cnv:{self.user_id}:{normalized_canvas_name}")
        try:
            doc["revision"] = max(0, int(doc.get("revision") or 0))
        except Exception:
            doc["revision"] = 0
        bounds = doc.get("bounds") if isinstance(doc.get("bounds"), Mapping) else {}
        doc["bounds"] = {
            "x": float(bounds.get("x") or 0),
            "y": float(bounds.get("y") or 0),
            "w": float(bounds.get("w") or 1600),
            "h": float(bounds.get("h") or 1000),
        }
        cards = doc.get("cards") if isinstance(doc.get("cards"), list) else []
        doc["cards"] = self._dedupe_cards_by_identity(
            [dict(card) for card in cards if isinstance(card, Mapping)],
            canvas_id=str(doc.get("canvas_id") or canvas_id),
            canvas_name=normalized_canvas_name,
            revision=int(doc.get("revision") or 0),
        )
        history = doc.get("history") if isinstance(doc.get("history"), list) else []
        doc["history"] = [dict(item) for item in history if isinstance(item, Mapping)][-100:]
        now = int(time.time())
        doc.setdefault("created_at", now)
        doc.setdefault("updated_at", now)
        return doc

    def _dedupe_cards_by_identity(
        self,
        cards: list[Dict[str, Any]],
        *,
        canvas_id: str,
        canvas_name: str,
        revision: int,
    ) -> list[Dict[str, Any]]:
        seen: dict[str, int] = {}
        out: list[Dict[str, Any]] = []
        dropped: list[Dict[str, Any]] = []
        for card in cards:
            identity_ref = _card_identity_ref(card)
            if not identity_ref:
                out.append(card)
                continue
            existing_index = seen.get(identity_ref)
            if existing_index is None:
                seen[identity_ref] = len(out)
                out.append(card)
                continue

            existing = out[existing_index]
            existing_ts = int(_num(existing.get("updated_at") or existing.get("created_at"), 0))
            incoming_ts = int(_num(card.get("updated_at") or card.get("created_at"), 0))
            existing_trashed = bool(existing.get("trashed")) or str(existing.get("placement") or "") == "trashed"
            incoming_trashed = bool(card.get("trashed")) or str(card.get("placement") or "") == "trashed"
            keep_incoming = (
                False
                if existing_trashed != incoming_trashed and incoming_trashed
                else True
                if existing_trashed != incoming_trashed
                else incoming_ts > existing_ts
            )
            dropped_card = existing if keep_incoming else card
            if keep_incoming:
                out[existing_index] = card
            dropped.append({
                "identity_ref": identity_ref,
                "kept_card_id": out[existing_index].get("id"),
                "dropped_card_id": dropped_card.get("id"),
            })
        if dropped:
            LOGGER.warning(
                "[canvas.cards.dedupe] collapsed duplicate proxy pins user_id=%s canvas_id=%s canvas_name=%s revision=%s dropped=%s",
                self.user_id,
                canvas_id,
                canvas_name,
                revision,
                dropped,
            )
        return out

    def read_document(
        self,
        *,
        canvas_id: str,
        canvas_name: str,
        revision: int | None = None,
    ) -> tuple[bool, Dict[str, Any]]:
        relpath = (
            self.revision_relpath(canvas_id=canvas_id, revision=revision)
            if revision is not None
            else self.latest_relpath(canvas_id=canvas_id)
        )
        found, data = self._read_json(relpath)
        if not found:
            return False, self.default_document(canvas_id=canvas_id, canvas_name=canvas_name)
        return True, self.normalize_document(data, canvas_id=canvas_id, canvas_name=canvas_name)

    def ref_extension(self, mime: str) -> str:
        lowered = str(mime or "").split(";", 1)[0].strip().lower()
        if lowered in {"application/json", CANVAS_MIME.split(";", 1)[0]} or lowered.endswith("+json"):
            return "json"
        if lowered in {"text/markdown", "text/x-markdown"}:
            return "md"
        if lowered.startswith("text/"):
            return "txt"
        if lowered == "image/png":
            return "png"
        if lowered in {"image/jpeg", "image/jpg"}:
            return "jpg"
        if lowered == "application/pdf":
            return "pdf"
        return "bin"

    def _object_kind(self, card: Mapping[str, Any]) -> str:
        kind = str(card.get("kind") or "object")
        if kind == "user.text":
            return "user-text"
        if kind == "provided.text":
            return "provided-text"
        if kind == "agent.text":
            return "agent-text"
        if kind == "user.attachment":
            return "user-attachments"
        return safe_storage_segment(kind.replace(".", "-"), default="objects")

    def host_card_content(
        self,
        *,
        canvas_id: str,
        canvas_name: str,
        card: Dict[str, Any],
    ) -> Dict[str, Any]:
        if "content" not in card:
            card.pop("content", None)
            return card
        content = card.get("content")
        mime = str(card.get("mime") or "").strip()
        if isinstance(content, Mapping) and isinstance(content.get("text"), str):
            mime = mime or "text/plain"
            text = str(content.get("text") or "")
            data = text.encode("utf-8")
            preview = text[:240]
        elif isinstance(content, (dict, list)):
            mime = mime or "application/json"
            data = json.dumps(content, indent=2, sort_keys=True).encode("utf-8")
            preview = json.dumps(content, sort_keys=True)[:240]
        elif isinstance(content, str):
            mime = mime or "text/plain"
            data = content.encode("utf-8")
            preview = content[:240]
        else:
            mime = mime or "application/octet-stream"
            data = bytes(content) if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")
            preview = ""
        card_id = str(card.get("id") or _new_card_id(card.get("kind")))
        try:
            next_version = int(card.get("version") or 0) + 1
        except Exception:
            next_version = 1
        relpath = self.object_relpath(
            canvas_id=canvas_id,
            card_id=card_id,
            version=next_version,
            kind=self._object_kind(card),
            extension=self.ref_extension(mime),
        )
        uri = self.artifacts.write(
            relpath,
            data,
            mime=mime,
            meta={
                "owner_user_id": self.user_id,
                "canvas_name": self.canvas_name(canvas_name),
                "canvas_id": canvas_id,
                "card_id": card_id,
                "version": next_version,
                "origin": f"{self.origin_prefix}.object",
            },
        )
        card["id"] = card_id
        card["version"] = next_version
        card["mime"] = mime
        card["logical_path"] = f"cnv:{relpath}"
        card["storage_ref"] = f"cnv:{relpath}"
        card["storage_uri"] = uri
        card["content_preview"] = preview
        card["content_size"] = len(data)
        card.pop("content", None)
        return card

    def host_attachment_bytes(
        self,
        *,
        canvas_id: str,
        canvas_name: str,
        card_id: str,
        filename: str,
        content: bytes,
        mime: str,
        version: int = 1,
    ) -> Dict[str, Any]:
        safe_name = safe_storage_segment(filename, default="attachment.bin")
        ext = safe_name.rsplit(".", 1)[-1] if "." in safe_name else self.ref_extension(mime)
        relpath = self.object_relpath(
            canvas_id=canvas_id,
            card_id=card_id,
            version=version,
            kind="user-attachments",
            extension=ext,
        )
        if not relpath.endswith(f".{ext}"):
            relpath = f"{relpath}.{ext}"
        uri = self.artifacts.write(
            relpath,
            content,
            mime=mime or "application/octet-stream",
            meta={
                "owner_user_id": self.user_id,
                "canvas_name": self.canvas_name(canvas_name),
                "canvas_id": canvas_id,
                "card_id": card_id,
                "filename": safe_name,
                "version": version,
                "origin": f"{self.origin_prefix}.attachment",
            },
        )
        return {
            "id": card_id,
            "kind": "user.attachment",
            "title": safe_name,
            "mime": mime or "application/octet-stream",
            "namespace": "cnv",
            "object_kind": "cnv:user:attachment",
            "logical_path": f"cnv:{relpath}",
            "storage_ref": f"cnv:{relpath}",
            "storage_uri": uri,
            "version": version,
            "size": len(content),
        }

    def normalize_card(
        self,
        *,
        canvas_id: str,
        canvas_name: str,
        raw: Mapping[str, Any],
    ) -> Dict[str, Any]:
        card = dict(raw or {})
        card.setdefault("kind", "note")
        identity_ref = _card_identity_ref(card)
        _validate_canvas_proxy_ref(identity_ref)
        canvas_owned = _is_canvas_owned_kind(card.get("kind")) or "content" in card
        if canvas_owned:
            card.setdefault("namespace", "cnv")
            card.setdefault("object_kind", _canvas_object_kind(card.get("kind")))
        default_id = _new_card_id(card.get("kind"))
        if identity_ref and not canvas_owned:
            # Proxy pins are identified by the original resolver URI. This keeps
            # ownership with the namespace that minted the ref.
            card["id"] = identity_ref
            if not str(card.get("logical_path") or "").strip():
                card["logical_path"] = identity_ref
        else:
            card.setdefault("id", default_id)
            card["id"] = safe_storage_segment(str(card.get("id") or ""), default=default_id)
        card.setdefault("placement", "floating")
        placement = str(card.get("placement") or "floating").strip()
        if placement not in {"floating", "placed", "suggested", "trashed"}:
            placement = "floating"
        card["placement"] = placement
        if isinstance(card.get("rect"), Mapping):
            rect = card["rect"]
            card["rect"] = {
                "x": float(rect.get("x") or 0),
                "y": float(rect.get("y") or 0),
                "w": float(rect.get("w") or 240),
                "h": float(rect.get("h") or 160),
            }
            if placement not in {"floating", "suggested", "trashed"}:
                card["placement"] = "placed"
        if placement == "trashed":
            card["trashed"] = True
        if isinstance(card.get("source_refs"), list):
            card["source_refs"] = [str(item) for item in card["source_refs"] if str(item or "").strip()]
        if isinstance(card.get("source_card_ids"), list):
            card["source_card_ids"] = [str(item) for item in card["source_card_ids"] if str(item or "").strip()]
        card.setdefault("created_at", int(time.time()))
        card["updated_at"] = int(time.time())
        return self.host_card_content(
            canvas_id=canvas_id,
            canvas_name=canvas_name,
            card=card,
        )

    def card_legend(self, canvas: Mapping[str, Any]) -> list[Dict[str, Any]]:
        rows: list[Dict[str, Any]] = []
        for card in canvas.get("cards") or []:
            if not isinstance(card, Mapping):
                continue
            rect = card.get("rect") if isinstance(card.get("rect"), Mapping) else {}
            try:
                content_size = int(card.get("content_size") or card.get("size") or 0)
            except Exception:
                content_size = 0
            rows.append({
                "id": str(card.get("id") or ""),
                "kind": str(card.get("kind") or "note"),
                "title": str(card.get("title") or card.get("label") or "")[:120],
                "mime": str(card.get("mime") or ""),
                "namespace": str(card.get("namespace") or ""),
                "object_kind": str(card.get("object_kind") or ""),
                "content_preview": str(card.get("content_preview") or card.get("preview") or "")[:500],
                "description": str(card.get("description") or "")[:500],
                "content_size": content_size,
                "placement": str(card.get("placement") or "floating"),
                "rect": {
                    "x": rect.get("x"),
                    "y": rect.get("y"),
                    "w": rect.get("w"),
                    "h": rect.get("h"),
                } if rect else None,
                "logical_path": str(card.get("logical_path") or card.get("artifact_ref") or ""),
                "source_refs": list(card.get("source_refs") or []) if isinstance(card.get("source_refs"), list) else [],
                "trashed": bool(card.get("trashed")) or str(card.get("placement") or "") == "trashed",
                "trash_state": dict(card.get("trash_state") or {}) if isinstance(card.get("trash_state"), Mapping) else {},
                "selected": bool(card.get("selected")),
                "suggested": bool(card.get("suggested")) or str(card.get("placement") or "") == "suggested",
                "created_by": str(card.get("created_by") or ""),
                # The UI renders the card's "added" timestamp from created_at (and
                # sorts/derives board stats from updated_at). These are stored as int
                # epoch seconds; the legend must carry them or the UI shows no time.
                "created_at": card.get("created_at"),
                "updated_at": card.get("updated_at"),
                "comments_count": len(card.get("comments") or []) if isinstance(card.get("comments"), list) else 0,
                "locked": bool(card.get("locked")),
                "agent_avoid": bool(card.get("agent_avoid")),
            })
        return rows

    def projection(self, canvas: Mapping[str, Any]) -> Dict[str, Any]:
        legend = _assign_map_labels(self.card_legend(canvas))
        active_legend = [row for row in legend if not row.get("trashed")]
        placed = [row for row in active_legend if row.get("placement") == "placed"]
        floating = [row for row in active_legend if row.get("placement") != "placed"]
        suggested = [row for row in legend if row.get("suggested") or row.get("placement") == "suggested"]
        bounds = dict(canvas.get("bounds") or {}) if isinstance(canvas.get("bounds"), Mapping) else {}
        spatial_map = _canvas_map(legend=legend, bounds=bounds)
        canvas_name = str(canvas.get("canvas_name") or DEFAULT_CANVAS_NAME)
        canvas_id = str(canvas.get("canvas_id") or "")
        revision = int(canvas.get("revision") or 0)
        canvas_uri = self.canvas_uri(canvas_name=canvas_name, revision=revision)
        return {
            "schema": "kdcube.canvas.projection.v1",
            "canvas_id": canvas_id,
            "canvas_name": canvas_name,
            "canvas_uri": canvas_uri,
            "owner_user_id": canvas.get("owner_user_id"),
            "revision": revision,
            "bounds": bounds,
            "cards_count": len(legend),
            "active_cards_count": len(active_legend),
            "bin_count": len(legend) - len(active_legend),
            "placed_count": len(placed),
            "floating_count": len(floating),
            "suggested_count": len(suggested),
            "spatial_map": spatial_map,
            "legend": legend,
        }

    def _manifest_update(
        self,
        *,
        canvas_id: str,
        canvas_name: str,
        canvas: Mapping[str, Any],
        canvas_ref: str,
    ) -> None:
        # Record the saved revision in the manifest through the same read-modify-write as every other manifest change,
        # merged into the board's existing entry. Rebuilding the manifest from its "canvases" alone dropped the user's
        # active board and other top-level keys, and rebuilding the entry dropped its flags (an archived board came
        # back unarchived on its next save).
        now = int(time.time())
        name = self.canvas_name(canvas_name)
        folded: list[str] = []

        def mutate(manifest: Dict[str, Any]) -> None:
            canvases = manifest["canvases"]
            # One entry per name: an earlier version could list the same name under a second key (W100 B3). The saved
            # key becomes the name's only entry. The save already carries the others' cards (_read_current); their
            # files stay where they are, because the carried cards' objects live there, and a delete of the board
            # purges them with it (recorded under "merged").
            for other in self._keys_named(canvases, name):
                if other != canvas_id:
                    folded.append(other)
                    old = canvases.pop(other) or {}
                    merged = manifest.get("merged") if isinstance(manifest.get("merged"), dict) else {}
                    merged[other] = {"into": canvas_id, "revision": int(old.get("latest_revision") or 0), "at": now}
                    manifest["merged"] = merged
            entry = dict(canvases.get(canvas_id) or {})
            entry.update({
                "canvas_name": self.canvas_name(canvas_name),
                "canvas_id": canvas_id,
                "owner_user_id": self.user_id,
                "latest_revision": int(canvas.get("revision") or 0),
                "canvas_ref": canvas_ref,
                "updated_at": now,
            })
            canvases[canvas_id] = entry
            if isinstance(manifest.get("deleted"), dict):
                manifest["deleted"].pop(canvas_id, None)  # the board exists again

        self._mutate_manifest(mutate)
        if folded:
            LOGGER.warning("[canvas.fold] folded %d duplicate entr%s of board %s into one", len(folded),
                           "y" if len(folded) == 1 else "ies", safe_storage_segment(name, default="board"))

    def write_document(
        self,
        *,
        canvas: Mapping[str, Any],
        canvas_id: str,
        canvas_name: str,
    ) -> Dict[str, Any]:
        doc = self.normalize_document(canvas, canvas_id=canvas_id, canvas_name=canvas_name)
        rel_latest = self.latest_relpath(canvas_id=canvas_id)
        rel_revision = self.revision_relpath(canvas_id=canvas_id, revision=int(doc.get("revision") or 0))
        body = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        meta = {
            "owner_user_id": self.user_id,
            "canvas_name": self.canvas_name(canvas_name),
            "canvas_id": canvas_id,
            "revision": int(doc.get("revision") or 0),
            "origin": self.origin_prefix,
        }
        revision_uri = self.artifacts.write(rel_revision, body, mime=CANVAS_MIME, meta=meta)
        latest_uri = self.artifacts.write(rel_latest, body, mime=CANVAS_MIME, meta={**meta, "latest": True})
        revision = int(doc.get("revision") or 0)
        canvas_ref = self.canvas_uri(canvas_name=canvas_name, revision=revision)
        latest_ref = self.canvas_uri(canvas_name=canvas_name, revision=None)
        self._manifest_update(
            canvas_id=canvas_id,
            canvas_name=canvas_name,
            canvas=doc,
            canvas_ref=canvas_ref,
        )
        self.prune_revisions(canvas_id=canvas_id, keep=self.revision_retention)
        LOGGER.info(
            "[canvas.revision] created user_id=%s canvas_id=%s canvas_name=%s revision=%s canvas_ref=%s latest_ref=%s",
            self.user_id,
            canvas_id,
            self.canvas_name(canvas_name),
            int(doc.get("revision") or 0),
            canvas_ref,
            latest_ref,
        )
        return {
            "canvas": doc,
            "canvas_ref": canvas_ref,
            "latest_ref": latest_ref,
            "storage_uri": revision_uri,
            "latest_storage_uri": latest_uri,
            "key": rel_revision,
            "latest_key": rel_latest,
        }

    def prune_revisions(self, *, canvas_id: str, keep: int | None = None) -> int:
        """Best-effort retention for immutable canvas revision documents.

        Only canvas JSON revision files are pruned. Card object bytes are never
        pruned here because current or historical cards may still point at
        their versioned `cnv:` object refs.
        """

        keep_count = max(1, int(keep if keep is not None else self.revision_retention))
        prefix = (self.base_relpath(canvas_id=canvas_id) / "revisions").as_posix()
        try:
            names = list(self.artifacts.list(prefix))
        except Exception:
            LOGGER.debug("[canvas.retention] unable to list revisions canvas_id=%s", canvas_id, exc_info=True)
            return 0
        revisions: list[tuple[int, str]] = []
        for name in names:
            text = str(name or "").strip().rsplit("/", 1)[-1]
            if not text.endswith(".json"):
                continue
            try:
                rev = int(text[:-5])
            except Exception:
                continue
            revisions.append((rev, text))
        if len(revisions) <= keep_count:
            return 0
        revisions.sort(key=lambda row: row[0])
        doomed = revisions[: max(0, len(revisions) - keep_count)]
        deleted = 0
        for _, filename in doomed:
            key = f"{prefix}/{filename}"
            try:
                deleted += int(self.artifacts.delete(key) or 0)
            except Exception:
                LOGGER.debug("[canvas.retention] unable to delete revision key=%s", key, exc_info=True)
        if deleted:
            LOGGER.info(
                "[canvas.retention] pruned canvas_id=%s deleted=%s kept=%s",
                canvas_id,
                deleted,
                keep_count,
            )
        return deleted

    def list_canvases(self, *, include_archived: bool = False) -> Dict[str, Any]:
        _, manifest = self._read_json(self.manifest_relpath())
        canvases = manifest.get("canvases") if isinstance(manifest.get("canvases"), Mapping) else {}
        names = {str(item.get("canvas_name") or "") for item in canvases.values() if isinstance(item, Mapping)}
        primary = {self._primary_key(canvases, self._keys_named(canvases, name)) for name in names}
        items = [dict(canvases[key]) for key in primary if key]
        if not include_archived:
            items = [item for item in items if not item.get("archived")]
        items.sort(key=lambda item: (str(item.get("canvas_name") or ""), int(item.get("latest_revision") or 0)))
        return {
            "ok": True,
            "user_id": self.user_id,
            "active_canvas": str(manifest.get("active_canvas") or ""),
            "canvases": items,
        }

    def active_canvas_name(self) -> str:
        """The user's last-active board name, or '' if none set."""
        try:
            _, manifest = self._read_json(self.manifest_relpath())
        except Exception:
            return ""
        if not isinstance(manifest, Mapping):
            return ""
        return str(manifest.get("active_canvas") or "").strip()

    def _mutate_manifest(self, mutate) -> Dict[str, Any]:
        # Every manifest change is a read-modify-write of one document, serialised per user: without it, a save that
        # read the manifest before a delete wrote it back after, and the deleted board reappeared (lost update).
        # Lock order where both are held: the canvas lock first, then this one.
        with observed_file_lock(
            lock_path=self.manifest_lock_path(),
            resource_id=f"{self.bundle_id}:canvas-manifest:{self.user_id}",
            operation=f"{self.origin_prefix}.manifest",
            wait_seconds=10,
        ):
            relpath = self.manifest_relpath()
            _, manifest = self._read_json(relpath)
            if not isinstance(manifest, dict):
                manifest = {}
            if not isinstance(manifest.get("canvases"), dict):
                manifest["canvases"] = {}
            mutate(manifest)
            manifest["schema"] = "kdcube.canvas.manifest.v1"
            manifest["owner_user_id"] = self.user_id
            manifest["updated_at"] = int(time.time())
            self.artifacts.write(
                relpath,
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                mime="application/json",
                meta={"origin": f"{self.origin_prefix}.manifest"},
            )
            return manifest

    def set_active_canvas(self, *, canvas_name: str) -> Dict[str, Any]:
        name = safe_storage_segment(canvas_name or DEFAULT_CANVAS_NAME, default=DEFAULT_CANVAS_NAME)
        self._mutate_manifest(lambda m: m.__setitem__("active_canvas", name))
        return {"ok": True, "user_id": self.user_id, "active_canvas": name}

    @staticmethod
    def _keys_named(canvases: Mapping[str, Any], name: str) -> list[str]:
        """Every manifest key whose entry carries this board name. One name is one board; more than one key is a
        duplicate an earlier version could create (an explicit canvas_id beside the derived one, W100 B3)."""
        return [key for key, item in canvases.items()
                if isinstance(item, Mapping) and str(item.get("canvas_name") or "") == name]

    @staticmethod
    def _primary_key(canvases: Mapping[str, Any], keys: list[str]) -> str:
        """Of a name's keys, the one that holds the board: the highest revision, then the latest update."""
        def rank(key: str) -> tuple:
            item = canvases.get(key) if isinstance(canvases.get(key), Mapping) else {}
            return (int(item.get("latest_revision") or 0), int(item.get("updated_at") or 0), key)
        return max(keys, key=rank) if keys else ""

    def _find_canvas_key(self, manifest: Mapping[str, Any], canvas_name: str, canvas_id: str = "") -> str:
        """The board's manifest key: the given id when it is listed, else the board name's; either way the name's
        primary key when the name has duplicate entries, so every caller acts on the same board."""
        canvases = manifest.get("canvases") if isinstance(manifest.get("canvases"), Mapping) else {}
        cid = str(canvas_id or "").strip()
        if cid and cid in canvases and isinstance(canvases.get(cid), Mapping):
            name = str(canvases[cid].get("canvas_name") or "")
        else:
            name = safe_storage_segment(canvas_name or "", default="")
        return self._primary_key(canvases, self._keys_named(canvases, name)) if name else (
            cid if cid in canvases else "")

    def resolve_canvas_id(self, *, canvas_name: str, canvas_id: str) -> str:
        """The key a read, save or patch of this board must use: the listed key for its name when there is one, so an
        explicit id and the derived id never become two entries for one name (W100 B3); else the id given."""
        _, manifest = self._read_json(self.manifest_relpath())
        if not (isinstance(manifest, dict) and isinstance(manifest.get("canvases"), dict)):
            return canvas_id
        canvases = manifest["canvases"]
        cid = str(canvas_id or "").strip()
        named = safe_storage_segment(canvas_name or "", default="") if str(canvas_name or "").strip() else ""
        listed_name = str((canvases.get(cid) or {}).get("canvas_name") or "") if isinstance(canvases.get(cid), Mapping) else ""
        if named and listed_name and listed_name != named:
            # An id that belongs to another board never renames it: this name is its own board, under its listed key
            # or its own derived id (the mirror of one name under two ids).
            return self._primary_key(canvases, self._keys_named(canvases, named)) or f"cnv:{self.user_id}:{named}"
        return self._find_canvas_key(manifest, canvas_name, canvas_id) or canvas_id

    def archive_canvas(self, *, canvas_name: str, canvas_id: str = "", archived: bool = True) -> Dict[str, Any]:
        lock_id = self.resolve_canvas_id(canvas_name=canvas_name,
                                         canvas_id=str(canvas_id or "").strip() or self.canvas_id(canvas_name=canvas_name))
        with observed_file_lock(
            lock_path=self.lock_path(canvas_id=lock_id),
            resource_id=f"{self.bundle_id}:canvas:{self.user_id}:{lock_id}",
            operation=f"{self.origin_prefix}.archive",
            wait_seconds=10,
        ):
            return self._archive_canvas_locked(canvas_name=canvas_name, canvas_id=canvas_id, archived=archived)

    def _archive_canvas_locked(self, *, canvas_name: str, canvas_id: str = "", archived: bool = True) -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "error": "canvas not found"}

        def mutate(manifest: Dict[str, Any]) -> None:
            nonlocal result
            key = self._find_canvas_key(manifest, canvas_name, canvas_id)
            if not key:
                return
            entry = dict(manifest["canvases"][key])
            for same in self._keys_named(manifest["canvases"], str(entry.get("canvas_name") or "")):
                flagged = dict(manifest["canvases"][same])
                flagged["archived"] = bool(archived)
                flagged["archived_at"] = int(time.time()) if archived else 0
                manifest["canvases"][same] = flagged
            entry = dict(manifest["canvases"][key])
            if archived and str(manifest.get("active_canvas") or "") == str(entry.get("canvas_name") or ""):
                manifest["active_canvas"] = ""
            result = {"ok": True, "canvas_id": key, "canvas_name": entry.get("canvas_name"), "archived": bool(archived)}

        self._mutate_manifest(mutate)
        return {"user_id": self.user_id, **result}

    def delete_canvas(self, *, canvas_name: str, canvas_id: str = "") -> Dict[str, Any]:
        # Hold the board's own lock (the one its saves hold), so a save in progress completes before the delete and
        # cannot re-add the board after it.
        # The name's primary key: saves resolve to it too (resolve_canvas_id), so this lock serialises them.
        lock_id = self.resolve_canvas_id(canvas_name=canvas_name,
                                         canvas_id=str(canvas_id or "").strip() or self.canvas_id(canvas_name=canvas_name))
        with observed_file_lock(
            lock_path=self.lock_path(canvas_id=lock_id),
            resource_id=f"{self.bundle_id}:canvas:{self.user_id}:{lock_id}",
            operation=f"{self.origin_prefix}.delete",
            wait_seconds=10,
        ):
            return self._delete_canvas_locked(canvas_name=canvas_name, canvas_id=canvas_id)

    def _delete_canvas_locked(self, *, canvas_name: str, canvas_id: str = "") -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "error": "canvas not found"}
        removed_ids: list[str] = []

        merged_before: set = set()

        def mutate(manifest: Dict[str, Any]) -> None:
            nonlocal result
            key = self._find_canvas_key(manifest, canvas_name, canvas_id)
            if not key:
                return
            merged_before.update(manifest.get("merged") or {} if isinstance(manifest.get("merged"), dict) else {})
            removed_name = str((manifest["canvases"].get(key) or {}).get("canvas_name") or "")
            # Every entry of the name: a duplicate left behind kept the board listed after a delete that answered ok
            # (W100 B3). Each gets a delete mark, so a leftover of it is never continued.
            now = int(time.time())
            deleted = manifest.get("deleted") if isinstance(manifest.get("deleted"), dict) else {}
            for same in self._keys_named(manifest["canvases"], removed_name) or [key]:
                entry = dict(manifest["canvases"].pop(same, None) or {})
                deleted[same] = {"revision": int(entry.get("latest_revision") or 0), "at": now}
                removed_ids.append(same)
            merged = manifest.get("merged") if isinstance(manifest.get("merged"), dict) else {}
            for folded_id, record in list(merged.items()):  # an entry folded into the board goes with it
                if isinstance(record, Mapping) and record.get("into") in removed_ids:
                    merged.pop(folded_id, None)
                    deleted[folded_id] = {"revision": int(record.get("revision") or 0), "at": now}
                    removed_ids.append(folded_id)
            manifest["deleted"] = deleted
            if str(manifest.get("active_canvas") or "") == removed_name:
                manifest["active_canvas"] = ""
            result = {"ok": True, "canvas_id": key, "canvas_name": removed_name,
                      "removed_entries": sum(1 for r in removed_ids if r not in merged_before)}

        self._mutate_manifest(mutate)
        # Purge each deleted entry's documents and objects as one subtree. The former per-name loop deleted nothing:
        # list() returns names relative to the prefix, which delete() resolved against the bundle root, so the old
        # document stayed and the next save of that name continued from it, old pins included.
        unpurged = []
        for removed_id in removed_ids:
            prefix = self.base_relpath(canvas_id=removed_id).as_posix().rstrip("/") + "/"
            try:
                self.artifacts.delete(prefix)
            except Exception as exc:
                LOGGER.warning("[canvas.delete] unable to purge board %s (%s)",
                               safe_storage_segment(str(removed_id).rsplit(":", 1)[-1], default="board"),
                               type(exc).__name__)
                unpurged.append(type(exc).__name__)
        if unpurged:
            # Not a success: the board left the list but its files remain (a later save starts fresh regardless,
            # see _read_current). Report it so the caller shows it.
            result = {"ok": False, "error": f"board removed from the list, but its files were not purged ({unpurged[0]})",
                      "canvas_id": result.get("canvas_id", "")}
        return {"user_id": self.user_id, **result}

    def read(
        self,
        *,
        canvas_name: str,
        canvas_id: str,
        revision: int | None = None,
    ) -> Dict[str, Any]:
        canvas_id = self.canvas_id(canvas_name=canvas_name, canvas_id=canvas_id)  # an empty id derives
        found, canvas = self.read_document(
            canvas_id=canvas_id,
            canvas_name=canvas_name,
            revision=revision,
        )
        if found and revision is None and not self._is_listed(canvas_id=canvas_id, canvas_name=canvas_name):
            # A board not in the board list reads as absent: its leftover documents (a delete whose purge failed, or a
            # board an earlier version dropped) are never shown as the board. Saves move them aside first.
            found, canvas = False, self.normalize_document({}, canvas_id=canvas_id, canvas_name=canvas_name)
        canvas_ref = self.canvas_uri(canvas_name=canvas_name, revision=int(canvas.get("revision") or 0)) if found else ""
        latest_ref = self.canvas_uri(canvas_name=canvas_name, revision=None)
        projection = self.projection(canvas)
        return {
            "ok": True,
            "found": found,
            "user_id": self.user_id,
            "canvas_name": canvas_name,
            "canvas_id": canvas.get("canvas_id"),
            "revision": int(canvas.get("revision") or 0),
            "canvas_ref": canvas_ref,
            "latest_ref": latest_ref if found else "",
            "canvas": canvas,
            "projection": projection,
            "canvas_uri": projection.get("canvas_uri") or self.canvas_uri(canvas_name=canvas_name, revision=int(canvas.get("revision") or 0)),
        }

    def read_uri(
        self,
        *,
        uri: str,
        canvas_name: str = DEFAULT_CANVAS_NAME,
        canvas_id: str = "",
    ) -> Dict[str, Any]:
        parsed = parse_canvas_uri(uri)
        scheme = str(parsed.get("scheme") or "")
        if scheme == "cnv":
            name = self.canvas_name(parsed.get("canvas_name") or canvas_name)
            cid = self.canvas_id(canvas_name=name, canvas_id=canvas_id)
            return self.read(
                canvas_name=name,
                canvas_id=cid,
                revision=parsed.get("revision"),
            )
        return {
            "ok": False,
            "found": False,
            "uri": str(uri or "").strip(),
            "error": "unsupported_canvas_uri",
        }

    def write(
        self,
        *,
        canvas_name: str,
        canvas_id: str,
        canvas_input: Mapping[str, Any],
        base_revision: Any = None,
    ) -> Dict[str, Any]:
        canvas_id = self.canvas_id(canvas_name=canvas_name, canvas_id=canvas_id)  # an empty id derives
        with observed_file_lock(
            lock_path=self.lock_path(canvas_id=canvas_id),
            resource_id=f"{self.bundle_id}:canvas:{self.user_id}:{canvas_id}",
            operation=f"{self.origin_prefix}.write",
            wait_seconds=10,
        ):
            found, current = self._read_current(canvas_id=canvas_id, canvas_name=canvas_name)
            if base_revision is not None:
                expected_revision = int(base_revision)
                if expected_revision != int(current.get("revision") or 0):
                    current_projection = self.projection(current)
                    LOGGER.warning(
                        "[canvas.write.conflict] user_id=%s canvas_id=%s canvas_name=%s expected_revision=%s current_revision=%s",
                        self.user_id,
                        canvas_id,
                        canvas_name,
                        expected_revision,
                        int(current.get("revision") or 0),
                    )
                    return {
                        "ok": False,
                        "error": "canvas_revision_conflict",
                        "user_id": self.user_id,
                        "canvas_id": canvas_id,
                        "canvas_name": canvas_name,
                        "expected_revision": expected_revision,
                        "current_revision": int(current.get("revision") or 0),
                    }
            doc = self.normalize_document(canvas_input, canvas_id=canvas_id, canvas_name=canvas_name)
            _, manifest = self._read_json(self.manifest_relpath())
            if isinstance(manifest, dict) and isinstance(manifest.get("canvases"), dict):
                extra = self._duplicate_cards(manifest, canvas_id=canvas_id, canvas_name=canvas_name)
                listed = {str(c.get("id") or "") for c in doc.get("cards") or [] if isinstance(c, Mapping)}
                doc["cards"] = list(doc.get("cards") or []) + [c for c in extra if str(c.get("id") or "") not in listed]
            doc["cards"] = [
                self.normalize_card(canvas_id=canvas_id, canvas_name=canvas_name, raw=card)
                for card in doc.get("cards") or []
                if isinstance(card, Mapping)
            ]
            doc["revision"] = int(current.get("revision") or 0) + 1 if found else max(1, int(doc.get("revision") or 1))
            doc["updated_at"] = int(time.time())
            result = self.write_document(canvas=doc, canvas_id=canvas_id, canvas_name=canvas_name)
        projection = self.projection(result["canvas"])
        return {
            "ok": True,
            **result,
            "projection": projection,
            "canvas_uri": projection.get("canvas_uri") or "",
        }

    def apply_patch(
        self,
        *,
        canvas: Mapping[str, Any],
        patch: Mapping[str, Any],
        canvas_id: str,
        canvas_name: str,
        actor: str,
    ) -> Dict[str, Any]:
        doc = self.normalize_document(canvas, canvas_id=canvas_id, canvas_name=canvas_name)
        operations = patch.get("operations") if isinstance(patch.get("operations"), list) else []
        if not operations and patch.get("op"):
            operations = [patch]
        if not operations:
            raise ValueError("canvas patch requires at least one operation")
        cards = [dict(card) for card in doc.get("cards") or [] if isinstance(card, Mapping)]
        changed: list[Dict[str, Any]] = []

        def card_index(card_id: str) -> int:
            for idx, card in enumerate(cards):
                if str(card.get("id") or "") == card_id:
                    return idx
            return -1

        def identity_index(identity_ref: str) -> int:
            if not identity_ref:
                return -1
            for idx, card in enumerate(cards):
                if _card_identity_ref(card) == identity_ref:
                    return idx
            return -1

        for raw_op in operations:
            if not isinstance(raw_op, Mapping):
                continue
            op = str(raw_op.get("op") or "").strip()
            if op == "new_card":
                raw_card = raw_op.get("card") if isinstance(raw_op.get("card"), Mapping) else raw_op
                card = self.normalize_card(
                    canvas_id=canvas_id,
                    canvas_name=canvas_name,
                    raw={k: v for k, v in dict(raw_card).items() if k not in {"op", "base_revision"}},
                )
                identity_ref = _card_identity_ref(card)
                existing_idx = identity_index(identity_ref)
                if existing_idx >= 0:
                    existing = dict(cards[existing_idx])
                    attempted_card_id = str(card.get("id") or "")
                    if bool(existing.get("trashed")) or str(existing.get("placement") or "") == "trashed":
                        restored_placement = str(card.get("placement") or "placed")
                        if restored_placement == "trashed":
                            restored_placement = "placed"
                        restored = {
                            **existing,
                            "rect": card.get("rect") or existing.get("rect"),
                            "placement": restored_placement,
                            "trashed": False,
                            "updated_at": int(time.time()),
                        }
                        cards[existing_idx] = restored
                        changed.append({
                            "op": "restore_existing_card",
                            "card_id": existing.get("id"),
                            "attempted_card_id": attempted_card_id,
                            "identity_ref": identity_ref,
                        })
                        LOGGER.info(
                            "[canvas.pin.restore] user_id=%s canvas_id=%s canvas_name=%s identity_ref=%s existing_card_id=%s attempted_card_id=%s",
                            self.user_id,
                            canvas_id,
                            canvas_name,
                            identity_ref,
                            existing.get("id"),
                            attempted_card_id,
                        )
                        continue
                    LOGGER.info(
                        "[canvas.pin.noop] user_id=%s canvas_id=%s canvas_name=%s identity_ref=%s existing_card_id=%s attempted_card_id=%s",
                        self.user_id,
                        canvas_id,
                        canvas_name,
                        identity_ref,
                        existing.get("id"),
                        attempted_card_id,
                    )
                    continue
                if card_index(str(card.get("id") or "")) >= 0:
                    raise ValueError(f"canvas card already exists: {card.get('id')}")
                cards.append(card)
                changed.append({"op": op, "card_id": card.get("id")})
                continue

            card_id = str(raw_op.get("card_id") or raw_op.get("target_card_id") or "").strip()
            if not card_id:
                raise ValueError(f"{op or 'canvas op'} requires card_id")
            idx = card_index(card_id)
            if idx < 0:
                updates = raw_op.get("set") if isinstance(raw_op.get("set"), Mapping) else {}
                idempotent_missing = (
                    op == "delete_card"
                    or (
                        op == "update_card"
                        and (
                            bool(updates.get("trashed"))
                            or str(updates.get("placement") or "") == "trashed"
                        )
                    )
                )
                if idempotent_missing:
                    LOGGER.info(
                        "[canvas.patch.missing_noop] user_id=%s canvas_id=%s canvas_name=%s op=%s card_id=%s",
                        self.user_id,
                        canvas_id,
                        canvas_name,
                        op,
                        card_id,
                    )
                    continue
                raise ValueError(f"canvas card not found: {card_id}")
            card = dict(cards[idx])

            if op == "update_card":
                updates = raw_op.get("set") if isinstance(raw_op.get("set"), Mapping) else {}
                for key, value in dict(updates).items():
                    if key not in {"id", "created_at"}:
                        card[key] = value
                if "content" in raw_op:
                    card["content"] = raw_op.get("content")
                card = self.normalize_card(canvas_id=canvas_id, canvas_name=canvas_name, raw=card)
                cards[idx] = card
            elif op == "move_card":
                rect = card.get("rect") if isinstance(card.get("rect"), Mapping) else {}
                card["rect"] = {
                    "x": float(raw_op.get("x", rect.get("x") or 0)),
                    "y": float(raw_op.get("y", rect.get("y") or 0)),
                    "w": float(rect.get("w") or raw_op.get("w") or 240),
                    "h": float(rect.get("h") or raw_op.get("h") or 160),
                }
                card["placement"] = "placed"
                card["updated_at"] = int(time.time())
                cards[idx] = card
            elif op == "resize_card":
                rect = card.get("rect") if isinstance(card.get("rect"), Mapping) else {}
                card["rect"] = {
                    "x": float(rect.get("x") or raw_op.get("x") or 0),
                    "y": float(rect.get("y") or raw_op.get("y") or 0),
                    "w": float(raw_op.get("w", rect.get("w") or 240)),
                    "h": float(raw_op.get("h", rect.get("h") or 160)),
                }
                card["placement"] = "placed"
                card["updated_at"] = int(time.time())
                cards[idx] = card
            elif op == "replace_card":
                replacement = raw_op.get("card") if isinstance(raw_op.get("card"), Mapping) else {}
                mode = str(raw_op.get("mode") or "suggested").strip()
                if mode == "in_place":
                    merged = {**card, **dict(replacement), "id": card_id}
                    cards[idx] = self.normalize_card(
                        canvas_id=canvas_id,
                        canvas_name=canvas_name,
                        raw=merged,
                    )
                else:
                    new_card = self.normalize_card(
                        canvas_id=canvas_id,
                        canvas_name=canvas_name,
                        raw={
                            **dict(replacement),
                            "id": replacement.get("id") or _new_card_id(replacement.get("kind") or card.get("kind") or "note"),
                            "placement": replacement.get("placement") or "floating",
                            "source_card_ids": [card_id],
                            "kind": replacement.get("kind") or card.get("kind") or "note",
                        },
                    )
                    cards.append(new_card)
                    changed.append({"op": op, "card_id": card_id, "created_card_id": new_card.get("id")})
                    continue
            elif op == "suggest_deletion":
                suggestions = card.get("suggestions") if isinstance(card.get("suggestions"), list) else []
                suggestions.append({
                    "type": "deletion",
                    "reason": str(raw_op.get("reason") or ""),
                    "actor": actor,
                    "created_at": int(time.time()),
                })
                card["suggestions"] = suggestions
                card["updated_at"] = int(time.time())
                cards[idx] = card
            elif op == "delete_card":
                cards.pop(idx)
            elif op == "comment_card":
                comments = card.get("comments") if isinstance(card.get("comments"), list) else []
                comments.append({
                    "id": str(raw_op.get("comment_id") or timestamp_id("comment")),
                    "text": str(raw_op.get("text") or ""),
                    "actor": actor,
                    "created_at": int(time.time()),
                })
                card["comments"] = comments
                card["updated_at"] = int(time.time())
                cards[idx] = card
            else:
                raise ValueError(f"Unsupported canvas patch op: {op}")
            changed.append({"op": op, "card_id": card_id})

        doc["cards"] = cards
        if not changed:
            return doc
        now = int(time.time())
        doc["revision"] = int(doc.get("revision") or 0) + 1
        doc["updated_at"] = now
        history = doc.get("history") if isinstance(doc.get("history"), list) else []
        history.append({
            "schema": CANVAS_PATCH_SCHEMA,
            "revision": doc["revision"],
            "actor": actor,
            "created_at": now,
            "changed": changed,
            "reason": str(patch.get("reason") or ""),
        })
        doc["history"] = history[-100:]
        return doc

    def patch(
        self,
        *,
        canvas_name: str,
        canvas_id: str,
        patch: Mapping[str, Any],
        actor: str,
    ) -> Dict[str, Any]:
        canvas_id = self.canvas_id(canvas_name=canvas_name, canvas_id=canvas_id)  # an empty id derives
        with observed_file_lock(
            lock_path=self.lock_path(canvas_id=canvas_id),
            resource_id=f"{self.bundle_id}:canvas:{self.user_id}:{canvas_id}",
            operation=f"{self.origin_prefix}.patch",
            wait_seconds=10,
        ):
            _, current = self._read_current(canvas_id=canvas_id, canvas_name=canvas_name)
            base_revision = patch.get("base_revision") if isinstance(patch, Mapping) else None
            operations = patch.get("operations") if isinstance(patch, Mapping) and isinstance(patch.get("operations"), list) else []
            if not operations and isinstance(patch, Mapping) and patch.get("op"):
                operations = [patch]
            LOGGER.info(
                "[canvas.patch] start user_id=%s canvas_id=%s canvas_name=%s base_revision=%s current_revision=%s actor=%s ops=%s",
                self.user_id,
                canvas_id,
                canvas_name,
                base_revision,
                int(current.get("revision") or 0),
                actor,
                [str(op.get("op") or "") for op in operations if isinstance(op, Mapping)],
            )
            if base_revision is not None:
                expected_revision = int(base_revision)
                if expected_revision != int(current.get("revision") or 0):
                    current_projection = self.projection(current)
                    LOGGER.warning(
                        "[canvas.patch.conflict] user_id=%s canvas_id=%s canvas_name=%s expected_revision=%s current_revision=%s actor=%s ops=%s",
                        self.user_id,
                        canvas_id,
                        canvas_name,
                        expected_revision,
                        int(current.get("revision") or 0),
                        actor,
                        [str(op.get("op") or "") for op in operations if isinstance(op, Mapping)],
                    )
                    return {
                        "ok": False,
                        "error": "canvas_revision_conflict",
                        "user_id": self.user_id,
                        "canvas_id": canvas_id,
                        "canvas_name": canvas_name,
                        "expected_revision": expected_revision,
                        "current_revision": int(current.get("revision") or 0),
                        "canvas": current,
                        "projection": current_projection,
                    }
            next_canvas = self.apply_patch(
                canvas=current,
                patch=patch,
                canvas_id=canvas_id,
                canvas_name=canvas_name,
                actor=actor,
            )
            if int(next_canvas.get("revision") or 0) == int(current.get("revision") or 0):
                rel_latest = self.latest_relpath(canvas_id=canvas_id)
                rel_revision = self.revision_relpath(canvas_id=canvas_id, revision=int(current.get("revision") or 0))
                result = {
                    "canvas": next_canvas,
                    "canvas_ref": self.canvas_uri(canvas_name=canvas_name, revision=int(current.get("revision") or 0)),
                    "latest_ref": self.canvas_uri(canvas_name=canvas_name, revision=None),
                    "storage_uri": "",
                    "latest_storage_uri": "",
                    "key": rel_revision,
                    "latest_key": rel_latest,
                    "noop": True,
                }
                LOGGER.info(
                    "[canvas.patch] noop user_id=%s canvas_id=%s canvas_name=%s revision=%s actor=%s",
                    self.user_id,
                    canvas_id,
                    canvas_name,
                    int(current.get("revision") or 0),
                    actor,
                )
            else:
                result = self.write_document(canvas=next_canvas, canvas_id=canvas_id, canvas_name=canvas_name)
        projection = self.projection(result["canvas"])
        changed = [] if result.get("noop") else (
            (result["canvas"].get("history") or [])[-1:] if isinstance(result["canvas"].get("history"), list) else []
        )
        changed_rows = []
        if changed and isinstance(changed[0], Mapping):
            raw_changed = changed[0].get("changed") if isinstance(changed[0].get("changed"), list) else []
            changed_rows = [dict(row) for row in raw_changed if isinstance(row, Mapping)]
        changed_cards = _changed_cards(result["canvas"], changed_rows)
        LOGGER.info(
            "[canvas.patch] applied user_id=%s canvas_id=%s canvas_name=%s revision=%s actor=%s changed=%s",
            self.user_id,
            canvas_id,
            canvas_name,
            int(result["canvas"].get("revision") or 0),
            actor,
            changed_rows,
        )
        return {
            "ok": True,
            **result,
            "changed": changed,
            "changed_cards": changed_cards,
            "noop": bool(result.get("noop")),
            "projection": projection,
            "canvas_uri": projection.get("canvas_uri") or "",
            "ui_event": {
                "type": self.ui_event_type,
                "source": "canvas.patch",
                "canvas_name": canvas_name,
                "canvas_id": result["canvas"].get("canvas_id"),
                "revision": int(result["canvas"].get("revision") or 0),
                "canvas_uri": projection.get("canvas_uri") or "",
                "canvas_ref": result["canvas_ref"],
                "latest_ref": result["latest_ref"],
                "changed": changed,
                "changed_cards": changed_cards,
                "projection": projection,
            },
        }

    def state_event(
        self,
        *,
        canvas: Mapping[str, Any],
        canvas_ref: str,
        latest_ref: str,
        agent_id: str,
        surface: str,
    ) -> Dict[str, Any]:
        canvas_name = str(canvas.get("canvas_name") or DEFAULT_CANVAS_NAME)
        revision = int(canvas.get("revision") or 0)
        canvas_uri = self.canvas_uri(canvas_name=canvas_name, revision=revision)
        return {
            "event_id": timestamp_id("evt"),
            "type": "event.canvas",
            "event_source_id": self.state_event_source_id,
            "reactive": False,
            "agent_id": agent_id,
            "payload": {
                "mime": CANVAS_MIME,
                "event_ref": canvas_ref,
                "event": {
                    "canvas_id": str(canvas.get("canvas_id") or ""),
                    "canvas_name": canvas_name,
                    "canvas_uri": canvas_uri,
                    "owner_user_id": str(canvas.get("owner_user_id") or ""),
                    "revision": revision,
                    "canvas_ref": canvas_ref,
                    "latest_ref": latest_ref,
                    "surface": surface,
                    "projection": self.projection(canvas),
                },
            },
        }
