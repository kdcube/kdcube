# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Upstream OAuth for owner-configured remote MCP connectors."""

from __future__ import annotations

import base64
import json
import logging
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping
from urllib.parse import quote_plus, urlencode, urlsplit, urlunsplit

from connection_hub.one_time_state import state_digest
from connection_hub.remote_mcp import (
    AUTH_OAUTH,
    BundleStorageRemoteMCPOAuthStateStore,
    OAUTH_CLIENT_SOURCE_CIMD,
    OAUTH_CLIENT_SOURCE_DCR,
    OAUTH_CLIENT_SOURCE_PROVISIONED,
    RemoteMCPConnectorConflict,
    RemoteMCPConnectorService,
    RemoteMCPEndpointPolicy,
    RemoteMCPOAuthCredential,
    RemoteMCPProvisionedOAuthClient,
    RemoteMCPRecordError,
    RemoteMCPSecretStore,
)
from connection_hub.remote_mcp.address import host_of
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.host import (
    GuardedRemoteMCPNetworkBackend,
    KDCubeRemoteMCPSecretStore,
    RemoteMCPDiscoveryRefused,
    limited_transport,
)
from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.remote_mcp.sign_in_addresses import (
    SignInAddressError,
    SignInAddresses,
    host_shown,
    is_one_bare_host,
    is_our_own,
    own_hosts_of,
)

DEFAULT_OAUTH_STATE_TTL_SECONDS = 900
DEFAULT_OAUTH_CLIENT_NAME = "KDCube Connection Hub"
OAUTH_CLIENT_MODE_AUTOMATIC = "automatic"
OAUTH_CLIENT_MODE_PROVISIONED = "provisioned"
MAX_OAUTH_RESPONSE_BYTES = 1024 * 1024
_LOGGER = logging.getLogger(__name__)


class RemoteMCPOAuthFlowError(ValueError):
    """A refused step: a stable reason and, where a person can act, a sentence."""

    def __init__(
        self,
        reason: str,
        *,
        message: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message
        self.details = dict(details or {})


@dataclass(frozen=True)
class RemoteMCPOAuthDiscovery:
    authorization_server: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    revocation_endpoint: str
    resource: str
    scope: str
    authorization_response_iss_parameter_supported: bool
    agreed_sign_in_origins: tuple[str, ...] = ()
    # The sign-in server's name exactly as its own description writes it.
    issuer: str = ""


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _append_query(url: str, params: Mapping[str, str]) -> str:
    parts = urlsplit(url)
    existing = parts.query
    added = urlencode({key: value for key, value in params.items() if value})
    query = f"{existing}&{added}" if existing and added else existing or added
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _validated_callback_url(value: Any) -> str:
    raw = _clean(value)
    if not raw or len(raw) > 2048:
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid") from exc
    if parsed.scheme.lower() not in {"https", "http"}:
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid")
    if parsed.fragment:
        raise RemoteMCPOAuthFlowError("oauth_callback_url_invalid")
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, "")
    )


def _oauth_config(connections: Mapping[str, Any] | None) -> dict[str, Any]:
    root = _mapping(connections)
    remote = _mapping(root.get("remote_mcp"))
    return _mapping(remote.get("oauth"))


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _provisioned_client(
    value: Mapping[str, Any] | None,
) -> RemoteMCPProvisionedOAuthClient | None:
    if not value:
        return None
    try:
        return RemoteMCPProvisionedOAuthClient.from_mapping(value)
    except RemoteMCPRecordError as exc:
        raise RemoteMCPOAuthFlowError(exc.reason) from exc


def _host(url: Any) -> str:
    """The host, with its port when that isn't the usual one, as a person reads it."""
    parts = urlsplit(_clean(url))
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    usual = {"https": 443, "http": 80}.get(parts.scheme.lower())
    return f"{host}:{parts.port}" if parts.port and parts.port != usual else host


def _sign_in_addresses(
    *,
    endpoint: Any,
    authorization_server: Any,
    authorization_endpoint: Any,
    token_endpoint: Any,
    registration_endpoint: Any,
    revocation_endpoint: Any,
) -> SignInAddresses:
    try:
        return SignInAddresses.of(
            service=endpoint,
            sign_in_page=authorization_endpoint,
            others=(
                authorization_server,
                token_endpoint,
                registration_endpoint,
                revocation_endpoint,
            ),
        )
    except SignInAddressError as exc:
        raise RemoteMCPOAuthFlowError(str(exc)) from exc


