# SPDX-License-Identifier: MIT
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Union

import yaml


def as_text(value: Any) -> str:
    return str(value or "").strip()


__all__ = [
    "as_text",
    "is_placeholder",
    "normalize_routes_prefix",
    "get_nested",
    "deep_merge",
    "load_yaml_descriptor",
    "load_json_file",
    "build_frontend_config",
    "build_frontend_config_from_assembly",
    "write_frontend_config_file",
    "scrub_inactive_frontend_tokens",
]


def is_placeholder(value: Optional[str]) -> bool:
    if value is None:
        return True
    stripped = value.strip().strip("'\"")
    if not stripped:
        return True
    if stripped.upper() in {"TENANT_ID", "PROJECT_ID"}:
        return True
    if "<" in stripped and ">" in stripped:
        return True
    lowered = stripped.lower()
    if "/absolute/path" in lowered or "absolute/path" in lowered:
        return True
    if "path/to/" in lowered or lowered.startswith("path/to"):
        return True
    if "relative_path" in lowered:
        return True
    if "platform-repo/" in stripped or "frontend-repo/" in stripped:
        return True
    if "..." in stripped:
        return True
    if "changeme" in lowered:
        return True
    return False


def normalize_routes_prefix(value: Any, default: str = "/platform") -> str:
    raw = as_text(value) or default
    if raw == "/":
        return ""
    return "/" + raw.strip("/")


def get_nested(data: Any, *path: str) -> Any:
    cur = data
    for key in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur


