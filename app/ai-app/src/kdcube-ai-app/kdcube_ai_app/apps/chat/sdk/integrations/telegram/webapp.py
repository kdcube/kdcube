from __future__ import annotations

import inspect
import logging
from typing import Any, Dict, Optional

from kdcube_ai_app.apps.chat.sdk.integrations.telegram.bundle_registry import (
    configured_bundle_id,
    register_config,
    resolve_config,
)
from kdcube_ai_app.apps.chat.sdk.integrations.integration_config import select_integration
from kdcube_ai_app.apps.chat.sdk.integrations.telegram.user_storage import CONVERSATION_DELETE_INCOMPLETE
from kdcube_ai_app.apps.chat.sdk.runtime.comm_ctx import get_current_bundle_id, get_current_request_context

BUNDLE_ID = ""

logger = logging.getLogger("kdcube.telegram.webapp")

memory_widgets: Any = None
settings_widgets: Any = None
automation_widgets: Any = None
telegram_user_admin: Any = None
_CONFIGS: Dict[str, Dict[str, Any]] = {}


def configure_telegram_webapp(
    *,
    settings_widgets_module: Any,
    automation_widgets_module: Any,
    telegram_user_admin_module: Any,
    memory_widgets_module: Any = None,
    bundle_id: str = "",
) -> None:
    """Bind bundle-owned widget modules used to build the common webapp payload.

    ``memory_widgets_module`` is optional: a bundle that owns no memory summary
    (memory lives in a separate app the Mini App iframes) omits it, and the
    payload simply carries no ``memory`` key. Bundles that still provide it keep
    their host-side memory summary.
    """
    global BUNDLE_ID, memory_widgets, settings_widgets, automation_widgets, telegram_user_admin
    BUNDLE_ID = str(bundle_id or "").strip()
    memory_widgets = memory_widgets_module
    settings_widgets = settings_widgets_module
    automation_widgets = automation_widgets_module
    telegram_user_admin = telegram_user_admin_module
    register_config(
        _CONFIGS,
        bundle_id=BUNDLE_ID,
        config={
            "memory_widgets": memory_widgets_module,
            "settings_widgets": settings_widgets_module,
            "automation_widgets": automation_widgets_module,
            "telegram_user_admin": telegram_user_admin_module,
        },
    )


def _config(entrypoint: Any = None) -> Dict[str, Any]:
    cfg = resolve_config(_CONFIGS, entrypoint=entrypoint, label="telegram webapp integration")
    if not cfg.get("settings_widgets") or not cfg.get("automation_widgets") or not cfg.get("telegram_user_admin"):
        raise RuntimeError("telegram webapp integration is not configured")
    return cfg


def _bundle_id(entrypoint: Any = None) -> str:
    current = str(get_current_bundle_id() or "").strip()
    if current:
        return current
    current_ctx = get_current_request_context()
    current_ctx_id = str(getattr(getattr(current_ctx, "routing", None), "bundle_id", None) or "").strip()
    if current_ctx_id:
        return current_ctx_id
    entrypoint_ctx_id = str(
        getattr(getattr(getattr(entrypoint, "comm_context", None), "routing", None), "bundle_id", None) or ""
    ).strip()
    if entrypoint_ctx_id:
        return entrypoint_ctx_id
    spec = getattr(getattr(entrypoint, "config", None), "ai_bundle_spec", None)
    spec_id = str(getattr(spec, "id", None) or "").strip()
    if spec_id:
        return spec_id
    return configured_bundle_id(_config(entrypoint)) or BUNDLE_ID


def _connection_hub_bundle_id(entrypoint: Any = None) -> str:
    bundle_prop = getattr(entrypoint, "bundle_prop", None)
    if callable(bundle_prop):
        try:
            value = bundle_prop("connections.connection_hub.bundle_id", "connection-hub@1-0")
            text = str(value or "").strip()
            if text:
                return text
        except Exception:
            pass
    return "connection-hub@1-0"


