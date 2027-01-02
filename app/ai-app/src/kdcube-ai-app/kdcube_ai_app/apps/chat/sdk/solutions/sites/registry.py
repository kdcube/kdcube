from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Optional, Sequence


_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
# An MCP endpoint alias as the public MCP route takes it: one path segment.
_MCP_ENDPOINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A site's short path: one plain, lower-case segment. No dot, so it can never be a file name or
# one of the platform's own dotted addresses.
_SHORT_PATH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_OPERATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# First segments the web server keeps for the platform (deployment/**/nginx*.conf). A request for
# them never reaches a site, so a short path of that name would be silently dead.
_PLATFORM_SEGMENTS = frozenset({"admin", "api", "auth", "cb", "health", "profile", "sites", "sse"})
# The web server takes every address that begins with one of these, whatever follows.
_PLATFORM_PREFIXES = ("monitoring",)
_DEFAULT_ROUTE_PREFIX = "/platform"
SITE_AUTH_PUBLIC = "public"
SITE_AUTH_PLATFORM_SESSION = "platform_session"
_SITE_AUTH_MODES = frozenset({SITE_AUTH_PUBLIC, SITE_AUTH_PLATFORM_SESSION})


class SiteRegistryError(ValueError):
    """Raised when enabled application-site declarations are ambiguous."""


@dataclass(frozen=True)
class ApplicationSiteTarget:
    path: str
    module: Optional[str]
    singleton: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "module": self.module,
            "singleton": self.singleton,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ApplicationSiteTarget":
        return cls(
            path=str(value.get("path") or "").strip(),
            module=str(value.get("module") or "").strip() or None,
            singleton=_enabled(value.get("singleton")),
        )


@dataclass(frozen=True)
class ApplicationSite:
    application_id: str
    alias: str
    default: bool
    hosts: tuple[str, ...]
    target: Optional[ApplicationSiteTarget] = None
    auth_mode: str = SITE_AUTH_PUBLIC
    # Opt-in to the public discovery route (/sites/{alias}/.well-known/application):
    # the app's public MCP endpoint alias a client connects to. Empty means the
    # site is not discoverable.
    discovery_mcp_endpoint: str = ""
    # Short paths of the site: (name, alias of a public operation of the same application).
    paths: tuple[tuple[str, str], ...] = ()
    # Further names under /sites/ that answer the short paths, and nothing else of the site.
    path_aliases: tuple[str, ...] = ()
    # ``enabled: paths``: the site answers its short paths, and nothing else of it.
    paths_only: bool = False
    # Further hosts of the site that serve nothing: each request is sent to the first of ``hosts``.
    redirect_hosts: tuple[str, ...] = ()

    def operation_for(self, path: str) -> str:
        """The public operation a site path names, or "" when it is no short path. Exact match only."""
        return next((operation for name, operation in self.paths if name == path), "")

    def to_dict(self) -> dict[str, Any]:
        value = {
            "application_id": self.application_id,
            "alias": self.alias,
            "default": self.default,
            "hosts": list(self.hosts),
            "target": self.target.to_dict() if self.target is not None else None,
        }
        # Omitting the default preserves revisions for catalogs written before
        # site authentication became descriptor-owned.
        if self.auth_mode != SITE_AUTH_PUBLIC:
            value["auth"] = {"mode": self.auth_mode}
        # Likewise omitted when off, so catalogs without discovery keep their revision.
        if self.discovery_mcp_endpoint:
            value["discovery"] = {"mcp_endpoint": self.discovery_mcp_endpoint}
        if self.paths:
            value["paths"] = dict(self.paths)
        if self.path_aliases:
            value["path_aliases"] = list(self.path_aliases)
        if self.paths_only:
            value["paths_only"] = True
        if self.redirect_hosts:
            value["redirect_hosts"] = list(self.redirect_hosts)
        return value

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ApplicationSite":
        raw_target = value.get("target")
        return cls(
            application_id=str(value.get("application_id") or "").strip(),
            alias=str(value.get("alias") or "").strip().lower(),
            default=_enabled(value.get("default")),
            hosts=_site_hosts(value.get("hosts")),
            target=(
                ApplicationSiteTarget.from_dict(raw_target)
                if isinstance(raw_target, Mapping)
                else None
            ),
            auth_mode=_site_auth_mode(value.get("auth")),
            discovery_mcp_endpoint=_site_discovery_mcp_endpoint(value.get("discovery")),
            paths=_site_paths(value.get("paths")),
            path_aliases=_site_path_aliases(value.get("path_aliases")),
            paths_only=_enabled(value.get("paths_only")),
            redirect_hosts=_site_hosts(value.get("redirect_hosts")),
        )


