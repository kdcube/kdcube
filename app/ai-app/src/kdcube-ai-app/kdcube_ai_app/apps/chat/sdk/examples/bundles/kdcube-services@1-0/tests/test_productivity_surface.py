# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The productivity surface is the reference PURE-MCP door: every tool
declares its connected-account requirements (ToolClaimPolicy shape) and the
surface builds with exactly the declared tool roster."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import re
import pytest

from kdcube_ai_app.apps.chat.sdk.runtime.dynamic_module_loader import (
    load_dynamic_module_for_path,
)

BUNDLE_ROOT = Path(__file__).resolve().parents[1]

SHEETS_READ_TOOLS = {
    "productivity_sheets_search",
    "productivity_sheets_describe",
    "productivity_sheets_read",
}
SHEETS_WRITE_TOOLS = {
    "productivity_sheets_update_values",
    "productivity_sheets_append_rows",
    "productivity_sheets_clear_values",
    "productivity_sheets_create_spreadsheet",
    "productivity_sheets_add_tab",
    "productivity_sheets_update_tab",
    "productivity_sheets_delete_tab",
    "productivity_sheets_format_range",
}
DOCS_READ_TOOLS = {
    "productivity_docs_search",
    "productivity_docs_get",
    "productivity_docs_export",
    "productivity_docs_read_image",
    "productivity_docs_list_comments",
    "productivity_docs_get_comment",
    # flexible / tab-aware read (evaluation surface, side by side with typed)
    "productivity_docs_get_structure",
    "productivity_docs_list_tabs",
}
DOCS_WRITE_TOOLS = {
    "productivity_docs_create",
    "productivity_docs_copy",
    "productivity_docs_insert_text",
    "productivity_docs_append_text",
    "productivity_docs_replace_text",
    "productivity_docs_apply_text_style",
    "productivity_docs_insert_page_break",
    "productivity_docs_embed_image",
    "productivity_docs_set_cells",
    "productivity_docs_add_row",
    "productivity_docs_add_tab",
    "productivity_docs_update_tab",
    "productivity_docs_delete_tab",
    "productivity_docs_import",
    "productivity_docs_request_upload",
    # flexible native batch edit (evaluation surface, side by side with typed)
    "productivity_docs_batch_edit",
}
# The document as a file: its own claim, because trashing one is not editing
# its contents.
DOCS_DELETE_TOOLS = {
    "productivity_docs_trash",
    "productivity_docs_restore",
}
DOCS_COMMENT_TOOLS = {
    "productivity_docs_create_comment",
    "productivity_docs_reply_comment",
    "productivity_docs_update_comment",
    "productivity_docs_resolve_comment",
    "productivity_docs_delete_comment",
}
# Drive-as-files tools carry their own claims: raw upload and folder listing
# need honest Drive scopes, not the docs claims (drive.file cannot reach
# pre-existing folders).
DRIVE_READ_TOOLS = {
    "productivity_drive_list_folder",
    "productivity_drive_download_file",
}
DRIVE_WRITE_TOOLS = {
    "productivity_drive_upload_file",
    "productivity_drive_request_upload",
}
LINKEDIN_READ_TOOLS = {
    "productivity_linkedin_profile",
}
# Reads KDCube's own connection records, calls no LinkedIn API, and takes no
# account_id — so it declares no connected-account claim.
LINKEDIN_DISCOVERY_TOOLS = {
    "productivity_linkedin_accounts",
}
LINKEDIN_FILES = {f"productivity_linkedin_post_{kind}" for kind in ("image", "article", "document", "video")}
LINKEDIN_NEW = {f"productivity_linkedin_{name}" for name in (
    "post_article", "post_poll", "post_document", "post_video", "edit_post", "delete_post", "delete_comment")}
LINKEDIN_WRITE_TOOLS = {
    "productivity_linkedin_post",
    "productivity_linkedin_comment",
    "productivity_linkedin_post_image",
    "productivity_linkedin_request_upload",
} | LINKEDIN_NEW
# Web search and fetch run on the platform's own search and fetch backends,
# take no account_id, and touch no connected account — so they declare no
# connected-account claims. Their operator knobs (domain allowlist, use_llm
# default) live in the surface config, not in claims.
WEB_TOOLS = {
    "productivity_web_search",
    "productivity_web_fetch",
}
# Mail is a REALM: which provider a call needs is the user's choice of mailbox
# (Gmail, iCloud Mail), so no mail tool declares a fixed provider gate. The gate
# is applied in the tool body to the chosen account, on that account's own
# provider claim, after the realm listed the mailboxes and asked when several
# were eligible. The card-side truth is the descriptor's mail:* grants.
MAIL_TOOLS = {
    "productivity_mail_accounts",
    "productivity_mail_search",
    "productivity_mail_get",
    "productivity_mail_prepare_forward",
    "productivity_mail_which",
    "productivity_mail_attachment",
    "productivity_mail_draft",
    "productivity_mail_send",
    "productivity_mail_send_draft",
    "productivity_request_upload",
}
# It only makes a place for a file that a later call names.
PLACE_TOOLS = {
    "productivity_docs_request_upload", "productivity_drive_request_upload","productivity_request_upload", "productivity_slack_request_upload", "productivity_linkedin_request_upload"}
