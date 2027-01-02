# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The productivity tools that come straight from the tables of the named services.

Each named service keeps one table of its actions: name, description, fields,
rights, and in one word what an action does (``kind``). An action that has no
tool written by hand gets one here, read from that table: a new action needs no
code on this surface. ``LEFT_OUT`` is the one place that names an action
without a tool, with its reason.

What an action does decides what its tool says to a host:

- ``reads``: it changes nothing;
- ``changes``: it writes to nobody, shows nothing to anybody new and takes
  nothing away for good;
- ``sends``: it goes out to people, or gives somebody access. A person is asked
  each time;
- ``deletes``: it takes away for good. It carries a host's mark for that, so a
  project has to allow it on its own;
- no word, or another one: it counts as ``deletes`` and is never taken for harmless.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Annotated, Any

from pydantic import Field

from connection_hub.mcp_metadata import destructive_annotations, read_only_annotations, write_annotations
from kdcube_ai_app.apps.chat.sdk.integrations.docs.named_service import (
    DOCS_CONNECTED_ACCOUNT_REQUIREMENTS,
    DOCS_SCHEMA,
)
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin.named_service import (
    LINKEDIN_CONNECTED_ACCOUNT_REQUIREMENTS,
    LINKEDIN_SCHEMA,
)
from kdcube_ai_app.apps.chat.sdk.integrations.mail.named_service import (
    MAIL_CONNECTED_ACCOUNT_REQUIREMENTS,
    MAIL_SCHEMA,
)
from kdcube_ai_app.apps.chat.sdk.integrations.sheets.named_service import (
    SHEETS_CONNECTED_ACCOUNT_REQUIREMENTS,
    SHEETS_SCHEMA,
)
from kdcube_ai_app.apps.chat.sdk.integrations.slack.named_service import (
    SLACK_CONNECTED_ACCOUNT_REQUIREMENTS,
    SLACK_SCHEMA,
)

# The tables, each with the rights of its actions.
TABLES: dict[str, tuple[Mapping[str, Any], list[dict[str, Any]]]] = {
    "slack": (SLACK_SCHEMA, SLACK_CONNECTED_ACCOUNT_REQUIREMENTS),
    "mail": (MAIL_SCHEMA, MAIL_CONNECTED_ACCOUNT_REQUIREMENTS),
    "sheets": (SHEETS_SCHEMA, SHEETS_CONNECTED_ACCOUNT_REQUIREMENTS),
    "docs": (DOCS_SCHEMA, DOCS_CONNECTED_ACCOUNT_REQUIREMENTS),
    "linkedin": (LINKEDIN_SCHEMA, LINKEDIN_CONNECTED_ACCOUNT_REQUIREMENTS),
}

# An action whose tool written by hand has another name than ``productivity_<service>_<action>``.
WRITTEN_BY_HAND = {
    ("slack", "post_message"): "productivity_slack_post",
    ("slack", "upload_file"): "productivity_slack_upload",
    ("slack", "download_file"): "productivity_slack_file",
    ("mail", "request_upload"): "productivity_request_upload",
    ("mail", "download_attachments"): "productivity_mail_attachment",
    ("mail", "forward"): "productivity_mail_send",   # productivity_mail_prepare_forward gets it ready, so a person sees all of it
    ("docs", "upload_file"): "productivity_drive_upload_file",
    ("docs", "list_folder"): "productivity_drive_list_folder",
    ("linkedin", "publish_post"): "productivity_linkedin_post",
    ("linkedin", "publish_image_post"): "productivity_linkedin_post_image",
    ("linkedin", "publish_article_post"): "productivity_linkedin_post_article",
    ("linkedin", "publish_poll"): "productivity_linkedin_post_poll",
    ("linkedin", "publish_document_post"): "productivity_linkedin_post_document",
    ("linkedin", "publish_video_post"): "productivity_linkedin_post_video",
    ("linkedin", "add_comment"): "productivity_linkedin_comment",
    ("linkedin", "update_post_text"): "productivity_linkedin_edit_post",
}

_PART_OF_THE_UPLOAD = "A file that wasn't used goes by itself within the hour, so nobody has to take it back."
_COMPANY_PAGE = "Company pages aren't offered: LinkedIn gives their rights only to apps it has checked for that."
LEFT_OUT = {
    ("slack", "discard_upload"): _PART_OF_THE_UPLOAD,
    ("mail", "discard_upload"): _PART_OF_THE_UPLOAD,
    ("linkedin", "discard_upload"): _PART_OF_THE_UPLOAD,
    ("slack", "assistant_search_info"): (
        "It asks for the right to search private messages. productivity_slack_ai_search needs only the public one "
        "and says itself when the workspace has no AI search."
    ),
    ("linkedin", "publish_org_post"): _COMPANY_PAGE,
    ("linkedin", "list_org_posts"): _COMPANY_PAGE,
    ("linkedin", "read_post_engagement"): _COMPANY_PAGE,
}

