# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

from __future__ import annotations

import asyncio
import json
import pathlib
import re
import shutil
from typing import Any, Dict, List, Optional

from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace.references import (
    ARTIFACT_NAMESPACE_ATTACHMENTS,
    ARTIFACT_NAMESPACE_FILES,
    ARTIFACT_NAMESPACE_PROJECTS,
    ARTIFACT_NAMESPACE_SNAPSHOTS,
    CONVERSATION_FILE_REF_PREFIX,
    build_physical_artifact_path,
    is_turn_id,
    physical_path_to_logical_path,
    split_logical_artifact_ref,
    split_logical_artifact_path,
    split_physical_artifact_ref,
    split_physical_artifact_path,
    unscoped_logical_artifact_path,
)
from kdcube_ai_app.apps.chat.sdk.runtime.harness.workspace import artifact_outdir_for, resolve_artifact_path

WORKSPACE_IMPLEMENTATION_CUSTOM = "custom"
WORKSPACE_IMPLEMENTATION_GIT = "git"

_TEXT_MIMES = {
    "text/plain", "text/markdown", "text/x-markdown", "text/html", "text/css",
    "text/csv", "text/tab-separated-values", "text/xml",
    "application/json", "application/xml",
    "application/yaml", "application/x-yaml",
    "application/javascript", "application/x-javascript",
    "application/x-python", "text/x-python",
    "application/sql", "text/x-sql",
}

_TURN_ID_PATTERN = (
    r"(?:turn_[A-Za-z0-9_.:-]+|telegram_turn_[A-Za-z0-9_.:-]+|"
    r"\d{4}-\d{2}-\d{2}-\d{2}-\d{2}(?:-\d{2})?(?:-\d{3,6})?)"
)
_CONVERSATION_ID_PATTERN = r"conv_[A-Za-z0-9_.:-]+"
_ARTIFACT_PHYSICAL_ROOT_PATTERN = r"(?:git/(?:projects|snapshots)|files|attachments|external)"
_CODE_PATH_RE = re.compile(
    rf"((?:{_CONVERSATION_ID_PATTERN}/)?{_TURN_ID_PATTERN}/{_ARTIFACT_PHYSICAL_ROOT_PATTERN}/[^\s'\"\)\];,]+)"
)
_PATH_TOKEN_RE = re.compile(r"[^\s'\"\)\];,]+")
_UNQUALIFIED_ARTIFACT_PREFIXES = ("git/projects/", "files/", "git/snapshots/", "attachments/")
_FETCH_CTX_PATH_RE = re.compile(r"([a-z]{2}:[A-Za-z0-9_./\\-]+)")
_TURN_ROOT_RE = re.compile(rf"\b({_TURN_ID_PATTERN})\b")


def normalize_workspace_implementation(value: Any) -> str:
    raw = str(value or WORKSPACE_IMPLEMENTATION_CUSTOM).strip().lower().replace("-", "_")
    if raw in {WORKSPACE_IMPLEMENTATION_GIT, "workspace_git"}:
        return WORKSPACE_IMPLEMENTATION_GIT
    return WORKSPACE_IMPLEMENTATION_CUSTOM


def get_workspace_implementation(runtime_ctx: Any | None) -> str:
    return normalize_workspace_implementation(getattr(runtime_ctx, "workspace_implementation", None))