ALL_TOOLS = {
    "productivity_slack_search",
    "productivity_slack_channels",
    "productivity_slack_history",
    "productivity_slack_file",
    "productivity_slack_channel",
    "productivity_slack_ai_search",
    "productivity_slack_post",
    "productivity_slack_request_upload",
    "productivity_slack_upload",
    *MAIL_TOOLS,
    *SHEETS_READ_TOOLS,
    *SHEETS_WRITE_TOOLS,
    *DOCS_READ_TOOLS,
    *DOCS_WRITE_TOOLS,
    *DOCS_COMMENT_TOOLS,
    *DOCS_DELETE_TOOLS,
    *DRIVE_READ_TOOLS,
    *DRIVE_WRITE_TOOLS,
    *LINKEDIN_READ_TOOLS,
    *LINKEDIN_DISCOVERY_TOOLS,
    *LINKEDIN_WRITE_TOOLS,
    *WEB_TOOLS,
}


def _surface_module():
    _name, module = load_dynamic_module_for_path(
        BUNDLE_ROOT / "surfaces" / "mcp" / "productivity.py"
    )
    return module


def _docs_service_module():
    _name, module = load_dynamic_module_for_path(
        BUNDLE_ROOT / "services" / "productivity" / "google_docs.py"
    )
    return module


def test_entrypoint_imports_resolve_against_the_service_package():
    """Every name the entrypoint imports from a services package is exported there.

    A name that exists in a module but not in its package __init__ imports fine
    in a test that loads the module directly, and fails only when the runtime
    loads the bundle - which is the wrong place to find out.
    """

    import ast

    entrypoint = (BUNDLE_ROOT / "entrypoint.py").read_text()
    tree = ast.parse(entrypoint)
    wanted: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level == 0:
            continue
        module = node.module or ""
        if not module.startswith("services."):
            continue
        wanted.setdefault(module, set()).update(alias.name for alias in node.names)

    assert wanted, "the entrypoint imports nothing from services packages"
    for module, names in wanted.items():
        package_init = BUNDLE_ROOT.joinpath(*module.split(".")) / "__init__.py"
        if not package_init.is_file():
            continue
        exported = set(ast.literal_eval(
            next(
                ast.unparse(node.value)
                for node in ast.walk(ast.parse(package_init.read_text()))
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "__all__"
                    for target in node.targets
                )
            )
        ))
        missing = sorted(names - exported)
        assert not missing, f"{module}/__init__.py does not export: {missing}"


def test_every_tool_declares_provider_claims():
    module = _surface_module()
    declared = {name: config for name, config in module.PRODUCTIVITY_TOOLS.items()}
    assert set(declared) == ALL_TOOLS
    expectations = {
        "productivity_slack_search": ("slack", ["slack:search"]),
        "productivity_slack_channels": ("slack", ["slack:channels"]),
        "productivity_slack_history": ("slack", ["slack:channels", "slack:history"]),
        "productivity_slack_file": ("slack", ["slack:channels", "slack:files:read"]),
        "productivity_slack_channel": ("slack", ["slack:channels"]),
        "productivity_slack_ai_search": ("slack", ["slack:assistant:search:public", "slack:channels"]),
        "productivity_slack_post": ("slack", ["slack:channels", "slack:post"]),
        "productivity_slack_request_upload": ("slack", ["slack:files:write"]),
        "productivity_slack_upload": ("slack", ["slack:channels", "slack:files:write"]),
        **{name: ("google", ["drive:read"]) for name in DRIVE_READ_TOOLS},
        **{name: ("google", ["drive:write"]) for name in DRIVE_WRITE_TOOLS},
        **{name: ("google", ["sheets:read"]) for name in SHEETS_READ_TOOLS},
        **{
            name: ("google", ["sheets:read", "sheets:write"])
            for name in SHEETS_WRITE_TOOLS
        },
        **{name: ("google", ["docs:read"]) for name in DOCS_READ_TOOLS},
        **{
            name: ("google", ["docs:read", "docs:write"])
            for name in DOCS_WRITE_TOOLS
        },
        **{
            name: ("google", ["docs:read", "docs:comment"])
            for name in DOCS_COMMENT_TOOLS
        },
        **{
            name: ("google", ["docs:read", "docs:delete"])
            for name in DOCS_DELETE_TOOLS
        },
        **{name: ("linkedin", ["linkedin:profile"]) for name in LINKEDIN_READ_TOOLS},
        # LinkedIn gates posts and comments on the same w_member_social scope.
        **{name: ("linkedin", ["linkedin:post"]) for name in LINKEDIN_WRITE_TOOLS},
    }
    for name, (provider_id, claims) in expectations.items():
        requirements = module.tool_requirements(name)
        assert requirements, f"{name} declares no requirements"
        assert requirements[0]["provider_id"] == provider_id
        assert requirements[0]["claims"] == claims
    # Account discovery must stay claim-free: resolving a connected-account
    # claim here returns account_required once two accounts are connected, and
    # the tool takes no account_id, so the denial could never be satisfied.
    for name in LINKEDIN_DISCOVERY_TOOLS | MAIL_TOOLS | WEB_TOOLS:
        assert module.tool_requirements(name) == []
    # The realm derives each member's gate from the catalog's adapter family;
    # an IMAP/SMTP account is gated on email:*, never on a Gmail claim.
    from kdcube_ai_app.apps.chat.sdk.integrations.mail.realm import _spec_from_catalog

    gmail = _spec_from_catalog("google", {"adapter": "google.oauth", "claims": {"gmail:read": {}}, "connector_apps": {"gmail": {"allowed_claims": ["gmail:read"]}}})
    imap = _spec_from_catalog("icloud_mail", {"adapter": "email.imap_smtp_app_password", "claims": {"email:read": {}}, "connector_apps": {"app_password": {}}})
    assert gmail.requirement("draft")["claims"] == ["gmail:compose"]
    assert imap.requirement("read")["claims"] == ["email:read"]
    assert imap.requirement("draft")["claims"] == ["email:send"]