def deep_merge(base: Optional[Mapping[str, Any]], overlay: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = copy.deepcopy(dict(base or {}))
    for key, value in dict(overlay or {}).items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result[key] = deep_merge(result.get(key), value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_yaml_descriptor(path: Union[Path, str]) -> dict[str, Any]:
    descriptor_path = Path(path).expanduser()
    data = yaml.safe_load(descriptor_path.read_text()) if descriptor_path.exists() else {}
    return data if isinstance(data, dict) else {}


def load_json_file(path: Optional[Union[Path, str]]) -> dict[str, Any]:
    if not path:
        return {}
    json_path = Path(path).expanduser()
    if not json_path.exists():
        return {}
    try:
        data = json.loads(json_path.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _frontend_config_overrides(assembly: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    frontend = get_nested(assembly or {}, "frontend")
    overrides: dict[str, Any] = {}
    if isinstance(frontend, Mapping):
        auth = frontend.get("auth")
        if isinstance(auth, Mapping):
            auth_overrides = copy.deepcopy(dict(auth))
            for source, target in (
                ("totp_app_name", "totpAppName"),
                ("totp_issuer", "totpIssuer"),
                ("api_base", "apiBase"),
            ):
                if source in auth_overrides and target not in auth_overrides:
                    auth_overrides[target] = auth_overrides[source]
                auth_overrides.pop(source, None)
            overrides["auth"] = auth_overrides
        for key in (
            "routesPrefix",
            "routes_prefix",
            "apiBase",
            "api_base",
            "supportEmail",
            "support_email",
            "userRegistrationBundleId",
            "user_registration_bundle_id",
            "debug",
        ):
            if key in frontend:
                target_key = {
                    "routes_prefix": "routesPrefix",
                    "api_base": "apiBase",
                    "support_email": "supportEmail",
                    "user_registration_bundle_id": "userRegistrationBundleId",
                }.get(key, key)
                overrides[target_key] = copy.deepcopy(frontend.get(key))
    raw = get_nested(assembly or {}, "frontend", "config")
    if isinstance(raw, dict):
        overrides = deep_merge(overrides, raw)
    return overrides


def _assembly_auth_type(assembly: Optional[Mapping[str, Any]]) -> str:
    auth_type = as_text(get_nested(assembly or {}, "auth", "type")).lower()
    auth_idp = as_text(get_nested(assembly or {}, "auth", "idp")).lower()
    for field, value in (("auth.type", auth_type), ("auth.idp", auth_idp)):
        if value in {"session", "bundle-session"}:
            raise ValueError(f"{field} `{value}` was removed; use `bundle`")
    if auth_type == "delegated":
        return "delegated"
    if auth_type == "bundle" or auth_idp == "bundle":
        return "bundle"
    if auth_type == "simple" or auth_idp == "simple":
        return "simple"
    if auth_type == "cognito" or auth_idp == "cognito":
        return "cognito"
    return "simple"


def _assembly_auth_declared(assembly: Optional[Mapping[str, Any]]) -> bool:
    return bool(as_text(get_nested(assembly or {}, "auth", "type")) or as_text(get_nested(assembly or {}, "auth", "idp")))


def _normalize_frontend_auth_type(value: Any) -> str:
    auth_type = as_text(value).lower()
    if auth_type == "hardcoded":
        return "simple"
    if auth_type in {"multi-cognito", "cognito-multi"}:
        return "cognito"
    if auth_type in {"simple-idp", "simple_idp"}:
        return "simple"
    return auth_type


def _build_oidc_authority(region: str, user_pool_id: str) -> str:
    if region and user_pool_id:
        return f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
    return ""


def _build_cognito_end_session_endpoint(hosted_ui_domain: Any) -> str:
    raw = as_text(hosted_ui_domain).rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    if raw.endswith("/logout"):
        return raw
    return f"{raw}/logout"


def build_frontend_config(
    *,
    tenant: str,
    project: str,
    assembly: Optional[Mapping[str, Any]] = None,
    template_data: Optional[Mapping[str, Any]] = None,
    existing_data: Optional[Mapping[str, Any]] = None,
    token: str = "test-admin-token-123",
    cognito_region: Optional[str] = None,
    cognito_user_pool_id: Optional[str] = None,
    cognito_app_client_id: Optional[str] = None,
    routes_prefix: Optional[str] = None,
    company_name: Optional[str] = None,
    turnstile_development_token: Optional[str] = None,
    auth_token_cookie_name: Optional[str] = None,
    id_token_cookie_name: Optional[str] = None,
    platform_auth_config: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Build the public frontend runtime config.

    Merge order is template < existing file < assembly.frontend.config, then the
    installer-owned fields are normalized from assembly/env inputs.
    """
    frontend_overrides = _frontend_config_overrides(assembly)
    merged = deep_merge(template_data, existing_data)
    merged = deep_merge(merged, frontend_overrides)

    merged["tenant"] = tenant
    merged["project"] = project
    if "tenant_id" in merged:
        merged["tenant_id"] = tenant
    if "project_id" in merged:
        merged["project_id"] = project

    override_routes = frontend_overrides.get("routesPrefix") or frontend_overrides.get("routes_prefix")
    if override_routes:
        merged["routesPrefix"] = normalize_routes_prefix(override_routes)
    elif routes_prefix:
        merged["routesPrefix"] = normalize_routes_prefix(routes_prefix)
    else:
        merged["routesPrefix"] = normalize_routes_prefix(merged.get("routesPrefix"))

    assembly_company = as_text(get_nested(assembly or {}, "company"))
    company = as_text(company_name) or assembly_company or "KDCube"
    auth = copy.deepcopy(merged.get("auth") if isinstance(merged.get("auth"), dict) else {})
    provider_auth = dict(platform_auth_config or {})
    explicit_frontend_auth_type = get_nested(frontend_overrides, "auth", "authType")
    if as_text(explicit_frontend_auth_type):
        auth_type = _normalize_frontend_auth_type(explicit_frontend_auth_type)
    elif as_text(provider_auth.get("auth_provider")):
        auth_type = _normalize_frontend_auth_type(provider_auth.get("auth_provider"))
    elif _assembly_auth_declared(assembly):
        auth_type = _assembly_auth_type(assembly)
    else:
        auth_type = _normalize_frontend_auth_type(auth.get("authType")) or _assembly_auth_type(assembly)
    auth["authType"] = auth_type

    id_token_header = (
        as_text(provider_auth.get("id_token_header_name"))
        or as_text(get_nested(assembly or {}, "auth", "id_token_header_name"))
        or "X-ID-Token"
    )
    if auth_type == "simple":
        if auth.get("token") in (None, "", "test-admin-token-123"):
            auth["token"] = token
    elif auth_type in {"cognito", "oauth"}:
        auth.pop("token", None)
        oidc_cfg = copy.deepcopy(auth.get("oidcConfig") if isinstance(auth.get("oidcConfig"), dict) else {})
        region = (
            as_text(cognito_region)
            or as_text(provider_auth.get("region"))
            or as_text(get_nested(assembly or {}, "auth", "cognito", "region"))
        )
        user_pool_id = (
            as_text(cognito_user_pool_id)
            or as_text(provider_auth.get("user_pool_id"))
            or as_text(get_nested(assembly or {}, "auth", "cognito", "user_pool_id"))
        )
        client_id = (
            as_text(cognito_app_client_id)
            or as_text(provider_auth.get("app_client_id"))
            or as_text(get_nested(assembly or {}, "auth", "cognito", "app_client_id"))
        )
        authority = _build_oidc_authority(region, user_pool_id)
        if authority:
            oidc_cfg["authority"] = authority
        if client_id:
            oidc_cfg["client_id"] = client_id
        hosted_ui_domain = (
            as_text(provider_auth.get("hosted_ui_domain"))
            or as_text(get_nested(assembly or {}, "auth", "cognito", "hosted_ui_domain"))
        )
        end_session_endpoint = _build_cognito_end_session_endpoint(hosted_ui_domain)
        if end_session_endpoint:
            oidc_cfg["end_session_endpoint"] = end_session_endpoint
        elif not as_text(get_nested(frontend_overrides, "auth", "oidcConfig", "end_session_endpoint")):
            # Drop an endpoint inherited from a template or an old generated
            # file after the selected Cognito provider changes.
            oidc_cfg.pop("end_session_endpoint", None)
        auth["idTokenHeaderName"] = as_text(auth.get("idTokenHeaderName")) or id_token_header
        auth["oidcConfig"] = oidc_cfg
    elif auth_type == "delegated":
        auth.pop("token", None)
        if auth.get("totpAppName") in (None, "", "COMPANY_NAME", "<COMPANY_NAME>"):
            auth["totpAppName"] = company
        if auth.get("totpIssuer") in (None, "", "COMPANY_NAME", "<COMPANY_NAME>"):
            auth["totpIssuer"] = company
        auth.setdefault("apiBase", "/auth/")
    elif auth_type == "bundle":
        auth.pop("token", None)
        connection_hub_ref = (
            auth.get("connectionHub")
            if isinstance(auth.get("connectionHub"), Mapping)
            else get_nested(assembly or {}, "auth", "connection_hub")
            or get_nested(assembly or {}, "auth", "connectionHub")
        )
        if isinstance(connection_hub_ref, Mapping):
            raw_ref = copy.deepcopy(dict(connection_hub_ref))
            normalized_ref: dict[str, Any] = {}
            for source, target in (
                ("bundle_id", "bundleId"),
                ("authority_id", "authorityId"),
                ("provider_id", "providerId"),
                ("provider_type", "providerType"),
                ("entrypoint", "entrypoint"),
            ):
                value = raw_ref.get(source, raw_ref.get(target))
                if value not in (None, ""):
                    normalized_ref[target] = value
            if normalized_ref:
                auth["connectionHub"] = normalized_ref
        login_url = (
            as_text(auth.get("loginUrl"))
            or as_text(get_nested(assembly or {}, "auth", "login_url"))
            or as_text(get_nested(assembly or {}, "auth", "login", "url"))
        )
        if login_url:
            auth["loginUrl"] = login_url

    turnstile_token = (
        as_text(turnstile_development_token)
        or as_text(get_nested(assembly or {}, "auth", "turnstile_development_token"))
    )
    if turnstile_token and not is_placeholder(turnstile_token):
        auth["turnstileDevelopmentToken"] = turnstile_token
    elif is_placeholder(as_text(auth.get("turnstileDevelopmentToken"))):
        auth.pop("turnstileDevelopmentToken", None)

    # Cloudflare Turnstile's public site key, when the deployment turns
    # Turnstile on for the platform's password sign-in (auth.turnstile.site_key).
    turnstile_site_key = as_text(get_nested(assembly or {}, "auth", "turnstile", "site_key"))
    if turnstile_site_key and not is_placeholder(turnstile_site_key):
        auth["turnstileSiteKey"] = turnstile_site_key
    else:
        auth.pop("turnstileSiteKey", None)

    # Non-masquerade auth cookie names, so a parent page (e.g. a co-located
    # landing site) can set exactly the cookies the proxy reads for the
    # embedded same-origin widgets. Source: assembly auth.*_cookie_name with the
    # platform defaults.
    auth["authTokenCookieName"] = (
        as_text(auth_token_cookie_name)
        or as_text(provider_auth.get("auth_token_cookie_name"))
        or as_text(get_nested(assembly or {}, "auth", "auth_token_cookie_name"))
        or "__Secure-LATC"
    )
    auth["idTokenCookieName"] = (
        as_text(id_token_cookie_name)
        or as_text(provider_auth.get("id_token_cookie_name"))
        or as_text(get_nested(assembly or {}, "auth", "id_token_cookie_name"))
        or "__Secure-LITC"
    )
    auth["profileUrl"] = as_text(auth.get("profileUrl")) or "/profile"
    auth["logoutUrl"] = as_text(auth.get("logoutUrl")) or "/api/platform/logout"

    merged["auth"] = auth

    platform_ref = as_text(get_nested(assembly or {}, "platform", "ref"))
    if platform_ref:
        versions = copy.deepcopy(merged.get("versions") if isinstance(merged.get("versions"), dict) else {})
        versions["platform"] = platform_ref
        merged["versions"] = versions

    return merged


def build_frontend_config_from_assembly(
    assembly: Mapping[str, Any],
    *,
    template_data: Optional[Mapping[str, Any]] = None,
    existing_data: Optional[Mapping[str, Any]] = None,
    token: str = "test-admin-token-123",
    cognito_region: Optional[str] = None,
    cognito_user_pool_id: Optional[str] = None,
    cognito_app_client_id: Optional[str] = None,
    routes_prefix: Optional[str] = None,
    company_name: Optional[str] = None,
    turnstile_development_token: Optional[str] = None,
    platform_auth_config: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    tenant = as_text(get_nested(assembly, "context", "tenant")) or "demo-tenant"
    project = as_text(get_nested(assembly, "context", "project")) or "demo-project"
    route_prefix = routes_prefix
    if route_prefix is None:
        route_prefix = as_text(get_nested(assembly, "proxy", "route_prefix"))
    return build_frontend_config(
        tenant=tenant,
        project=project,
        assembly=assembly,
        template_data=template_data,
        existing_data=existing_data,
        token=token,
        cognito_region=cognito_region,
        cognito_user_pool_id=cognito_user_pool_id,
        cognito_app_client_id=cognito_app_client_id,
        routes_prefix=route_prefix or None,
        company_name=company_name,
        turnstile_development_token=turnstile_development_token,
        platform_auth_config=platform_auth_config,
    )


def write_frontend_config_file(path: Union[Path, str], **kwargs: Any) -> dict[str, Any]:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    template_path = kwargs.pop("template_path", None)
    config = build_frontend_config(
        template_data=load_json_file(template_path),
        existing_data=load_json_file(target),
        **kwargs,
    )
    target.write_text(json.dumps(config, indent=2) + "\n")
    return config


# Retained per-mode frontend configuration files. Simple and bundle auth share
# the hardcoded file; only the known names are inspected, never other files.
RUNTIME_FRONTEND_MODE_FILES = (
    "frontend.config.hardcoded.json",
    "frontend.config.cognito.json",
    "frontend.config.delegated.json",
)
DEV_UI_FRONTEND_MODE_FILES = (
    "config.hardcoded.json",
    "config.cognito.demo.json",
    "config.delegated.json",
)


def _inactive_frontend_configs(
    config_dir: Path, active_path: Path, names: Iterable[str]
) -> list[tuple[Path, dict[str, Any]]]:
    """Parse every retained inactive mode file; raise before returning any."""
    active = Path(active_path).resolve()
    found: list[tuple[Path, dict[str, Any]]] = []
    for name in names:
        target = Path(config_dir) / name
        if not target.is_file() or target.resolve() == active:
            continue
        try:
            config = json.loads(target.read_text())
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"Inactive frontend configuration is not valid JSON: {target}") from exc
        if not isinstance(config, dict):
            raise ValueError(f"Inactive frontend configuration must be a JSON object: {target}")
        found.append((target, config))
    return found


def check_inactive_frontend_configs(
    config_dir: Path, active_path: Path, names: Iterable[str] = RUNTIME_FRONTEND_MODE_FILES
) -> None:
    """Raise ValueError if a retained inactive mode file is not a JSON object. Writes nothing."""
    _inactive_frontend_configs(config_dir, active_path, names)


def scrub_inactive_frontend_tokens(
    config_dir: Path, active_path: Path, names: Iterable[str] = RUNTIME_FRONTEND_MODE_FILES
) -> None:
    """Remove only auth.token from retained mode files, preserving file identity.

    Every inactive file is parsed before any is written, so an invalid one leaves
    the whole set untouched.
    """
    for target, config in _inactive_frontend_configs(config_dir, active_path, names):
        auth = config.get("auth")
        if isinstance(auth, dict) and "token" in auth:
            auth.pop("token")
            target.write_text(json.dumps(config, indent=2) + "\n")
