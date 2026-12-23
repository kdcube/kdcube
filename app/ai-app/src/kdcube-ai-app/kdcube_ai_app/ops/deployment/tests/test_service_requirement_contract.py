import re
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[4]
CONFIG_IMPORTING_REQUIREMENTS = (
    "requirements-chat.txt",
    "requirements-chat-ingress.txt",
    "requirements-chat-processor.txt",
    "requirements-dbdeploy.txt",
    "requirements-metric-service.txt",
)
ALL_SERVICE_REQUIREMENTS = tuple(
    sorted(path.name for path in PROJECT_ROOT.glob("requirements*.txt"))
)


def _requirement(filename: str, distribution: str) -> str:
    lines = (PROJECT_ROOT / filename).read_text(encoding="utf-8").splitlines()
    requirements = [
        line.strip()
        for line in lines
        if line.strip().startswith(distribution)
    ]
    assert len(requirements) == 1, (
        f"{filename} must declare one {distribution} requirement"
    )
    return requirements[0]


def test_shared_config_services_use_the_same_connection_hub_compatibility_floor() -> None:
    requirements = {
        _requirement(filename, "connection-hub")
        for filename in CONFIG_IMPORTING_REQUIREMENTS
    }
    assert len(requirements) == 1, (
        "shared-config service images use different Connection Hub requirements: "
        f"{requirements}"
    )
    # Which release that is changes with every release: only its shape is fixed.
    assert re.fullmatch(r"connection-hub>=\d{4}\.\d{2}\.\d{2}\.\d{4},<\d{4}", requirements.pop())


def test_no_platform_image_installs_the_project_board_package() -> None:
    # The Project Board app carries its own copy of the contracts it serves
    # and no platform code imports `project_board`; its client is installed
    # on each host. An image requirement on it only adds an unused package.
    assert ALL_SERVICE_REQUIREMENTS, "no service requirement files found"
    declaring = [
        filename
        for filename in ALL_SERVICE_REQUIREMENTS
        if any(
            line.strip().startswith("project-board")
            for line in (PROJECT_ROOT / filename).read_text(encoding="utf-8").splitlines()
        )
    ]
    assert declaring == [], f"project-board is still required by {declaring}"


def test_every_fastapi_image_pins_the_same_sse_starlette() -> None:
    # A Project Board source build installs mcp into every image. Where
    # sse-starlette was unpinned the resolver took a release that needs
    # starlette 1.x, fastapi 0.116 refused it, and chat-ingress and the
    # metrics service exited at startup (2026-09-23). Each image that ships
    # fastapi therefore pins sse-starlette to one shared version.
    fastapi_images = [
        filename
        for filename in CONFIG_IMPORTING_REQUIREMENTS
        if any(
            line.strip().startswith("fastapi==")
            for line in (PROJECT_ROOT / filename).read_text(encoding="utf-8").splitlines()
        )
    ]
    assert fastapi_images, "no image declares fastapi"
    pins = {
        filename: _requirement(filename, "sse-starlette")
        for filename in fastapi_images
    }
    assert len(set(pins.values())) == 1, f"sse-starlette pins differ: {pins}"
    assert all("==" in pin for pin in pins.values()), pins