def _require_agreed_sign_in(
    addresses: SignInAddresses,
    *,
    agreed: Any,
    own_hosts: frozenset[str],
    agreed_before: tuple[str, ...] = (),
    secret_hosts: list[str] | None = None,
    describe_only: bool = False,
) -> None:
    """A sign-in stands at the server's own origin, or its person agreed to where.

    The MCP server names the addresses itself. If one belongs to somebody else,
    a person would agree at one service and another would get the access. So
    they are shown every origin, and agree to exactly these. ``agreed`` is only
    ever compared: no address is taken from it. ``agreed_before`` is kept with
    this very connection; when it no longer fits, the person is asked anew.
    ``secret_hosts`` are told with it when a secret was typed in: where it goes
    is a question of its own, and a page can ask both at once.
    """
    service = host_shown(addresses.gets_access)
    ours = (
        []
        if is_our_own(addresses.gets_access, own_hosts)
        else [one for one in addresses.elsewhere if is_our_own(one, own_hosts)]
    )
    if ours:
        raise RemoteMCPOAuthFlowError(
            "oauth_sign_in_at_our_own_address",
            message=(
                f"{service} sends people to {host_shown(ours[0])} to sign in. "
                "That is an address of this platform, so it can't be connected."
            ),
            details={"server_host": service, "sign_in_host": host_shown(ours[0])},
        )
    if addresses.elsewhere and not own_hosts:
        # Which names are ours isn't known, so nobody can agree to any.
        raise RemoteMCPOAuthFlowError(
            "oauth_sign_in_at_another_host",
            message=(
                f"{service} sends people to {host_shown(addresses.elsewhere[0])} "
                "to sign in. A service whose sign-in is at another address "
                "can't be connected here."
            ),
            details={
                "server_host": service,
                "sign_in_host": host_shown(addresses.elsewhere[0]),
            },
        )
    if describe_only:
        return
    if agreed is not None:
        fits = addresses.is_agreed_in(agreed)
    else:
        fits = not addresses.elsewhere or set(agreed_before) == set(addresses.origins)
    if not fits:
        # Whoever can be asked is shown the whole set, and sends it back to agree.
        raise RemoteMCPOAuthFlowError(
            "oauth_sign_in_at_another_host",
            message=addresses.sentence(),
            details={
                "server_host": service,
                "sign_in_host": host_shown(addresses.sign_in_at),
                **addresses.shown(),
                **({"secret_hosts": secret_hosts} if secret_hosts else {}),
            },
        )


def _names_a_sign_in_for(prm: Any, *, requested: str, allowed: Any) -> bool:
    """A published description that names a sign-in, and means this server.

    One host can describe several servers. A description of another one is no
    reason to ask for a sign-in at a server that answers without it.
    """
    return bool(
        prm.authorization_servers
        and prm.resource
        and allowed(
            requested_resource=requested, configured_resource=str(prm.resource)
        )
    )


def _limited_transport(inner: Any) -> Any:
    """A sign-in's answers are small: read up to the sign-in's own limit."""
    return limited_transport(
        inner,
        limit=MAX_OAUTH_RESPONSE_BYTES,
        refuse=lambda reason: RemoteMCPOAuthFlowError(f"oauth_{reason}"),
    )


def _secret_hosts(token_endpoint: Any, revocation_endpoint: Any) -> list[str]:
    """Every host a client secret is sent to: for tokens, and to end them."""
    hosts = [_host(token_endpoint)]
    if revocation_endpoint:
        hosts.append(_host(revocation_endpoint))
    return list(dict.fromkeys(hosts))


def _require_confirmed_secret_hosts(
    oauth_client: Mapping[str, Any] | None, discovery: RemoteMCPOAuthDiscovery
) -> None:
    """A typed-in secret goes only to hosts its owner was shown and agreed to.

    The MCP server names its own authorization server, so what it names is not
    yet a reason to send that server a secret made for another one.
    """
    hosts = _secret_hosts(discovery.token_endpoint, discovery.revocation_endpoint)
    given = (oauth_client or {}).get("confirmed_secret_hosts")
    confirmed = (
        {_clean(item).lower() for item in given}
        if isinstance(given, (list, tuple))
        else set()
    )
    if set(hosts) <= confirmed:
        return
    raise RemoteMCPOAuthFlowError(
        "oauth_client_secret_host_unconfirmed",
        message=(
            f"The client secret would be sent to {' and '.join(hosts)}. "
            "Go on only if you created the client there."
        ),
        details={"secret_hosts": hosts},
    )


def _require_same_secret_destination(
    stored: RemoteMCPOAuthCredential, discovery: RemoteMCPOAuthDiscovery
) -> None:
    """A stored secret is used again only at the server it was given to."""
    if not stored.authorization_server or not stored.token_endpoint:
        raise RemoteMCPOAuthFlowError(
            "oauth_client_secret_reentry_required",
            message=(
                "Which server the stored client secret belongs to isn't known. "
                "It was not sent. Enter the client again."
            ),
        )
    for before, now, same in (
        (
            stored.authorization_server,
            discovery.authorization_server,
            stored.authorization_server.rstrip("/")
            == discovery.authorization_server.rstrip("/"),
        ),
        (
            stored.token_endpoint,
            discovery.token_endpoint,
            stored.token_endpoint == discovery.token_endpoint,
        ),
        (
            stored.revocation_endpoint or stored.token_endpoint,
            discovery.revocation_endpoint,
            # A kept address counts whole: services share a host and tell their
            # tenant deployments apart by the path. None kept: the token address's host.
            not discovery.revocation_endpoint
            or (
                stored.revocation_endpoint == discovery.revocation_endpoint
                if stored.revocation_endpoint
                else _host(discovery.revocation_endpoint)
                == _host(stored.token_endpoint)
            ),
        ),
    ):
        if not same:
            raise RemoteMCPOAuthFlowError(
                "oauth_client_secret_destination_changed",
                message=(
                    f"The sign-in server has changed: before {before}, now {now}. "
                    "The stored client secret was not sent. Enter the client "
                    "again only if you trust the new one."
                ),
                details={"before": before, "now": now},
            )