def user_has_role(entrypoint: Any, role: str) -> bool:
    wanted = str(role or "").strip()
    if not wanted:
        return False
    user = getattr(getattr(entrypoint, "comm_context", None), "user", None)
    roles = getattr(user, "roles", None) or []
    return wanted in {str(item or "").strip() for item in roles}


def _active_tab(widget_path: str = "") -> str:
    first = str(widget_path or "").strip("/").split("/", 1)[0].strip().lower()
    aliases = {
        "": "automations",
        "automation": "automations",
        "automations": "automations",
        "memory": "memory",
        "memories": "memory",
        "settings": "settings",
        "chat": "conversations",
        "chats": "conversations",
        "conversation": "conversations",
        "conversations": "conversations",
        "admin": "telegram_admin",
        "telegram": "telegram_admin",
        "telegram-admin": "telegram_admin",
        "telegram_admin": "telegram_admin",
    }
    return aliases.get(first, "automations")


def _effective_user_id(entrypoint: Any, user_id: Optional[str] = None) -> str:
    explicit = str(user_id or "").strip()
    if explicit:
        return explicit
    comm = getattr(entrypoint, "comm", None)
    return str(getattr(comm, "user_id", "") or "").strip()


def _mapping_required(user_id: str = "") -> Dict[str, Any]:
    return {
        "ok": False,
        "telegram_user_id": "",
        "kdcube_user_id": user_id,
        "active_conversation_id": "",
        "conversations": [],
        "count": 0,
        "auth_surface": "kdcube_widget",
        "error": {
            "code": "telegram_mapping_required",
            "message": "No Telegram user is linked to this KDCube user yet. Add the mapping in Telegram Admin first.",
        },
    }


