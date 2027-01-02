"""Productivity MCP surface: plain @mcp tools over connected accounts.

This is the reference PURE-MCP door: no named-service registration behind it.
Each tool declares which connected-account provider claims it needs (the
``ToolClaimPolicy`` shape under ``connections.delegated_to_kdcube.
connected_accounts``) and enforces them at execution time with
``enforce_tool_requirements`` - so a plain MCP tool answers with the SAME
demand ordering and consent envelopes as the named-services door:

- zero accounts on the backing provider -> connect-first denial (the guided
  connect plan, ending in the agent-grant hand-off);
- account present but unusable for the call -> the account-level consent
  (claim upgrade / agent grant / reconnect / account pick);
- everything resolves -> the wrapped provider tool runs.

Copy this module as the template for your own pure-MCP door: declare the
tool's requirements in ``PRODUCTIVITY_TOOLS``, call ``_prepare()`` +
``enforce_tool_requirements`` first in every tool body, then run the real
provider work.
"""

from __future__ import annotations

import json
import base64
import logging
from typing import Annotated, Any, Callable, Mapping

from pydantic import Field

from kdcube_ai_app.apps.chat.sdk.integrations.email.imap_smtp_tools import ImapSmtpMailTools
from kdcube_ai_app.apps.chat.sdk.integrations.file_staging import MAX_STAGED_FILE_BYTES
from kdcube_ai_app.apps.chat.sdk.integrations.google.gmail_tools import GmailTools
from kdcube_ai_app.apps.chat.sdk.integrations.inline_files import SMALL_IN_A_CALL
from kdcube_ai_app.apps.chat.sdk.integrations.mail.realm import (
    MailAccount,
    MailProviderSpec,
    connect_required_envelope,
    deployment_mail_providers,
    discover_mail_providers,
    list_mail_accounts,
    mail_requirement,
)
from kdcube_ai_app.apps.chat.sdk.integrations.slack.tools import SlackPostRules, SlackTools
from connection_hub.delegated_credentials.credential_view import (
    delegated_credential_view,
)
from connection_hub.delegated_to_kdcube.models import (
    ToolClaimPolicy,
)
from connection_hub.mcp_tool_access import tool_access_meta
from connection_hub.mcp_metadata import (
    kdcube_mcp_icons,
    kdcube_website_url,
    read_only_annotations,
    write_annotations,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.mcp_tool_enforcement import (
    bind_service_connector_apps_from_config,
    enforce_tool_requirements,
    resolve_tool_requirements,
)

from ...services.named_services.request_scope import set_public_base_url_from_request
from ...services.productivity.google_docs import GoogleDocsService
from ...services.productivity.mail_files import MailFiles, refused
from ...services.productivity.mail_forward import TEXT_READ, ready_to_forward
from .productivity_docs import (
    DOCS_PRODUCTIVITY_TOOLS,
    register_google_docs_tools,
)
from .productivity_linkedin import (
    LINKEDIN_PRODUCTIVITY_TOOLS,
    register_linkedin_tools,
)
from .productivity_sheets import (
    SHEETS_PRODUCTIVITY_TOOLS,
    register_google_sheets_tools,
)
from .productivity_table import register_table_tools, table_reads, table_tools
from .productivity_web import (
    WEB_PRODUCTIVITY_TOOLS,
    register_web_tools,
)

LOGGER = logging.getLogger(__name__)

ConfigFactory = Callable[[], Mapping[str, Any]]

PRODUCTIVITY_MCP_INSTRUCTIONS = """\
This MCP server exposes productivity tools that run on the approving user's
connected accounts (Slack, mail, Google Sheets, Google Docs, LinkedIn). Mail is
a realm across the mail providers this deployment configures (Gmail, IMAP/SMTP
mailboxes such as iCloud Mail): when the user may have several
mailboxes, list accounts first and pass the chosen account_id; a mail call
without account_id and several eligible accounts answers account_required with
labeled candidates, which means ask the user, never pick a provider for them.
Upload a file before naming it in `files`. Request the upload address with
productivity_request_upload for mail, productivity_docs_request_upload for Docs
imports, or productivity_drive_request_upload for Drive. For a received mail
attachment, productivity_mail_attachment with as_file=true returns a link.
For Sheets, use search when the spreadsheet id is unknown, describe before
structural changes, and pass the returned stable ids to read or write tools. For
Docs, use search when the document id is unknown, get before editing, and pass
the returned document id and text indices to the edit and comment tools. For
LinkedIn, list accounts first when several may be connected, then publish; pass
the returned post_urn to the comment tool. LinkedIn exposes no feed, message or
post-content reads here. Web search and web fetch run on no connected account:
search finds and deduplicates pages (use it to FIND), fetch dereferences URLs
you already know (use it to READ), and when the operator configures a domain
allowlist, hosts outside it are dropped or denied server-side with the reason
in the result. Each account tool names the account access it needs. When a call reports a consent requirement, relay the reason
and connection_hub_url to the user instead of retrying blindly:
connect_required, claim_upgrade_required, and reconnect_required are fixed by
the user at connection_hub_url; account_required is fixed by resending the
same call with account_id set from candidates.
"""

# Declarative per-tool requirements, in the SAME shape application tool
# configs use (ToolClaimPolicy.from_tool_config). ``claims`` speak the
# PROVIDER's claim vocabulary - what a connected account of that provider
# row can hold. ``service`` is the kind the tool stands under where a person
# chooses tools; ``stricter_way`` marks a tool that is only used through a door
# of its own. ``says`` is what else a host must know before it lets somebody use
# the tool through another person's account: to whom it writes, for one. The
# surface says all of it in its answer to ``tools/list``
# (``connection_hub.mcp_tool_access``); a tool without a service is not offered.
SLACK_SERVICE = ("slack", "Slack")
MAIL_SERVICE = ("mail", "Mail")
SHEETS_SERVICE = ("sheets", "Sheets")
DOCS_SERVICE = ("docs", "Docs")
LINKEDIN_SERVICE = ("linkedin", "LinkedIn")
WEB_SERVICE = ("web", "Web")
# Several accounts of these can be used side by side: each tool takes the one that is meant.
SEVERAL_ACCOUNTS = frozenset({MAIL_SERVICE})

# These only make something new and give back nothing that stood there before.
# Every other tool on Docs, Drive, Sheets or the web, and every one on Slack, says
# ``others_text``: its answer can hold what somebody else wrote. A tool that writes
# says it too, because it can quote the place it wrote to. So a new tool says it
# until somebody adds it here. A mail tool says ``mailbox``, which says as much.
MAKES_ONLY_NEW = frozenset({
    "productivity_docs_create",
    "productivity_docs_import",
    "productivity_docs_request_upload",
    "productivity_drive_request_upload",
    "productivity_drive_upload_file",
    "productivity_sheets_create_spreadsheet",
    "productivity_slack_post",
    "productivity_slack_request_upload", "productivity_slack_upload",
})


def _under(
    service: tuple[str, str], tools: Mapping[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """The tools with their service; one that names its own keeps it."""
    return {name: {"service": service, **config} for name, config in tools.items()}


def _others_wrote(tools: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The tools of a service in which others write too, each with that word."""
    return {
        name: config if name in MAKES_ONLY_NEW
        else {**config, "says": {**config.get("says", {}), "others_text": True}}
        for name, config in tools.items()
    }


PRODUCTIVITY_TOOLS: dict[str, dict[str, Any]] = {
    "productivity_slack_search": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True},
        "label": "Search Slack",
        "description": "Searches the messages of the public channels you see in Slack.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:search"]},
                ],
            },
        },
    },
    "productivity_slack_ai_search": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True},
        "label": "Search Slack by meaning",
        "description": "Searches your public channels by what is meant, with Slack's own AI search.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:assistant:search:public", "slack:channels"]},
                ],
            },
        },
    },
    "productivity_slack_channels": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True, "not_given": ["for_own_agents"]},
        "label": "List channels",
        "description": "Lists your Slack channels. Private ones only for your own agents.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels"]},
                ],
            },
        },
    },
    "productivity_slack_history": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True, "not_given": ["for_own_agents"]},
        "label": "Read a channel",
        "description": "Reads the messages of a channel. Private ones only for your own agents, direct messages never.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels", "slack:history"]},
                ],
            },
        },
    },
    "productivity_slack_file": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True, "not_given": ["for_own_agents"]},
        "label": "Get a file from a channel",
        "description": "Gets a file that was shared in a channel. Private ones only for your own agents.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels", "slack:files:read"]},
                ],
            },
        },
    },
    # ``for_host``: only for a host that asks a person before a post, to learn which
    # channel a name means. It offers the tool to nobody. A hub that doesn't know the
    # word leaves the tool out.
    "productivity_slack_channel": {
        "service": SLACK_SERVICE,
        "says": {"others_text": True, "for_host": True},
        "label": "Find a Slack channel",
        "description": "Which channel a name stands for.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels"]},
                ],
            },
        },
    },
    # ``not_given``: the host that asks a person fills these two at the post, with
    # the channel they saw and the agent's own name. ``asked_only``: only that host
    # posts. An agent somebody connected directly is refused, for nobody would be
    # asked. A hub that doesn't know the word leaves the tool out.
    "productivity_slack_post": {
        "service": SLACK_SERVICE,
        "says": {"publishes": True, "asked_only": True, "not_given": ["channel_id", "sent_by"]},
        "label": "Post in a Slack channel",
        "description": "Post a plain text message in a Slack channel as the connected member.",
        "grants": ["slack:channels", "slack:post"],   # with the right of productivity_slack_channel, which the host asks first
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels", "slack:post"]},
                ],
            },
        },
    },
    # As a post, and its file as one of a mail: uploaded first, opened by the person who is asked, and only then given.
    "productivity_slack_upload": {
        "service": SLACK_SERVICE,
        "says": {"publishes": True, "asked_only": True, "not_given": ["channel_id", "files", "sent_by"], "shown_files": ["files"]},
        "label": "Post a file in a Slack channel",
        "description": "Posts a file in a Slack channel, with a few words if you like.",
        "grants": ["slack:channels", "slack:files:write"],   # with the right of productivity_slack_channel, which the host asks first
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:channels", "slack:files:write"]},
                ],
            },
        },
    },
    # A place of its own: whoever lends only their Slack account gives no right of a mailbox with it.
    "productivity_slack_request_upload": {
        "service": SLACK_SERVICE,
        "says": {"place_for_files": True},
        "label": "Upload a file for Slack",
        "description": "Gets the address for one file that a message in Slack will carry.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": "slack", "claims": ["slack:files:write"]},
                ],
            },
        },
    },
    # Mail is a REALM: which provider a call needs is the USER's choice of
    # mailbox, and which mail providers exist is the DEPLOYMENT's choice (its
    # descriptor). Neither is known when this code is written, so the mail
    # tools declare no provider here. At call time the realm (mail/realm.py)
    # discovers the members from the hub catalog and the tool gates through
    # the same enforcement as every other tool, with an ``any_of`` group over
    # the members as its requirement; the enforcement answers which account
    # was chosen and the call routes to that provider's transport. What a tool
    # needs of the mailbox stands in ``mail_need``.
    "productivity_mail_accounts": {
        "service": MAIL_SERVICE,
        "grants": ["mail:read"],
        "says": {"lists_accounts": True},
        "label": "List mail accounts",
        "description": (
            "List the user's connected mail accounts across providers, with "
            "what each may do. Reads KDCube's own connection records; takes "
            "no account_id and needs no provider claim."
        ),
    },
    "productivity_mail_search": {
        "service": MAIL_SERVICE,
        "mail_need": "read",
        "says": {"mailbox": "search"},
        "label": "Search mail",
        "description": "Search one of the user's connected mail accounts.",
    },
    "productivity_mail_get": {
        "service": MAIL_SERVICE,
        "mail_need": "read",
        "says": {"mailbox": "read"},
        "label": "Read mail message",
        "description": "Read one message from one of the user's connected mail accounts.",
    },
    "productivity_mail_attachment": {
        "service": MAIL_SERVICE,
        "mail_need": "read",
        "label": "Read mail attachment",
        "description": "Read one attachment of a message from one of the user's connected mail accounts.",
    },
    "productivity_mail_prepare_forward": {
        "service": MAIL_SERVICE,
        "mail_need": "read",
        "label": "Get a mail ready to forward",
        "description": "Puts the text and the files of a received mail together, so that they can be sent on. Sends nothing.",
    },
    # ``for_host``: a host that asks a person before a call shows them which mail its id means. No agent is offered it.
    "productivity_mail_which": {
        "service": MAIL_SERVICE,
        "mail_need": "read",
        "says": {"for_host": True},
        "label": "Say which mail it is",
        "description": "Who wrote a mail, its subject and its date.",
    },
    "productivity_request_upload": {
        "service": MAIL_SERVICE,
        "mail_need": "send",
        # It only makes a place for a file that a later call names, so a host asks nobody about it.
        "says": {"place_for_files": True},
        "label": "Upload a file for a mail",
        "description": "Get the address for one file that a mail will carry.",
    },
    "productivity_mail_send": {
        "service": MAIL_SERVICE,
        "mail_need": "send",
        # A host lets nobody use it through another person's account unless it checks these. The person asked for a yes
        # sees the message as plain text; HTML can't be shown whole there, so such a call never carries it. Uploaded files go
        # only through a host that has the person open them first (``shown_files``); for every other they stay not given.
        "says": {
            "recipients": ["bcc", "cc", "to"], "sends": True,
            "not_given": ["attachments_base64", "body_html", "files"], "shown_files": ["files"],
        },
        "label": "Send mail message",
        "description": "Send an email from one of the user's connected mail accounts.",
    },
    "productivity_mail_send_draft": {
        "service": MAIL_SERVICE,
        "mail_need": "send",
        # It names no recipient, so no host could check to whom the draft goes.
        "stricter_way": True,
        "label": "Send reviewed draft",
        "description": "Send a draft the user reviewed in their Drafts folder, exactly as stored, and remove it.",
    },
    "productivity_mail_draft": {
        "service": MAIL_SERVICE,
        "mail_need": "draft",
        "says": {"recipients": ["bcc", "cc", "to"], "not_given": ["file_as_sent", "files"]},
        "label": "Draft mail message",
        "description": (
            "Create a DRAFT in one of the user's connected mail accounts "
            "without sending it."
        ),
    },
    **_under(SHEETS_SERVICE, _others_wrote(SHEETS_PRODUCTIVITY_TOOLS)),
    **_under(DOCS_SERVICE, _others_wrote(DOCS_PRODUCTIVITY_TOOLS)),
    **_under(LINKEDIN_SERVICE, LINKEDIN_PRODUCTIVITY_TOOLS),
    **_under(WEB_SERVICE, _others_wrote(WEB_PRODUCTIVITY_TOOLS)),
}

# Every action of the named services that has no tool above, straight from their tables.
TABLE_TOOLS = table_tools(PRODUCTIVITY_TOOLS, {service[0]: service for service in (
    SLACK_SERVICE, MAIL_SERVICE, SHEETS_SERVICE, DOCS_SERVICE, LINKEDIN_SERVICE)})
PRODUCTIVITY_TOOLS.update(TABLE_TOOLS)

# The tools that change nothing, as each says it in its annotations. The door
# needs it before the tools are built: a yes to a tool that only reads doesn't
# hold once it writes. A tool that isn't here counts as writing.
READ_ONLY_TOOLS = frozenset({
    "productivity_docs_export",
    "productivity_docs_get",
    "productivity_docs_get_comment",
    "productivity_docs_get_structure",
    "productivity_docs_list_comments",
    "productivity_docs_list_tabs",
    "productivity_docs_read_image",
    "productivity_docs_search",
    "productivity_drive_list_folder",
    "productivity_drive_download_file",
    "productivity_linkedin_accounts",
    "productivity_linkedin_profile",
    "productivity_mail_accounts",
    "productivity_mail_attachment",
    "productivity_mail_get",
    "productivity_mail_prepare_forward",
    "productivity_mail_search",
    "productivity_mail_which",
    "productivity_sheets_describe",
    "productivity_sheets_read",
    "productivity_sheets_search",
    "productivity_slack_channels",
    "productivity_slack_file",
    "productivity_slack_history",
    "productivity_slack_channel",
    "productivity_slack_search",
    "productivity_slack_ai_search",
    "productivity_web_fetch",
    "productivity_web_search",
}) | table_reads(TABLE_TOOLS)


def tool_requirements(tool_name: str) -> list[dict[str, Any]]:
    """The tool's declared connected-account requirements, parsed through the
    canonical ToolClaimPolicy reader (so the declaration and the enforcement
    can never drift on shape)."""
    policy = ToolClaimPolicy.from_tool_config(
        tool_name, PRODUCTIVITY_TOOLS.get(tool_name) or {}
    )
    return [item.to_dict() for item in policy.connected_accounts]


def tool_grants(tool_name: str) -> list[str]:
    """What a Card needs at this surface's door for the tool. The last claim of
    its account requirement names what the tool does; the ones before it are
    what it reads on the way. A mail tool names its need, whichever mailbox the
    person has, and a tool without an account names its own."""
    config = PRODUCTIVITY_TOOLS[tool_name]
    if config.get("mail_need"):
        return [f"mail:{config['mail_need']}"]
    return list(config.get("grants") or ()) or [
        item["claims"][-1] for item in tool_requirements(tool_name)
    ]


def productivity_door_policies() -> dict[str, dict[str, Any]]:
    """The tools of this surface for its endpoint's policy, each with the access
    it says in ``tools/list``. The door refuses a tool that isn't here. A mail
    tool runs on whichever mailbox the person has, which only the deployment's
    providers can tell, so its accounts are ``None``: in a project it is used
    through the project's own services, and the door compares the rest of its access with what a Card accepted."""
    return {
        name: {
            **config.get("says", {}),
            "service": {
                **dict(zip(("id", "label"), config["service"], strict=True)),
                **({"several_accounts": True} if config["service"] in SEVERAL_ACCOUNTS else {}),
            },
            "grants": tool_grants(name),
            "accounts": None if config.get("mail_need") else tool_requirements(name),
            "stricter_way": bool(config.get("stricter_way")),
            "read_only": name in READ_ONLY_TOOLS,
        }
        for name, config in PRODUCTIVITY_TOOLS.items()
        if config.get("service")
    }


def mail_tool_requirement(
    tool_name: str, specs: list[MailProviderSpec]
) -> dict[str, Any]:
    """What a mail tool needs of the mailbox, over this deployment's providers."""
    return mail_requirement(specs, PRODUCTIVITY_TOOLS[tool_name]["mail_need"])


async def productivity_tool_meta() -> dict[str, dict[str, Any]]:
    """What each tool says about the access it needs, from the requirement its
    calls are checked against. A tool whose access can't be told says nothing."""
    specs: list[MailProviderSpec] | None = None
    said: dict[str, dict[str, Any]] = {}
    for name, config in PRODUCTIVITY_TOOLS.items():
        requirements = tool_requirements(name)
        if config.get("mail_need"):
            if specs is None:
                specs = await deployment_mail_providers()
            requirements = [mail_tool_requirement(name, specs)]
        service_id, service_label = config.get("service") or ("", "")
        try:
            said[name] = tool_access_meta(
                service_id=service_id,
                service_label=service_label,
                grants=tool_grants(name),
                accounts=requirements,
                stricter_way=bool(config.get("stricter_way")),
                several_accounts=config.get("service") in SEVERAL_ACCOUNTS,
                **config.get("says", {}),
            )
        except (TypeError, ValueError):   # TypeError: the hub's package is older than what is said here
            LOGGER.warning("[productivity] access not said tool=%s", name)
    return said


def build_productivity_mcp_app(
    *,
    name: str,
    config_factory: ConfigFactory,
    tenant_factory: Callable[[], str],
    project_factory: Callable[[], str],
    request: Any = None,
    mail_files: MailFiles | None = None,
    call_service: Callable[[str, str, str, dict[str, Any]], Any] | None = None,
):
    """Build the managed productivity MCP surface (plain tools, stateless)."""

    try:
        from kdcube_ai_app.apps.chat.sdk.runtime.mcp.server import KDCubeMCPServer
        from mcp.types import Icon, ToolAnnotations
    except Exception as exc:  # pragma: no cover - runtime dependency
        raise ImportError("mcp server SDK is not installed") from exc

    icons = kdcube_mcp_icons(Icon, request=request)
    mcp = KDCubeMCPServer(
        name,
        instructions=PRODUCTIVITY_MCP_INSTRUCTIONS,
        icons=icons,
        website_url=kdcube_website_url(request=request),
        tool_meta=productivity_tool_meta,
    )

    slack = SlackTools()
    gmail = GmailTools()
    imap_transports: dict[str, ImapSmtpMailTools] = {}

    def _mail_transport(spec: MailProviderSpec) -> Any:
        """The transport for a realm member: the shared Gmail tools, or one
        IMAP/SMTP transport per provider instance carrying its hosts."""
        if spec.transport == "gmail":
            return gmail
        transport = imap_transports.get(spec.provider_id)
        if transport is None:
            transport = ImapSmtpMailTools(
                provider_id=spec.provider_id,
                connector_app_id=spec.connector_app_id,
                settings=spec.settings,
                label=spec.label,
            )
            imap_transports[spec.provider_id] = transport
        return transport

    def _prepare() -> None:
        """Per-call request binding, mirroring the named-services bridge:

        - the public origin the client connected to (absolute out-of-band
          URLs);
        - the surface's connector-app declaration (which connector app serves
          each provider - never a user pick);
        - the calling client's delegated identity + per-account claim scope,
          so connected-account resolution is default-CLOSED for delegated
          callers (empty binding = nothing granted -> agent-grant consent).
        """
        set_public_base_url_from_request(request)
        bind_service_connector_apps_from_config(dict(config_factory() or {}))
        from connection_hub.agent_account_scope import (
            set_agent_account_scope,
            set_agent_identity,
        )

        view = delegated_credential_view(request)
        set_agent_account_scope(view.account_scope)
        set_agent_identity(
            client_id=view.client_id,
            resource=view.resources[0] if view.resources else "",
        )

    async def _enforce(
        tool_name: str,
        operation: str,
        account_id: str = "",
        requirements: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """``requirements`` overrides the tool's static declaration for calls
        that have already chosen an account: the realm passes the chosen
        account's own provider requirement, so an iCloud pick is enforced as
        iCloud and never as the Gmail default."""
        _prepare()
        return await enforce_tool_requirements(
            request,
            tool_name=tool_name,
            operation=operation,
            requirements=(
                requirements if requirements is not None else tool_requirements(tool_name)
            ),
            account_id=account_id,
            tenant=tenant_factory(),
            project=project_factory(),
        )

    async def _route_mail(
        tool_name: str, operation: str, account_id: str
    ) -> tuple[MailAccount | None, dict[str, Any] | None]:
        """One mail call's gate and routing.

        The gate is the declared shape every other tool uses, with the realm's
        ``any_of`` group as its requirement: the group's members are the mail
        providers this deployment configures (discovered from the hub catalog),
        each with the claim this verb needs there. Enforcement then decides
        exactly as for any tool: one eligible account proceeds, several across
        providers answer account_required with labeled candidates, none leads
        with the connect-first consent naming every member. What comes back is
        the account chosen, so the call routes to that provider's transport.

        Returns (account, denial); a denial is the tool's result."""
        _prepare()
        need = PRODUCTIVITY_TOOLS[tool_name]["mail_need"]
        specs = await discover_mail_providers()
        if not specs:
            return None, connect_required_envelope(
                where=tool_name, need=need, specs=[],
                tenant=tenant_factory(), project=project_factory(),
            )
        accounts = await list_mail_accounts(specs=specs)
        wanted = str(account_id or "").strip()
        if wanted and not any(item.account_id == wanted for item in accounts):
            return None, {
                "ok": False,
                "error": {
                    "code": "account_not_found",
                    "message": f"No connected mail account has id {wanted!r}.",
                    "where": tool_name,
                    "retryable": True,
                },
                "ret": {
                    "reason": "account_not_found",
                    "account_id": wanted,
                    "candidates": [item.public_dict() for item in accounts if item.allows(need)],
                },
            }

        async def _accounts_of(provider_id: str) -> list[Any]:
            return [item for item in accounts if item.provider.provider_id == provider_id]

        resolution = await resolve_tool_requirements(
            request,
            tool_name=tool_name,
            operation=operation,
            requirements=[mail_tool_requirement(tool_name, specs)],
            account_id=wanted,
            tenant=tenant_factory(),
            project=project_factory(),
            accounts_lister=_accounts_of,
        )
        if resolution.denial is not None:
            return None, resolution.denial
        chosen = resolution.account_for(0)
        if chosen is None:
            return None, connect_required_envelope(
                where=tool_name, need=need, specs=specs,
                tenant=tenant_factory(), project=project_factory(),
            )
        account = next(
            (item for item in accounts if item.account_id == chosen.account_id), None
        )
        if account is None:
            spec = next((item for item in specs if item.provider_id == chosen.provider_id), specs[0])
            account = MailAccount(account_id=chosen.account_id, provider=spec)
        return account, None

    def _post_rules(sent_by: str) -> SlackPostRules:
        # The line stands there whatever comes in, so nobody takes the message for typed by the person.
        named = " ".join("".join(sign for sign in sent_by if sign.isprintable() or sign.isspace()).split())
        return SlackPostRules(channels_only=True, plain_text=True, link_previews=False,
                              sender_note=f"Sent by the agent {named}" if named else "Sent by an agent")

    def _no_files(where: str) -> dict[str, Any]:
        return refused("upload_not_configured", "This deployment has no upload path configured.", where)

    async def _with_files(
        where: str, files: list[dict[str, Any]] | None, attachments_base64: str, run: Callable[[str], Any],
    ) -> dict[str, Any]:
        """``run`` with the attachments: those written into the call, or the very bytes of the files it names."""
        if not files:
            return await run(attachments_base64)
        if mail_files is None:
            return _no_files(where)
        if attachments_base64:
            return refused("files_given_twice", "Give files or attachments_base64, not both.", where)
        attachments, why = await mail_files.read(files, where=where)
        if why is not None:
            return why
        answer = await run(attachments)
        if isinstance(answer, dict) and answer.get("ok"):
            await mail_files.drop(files)
        return answer

    @mcp.tool(
        name="productivity_slack_search",
        title="Search Slack",
        description=(
            "Search Slack messages visible to the approving user's connected "
            "Slack account. Returns {ok, error, ret}; ret contains matching "
            "messages with channel, author, text, permalink."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Search Slack"),
        structured_output=False,
    )
    async def _productivity_slack_search(
        query: Annotated[str, Field(description="Slack search query.")],
        count: Annotated[
            int,
            Field(ge=1, le=20, description="Maximum results to return, 1-20."),
        ] = 10,
        account_id: Annotated[
            str,
            Field(
                description=(
                    "Optional connected account id when the user has several "
                    "Slack workspaces."
                )
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_search", "search", account_id)
        if denial is not None:
            return denial
        # Its words and its form stay as they were: a yes to this tool is bound to both, and this only leaves something out.
        return await slack.search_channels(query=query, count=count, account_id=account_id)

    @mcp.tool(
        name="productivity_slack_ai_search",
        title="Search Slack by meaning",
        description=(
            "Search the messages of public channels with Slack's own AI search: ask as you would ask a person, the words needn't match. "
            "Slack allows about ten such searches a minute. Returns {ok, error, ret}; ret.messages has channel, author, text, "
            "timestamp and permalink. When error.code is slack_ai_search_not_there, use productivity_slack_search."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Search Slack by meaning"),
        structured_output=False,
    )
    async def _productivity_slack_ai_search(
        query: Annotated[str, Field(max_length=1000, description="What you want to know, as a question or in a few words.")],
        count: Annotated[int, Field(ge=1, le=20, description="Maximum results to return, 1-20.")] = 10,
        account_id: Annotated[
            str, Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_ai_search", "search", account_id)
        if denial is not None:
            return denial
        return await slack.ai_search_channels(query=query, count=count, account_id=account_id)

    @mcp.tool(
        name="productivity_slack_channels",
        title="List Slack channels",
        description=(
            "List the channels the approving user's Slack account sees, never direct or group messages. Returns {ok, error, ret}; ret.channels has id, name, is_private, is_member, "
            "topic and purpose. More follow when ret.next_cursor isn't empty."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="List Slack channels"),
        structured_output=False,
    )
    async def _productivity_slack_channels(
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum channels to return, 1-200.")] = 100,
        cursor: Annotated[str, Field(description="ret.next_cursor of the call before.")] = "",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
        for_own_agents: Annotated[
            bool,
            Field(description=(
                "Whether only the approving user's own agents see the answer. Then private channels they are in count too. "
                "A host that lends the account to a project fills it in."
            )),
        ] = False,
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_channels", "list", account_id)
        if denial is not None:
            return denial
        return await slack.list_channels(limit=limit, cursor=cursor, account_id=account_id, private=for_own_agents)

    @mcp.tool(
        name="productivity_slack_history",
        title="Read a Slack channel",
        description=(
            "Read the messages of one channel, newest first. Direct and group messages are refused. Take the id from "
            "productivity_slack_channels. Returns {ok, error, ret}; ret.messages has user, text, timestamp, thread_ts and "
            "files, whose id productivity_slack_file takes. More follow when ret.next_cursor isn't empty."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read a Slack channel"),
        structured_output=False,
    )
    async def _productivity_slack_history(
        channel_id: Annotated[str, Field(max_length=41, description="The channel's id, for example C0123ABCD.")],
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum messages to return, 1-100.")] = 20,
        cursor: Annotated[str, Field(description="ret.next_cursor of the call before.")] = "",
        oldest: Annotated[str, Field(description="Only messages after this Slack timestamp.")] = "",
        latest: Annotated[str, Field(description="Only messages before this Slack timestamp.")] = "",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
        for_own_agents: Annotated[
            bool,
            Field(description=(
                "Whether only the approving user's own agents see the answer. Then private channels they are in count too. "
                "A host that lends the account to a project fills it in."
            )),
        ] = False,
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_history", "read", account_id)
        if denial is not None:
            return denial
        return await slack.read_channel(
            channel=channel_id, limit=limit, cursor=cursor, oldest=oldest, latest=latest, account_id=account_id,
            private=for_own_agents,
        )

    @mcp.tool(
        name="productivity_slack_file",
        title="Get a file from a Slack channel",
        description=(
            "Get one file that was shared in a channel. Take its id from productivity_slack_history. Returns {ok, error, ret} "
            "with ret.filename, ret.mime_type and ret.size_bytes. With as_file=true also the file itself: up to 25MB, checked "
            "for viruses, as ret.url to fetch within a minute, with ret.size, ret.sha256 and ret.staged_ref."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Get a file from a Slack channel"),
        structured_output=False,
    )
    async def _productivity_slack_file(
        file_id: Annotated[str, Field(max_length=40, description="The file's id, for example F0123ABCD.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
        as_file: Annotated[bool, Field(description="Answer with a link to fetch the file, not only with what it is.")] = False,
        for_own_agents: Annotated[
            bool,
            Field(description=(
                "Whether only the approving user's own agents see the answer. Then private channels they are in count too. "
                "A host that lends the account to a project fills it in."
            )),
        ] = False,
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_file", "read", account_id)
        if denial is not None:
            return denial
        if as_file and mail_files is None:
            return _no_files("productivity_slack_file")
        answer = await slack.read_file(
            file_id=file_id, max_bytes=MAX_STAGED_FILE_BYTES, with_bytes=as_file, account_id=account_id,
            private=for_own_agents,
        )
        return await mail_files.give(answer, where="productivity_slack_file") if as_file else answer

    @mcp.tool(
        name="productivity_slack_channel",
        title="Find a Slack channel",
        description=(
            "Which channel of the approving user's Slack workspace a name stands for. A channel that "
            "is shared with another company, archived or no channel is refused. Returns {ok, error, "
            "ret}; ret={id,name,workspace,private,account_id}."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Find a Slack channel"),
        structured_output=False,
    )
    async def _productivity_slack_channel(
        channel: Annotated[str, Field(max_length=81, description="The channel as #name.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_channel", "read", account_id)
        if denial is not None:
            return denial
        return await slack.find_channel(name=channel, account_id=account_id)

    @mcp.tool(
        name="productivity_slack_post",
        title="Post in a Slack channel",
        description=(
            "Post a message in a Slack channel through the approving user's connected Slack "
            "account. Slack shows it as written by that person, with a last line that says an "
            "agent sent it. Only a channel of their own workspace, named as #name; never a person, "
            "nor a channel shared with another company. Plain text: mentions notify nobody, links "
            "have no preview, * and _ stay signs. Returns {ok, error, ret}; ret={channel,timestamp,"
            "message,account_id}. When ret.outcome_unknown is true, don't post it again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Post in a Slack channel"),
        structured_output=False,
    )
    async def _productivity_slack_post(
        channel: Annotated[str, Field(max_length=81, description="The channel as #name. An id isn't taken.")],
        text: Annotated[
            str, Field(max_length=4000, description="The message, at most 4000 characters.")
        ],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
        channel_id: Annotated[
            str,
            Field(
                max_length=40,
                description=(
                    "Filled in by a host that asked a person: the id productivity_slack_channel gave. "
                    "Nothing is posted when the name means another channel by now."
                ),
            ),
        ] = "",
        sent_by: Annotated[
            str,
            Field(
                max_length=80,
                description="Filled in by a host that knows the agent: its name, for the last line. Leave it empty.",
            ),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_post", "action", account_id)
        if denial is not None:
            return denial
        return await slack.post_message(
            channel=channel,
            text=text,
            account_id=account_id,
            channel_id=channel_id,
            rules=_post_rules(sent_by),
        )

    @mcp.tool(
        name="productivity_slack_upload",
        title="Post a file in a Slack channel",
        description=(
            "Post one file in a Slack channel through the approving user's connected Slack account, as "
            "productivity_slack_post does with a text. Attach the file by naming it in "
            "`files`. Only a channel of their own workspace, named as #name. Returns {ok, error, ret}; ret={channel,file_id,"
            "filename,size_bytes,account_id}. When ret.outcome_unknown is true, don't post it again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Post a file in a Slack channel"),
        structured_output=False,
    )
    async def _productivity_slack_upload(
        channel: Annotated[str, Field(max_length=81, description="The channel as #name. An id isn't taken.")],
        files: Annotated[
            list[dict[str, Any]] | None,
            Field(description="The one file, uploaded before with productivity_slack_request_upload: "
                              "[{staged_ref, filename, size, sha256}], at most 25 MB."),
        ] = None,
        comment: Annotated[str, Field(max_length=2000, description="A few words to stand with the file, as plain text.")] = "",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
        channel_id: Annotated[
            str, Field(max_length=40, description="Filled in by a host that asked a person, as for productivity_slack_post."),
        ] = "",
        sent_by: Annotated[
            str, Field(max_length=80, description="Filled in by a host that knows the agent: its name. Leave it empty."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_upload", "action", account_id)
        if denial is not None:
            return denial
        if not isinstance(files, list) or len(files) != 1:
            return refused("one_file_required", "Name exactly one uploaded file in `files`. Nothing was posted.", "productivity_slack_upload")

        async def share(loaded: str) -> dict[str, Any]:
            one = json.loads(loaded)[0]
            return await slack.share_file(
                channel=channel, filename=one["filename"], data=base64.b64decode(one["content_base64"]), comment=comment,
                channel_id=channel_id, account_id=account_id, rules=_post_rules(sent_by),
            )
        return await _with_files("productivity_slack_upload", files, "", share)

    @mcp.tool(
        name="productivity_slack_request_upload",
        title="Upload a file for Slack",
        description=(
            "Get the address for one file that productivity_slack_upload will post. POST the bytes there within its time, then "
            "name the file with ret.staged_ref, ret.filename, its size and its sha256. Nothing is posted by this. "
            "Returns {ok, error, ret}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Upload a file for Slack"),
        structured_output=False,
    )
    async def _productivity_slack_request_upload(
        filename: Annotated[str, Field(max_length=255, description="The file's name, as Slack will show it.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several Slack workspaces."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_slack_request_upload", "action", account_id)
        if denial is not None:
            return denial
        if mail_files is None:
            return _no_files("productivity_slack_request_upload")
        return await mail_files.place(filename, where="productivity_slack_request_upload")

    @mcp.tool(
        name="productivity_mail_accounts",
        title="List mail accounts",
        description=(
            "List the approving user's connected mail accounts across the "
            "configured mail providers with account_id, address, and what "
            "each may do (read, draft, send). Call this first when the user "
            "has more than one mailbox, then pass the chosen account_id to the "
            "other mail tools. Returns {ok, error, ret}."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="List mail accounts"),
        structured_output=False,
    )
    async def _productivity_mail_accounts() -> dict[str, Any]:
        _prepare()
        accounts = await list_mail_accounts()
        rows = [account.public_dict() for account in accounts]
        return {
            "ok": True,
            "error": None,
            "ret": {
                "accounts": rows,
                "count": len(rows),
                "providers": sorted({row["provider"] for row in rows}),
            },
        }

    @mcp.tool(
        name="productivity_mail_search",
        title="Search mail",
        description=(
            "Search the approving user's connected mail account. With several "
            "connected mail accounts and no account_id this returns "
            "account_required with the candidates: ask the user, then resend "
            "with account_id. Returns {ok, error, ret}; ret contains message "
            "ids, subjects, senders, dates, snippets."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Search mail"),
        structured_output=False,
    )
    async def _productivity_mail_search(
        query: Annotated[
            str,
            Field(
                description=(
                    "Mail search query, for example "
                    "'from:alice@example.com newer_than:7d'."
                )
            ),
        ] = "",
        max_results: Annotated[
            int,
            Field(ge=1, le=10, description="Maximum messages to return, 1-10."),
        ] = 5,
        account_id: Annotated[
            str,
            Field(
                description=(
                    "Optional connected account id when the user has several "
                    "mail accounts."
                )
            ),
        ] = "",
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_search", "search", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        if transport is gmail:
            return await gmail.search_gmail(
                query=query, max_results=max_results, account_id=account.account_id
            )
        return await transport.search(
            query=query, max_results=max_results, account_id=account.account_id
        )

    @mcp.tool(
        name="productivity_mail_get",
        title="Read mail message",
        description=(
            "Read one message body and attachment metadata from the approving "
            "user's connected mail account. Use productivity_mail_search first "
            "to get the message id. Returns {ok, error, ret}."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read mail message"),
        structured_output=False,
    )
    async def _productivity_mail_get(
        message_id: Annotated[
            str,
            Field(description="Mail message id returned by productivity_mail_search."),
        ],
        include_html: Annotated[
            bool, Field(description="Include the HTML body in the result.")
        ] = False,
        account_id: Annotated[
            str,
            Field(
                description=(
                    "Optional connected account id when the user has several "
                    "mail accounts."
                )
            ),
        ] = "",
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_get", "get", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        if transport is gmail:
            return await gmail.read_gmail_message(
                message_id=message_id, include_html=include_html, account_id=account.account_id
            )
        return await transport.read_message(
            message_id=message_id, include_html=include_html, account_id=account.account_id
        )

    @mcp.tool(
        name="productivity_mail_attachment",
        title="Read mail attachment",
        description=(
            "Read one attachment of a message in the approving user's connected "
            "mail account and return its bytes as base64 (inline reads are "
            "capped at 10MB). Use productivity_mail_get first: its attachments "
            "list carries the stable part_id. Returns {ok, error, ret} with "
            "ret.filename, ret.mime_type, ret.size_bytes, ret.content_base64. "
            "With as_file=true the bytes stay out of the answer: up to 25MB, "
            "checked for viruses, as ret.url to fetch within a minute, with "
            "ret.filename, ret.size, ret.sha256 and ret.staged_ref, which "
            "productivity_mail_send can name for an hour."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read mail attachment"),
        structured_output=False,
    )
    async def _productivity_mail_attachment(
        message_id: Annotated[
            str,
            Field(description="Mail message id returned by productivity_mail_search."),
        ],
        part_id: Annotated[
            str,
            Field(description="Stable attachment part id from productivity_mail_get (preferred selector)."),
        ] = "",
        attachment_id: Annotated[
            str,
            Field(description="Provider attachment id from the same productivity_mail_get call, when part_id is unknown."),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description=(
                    "Optional connected account id when the user has several "
                    "mail accounts."
                )
            ),
        ] = "",
        as_file: Annotated[
            bool, Field(description="Answer with a link to fetch the file instead of its bytes."),
        ] = False,
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_attachment", "attachment", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        if as_file and mail_files is None:
            return _no_files("productivity_mail_attachment")
        read = gmail.read_gmail_attachment if transport is gmail else transport.read_attachment
        answer = await read(
            message_id=message_id, part_id=part_id, attachment_id=attachment_id,
            account_id=account.account_id, **({"max_bytes": MAX_STAGED_FILE_BYTES} if as_file else {}),
        )
        return await mail_files.give(answer, where="productivity_mail_attachment") if as_file else answer

    @mcp.tool(
        name="productivity_mail_prepare_forward",
        title="Get a mail ready to forward",
        description=(
            "Put a received message together so that it can be forwarded: its text with who wrote it and when, your note above it, "
            "and its files, checked for viruses. Nothing is sent. Pass ret.subject, ret.body_markdown and ret.files on to "
            "productivity_mail_send unchanged, with `to` and the same account_id. The files wait there for a day. Returns "
            "{ok, error, ret}; tell the person when ret.text_was_cut is true."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Get a mail ready to forward"),
        structured_output=False,
    )
    async def _productivity_mail_prepare_forward(
        message_id: Annotated[str, Field(description="Mail message id returned by productivity_mail_search.")],
        note: Annotated[str, Field(max_length=10000, description="A few words to stand above the forwarded message.")] = "",
        with_files: Annotated[bool, Field(description="Take the message's files along: at most 10, 25 MB together.")] = True,
        account_id: Annotated[
            str, Field(description="Optional connected account id when the user has several mail accounts."),
        ] = "",
    ) -> dict[str, Any]:
        tool = "productivity_mail_prepare_forward"
        account, denial = await _route_mail(tool, "get", account_id)
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        if transport is gmail:
            told = await gmail.read_gmail_message(message_id=message_id, max_body_chars=TEXT_READ, account_id=account.account_id)
        else:
            told = await transport.read_message(message_id=message_id, account_id=account.account_id)
        if not told.get("ok"):
            return told
        ret = dict(told.get("ret") or {})
        fetch = gmail.read_gmail_attachment if transport is gmail else transport.read_attachment
        return await ready_to_forward(
            {**(ret.get("message") or ret), "account_id": account.account_id}, note=note, with_files=with_files, mail_files=mail_files,
            where=tool, fetch=lambda one: fetch(
                message_id=message_id, part_id=str(one.get("part_id") or ""), attachment_id=str(one.get("attachment_id") or ""),
                account_id=account.account_id, max_bytes=MAX_STAGED_FILE_BYTES))

    @mcp.tool(
        name="productivity_mail_which",
        title="Say which mail it is",
        description=(
            "Who wrote one message in the approving user's connected mail account, its subject and its date, never its text. "
            "Returns {ok, error, ret}; ret={from_address,from_name,subject,date,account_id}. from_address is empty when the "
            "message doesn't name exactly one sender."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Say which mail it is"),
        structured_output=False,
    )
    async def _productivity_mail_which(
        message_id: Annotated[str, Field(max_length=2000, description="Mail message id returned by productivity_mail_search.")],
        account_id: Annotated[
            str, Field(description="Optional connected account id when the user has several mail accounts."),
        ] = "",
    ) -> dict[str, Any]:
        account, denial = await _route_mail("productivity_mail_which", "get", account_id)
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        read = gmail.read_gmail_head if transport is gmail else transport.read_head
        return await read(message_id=message_id, account_id=account.account_id)

    @mcp.tool(
        name="productivity_request_upload",
        title="Upload a file for a mail",
        description=(
            "Get a place for one file, so that its bytes never go through a tool call. POST the raw bytes to "
            "ret.upload_url (Content-Type application/octet-stream, no form) before ret.expires_at, up to ret.max_bytes. "
            "Then name the file in `files` of productivity_mail_send or productivity_mail_draft with ret.staged_ref, "
            "ret.filename, its size in bytes and its SHA-256 in small hex letters. One place takes one file; it is kept "
            "for a day at most and gone after sending. Returns {ok, error, ret}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Upload a file for a mail"),
        structured_output=False,
    )
    async def _productivity_request_upload(
        filename: Annotated[str, Field(description="The file's name, without a folder.")],
        account_id: Annotated[
            str, Field(description="The account the mail will go from, when the user has several mail accounts."),
        ] = "",
    ) -> dict[str, Any]:
        _account, denial = await _route_mail("productivity_request_upload", "request_upload", account_id)
        if denial is not None:
            return denial
        if mail_files is None:
            return _no_files("productivity_request_upload")
        return await mail_files.place(filename, where="productivity_request_upload")

    @mcp.tool(
        name="productivity_mail_draft",
        title="Draft mail message",
        description=(
            "Create a DRAFT email in the approving user's connected mail "
            "account without sending it. The person reviews it in Drafts and "
            "either sends it in their mail client or releases it through "
            "productivity_mail_send_draft. Attach a file by uploading it first with "
            "productivity_request_upload and naming it in `files`: 25MB together. "
            "attachments_base64 is only for a very small file. "
            "Returns {ok, error, ret}; ret carries the draft id."
        ),
        annotations=write_annotations(ToolAnnotations, title="Draft mail message"),
        structured_output=False,
    )
    async def _productivity_mail_draft(
        to: Annotated[
            str,
            Field(
                description=(
                    "Comma, semicolon, or newline separated recipient email "
                    "addresses. May be empty for a recipientless draft."
                )
            ),
        ] = "",
        subject: Annotated[str, Field(description="Email subject.")] = "",
        body_markdown: Annotated[
            str,
            Field(description="Markdown body stored as text and HTML."),
        ] = "",
        cc: Annotated[
            str,
            Field(description="Optional cc recipients, same separators as `to`."),
        ] = "",
        bcc: Annotated[
            str,
            Field(description="Optional bcc recipients, same separators as `to`."),
        ] = "",
        body_html: Annotated[
            str,
            Field(description="Optional complete HTML body. Leave empty when using body_markdown."),
        ] = "",
        attachments_base64: Annotated[
            str,
            Field(
                description=(
                    "Optional JSON list of {filename, content_base64, "
                    "mime_type?} attachments. " + SMALL_IN_A_CALL + " For more, use `files`."
                )
            ),
        ] = "",
        account_id: Annotated[
            str,
            Field(
                description=(
                    "Optional connected account id when the user has several "
                    "mail accounts."
                )
            ),
        ] = "",
        file_as_sent: Annotated[
            bool,
            Field(description=(
                "File the message in the Sent folder as already sent (no draft flag) instead of "
                "Drafts. Nothing is transmitted: this records a message that already went out."
            )),
        ] = False,
        files: Annotated[
            list[dict[str, Any]] | None,
            Field(description=(
                "Files uploaded before, each {staged_ref, filename, size, sha256}: at most 10, 25 MB together. "
                "Get the place with productivity_request_upload, POST the bytes there, then name the file here."
                " In a project a draft carries no file: use productivity_mail_send there."
            )),
        ] = None,
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_draft", "draft", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        create = gmail.create_gmail_draft if transport is gmail else transport.create_draft
        return await _with_files("productivity_mail_draft", files, attachments_base64, lambda attachments: create(
            to=to, subject=subject, body_markdown=body_markdown, cc=cc, bcc=bcc, body_html=body_html,
            attachments_base64=attachments, account_id=account.account_id, file_as_sent=file_as_sent,
        ))

    @mcp.tool(
        name="productivity_mail_send",
        title="Send mail message",
        description=(
            "Send an email from the approving user's connected mail account "
            "(same fields as productivity_mail_draft). Attach a file by naming it in `files`: "
            "25 MB together. Sending is final: prefer productivity_mail_draft "
            "plus productivity_mail_send_draft when the person wants to review "
            "first. Returns {ok, error, ret}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Send mail message"),
        structured_output=False,
    )
    async def _productivity_mail_send(
        to: Annotated[str, Field(description="Comma, semicolon, or newline separated recipient email addresses.")],
        subject: Annotated[str, Field(description="Email subject.")] = "",
        body_markdown: Annotated[str, Field(description="Markdown body sent as text and HTML.")] = "",
        cc: Annotated[str, Field(description="Optional cc recipients, same separators as `to`.")] = "",
        bcc: Annotated[str, Field(description="Optional bcc recipients, same separators as `to`.")] = "",
        body_html: Annotated[str, Field(description="Optional complete HTML body. Leave empty when using body_markdown.")] = "",
        attachments_base64: Annotated[
            str,
            Field(description=(
                "Optional JSON list of {filename, content_base64, mime_type?} attachments. " + SMALL_IN_A_CALL + " For more, use `files`."
            )),
        ] = "",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several mail accounts."),
        ] = "",
        files: Annotated[
            list[dict[str, Any]] | None,
            Field(description=(
                "Files uploaded before, each {staged_ref, filename, size, sha256}: at most 10, 25 MB together. "
                "Get the place with productivity_request_upload, POST the bytes there, then name the file here."
            )),
        ] = None,
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_send", "send", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        send = gmail.send_gmail_inline if transport is gmail else transport.send
        return await _with_files("productivity_mail_send", files, attachments_base64, lambda attachments: send(
            to=to, subject=subject, body_markdown=body_markdown, cc=cc, bcc=bcc, body_html=body_html,
            attachments_base64=attachments, account_id=account.account_id,
        ))

    @mcp.tool(
        name="productivity_mail_send_draft",
        title="Send reviewed draft",
        description=(
            "Send an existing draft from the approving user's connected mail "
            "account exactly as it sits in their Drafts folder, then remove the "
            "draft. What the person reviewed is what goes out, byte for byte "
            "(Bcc stripped in transit). draft_id comes from "
            "productivity_mail_draft. Returns {ok, error, ret}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Send reviewed draft"),
        structured_output=False,
    )
    async def _productivity_mail_send_draft(
        draft_id: Annotated[
            str,
            Field(description="Draft id returned by productivity_mail_draft (Gmail draft id, or the IMAP Drafts UID)."),
        ],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when the user has several mail accounts."),
        ] = "",
    ) -> dict[str, Any]:
        account, denial = await _route_mail(
            "productivity_mail_send_draft", "send_draft", account_id
        )
        if denial is not None:
            return denial
        assert account is not None
        transport = _mail_transport(account.provider)
        if transport is gmail:
            return await gmail.send_gmail_draft(draft_id=draft_id, account_id=account.account_id)
        return await transport.send_draft(draft_id=draft_id, account_id=account.account_id)

    register_google_sheets_tools(
        mcp=mcp,
        tool_annotations_type=ToolAnnotations,
        enforce=_enforce,
    )

    register_google_docs_tools(
        mcp,
        service=GoogleDocsService(),
        enforce_tool=_enforce,
        staged_files=mail_files,
    )

    async def _place(filename: str, where: str) -> dict[str, Any]:
        return _no_files(where) if mail_files is None else await mail_files.place(filename, where=where)

    register_linkedin_tools(
        mcp=mcp,
        tool_annotations_type=ToolAnnotations,
        enforce=_enforce,
        with_files=_with_files,
        place=_place,
    )

    register_web_tools(
        mcp=mcp,
        tool_annotations_type=ToolAnnotations,
        config_factory=config_factory,
    )

    register_table_tools(
        mcp=mcp, tool_annotations_type=ToolAnnotations, tools=TABLE_TOOLS,
        enforce=_enforce, mail_account=_route_mail, with_files=_with_files, call=call_service,
    )

    return mcp