class KDCubeRemoteMCPOAuthService:
    def __init__(
        self,
        *,
        connector_service: RemoteMCPConnectorService,
        state_store: BundleStorageRemoteMCPOAuthStateStore,
        endpoint_policy: RemoteMCPEndpointPolicy,
        connections: Mapping[str, Any] | None,
    ) -> None:
        config = _oauth_config(connections)
        self._connector_service = connector_service
        self._state_store = state_store
        self._endpoint_policy = endpoint_policy
        self._state_ttl_seconds = _positive_int(
            config.get("state_ttl_seconds"), DEFAULT_OAUTH_STATE_TTL_SECONDS
        )
        self._client_name = (
            _clean(config.get("client_name")) or DEFAULT_OAUTH_CLIENT_NAME
        )
        self._enabled = config.get("enabled") is not False
        self._own_hosts = own_hosts_of(connections)

    def _http_transport(self) -> Any:
        import httpx2

        transport = httpx2.AsyncHTTPTransport(trust_env=False, retries=0)
        pool = getattr(transport, "_pool", None)
        inner = getattr(pool, "_network_backend", None)
        if pool is None or inner is None:
            raise RemoteMCPOAuthFlowError("oauth_guarded_transport_unavailable")
        pool._network_backend = GuardedRemoteMCPNetworkBackend(
            inner=inner,
            endpoint_policy=self._endpoint_policy,
        )
        return transport

    def _http_client(self) -> Any:
        import httpx2

        return httpx2.AsyncClient(
            timeout=httpx2.Timeout(30.0, read=60.0),
            follow_redirects=False,
            transport=_limited_transport(self._http_transport()),
            headers={"Accept-Encoding": "identity"},
            trust_env=False,
        )

    async def describe(self, *, endpoint: str) -> dict[str, Any]:
        """Read the destinations a person will be asked to agree to."""
        if not self._enabled:
            raise RemoteMCPOAuthFlowError("remote_mcp_oauth_disabled")
        endpoint = await self._endpoint_policy.validate(endpoint)
        discovery, _, _ = await self._discover_and_register(
            endpoint=endpoint,
            callback_url="",
            client_metadata_url="",
            provisioned_client=None,
            describe_only=True,
        )
        addresses = _sign_in_addresses(
            endpoint=endpoint,
            authorization_server=discovery.authorization_server,
            authorization_endpoint=discovery.authorization_endpoint,
            token_endpoint=discovery.token_endpoint,
            registration_endpoint=discovery.registration_endpoint,
            revocation_endpoint=discovery.revocation_endpoint,
        )
        return {
            **addresses.shown(),
            "sign_in_host": host_shown(addresses.sign_in_at),
            "secret_hosts": _secret_hosts(discovery.token_endpoint, discovery.revocation_endpoint),
        }

    async def start(
        self,
        *,
        owner_subject: str,
        label: str,
        endpoint: str,
        callback_url: str,
        client_metadata_url: str = "",
        return_hint: str = "",
        connector_id: str = "",
        expected_revision: int = 0,
        oauth_client_mode: str = "",
        oauth_client: Mapping[str, Any] | None = None,
        agreed_sign_in: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``agreed_sign_in``: the origins the person was shown and agreed to,
        as the refusal named them. Only the signed-in person gives it."""
        if not self._enabled:
            raise RemoteMCPOAuthFlowError("remote_mcp_oauth_disabled")
        owner = _clean(owner_subject)
        connector_label = _clean(label)
        if not owner:
            raise RemoteMCPOAuthFlowError("oauth_owner_missing")
        existing_connector_id = _clean(connector_id)
        existing_revision = 0
        current_oauth: RemoteMCPOAuthCredential | None = None
        if existing_connector_id:
            current = await self._connector_service.get(
                owner_subject=owner,
                connector_id=existing_connector_id,
            )
            existing_revision = int(expected_revision or 0)
            if existing_revision != current.revision:
                raise RemoteMCPOAuthFlowError("connector_revision_moved")
            connector_label = current.label
            endpoint = current.endpoint
            try:
                existing_credential = await self._connector_service.resolve_credential(
                    owner_subject=owner,
                    connector_id=existing_connector_id,
                )
            except RemoteMCPConnectorConflict as exc:
                # The client it was made with is no longer lent. Another one,
                # given now, replaces it; without one the reason is told.
                if not oauth_client or not exc.reason.startswith("oauth_app_"):
                    raise
                existing_credential = None
            if existing_credential is not None:
                if existing_credential.mode != AUTH_OAUTH:
                    raise RemoteMCPOAuthFlowError(
                        "connector_oauth_credential_required"
                    )
                try:
                    current_oauth = RemoteMCPOAuthCredential.from_json(
                        existing_credential.value
                    )
                except RemoteMCPRecordError as exc:
                    raise RemoteMCPOAuthFlowError(exc.reason) from exc
        if not connector_label or len(connector_label) > 160:
            raise RemoteMCPOAuthFlowError("connector_label_invalid")
        client_mode = _clean(oauth_client_mode).lower()
        if client_mode not in {
            "",
            OAUTH_CLIENT_MODE_AUTOMATIC,
            OAUTH_CLIENT_MODE_PROVISIONED,
        }:
            raise RemoteMCPOAuthFlowError("oauth_client_mode_invalid")
        provisioned = _provisioned_client(oauth_client)
        if provisioned is not None and client_mode == OAUTH_CLIENT_MODE_AUTOMATIC:
            raise RemoteMCPOAuthFlowError("oauth_client_unexpected")
        if provisioned is not None:
            client_mode = OAUTH_CLIENT_MODE_PROVISIONED
        should_reuse = client_mode != OAUTH_CLIENT_MODE_AUTOMATIC
        reused_oauth: RemoteMCPOAuthCredential | None = None
        if (
            provisioned is None
            and should_reuse
            and current_oauth is not None
            and current_oauth.client_source == OAUTH_CLIENT_SOURCE_PROVISIONED
        ):
            reused_oauth = current_oauth
            provisioned = _provisioned_client(
                {
                    "client_id": current_oauth.client_id,
                    "client_secret": current_oauth.client_secret,
                    "token_endpoint_auth_method": (
                        current_oauth.token_endpoint_auth_method
                    ),
                }
            )
        if client_mode == OAUTH_CLIENT_MODE_PROVISIONED and provisioned is None:
            raise RemoteMCPOAuthFlowError("oauth_provisioned_client_required")
        canonical_endpoint = await self._endpoint_policy.validate(endpoint)
        canonical_callback = _validated_callback_url(callback_url)
        await self._state_store.purge_expired()

        discovery, client_info, client_source = await self._discover_and_register(
            agreed_sign_in=agreed_sign_in,
            agreed_before=(
                current_oauth.agreed_sign_in_origins if current_oauth else ()
            ),
            endpoint=canonical_endpoint,
            callback_url=canonical_callback,
            client_metadata_url=_clean(client_metadata_url),
            provisioned_client=provisioned,
            secret_typed_in=bool(
                provisioned and provisioned.client_secret and reused_oauth is None
            ),
            use_default_auth_method=not _clean(
                (oauth_client or {}).get("token_endpoint_auth_method")
            ),
        )
        # Before the browser is sent anywhere and before anything is stored.
        if provisioned is not None and provisioned.client_secret:
            if reused_oauth is not None:
                _require_same_secret_destination(reused_oauth, discovery)
            else:
                _require_confirmed_secret_hosts(oauth_client, discovery)
        from mcp.client.auth import PKCEParameters

        pkce = PKCEParameters.generate()
        transaction = {
            "owner_subject": owner,
            "label": connector_label,
            "endpoint": canonical_endpoint,
            "callback_url": canonical_callback,
            "return_hint": _clean(return_hint),
            "connector_id": existing_connector_id,
            "expected_revision": existing_revision,
            "authorization_server": discovery.authorization_server,
            "issuer": discovery.issuer,
            "authorization_endpoint": discovery.authorization_endpoint,
            "token_endpoint": discovery.token_endpoint,
            "revocation_endpoint": discovery.revocation_endpoint,
            "registration_endpoint": discovery.registration_endpoint,
            "agreed_sign_in_origins": list(discovery.agreed_sign_in_origins),
            "resource": discovery.resource,
            "scope": discovery.scope,
            "authorization_response_iss_parameter_supported": (
                discovery.authorization_response_iss_parameter_supported
            ),
            "client_id": _clean(client_info.get("client_id")),
            "client_secret": _clean(client_info.get("client_secret")),
            "token_endpoint_auth_method": (
                _clean(client_info.get("token_endpoint_auth_method")) or "none"
            ),
            "client_source": client_source,
            "code_verifier": pkce.code_verifier,
        }
        # A client that was lent: the host's store keeps its number, not its secret.
        client_loan = (
            reused_oauth.client_loan
            if reused_oauth is not None
            else _clean((oauth_client or {}).get("client_loan"))
        )
        if client_loan:
            transaction["client_loan"] = client_loan
        handle = await self._state_store.create(
            owner_subject=owner,
            transaction=transaction,
            ttl_seconds=self._state_ttl_seconds,
        )
        params = {
            "response_type": "code",
            "client_id": transaction["client_id"],
            "redirect_uri": canonical_callback,
            "state": handle.state,
            "code_challenge": pkce.code_challenge,
            "code_challenge_method": "S256",
            "resource": discovery.resource,
            "scope": discovery.scope,
        }
        if "offline_access" in discovery.scope.split():
            params["prompt"] = "consent"
        return {
            "authorize_url": _append_query(
                discovery.authorization_endpoint, params
            ),
            "state_id": handle.state_digest,
            "expires_at": handle.expires_at,
            "endpoint": canonical_endpoint,
            "authorization_server": discovery.authorization_server,
            "oauth_client_source": client_source,
        }

    def client_metadata(self, *, callback_url: str) -> dict[str, Any]:
        from mcp.shared.auth import OAuthClientMetadata

        metadata = OAuthClientMetadata(
            client_name=self._client_name,
            redirect_uris=[_validated_callback_url(callback_url)],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            application_type="web",
        )
        return metadata.model_dump(by_alias=True, mode="json", exclude_none=True)

    async def complete(
        self,
        *,
        state: str,
        code: str,
        callback_url: str,
        issuer: str = "",
        provider_error: str = "",
    ) -> dict[str, Any]:
        transaction = await self._state_store.consume(state=state)
        expected_callback = _clean(transaction.get("callback_url"))
        actual_callback = _validated_callback_url(callback_url)
        if not secrets.compare_digest(expected_callback, actual_callback):
            raise RemoteMCPOAuthFlowError("oauth_callback_url_mismatch")
        if provider_error:
            raise RemoteMCPOAuthFlowError("oauth_provider_denied")
        authorization_code = _clean(code)
        if not authorization_code:
            raise RemoteMCPOAuthFlowError("oauth_authorization_code_missing")
        self._validate_callback_issuer(transaction, issuer)
        # Again before the code is sent: a sign-in may have begun before this rule.
        addresses = _sign_in_addresses(
            endpoint=transaction.get("endpoint"),
            authorization_server=transaction.get("authorization_server"),
            authorization_endpoint=transaction.get("authorization_endpoint"),
            token_endpoint=transaction.get("token_endpoint"),
            registration_endpoint=transaction.get("registration_endpoint"),
            revocation_endpoint=transaction.get("revocation_endpoint"),
        )
        _require_agreed_sign_in(
            addresses,
            agreed=None,
            agreed_before=tuple(transaction.get("agreed_sign_in_origins") or ()),
            own_hosts=self._own_hosts,
        )
        attempt = state_digest(state.strip())
        token = await self._exchange_code(
            transaction=transaction,
            code=authorization_code,
            attempt=attempt,
        )
        connector_id = _clean(transaction.get("connector_id"))
        try:
            if connector_id:
                connector = await self._connector_service.replace_credential(
                    owner_subject=_clean(transaction.get("owner_subject")),
                    connector_id=connector_id,
                    expected_revision=int(transaction.get("expected_revision") or 0),
                    credential_mode=AUTH_OAUTH,
                    credential_value=token.to_json(),
                )
            else:
                connector = await self._connector_service.create(
                    owner_subject=_clean(transaction.get("owner_subject")),
                    label=_clean(transaction.get("label")),
                    endpoint=_clean(transaction.get("endpoint")),
                    credential_mode=AUTH_OAUTH,
                    credential_value=token.to_json(),
                )
        except RemoteMCPDiscoveryRefused as refusal:
            _LOGGER.warning(
                "Remote MCP sign-in failed phase=%s host=%.253r port=%d status=%d rpc_code=%s reason=service_refused attempt=%s",
                refusal.phase, refusal.host, refusal.port, refusal.status_code,
                refusal.rpc_code if refusal.rpc_code is not None else "unknown", attempt,
            )
            raise RemoteMCPOAuthFlowError("oauth_connected_service_refused") from None
        return {
            "connector": connector,
            "return_hint": _clean(transaction.get("return_hint")),
        }

    async def _discover_and_register(
        self,
        *,
        endpoint: str,
        callback_url: str,
        client_metadata_url: str,
        provisioned_client: RemoteMCPProvisionedOAuthClient | None,
        agreed_sign_in: Mapping[str, Any] | None = None,
        agreed_before: tuple[str, ...] = (),
        secret_typed_in: bool = False,
        use_default_auth_method: bool = False,
        describe_only: bool = False,
    ) -> tuple[RemoteMCPOAuthDiscovery, dict[str, Any], str]:
        from mcp.client.auth.oauth2 import (
            build_oauth_authorization_server_metadata_discovery_urls,
            build_protected_resource_metadata_discovery_urls,
            check_registration_usable,
            check_resource_allowed,
            extract_resource_metadata_from_www_auth,
            extract_scope_from_www_auth,
            get_client_metadata_scopes,
            is_valid_client_metadata_url,
            resource_url_from_server_url,
            should_use_client_metadata_url,
            validate_metadata_issuer,
            create_client_info_from_metadata_url,
        )
        from mcp.shared.auth import (
            OAuthClientInformationFull,
            OAuthClientMetadata,
            OAuthMetadata,
            ProtectedResourceMetadata,
        )

        async with self._http_client() as client:
            challenge, asked = await self._probe(client=client, endpoint=endpoint)
            prm = None
            for candidate in build_protected_resource_metadata_discovery_urls(
                extract_resource_metadata_from_www_auth(challenge), endpoint
            ):
                response = await client.get(
                    await self._endpoint_policy.validate(candidate),
                    headers={"MCP-Protocol-Version": "2026-07-28"},
                )
                if response.status_code == 200:
                    try:
                        prm = ProtectedResourceMetadata.model_validate_json(
                            await response.aread()
                        )
                    except ValueError:
                        prm = None
                if (
                    prm is not None
                    and not asked
                    and not _names_a_sign_in_for(
                        prm,
                        requested=resource_url_from_server_url(endpoint),
                        allowed=check_resource_allowed,
                    )
                ):
                    prm = None
                if prm is not None:
                    break
            if prm is None and not asked:
                # It answers everybody and publishes no sign-in: it has none.
                raise RemoteMCPOAuthFlowError("oauth_challenge_not_advertised")
            auth_server = (
                _clean(prm.authorization_servers[0])
                if prm is not None and prm.authorization_servers
                else ""
            )
            if prm is not None and prm.resource:
                requested = resource_url_from_server_url(endpoint)
                if not check_resource_allowed(
                    requested_resource=requested,
                    configured_resource=str(prm.resource),
                ):
                    raise RemoteMCPOAuthFlowError(
                        "oauth_protected_resource_mismatch"
                    )
            oauth_metadata = None
            issuer = ""
            for candidate in build_oauth_authorization_server_metadata_discovery_urls(
                auth_server or None, endpoint
            ):
                response = await client.get(
                    await self._endpoint_policy.validate(candidate),
                    headers={"MCP-Protocol-Version": "2026-07-28"},
                )
                if response.status_code == 200:
                    described = await response.aread()
                    try:
                        oauth_metadata = OAuthMetadata.model_validate_json(described)
                        issuer = _clean(json.loads(described).get("issuer"))
                    except ValueError:
                        oauth_metadata = None
                if oauth_metadata is not None:
                    break
            if oauth_metadata is None:
                raise RemoteMCPOAuthFlowError(
                    "oauth_authorization_server_metadata_unavailable"
                )
            if auth_server:
                try:
                    validate_metadata_issuer(oauth_metadata, auth_server)
                except Exception as exc:
                    if not is_one_bare_host(issuer, auth_server):
                        raise RemoteMCPOAuthFlowError(
                            "oauth_authorization_server_issuer_mismatch"
                        ) from exc
            else:
                auth_server = str(oauth_metadata.issuer)
            metadata_url = (
                client_metadata_url
                if is_valid_client_metadata_url(client_metadata_url)
                else ""
            )
            reads_our_description = should_use_client_metadata_url(
                oauth_metadata, metadata_url or None
            )
            if (
                not describe_only
                and provisioned_client is None
                and not reads_our_description
                and not oauth_metadata.registration_endpoint
            ):
                # It names no place to register at: it wants a client made there.
                raise RemoteMCPOAuthFlowError(
                    "oauth_dynamic_client_registration_unavailable"
                )
            # Before anything is registered and before the browser is sent anywhere.
            addresses = _sign_in_addresses(
                endpoint=endpoint,
                authorization_server=auth_server,
                authorization_endpoint=oauth_metadata.authorization_endpoint,
                token_endpoint=oauth_metadata.token_endpoint,
                registration_endpoint=oauth_metadata.registration_endpoint,
                revocation_endpoint=oauth_metadata.revocation_endpoint,
            )
            _require_agreed_sign_in(
                addresses,
                agreed=agreed_sign_in,
                agreed_before=agreed_before,
                own_hosts=self._own_hosts,
                secret_hosts=(
                    _secret_hosts(
                        oauth_metadata.token_endpoint,
                        oauth_metadata.revocation_endpoint,
                    )
                    if secret_typed_in
                    else None
                ),
                describe_only=describe_only,
            )
            await self._endpoint_policy.validate(auth_server)
            authorization_endpoint = await self._endpoint_policy.validate(
                str(oauth_metadata.authorization_endpoint)
            )
            token_endpoint = await self._endpoint_policy.validate(
                str(oauth_metadata.token_endpoint)
            )
            revocation_endpoint = ""
            if oauth_metadata.revocation_endpoint:
                revocation_endpoint = await self._endpoint_policy.validate(
                    str(oauth_metadata.revocation_endpoint)
                )
            scope = get_client_metadata_scopes(
                extract_scope_from_www_auth(challenge),
                prm,
                oauth_metadata,
                ["authorization_code", "refresh_token"],
            ) or ""
            discovery = RemoteMCPOAuthDiscovery(
                authorization_server=auth_server,
                issuer=issuer,
                authorization_endpoint=authorization_endpoint,
                token_endpoint=token_endpoint,
                registration_endpoint=_clean(oauth_metadata.registration_endpoint),
                agreed_sign_in_origins=addresses.origins if addresses.elsewhere else (),
                revocation_endpoint=revocation_endpoint,
                resource=(
                    str(prm.resource)
                    if prm is not None and prm.resource
                    else resource_url_from_server_url(endpoint)
                ),
                scope=scope,
                authorization_response_iss_parameter_supported=bool(
                    oauth_metadata.authorization_response_iss_parameter_supported
                ),
            )
            if describe_only:
                return discovery, {}, ""
            client_metadata = OAuthClientMetadata(
                client_name=self._client_name,
                redirect_uris=[callback_url],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                application_type="web",
                scope=scope or None,
            )
            registration_url = ""
            client_source = ""
            if provisioned_client is not None:
                supported_methods = (
                    oauth_metadata.token_endpoint_auth_methods_supported or ()
                )
                if (
                    supported_methods
                    and provisioned_client.token_endpoint_auth_method
                    not in supported_methods
                ):
                    if not (
                        secret_typed_in
                        and use_default_auth_method
                        and "client_secret_post" in supported_methods
                    ):
                        raise RemoteMCPOAuthFlowError(
                            "oauth_provisioned_client_auth_method_unsupported"
                        )
                    provisioned_client = replace(
                        provisioned_client, token_endpoint_auth_method="client_secret_post"
                    )
                client_info_payload = provisioned_client.to_client_info()
                client_source = OAUTH_CLIENT_SOURCE_PROVISIONED
            elif reads_our_description:
                client_info = create_client_info_from_metadata_url(
                    metadata_url,
                    redirect_uris=client_metadata.redirect_uris,
                )
                client_info_payload = client_info.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                )
                client_source = OAUTH_CLIENT_SOURCE_CIMD
            else:
                registration_url = await self._endpoint_policy.validate(
                    str(oauth_metadata.registration_endpoint)
                )
                registration = await client.post(
                    registration_url,
                    json=client_metadata.model_dump(
                        by_alias=True, mode="json", exclude_none=True
                    ),
                    headers={"Content-Type": "application/json"},
                )
                if registration.status_code not in {200, 201}:
                    await registration.aread()
                    raise RemoteMCPOAuthFlowError(
                        "oauth_dynamic_client_registration_failed"
                    )
                try:
                    client_info = OAuthClientInformationFull.model_validate_json(
                        await registration.aread()
                    )
                    check_registration_usable(client_info)
                except Exception as exc:
                    raise RemoteMCPOAuthFlowError(
                        "oauth_dynamic_client_registration_invalid"
                    ) from exc
                client_info_payload = client_info.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                )
                client_source = OAUTH_CLIENT_SOURCE_DCR
            registered_redirects = {
                str(item)
                for item in (client_info_payload.get("redirect_uris") or ())
            }
            if registered_redirects and callback_url not in registered_redirects:
                raise RemoteMCPOAuthFlowError(
                    "oauth_registered_redirect_uri_mismatch"
                )
            if registration_url:
                discovery = replace(discovery, registration_endpoint=registration_url)
            return discovery, client_info_payload, client_source

    async def _probe(self, *, client: Any, endpoint: str) -> tuple[Any, bool]:
        """The server's answer to a first request, and whether it asks for a sign-in.

        Some servers show their tools to everybody and refuse only the calls.
        Their first answer is a success, so whether they have a sign-in is
        decided by what they publish. So it is when they don't take the
        question (400): a server may know only versions without a handshake,
        and say so before it asks for a sign-in. Any other answer says nothing.
        """
        # ``initialize`` belongs to the versions with a handshake. A server of
        # a later version refuses it with 400 when it carries that version.
        from mcp_types.version import LATEST_HANDSHAKE_VERSION

        response = await client.post(
            endpoint,
            json={
                "jsonrpc": "2.0",
                "id": "connection-hub-oauth-discovery",
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_HANDSHAKE_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": "kdcube-connection-hub-oauth-discovery",
                        "version": "1",
                    },
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": LATEST_HANDSHAKE_VERSION,
            },
        )
        asked = response.status_code == 401
        if not asked:
            await response.aread()
            if response.status_code not in {200, 400}:
                raise RemoteMCPOAuthFlowError("oauth_challenge_not_advertised")
        return response, asked

    @staticmethod
    def _validate_callback_issuer(
        transaction: Mapping[str, Any], issuer: str
    ) -> None:
        # Letter by letter, and with the name the sign-in server gives itself
        # (RFC 9207): the MCP server may write it with a slash more or less.
        expected = _clean(
            transaction.get("issuer") or transaction.get("authorization_server")
        )
        received = _clean(issuer)
        advertised = bool(
            transaction.get("authorization_response_iss_parameter_supported")
        )
        if received and not secrets.compare_digest(received, expected):
            raise RemoteMCPOAuthFlowError("oauth_callback_issuer_mismatch")
        if advertised and not received:
            raise RemoteMCPOAuthFlowError("oauth_callback_issuer_missing")

    async def _exchange_code(
        self,
        *,
        transaction: Mapping[str, Any],
        code: str,
        attempt: str = "",
    ) -> RemoteMCPOAuthCredential:
        token_endpoint = await self._endpoint_policy.validate(
            transaction.get("token_endpoint")
        )
        client_id = _clean(transaction.get("client_id"))
        client_secret = _clean(transaction.get("client_secret"))
        method = _clean(transaction.get("token_endpoint_auth_method")) or "none"
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _clean(transaction.get("callback_url")),
            "client_id": client_id,
            "code_verifier": _clean(transaction.get("code_verifier")),
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if transaction.get("resource"):
            data["resource"] = _clean(transaction.get("resource"))
        if method == "client_secret_post":
            data["client_secret"] = client_secret
        elif method == "client_secret_basic":
            encoded_id = quote_plus(client_id, safe="")
            encoded_secret = quote_plus(client_secret, safe="")
            basic = base64.b64encode(
                f"{encoded_id}:{encoded_secret}".encode("utf-8")
            ).decode("ascii")
            headers["Authorization"] = f"Basic {basic}"
        elif method != "none":
            raise RemoteMCPOAuthFlowError("oauth_token_auth_method_unsupported")
        async with self._http_client() as client:
            response = await client.post(
                token_endpoint,
                data=data,
                headers=headers,
            )
        if response.status_code not in {200, 201}:
            address = urlsplit(host_of(token_endpoint))
            _LOGGER.warning(
                "Remote MCP sign-in failed phase=exchange host=%.253r port=%d status=%d reason=exchange_refused attempt=%s",
                address.hostname or "", address.port or 443, response.status_code, attempt,
            )
            raise RemoteMCPOAuthFlowError("oauth_token_exchange_failed")
        try:
            payload = json.loads(await response.aread())
        except (TypeError, ValueError) as exc:
            raise RemoteMCPOAuthFlowError("oauth_token_response_invalid") from exc
        if not isinstance(payload, Mapping):
            raise RemoteMCPOAuthFlowError("oauth_token_response_invalid")
        moment = int(time.time())
        try:
            expires_in = int(payload.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        token = RemoteMCPOAuthCredential(
            access_token=_clean(payload.get("access_token")),
            refresh_token=_clean(payload.get("refresh_token")),
            expires_at=moment + expires_in if expires_in > 0 else 0,
            scope=_clean(payload.get("scope")) or _clean(transaction.get("scope")),
            resource=_clean(transaction.get("resource")),
            authorization_server=_clean(
                transaction.get("authorization_server")
            ),
            token_endpoint=token_endpoint,
            revocation_endpoint=_clean(transaction.get("revocation_endpoint")),
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method=method,
            client_source=_clean(transaction.get("client_source")),
            agreed_sign_in_origins=tuple(
                transaction.get("agreed_sign_in_origins") or ()
            ),
            issued_at=moment,
            client_loan=_clean(transaction.get("client_loan")),
        )
        token.verify()
        return token


def build_remote_mcp_oauth_service(
    *,
    storage_root: Any,
    bundle_id: str,
    connections: Mapping[str, Any] | None,
    connector_service: RemoteMCPConnectorService,
    endpoint_policy: RemoteMCPEndpointPolicy,
    secret_store: RemoteMCPSecretStore | None = None,
) -> KDCubeRemoteMCPOAuthService:
    """``secret_store`` is one the host puts in front of its own, if any."""
    if secret_store is None:
        secret_store = KDCubeRemoteMCPSecretStore(bundle_id=bundle_id)
    return KDCubeRemoteMCPOAuthService(
        connector_service=connector_service,
        state_store=BundleStorageRemoteMCPOAuthStateStore(
            storage_root, secret_store=secret_store
        ),
        endpoint_policy=endpoint_policy,
        connections=connections,
    )


__all__ = [
    "DEFAULT_OAUTH_CLIENT_NAME",
    "DEFAULT_OAUTH_STATE_TTL_SECONDS",
    "KDCubeRemoteMCPOAuthService",
    "OAUTH_CLIENT_MODE_AUTOMATIC",
    "OAUTH_CLIENT_MODE_PROVISIONED",
    "RemoteMCPOAuthDiscovery",
    "RemoteMCPOAuthFlowError",
    "build_remote_mcp_oauth_service",
]