def extract_code_file_paths(code: str, *, turn_id: str = "") -> tuple[List[str], List[str]]:
    """
    Return (paths, rewritten_paths). Paths are physical
    (`turn_<id>/git/projects/<rel>` or `turn_<id>/files/<rel>`).
    Relative artifact-role paths are rewritten to current turn_id.
    """
    if not isinstance(code, str) or not code.strip():
        return [], []
    found = [m.group(1) for m in _CODE_PATH_RE.finditer(code)]
    rewritten: List[str] = []

    for m in _PATH_TOKEN_RE.finditer(code):
        raw = m.group(0)
        if any(raw.startswith(prefix) for prefix in _UNQUALIFIED_ARTIFACT_PREFIXES):
            rewritten.append(f"{turn_id}/{raw}" if turn_id else raw)

    cleaned: List[str] = []
    for p in found + rewritten:
        cleaned.append(p.rstrip(")];,"))

    seen = set()
    out: List[str] = []
    current_projects_prefix = f"{turn_id}/{ARTIFACT_NAMESPACE_PROJECTS}/" if turn_id else ""
    current_files_prefix = f"{turn_id}/{ARTIFACT_NAMESPACE_FILES}/" if turn_id else ""
    current_snapshots_prefix = f"{turn_id}/{ARTIFACT_NAMESPACE_SNAPSHOTS}/" if turn_id else ""
    current_att_prefix = f"{turn_id}/attachments/" if turn_id else ""
    current_external_prefix = f"{turn_id}/external/" if turn_id else ""
    for p in cleaned:
        if p in seen:
            continue
        seen.add(p)
        tid, namespace, rel = split_physical_artifact_path(p)
        if not (tid and namespace and rel):
            continue
        if (current_projects_prefix and p.startswith(current_projects_prefix)) or (
            current_files_prefix and p.startswith(current_files_prefix)
        ) or (
            current_snapshots_prefix and p.startswith(current_snapshots_prefix)
        ) or (
            current_att_prefix and p.startswith(current_att_prefix)
        ) or (
            current_external_prefix and p.startswith(current_external_prefix)
        ):
            continue
        out.append(p)
    return out, rewritten


def extract_fetch_ctx_paths(code: str) -> List[str]:
    if not isinstance(code, str) or not code.strip():
        return []
    found = [m.group(1) for m in _FETCH_CTX_PATH_RE.finditer(code)]
    out: List[str] = []
    seen = set()
    for p in found:
        if not p or ":" not in p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def extract_workspace_turn_roots(code: str) -> List[str]:
    if not isinstance(code, str) or not code.strip():
        return []
    out: List[str] = []
    seen = set()
    for m in _TURN_ROOT_RE.finditer(code):
        turn_id = m.group(1)
        if not is_turn_id(turn_id) or turn_id in seen:
            continue
        seen.add(turn_id)
        out.append(turn_id)
    return out


def _safe_relpath(path_value: str) -> bool:
    try:
        p = pathlib.PurePosixPath(path_value)
        if path_value.startswith(("/", "\\")):
            return False
        if any(part == ".." for part in p.parts):
            return False
        return True
    except Exception:
        return False