# Where an action that sends always needs a tool written by hand, and why.
SENDS_BY_HAND = {
    "slack": "To which channels it may go, and in whose name, is checked in the tools that post.",
    **dict.fromkeys(("docs", "sheets"), (
        "It would share its right with the tools that only write. What a right can send counts for every tool that has it, "
        "so these would be gone from the projects. It needs a right of its own first.")),
}

KINDS = ("reads", "changes", "sends", "deletes")
_ANNOTATIONS = {"reads": read_only_annotations, "changes": write_annotations, "sends": write_annotations}
# Ways to give a file that ``files`` replaces: uploaded first, and the call only names it.
_FILE_FIELDS = ("files", "attachments", "attachments_base64", "attachment_paths", "content_base64", "file_path", "file_ref", "staged_ref")
_TAKES_FILES = ("files", "attachments")   # the fields of a service that take a list of files
_ADDRESSES = ("bcc", "cc", "to")
_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool, "array": list, "object": dict}
_PART = re.compile(r"<(\w+)>")

Enforce = Callable[..., Awaitable[dict[str, Any] | None]]
Call = Callable[[str, str, str, dict[str, Any]], Awaitable[Any]]
WithFiles = Callable[[str, list[dict[str, Any]] | None, str, Callable[[str], Awaitable[Any]]], Awaitable[dict[str, Any]]]


def tool_name(service: str, action: str) -> str:
    return WRITTEN_BY_HAND.get((service, action), f"productivity_{service}_{action}")


def _kind(row: Mapping[str, Any]) -> str:
    said = row.get("kind")
    return said if said in KINDS else "deletes"


