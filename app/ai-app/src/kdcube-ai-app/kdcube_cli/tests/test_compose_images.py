"""W54: the all-in-one compose stacks run on amd64 and arm64 hosts without emulation.

Every image Compose pulls (a service without ``build:``) must be listed in MULTI_ARCH_IMAGES, which records
the architectures its manifest listed when it was added. Check a new image with
``docker manifest inspect <image>`` (the ``manifests[].platform.architecture`` values) before adding it.
A ``platform:`` pin needs a reason in PLATFORM_PIN_REASONS; without one it forces emulation, and an arm64 Linux
host has none (``exec format error``).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

DOCKER = Path(__file__).resolve().parents[4] / "deployment" / "docker"
COMPOSE_FILES = [DOCKER / "all_in_one_kdcube" / "docker-compose.yaml",
                 DOCKER / "custom-ui-managed-infra" / "docker-compose.yaml"]

# image -> architectures its manifest listed (docker manifest inspect, 2026-12-01)
MULTI_ARCH_IMAGES = {
    "pgvector/pgvector:pg16": {"amd64", "arm64"},
    "redis:latest": {"386", "amd64", "arm", "arm64", "ppc64le", "riscv64", "s390x"},
    "dpage/pgadmin4:9": {"amd64", "arm64"},
    "clamav/clamav-debian:stable": {"amd64", "arm64", "ppc64le"},
}
PLATFORM_PIN_REASONS: dict[str, str] = {}  # "<compose dir>/<service>" -> why it must be pinned


def _pulled(path):
    services = yaml.safe_load(path.read_text())["services"]
    return {name: spec for name, spec in services.items() if "build" not in spec}


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.parent.name)
def test_every_pulled_image_has_amd64_and_arm64(path):
    for name, spec in _pulled(path).items():
        image = spec["image"]
        assert image in MULTI_ARCH_IMAGES, f"{path.parent.name}/{name}: {image} is not checked for arm64"
        assert {"amd64", "arm64"} <= MULTI_ARCH_IMAGES[image], f"{image} lacks amd64 or arm64"


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.parent.name)
def test_no_platform_pin_without_a_reason(path):
    services = yaml.safe_load(path.read_text())["services"]
    for name, spec in services.items():
        if "platform" in spec:
            assert f"{path.parent.name}/{name}" in PLATFORM_PIN_REASONS, (
                f"{path.parent.name}/{name} pins platform {spec['platform']} without a recorded reason")


def test_pgadmin_is_pinned_and_accepts_the_default_login_domain():
    """Trial 3: a current pgadmin rejected admin@kdcube.local ("invalid default email") on a fresh install."""
    pgadmin = yaml.safe_load(COMPOSE_FILES[0].read_text())["services"]["pgadmin"]
    assert not pgadmin["image"].endswith(":latest")
    sample = (DOCKER / "all_in_one_kdcube" / "sample_env" / ".env.postgres.setup").read_text()
    email = next(line.split("=", 1)[1].strip() for line in sample.splitlines()
                 if line.startswith("PGADMIN_DEFAULT_EMAIL="))
    domain_tld = email.rsplit(".", 1)[-1]
    allowed = yaml.safe_load(pgadmin["environment"]["PGADMIN_CONFIG_ALLOW_SPECIAL_EMAIL_DOMAINS"].replace("'", '"'))
    assert domain_tld in allowed