def _infer_physical_from_fi(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        return ""
    p = path.strip()
    conversation_id, tid, namespace, rel = split_logical_artifact_ref(p)
    if tid and rel:
        physical = build_physical_artifact_path(
            turn_id=tid,
            namespace=namespace,
            relpath=rel,
            conversation_id=conversation_id,
        )
        if physical:
            return physical
    if p.startswith(CONVERSATION_FILE_REF_PREFIX):
        rel = p[len(CONVERSATION_FILE_REF_PREFIX):].strip().lstrip("/")
        if rel and _safe_relpath(rel):
            return rel
    if ":" in p:
        return ""
    if p and _safe_relpath(p):
        return p
    return ""


def _guess_mime_from_path(path: str) -> str:
    try:
        import mimetypes
        guess, _ = mimetypes.guess_type(path)
        guess = (guess or "").strip()
        if guess and _is_text_mime(guess):
            return guess
        ext = pathlib.Path(path).suffix.lower().lstrip(".")
        # What the host's own table knows differs from machine to machine: the platform's image has no
        # entry for ".log" and calls ".toml" something that doesn't read as text.
        text_exts = {
            "md": "text/markdown",
            "markdown": "text/markdown",
            "txt": "text/plain",
            "rst": "text/plain",
            "yaml": "text/plain",
            "yml": "text/plain",
            "json": "application/json",
            "toml": "text/plain",
            "ini": "text/plain",
            "cfg": "text/plain",
            "conf": "text/plain",
            "properties": "text/plain",
            "log": "text/plain",
            "err": "text/plain",
            "diff": "text/plain",
            "patch": "text/plain",
            "jsonl": "text/plain",
            "ndjson": "text/plain",
            "csv": "text/csv",
            "tsv": "text/tab-separated-values",
            "sql": "text/x-sql",
            "tf": "text/plain",
            "hcl": "text/plain",
            "go": "text/plain",
            "rs": "text/plain",
            "java": "text/plain",
            "kt": "text/plain",
            "swift": "text/plain",
            "c": "text/plain",
            "h": "text/plain",
            "cpp": "text/plain",
            "hpp": "text/plain",
            "cs": "text/plain",
            "rb": "text/plain",
            "php": "text/plain",
            "lua": "text/plain",
            "r": "text/plain",
            "scala": "text/plain",
            "vue": "text/plain",
            "py": "text/x-python",
            "js": "text/javascript",
            "ts": "text/plain",
            "tsx": "text/plain",
            "jsx": "text/plain",
            "html": "text/html",
            "css": "text/css",
            "sh": "text/x-shellscript",
            "mmd": "text/plain",
            "mermaid": "text/plain",
        }
        return text_exts.get(ext) or guess
    except Exception:
        return ""


def _is_text_mime(m: str | None) -> bool:
    m = (m or "").lower().strip()
    if m in _TEXT_MIMES:
        return True
    return m.startswith("text/") or m.endswith("+json") or m.endswith("+xml")


def workspace_lineage_segments(runtime_ctx: Any) -> Dict[str, str]:
    def _seg(value: Any, fallback: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            raw = fallback
        raw = raw.replace("/", "_")
        raw = re.sub(r"[^A-Za-z0-9._@-]+", "_", raw)
        return raw.strip("._-") or fallback

    return {
        "tenant": _seg(getattr(runtime_ctx, "tenant", None), "tenant"),
        "project": _seg(getattr(runtime_ctx, "project", None), "project"),
        "user_id": _seg(getattr(runtime_ctx, "user_id", None), "user"),
        "conversation_id": _seg(getattr(runtime_ctx, "conversation_id", None), "conversation"),
    }


def workspace_version_ref(runtime_ctx: Any, version_id: str) -> str:
    segs = workspace_lineage_segments(runtime_ctx)
    version = str(version_id or "").strip()
    if not version:
        return ""
    return (
        f"refs/kdcube/{segs['tenant']}/{segs['project']}/"
        f"{segs['user_id']}/{segs['conversation_id']}/versions/{version}"
    )


def workspace_lineage_branch_ref(runtime_ctx: Any) -> str:
    segs = workspace_lineage_segments(runtime_ctx)
    return (
        f"refs/heads/kdcube/{segs['tenant']}/{segs['project']}/"
        f"{segs['user_id']}/{segs['conversation_id']}"
    )


def workspace_turn_root(*, runtime_ctx: Any) -> pathlib.Path:
    outdir_raw = str(getattr(runtime_ctx, "outdir", "") or "").strip()
    turn_id = str(getattr(runtime_ctx, "turn_id", "") or "").strip()
    if not outdir_raw or not turn_id:
        return pathlib.Path("")
    outdir = artifact_outdir_for(pathlib.Path(outdir_raw))
    return outdir / turn_id


def current_turn_files_root(*, runtime_ctx: Any) -> pathlib.Path:
    outdir_raw = str(getattr(runtime_ctx, "outdir", "") or "").strip()
    turn_id = str(getattr(runtime_ctx, "turn_id", "") or "").strip()
    if not outdir_raw or not turn_id:
        return pathlib.Path("")
    return artifact_outdir_for(pathlib.Path(outdir_raw)) / turn_id / ARTIFACT_NAMESPACE_PROJECTS


def current_turn_files_nonempty(*, runtime_ctx: Any) -> bool:
    files_root = current_turn_files_root(runtime_ctx=runtime_ctx)
    if not files_root.exists():
        return False
    try:
        next(files_root.iterdir())
        return True
    except StopIteration:
        return False
    except Exception:
        return True


def list_materialized_turn_roots(*, runtime_ctx: Any) -> List[str]:
    outdir_raw = str(getattr(runtime_ctx, "outdir", "") or "").strip()
    if not outdir_raw:
        return []
    outdir = artifact_outdir_for(pathlib.Path(outdir_raw), create=False)
    if not outdir.exists():
        return []
    names: List[str] = []
    for child in outdir.iterdir():
        if not child.is_dir():
            continue
        name = child.name
        if not is_turn_id(name):
            continue
        names.append(name)
    names.sort()
    return names


def summarize_current_turn_scopes(*, runtime_ctx: Any) -> List[Dict[str, Any]]:
    turn_root = workspace_turn_root(runtime_ctx=runtime_ctx)
    files_root = turn_root / ARTIFACT_NAMESPACE_PROJECTS
    if not files_root.exists():
        return []
    out: List[Dict[str, Any]] = []
    for child in sorted(files_root.iterdir(), key=lambda p: p.name.lower()):
        if child.is_file():
            out.append({"scope": child.name, "files": 1, "kind": "file"})
            continue
        if not child.is_dir():
            continue
        file_count = 0
        for nested in child.rglob("*"):
            if nested.is_file():
                file_count += 1
        out.append({"scope": f"{child.name}/", "files": file_count, "kind": "dir"})
    return out


def latest_workspace_publish_event(
    blocks: List[Dict[str, Any]],
    *,
    turn_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    for blk in reversed(blocks or []):
        if not isinstance(blk, dict):
            continue
        if (blk.get("type") or "").strip() != "react.workspace.publish":
            continue
        blk_turn = str(blk.get("turn_id") or blk.get("turn") or "").strip()
        if turn_id and blk_turn != turn_id:
            continue
        payload: Dict[str, Any] = {}
        text = blk.get("text")
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    payload.update(parsed)
            except Exception:
                pass
        meta = blk.get("meta") if isinstance(blk.get("meta"), dict) else {}
        if "status" not in payload and meta.get("status"):
            payload["status"] = meta.get("status")
        if "turn_id" not in payload and blk_turn:
            payload["turn_id"] = blk_turn
        if payload:
            return payload
        return {"turn_id": blk_turn, "status": str(meta.get("status") or "").strip()}
    return None


def latest_workspace_checkout_event(
    blocks: List[Dict[str, Any]],
    *,
    turn_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    for blk in reversed(blocks or []):
        if not isinstance(blk, dict):
            continue
        if (blk.get("type") or "").strip() != "react.workspace.checkout":
            continue
        blk_turn = str(blk.get("turn_id") or blk.get("turn") or "").strip()
        if turn_id and blk_turn != turn_id:
            continue
        payload: Dict[str, Any] = {}
        text = blk.get("text")
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    payload.update(parsed)
            except Exception:
                pass
        if "turn_id" not in payload and blk_turn:
            payload["turn_id"] = blk_turn
        return payload or {"turn_id": blk_turn}
    return None


def physical_to_logical_artifact_path(path: str) -> str:
    return physical_path_to_logical_path(path)


async def hydrate_workspace_paths(
    *,
    ctx_browser: Any,
    paths: List[str],
    outdir: pathlib.Path,
    conversation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Materialize requested physical workspace paths using the configured implementation.
    Text workspace namespaces under <turn>/git/projects and <turn>/git/snapshots may come
    from the git-backed workspace when configured, with hosted artifact/turn-log
    rehost as the fallback path. Produced files and attachments always use the
    custom artifact/hosting path.
    """
    normalized = [str(p).strip() for p in (paths or []) if isinstance(p, str) and str(p).strip()]
    if not normalized:
        return {"rehosted": [], "missing": [], "errors": []}

    if not conversation_id:
        grouped_by_conversation: Dict[str, List[str]] = {}
        unscoped_paths: List[str] = []
        for path in normalized:
            embedded_conversation_id, _, _, _ = split_physical_artifact_ref(path)
            if embedded_conversation_id:
                grouped_by_conversation.setdefault(embedded_conversation_id, []).append(path)
            else:
                unscoped_paths.append(path)
        if grouped_by_conversation:
            merged = {"rehosted": [], "missing": [], "errors": []}

            async def _merge_group(payload: Dict[str, Any] | None) -> None:
                if not isinstance(payload, dict):
                    return
                for key in ("rehosted", "missing", "errors"):
                    merged[key].extend(list(payload.get(key) or []))

            if unscoped_paths:
                await _merge_group(await hydrate_workspace_paths(
                    ctx_browser=ctx_browser,
                    paths=unscoped_paths,
                    outdir=outdir,
                    conversation_id=None,
                ))
            for embedded_conversation_id, scoped_paths in grouped_by_conversation.items():
                await _merge_group(await hydrate_workspace_paths(
                    ctx_browser=ctx_browser,
                    paths=scoped_paths,
                    outdir=outdir,
                    conversation_id=embedded_conversation_id,
                ))
            for key in ("rehosted", "missing", "errors"):
                merged[key] = list(dict.fromkeys(merged[key]))
            return merged

    outdir = artifact_outdir_for(outdir)

    workspace_paths: List[str] = []
    other_paths: List[str] = []
    for path in normalized:
        _, _, namespace, _ = split_physical_artifact_ref(path)
        if (
            namespace in {ARTIFACT_NAMESPACE_PROJECTS, ARTIFACT_NAMESPACE_SNAPSHOTS}
            or f"/{ARTIFACT_NAMESPACE_PROJECTS}/" in path
            or path.endswith(f"/{ARTIFACT_NAMESPACE_PROJECTS}")
            or f"/{ARTIFACT_NAMESPACE_SNAPSHOTS}/" in path
            or path.endswith(f"/{ARTIFACT_NAMESPACE_SNAPSHOTS}")
        ):
            workspace_paths.append(path)
        else:
            other_paths.append(path)

    result = {"rehosted": [], "missing": [], "errors": []}
    runtime_ctx = getattr(ctx_browser, "runtime_ctx", None)
    impl = get_workspace_implementation(runtime_ctx)

    async def _merge(payload: Dict[str, Any] | None) -> None:
        if not isinstance(payload, dict):
            return
        result["rehosted"].extend(list(payload.get("rehosted") or []))
        result["missing"].extend(list(payload.get("missing") or []))
        result["errors"].extend(list(payload.get("errors") or []))

    if workspace_paths:
        if impl == WORKSPACE_IMPLEMENTATION_GIT:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.solution_workspace import (
                resolve_logical_artifact,
                rehost_files_from_timeline,
            )
            from kdcube_ai_app.apps.chat.sdk.solutions.react.git_workspace import hydrate_files_from_git_workspace

            git_candidate_paths: List[str] = []
            custom_candidate_paths: List[str] = []
            for physical in workspace_paths:
                logical = physical_to_logical_artifact_path(physical)
                artifact = await resolve_logical_artifact(
                    ctx_browser=ctx_browser,
                    path=logical,
                    conversation_id=conversation_id,
                ) if logical else None
                mime = (
                    (artifact.get("mime") or "").strip()
                    if isinstance(artifact, dict)
                    else _guess_mime_from_path(physical)
                )
                if mime and not _is_text_mime(mime):
                    custom_candidate_paths.append(physical)
                    continue
                git_candidate_paths.append(physical)

            if git_candidate_paths:
                git_result = await hydrate_files_from_git_workspace(
                    ctx_browser=ctx_browser,
                    paths=git_candidate_paths,
                    outdir=outdir,
                )
                result["rehosted"].extend(list(git_result.get("rehosted") or []))
                if git_result.get("missing") or git_result.get("errors"):
                    fallback_result = await rehost_files_from_timeline(
                        ctx_browser=ctx_browser,
                        paths=git_candidate_paths,
                        outdir=outdir,
                        conversation_id=conversation_id,
                    )
                    await _merge(fallback_result)
                    if not fallback_result.get("rehosted"):
                        result["errors"].extend(list(git_result.get("errors") or []))
                    result["missing"].extend(list(git_result.get("missing") or []))
                else:
                    result["missing"].extend(list(git_result.get("missing") or []))
                    result["errors"].extend(list(git_result.get("errors") or []))
            if custom_candidate_paths:
                await _merge(await rehost_files_from_timeline(
                    ctx_browser=ctx_browser,
                    paths=custom_candidate_paths,
                    outdir=outdir,
                    conversation_id=conversation_id,
                ))
        else:
            from kdcube_ai_app.apps.chat.sdk.solutions.react.solution_workspace import rehost_files_from_timeline

            await _merge(await rehost_files_from_timeline(
                ctx_browser=ctx_browser,
                paths=workspace_paths,
                outdir=outdir,
                conversation_id=conversation_id,
            ))

    if other_paths:
        from kdcube_ai_app.apps.chat.sdk.solutions.react.solution_workspace import rehost_files_from_timeline

        await _merge(await rehost_files_from_timeline(
            ctx_browser=ctx_browser,
            paths=other_paths,
            outdir=outdir,
            conversation_id=conversation_id,
        ))

    result["rehosted"] = list(dict.fromkeys(result["rehosted"]))
    result["missing"] = [
        missing
        for missing in list(dict.fromkeys(result["missing"]))
        if not any(
            str(rehosted or "").strip() == str(missing or "").strip().rstrip("/")
            or str(rehosted or "").strip().startswith(f"{str(missing or '').strip().rstrip('/')}/")
            for rehosted in result["rehosted"]
        )
    ]
    result["errors"] = list(dict.fromkeys(result["errors"]))
    return result


def _parse_checkout_file_ref(path: str) -> Optional[Dict[str, str]]:
    raw = str(path or "").strip()
    if not raw.startswith(CONVERSATION_FILE_REF_PREFIX):
        return None
    conversation_id, turn_id, namespace, rel = split_logical_artifact_ref(raw)
    if turn_id and namespace == ARTIFACT_NAMESPACE_PROJECTS and rel:
        physical_path = build_physical_artifact_path(
            turn_id=turn_id,
            namespace=namespace,
            relpath=rel.strip("/"),
            conversation_id=conversation_id,
        )
        return {
            "logical_path": raw,
            **({"conversation_id": conversation_id} if conversation_id else {}),
            "turn_id": turn_id,
            "rel": rel.strip("/"),
            "physical_path": physical_path,
        }
    logical = unscoped_logical_artifact_path(raw)[len(CONVERSATION_FILE_REF_PREFIX):].strip()
    project_suffix = f".{ARTIFACT_NAMESPACE_PROJECTS}"
    if logical.endswith(project_suffix):
        turn_id = logical[: -len(project_suffix)].strip()
        if turn_id:
            return {
                "logical_path": raw,
                **({"conversation_id": conversation_id} if conversation_id else {}),
                "turn_id": turn_id,
                "rel": "",
                "physical_path": build_physical_artifact_path(
                    turn_id=turn_id,
                    namespace=ARTIFACT_NAMESPACE_PROJECTS,
                    relpath=".",
                    conversation_id=conversation_id,
                ).rstrip("/."),
            }
    project_suffix_slash = f"{project_suffix}/"
    if logical.endswith(project_suffix_slash):
        turn_id = logical[: -len(project_suffix_slash)].strip()
        if turn_id:
            return {
                "logical_path": raw,
                **({"conversation_id": conversation_id} if conversation_id else {}),
                "turn_id": turn_id,
                "rel": "",
                "physical_path": build_physical_artifact_path(
                    turn_id=turn_id,
                    namespace=ARTIFACT_NAMESPACE_PROJECTS,
                    relpath=".",
                    conversation_id=conversation_id,
                ).rstrip("/."),
            }
    return None


def normalize_checkout_requests(
    *,
    raw_paths: List[Any] | None,
    current_turn_id: str = "",
) -> tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    accepted: List[Dict[str, str]] = []
    invalid: List[Dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _accept(entry: Dict[str, str]) -> None:
        key = (entry.get("conversation_id", ""), entry["turn_id"], entry["rel"])
        if key in seen:
            return
        seen.add(key)
        accepted.append(entry)

    requested: List[Dict[str, str]] = []
    for raw_path in (raw_paths or []):
        if isinstance(raw_path, dict):
            path = str(raw_path.get("path") or "").strip()
            if not path:
                continue
            requested.append({"path": path})
            continue
        path = str(raw_path).strip()
        if path:
            requested.append({"path": path})
    if requested:
        for req in requested:
            raw = req["path"]
            parsed = _parse_checkout_file_ref(raw)
            if not parsed:
                invalid.append({
                    "path": raw,
                    "reason": "react.checkout accepts conv:fi:conv_<conversation_id>.turn_<id>.git/projects/<scope-or-path> refs only",
                })
                continue
            if current_turn_id and parsed["turn_id"] == current_turn_id:
                invalid.append({
                    "path": raw,
                    "reason": "react.checkout cannot use current-turn conv:fi: refs as checkout sources",
                })
                continue
            _accept(parsed)
        return accepted, invalid

    return accepted, invalid


def normalize_checkout_mode(value: Any) -> str:
    raw = str(value or "replace").strip().lower()
    if raw == "overlay":
        return "overlay"
    return "replace"


def _tree_summary_for_relpaths(paths: List[str], *, max_files: int = 80) -> Dict[str, Any]:
    clean_paths = sorted({str(p or "").strip().strip("/") for p in paths if str(p or "").strip().strip("/")})
    shown_paths = clean_paths[:max_files]
    tree: Dict[str, Any] = {}
    for rel in shown_paths:
        cursor = tree
        for part in [p for p in rel.split("/") if p]:
            cursor = cursor.setdefault(part, {})

    lines: List[str] = []

    def _emit(node: Dict[str, Any], depth: int = 0) -> None:
        for name in sorted(node):
            children = node.get(name)
            suffix = "/" if isinstance(children, dict) and children else ""
            lines.append(f"{'  ' * depth}{name}{suffix}")
            if isinstance(children, dict) and children:
                _emit(children, depth + 1)

    _emit(tree)
    omitted = max(0, len(clean_paths) - len(shown_paths))
    if omitted:
        lines.append(f"... (+{omitted} more files)")
    return {
        "file_count": len(clean_paths),
        "tree": "\n".join(lines),
        "tree_truncated": bool(omitted),
        "omitted_files": omitted,
    }


async def checkout_workspace_paths(
    *,
    ctx_browser: Any,
    requests: List[Dict[str, str]],
    outdir: pathlib.Path,
    mode: str = "replace",
) -> Dict[str, Any]:
    runtime_ctx = getattr(ctx_browser, "runtime_ctx", None)
    if runtime_ctx is None:
        return {"mode": mode, "checked_out_from": [], "materialized": [], "missing": [], "errors": ["missing_runtime_ctx"]}
    turn_id = str(getattr(runtime_ctx, "turn_id", "") or "").strip()
    if not turn_id:
        return {"mode": mode, "checked_out_from": [], "materialized": [], "missing": [], "errors": ["missing_turn_id"]}
    mode = normalize_checkout_mode(mode)

    impl = get_workspace_implementation(runtime_ctx)
    if impl == WORKSPACE_IMPLEMENTATION_GIT:
        from kdcube_ai_app.apps.chat.sdk.solutions.react.git_workspace import ensure_current_turn_git_workspace

        await ensure_current_turn_git_workspace(
            runtime_ctx=runtime_ctx,
            outdir=outdir,
        )

    artifact_outdir = artifact_outdir_for(outdir)
    files_root = artifact_outdir / turn_id / ARTIFACT_NAMESPACE_PROJECTS
    if mode == "replace" and current_turn_files_nonempty(runtime_ctx=runtime_ctx):
        return {
            "mode": mode,
            "checked_out_from": [str(item.get("logical_path") or "").strip() for item in requests],
            "materialized": [],
            "missing": [],
            "errors": ["workspace_checkout_nonempty"],
        }

    staged_sources: List[Dict[str, str]] = []
    missing: List[Dict[str, str]] = []
    errors: List[str] = []

    for req in requests:
        source_physical = str(req.get("physical_path") or "").strip()
        logical_path = str(req.get("logical_path") or "").strip()
        rel = str(req.get("rel") or "").strip().strip("/")
        if not source_physical or not logical_path:
            continue
        source_prefix = source_physical.rstrip("/")
        source_path = resolve_artifact_path(outdir, source_prefix)
        matched: List[str] = []
        if source_path.is_file():
            matched.append(source_prefix)
        elif source_path.is_dir():
            try:
                for child in source_path.rglob("*"):
                    if not child.is_file():
                        continue
                    matched.append(str(child.relative_to(artifact_outdir)).replace("\\", "/"))
            except Exception as exc:
                errors.append(f"checkout_scan_failed:{source_prefix}:{exc}")
        if not matched:
            pull_payload = {"paths": [logical_path]}
            missing.append({
                "logical_path": logical_path,
                **({"conversation_id": req.get("conversation_id")} if req.get("conversation_id") else {}),
                "physical_path": source_physical,
                "kind": ARTIFACT_NAMESPACE_PROJECTS,
                "reason": "source_not_materialized",
                "pull_hint": f"react.pull({json.dumps(pull_payload, ensure_ascii=False)})",
            })
            continue
        for matched_physical in matched:
            rel_after = matched_physical.split(f"/{ARTIFACT_NAMESPACE_PROJECTS}/", 1)[1] if f"/{ARTIFACT_NAMESPACE_PROJECTS}/" in matched_physical else rel
            staged_sources.append({
                "source_physical": matched_physical,
                "target_physical": f"{turn_id}/{ARTIFACT_NAMESPACE_PROJECTS}/{rel_after}",
                "logical_path": logical_path,
            })

    if missing or errors:
        if missing:
            errors.append("checkout_requires_pull")
        return {
            "mode": mode,
            "checked_out_from": [str(item.get("logical_path") or "").strip() for item in requests],
            "materialized": [],
            "missing": missing,
            "errors": list(dict.fromkeys(errors)),
        }

    if mode == "replace" and files_root.exists():
        shutil.rmtree(files_root)
    files_root.mkdir(parents=True, exist_ok=True)

    materialized_targets: List[str] = []
    checkout_counts: Dict[str, int] = {}
    for item in staged_sources:
        source_physical = item["source_physical"]
        target_physical = item["target_physical"]
        src = resolve_artifact_path(outdir, source_physical)
        dst = resolve_artifact_path(outdir, target_physical, prefer_existing=False)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        materialized_targets.append(target_physical)
        source_logical = str(item.get("logical_path") or "").strip()
        if source_logical:
            checkout_counts[source_logical] = checkout_counts.get(source_logical, 0) + 1

    current_files_prefix = f"{turn_id}/{ARTIFACT_NAMESPACE_PROJECTS}/"
    target_rels = [
        p[len(current_files_prefix):]
        for p in materialized_targets
        if p.startswith(current_files_prefix)
    ]
    materialized = _tree_summary_for_relpaths(target_rels)
    materialized.update({
        "target_root": f"{turn_id}/{ARTIFACT_NAMESPACE_PROJECTS}",
        "target_logical_root": f"{CONVERSATION_FILE_REF_PREFIX}{turn_id}.{ARTIFACT_NAMESPACE_PROJECTS}/",
        "path_rule": {
            "physical": f"{turn_id}/{ARTIFACT_NAMESPACE_PROJECTS}/<path shown in tree>",
            "logical": f"{CONVERSATION_FILE_REF_PREFIX}{turn_id}.{ARTIFACT_NAMESPACE_PROJECTS}/<path shown in tree>",
        },
    })
    checked_out = [
        {
            "source": source,
            "files": count,
        }
        for source, count in sorted(checkout_counts.items())
    ]

    return {
        "mode": mode,
        "checked_out_from": [str(item.get("logical_path") or "").strip() for item in requests],
        "checked_out": checked_out,
        "materialized": materialized,
        "missing": [],
        "errors": [],
    }
