"""ConnectionHubProvider — concrete `connections` provider for connection-hub.

Implements the public ``ConnectionsProviderBase`` hooks against the reusable
``integrations/connections`` mechanics. The STORAGE CHOICE lives here: tokens
are user-scoped via ``ConnectionStore`` (shared_tokens default), so any bundle
acting for the user can resolve them.

The provider is bound to the bundle entrypoint so it can resolve the per-request
user from the named-service context and reuse the bundle-owned policy hooks that
``configure_connections`` already registered (storage root, target user id).
"""

from __future__ import annotations

import inspect
import logging
import time
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from kdcube_ai_app.apps.chat.sdk.solutions.named_services_providers import (
    NamedServiceContext,
    SOURCE_BUNDLE_ID_METADATA,
    TRANSPORT_API,
    TRANSPORT_LOCAL,
    named_service_provider,
)
from connection_hub import (
    NAMESPACE,
    AmbiguousConnectionAccount,
    CatalogEntry,
    ClientApp,
    Connection,
    ConnectionToken,
    build_connection_operations,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.provider import (
    ConnectionsProviderBase,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connections import (
    ConnectionStore,
    catalog as registry_catalog,
    refresh_access_token,
    resolve as resolve_provider,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connections import apps as connections_apps
from kdcube_ai_app.apps.chat.sdk.integrations.connections import settings as connections_settings

# Importing the providers package registers the built-in connection providers
# (Slack, …) into the connections registry.
import kdcube_ai_app.apps.chat.sdk.integrations.connections.providers  # noqa: F401

BUNDLE_ID = "connection-hub@1-0"
LOGGER = logging.getLogger("kdcube.connection_hub.provider")

# Refresh a little BEFORE the real expiry so a token handed to a task is still
# valid by the time the task uses it (and to absorb clock skew).
_REFRESH_SKEW_SECONDS = 60


def _expires_at_epoch(value: Any) -> Optional[int]:
    """Coerce a stored `expires_at` (int epoch, numeric string, or ISO-8601) to an
    epoch int. Returns None when absent/unparseable (treated as non-expiring)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        pass
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _is_expired(tokens: dict[str, Any], *, skew: int = _REFRESH_SKEW_SECONDS) -> bool:
    expires_at = _expires_at_epoch(tokens.get("expires_at"))
    if expires_at is None:
        return False
    return expires_at <= int(time.time()) + int(skew)


def _epoch(payload: Mapping[str, Any]) -> int | None:
    """The conversation's deletion epoch the runtime names, or None when it names none."""
    value = payload.get("conversation_epoch")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@named_service_provider(
    provider_id="connections",
    bundle_id=BUNDLE_ID,
    namespace=NAMESPACE,
    operations=build_connection_operations((TRANSPORT_LOCAL, TRANSPORT_API)),
    label="Connections",
    description="Connection Hub realm: the user's connected external accounts and their access.",
    metadata={
        # Human layer for catalog consumers. An INTERNAL management realm:
        # it operates on the user's own connection records (the external
        # accounts themselves are what those records point at).
        "presentation": {
            "about": "See and manage which external accounts are connected for you.",
            "works_with": "Works with your connected accounts in this workspace.",
        },
    },
)


class ConnectionHubProvider(ConnectionsProviderBase):
    def __init__(
        self,
        *,
        entrypoint: Any,
        bundle_id: str = BUNDLE_ID,
        automation_access_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        super().__init__()
        self._entrypoint = entrypoint
        self._bundle_id = bundle_id
        # Builds an AutomationAccessService (delegated-grant store) for the
        # per-agent grant lookup. Injected by the bundle entrypoint, which owns
        # the delegated config sourcing; absent -> agent grants resolve to none.
        self._automation_access_factory = automation_access_factory

    async def _automation_access(self) -> Any | None:
        if self._automation_access_factory is None:
            return None
        service = self._automation_access_factory()
        if inspect.isawaitable(service):
            service = await service
        return service

    # ── storage choice: user-scoped ConnectionStore ─────────────────────────

    def _user_id(self, ctx: NamedServiceContext) -> Optional[str]:
        return ctx.user_id or (ctx.principal_id if ctx.principal_kind == "user" else None)

    def _store(self, ctx: NamedServiceContext) -> tuple[ConnectionStore, str]:
        # Reuse the bundle-owned resolvers bound via configure_connections.
        return connections_settings.store_for(self._entrypoint, user_id=self._user_id(ctx))

    # ── hooks ────────────────────────────────────────────────────────────────

    async def list_catalog(self, ctx: NamedServiceContext) -> list[CatalogEntry]:
        store, _ = self._store(ctx)
        entries: list[CatalogEntry] = []
        for prov in registry_catalog():
            client_apps = connections_apps.list_client_apps(self._entrypoint, prov.provider)
            enabled_apps = [a for a in client_apps if a.enabled]
            accounts = await store.list_accounts_async(provider=prov.provider)
            connections = tuple(Connection.from_dict(acc) for acc in accounts)
            apps = tuple(
                ClientApp(
                    app_id=a.app_id, provider=a.provider, label=a.label,
                    enabled=a.enabled, scopes=tuple(a.scopes),  # the per-app scope ceiling
                )
                for a in client_apps
            )
            entries.append(
                CatalogEntry(
                    provider=prov.provider,
                    label=prov.label,
                    enabled=bool(enabled_apps),
                    configured=bool(enabled_apps),  # any enabled client app
                    connected=any(c.has_token for c in connections),
                    apps=apps,
                    accounts=connections,
                )
            )
        return entries

    async def status(self, ctx: NamedServiceContext, *, provider: str) -> dict[str, Any]:
        return await connections_settings.status(
            self._entrypoint, provider=provider, user_id=self._user_id(ctx)
        )

    async def get_token(
        self,
        ctx: NamedServiceContext,
        *,
        provider: str,
        account_id: str | None = None,
    ) -> ConnectionToken | None:
        store, _ = self._store(ctx)
        resolved_account_id = (account_id or "").strip()
        accounts = await store.list_accounts_async(provider=provider)
        if resolved_account_id:
            account_row = next(
                (a for a in accounts if str(a.get("account_id") or "") == resolved_account_id),
                None,
            )
        else:
            # A user may have several connected accounts (e.g. multiple Slack
            # workspaces). Only auto-pick when there is exactly one; otherwise the
            # caller must choose — never silently return an arbitrary account.
            connected = [a for a in accounts if a.get("has_token")]
            if not connected:
                return None
            if len(connected) > 1:
                raise AmbiguousConnectionAccount(
                    provider, [str(a.get("account_id") or "") for a in connected]
                )
            account_row = connected[0]
            resolved_account_id = str(account_row.get("account_id") or "").strip()
        if not resolved_account_id:
            return None
        tokens = await store.get_tokens_async(resolved_account_id)
        if not tokens or not str(tokens.get("access_token") or "").strip():
            return None
        # Google (and any expiring provider): if the stored access token is at/near
        # expiry and we hold a refresh_token, refresh it now and persist — so a token
        # delivered to a SCHEDULED/later task is valid, not just right after connect.
        if _is_expired(tokens) and str(tokens.get("refresh_token") or "").strip():
            refreshed = await self._refresh_tokens(
                provider=provider,
                account_id=resolved_account_id,
                account_row=account_row or {},
                tokens=tokens,
                store=store,
            )
            if refreshed:
                tokens = refreshed
        return ConnectionToken.from_dict(tokens)

    async def agent_grant_token(
        self,
        ctx: NamedServiceContext,
        *,
        client_id: str,
        resource: str,
    ) -> ConnectionToken | None:
        """The consented bearer of a hosted agent's per-agent delegated grant,
        read from the delegated-grant (automation access) store for THIS user.
        ``None`` when there is no factory, no user, or consent is pending."""
        if self._automation_access_factory is None:
            return None
        user_id = self._user_id(ctx)
        if not user_id:
            return None
        service = await self._automation_access()
        if service is None:
            return None
        result = await service.agent_access_token(
            grantor_subject=user_id, client_id=client_id, resources=[resource],
        )
        if not result:
            return None
        access_token = str(result.get("access_token") or "").strip()
        if not access_token:
            return None
        grants = result.get("resource_grants") or {}
        scope = grants.get(resource) or next(iter(grants.values()), [])
        return ConnectionToken(access_token=access_token, scope=tuple(scope or ()))

    async def resident_agent_grant_for_access_id(
        self,
        ctx: NamedServiceContext,
        *,
        client_id: str,
        access_id: str,
    ) -> Mapping[str, Any] | None:
        """Resolve one live resident Card for the request-bound grantor."""

        if self._automation_access_factory is None:
            return None
        user_id = self._user_id(ctx)
        if not user_id:
            return None
        service = await self._automation_access()
        if service is None:
            return None
        result = await service.resident_agent_access_token_for_access_id(
            grantor_subject=user_id,
            client_id=client_id,
            access_id=access_id,
        )
        return dict(result) if result else None

    async def agent_grant_state(
        self,
        ctx: NamedServiceContext,
        *,
        client_id: str,
        namespace: str,
        operation: str,
        access_id: str = "",
        delegate_identity: str = "",
        conversation_id: str = "",
        turn_id: str = "",
    ) -> dict[str, Any]:
        """Resolve one named-service invocation against current card/catalog state.

        A call in a conversation passes its ``conversation_id`` and
        ``turn_id`` through; the Hub verifies them in KDCube's conversation
        registry and narrows the Card to that conversation.

        The namespace maps to its configured named-services resource. An exact
        ``access_id`` selects bearer authority; otherwise ``client_id`` selects
        hosted-agent authority. The result reports governed/granted state and
        required claims (see
        ``AutomationAccessService.agent_namespace_grant_state``)."""
        if self._automation_access_factory is None:
            return {"governed": False}
        user_id = self._user_id(ctx)
        if not user_id:
            return {"governed": False}
        service = await self._automation_access()
        if service is None:
            return {"governed": False}
        from connection_hub.delegated_credentials.catalog.resolver import (
            CatalogUnavailable,
        )

        try:
            return await service.agent_namespace_grant_state(
                grantor_subject=user_id,
                client_id=client_id,
                namespace=namespace,
                operation=operation,
                access_id=access_id,
                delegate_identity=delegate_identity,
                conversation_id=conversation_id,
                turn_id=turn_id,
            )
        except CatalogUnavailable as exc:
            # Unknown current authority is unavailability, and the caller must
            # be able to tell it from "nothing to gate".
            return {"unavailable": exc.reason or "catalog_unavailable"}

    async def conversation_slice_call(
        self,
        ctx: NamedServiceContext,
        *,
        kind: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """A conversation-slice request of the calling application, for its signed-in user.

        The application named in the request must be the platform-bound
        calling app; the user is the host's binding, never an application
        holder. The runtime supplies no selection of authority except the
        picker's own conversation choice.
        """
        source_bundle_id = str(dict(ctx.metadata or {}).get(SOURCE_BUNDLE_ID_METADATA) or "").strip()
        application = str(payload.get("application") or "").strip()
        if not source_bundle_id or source_bundle_id != application:
            return {"ok": False, "error": "agent_capability_source_mismatch", "status": 403}
        user_id = self._user_id(ctx)
        if not user_id or user_id.startswith("application-authority:"):
            return {"ok": False, "error": "delegated_access_requires_authenticated_user", "status": 401}
        service = await self._automation_access() if self._automation_access_factory is not None else None
        if service is None:
            return {"ok": False, "error": "agent_capability_service_unavailable", "status": 503}
        user = {"user_id": user_id}
        if kind == "turn":
            return await service.begin_agent_turn(
                user, application=application, agent_id=str(payload["agent_id"]),
                conversation_id=str(payload["conversation_id"]), turn_id=str(payload["turn_id"]),
                turn_token=str(payload.get("turn_token") or ""),
                mode=str(payload.get("mode") or "renew"),
                conversation_epoch=_epoch(payload))
        if kind == "conversation":
            selection = payload.get("selection")
            capabilities = payload.get("selected_capabilities")
            if not isinstance(selection, Mapping) and not isinstance(capabilities, Mapping):
                return {"ok": False, "error": "connections_agent_capability_args_required", "status": 400}
            expected = payload.get("expected_slice_revision")
            return await service.update_conversation_selection(
                user, application=application, agent_id=str(payload["agent_id"]),
                conversation_id=str(payload["conversation_id"]),
                selection=dict(selection) if isinstance(selection, Mapping) else None,
                # KDCube's capability selection; the Hub converts it within the shared Control.
                selected_capabilities=dict(capabilities) if isinstance(capabilities, Mapping) else None,
                expected_slice_revision=int(expected) if expected is not None else None,
                conversation_epoch=_epoch(payload))
        return {"ok": False, "error": "conversation_slice_kind_invalid", "status": 400}

    async def publish_agent_capabilities(
        self,
        ctx: NamedServiceContext,
        *,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """The calling application's deployment publishes one agent's shared Control.

        The platform binds the calling app (``source_bundle_id``); it must be
        the descriptor's own application. No user is involved: the Control is
        the application's, for every user of the agent.
        """
        application = str(payload.get("application") or "").strip()
        source_bundle_id = str(
            dict(ctx.metadata or {}).get(SOURCE_BUNDLE_ID_METADATA) or ""
        ).strip()
        if not source_bundle_id or source_bundle_id != application:
            return {
                "ok": False,
                "error": "agent_capability_source_mismatch",
                "message": "The descriptor application must match the platform-bound source bundle.",
                "status": 403,
            }
        if self._automation_access_factory is None:
            return {"ok": False, "error": "agent_capability_service_unavailable", "status": 503}
        service = await self._automation_access()
        if service is None:
            return {"ok": False, "error": "agent_capability_service_unavailable", "status": 503}
        accepted_keys = (
            "application", "agent_id", "descriptor_revision", "descriptor_payload", "capability_authority",
            "capability_metadata", "capability_catalog", "selected_capabilities", "conversation_target_resources",
            "resource_grants", "resource_operations", "named_service_operations", "properties", "issuer_label",
            "manage_url",
        )
        descriptor = {key: payload[key] for key in accepted_keys if key in payload}
        result = await service.publish_agent_descriptor_control({"bundle_id": source_bundle_id}, **descriptor)
        return dict(result or {})

    async def sync_agent_capabilities(
        self,
        ctx: NamedServiceContext,
        *,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        application = str(payload.get("application") or "").strip()
        source_bundle_id = str(
            dict(ctx.metadata or {}).get(SOURCE_BUNDLE_ID_METADATA) or ""
        ).strip()
        if not source_bundle_id or source_bundle_id != application:
            return {
                "ok": False,
                "error": "agent_capability_source_mismatch",
                "message": (
                    "The descriptor application must match the platform-bound "
                    "source bundle."
                ),
                "status": 403,
            }
        user_id = self._user_id(ctx)
        if not user_id or user_id.startswith("application-authority:"):
            # An application's synthetic holder is never a person.
            return {
                "ok": False,
                "error": "delegated_access_requires_authenticated_user",
                "status": 401,
            }
        if self._automation_access_factory is None:
            return {
                "ok": False,
                "error": "agent_capability_service_unavailable",
                "status": 503,
            }
        service = await self._automation_access()
        if service is None:
            return {
                "ok": False,
                "error": "agent_capability_service_unavailable",
                "status": 503,
            }
        accepted_keys = (
            "application",
            "agent_id",
            "descriptor_revision",
            "descriptor_payload",
            "capability_authority",
            "capability_metadata",
            "capability_catalog",
            "selected_capabilities",
            "replace_selection",
            "conversation_target_resources",
            "resource_grants",
            "resource_operations",
            "named_service_operations",
            "selected_resource_grants",
            "selected_resource_operations",
            "selected_named_service_operations",
            "properties",
            "issuer_label",
            "manage_url",
        )
        sync_payload = {
            key: payload[key]
            for key in accepted_keys
            if key in payload
        }
        user = {
            "user_id": user_id,
            "user_type": ctx.user_type,
            "roles": list(ctx.roles or ()),
            "permissions": list(ctx.permissions or ()),
        }
        result = await service.sync_agent_capability_control(
            user,
            **sync_payload,
        )
        return dict(result or {})

    async def _refresh_tokens(
        self,
        *,
        provider: str,
        account_id: str,
        account_row: dict[str, Any],
        tokens: dict[str, Any],
        store: ConnectionStore,
    ) -> dict[str, Any] | None:
        """Refresh an expired access token best-effort.

        Resolves the account's client app (by its recorded `app_id`) to get the
        client_id/secret, calls the provider's refresh endpoint, MERGES the result
        over the old token (preserving the old refresh_token when the provider — e.g.
        Google — omits a new one), persists it, and returns the merged token. On any
        failure (no client secret, network error, …) returns None so the caller falls
        back to the existing token best-effort."""
        try:
            prov = resolve_provider(provider)
        except Exception:
            return None
        refresh_token = str(tokens.get("refresh_token") or "").strip()
        if not refresh_token:
            return None
        app_id = str(account_row.get("app_id") or "").strip() or None
        try:
            client_app = connections_apps.resolve_client_app(self._entrypoint, provider, app_id)
            client_secret = await connections_apps.client_app_secret(
                self._bundle_id, provider, client_app.app_id
            )
        except Exception as exc:
            LOGGER.warning("[connection-hub] cannot resolve client app to refresh %s/%s: %s", provider, account_id, exc)
            return None
        if not client_app.client_id or not client_secret:
            LOGGER.warning("[connection-hub] missing client_id/secret to refresh %s/%s", provider, account_id)
            return None
        try:
            new_token = await refresh_access_token(
                prov,
                refresh_token=refresh_token,
                client_id=client_app.client_id,
                client_secret=client_secret,
            )
        except Exception as exc:
            LOGGER.warning("[connection-hub] token refresh failed for %s/%s: %s", provider, account_id, exc)
            return None
        merged = dict(tokens)
        merged.update(new_token)
        # Google omits a new refresh_token on refresh — keep the old one.
        if not str(merged.get("refresh_token") or "").strip() and refresh_token:
            merged["refresh_token"] = refresh_token
        try:
            await store.set_tokens_async(account_id, merged)
        except Exception as exc:
            LOGGER.warning("[connection-hub] failed to persist refreshed token for %s/%s: %s", provider, account_id, exc)
        return merged

    async def disconnect(
        self,
        ctx: NamedServiceContext,
        *,
        provider: str,
        account_id: str,
    ) -> dict[str, Any]:
        return await connections_settings.disconnect(
            self._entrypoint, provider=provider, account_id=account_id, user_id=self._user_id(ctx)
        )

    async def start_oauth(
        self,
        ctx: NamedServiceContext,
        *,
        provider: str,
        app_id: str | None = None,
        scopes: list[str] | None = None,
        return_hint: str = "",
    ) -> dict[str, Any]:
        # `resolve_provider` raises for an unknown provider — surface a clean error.
        resolve_provider(provider)
        return await connections_settings.start_oauth(
            self._entrypoint,
            provider=provider,
            app_id=app_id,
            scopes=scopes,
            return_hint=return_hint,
            user_id=self._user_id(ctx),
            source="connection_hub_widget",
        )


__all__ = ["ConnectionHubProvider", "BUNDLE_ID"]