@pytest.mark.asyncio
async def test_signed_docs_export_download_reauthorizes_and_returns_file_bytes(
    monkeypatch,
):
    module = _docs_service_module()
    token_calls = []

    async def resolve_token(_entrypoint, **kwargs):
        token_calls.append(kwargs)
        return "provider-token", None

    class FakeDocsService:
        def __init__(self):
            self.calls = []

        async def _execute_with_access_token(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["operation"] == "get":
                return {
                    "ok": True,
                    "ret": {"document_id": "doc-1", "title": "Invoice 26_007"},
                }
            return {
                "ok": True,
                "ret": {
                    "document_id": "doc-1",
                    "format": "docx",
                    "content_base64": "ZG9jeC1ieXRlcw==",
                },
            }

    service = FakeDocsService()
    monkeypatch.setattr(module, "resolve_connected_account_access_token", resolve_token)
    monkeypatch.setattr(module, "GoogleDocsService", lambda: service)

    result = await module.fetch_google_docs_export(
        object(),
        user_id="user-1",
        tenant="demo",
        project="project",
        object_ref="docs:google:account-1:export:docx:doc-1",
    )

    assert result == {
        "ok": True,
        "data": b"docx-bytes",
        "filename": "Invoice 26_007.docx",
        "mime_type": (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        "status": 200,
    }
    assert token_calls[0]["account_id"] == "account-1"
    assert token_calls[0]["claim"] == "docs:read"
    assert [call["operation"] for call in service.calls] == ["get", "export"]
    assert all(call["access_token"] == "provider-token" for call in service.calls)


@pytest.mark.asyncio
async def test_signed_docs_image_download_reauthorizes_and_returns_image_bytes(
    monkeypatch,
):
    """The image ref the reference response advertises is one this route serves.

    A download capability that mints a URL the route cannot resolve is a dead
    link, so this test crosses the same boundary the route does.
    """

    module = _docs_service_module()
    token_calls = []

    async def resolve_token(_entrypoint, **kwargs):
        token_calls.append(kwargs)
        return "provider-token", None

    class FakeDocsService:
        def __init__(self):
            self.calls = []

        async def _execute_with_access_token(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "ok": True,
                "ret": {
                    "document_id": "doc-1",
                    "object_id": "kix.a1",
                    "mime_type": "image/png",
                    "content_base64": "cG5nLWJ5dGVz",
                },
            }

    service = FakeDocsService()
    monkeypatch.setattr(module, "resolve_connected_account_access_token", resolve_token)
    monkeypatch.setattr(module, "GoogleDocsService", lambda: service)

    result = await module.fetch_google_docs_image(
        object(),
        user_id="user-1",
        tenant="demo",
        project="project",
        object_ref="docs:google:account-1:image:kix.a1:doc-1",
    )

    assert result == {
        "ok": True,
        "data": b"png-bytes",
        "filename": "doc-1-kix.a1.png",
        "mime_type": "image/png",
        "status": 200,
    }
    assert token_calls[0]["account_id"] == "account-1"
    assert token_calls[0]["claim"] == "docs:read"
    assert [call["operation"] for call in service.calls] == ["read_image"]
    assert service.calls[0]["payload"]["object_id"] == "kix.a1"


@pytest.mark.asyncio
async def test_a_docs_image_ref_is_not_mistaken_for_another_kind() -> None:
    module = _docs_service_module()

    result = await module.fetch_google_docs_image(
        object(),
        user_id="user-1",
        tenant="demo",
        project="project",
        object_ref="docs:google:account-1:export:docx:doc-1",
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_docs_image_ref"


@pytest.mark.asyncio
async def test_a_tool_that_takes_files_names_the_upload_only_at_their_field():
    """A host that uploads the file itself hides that field and the upload: the tool's own words fit there too."""
    app = _built(_surface_module())
    listed = {tool.name: tool for tool in await app.list_tools()}
    for name, upload in {
        "productivity_mail_send": "productivity_request_upload",
        "productivity_slack_upload": "productivity_slack_request_upload",
        "productivity_linkedin_post_image": "productivity_linkedin_request_upload",
        "productivity_linkedin_post_document": "productivity_linkedin_request_upload",
        "productivity_linkedin_post_video": "productivity_linkedin_request_upload",
        "productivity_docs_import": "productivity_docs_request_upload",
        "productivity_drive_upload_file": "productivity_drive_request_upload",
    }.items():
        said = listed[name].description
        assert "naming it in `files`" in said and "request_upload" not in said and "base64" not in said
        assert upload in listed[name].input_schema["properties"]["files"]["description"]   # who calls directly finds the way


@pytest.mark.asyncio
async def test_surface_builds_with_declared_tool_roster():
    module = _surface_module()
    app = module.build_productivity_mcp_app(
        name="KDCube productivity",
        config_factory=lambda: {
            "connector_apps": {"slack": "slack-demo", "google": "gmail"}
        },
        tenant_factory=lambda: "t",
        project_factory=lambda: "p",
        request=None,
    )
    tools = {tool.name for tool in await app.list_tools()}
    assert tools == ALL_TOOLS

    schemas = {tool.name: tool.input_schema for tool in await app.list_tools()}
    assert schemas["productivity_sheets_search"]["properties"]["query"]["description"]
    assert schemas["productivity_sheets_read"]["properties"]["ranges"]["description"]
    assert schemas["productivity_sheets_update_values"]["properties"]["updates"][
        "description"
    ]
    assert schemas["productivity_sheets_format_range"]["properties"]["sheet_id"][
        "description"
    ]
    assert schemas["productivity_docs_get"]["properties"]["document_ref"]["description"]
    assert schemas["productivity_docs_copy"]["properties"]["title"]["description"]
    assert schemas["productivity_docs_replace_text"]["properties"]["replacements"][
        "description"
    ]
    assert schemas["productivity_docs_replace_text"]["properties"]["tab_ids"][
        "description"
    ]
    assert schemas["productivity_docs_replace_text"]["properties"]["all_tabs"][
        "description"
    ]
    assert schemas["productivity_docs_apply_text_style"]["properties"]["start_index"][
        "description"
    ]
    assert schemas["productivity_docs_apply_text_style"]["properties"]["tab_id"][
        "description"
    ]
    assert schemas["productivity_docs_batch_edit"]["properties"]["all_tabs"][
        "description"
    ]
    assert schemas["productivity_docs_reply_comment"]["properties"]["comment_id"][
        "description"
    ]
    assert schemas["productivity_web_search"]["properties"]["queries"]["description"]
    assert schemas["productivity_web_search"]["properties"]["use_llm"]["description"]
    assert schemas["productivity_web_fetch"]["properties"]["urls"]["description"]


def _built(module):
    return module.build_productivity_mcp_app(
        name="KDCube productivity",
        config_factory=dict,
        tenant_factory=lambda: "t",
        project_factory=lambda: "p",
        request=None,
    )


def _mailboxes(monkeypatch, module, *specs):
    async def _discover():
        return list(specs)

    monkeypatch.setattr(module, "discover_mail_providers", _discover)
    monkeypatch.setattr(module, "deployment_mail_providers", _discover)


def _two_mailboxes():
    from kdcube_ai_app.apps.chat.sdk.integrations.mail.realm import _spec_from_catalog

    return (
        _spec_from_catalog("google", {"adapter": "google.oauth", "claims": {"gmail:read": {}}, "connector_apps": {"gmail": {"allowed_claims": ["gmail:read"]}}}),
        _spec_from_catalog("icloud_mail", {"adapter": "email.imap_smtp_app_password", "claims": {"email:read": {}}, "connector_apps": {"app_password": {}}}),
    )


@pytest.mark.asyncio
async def test_each_tool_says_the_access_its_calls_are_checked_against(monkeypatch):
    from connection_hub.mcp_tool_access import read_tool_access
    from connection_hub.delegated_credentials.catalog.descriptors import same_server_access
    from connection_hub.delegated_credentials.catalog.server_tools import tool_access_digest
    from connection_hub.delegated_credentials.named_service_policy import project_tool_needs
    from connection_hub.delegated_credentials.oauth.surface_policy import managed_mcp_auth_policy

    module = _surface_module()
    checked: dict[str, list] = {}

    async def _enforce(request, *, tool_name, requirements, **_):
        checked[tool_name] = list(requirements)
        return {"ok": False}

    async def _resolve(request, *, tool_name, requirements, **_):
        checked[tool_name] = list(requirements)
        return SimpleNamespace(denial={"ok": False})

    async def _no_accounts(**_):
        return []

    monkeypatch.setattr(module, "enforce_tool_requirements", _enforce)
    monkeypatch.setattr(module, "resolve_tool_requirements", _resolve)
    monkeypatch.setattr(module, "list_mail_accounts", _no_accounts)
    monkeypatch.setattr(module, "delegated_credential_view", lambda _: SimpleNamespace(account_scope={}, client_id="", resources=()))
    _mailboxes(monkeypatch, module, *_two_mailboxes())

    app = _built(module)
    listed = await app.list_tools()
    said = {tool.name: read_tool_access(tool) for tool in listed}
    assert set(said) == ALL_TOOLS and all(said.values())
    reads = {tool.name: tool.annotations.read_only_hint is True for tool in listed}

    def _example(schema, root):
        while "$ref" in schema:
            schema = root["$defs"][schema["$ref"].rpartition("/")[2]]
        if "anyOf" in schema:
            return _example(schema["anyOf"][0], root)
        if "enum" in schema:
            return schema["enum"][0]
        if schema.get("type") == "array":
            return [_example(schema["items"], root)] * max(1, schema.get("minItems", 1))
        if schema.get("type") == "object":
            return {name: _example(schema["properties"][name], root) for name in schema.get("required", ())}
        return {"integer": schema.get("minimum", 1), "number": 1, "boolean": True}.get(schema.get("type"), "a")

    for tool in listed:
        if said[tool.name].accounts:
            await app.call_tool(tool.name, _example({**tool.input_schema, "type": "object"}, tool.input_schema))
            assert [item.to_dict() for item in said[tool.name].accounts] == checked[tool.name], tool.name
    # What names no account is never checked for one, so the two lists are the same tools.
    assert {name for name, access in said.items() if access.accounts} == set(checked)
    assert {name for name, access in said.items() if not access.accounts} == (
        LINKEDIN_DISCOVERY_TOOLS | WEB_TOOLS | {"productivity_mail_accounts"}
    )
    assert {name for name, access in said.items() if access.stricter_way} == {"productivity_mail_send_draft"}
    # What sends says to whom, in every argument that can hold an address; otherwise no project may have it.
    assert said["productivity_mail_send"].sends is True
    assert set(said["productivity_mail_send"].recipients) == {"to", "cc", "bcc"}
    # The endpoint's policy says exactly what the tool says; only a choice between mailboxes isn't named there.
    assert module.productivity_door_policies() == {
        name: {
            **access.to_dict(),
            **({"accounts": None} if name in MAIL_TOOLS - {"productivity_mail_accounts"} else {}),
            "read_only": reads[name],
        }
        for name, access in said.items()
    }
    # So a yes that was given to what the tool says holds at the door, for each of them.
    door = managed_mcp_auth_policy({"mode": "managed", "tools": module.productivity_door_policies()}).tool_policies
    for name, access in said.items():
        accepted = tool_access_digest(name, access, read_only=reads[name])
        assert same_server_access(accepted, door[name].access_digest), name
        assert not same_server_access(
            tool_access_digest(name, access, read_only=not reads[name]), door[name].access_digest), name
    # A project can allow a tool in the list exactly where it can at the door. Only a mailbox's tools differ: the door
    # can't tell which mailbox it is, so a project uses them through its own services alone.
    listed = {name: project_tool_needs(access.to_dict()) for name, access in said.items()}
    at_the_door = {name: project_tool_needs(policy) for name, policy in module.productivity_door_policies().items()}
    never = {"productivity_mail_accounts", "productivity_mail_send_draft"}
    of_a_mailbox = MAIL_TOOLS - never
    assert at_the_door == {name: None if name in of_a_mailbox else needs for name, needs in listed.items()}
    assert {name for name, needs in listed.items() if needs is None} == (
        never | LINKEDIN_DISCOVERY_TOOLS | WEB_TOOLS | {"productivity_slack_channel", "productivity_mail_which"}   # for a host alone
    )
    assert {name for name, access in said.items() if not access.grants} == WEB_TOOLS
    assert said["productivity_docs_insert_text"].grants == ("docs:write",)
    assert said["productivity_mail_send_draft"].grants == ("mail:send",)
    assert {access.service_id for access in said.values()} == {
        "slack", "mail", "sheets", "docs", "drive", "linkedin", "web",
    }


@pytest.mark.asyncio
async def test_a_tool_whose_access_can_not_be_told_says_nothing(monkeypatch):
    from connection_hub.mcp_tool_access import read_tool_access

    module = _surface_module()
    _mailboxes(monkeypatch, module)  # no mailbox can be named
    monkeypatch.setitem(module.PRODUCTIVITY_TOOLS, "productivity_web_fetch", {"label": "Web fetch"})  # no service
    silent = {tool.name for tool in await _built(module).list_tools() if read_tool_access(tool) is None}
    assert silent == (MAIL_TOOLS - {"productivity_mail_accounts"}) | {"productivity_web_fetch"}


@pytest.mark.asyncio
async def test_another_app_reads_the_whole_list_without_a_person(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import _tool_list

    module = _surface_module()
    _mailboxes(monkeypatch, module, *_two_mailboxes())
    listed = _tool_list(await _built(module).list_tools())
    assert {tool["name"] for tool in listed} == ALL_TOOLS
    assert all(tool["inputSchema"]["type"] == "object" for tool in listed)
    said = {tool["name"]: tool["_meta"]["kdcube.tech/access"] for tool in listed}
    assert said["productivity_mail_send"]["sends"] is True and said["productivity_mail_send"].get("stricter_way") is not True
    assert said["productivity_mail_send"]["recipients"] == ["bcc", "cc", "to"]
    # What the person asked can't see whole is never given.
    assert said["productivity_mail_send"]["not_given"] == ["attachments_base64", "body_html", "files"]
    # Uploaded files only where the person asked opens them first, and this is the one tool that says so.
    assert {name: one["shown_files"] for name, one in said.items() if one.get("shown_files")} == {
        "productivity_docs_import": ["files"],
        "productivity_drive_upload_file": ["files"],
        "productivity_mail_send": ["files"], "productivity_slack_upload": ["files"], **{name: ["files"] for name in LINKEDIN_FILES}}
    assert {name for name, one in said.items() if one.get("place_for_files")} == PLACE_TOOLS
    assert said["productivity_mail_draft"]["not_given"] == ["file_as_sent", "files"] and "sends" not in said["productivity_mail_draft"]
    assert said["productivity_mail_send_draft"]["stricter_way"] is True
    # The publication mark describes a post or comment.
    assert {name for name, one in said.items() if one.get("publishes") is True} == {
        "productivity_linkedin_post", "productivity_linkedin_post_image", "productivity_linkedin_comment",
        "productivity_slack_post", "productivity_slack_upload"} | LINKEDIN_NEW
    assert {name for name, one in said.items() if one.get("asked_only")} == {
        "productivity_slack_post", "productivity_slack_upload"} | LINKEDIN_NEW
    # what is changed or deleted can be opened before the yes
    assert {name: one["opens"] for name, one in said.items() if one.get("opens")} == {
        f"productivity_linkedin_{one}": {"post": "https://www.linkedin.com/feed/update/"} for one in ("edit_post", "delete_post", "delete_comment")}
    assert {name for name, one in said.items() if one["service"].get("several_accounts")} == {
        name for name in ALL_TOOLS if name.startswith("productivity_mail_")} | {"productivity_request_upload"}
    # who reads what others wrote is known: every tool of these says it, unless it only makes something new
    assert {name for name, one in said.items() if one.get("others_text")} == {
        name for name, one in said.items() if one["service"]["id"] in {"slack", "docs", "drive", "sheets", "web"}} - module.MAKES_ONLY_NEW
    assert {"productivity_web_search", "productivity_web_fetch", "productivity_slack_search"} <= {
        name for name, one in said.items() if one.get("others_text")}
    assert module.MAKES_ONLY_NEW <= set(said) and not module.MAKES_ONLY_NEW & module.READ_ONLY_TOOLS
    # what it says of an argument holds only as long as the tool has it
    arguments = {tool["name"]: set(tool["inputSchema"]["properties"]) for tool in listed}
    assert all({*one.get("recipients", ()), *one.get("not_given", ())} <= arguments[name] for name, one in said.items())
    reads = {tool["name"] for tool in listed if tool["annotations"].get("readOnlyHint") is True}
    assert reads == module.READ_ONLY_TOOLS


@pytest.mark.asyncio
async def test_a_hub_that_does_not_know_a_mark_keeps_only_that_tool_from_being_told(monkeypatch):
    module = _surface_module()
    _mailboxes(monkeypatch, module)
    real = module.tool_access_meta

    def older(*, service_id, service_label, grants, accounts, stricter_way=False, several_accounts=False):
        return real(service_id=service_id, service_label=service_label, grants=grants, accounts=accounts,
                    stricter_way=stricter_way, several_accounts=several_accounts)
    monkeypatch.setattr(module, "tool_access_meta", older)
    said = await module.productivity_tool_meta()
    assert not {"productivity_mail_send", "productivity_mail_draft", "productivity_request_upload"} & set(said) and "productivity_docs_create" in said


# What each tool that writes does, said by hand: a new one fails here until somebody has said it.
ONLY_CHANGES = {
    *(f"productivity_docs_{name}" for name in (
        "create", "copy", "insert_text", "append_text", "replace_text", "apply_text_style", "set_cells", "add_row", "add_tab",
        "update_tab", "restore", "insert_page_break", "embed_image")),
    *(f"productivity_sheets_{name}" for name in (
        "update_values", "append_rows", "create_spreadsheet", "add_tab", "update_tab", "format_range")),
    "productivity_mail_draft",
    # Whether Google writes to people about a comment hasn't been tried yet.
    *(f"productivity_docs_{name}_comment" for name in ("create", "reply", "update", "resolve")),
}
# These two read only what the person's own connection and their own profile say.
OWN_WORDS = {"productivity_linkedin_accounts", "productivity_linkedin_profile"}
# Others see it go, so a host asks each time as for a post; and it is shown as what it is, deleting.
DELETES_WHAT_OTHERS_SEE = {"productivity_linkedin_delete_post", "productivity_linkedin_delete_comment"}


@pytest.mark.asyncio
async def test_every_tool_says_what_it_does():
    module = _surface_module()
    app = module.build_productivity_mcp_app(
        name="t", config_factory=dict, tenant_factory=lambda: "t", project_factory=lambda: "p")
    listed = {tool.name: tool.annotations for tool in await app.list_tools()}
    assert set(listed) == set(module.PRODUCTIVITY_TOOLS)
    unsaid, twice = set(), set()
    for name, hints in listed.items():
        config = module.PRODUCTIVITY_TOOLS[name]
        says = config.get("says", {})
        does = {
            "reads": hints.read_only_hint is True, "deletes": hints.destructive_hint is True, "changes": name in ONLY_CHANGES,
            "goes out": name not in DELETES_WHAT_OTHERS_SEE and bool(says.get("sends") or says.get("publishes") or config.get("stricter_way")),
            "only a place": bool(says.get("place_for_files")),
            "uploads": bool(says.get("shown_files") and not (says.get("sends") or says.get("publishes"))),
        }
        (unsaid if not any(does.values()) else twice if sum(does.values()) > 1 else set()).add(name)
        if any(word in name for word in ("delete", "trash", "clear")):
            assert does["deletes"], name
        if does["reads"] and config["service"][0] in ("slack", "linkedin") and name not in OWN_WORDS:
            assert says.get("others_text") is True, name
    assert (unsaid, twice) == (set(), set())


@pytest.mark.asyncio
@pytest.mark.parametrize("sent_by, line", [
    ("", "Sent by an agent"), ("  \n ", "Sent by an agent"), ("claude-ana@library", "Sent by the agent claude-ana@library"),
    ("Ana\n\nAna\u202e", "Sent by the agent Ana Ana")])
async def test_a_slack_post_keeps_to_channels_and_says_that_an_agent_sent_it(monkeypatch, sent_by, line):
    module = _surface_module()
    asked, done = [], []

    async def enforce(_request, **kwargs):
        asked.append(kwargs["tool_name"])

    async def post(self, **kwargs):
        done.append(kwargs)
        return {"ok": True, "error": None, "ret": {}}

    monkeypatch.setattr(module, "enforce_tool_requirements", enforce)
    monkeypatch.setattr(module.SlackTools, "post_message", post)
    monkeypatch.setattr(module.SlackTools, "find_channel", post)
    app = module.build_productivity_mcp_app(
        name="KDCube productivity", config_factory=lambda: {"connector_apps": {"slack": "slack-demo"}},
        tenant_factory=lambda: "t", project_factory=lambda: "p", request=None)
    await app.call_tool("productivity_slack_channel", {"channel": "#reading-room", "account_id": "acct-1"})
    await app.call_tool("productivity_slack_post", {"channel": "#reading-room", "text": "Open on Sunday", "sent_by": sent_by,
                                                    "account_id": "acct-1", "channel_id": "C0123456789"})
    assert done == [{"name": "#reading-room", "account_id": "acct-1"},
                    {"channel": "#reading-room", "text": "Open on Sunday", "account_id": "acct-1", "channel_id": "C0123456789",
                     "rules": module.SlackPostRules(channels_only=True, plain_text=True, link_previews=False, sender_note=line)}]
    assert asked == ["productivity_slack_channel", "productivity_slack_post"]

    async def refuse(_request, **_kwargs):
        return {"ok": False, "error": {"code": "connect_required"}, "ret": None}

    monkeypatch.setattr(module, "enforce_tool_requirements", refuse)
    await app.call_tool("productivity_slack_post", {"channel": "#reading-room", "text": "Again"})
    await app.call_tool("productivity_slack_channel", {"channel": "#reading-room"})
    assert len(done) == 2


@pytest.mark.asyncio
async def test_what_only_a_host_uses_is_left_out_by_a_hub_that_doesnt_know_the_word(monkeypatch):
    module = _surface_module()

    async def no_mail():
        return []

    monkeypatch.setattr(module, "deployment_mail_providers", no_mail)
    assert module.PRODUCTIVITY_TOOLS["productivity_slack_channel"]["says"]["for_host"] is True
    assert module.PRODUCTIVITY_TOOLS["productivity_slack_post"]["says"]["not_given"] == ["channel_id", "sent_by"]
    real = module.tool_access_meta

    def knows(*names):
        def said(**given):
            if given.get("for_host") and "for_host" not in names:
                raise ValueError("tool_access_invalid")
            return real(**{name: value for name, value in given.items() if name != "for_host"})
        return said

    monkeypatch.setattr(module, "tool_access_meta", knows())
    assert "productivity_slack_channel" not in await module.productivity_tool_meta()
    monkeypatch.setattr(module, "tool_access_meta", knows("for_host"))
    assert "productivity_slack_channel" in await module.productivity_tool_meta()


def _accepted(module, tool):
    """The access a person's yes to this tool is bound to, as the door reads it."""
    from connection_hub.delegated_credentials.oauth.surface_policy import managed_mcp_auth_policy

    return managed_mcp_auth_policy({"mode": "managed", "tools": module.productivity_door_policies()}).tool_policies[tool].access_digest.ljust(64, "0")


@pytest.mark.parametrize("tool, client, opens", [
    ("productivity_slack_post", "connection-hub-loan:one", True),
    ("productivity_slack_post", "kdcube-agent:mine", False),
    ("productivity_slack_post", "an-assistant", False),
    ("productivity_slack_upload", "connection-hub-loan:one", True),
    ("productivity_slack_upload", "kdcube-agent:mine", False),
    ("productivity_slack_upload", "an-assistant", False),
    ("productivity_slack_search", "an-assistant", True),
    ("productivity_linkedin_post", "an-assistant", True),
    ("productivity_mail_send", "an-assistant", True),
])
def test_who_connected_an_agent_directly_posts_nothing_in_slack_with_it(tool, client, opens):
    """Nobody would be asked there. Every other tool stays as it was."""
    from connection_hub.delegated_credentials.catalog.authorization import ActiveCatalogCapabilities
    from connection_hub.delegated_credentials.catalog.models import CatalogDocument
    from connection_hub.delegated_credentials.controls.attribution import ResolvedCardComposition
    from connection_hub.delegated_credentials.oauth import surface_policy

    module = _surface_module()
    grants = frozenset(module.tool_grants(tool))
    line = "*/public/mcp/productivity*"
    catalog = ActiveCatalogCapabilities(CatalogDocument.build({"delegated_credentials": {"oauth": {"resources": [
        {"resource": line, "tools_from_server": True, "grants": sorted(grants)}]}}}))
    own = SimpleNamespace(client_id=client, control_card=None, accepted_access={line: {tool: _accepted(module, tool)}})
    decision = surface_policy.authorize_mcp_capabilities(
        boundary=surface_policy.SurfacePolicyDecision(
            allowed=True, matched_resource=line, granted_operations=frozenset({tool}), stored_grants=grants),
        policy=surface_policy.managed_mcp_auth_policy({
            "mode": "managed", "authority_id": "delegated_client", "selected_tool_grants": True,
            "tools": module.productivity_door_policies()}),
        catalog=catalog, grant_record={}, request_resource="https://here.example/public/mcp/productivity", user_roles=(),
        user_permissions=(), card_composition=ResolvedCardComposition(caller_card=own, effective_card=own), tool_calls=[(1, tool)])
    assert decision.allowed is opens, decision
    assert opens or decision.denial.reason == "asked_only"


def test_what_the_host_asks_first_needs_no_right_the_tool_behind_it_lacks():
    """A host looks up the channel with the person's yes to the post alone. A lookup with a right of its own would never be made, and
    then nothing is posted."""
    module = _surface_module()
    lookups = {name: one for name, one in module.PRODUCTIVITY_TOOLS.items() if one.get("says", {}).get("for_host")}
    assert set(lookups) == {"productivity_slack_channel", "productivity_mail_which"}
    which = lookups.pop("productivity_mail_which")   # beside a mail that is read, forwarded or opened: no right they lack
    for name in ("productivity_mail_get", "productivity_mail_prepare_forward", "productivity_mail_attachment"):
        assert which["mail_need"] == module.PRODUCTIVITY_TOOLS[name]["mail_need"]
        assert module.tool_grants("productivity_mail_which") == module.tool_grants(name), name
    found = []
    for lookup, asked in lookups.items():
        filled = "channel_id"
        for name, one in module.PRODUCTIVITY_TOOLS.items():
            if one.get("service") != asked["service"] or filled not in one.get("says", {}).get("not_given", ()):
                continue
            found.append(name)
            assert set(module.tool_grants(lookup)) <= set(module.tool_grants(name)), name
            claims = {claim for need in module.tool_requirements(name) for claim in need["claims"]}
            assert {claim for need in module.tool_requirements(lookup) for claim in need["claims"]} <= claims, name
            assert set(module.tool_grants(name)) <= claims, name
    assert sorted(found) == ["productivity_slack_post", "productivity_slack_upload"]


def test_a_right_to_read_channels_alone_posts_nothing():
    module = _surface_module()
    reads = {right for name in module.READ_ONLY_TOOLS if name in module.PRODUCTIVITY_TOOLS for right in module.tool_grants(name)}
    for name in ("productivity_slack_post", "productivity_slack_upload"):
        assert not set(module.tool_grants(name)) <= reads, name


@pytest.mark.asyncio
async def test_a_field_for_bytes_says_how_small_a_file_must_be_and_names_the_upload(monkeypatch):
    from kdcube_ai_app.apps.chat.sdk.integrations.inline_files import SMALL_IN_A_CALL

    module = _surface_module()
    _mailboxes(monkeypatch, module, *_two_mailboxes())
    listed = {tool.name: tool for tool in await _built(module).list_tools()}
    said = {(name, field): one.get("description", "") for name, tool in listed.items()
            for field, one in tool.input_schema["properties"].items() if field.endswith("_base64")}
    assert {name for name, _ in said} == {
        "productivity_mail_draft", "productivity_mail_send", "productivity_docs_import", "productivity_drive_upload_file"}
    for where, text in said.items():
        assert SMALL_IN_A_CALL in text and not re.search(r"\d+ ?MB", text), where
    for name in ("productivity_mail_draft", "productivity_mail_send"):
        assert "`files`" in said[name, "attachments_base64"], name
        assert "productivity_request_upload" in listed[name].input_schema["properties"]["files"]["description"], name


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "slot", "operation", "name", "claims"), [
    ("productivity_docs_import", "productivity_docs_request_upload", "import", "title", ["docs:read", "docs:write"]),
    ("productivity_drive_upload_file", "productivity_drive_request_upload", "drive_upload", "name", ["drive:write"]),
])
async def test_google_upload_uses_the_matching_claim_and_approved_staged_bytes(monkeypatch, tool, slot, operation, name, claims):
    import json
    import hashlib
    from unittest.mock import AsyncMock

    module = _surface_module()
    _mailboxes(monkeypatch, module, *_two_mailboxes())
    payload = b"The same approved file\x00\n"
    filename = "fixture.HTM" if operation == "import" else "fixture.txt"
    file = {"staged_ref": "staged:fixture", "filename": filename, "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest()}
    requested = AsyncMock(return_value={"ok": True, "error": None, "ret": {"upload_url": "https://example.test/slot"}})
    read = AsyncMock(return_value=([(filename, payload)], None))
    scan = AsyncMock(return_value=None)
    drop = AsyncMock()
    storage = SimpleNamespace(place=requested, read_bytes=read, scan=scan, drop=drop)
    provider = AsyncMock(return_value={"ok": True, "error": None, "ret": {"file_id": "fixture"}})
    enforce = AsyncMock(return_value=None)
    monkeypatch.setattr(module, "enforce_tool_requirements", enforce)
    monkeypatch.setattr(module.GoogleDocsService, "execute", provider)
    app = module.build_productivity_mcp_app(name="staging", config_factory=dict, tenant_factory=lambda: "t",
                                            project_factory=lambda: "p", request=None, mail_files=storage)

    expected = module.tool_requirements(slot)
    assert expected[0]["claims"] == claims
    meta = module.productivity_door_policies()
    assert meta[tool]["shown_files"] == ["files"]
    assert not meta[tool].get("publishes")
    assert meta[slot]["place_for_files"] is True
    await app.call_tool(slot, {"filename": "fixture.txt", "account_id": "owner-account"})
    requested.assert_awaited_once_with("fixture.txt", where=slot)
    assert enforce.await_args.kwargs["requirements"] == expected

    mixed = await app.call_tool(tool, {name: "fixture.txt", "files": [file], "content_base64": "dGVzdA=="})
    assert json.loads(mixed.content[0].text)["error"]["code"] == "files_given_twice"
    provider.assert_not_awaited()
    read.assert_not_awaited()

    args = {name: "fixture.txt", "files": [file], "account_id": "owner-account"}
    scan.return_value = {"ok": False, "error": {"code": "attachment_not_checked"}, "ret": {}}
    refused = await app.call_tool(tool, args)
    assert json.loads(refused.content[0].text)["error"]["code"] == "attachment_not_checked"
    provider.assert_not_awaited()
    drop.assert_not_awaited()
    scan.return_value = None

    provider.return_value = {"ok": False, "error": {"code": "provider_failed"}, "ret": {}}
    await app.call_tool(tool, args)
    drop.assert_not_awaited()
    provider.return_value = {"ok": True, "error": None, "ret": {"file_id": "fixture"}}
    await app.call_tool(tool, args)
    assert enforce.await_args.kwargs["tool_name"] == tool
    assert provider.await_args.kwargs["claim"] == claims
    assert provider.await_args.kwargs["operation"] == operation
    assert provider.await_args.kwargs["payload"]["staged_content"] == payload
    assert not provider.await_args.kwargs["payload"]["content_base64"]
    if operation == "import":
        assert provider.await_args.kwargs["payload"]["source_format"] == "html"
    scan.assert_awaited_with(payload, where=tool)
    drop.assert_awaited_once_with([file])