def _linked_telegram_user(entrypoint: Any, *, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    cfg = _config(entrypoint)
    admin = cfg["telegram_user_admin"]
    target = _effective_user_id(entrypoint, user_id)
    if not target:
        return None
    for item in admin.storage(entrypoint).list_users():
        if str(item.get("kdcube_user_id") or "").strip() == target:
            return item
    return None


def _identity_family_payload(result: Any) -> Dict[str, Any]:
    """Unwrap the identity_family_resolve response from operation wrappers."""
    candidates = [result]
    if isinstance(result, dict):
        candidates.extend([result.get("identity_family_resolve"), result.get("result")])
    for candidate in candidates:
        if isinstance(candidate, dict) and isinstance(candidate.get("identities"), list):
            return candidate
    return {}


async def _identity_family_telegram_user(entrypoint: Any, *, user_id: str) -> Optional[Dict[str, Any]]:
    """Connection Hub identity-edge fallback for the Telegram mapping.

    A Telegram account linked through the hub (mini-app link code / identity
    edge) IS an existing connection: when the telegram-admin mapping store has
    no row, resolve the user's identity family and use a linked Telegram
    identity's subject as the telegram_user_id. The admin store stays the
    first authority; failures fall back to "no mapping" exactly as before.
    """
    target = str(user_id or "").strip()
    if not target:
        return None
    try:
        from kdcube_ai_app.apps.chat.sdk.infra.bundle_operations import call_bundle_operation

        tenant, project = _tenant_project(entrypoint)
        result = await call_bundle_operation(
            bundle_id=_connection_hub_bundle_id(entrypoint),
            operation="identity_family_resolve",
            data={"input_user_id": target, "platform_user_id": target},
            tenant=tenant,
            project=project,
            route="operations",
        )
    except Exception as exc:
        logger.info("[telegram.webapp] identity-family fallback unavailable user=%s: %s", target, exc)
        return None
    payload_data = _identity_family_payload(result)
    for identity in payload_data.get("identities") or []:
        if not isinstance(identity, dict):
            continue
        if str(identity.get("provider") or "").strip().lower() != "telegram":
            continue
        subject = str(identity.get("provider_subject") or "").strip()
        if not subject:
            continue
        logger.info(
            "[telegram.webapp] telegram mapping resolved from connection-hub identity edge user=%s subject=%s",
            target, subject,
        )
        return {
            "telegram_user_id": subject,
            "telegram_chat_id": "",
            "telegram_username": str(identity.get("label") or ""),
            "kdcube_user_id": target,
            "source": "connection_hub_identity_edge",
        }
    return None


async def _resolve_linked_telegram_user(entrypoint: Any, *, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Admin-mapping row first; hub identity edge as the fallback."""
    effective = _effective_user_id(entrypoint, user_id)
    user = _linked_telegram_user(entrypoint, user_id=effective)
    if user:
        return user
    return await _identity_family_telegram_user(entrypoint, user_id=effective)


async def _conversation_result_for_user(entrypoint: Any, *, user_id: Optional[str] = None) -> Dict[str, Any]:
    cfg = _config(entrypoint)
    admin = cfg["telegram_user_admin"]
    effective_user_id = _effective_user_id(entrypoint, user_id)
    user = await _resolve_linked_telegram_user(entrypoint, user_id=effective_user_id)
    if not user:
        return _mapping_required(effective_user_id)
    listing = admin.storage(entrypoint).list_conversations(
        telegram_user_id=str(user.get("telegram_user_id") or ""),
        telegram_chat_id=str(user.get("telegram_chat_id") or ""),
        telegram_username=str(user.get("telegram_username") or ""),
        create_if_missing=False,
    )
    return {
        "ok": True,
        "telegram_user_id": str(user.get("telegram_user_id") or ""),
        "kdcube_user_id": effective_user_id,
        "active_conversation_id": listing.get("active_conversation_id") or "",
        "conversations": listing.get("conversations") or [],
        "count": len(listing.get("conversations") or []),
        "auth_surface": "kdcube_widget",
    }


def _payload_conversations(result: Dict[str, Any]) -> Dict[str, Any]:
    payload = {
        "active_conversation_id": result.get("active_conversation_id") or "",
        "items": result.get("conversations") or [],
        "count": int(result.get("count") or 0),
        "telegram_user_id": result.get("telegram_user_id") or "",
        "kdcube_user_id": result.get("kdcube_user_id") or "",
    }
    if result.get("ok") is False:
        payload["error"] = result.get("error") or {
            "code": "conversation_unavailable",
            "message": "Conversations are unavailable.",
        }
    return payload


def _tenant_project(entrypoint: Any) -> tuple[str, str]:
    actor = getattr(getattr(entrypoint, "comm_context", None), "actor", None)
    return (
        str(getattr(actor, "tenant_id", "") or ""),
        str(getattr(actor, "project_id", "") or ""),
    )


def _auth_selector_row(entrypoint: Any, *, integration_id: str = "") -> Dict[str, Any]:
    row = select_integration(entrypoint, provider="telegram", integration_id=integration_id)
    return row if isinstance(row, dict) else {}


def _auth_context_config(entrypoint: Any, *, integration_id: str = "") -> Dict[str, Any]:
    row = _auth_selector_row(entrypoint, integration_id=integration_id)
    definition = row.get("definition") if isinstance(row.get("definition"), dict) else {}
    selected_id = str(row.get("id") or "").strip()
    authority_id = str(row.get("authority_id") or definition.get("authority_id") or selected_id).strip()
    authenticator_id = str(
        row.get("authenticator_id") or definition.get("authenticator_id") or selected_id
    ).strip()
    return {
        "headers": {
            "X-KDCube-Auth-Provider": "telegram",
            "X-KDCube-Auth-Authority-ID": authority_id,
            "X-KDCube-Auth-Authenticator-ID": authenticator_id,
        }
    }


async def list_conversations(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    del fingerprint
    return await _conversation_result_for_user(entrypoint, user_id=user_id)


async def create_conversation(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
    title: str = "",
) -> Dict[str, Any]:
    cfg = _config(entrypoint)
    admin = cfg["telegram_user_admin"]
    del fingerprint
    effective_user_id = _effective_user_id(entrypoint, user_id)
    user = await _resolve_linked_telegram_user(entrypoint, user_id=effective_user_id)
    if not user:
        return _mapping_required(effective_user_id)
    result = admin.storage(entrypoint).create_conversation(
        telegram_user_id=str(user.get("telegram_user_id") or ""),
        telegram_chat_id=str(user.get("telegram_chat_id") or ""),
        telegram_username=str(user.get("telegram_username") or ""),
        title=title,
    )
    result["ok"] = True
    result["telegram_user_id"] = str(user.get("telegram_user_id") or "")
    result["kdcube_user_id"] = effective_user_id
    result["count"] = len(result.get("conversations") or [])
    result["auth_surface"] = "kdcube_widget"
    return result


async def switch_conversation(
    entrypoint: Any,
    *,
    conversation_id: str,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = _config(entrypoint)
    admin = cfg["telegram_user_admin"]
    del fingerprint
    effective_user_id = _effective_user_id(entrypoint, user_id)
    user = await _resolve_linked_telegram_user(entrypoint, user_id=effective_user_id)
    if not user:
        return _mapping_required(effective_user_id)
    result = admin.storage(entrypoint).switch_conversation(
        telegram_user_id=str(user.get("telegram_user_id") or ""),
        conversation_id=conversation_id,
    )
    result.setdefault("ok", True)
    result["telegram_user_id"] = str(user.get("telegram_user_id") or "")
    result["kdcube_user_id"] = effective_user_id
    result["count"] = len(result.get("conversations") or [])
    result["auth_surface"] = "kdcube_widget"
    return result


async def delete_conversation(
    entrypoint: Any,
    *,
    conversation_id: str,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
    delete_history: bool = True,
) -> Dict[str, Any]:
    cfg = _config(entrypoint)
    admin = cfg["telegram_user_admin"]
    del fingerprint
    effective_user_id = _effective_user_id(entrypoint, user_id)
    user = await _resolve_linked_telegram_user(entrypoint, user_id=effective_user_id)
    if not user:
        result = _mapping_required(effective_user_id)
        result.update({"deleted": False, "deleted_conversation_id": "", "deleted_blobs": {}})
        return result
    registry = admin.storage(entrypoint)
    telegram_user_id = str(user.get("telegram_user_id") or "")
    deleted_blobs: Dict[str, int] = {}
    registry_result: Optional[Dict[str, Any]] = None
    # The files go first: the entry in the list is what the person can delete again when some are left.
    if delete_history and registry.has_conversation(telegram_user_id=telegram_user_id, conversation_id=conversation_id):
        tenant, project = _tenant_project(entrypoint)
        store = admin._conversation_store(entrypoint)
        try:
            if not (tenant and project and store):
                raise RuntimeError("no store of conversations")
            deleted_blobs = await store.delete_conversation(
                tenant=tenant,
                project=project,
                user_type=str(user.get("role") or "anonymous"),
                user_or_fp=effective_user_id or f"telegram_{user.get('telegram_user_id')}",
                conversation_id=conversation_id,
            )
        except Exception as exc:
            logger.error("telegram conversation not deleted, its entry stays (%s)", type(exc).__name__)
            registry_result = {
                **registry.list_conversations(telegram_user_id=telegram_user_id),
                "ok": False,
                "deleted": False,
                "deleted_conversation_id": "",
                "error": dict(CONVERSATION_DELETE_INCOMPLETE),
            }
    if registry_result is None:
        registry_result = registry.delete_conversation(
            telegram_user_id=telegram_user_id,
            conversation_id=conversation_id,
        )
        registry_result.setdefault("ok", True)
    registry_result["telegram_user_id"] = str(user.get("telegram_user_id") or "")
    registry_result["kdcube_user_id"] = effective_user_id
    registry_result["count"] = len(registry_result.get("conversations") or [])
    registry_result["deleted_blobs"] = deleted_blobs
    registry_result["auth_surface"] = "kdcube_widget"
    return registry_result


async def payload(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
    mark_memory_seen: bool = False,
    widget_path: str = "",
    telegram_identity: Optional[Dict[str, Any]] = None,
    include_admin: bool = True,
    integration_id: str = "",
) -> Dict[str, Any]:
    cfg = _config(entrypoint)
    # Optional: a bundle whose Memory tab iframes a separate memory app supplies
    # no host-side memory summary, so memory_widgets is absent and the payload
    # omits the `memory` key. The Memory tab itself still renders (it loads the
    # memory app in an iframe); only the host-built summary is conditional.
    memory_module = cfg.get("memory_widgets")
    settings_module = cfg["settings_widgets"]
    automation_module = cfg["automation_widgets"]
    admin = cfg["telegram_user_admin"]
    tabs = [
        {"id": "conversations", "label": "Chats"},
        {"id": "automations", "label": "Automations"},
        {"id": "memory", "label": "Memory"},
        {"id": "settings", "label": "Settings"},
    ]
    if include_admin:
        tabs.append({"id": "telegram_admin", "label": "Telegram Admin"})
    active_tab = _active_tab(widget_path)
    if active_tab == "telegram_admin" and not include_admin:
        active_tab = "automations"

    data = {
        "ok": True,
        "bundle_id": _bundle_id(entrypoint),
        "connections": {
            "connection_hub": {
                "bundle_id": _connection_hub_bundle_id(entrypoint),
            },
        },
        "authContext": _auth_context_config(entrypoint, integration_id=integration_id),
        "active_tab": active_tab,
        "path": str(widget_path or "").strip("/"),
        "tabs": tabs,
        "permissions": {
            "show_admin_component": bool(include_admin),
        },
        "automations": await automation_module.payload(
            entrypoint,
            user_id=user_id,
            fingerprint=fingerprint,
        ),
    }
    if memory_module is not None:
        memory_payload = memory_module.payload(
            entrypoint,
            user_id=user_id,
            fingerprint=fingerprint,
            mark_seen=mark_memory_seen,
        )
        if inspect.isawaitable(memory_payload):
            memory_payload = await memory_payload
        data["memory"] = memory_payload
    settings_payload = settings_module.payload(
        entrypoint,
        user_id=user_id,
        fingerprint=fingerprint,
        telegram_identity=telegram_identity,
    )
    if inspect.isawaitable(settings_payload):
        settings_payload = await settings_payload
    data["settings"] = settings_payload
    if telegram_identity:
        listing = admin.storage(entrypoint).list_conversations(
            telegram_user_id=str(telegram_identity.get("telegram_user_id") or ""),
            telegram_chat_id=str(telegram_identity.get("telegram_chat_id") or ""),
            telegram_username=str(telegram_identity.get("telegram_username") or ""),
            create_if_missing=False,
        )
        data["conversations"] = {
            "active_conversation_id": listing.get("active_conversation_id") or "",
            "items": listing.get("conversations") or [],
            "count": len(listing.get("conversations") or []),
            "telegram_user_id": str(telegram_identity.get("telegram_user_id") or ""),
            "kdcube_user_id": str(telegram_identity.get("mapped_user_id") or user_id or ""),
        }
    else:
        data["conversations"] = _payload_conversations(
            await _conversation_result_for_user(entrypoint, user_id=user_id)
        )
    if include_admin:
        data["telegram_admin"] = {
            "roles": admin.payload(entrypoint).get("roles") or [],
            "data_operation": "telegram_user_admin_data",
            "upsert_operation": "telegram_user_admin_upsert",
            "delete_operation": "telegram_user_admin_delete",
        }
    return data


def render(
    entrypoint: Any,
    *,
    user_id: Optional[str] = None,
    fingerprint: Optional[str] = None,
    widget_path: str = "",
) -> str:
    del entrypoint, user_id, fingerprint, widget_path
    return (
        "<div style=\"font-family:system-ui,sans-serif;padding:16px\">"
        "Automation And Memo web app is served from the built widget source folder."
        "</div>"
    )