@dataclass(frozen=True)
class ApplicationSiteCatalog:
    """Validated, immutable site-routing snapshot used by request handlers."""

    tenant: str
    project: str
    generation: int
    revision: str
    sites: tuple[ApplicationSite, ...]
    schema_version: int = 1

    def resolve(self, *, alias: str = "", host: str = "") -> Optional[ApplicationSite]:
        """The site whose pages answer here. One that is on for its short paths only has none, so it is never the answer."""
        requested_alias = str(alias or "").strip().lower()
        if requested_alias:
            return next((site for site in self.sites if site.alias == requested_alias and not site.paths_only), None)

        normalized_host = _normalize_host(host)
        host_matches = [
            site
            for site in self.sites
            if normalized_host and any(_host_matches(pattern, normalized_host) for pattern in site.hosts)
        ]
        if len(host_matches) > 1:
            raise SiteRegistryError(f"multiple application sites match host: {normalized_host}")
        if host_matches:
            return host_matches[0]
        return next((site for site in self.sites if site.default), None)

    def resolve_path_alias(self, *, alias: str, path: str) -> Optional[ApplicationSite]:
        """The site that answers ``path`` with a short path only: under a further name, and a site that is on for
        its short paths only under its own name too. Otherwise None."""
        requested = str(alias or "").strip().lower()
        return next(
            (
                site
                for site in self.sites
                if (requested in site.path_aliases or (site.paths_only and requested == site.alias))
                and site.operation_for(path)
            ),
            None,
        )

    def redirect_target(self, host: str) -> str:
        """The host a request for ``host`` is sent to, or "" when it is no redirect host.

        Always the site's own first host from its descriptor, never a value from the request.
        """
        normalized_host = _normalize_host(host)
        if not normalized_host:
            return ""
        return next(
            (
                site.hosts[0]
                for site in self.sites
                if any(_host_matches(pattern, normalized_host) for pattern in site.redirect_hosts)
            ),
            "",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tenant": self.tenant,
            "project": self.project,
            "generation": self.generation,
            "revision": self.revision,
            "sites": [site.to_dict() for site in self.sites],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ApplicationSiteCatalog":
        schema_version = int(value.get("schema_version") or 0)
        if schema_version != 1:
            raise SiteRegistryError(f"unsupported application site catalog schema: {schema_version}")
        tenant = str(value.get("tenant") or "").strip()
        project = str(value.get("project") or "").strip()
        generation = int(value.get("generation") or 0)
        if generation < 0:
            raise SiteRegistryError("application site catalog generation cannot be negative")
        sites = tuple(
            ApplicationSite.from_dict(item)
            for item in (value.get("sites") or [])
            if isinstance(item, Mapping)
        )
        catalog = compile_application_site_catalog(
            tenant=tenant,
            project=project,
            sites=sites,
            generation=generation,
        )
        declared_revision = str(value.get("revision") or "").strip()
        if declared_revision and declared_revision != catalog.revision:
            raise SiteRegistryError("application site catalog revision does not match its content")
        return catalog


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _short_paths_only(value: Any) -> bool:
    """``enabled: paths``. A word, not a second switch: a version that doesn't know it reads it as off."""
    return isinstance(value, str) and value.strip().lower() == "paths"


def _site_auth_mode(value: Any) -> str:
    raw_mode = value.get("mode") if isinstance(value, Mapping) else value
    mode = str(raw_mode or SITE_AUTH_PUBLIC).strip().lower()
    if mode not in _SITE_AUTH_MODES:
        allowed = ", ".join(sorted(_SITE_AUTH_MODES))
        raise SiteRegistryError(
            f"application site auth.mode must be one of: {allowed}"
        )
    return mode


def _site_hosts(value: Any) -> tuple[str, ...]:
    """Hosts or host patterns as a descriptor or a stored catalog lists them, normalized, each once."""
    raw_hosts = [value] if isinstance(value, str) else (value or [])
    hosts = (_normalize_host(item) for item in raw_hosts if item is not None)
    return tuple(dict.fromkeys(host for host in hosts if host))


def _refuse_ambiguous_redirect_hosts(sites: Sequence[ApplicationSite]) -> None:
    """A redirect host belongs to one site, serves nothing, and leads to one exact host."""
    for site in sites:
        if not site.redirect_hosts:
            continue
        if not site.hosts or "*" in site.hosts[0]:
            raise SiteRegistryError(
                f"application site {site.alias!r}: redirect_hosts needs an exact name as the first of hosts"
            )
        for other in sites:
            taken = other.hosts if other is site else other.hosts + other.redirect_hosts
            for pattern in site.redirect_hosts:
                for existing_pattern in taken:
                    if _host_patterns_overlap(existing_pattern, pattern):
                        raise SiteRegistryError(
                            f"application site {site.alias!r}: the redirect host {pattern} overlaps "
                            f"{existing_pattern} of application site {other.alias!r}"
                        )


def _site_discovery_mcp_endpoint(value: Any) -> str:
    """The MCP endpoint alias a site declares under ``discovery.mcp_endpoint``."""
    if value is None:
        return ""
    if not isinstance(value, Mapping):
        raise SiteRegistryError("application site discovery must be a mapping with mcp_endpoint")
    endpoint = str(value.get("mcp_endpoint") or "").strip()
    if endpoint and not _MCP_ENDPOINT_RE.fullmatch(endpoint):
        raise SiteRegistryError(
            f"application site discovery.mcp_endpoint must be one path segment: {endpoint!r}"
        )
    return endpoint


def _site_paths(value: Any) -> tuple[tuple[str, str], ...]:
    """The short paths a site declares under ``paths``: ``{name: public operation alias}``."""
    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise SiteRegistryError(
            "application site paths must be a mapping of a short name to a public operation alias"
        )
    paths: dict[str, str] = {}
    for name, operation in value.items():
        if not isinstance(name, str) or not _SHORT_PATH_RE.fullmatch(name):
            raise SiteRegistryError(
                "application site paths: a name is one segment of lower-case letters, digits, "
                f"'-' or '_': {name!r}"
            )
        if name in _PLATFORM_SEGMENTS or name.startswith(_PLATFORM_PREFIXES):
            raise SiteRegistryError(f"application site paths: {name!r} is an address of the platform")
        if not isinstance(operation, str) or not _OPERATION_RE.fullmatch(operation):
            raise SiteRegistryError(
                f"application site paths: {name!r} must name one public operation alias: {operation!r}"
            )
        paths[name] = operation
    return tuple(sorted(paths.items()))


def _site_path_aliases(value: Any) -> tuple[str, ...]:
    """The further names a site declares under ``path_aliases``, checked like ``alias``."""
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise SiteRegistryError("application site path_aliases must be a list of names")
    names: list[str] = []
    for item in value:
        name = item.strip().lower() if isinstance(item, str) else ""
        if not _ALIAS_RE.fullmatch(name) or name == "_root":
            raise SiteRegistryError(f"application site path_aliases: not a valid site name: {item!r}")
        names.append(name)
    return tuple(sorted(set(names)))


def _refuse_paths_at_the_control_plane(sites: Iterable[ApplicationSite], route_prefix: Any) -> None:
    mount = str(route_prefix or "").strip() or _DEFAULT_ROUTE_PREFIX
    segment = mount.strip("/").split("/", 1)[0]
    for site in sites:
        if segment and site.operation_for(segment):
            raise SiteRegistryError(
                f"application site {site.alias!r}: the short path {segment!r} is the mount of the "
                "control plane (proxy.route_prefix)"
            )


def _normalize_host(value: Any) -> str:
    host = str(value or "").strip().lower().rstrip(".")
    if not host:
        return ""
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end >= 0 else host
    return host.split(":", 1)[0]


class SiteHostRefused(ValueError):
    """The request names its host in a way that cannot bind a site."""


def request_site_host(raw_headers: Iterable[tuple[bytes, bytes]]) -> str:
    """The host a request binds a site by: its ``Host`` header, and nothing else.

    ``X-Forwarded-Host`` never chooses the site. Proxies in front of proc send the
    viewer's host as ``Host``, but some of their locations pass a client-sent
    ``X-Forwarded-Host`` through unchanged, so trusting it would let the client pick
    which host-bound site answers. A value that differs from ``Host`` is refused rather
    than ignored, so a proxy chain that rewrites ``Host`` fails visibly instead of
    serving the wrong site. Returns "" when the request carries no ``Host``.
    """
    headers = list(raw_headers or ())
    hosts = [value for key, value in headers if key.lower() == b"host"]
    if len(hosts) > 1:
        raise SiteHostRefused("Ambiguous Host")
    host = hosts[0].decode("latin-1") if hosts else ""
    normalized = _normalize_host(host)
    for key, value in headers:
        if key.lower() == b"x-forwarded-host" and _normalize_host(value.decode("latin-1")) != normalized:
            raise SiteHostRefused("X-Forwarded-Host does not match Host")
    return host


def application_site_from_props(
    *,
    application_id: str,
    props: Mapping[str, Any] | None,
    application_spec: Mapping[str, Any] | None = None,
) -> Optional[ApplicationSite]:
    normalized_application_id = str(application_id or "").strip()
    if not normalized_application_id:
        raise SiteRegistryError("application site requires an application id")

    enabled = _mapping(_mapping(props).get("enabled"))
    if "bundle" in enabled and not _enabled(enabled.get("bundle")):
        return None

    main_view = _mapping(_mapping(_mapping(props).get("ui")).get("main_view"))
    site = _mapping(main_view.get("site"))
    paths_only = _short_paths_only(site.get("enabled"))
    if not paths_only and not _enabled(site.get("enabled")):
        return None

    alias = str(site.get("alias") or "").strip().lower()
    if not _ALIAS_RE.fullmatch(alias) or alias == "_root":
        raise SiteRegistryError(
            f"enabled application site {normalized_application_id!r} requires a valid, non-reserved alias"
        )
    return ApplicationSite(
        application_id=normalized_application_id,
        alias=alias,
        default=_enabled(site.get("default")),
        hosts=_site_hosts(site.get("hosts")),
        target=(
            ApplicationSiteTarget.from_dict(application_spec)
            if isinstance(application_spec, Mapping)
            else None
        ),
        auth_mode=_site_auth_mode(site.get("auth")),
        discovery_mcp_endpoint=_site_discovery_mcp_endpoint(site.get("discovery")),
        paths=_site_paths(site.get("paths")),
        path_aliases=_site_path_aliases(site.get("path_aliases")),
        paths_only=paths_only,
        redirect_hosts=_site_hosts(site.get("redirect_hosts")),
    )


def _host_matches(pattern: str, host: str) -> bool:
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return host.endswith(suffix) and host != suffix[1:]
    return pattern == host


def _host_patterns_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    left_wildcard = left.startswith("*.")
    right_wildcard = right.startswith("*.")
    if left_wildcard and right_wildcard:
        left_suffix = left[1:]
        right_suffix = right[1:]
        return left_suffix.endswith(right_suffix) or right_suffix.endswith(left_suffix)
    if left_wildcard:
        return _host_matches(left, right)
    if right_wildcard:
        return _host_matches(right, left)
    return False


def _catalog_revision(*, tenant: str, project: str, sites: Sequence[ApplicationSite]) -> str:
    canonical = {
        "schema_version": 1,
        "tenant": tenant,
        "project": project,
        "sites": [site.to_dict() for site in sites],
    }
    encoded = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compile_application_site_catalog(
    *,
    tenant: str,
    project: str,
    sites: Iterable[ApplicationSite],
    generation: int = 0,
    route_prefix: Any = None,
) -> ApplicationSiteCatalog:
    normalized_tenant = str(tenant or "").strip()
    normalized_project = str(project or "").strip()
    if not normalized_tenant or not normalized_project:
        raise SiteRegistryError("application site catalog requires tenant and project")
    normalized_generation = int(generation)
    if normalized_generation < 0:
        raise SiteRegistryError("application site catalog generation cannot be negative")

    catalog = tuple(sorted(sites, key=lambda item: (item.alias, item.application_id)))
    aliases: dict[str, ApplicationSite] = {}
    host_patterns: dict[str, ApplicationSite] = {}
    defaults: list[ApplicationSite] = []
    for site in catalog:
        if not site.application_id or not _ALIAS_RE.fullmatch(site.alias) or site.alias == "_root":
            raise SiteRegistryError("application site catalog contains an invalid site declaration")
        if site.auth_mode not in _SITE_AUTH_MODES:
            raise SiteRegistryError(
                f"application site {site.alias!r} has unsupported auth mode: {site.auth_mode}"
            )
        if site.paths_only and (not site.paths or site.hosts or site.default or site.discovery_mcp_endpoint):
            raise SiteRegistryError(
                f"application site {site.alias!r} is on for its short paths only: it needs paths, "
                "and can have no hosts, default or discovery"
            )
        if site.alias in aliases:
            raise SiteRegistryError(f"duplicate application site alias: {site.alias}")
        aliases[site.alias] = site
        if site.default:
            defaults.append(site)
        for pattern in site.hosts:
            for existing_pattern, owner in host_patterns.items():
                if (
                    owner.application_id != site.application_id
                    and _host_patterns_overlap(existing_pattern, pattern)
                ):
                    raise SiteRegistryError(
                        "overlapping application site host patterns: "
                        f"{existing_pattern}, {pattern}"
                    )
            host_patterns[pattern] = site
    _refuse_ambiguous_redirect_hosts(catalog)

    # After every site's own name is known, so the order of the applications decides nothing.
    for site in catalog:
        for name in site.path_aliases:
            owner = aliases.get(name)
            if owner is not None:
                raise SiteRegistryError(
                    f"application site {site.alias!r}: the name {name!r} in path_aliases is already "
                    f"a name of the site {owner.alias!r}"
                )
            aliases[name] = site

    if len(defaults) > 1:
        raise SiteRegistryError("multiple default application sites are configured")
    if catalog and str(route_prefix or "").strip() == "/":
        raise SiteRegistryError(
            "application-hosted sites cannot be enabled when proxy.route_prefix is '/'; "
            "set proxy.route_prefix to a non-root mount such as '/platform' or disable root sites"
        )

    return ApplicationSiteCatalog(
        tenant=normalized_tenant,
        project=normalized_project,
        generation=normalized_generation,
        revision=_catalog_revision(
            tenant=normalized_tenant,
            project=normalized_project,
            sites=catalog,
        ),
        sites=catalog,
    )


def build_application_site_catalog(
    *,
    tenant: str,
    project: str,
    application_props: Mapping[str, Mapping[str, Any] | None],
    application_specs: Mapping[str, Mapping[str, Any] | None] | None = None,
    route_prefix: Any = None,
) -> ApplicationSiteCatalog:
    sites: list[ApplicationSite] = []
    for application_id in sorted(application_props):
        site = application_site_from_props(
            application_id=application_id,
            props=application_props.get(application_id),
            application_spec=(application_specs or {}).get(application_id),
        )
        if site is not None:
            sites.append(site)
    _refuse_paths_at_the_control_plane(sites, route_prefix)
    return compile_application_site_catalog(
        tenant=tenant,
        project=project,
        sites=sites,
        route_prefix=route_prefix,
    )


def resolve_application_site(
    sites: Iterable[ApplicationSite],
    *,
    alias: str = "",
    host: str = "",
) -> Optional[ApplicationSite]:
    catalog = compile_application_site_catalog(
        tenant="_compat",
        project="_compat",
        sites=sites,
    )
    return catalog.resolve(alias=alias, host=host)


__all__ = [
    "ApplicationSite",
    "ApplicationSiteCatalog",
    "ApplicationSiteTarget",
    "SITE_AUTH_PLATFORM_SESSION",
    "SITE_AUTH_PUBLIC",
    "SiteHostRefused",
    "SiteRegistryError",
    "application_site_from_props",
    "build_application_site_catalog",
    "compile_application_site_catalog",
    "request_site_host",
    "resolve_application_site",
]
