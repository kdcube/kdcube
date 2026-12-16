# SPDX-License-Identifier: MIT
"""The compose files take an instance's image tag and infrastructure host ports, and render exactly today's
images and ports for a runtime that sets neither."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from kdcube_cli import installer

DOCKER = Path(__file__).resolve().parents[4] / "deployment" / "docker"
ALL_IN_ONE = DOCKER / "all_in_one_kdcube" / "docker-compose.yaml"
CUSTOM_UI = DOCKER / "custom-ui-managed-infra" / "docker-compose.yaml"

_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-((?:[^{}]|\{[^{}]*\})*))?\}")


def _render(value: str, env: dict[str, str]) -> str:
    """Compose's ``${NAME:-default}`` interpolation, with nested defaults, enough for these files' images and ports."""
    previous = None
    while previous != value:
        previous = value
        value = _REFERENCE.sub(lambda match: env.get(match.group(1)) or (match.group(2) or ""), value)
    return value


def _images_and_ports(compose: Path, env: dict[str, str]) -> dict[str, tuple[str, tuple[str, ...]]]:
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    return {name: (_render(str(service.get("image") or ""), env),
                   tuple(_render(str(port), env) for port in service.get("ports") or ()))
            for name, service in services.items()}


# Read from both compose files at e8f943db (before instances had their own keys), with the default service ports
# rendered. A runtime that sets none of the new keys must render exactly this. Since W319 all-in-one binds
# chat-ingress and chat-proc to loopback, as custom-ui already did.
LEGACY_ALL_IN_ONE = {
    "postgres-db": ("pgvector/pgvector:pg16", ("127.0.0.1:5432:5432",)),
    "pgadmin": ("dpage/pgadmin4:9", ("5050:80",)),
    "postgres-setup": ("kdcube-postgres-setup:latest", ()),
    "redis": ("redis:latest", ("127.0.0.1:6379:6379",)),
    "kdcube-secrets": ("kdcube-secrets:latest", ()),
    "clamav": ("clamav/clamav-debian:stable", ("127.0.0.1:3310:3310",)),
    "chat-ingress": ("kdcube-chat-ingress:latest", ("127.0.0.1:8010:8010",)),
    "chat-proc": ("kdcube-chat-proc:latest", ("127.0.0.1:8020:8020",)),
    "metrics": ("kdcube-metrics:latest", ("127.0.0.1:8090:8090",)),
    "web-ui": ("kdcube-web-ui:latest", ()),
    "proxylogin": ("proxylogin:latest", ()),
    "web-proxy": ("kdcube-web-proxy:latest", ("80:80",)),
}
LEGACY_CUSTOM_UI = {
    "postgres-setup": ("kdcube-postgres-setup:latest", ()),
    "clamav": ("clamav/clamav-debian:stable", ("127.0.0.1:3310:3310",)),
    "kdcube-secrets": ("kdcube-secrets:latest", ()),
    "chat-ingress": ("kdcube-chat-ingress:latest", ("127.0.0.1:8010:8010",)),
    "chat-proc": ("kdcube-chat-proc:latest", ("127.0.0.1:8020:8020",)),
    "metrics": ("kdcube-metrics:latest", ("127.0.0.1:8090:8090",)),
    "web-ui": ("kdcube-web-ui:latest", ()),
    "proxylogin": ("proxylogin:latest", ()),
    "web-proxy": ("kdcube-web-proxy:latest", ("80:80", "443:443")),
}


def test_a_runtime_without_instance_keys_renders_todays_images_and_ports():
    assert _images_and_ports(ALL_IN_ONE, {}) == LEGACY_ALL_IN_ONE
    assert _images_and_ports(CUSTOM_UI, {}) == LEGACY_CUSTOM_UI


def test_an_instance_moves_only_the_host_side_and_tags_its_built_images():
    env = {"KDCUBE_IMAGE_TAG": "git-0123456789ab", "KDCUBE_POSTGRES_HOST_PORT": "18032",
           "KDCUBE_REDIS_HOST_PORT": "18079", "KDCUBE_CLAMAV_HOST_PORT": "18033", "KDCUBE_PGADMIN_HOST_PORT": "18050"}
    rendered = _images_and_ports(ALL_IN_ONE, env)
    assert rendered["postgres-db"] == ("pgvector/pgvector:pg16", ("127.0.0.1:18032:5432",))
    assert rendered["redis"][1] == ("127.0.0.1:18079:6379",)
    assert rendered["clamav"][1] == ("127.0.0.1:18033:3310",)
    assert rendered["pgadmin"][1] == ("18050:80",)
    built = [image for image, _ in rendered.values() if image.startswith(("kdcube-", "proxylogin"))]
    assert built and all(image.endswith(":git-0123456789ab") for image in built), built
    # Images the platform does not build keep their upstream tags.
    assert rendered["redis"][0] == "redis:latest"
    assert _images_and_ports(CUSTOM_UI, env)["clamav"][1] == ("127.0.0.1:18033:3310",)


def test_assembly_infra_ports_reach_env_and_a_removed_key_falls_back(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("KDCUBE_POSTGRES_HOST_PORT=18032\nKDCUBE_UI_PORT=80\n", encoding="utf-8")
    env = installer.load_env_file(env_path)
    installer.apply_infra_host_ports(env, {"redis": "18079", "clamav": 18033, "pgadmin": "18050"})
    installer.save_env_file(env)
    text = env_path.read_text(encoding="utf-8")
    assert "KDCUBE_POSTGRES_HOST_PORT" not in text, "ports.postgres is gone, so compose uses 5432 again"
    assert "KDCUBE_REDIS_HOST_PORT=18079" in text
    assert "KDCUBE_CLAMAV_HOST_PORT=18033" in text
    assert "KDCUBE_PGADMIN_HOST_PORT=18050" in text
    assert "KDCUBE_UI_PORT=80" in text