def _fields(row: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The fields of an action. Some tables give only their names, some say more of each."""
    payload = row.get("payload") or {}
    return {name: dict(more) for name, more in payload.items()} if isinstance(payload, Mapping) else {name: {} for name in payload}


def _takes_object(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """Whether an action works on something that has an address of its own, and whether it has to be named."""
    said = str(row.get("object_ref") or "none")
    only_an_account = "<account_id>" in said and not set(_PART.findall(said)) - {"account_id", "provider"}
    return said != "none" and not only_an_account, " or " not in said


def _config(service: str, action: str, row: Mapping[str, Any], accounts: list[dict[str, Any]], label: tuple[str, str]) -> dict[str, Any]:
    kind, fields = _kind(row), _fields(row)
    says: dict[str, Any] = {}
    if service != "mail" or kind == "reads":
        says["others_text"] = True   # a tool that writes says it too, for it can quote the place it wrote to
    to = [name for name in _ADDRESSES if name in fields]
    if to:
        says["recipients"] = to
    if kind == "sends" and to:
        says["sends"] = True
    elif kind == "sends":
        says["publishes"] = True
    if kind == "sends":
        says["asked_only"] = True
    # A person who is asked sees text, not HTML; a file only when they can open it; and of what is sent on only its address.
    unseen = {"body_html"} & set(fields) | ({"files"} if set(fields) & set(_FILE_FIELDS) else set())
    if kind == "sends" and _takes_object(row)[0]:
        unseen.add("object_ref")
    not_given = sorted(unseen)
    if not_given:
        says["not_given"] = not_given
        if kind == "sends" and "files" in not_given:
            says["shown_files"] = ["files"]
    title = action.replace("_", " ").capitalize()
    config: dict[str, Any] = {
        "service": label, "label": f"{title} ({label[1]})", "description": str(row.get("description") or title), "says": says,
        "from_table": (service, action),
    }
    operation = f"object.action.{action}"
    if service == "mail":
        # Which mailbox it is, the person chooses: the surface's own way for mail finds the account. It asks for one right,
        # so an action that needs more, or names no address to check, is only for the mailbox's owner.
        rights = TABLES[service][0]["grant_hints"].get(operation) or []
        config["mail_need"] = (rights or ["mail:send"])[-1].split(":")[-1]
        config["stricter_way"] = len(rights) != 1 or (kind == "sends" and not to)
    else:
        config["connections"] = {"delegated_to_kdcube": {"connected_accounts": [
            {"provider_id": one["provider_id"], "claims": list(one["claims_by_operation"].get(operation) or one["claims"])}
            for one in accounts]}}
    return config


def table_tools(by_hand: Iterable[str], labels: Mapping[str, tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """The declarations of all actions that have no tool written by hand, aren't left out and don't need one by hand."""
    hand = set(by_hand)
    return {
        tool_name(service, action): _config(service, action, row, accounts, labels[service])
        for service, (schema, accounts) in TABLES.items()
        for action, row in schema["actions"].items()
        if (service, action) not in LEFT_OUT and tool_name(service, action) not in hand
        and not (_kind(row) == "sends" and service in SENDS_BY_HAND)
    }


def table_reads(tools: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
    """Those of ``table_tools`` that change nothing."""
    return frozenset(name for name, config in tools.items() if _kind(_row(config)) == "reads")


def _row(config: Mapping[str, Any]) -> Mapping[str, Any]:
    service, action = config["from_table"]
    return TABLES[service][0]["actions"][action]


def _refused(where: str, code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message, "where": where, "retryable": False}, "ret": {}}


def _account_of(where: str, service: str, object_ref: str, account_id: str) -> tuple[str, dict[str, Any] | None]:
    """The account an address belongs to. It has to be the one the call was allowed for."""
    for form in TABLES[service][0]["refs"].values():
        # A table may explain a form behind it. Only the last part of an address can hold a colon.
        pieces = re.split(r"(<\w+>)", form.split(" ")[0])
        last = max(index for index, piece in enumerate(pieces) if piece.startswith("<"))
        found = re.fullmatch("".join(
            re.escape(piece) if not piece.startswith("<") else r"([^:\s]+)" if piece == "<account_id>"
            else r"\S+" if index == last else r"[^:\s]+" for index, piece in enumerate(pieces)), object_ref)
        if found:
            if account_id and found[1] != account_id:
                return "", _refused(where, "another_account", "object_ref belongs to another account than account_id. Nothing was done.")
            return found[1], None
    return "", _refused(where, "object_ref_expected", "object_ref is no address of this service. Nothing was done.")


def _signature(row: Mapping[str, Any], fields: Mapping[str, Mapping[str, Any]], takes_files: bool) -> inspect.Signature:
    def one(name: str, kind: Any, said: str, needed: bool) -> inspect.Parameter:
        note = Annotated[kind if needed or kind is Any else kind | None, Field(description=said)] if said else (
            kind if needed or kind is Any else kind | None)
        return inspect.Parameter(
            name, inspect.Parameter.KEYWORD_ONLY, annotation=note, default=inspect.Parameter.empty if needed else None)

    takes, needed = _takes_object(row)
    parameters = [one("object_ref", str, f"What it works on: {row['object_ref']}", needed)] if takes else []
    for name, more in fields.items():
        if name not in _FILE_FIELDS and name != "account_id":
            parameters.append(one(name, _TYPES.get(str(more.get("type")), Any), str(more.get("description") or ""), more.get("required") is True))
    if takes_files:
        parameters.append(one("files", list[dict[str, Any]], "Files uploaded before: [{staged_ref, filename, size, sha256}]", False))
    parameters.append(one("account_id", str, "Optional connected account id when several are connected.", False))
    return inspect.Signature(parameters, return_annotation=dict[str, Any])


def _answer(where: str, response: Any) -> dict[str, Any]:
    error = response.error
    return {"ok": response.ok, "ret": dict(response.ret), "error": None if error is None else {
        "code": error.code, "message": error.message, "where": where, "retryable": bool(getattr(error, "retryable", False))}}


def register_table_tools(
    *, mcp: Any, tool_annotations_type: Any, tools: Mapping[str, Mapping[str, Any]],
    enforce: Enforce, mail_account: Enforce, with_files: WithFiles, call: Call | None,
) -> None:
    """One tool for each declaration. ``call`` runs the action at its named service."""

    def register(name: str, config: Mapping[str, Any]) -> None:
        service, action = config["from_table"]
        row = _row(config)
        fields = _fields(row)
        takes_files = bool(set(fields) & set(_FILE_FIELDS))
        file_field = next((one for one in _TAKES_FILES if one in fields), "")

        async def run(**given: Any) -> dict[str, Any]:
            object_ref, files = str(given.pop("object_ref", None) or "").strip(), given.pop("files", None)
            account_id = str(given.pop("account_id", None) or "").strip()
            if object_ref:
                account_id, wrong = _account_of(name, service, object_ref, account_id)
                if wrong is not None:
                    return wrong
            if service == "mail":
                chosen, denial = await mail_account(name, "action", account_id)
                account_id = account_id or getattr(chosen, "account_id", "")
            else:
                denial = await enforce(name, "action", account_id)
            if denial is not None:
                return denial
            if call is None:
                return _refused(name, "service_not_configured", "This deployment doesn't run this service here.")
            if files and not file_field:
                return _refused(name, "files_not_taken", "This action can't take an uploaded file yet. Nothing was done.")
            payload = {key: value for key, value in given.items() if value is not None}

            async def go(loaded: str) -> dict[str, Any]:
                more = {file_field: json.loads(loaded)} if loaded else {}
                return _answer(name, await call(service, action, object_ref, {**payload, **more, "account_id": account_id}))

            return await with_files(name, files, "", go)

        run.__name__, run.__signature__ = f"_{name}", _signature(row, fields, takes_files)   # type: ignore[attr-defined]
        run.__annotations__ = {one.name: one.annotation for one in run.__signature__.parameters.values()}   # type: ignore[attr-defined]
        annotations = _ANNOTATIONS.get(_kind(row), destructive_annotations)
        mcp.tool(
            name=name, title=config["label"], description=config["description"],
            annotations=annotations(tool_annotations_type, title=config["label"]), structured_output=False,
        )(run)

    for name, config in tools.items():
        register(name, config)


__all__ = ["KINDS", "LEFT_OUT", "SENDS_BY_HAND", "TABLES", "WRITTEN_BY_HAND", "register_table_tools", "table_reads", "table_tools", "tool_name"]
