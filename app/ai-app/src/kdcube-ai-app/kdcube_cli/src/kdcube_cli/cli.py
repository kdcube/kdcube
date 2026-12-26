# SPDX-License-Identifier: MIT
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml
from rich.console import Console
from rich.control import Control
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

from kdcube_cli.compose_project import compose_command, image_tag, instance_name, lock_file_for
from kdcube_cli import installer as installer_mod
from kdcube_cli import bundle_activation
from kdcube_cli.authority_cutover import (
    AuthorityCutoverRuntime,
    configure_authority_parser,
    run_authority_command,
)
from kdcube_cli.banner import print_cli_banner
from kdcube_cli import bundle_config_edit, secret_records
from kdcube_cli import window_lock
from kdcube_cli.bundle_delete_transaction import (
    advance_bundle_delete_transaction,
    begin_bundle_delete_transaction,
    clear_bundle_delete_transaction,
    load_bundle_delete_transaction,
)
from kdcube_cli.control import (
    AmbiguousTargetError,
    ControlEvent,
    ControlEventKind,
    DeploymentTargetRef,
    KDCubeControlError,
    LocalDeploymentTarget,
    LocalInitializationRequest,
    LocalStartRequest,
    LocalStopRequest,
    discover_local_targets,
    resolve_local_workdir,
)
from kdcube_cli.compose_profiles import PROXYLOGIN_PROFILE
from kdcube_cli.compose_source import ComposeSourceError, require_compose_source
from kdcube_cli.descriptor_files import copy_descriptor_file, write_descriptor_text
from kdcube_cli.deployment_provenance import (
    DeploymentProvenanceError,
    collect_running_service_attestation,
    platform_source_identity,
    record_compose_image_receipts,
    write_platform_source_marker,
)
from kdcube_cli.docker_storage import (
    KDCUBE_BUILT_IMAGE_LABEL,
    build_storage_maintenance_commands,
    image_id,
    remove_superseded_image,
)
from kdcube_cli import aws_sm_secrets as aws_sm
from kdcube_cli.export_live_bundles import export_live_bundle_descriptors, resolve_aws_sm_prefix
from kdcube_cli.runtime_secrets_export import (
    RuntimeSecretsExportError,
    export_runtime_secrets_folder,
    nest_values,
    merge_app_secrets,
    merge_user_secrets,
    filter_user_secrets,
    EXCLUDED_USER_PROP_PREFIXES,
    exportable_user_props,
    write_provider_values,
)
from kdcube_cli.host_vault import (
    HostVaultConfigurationError,
    materialize_service_url,
    runtime_compose_environment as host_runtime_compose_environment,
    runtime_secrets_paths,
)
from kdcube_cli.host_vault import (
    config_from_assembly as host_vault_config_from_assembly,
    validate_assembly_for_start as validate_host_vault_assembly_for_start,
)
from kdcube_cli.host_vault_service import host_vault_certificates_report
from kdcube_cli.host_vault_renew import (
    HostVaultRenewError,
    HostVaultRenewResult,
    renew_host_vault_certificates,
)
from kdcube_cli.local_python_packages import (
    clear_local_python_package_sources,
    parse_local_python_package_sources,
    stage_local_python_package_sources,
)
from kdcube_cli.management.errors import ManagementCliError
from kdcube_cli.management.secret_descriptors import (
    load_secret_descriptors,
    validate_existing_secret_descriptor_directory,
)
from kdcube_cli.secrets_backend import backend_status
from kdcube_cli.management.presentation import management_view
from kdcube_cli.secrets_commands import (
    apply_user_props_import,
    apply_secret_descriptor_import,
    delegated_credential_from_input,
    export_bootstrap_values,
    export_secret_descriptor_pair,
    local_management_target,
    run_management_secret_command,
    secret_import_result_view,
)
from kdcube_cli.secrets_activation import (
    ComposeHostVaultActivationRuntime,
    HostVaultActivationError,
    HostVaultActivationResult,
    HostVaultRecoveryResult,
    activate_host_vault,
    recover_host_vault_activation,
)
from kdcube_cli.secrets_migration import (
    ComposeHostVaultDestination,
    HostVaultStageError,
    HostVaultStageResult,
    load_file_secret_inventory,
    stage_file_secrets,
)
from kdcube_cli.secrets_namespace import (
    SecretNamespaceMigrationError,
    migrate_platform_secret_namespace,
)
from kdcube_cli.secrets_prepare import (
    ComposeHostVaultPrepareRuntime,
    HostVaultPrepareError,
    HostVaultPrepareResult,
    prepare_host_vault_shadow,
)
from kdcube_cli.secrets_parser import (
    configure_secrets_parser,
    is_backend_status_command,
    is_host_vault_lifecycle_command,
    is_management_secret_command,
    is_secret_namespace_command,
)
from kdcube_cli.tty_keys import (
    KEY_DOWN,
    KEY_ENTER,
    KEY_EOF,
    KEY_ESCAPE,
    KEY_INTERRUPT,
    KEY_UP,
    read_tty_key,
)

DEFAULT_REPO = "https://github.com/kdcube/kdcube.git"
DEFAULT_DIR = Path.home() / ".kdcube" / "kdcube-ai-app"
DEFAULT_WORKDIR = Path.home() / ".kdcube" / "kdcube-runtime"
DEFAULT_DEFAULTS_FILE = Path.home() / ".kdcube" / "cli-defaults.json"
CLI_LOCK_FILE = Path.home() / ".kdcube" / "cli-lock.json"


def _cli_lock_path(workdir: Path | None = None) -> Path:
    """The CLI lock of the runtime at ``workdir``: an instance's own lock beside its workdir, else the host-wide
    lock that every other runtime shares (compose_project.lock_file_for)."""
    if workdir is None:
        return CLI_LOCK_FILE
    try:
        resolved = Path(workdir).expanduser().resolve()
    except OSError:
        return CLI_LOCK_FILE
    return lock_file_for(resolved / "config" / ".env", resolved, CLI_LOCK_FILE)
DEFAULT_REPO_DIRNAME = "repo"
DOCKER_STATUS_TIMEOUT_SECONDS = 20
DOCKER_CLEAN_TIMEOUT_SECONDS = 120
PLATFORM_DESCRIPTOR_FILENAMES = ("assembly.yaml", "secrets.yaml", "gateway.yaml", "economics.yaml")
STANDARD_INIT_SECRET_PROMPTS: tuple[tuple[str, str], ...] = (
    ("platform.services.openai.api_key", "OpenAI API key"),
    ("platform.services.anthropic.api_key", "Anthropic API key"),
    ("platform.services.git.http_token", "Git HTTPS token"),
)
SECRET_KEY_ALIASES: dict[str, str] = {
    "OPENAI_API_KEY": "platform.services.openai.api_key",
    "ANTHROPIC_API_KEY": "platform.services.anthropic.api_key",
    "GIT_HTTP_TOKEN": "platform.services.git.http_token",
    "BRAVE_API_KEY": "platform.services.brave.api_key",
    "GOOGLE_API_KEY": "platform.services.google.api_key",
    "GEMINI_API_KEY": "platform.services.google.api_key",
    "OPENROUTER_API_KEY": "platform.services.openrouter.api_key",
    "HUGGINGFACE_API_KEY": "platform.services.huggingface.api_key",
    "STRIPE_SECRET_KEY": "platform.services.stripe.secret_key",
    "STRIPE_WEBHOOK_SECRET": "platform.services.stripe.webhook_secret",
}
KDCUBE_REPOS = {
    "kdcube-chat-ingress",
    "kdcube-chat-proc",
    "kdcube-metrics",
    "kdcube-postgres-setup",
    "kdcube-secrets",
    "kdcube-web-ui",
    "kdcube-web-proxy",
    "proxylogin",
    "py-code-exec",
}


class _AmbiguousWorkdirError(Exception):
    def __init__(self, base_workdir: Path, candidates: list[Path]) -> None:
        self.base_workdir = base_workdir
        self.candidates = candidates
        super().__init__(str(base_workdir))


class _NullWriter(io.StringIO):
    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def _cli_quiet_requested(argv: list[str], *, stdout_is_tty: bool | None = None) -> bool:
    if _cli_explicit_quiet_requested(argv):
        return True
    args = list(argv or [])
    if any(arg == "--json" or arg.startswith("--json=") for arg in args):
        return True
    is_tty = sys.stdout.isatty() if stdout_is_tty is None else bool(stdout_is_tty)
    return not is_tty


def _cli_explicit_quiet_requested(argv: list[str]) -> bool:
    raw_env = os.environ.get("KDCUBE_CLI_QUIET", "").strip().lower()
    if raw_env not in {"", "0", "false", "no"}:
        return True
    args = list(argv or [])
    if any(arg in {"-q", "--quiet"} for arg in args):
        return True
    return False


def _print_json(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    sys.stdout.write("\n")
    sys.stdout.flush()


def run(cmd: list[str], cwd: Path | None = None, *, timeout: float | None = None) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, timeout=timeout)


def _docker_output(
    cmd: list[str],
    env: dict[str, str] | None = None,
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> str:
    try:
        return subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        timeout_label = f"{timeout:g}" if timeout is not None else "unknown"
        raise SystemExit(
            f"Docker command timed out after {timeout_label}s: {shlex.join(cmd)}\n"
            "Docker Desktop or the Docker daemon is not responding. This is often caused by "
            "severe disk pressure, a stuck Docker VM, or a daemon lock. Free disk space and/or "
            "restart Docker Desktop, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        stdout = (exc.stdout or "").strip()
        details = "\n".join([line for line in [stdout, stderr] if line])
        raise SystemExit(f"Docker command failed: {' '.join(cmd)}\n{details}") from exc


def _ensure_docker_responsive() -> None:
    _docker_output(
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
    )


def _docker_output_soft(cmd: list[str], *, timeout: float | None = None) -> str | None:
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _docker_run(cmd: list[str], *, timeout: float | None = None) -> None:
    try:
        subprocess.run(cmd, check=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        timeout_label = f"{timeout:g}" if timeout is not None else "unknown"
        raise SystemExit(
            f"Docker command timed out after {timeout_label}s: {shlex.join(cmd)}\n"
            "Docker Desktop or the Docker daemon is not responding. Free disk space and/or "
            "restart Docker Desktop, then retry."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Docker command failed: {' '.join(cmd)} (exit {exc.returncode})") from exc


def _compose_env_from_cmd(cmd: list[str]) -> dict[str, str] | None:
    if "--env-file" not in cmd:
        return None
    idx = cmd.index("--env-file")
    if idx + 1 >= len(cmd):
        return None
    env = os.environ.copy()
    env["COMPOSE_ENV_FILES"] = cmd[idx + 1]
    return env


def _run_compose(console: Console, cmd: list[str], *, cwd: Path) -> None:
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]")
    proc = subprocess.run(cmd, cwd=cwd, env=_compose_env_from_cmd(cmd))
    if proc.returncode != 0:
        raise SystemExit(f"Command failed with exit code {proc.returncode}.")


def _tail_process_text(text: str, *, max_lines: int = 40, max_chars: int = 6000) -> str:
    lines = [line.rstrip() for line in str(text or "").splitlines() if line.rstrip()]
    if max_lines > 0 and len(lines) > max_lines:
        lines = ["... output truncated ...", *lines[-max_lines:]]
    value = "\n".join(lines).strip()
    if max_chars > 0 and len(value) > max_chars:
        return "... output truncated ...\n" + value[-max_chars:]
    return value


def _run_compose_capture(
    console: Console,
    cmd: list[str],
    *,
    cwd: Path,
    label: str,
    verbose: bool = False,
) -> str:
    if verbose:
        console.print(f"[dim]$ {shlex.join(cmd)}[/dim]")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=_compose_env_from_cmd(cmd),
        capture_output=True,
        text=True,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if verbose:
        if stdout:
            console.print(stdout)
        if stderr:
            console.print(stderr)
    if proc.returncode != 0:
        details = _tail_process_text("\n".join([part for part in [stdout, stderr] if part]))
        message = f"{label} failed with exit code {proc.returncode}."
        if details:
            message += f"\n{details}"
        if not verbose:
            message += "\nRerun with --verbose to see the raw docker compose command and full proc output."
        raise SystemExit(message)
    return stdout


def _run_compose_optional(console: Console, cmd: list[str], *, cwd: Path, label: str) -> bool:
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]")
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=_compose_env_from_cmd(cmd))
    if proc.stdout:
        console.print(proc.stdout.strip())
    if proc.stderr:
        console.print(proc.stderr.strip())
    if proc.returncode != 0:
        console.print(f"[yellow]{label} (exit {proc.returncode}).[/yellow]")
        return False
    return True


def _compose_logs_dir_from_env(env_file: Path, fallback_workdir: Path) -> Path:
    try:
        env_main = installer_mod.load_env_file(env_file)
        value = str(env_main.entries.get("KDCUBE_LOGS_DIR", (None, None))[1] or "").strip()
        if value:
            return Path(value).expanduser().resolve()
    except Exception:
        pass
    return fallback_workdir / "logs"


def stop_compose_stack(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    remove_volumes: bool = False,
) -> None:
    target = LocalDeploymentTarget(
        DeploymentTargetRef.local(workdir),
        repo_root=repo_root,
        lock_file=_cli_lock_path(workdir),
        stream_process_output=True,
    )
    try:
        target.stop(
            LocalStopRequest(remove_volumes=remove_volumes),
            event_sink=_control_event_renderer(console),
        )
    except KDCubeControlError as exc:
        raise SystemExit(exc.summary) from exc
    console.print("[green]Docker compose stopped.[/green]")
    console.print(f"[dim]Workdir:[/dim] {workdir}")
    if not remove_volumes:
        console.print("[dim]Host data under the workdir was preserved.[/dim]")


def start_compose_stack(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    build: bool = False,
    docker_maintenance: bool = True,
) -> None:
    maintain = build and docker_maintenance
    target = LocalDeploymentTarget(
        DeploymentTargetRef.local(workdir),
        repo_root=repo_root,
        lock_file=_cli_lock_path(workdir),
        stream_process_output=True,
    )
    if maintain:
        _maintain_docker_build_storage(console, phase="before")
    try:
        result = target.start(
            LocalStartRequest(build=build),
            event_sink=_control_event_renderer(console),
        )
    except KDCubeControlError as exc:
        raise SystemExit(exc.summary) from exc
    finally:
        if maintain:
            _maintain_docker_build_storage(console, phase="after")
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = ctx.config_dir / ".env"
    # An instance's images carry its platform source's tag, so when another instance on the same source built them
    # (this start had nothing to build), the receipt still names the right source.
    if build or instance_name(env_file):
        try:
            record_compose_image_receipts(
                workdir=workdir,
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                repo_root=repo_root,
                running_only=True,
            )
        except DeploymentProvenanceError as exc:
            raise SystemExit(
                f"Docker started the rebuilt stack, but its deployment source receipt failed: {exc}"
            ) from exc
    console.print("[green]Docker compose started.[/green]")
    console.print("Open the UI:")
    console.print(f"  [link={result.url}]{result.url}[/link]")


def prepare_host_vault_secrets(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    dry_run: bool,
    json_output: bool,
    wait_seconds: float,
) -> HostVaultPrepareResult:
    config_dir = workdir / "config"
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    try:
        vault_config = validate_host_vault_assembly_for_start(
            assembly,
            workdir=workdir,
        )
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Host-vault preparation preflight failed: {exc}") from exc
    if not vault_config.enabled:
        raise SystemExit(
            "Host-vault preparation requires secrets.service.backend 'host-vault'."
        )
    if vault_config.provider != "secrets-file":
        raise SystemExit(
            "Host-vault preparation requires secrets.provider 'secrets-file'; "
            "activation owns the later provider switch."
        )

    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = config_dir / ".env"
    if not env_file.is_file():
        raise SystemExit(f"Compose env file not found: {env_file}")
    _ensure_docker_responsive()
    try:
        result = prepare_host_vault_shadow(
            config_dir=config_dir,
            config=vault_config,
            runtime=ComposeHostVaultPrepareRuntime(
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                timeout_seconds=wait_seconds,
            ),
            dry_run=dry_run,
        )
    except HostVaultPrepareError as exc:
        raise SystemExit(str(exc)) from exc

    if json_output:
        _print_json(result.to_dict())
        return result
    if dry_run:
        console.print("[green]Host-vault shadow preparation preflight passed.[/green]")
        console.print(
            f"[dim]Generated configuration change required:[/dim] "
            f"{'yes' if result.config_changed else 'no'}  "
            "[dim]Runtime changed:[/dim] no"
        )
        return result
    console.print("[green]Host-vault shadow broker prepared and healthy.[/green]")
    console.print(
        "[dim]secrets-file remains authoritative; chat consumers were not restarted "
        "and no secret value was copied.[/dim]"
    )
    return result


def stage_host_vault_secrets(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    dry_run: bool,
    json_output: bool,
) -> HostVaultStageResult:
    config_dir = workdir / "config"
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    try:
        vault_config = validate_host_vault_assembly_for_start(
            assembly,
            workdir=workdir,
        )
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Host-vault staging preflight failed: {exc}") from exc
    if not vault_config.enabled:
        raise SystemExit(
            "Host-vault staging requires secrets.service.backend 'host-vault'."
        )
    if vault_config.provider != "secrets-file":
        raise SystemExit(
            "Host-vault staging requires secrets.provider 'secrets-file'; "
            "the source must remain authoritative during the copy."
        )

    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = config_dir / ".env"
    if not env_file.is_file():
        raise SystemExit(f"Compose env file not found: {env_file}")
    _ensure_docker_responsive()
    try:
        inventory = load_file_secret_inventory(
            config_dir,
            is_placeholder=installer_mod.is_placeholder,
        )
        destination = ComposeHostVaultDestination(
            docker_dir=ctx.docker_dir,
            env_file=env_file,
            environment=installer_mod.compose_env(env_file),
        )
        result = stage_file_secrets(inventory, destination, dry_run=dry_run)
    except HostVaultStageError as exc:
        raise SystemExit(str(exc)) from exc

    if json_output:
        _print_json(result.to_dict())
        return result
    verb = "Would create" if dry_run else "Created"
    affected = result.would_create if dry_run else result.created
    console.print("[green]Host-vault shadow stage verified.[/green]")
    console.print(
        f"[dim]Discovered:[/dim] {result.discovered}  "
        f"[dim]{verb}:[/dim] {affected}  "
        f"[dim]Already matched:[/dim] {result.already_matched}  "
        f"[dim]Skipped placeholders:[/dim] {result.skipped_placeholders}"
    )
    console.print(
        "[dim]secrets-file remains authoritative; no source value was deleted "
        "and the provider was not changed.[/dim]"
    )
    return result


def activate_host_vault_secrets(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    dry_run: bool,
    json_output: bool,
    wait_seconds: float,
) -> HostVaultActivationResult:
    config_dir = workdir / "config"
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    try:
        vault_config = validate_host_vault_assembly_for_start(
            assembly,
            workdir=workdir,
        )
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Host-vault activation preflight failed: {exc}") from exc
    if not vault_config.enabled:
        raise SystemExit(
            "Host-vault activation requires secrets.service.backend 'host-vault'."
        )

    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = config_dir / ".env"
    if not env_file.is_file():
        raise SystemExit(f"Compose env file not found: {env_file}")
    _ensure_docker_responsive()
    try:
        result = activate_host_vault(
            config_dir=config_dir,
            destination=ComposeHostVaultDestination(
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                environment=installer_mod.compose_env(env_file),
            ),
            runtime=ComposeHostVaultActivationRuntime(
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                timeout_seconds=wait_seconds,
            ),
            dry_run=dry_run,
        )
    except HostVaultActivationError as exc:
        raise SystemExit(str(exc)) from exc

    if json_output:
        _print_json(result.to_dict())
        return result
    if dry_run:
        console.print("[green]Host-vault activation preflight passed.[/green]")
        console.print(
            f"[dim]Verified staged values:[/dim] {result.discovered}  "
            "[dim]Runtime changed:[/dim] no"
        )
        return result
    if result.activated:
        console.print("[green]Host-vault provider activated and verified.[/green]")
        console.print(
            f"[dim]Verified staged values:[/dim] {result.discovered}  "
            f"[dim]Consumers:[/dim] {', '.join(result.verified_consumers)}"
        )
        console.print(
            "[dim]Plaintext source files were retained. Provider-secret writes now use "
            "the host vault.[/dim]"
        )
    else:
        console.print("[dim]The host-vault provider is already active.[/dim]")
    return result


def recover_host_vault_secrets(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    json_output: bool,
    wait_seconds: float,
) -> HostVaultRecoveryResult:
    config_dir = workdir / "config"
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = config_dir / ".env"
    if not env_file.is_file():
        raise SystemExit(f"Compose env file not found: {env_file}")
    _ensure_docker_responsive()
    try:
        result = recover_host_vault_activation(
            config_dir=config_dir,
            runtime=ComposeHostVaultActivationRuntime(
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                timeout_seconds=wait_seconds,
            ),
        )
    except HostVaultActivationError as exc:
        raise SystemExit(str(exc)) from exc

    if json_output:
        _print_json(result.to_dict())
        return result
    if result.recovered:
        console.print("[green]Interrupted host-vault activation recovered.[/green]")
        console.print(
            "[dim]Provider:[/dim] secrets-file  "
            "[dim]Backend:[/dim] ephemeral  "
            f"[dim]Consumers:[/dim] {', '.join(result.verified_consumers)}"
        )
        console.print(
            "[dim]The plaintext source remains authoritative. Configure shadow mode, "
            "stage, and activate again when ready.[/dim]"
        )
    else:
        console.print("[dim]No interrupted host-vault activation is pending.[/dim]")
    return result


def _print_certificate_rows(console: Console, rows: list[dict]) -> None:
    for row in rows:
        state = str(row.get("state") or "")
        style = {"ok": "green", "expiring": "yellow", "expired": "red"}.get(state, "dim")
        days = row.get("days_left")
        when = f"{row.get('not_after')} ({days} days)" if row.get("not_after") else str(row.get("detail") or "")
        console.print(
            f"  {row.get('name')}: [{style}]{state}[/{style}]  {when}  [dim]{row.get('path') or ''}[/dim]",
            highlight=False,
        )


def renew_host_vault_certificates_cli(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    dry_run: bool,
    json_output: bool,
    days: int,
    vault_home: str = "",
    vault_python: str = "",
) -> HostVaultRenewResult:
    config_dir = workdir / "config"
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    try:
        vault_config = host_vault_config_from_assembly(assembly)
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Host-vault renewal preflight failed: {exc}") from exc
    ctx = _build_paths_for_repo(repo_root, workdir)
    try:
        result = renew_host_vault_certificates(
            vault_config,
            assembly,
            workdir=workdir,
            ai_app_root=ctx.ai_app_root,
            days=days,
            dry_run=dry_run,
            vault_home=Path(vault_home) if vault_home else None,
            vault_python=Path(vault_python) if vault_python else None,
        )
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Host-vault renewal preflight failed: {exc}") from exc
    except HostVaultRenewError as exc:
        if exc.result is not None and json_output:
            _print_json({**exc.result.to_dict(), "error": str(exc)})
        elif exc.result is not None:
            for step in exc.result.next_steps:
                console.print(f"[yellow]Next:[/yellow] {step}", highlight=False)
        raise SystemExit(f"Host-vault renewal failed: {exc}") from exc

    if json_output:
        _print_json(result.to_dict())
        return result
    payload = result.to_dict()
    if dry_run:
        console.print("[green]Host-vault certificates[/green] [dim](dry run; nothing changed)[/dim]")
        _print_certificate_rows(console, payload["certificates_before"])
        console.print("Would:")
        for item in result.planned:
            console.print(f"  - {item}", highlight=False)
        return result
    console.print("[green]Host-vault certificates renewed.[/green]")
    _print_certificate_rows(console, payload["certificates_after"])
    vault = result.vault or {}
    if vault.get("state") in {"restarted", "started"}:
        console.print(f"[dim]Host vault restarted (pid {vault.get('pid')}) on {vault.get('address')}.[/dim]")
    for step in result.next_steps:
        console.print(f"[yellow]Next:[/yellow] {step}", highlight=False)
    return result


def _control_event_renderer(console: Console):
    def _render(event: ControlEvent) -> None:
        if event.kind == ControlEventKind.COMMAND:
            console.print(f"[dim]{event.message}[/dim]")
        elif event.kind == ControlEventKind.WARNING:
            console.print(event.message, style="yellow", markup=False, highlight=False)
        elif event.kind == ControlEventKind.ERROR:
            console.print(event.message, style="bold red", markup=False, highlight=False)
        else:
            console.print(event.message)

    return _render


def _docker_status_output(command: list[str]) -> str | None:
    return _docker_output_soft(command, timeout=DOCKER_CLEAN_TIMEOUT_SECONDS)


def _remove_superseded_exec_image(console: Console, exec_image: str, previous_id: str | None) -> None:
    """Remove the code-execution image the build just replaced (``remove_superseded_image``)."""
    removed = remove_superseded_image(exec_image, previous_id, docker_output=_docker_status_output)
    if removed:
        console.print(f"[dim]Removed the superseded {exec_image.split(':', 1)[0]} image {removed.split(':')[-1][:12]}.[/dim]")


def _maintain_docker_build_storage(console: Console, *, phase: str) -> None:
    builder_help = _docker_output_soft(
        ["docker", "builder", "prune", "--help"],
        timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
    )
    console.print(f"[dim]Docker storage maintenance ({phase} build)...[/dim]")
    for command in build_storage_maintenance_commands(builder_help or ""):
        try:
            output = _docker_output(
                list(command),
                timeout=DOCKER_CLEAN_TIMEOUT_SECONDS,
            )
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            if lines:
                console.print(f"[dim]{lines[-1]}[/dim]")
        except SystemExit as exc:
            console.print(
                f"[yellow]Docker storage maintenance could not run "
                f"`{shlex.join(command)}`: {exc}[/yellow]"
            )


def _reclaim_replaced_images(console: Console) -> None:
    """Prune the dangling images KDCube built, after a swap released the replaced ones.

    Image-only and label-scoped (``build_storage_maintenance_commands`` without the
    build cache). Never raises: a failed prune leaves disk to the next build and
    never keeps the stack from starting.
    """
    try:
        commands = build_storage_maintenance_commands("", include_build_cache=False)
    except Exception as exc:
        console.print(f"[yellow]Could not plan the image cleanup after the swap: {exc}[/yellow]")
        return
    console.print("[dim]Reclaiming the images the swap replaced...[/dim]")
    for command in commands:
        try:
            output = _docker_output(list(command), timeout=DOCKER_CLEAN_TIMEOUT_SECONDS)
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            if lines:
                console.print(f"[dim]{lines[-1]}[/dim]")
        except (SystemExit, Exception) as exc:
            console.print(
                f"[yellow]Image cleanup could not run `{shlex.join(command)}`: {exc}[/yellow]"
            )


class ImageReceiptError(SystemExit):
    """The images were built; only their deployment source receipt failed.

    A refresh that stopped the stack still starts it on those images, then
    reports this (operator, 2026-09-26: a receipt check must never leave the
    runtime down).
    """


def _build_and_restart(
    console: Console,
    *,
    build: Callable[[], None] | None,
    start: Callable[[], None] | None,
    workdir: Path,
    stop: Callable[[], None] | None = None,
    reclaim: Callable[[], None] | None = None,
) -> None:
    """The tail of ``kdcube refresh``: build (optional), stop, then start the stack.

    The images are built while the running stack keeps serving; the stack is
    stopped only after the build, so the outage is the swap alone, not the
    whole build. A build that fails leaves the running containers untouched.

    The build's own cleanup runs while the old containers still use the images
    it replaced, so those survive it. ``reclaim`` runs after the stop, once the
    images were built (a receipt failure included), and before the start; it
    must not raise.

    A receipt failure after a successful build never leaves the stack down: it
    is stopped and started on the images just built, and the receipt failure
    is raised after that (operator, 2026-09-26: a refresh left the whole stack
    down on a proxylogin receipt).
    """

    receipt_failure: ImageReceiptError | None = None
    if build is not None:
        try:
            build()
        except ImageReceiptError as exc:
            receipt_failure = exc
            console.print(f"[yellow]{exc}[/yellow]")
    if stop is not None:
        try:
            stop()
        except SystemExit as exc:
            if receipt_failure is None:
                raise
            raise SystemExit(f"{receipt_failure} Stopping the stack for the swap then failed: {exc}") from exc
    if build is not None and reclaim is not None:
        reclaim()
    if start is not None:
        if receipt_failure is not None:
            console.print("[yellow]Refresh: starting the stack on the images just built.[/yellow]")
        try:
            start()
        except SystemExit as exc:
            if receipt_failure is None:
                raise
            # Name both: the start failed after the receipt had failed.
            raise SystemExit(f"{receipt_failure} Starting the stack then failed too: {exc}") from exc
    else:
        console.print(
            "[dim]Refresh: --no-restart set; not starting the stack. "
            f"Run `kdcube start --workdir {workdir}` when ready.[/dim]"
        )
    if receipt_failure is not None:
        raise SystemExit(
            f"{receipt_failure} "
            + ("The stack was started on the new images." if start is not None else "The stack was not started (--no-restart).")
        )


def build_compose_images(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    stack_not_started_note: bool = True,
) -> None:
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_file = ctx.config_dir / ".env"
    if not env_file.exists():
        raise SystemExit(
            f"Compose env file not found: {env_file}.\n"
            "Initialize the workdir before building images:\n"
            "  kdcube init --build"
        )
    _ensure_docker_responsive()

    env_main = installer_mod.load_env_file(env_file)
    missing = installer_mod.missing_build_keys(env_main)
    if missing:
        details = "\n".join(f"  - {key}" for key in missing)
        raise SystemExit(
            "Cannot build images; missing required build settings in .env:\n"
            f"{details}\n"
            "Fix the staged runtime env or rerun init with a complete descriptor set."
        )

    ui_image_override = env_main.entries.get("KDCUBE_UI_IMAGE", (None, None))[1]
    build_services = [
        "chat-ingress",
        "chat-proc",
        "metrics",
        "web-proxy",
        "postgres-setup",
        "kdcube-secrets",
    ]
    if ctx.docker_dir.name == "custom-ui-managed-infra":
        build_services.append("proxylogin")
    if not (ui_image_override and not installer_mod.is_placeholder(ui_image_override)):
        build_services.append("web-ui")

    _maintain_docker_build_storage(console, phase="before")
    exec_image = f"py-code-exec:{image_tag(env_file)}"
    previous_exec_image_id = image_id(exec_image, docker_output=_docker_status_output)
    try:
        _run_compose(
            console,
            [*compose_command(env_file), "build", *build_services],
            cwd=ctx.docker_dir,
        )
        _run_compose(
            console,
            ["docker", "build", "--progress=plain", "--label", KDCUBE_BUILT_IMAGE_LABEL, "-t", exec_image,
             "-f", "Dockerfile_Exec", "../../.."],
            cwd=ctx.docker_dir,
        )
        _remove_superseded_exec_image(console, exec_image, previous_exec_image_id)
        try:
            record_compose_image_receipts(
                workdir=workdir,
                docker_dir=ctx.docker_dir,
                env_file=env_file,
                repo_root=repo_root,
                services=build_services,
                extra_images={"py-code-exec": f"py-code-exec:{image_tag(env_file)}"},
                # proxylogin sits behind its compose profile: without it,
                # `compose config` leaves the service out and the receipt
                # finds no image reference for a service it just built.
                profile_args=(
                    ("--profile", PROXYLOGIN_PROFILE) if "proxylogin" in build_services else ()
                ),
            )
        except DeploymentProvenanceError as exc:
            raise ImageReceiptError(
                f"Docker images were built, but their deployment source receipt failed: {exc}"
            ) from exc
    finally:
        _maintain_docker_build_storage(console, phase="after")
    console.print(
        "[green]Docker images built. The stack was not started.[/green]"
        if stack_not_started_note
        else "[green]Docker images built.[/green]"
    )


def clean_docker_images(console: Console) -> None:
    console.print("[bold]Cleaning Docker cache and unused KDCube images...[/bold]")
    try:
        _ensure_docker_responsive()
        # Remove dangling images + build cache
        _docker_run(["docker", "image", "prune", "-f"], timeout=DOCKER_CLEAN_TIMEOUT_SECONDS)
        _docker_run(["docker", "builder", "prune", "-f"], timeout=DOCKER_CLEAN_TIMEOUT_SECONDS)

        used_refs: set[str] = set()
        out = _docker_output_soft(
            ["docker", "ps", "-a", "--format", "{{.ImageID}}"],
            timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
        )
        if out is None:
            out = _docker_output(
                ["docker", "ps", "-a", "--format", "{{.Image}}"],
                timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
            )
        for line in out.splitlines():
            value = line.strip()
            if value:
                used_refs.add(value)

        images = _docker_output(
            ["docker", "image", "ls", "--no-trunc", "--format", "{{.ID}} {{.Repository}} {{.Tag}}"],
            timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
        ).splitlines()

        to_remove: list[str] = []
        for line in images:
            parts = line.split(" ", 2)
            if len(parts) != 3:
                continue
            image_id, repo, tag = parts
            if tag == "<none>":
                continue
            if repo.startswith("kdcube/"):
                pass
            elif repo in KDCUBE_REPOS or repo.startswith("kdcube-"):
                pass
            else:
                continue
            if image_id in used_refs or f"{repo}:{tag}" in used_refs:
                continue
            to_remove.append(f"{repo}:{tag}")

        if to_remove:
            console.print("[dim]Removing old KDCube image tags:[/dim]")
            for ref in to_remove:
                console.print(f"  {ref}")
            try:
                subprocess.run(["docker", "rmi", *to_remove], check=False, timeout=DOCKER_CLEAN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                raise SystemExit(
                    f"Docker command timed out after {DOCKER_CLEAN_TIMEOUT_SECONDS}s: "
                    f"docker rmi <{len(to_remove)} image tags>\n"
                    "Docker Desktop or the Docker daemon is not responding. Free disk space and/or "
                    "restart Docker Desktop, then retry."
                ) from exc
        else:
            console.print("[dim]No old KDCube image tags to remove.[/dim]")
    except FileNotFoundError:
        raise SystemExit("Docker not found. Please install Docker and retry.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Docker cleanup failed with exit code {exc.returncode}.") from exc


def _build_paths_for_repo(repo_root: Path, workdir: Path) -> installer_mod.PathsContext:
    workdir = _resolve_cli_workdir(workdir)
    ai_app_root = repo_root / "app/ai-app"
    if not (ai_app_root / "deployment/docker/all_in_one_kdcube/docker-compose.yaml").exists():
        raise SystemExit(f"Could not find deployment/docker/all_in_one_kdcube under {ai_app_root}")
    lib_root = ai_app_root / "src/kdcube-ai-app"
    if not (lib_root / "kdcube_ai_app").exists():
        raise SystemExit(f"Could not locate kdcube_ai_app under {lib_root}")
    config_dir = workdir / "config"
    compose_mode = "all-in-one"
    env_main_path = config_dir / ".env"
    if env_main_path.exists():
        env_main = installer_mod.load_env_file(env_main_path)
        compose_mode_raw = env_main.entries.get("KDCUBE_COMPOSE_MODE", (None, None))[1]
        if _strip_env_value(compose_mode_raw) == "custom-ui-managed-infra":
            compose_mode = "custom-ui-managed-infra"
    if compose_mode == "custom-ui-managed-infra":
        docker_dir = ai_app_root / "deployment/docker/custom-ui-managed-infra"
    else:
        docker_dir = ai_app_root / "deployment/docker/all_in_one_kdcube"
    return installer_mod.PathsContext(
        lib_root=lib_root,
        ai_app_root=ai_app_root,
        docker_dir=docker_dir,
        sample_env_dir=docker_dir / "sample_env",
        workdir=workdir,
        config_dir=config_dir,
        data_dir=workdir / "data",
    )


def _runtime_env_exists(workdir: Path) -> bool:
    return (workdir / "config" / ".env").exists()


def _runtime_candidates(base_workdir: Path) -> list[Path]:
    return [
        target.workdir
        for target in discover_local_targets(base_workdir)
        if target.workdir is not None
    ]


def _descriptor_context_hint(
    *,
    descriptors_location: Path | None = None,
    assembly_path: Path | None = None,
) -> tuple[str | None, str | None]:
    source: Path | None = None
    if descriptors_location is not None:
        source = descriptors_location / "assembly.yaml"
    elif assembly_path is not None:
        source = assembly_path
    assembly = installer_mod.load_release_descriptor_soft(source)
    return installer_mod.descriptor_context_from_assembly(assembly)


def _resolve_cli_workdir(
    workdir: Path,
    *,
    descriptors_location: Path | None = None,
    assembly_path: Path | None = None,
    tenant: str | None = None,
    project: str | None = None,
) -> Path:
    try:
        return resolve_local_workdir(
            workdir,
            descriptor_source=descriptors_location,
            assembly_path=assembly_path,
            tenant=tenant,
            project=project,
        )
    except AmbiguousTargetError as exc:
        raise _AmbiguousWorkdirError(
            Path(exc.target_id),
            [Path(candidate) for candidate in exc.candidates],
        ) from exc


def _is_git_repo(path: Path) -> bool:
    return installer_mod.is_git_repo(path)


def _is_platform_source_tree(path: Path) -> bool:
    return (
        path.exists()
        and (path / "app" / "ai-app").is_dir()
        and (path / "app" / "ai-app" / "deployment").is_dir()
    )


def _default_repo_path_for_workdir(workdir: Path) -> Path:
    return workdir / DEFAULT_REPO_DIRNAME


def _read_install_meta_raw(workdir: Path) -> dict | None:
    meta_path = workdir / "config" / "install-meta.json"
    if not meta_path.exists():
        return None
    try:
        return json.loads(meta_path.read_text())
    except Exception:
        return None


def _resolve_namespaced_runtime_target(
    *,
    workdir_arg: str,
    workdir_base_arg: str,
    tenant_arg: str,
    project_arg: str,
    cli_defaults: dict,
    prefer_existing: bool = False,
) -> tuple[Path, str, str]:
    """Resolve the fully-qualified namespaced runtime path for ``init`` /
    ``refresh``.

    Returns ``(resolved_runtime_path, tenant, project)``. Raises
    ``SystemExit`` with a clear message on bad flag combinations.

    Resolution precedence (each flag has exactly one meaning):

    1. ``--workdir <full>``: use as the namespaced runtime path. The trailing
       segment must contain ``__``. If ``--tenant`` / ``--project`` are also
       given they must match the trailing segment.
    2. ``--workdir-base <B> --tenant T --project P``: compose under ``<B>``.
       Mutually exclusive with ``--workdir``.
    3. ``--tenant T --project P`` (no --workdir / --workdir-base): compose
       under ``$DEFAULT_WORKDIR`` (the platform-wide default base
       ``~/.kdcube/kdcube-runtime``).
    4. ``cli_defaults["default_workdir"]`` (must be a full namespaced path):
       use as the namespaced runtime path.

    No other resolution path is considered. ``cli_defaults["default_workdir"]``
    is **never** treated as a base; use the bare ``--tenant``/``--project``
    form for that.

    Naming convention when composing from ``--tenant`` / ``--project``:

    - The directory is named **literally** ``<tenant>__<project>`` (preserves
      hyphens, dots, mixed case — anything filesystem-safe). This matches the
      tenant/project the user typed.
    - If ``prefer_existing=True`` (used by ``refresh``) and the literal path
      is not an initialized runtime, the resolver also tries the
      ``safe_workspace_name``-normalized form (``demo-tenant`` →
      ``demo_tenant``) for backward compatibility with older workdirs created
      via that path. The literal form wins if both are initialized.
    """
    workdir_arg = (workdir_arg or "").strip()
    workdir_base_arg = (workdir_base_arg or "").strip()
    tenant_arg = (tenant_arg or "").strip()
    project_arg = (project_arg or "").strip()

    if workdir_arg and workdir_base_arg:
        raise SystemExit(
            "Choose either --workdir <full-path> OR --workdir-base <base> + "
            "--tenant + --project. They are mutually exclusive."
        )

    def _compose_namespaced(base: Path, t: str, p: str) -> Path:
        """Primary form: literal `<base>/<tenant>__<project>`."""
        return (base / f"{t}__{p}").resolve()

    def _compose_namespaced_safe(base: Path, t: str, p: str) -> Path:
        """Fallback form: safe-normalized via workspace_runtime_dir."""
        return installer_mod.workspace_runtime_dir(base, t, p).resolve()

    def _pick_target(base: Path, t: str, p: str) -> Path:
        """Return the namespaced runtime path. If ``prefer_existing`` is set
        and the literal form is not an initialized runtime, fall back to the
        safe-normalized form when *that* one is initialized.
        """
        literal = _compose_namespaced(base, t, p)
        if not prefer_existing:
            return literal
        if _read_install_meta_raw(literal) is not None:
            return literal
        safe = _compose_namespaced_safe(base, t, p)
        if safe != literal and _read_install_meta_raw(safe) is not None:
            return safe
        return literal

    # Shape 2: --workdir-base + tenant + project
    if workdir_base_arg:
        if not (tenant_arg and project_arg):
            raise SystemExit(
                "--workdir-base requires both --tenant and --project to compose "
                "the namespaced runtime path."
            )
        base = Path(os.path.expanduser(workdir_base_arg)).resolve()
        return _pick_target(base, tenant_arg, project_arg), tenant_arg, project_arg

    # Shape 1: --workdir <full>
    if workdir_arg:
        resolved = Path(os.path.expanduser(workdir_arg)).resolve()
        name = resolved.name
        if "__" not in name:
            raise SystemExit(
                f"--workdir must be a fully-qualified namespaced runtime "
                f"(its name must contain '__'): {resolved}\n"
                "Either pass `--workdir <base>/<tenant>__<project>` directly, "
                "use `--workdir-base <base> --tenant T --project P` to have the "
                "CLI compose the namespaced path, or pass `--tenant T --project P` "
                "alone to compose under the platform default base "
                f"({DEFAULT_WORKDIR})."
            )
        ns_t, ns_p = name.split("__", 1)
        if tenant_arg and tenant_arg != ns_t:
            raise SystemExit(
                f"--tenant '{tenant_arg}' disagrees with the trailing segment "
                f"of --workdir ('{ns_t}__{ns_p}'). Either remove --tenant or use "
                "--workdir-base + --tenant + --project."
            )
        if project_arg and project_arg != ns_p:
            raise SystemExit(
                f"--project '{project_arg}' disagrees with the trailing segment "
                f"of --workdir ('{ns_t}__{ns_p}'). Either remove --project or use "
                "--workdir-base + --tenant + --project."
            )
        return resolved, ns_t, ns_p

    # Shape 3: bare --tenant + --project, default base.
    if tenant_arg and project_arg:
        base = Path(DEFAULT_WORKDIR).expanduser().resolve()
        return _pick_target(base, tenant_arg, project_arg), tenant_arg, project_arg

    # Shape 4: cli_defaults["default_workdir"] (must be fully-qualified).
    default_workdir = str(cli_defaults.get("default_workdir", "") or "").strip()
    if default_workdir:
        resolved = Path(os.path.expanduser(default_workdir)).resolve()
        name = resolved.name
        if "__" not in name:
            raise SystemExit(
                f"cli_defaults.default_workdir is not a fully-qualified namespaced "
                f"runtime (its name must contain '__'): {resolved}\n"
                "Either reset it with `kdcube defaults --default-workdir <full-path>`, "
                "or invoke this command with --tenant T --project P to compose under "
                f"the platform default base ({DEFAULT_WORKDIR})."
            )
        ns_t, ns_p = name.split("__", 1)
        return resolved, ns_t, ns_p

    raise SystemExit(
        "No target workdir specified.\n"
        "Pass one of:\n"
        "  --tenant T --project P                            # primary form; "
        f"composes under {DEFAULT_WORKDIR}\n"
        "  --workdir-base <base> --tenant T --project P      # compose under <base>\n"
        "  --workdir <full-path>                             # explicit namespaced runtime\n"
        "or configure cli_defaults via:\n"
        "  kdcube defaults --default-workdir <full-path>"
    )


def _init_interactive_mode(
    *,
    explicit_interactive: bool,
    explicit_noninteractive: bool,
    stdin_is_tty: bool | None = None,
    stdout_is_tty: bool | None = None,
) -> bool:
    """Select the init prompt mode without making automation interactive."""
    if explicit_interactive and explicit_noninteractive:
        raise SystemExit("Choose only one of --interactive or --non-interactive.")
    if explicit_interactive:
        return True
    if explicit_noninteractive:
        return False
    stdin_tty = sys.stdin.isatty() if stdin_is_tty is None else bool(stdin_is_tty)
    stdout_tty = sys.stdout.isatty() if stdout_is_tty is None else bool(stdout_is_tty)
    return stdin_tty and stdout_tty


def _collect_init_target_inputs(
    console: Console,
    *,
    interactive: bool,
    workdir_arg: str,
    workdir_base_arg: str,
    tenant_arg: str,
    project_arg: str,
    cli_defaults: dict,
) -> tuple[str, str]:
    """Collect only target fields that cannot be derived from another input."""
    tenant = str(tenant_arg or "").strip()
    project = str(project_arg or "").strip()
    if not interactive or str(workdir_arg or "").strip():
        return tenant, project

    # A fully qualified CLI default already identifies the target. Bare init
    # should respect it rather than asking for a second namespace.
    if (
        not str(workdir_base_arg or "").strip()
        and not tenant
        and not project
        and str(cli_defaults.get("default_workdir", "") or "").strip()
    ):
        return tenant, project

    if not tenant:
        tenant = installer_mod.ask(
            console,
            "Tenant ID",
            default=str(cli_defaults.get("default_tenant", "") or "default"),
        ).strip()
    if not project:
        project = installer_mod.ask(
            console,
            "Project name",
            default=str(cli_defaults.get("default_project", "") or "default"),
        ).strip()
    return tenant, project


def _collect_default_init_auth_type(
    console: Console,
    *,
    interactive: bool,
    explicit_auth_type: str,
    descriptor_auth_type: str,
) -> str:
    """Collect the auth method for the shipped first-run descriptor set."""
    explicit = str(explicit_auth_type or "").strip().lower()
    if explicit or not interactive:
        return explicit

    choices = [
        ("Google login (recommended)", "bundle"),
        ("SimpleIDP development login", "simple"),
        ("Amazon Cognito", "cognito"),
    ]
    default_type = str(descriptor_auth_type or "").strip().lower()
    if default_type not in {value for _, value in choices}:
        default_type = "bundle"
    labels = [label for label, _ in choices]
    default_index = next(
        index for index, (_, value) in enumerate(choices) if value == default_type
    )
    selected = installer_mod.select_option(
        console,
        "Authentication method",
        options=labels,
        default_index=default_index,
    )
    return next(value for label, value in choices if label == selected)


def _repo_path_from_install_meta(workdir: Path) -> Path | None:
    meta = _read_install_meta_raw(workdir)
    if not isinstance(meta, dict):
        return None
    raw = str(meta.get("repo_root") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    return path if (_is_git_repo(path) or _is_platform_source_tree(path)) else None


def _record_install_meta_repo_root(console: Console, workdir: Path, source: Path) -> bool:
    """Record the platform source a refresh was given as ``install-meta.json`` ``repo_root``.

    ``kdcube info`` attests the running images against ``repo_root``. A refresh from another
    source (a clean export or a deploy worktree) left it naming whatever an earlier init or
    refresh used, so the attestation compared the running images with a stale tree. Only an
    existing install-meta is updated, its other keys kept; returns whether it changed.
    """
    meta_path = workdir / "config" / "install-meta.json"
    meta = _read_install_meta_raw(workdir)
    if not isinstance(meta, dict):
        return False
    recorded = str(Path(source).expanduser().resolve())
    if str(meta.get("repo_root") or "") == recorded:
        return False
    previous = meta.get("repo_root")
    meta["repo_root"] = recorded
    # Atomic: a failed write leaves the old file, with its other keys (compose_project
    # among them), intact rather than truncated.
    temporary = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(temporary, meta_path)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        # Best effort: the images are built and the stack still starts; only the record is missing.
        console.print(
            f"[yellow]Refresh: could not record repo_root {recorded} in {meta_path}: {exc}. "
            "Set it by hand so `kdcube info` attests against this source.[/yellow]"
        )
        return False
    console.print(f"[dim]Refresh: install-meta repo_root {previous or '<unset>'} -> {recorded}[/dim]")
    return True


def _canonical_descriptor_dir_from_initialized_workdir(workdir: Path) -> Path | None:
    try:
        concrete_workdir = _resolve_cli_workdir(workdir)
    except _AmbiguousWorkdirError:
        return None
    config_dir = (concrete_workdir / "config").resolve()
    if not config_dir.exists():
        return None
    meta = _read_install_meta_raw(concrete_workdir)
    if not isinstance(meta, dict):
        return None
    missing = [
        name
        for name in installer_mod.CANONICAL_DESCRIPTOR_FILENAMES
        if not (config_dir / name).exists()
    ]
    if missing:
        return None
    return config_dir


def _refresh_runtime_proxy_config(console: Console, *, repo_root: Path, workdir: Path) -> None:
    """Refresh generated nginx proxy config from the staged platform source."""
    config_dir = workdir / "config"
    env_path = config_dir / ".env"
    assembly_path = config_dir / "assembly.yaml"
    if not env_path.exists():
        return

    env_main = installer_mod.load_env_file(env_path)
    runtime_proxy_raw = (env_main.entries.get("NGINX_PROXY_RUNTIME_CONFIG_PATH", (None, None))[1] or "").strip()
    if not runtime_proxy_raw:
        return

    runtime_proxy = Path(runtime_proxy_raw).expanduser()
    ai_app_root = repo_root / "app" / "ai-app"
    if not ai_app_root.exists():
        return

    compose_mode = (env_main.entries.get("KDCUBE_COMPOSE_MODE", (None, None))[1] or "").strip()
    docker_dir_name = "custom-ui-managed-infra" if compose_mode == "custom-ui-managed-infra" else "all_in_one_kdcube"
    template_rel = f"app/ai-app/deployment/docker/{docker_dir_name}/nginx/conf/{runtime_proxy.name}"
    template_path = repo_root / template_rel
    if not template_path.exists():
        return

    assembly = installer_mod.load_release_descriptor_soft(assembly_path)
    before = runtime_proxy.read_text() if runtime_proxy.exists() else ""
    installer_mod.sync_nginx_proxy_config(runtime_proxy, ai_app_root, template_rel, assembly=assembly)

    route_prefix_raw = installer_mod._get_nested(assembly, "proxy", "route_prefix")
    route_prefix = installer_mod.normalize_routes_prefix(route_prefix_raw) if route_prefix_raw else ""
    if route_prefix:
        installer_mod.update_nginx_routes_prefix(runtime_proxy, route_prefix)
    installer_mod.apply_nginx_frame_embedding_config(runtime_proxy, assembly)

    try:
        after = runtime_proxy.read_text()
    except Exception:
        after = before
    if after != before:
        console.print(f"[dim]Refresh: updated proxy config:[/dim] {runtime_proxy}")


def _resolve_cli_repo_path(
    repo_path: Path,
    *,
    workdir: Path,
    path_provided: bool,
    descriptors_location: Path | None = None,
    assembly_path: Path | None = None,
) -> Path:
    if path_provided:
        return repo_path.expanduser().resolve()

    concrete_workdir = _resolve_cli_workdir(
        workdir,
        descriptors_location=descriptors_location,
        assembly_path=assembly_path,
    )

    meta_repo = _repo_path_from_install_meta(concrete_workdir)
    if meta_repo is not None:
        return meta_repo

    if descriptors_location is not None or assembly_path is not None:
        return _default_repo_path_for_workdir(concrete_workdir).resolve()

    return repo_path.expanduser().resolve()


def _ensure_secrets_service_available(docker_dir: Path) -> None:
    compose_path = docker_dir / "docker-compose.yaml"
    if not compose_path.exists():
        raise SystemExit(f"Compose file not found: {compose_path}")
    try:
        content = compose_path.read_text()
    except Exception as exc:
        raise SystemExit(f"Failed to read compose file: {compose_path}") from exc
    if "kdcube-secrets:" not in content:
        raise SystemExit(
            "Compose file does not include kdcube-secrets. "
            "Update your repo (or pass --path to a newer checkout) and retry."
        )


def _compose_services(docker_dir: Path, env_file: Path) -> set[str]:
    try:
        env = os.environ.copy()
        env["COMPOSE_ENV_FILES"] = str(env_file)
        output = _docker_output(
            [
                *compose_command(env_file),
                "config",
                "--services",
            ],
            env=env,
            cwd=docker_dir,
            timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
        )
        return {line.strip() for line in output.splitlines() if line.strip()}
    except SystemExit:
        return set()


def _compose_running_services(docker_dir: Path, env_file: Path, *, strict: bool = False) -> set[str]:
    try:
        env = os.environ.copy()
        env["COMPOSE_ENV_FILES"] = str(env_file)
        output = _docker_output(
            [
                *compose_command(env_file),
                "ps",
                "--services",
                "--filter",
                "status=running",
            ],
            env=env,
            cwd=docker_dir,
            timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
        )
        return {line.strip() for line in output.splitlines() if line.strip()}
    except SystemExit:
        if strict:
            raise
        return set()


def _strip_env_value(raw: str | None) -> str:
    value = (raw or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    return value.strip()


def _runtime_env_value(workdir: Path, name: str) -> str | None:
    env_path = workdir / "config" / ".env"
    if not env_path.exists():
        return None
    try:
        env_main = installer_mod.load_env_file(env_path)
    except Exception:
        return None
    raw = env_main.entries.get(name, (None, None))[1]
    value = _strip_env_value(raw)
    return value or None


def _runtime_config_dir(env_main: installer_mod.EnvFile) -> Path:
    return env_main.path.parent.resolve()


def _resolve_bundle_reload_source(env_main: installer_mod.EnvFile, env_proc: installer_mod.EnvFile) -> Path:
    del env_proc

    bundles_path = _runtime_config_dir(env_main) / "bundles.yaml"
    if bundles_path.exists():
        return bundles_path.resolve()

    raise SystemExit(
        f"No bundles.yaml found under the runtime config directory: {_runtime_config_dir(env_main)}"
    )


def _resolve_live_bundle_export_sources(
    env_main: installer_mod.EnvFile,
    env_proc: installer_mod.EnvFile,
) -> tuple[Path, Path | None] | None:
    del env_proc

    config_dir = _runtime_config_dir(env_main)
    bundles_path = (config_dir / "bundles.yaml").resolve()
    if not bundles_path.exists():
        return None

    bundles_secrets_path = (config_dir / "bundles.secrets.yaml").resolve()
    return bundles_path, bundles_secrets_path if bundles_secrets_path.exists() else None


def _declared_platform_ref(assembly_path: Path | None) -> str | None:
    if assembly_path is None or not assembly_path.exists():
        return None
    assembly = installer_mod.load_release_descriptor_soft(assembly_path)
    platform = assembly.get("platform") if isinstance(assembly, dict) else None
    if not isinstance(platform, dict):
        return None
    return str(platform.get("ref") or "").strip() or None


def _collect_runtime_info(*, repo_root: Path, workdir: Path) -> dict[str, object]:
    target = LocalDeploymentTarget(
        DeploymentTargetRef.local(workdir),
        repo_root=repo_root,
        lock_file=_cli_lock_path(workdir),
    )
    try:
        status = target.status(probe_runtime=False)
    except KDCubeControlError as exc:
        raise SystemExit(exc.summary) from exc
    paths = status.local_paths
    if paths is None:
        diagnostic = next(
            (item.summary for item in status.diagnostics if item.severity.value == "error"),
            "Local runtime paths could not be resolved.",
        )
        raise SystemExit(diagnostic)
    install_meta = _read_install_meta_raw(paths.workdir) or {}
    env_file = paths.config_dir / ".env"
    try:
        deployment = collect_running_service_attestation(
            workdir=paths.workdir,
            docker_dir=paths.docker_dir,
            env_file=env_file,
            repo_root=repo_root,
            install_metadata=install_meta,
            declared_platform_ref=_declared_platform_ref(paths.assembly_path),
        ) if env_file.exists() else {
            "status": "UNKNOWN",
            "error": f"Compose env file not found: {env_file}",
            "services": [],
        }
    except DeploymentProvenanceError as exc:
        deployment = {
            "status": "UNKNOWN",
            "error": str(exc),
            "services": [],
        }
    return {
        "workdir": str(paths.workdir),
        "config_dir": str(paths.config_dir),
        "data_dir": str(paths.data_dir),
        "logs_dir": str(paths.logs_dir),
        "docker_dir": str(paths.docker_dir),
        "repo_root": str(repo_root),
        "install_meta": install_meta,
        "assembly_path": str(paths.assembly_path) if paths.assembly_path else None,
        "bundles_path": str(paths.bundles_path) if paths.bundles_path else None,
        "default_bundle_id": status.default_application_id,
        "bundle_count": len(status.applications),
        "host_bundles_path": paths.host_bundles_path,
        "container_bundles_root": paths.container_bundles_root,
        "host_managed_bundles_path": paths.host_managed_bundles_path,
        "container_managed_bundles_root": paths.container_managed_bundles_root,
        "host_bundle_storage_path": paths.host_bundle_storage_path,
        "container_bundle_storage_root": paths.container_bundle_storage_root,
        "host_exec_workspace_path": paths.host_exec_workspace_path,
        "container_exec_workspace_root": paths.container_exec_workspace_root,
        "host_react_debug_path": paths.host_react_debug_path,
        "container_react_debug_root": paths.container_react_debug_root,
        "compose_mode": paths.compose_mode,
        "tenant": status.reference.tenant,
        "project": status.reference.project,
        "deployment": deployment,
        "host_vault_certificates": _collect_host_vault_certificates(paths.assembly_path),
    }


def _collect_host_vault_certificates(assembly_path: Path | None) -> dict[str, object] | None:
    """Both host-vault certificates' expiry, or None without the host-vault
    backend. Read-only; ``kdcube info`` never fails on it."""
    if assembly_path is None or not Path(assembly_path).exists():
        return None
    try:
        assembly = installer_mod.load_release_descriptor_soft(Path(assembly_path))
        return host_vault_certificates_report(assembly if isinstance(assembly, dict) else {})
    except Exception as exc:  # noqa: BLE001 - advisory section
        return {"certificates": [], "renew_command": "", "error": type(exc).__name__}


def _print_host_vault_certificates(console: Console, report: object) -> None:
    if not isinstance(report, dict):
        return
    console.print("\n[bold]Host Vault Certificates[/bold]")
    if report.get("error"):
        console.print(f"[yellow]Not checked:[/yellow] {report.get('error')}", highlight=False)
        return
    rows = [row for row in report.get("certificates") or [] if isinstance(row, dict)]
    _print_certificate_rows(console, rows)
    for row in rows:
        if row.get("action") and row.get("action") != report.get("renew_command"):
            console.print(f"[yellow]{row.get('name')}:[/yellow] {row.get('action')}", highlight=False)
    if report.get("renew_command"):
        console.print(f"[yellow]Renew:[/yellow] {report.get('renew_command')}", highlight=False)


def _print_deployment_attestation(console: Console, deployment: object) -> None:
    if not isinstance(deployment, dict):
        return
    status = str(deployment.get("status") or "UNKNOWN")
    style = "red" if status == "MISMATCH" else ("yellow" if status == "UNKNOWN" else "green")
    console.print(f"\n[bold]Running Service Attestation[/bold] [{style}]{status}[/{style}]")
    selected_source = (
        deployment.get("selected_source")
        if isinstance(deployment.get("selected_source"), dict)
        else {}
    )
    if selected_source:
        console.print(
            f"[dim]Selected source.version:[/dim] "
            f"{selected_source.get('version') or 'unknown'}"
        )
    if deployment.get("error"):
        console.print(f"[yellow]Attestation unavailable:[/yellow] {deployment.get('error')}")
    if deployment.get("source_error"):
        console.print(f"[yellow]Selected source unavailable:[/yellow] {deployment.get('source_error')}")
    services = deployment.get("services") if isinstance(deployment.get("services"), list) else []
    if not services and not deployment.get("error"):
        console.print("[dim]No running Compose services.[/dim]")
    for service in services:
        if not isinstance(service, dict):
            continue
        console.print(
            f"\n[bold]{service.get('service') or 'unknown'}[/bold] "
            f"{service.get('status') or 'UNKNOWN'}"
        )
        console.print(f"[dim]Container:[/dim] {service.get('container') or 'unknown'}")
        console.print(f"[dim]Image reference:[/dim] {service.get('image') or 'unknown'}")
        console.print(f"[dim]Running image ID:[/dim] {service.get('image_id') or 'unknown'}")
        source = service.get("source") if isinstance(service.get("source"), dict) else {}
        console.print(f"[dim]Deployed source.version:[/dim] {source.get('version') or 'unknown'}")
        for comparison in service.get("comparisons") or []:
            if not isinstance(comparison, dict):
                continue
            console.print(
                f"{comparison.get('status')}: "
                f"{comparison.get('expected_field')}="
                f"{json.dumps(comparison.get('expected'), sort_keys=True)}; "
                f"{comparison.get('actual_field')}="
                f"{json.dumps(comparison.get('actual'), sort_keys=True)}"
            )


def print_runtime_info(console: Console, *, repo_root: Path, workdir: Path) -> None:
    info = _collect_runtime_info(repo_root=repo_root, workdir=workdir)

    console.print("[bold]KDCube Runtime Info[/bold]")
    console.print(f"[dim]Workdir:[/dim] {info['workdir']}")
    console.print(f"[dim]Config dir:[/dim] {info['config_dir']}")
    console.print(f"[dim]Data dir:[/dim] {info['data_dir']}")
    console.print(f"[dim]Logs dir:[/dim] {info['logs_dir']}")
    console.print(f"[dim]Docker dir:[/dim] {info['docker_dir']}")
    console.print(f"[dim]Repo root:[/dim] {info['repo_root']}")

    install_meta = info["install_meta"] if isinstance(info["install_meta"], dict) else {}
    if install_meta:
        console.print(f"[dim]Install mode:[/dim] {install_meta.get('install_mode') or 'unknown'}")
        console.print(f"[dim]Platform ref:[/dim] {install_meta.get('platform_ref') or 'unknown'}")

    console.print(f"[dim]Tenant / project:[/dim] {info['tenant'] or 'unknown'} / {info['project'] or 'unknown'}")
    console.print(f"[dim]Compose mode:[/dim] {info['compose_mode'] or 'unknown'}")
    console.print(f"[dim]Assembly descriptor:[/dim] {info['assembly_path'] or 'missing'}")
    console.print(f"[dim]Bundles descriptor:[/dim] {info['bundles_path'] or 'missing'}")
    console.print(
        f"[dim]Bundle registry snapshot:[/dim] default={info['default_bundle_id'] or '<none>'}, "
        f"items={info['bundle_count']}"
    )

    console.print("\n[bold]Bundle Mounts[/bold]")
    console.print(f"[dim]Host config:[/dim] {info['config_dir']}")
    console.print("[dim]Container config root:[/dim] /config")
    console.print(f"[dim]Host non-managed bundles:[/dim] {info['host_bundles_path'] or 'unset'}")
    console.print(f"[dim]Container non-managed bundles root:[/dim] {info['container_bundles_root'] or 'unset'}")
    console.print(f"[dim]Host managed bundles:[/dim] {info['host_managed_bundles_path'] or 'unset'}")
    console.print(f"[dim]Container managed bundles root:[/dim] {info['container_managed_bundles_root'] or 'unset'}")
    console.print(f"[dim]Host bundle storage:[/dim] {info['host_bundle_storage_path'] or 'unset'}")
    console.print(f"[dim]Container bundle storage root:[/dim] {info['container_bundle_storage_root'] or 'unset'}")
    console.print(f"[dim]Host exec workspace:[/dim] {info['host_exec_workspace_path'] or 'unset'}")
    console.print(f"[dim]Container exec workspace root:[/dim] {info['container_exec_workspace_root'] or 'unset'}")
    console.print(f"[dim]Host React debug:[/dim] {info['host_react_debug_path'] or 'unset'}")
    console.print(f"[dim]Container React debug root:[/dim] {info['container_react_debug_root'] or 'unset'}")
    console.print(f"[dim]Host logs:[/dim] {info['logs_dir'] or 'unset'}")
    console.print("[dim]Container logs root:[/dim] /logs")

    host_bundles_path = str(info["host_bundles_path"] or "").strip()
    container_bundles_root = str(info["container_bundles_root"] or "").strip()
    if host_bundles_path and container_bundles_root:
        console.print("\n[bold]Non-git Bundle Path Rule[/bold]")
        console.print(
            "A non-managed local-path bundle host path must live under the host non-managed bundles root. "
            "In bundles.yaml, use the matching container path under the container non-managed bundles root."
        )
        console.print(f"[dim]Example mapping:[/dim] {host_bundles_path}/my.bundle -> {container_bundles_root}/my.bundle")

    host_managed_bundles_path = str(info["host_managed_bundles_path"] or "").strip()
    container_managed_bundles_root = str(info["container_managed_bundles_root"] or "").strip()
    if host_managed_bundles_path and container_managed_bundles_root:
        console.print("\n[bold]Managed Bundle Path Rule[/bold]")
        console.print(
            "Platform-managed bundles are materialized under the managed bundles root. "
            "This includes git-resolved bundles and built-in example bundles."
        )
        console.print(
            f"[dim]Example mapping:[/dim] {host_managed_bundles_path}/repo__bundle.demo__main "
            f"-> {container_managed_bundles_root}/repo__bundle.demo__main"
        )
    _print_host_vault_certificates(console, info.get("host_vault_certificates"))
    _print_deployment_attestation(console, info.get("deployment"))


def print_cli_defaults(console: Console, cli_defaults: dict) -> None:
    has_defaults = bool(cli_defaults)
    if not has_defaults:
        console.print("[dim]No defaults configured.[/dim]")
        console.print(
            "  Set defaults with: kdcube defaults --default-workdir <path> "
            "--default-tenant <t> --default-project <p>"
        )
    else:
        console.print(f"[dim]Default workdir:[/dim]  {cli_defaults.get('default_workdir') or '[not set]'}")
        console.print(f"[dim]Default tenant:[/dim]   {cli_defaults.get('default_tenant') or '[not set]'}")
        console.print(f"[dim]Default project:[/dim]  {cli_defaults.get('default_project') or '[not set]'}")


def _collect_running_deployment_info() -> dict[str, object]:
    lock = _read_cli_lock()
    if lock is None:
        return {"recorded": False, "running": False}
    running = _lock_running_services(lock)
    stale = not bool(running)
    result: dict[str, object] = {
        "recorded": True,
        "running": bool(running),
        "stale": stale,
        "tenant": lock.get("tenant"),
        "project": lock.get("project"),
        "workdir": lock.get("workdir"),
        "services": sorted(running),
    }
    if running:
        workdir = Path(str(lock.get("workdir") or "")).expanduser().resolve()
        docker_dir = Path(str(lock.get("docker_dir") or "")).expanduser().resolve()
        env_file = Path(str(lock.get("env_file") or "")).expanduser().resolve()
        install_meta = _read_install_meta_raw(workdir) or {}
        repo_root = Path(
            str(install_meta.get("repo_root") or (workdir / DEFAULT_REPO_DIRNAME))
        ).expanduser().resolve()
        try:
            result["deployment"] = collect_running_service_attestation(
                workdir=workdir,
                docker_dir=docker_dir,
                env_file=env_file,
                repo_root=repo_root,
                install_metadata=install_meta,
                declared_platform_ref=_declared_platform_ref(
                    workdir / "config" / "assembly.yaml"
                ),
            )
        except DeploymentProvenanceError as exc:
            result["deployment"] = {
                "status": "UNKNOWN",
                "error": str(exc),
                "services": [],
            }
    return result


def print_running_deployment_info(console: Console) -> None:
    lock = _read_cli_lock()
    if lock is None:
        console.print("[dim]No running deployment recorded.[/dim]")
        return
    running = _lock_running_services(lock)
    if running:
        info = _collect_running_deployment_info()
        console.print("[bold]Currently Running Deployment[/bold]")
        console.print(f"  [dim]Tenant / project:[/dim] {lock.get('tenant') or '?'} / {lock.get('project') or '?'}")
        console.print(f"  [dim]Workdir:[/dim]          {lock.get('workdir') or '?'}")
        console.print(f"  [dim]Services:[/dim]         {', '.join(sorted(running))}")
        _print_deployment_attestation(console, info.get("deployment"))
    else:
        console.print("[yellow]Stale lock found (recorded deployment is not running).[/yellow]")
        console.print(f"  Tenant / project: {lock.get('tenant') or '?'} / {lock.get('project') or '?'}")
        console.print(f"  Workdir: {lock.get('workdir') or '?'}")
        _clear_cli_lock()
        console.print("[dim]Stale lock cleared.[/dim]")


def print_global_info(console: Console, cli_defaults: dict) -> None:
    console.print("[bold]KDCube Global Info[/bold]")
    print_cli_defaults(console, cli_defaults)
    console.print()
    print_running_deployment_info(console)


def _load_bundle_ids_from_descriptor(path: Path) -> set[str]:
    if not path.exists():
        raise SystemExit(f"Bundle descriptor source not found: {path}")

    text = path.read_text()
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)

    if not isinstance(data, dict):
        raise SystemExit(f"Unsupported bundle descriptor format in {path}")

    raw_bundles = data.get("bundles") if "bundles" in data else data
    if isinstance(raw_bundles, dict):
        items = raw_bundles.get("items")
        if isinstance(items, list):
            bundle_ids = {
                str(item.get("id"))
                for item in items
                if isinstance(item, dict) and item.get("id")
            }
            if bundle_ids:
                return bundle_ids
        return {str(key) for key in raw_bundles.keys() if key not in {"items", "version", "default_bundle_id"}}

    if isinstance(raw_bundles, list):
        bundle_ids = {
            str(item.get("id"))
            for item in raw_bundles
            if isinstance(item, dict) and item.get("id")
        }
        if bundle_ids:
            return bundle_ids

    raise SystemExit(f"Descriptor {path} does not contain supported bundle declarations")


def _bundle_runtime_roots(workdir: Path) -> tuple[Path | None, str]:
    config_dir = workdir / "config"
    assembly_path = config_dir / "assembly.yaml"
    assembly = installer_mod.load_release_descriptor_soft(assembly_path)

    host_root_raw = _get_nested(assembly, "paths", "host_bundles_path")
    if not isinstance(host_root_raw, str) or not host_root_raw.strip():
        host_root_raw = _runtime_env_value(workdir, "HOST_BUNDLES_PATH")
    host_root: Path | None = None
    if isinstance(host_root_raw, str) and host_root_raw.strip():
        host_root = Path(host_root_raw).expanduser().resolve()

    container_root_raw = _get_nested(
        assembly,
        "platform",
        "services",
        "proc",
        "bundles",
        "bundles_root",
    )
    if not isinstance(container_root_raw, str) or not container_root_raw.strip():
        container_root_raw = _runtime_env_value(workdir, "BUNDLES_ROOT")
    container_root = str(container_root_raw or "/bundles").strip() or "/bundles"
    if not container_root.startswith("/"):
        container_root = "/" + container_root
    return host_root, container_root.rstrip("/") or "/"


def _managed_bundle_runtime_roots(workdir: Path) -> tuple[Path | None, str]:
    config_dir = workdir / "config"
    assembly_path = config_dir / "assembly.yaml"
    assembly = installer_mod.load_release_descriptor_soft(assembly_path)

    host_root_raw = _get_nested(assembly, "paths", "host_managed_bundles_path")
    if not isinstance(host_root_raw, str) or not host_root_raw.strip():
        host_root_raw = _runtime_env_value(workdir, "HOST_MANAGED_BUNDLES_PATH")
    host_root: Path | None = None
    if isinstance(host_root_raw, str) and host_root_raw.strip():
        host_root = Path(host_root_raw).expanduser().resolve()

    container_root_raw = _get_nested(
        assembly,
        "platform",
        "services",
        "proc",
        "bundles",
        "managed_bundles_root",
    )
    if not isinstance(container_root_raw, str) or not container_root_raw.strip():
        container_root_raw = _runtime_env_value(workdir, "MANAGED_BUNDLES_ROOT")
    container_root = str(container_root_raw or "/managed-bundles").strip() or "/managed-bundles"
    if not container_root.startswith("/"):
        container_root = "/" + container_root
    return host_root, container_root.rstrip("/") or "/"


def _is_container_visible_path(raw_path: str, container_root: str) -> bool:
    normalized = posixpath.normpath(raw_path.strip().replace("\\", "/"))
    root = posixpath.normpath(container_root.rstrip("/") or "/")
    return normalized == root or normalized.startswith(root + "/")


def _mapped_host_bundle_path(
    runtime_path: str,
    *,
    host_root: Path | None,
    container_root: str,
) -> Path | None:
    if host_root is None or not _is_container_visible_path(runtime_path, container_root):
        return None
    normalized = posixpath.normpath(runtime_path.strip().replace("\\", "/"))
    root = posixpath.normpath(container_root.rstrip("/") or "/")
    if normalized == root:
        return host_root
    return host_root.joinpath(*normalized[len(root):].lstrip("/").split("/"))


def _require_mapped_bundle_directory(
    runtime_path: str,
    *,
    host_root: Path | None,
    container_root: str,
) -> None:
    candidate = _mapped_host_bundle_path(
        runtime_path,
        host_root=host_root,
        container_root=container_root,
    )
    if candidate is None:
        raise SystemExit(
            "Cannot verify the bundle runtime path because the initialized runtime does not "
            f"define the host directory mounted at {container_root}.\n"
            f"  runtime path: {runtime_path}"
        )
    if not candidate.exists():
        raise SystemExit(
            "Bundle runtime path does not exist on the host.\n"
            f"  runtime path: {runtime_path}\n"
            f"  host path: {candidate}"
        )
    if not candidate.is_dir():
        raise SystemExit(
            "Bundle runtime path must map to a host directory.\n"
            f"  runtime path: {runtime_path}\n"
            f"  host path: {candidate}"
        )


def _resolve_bundle_local_path_for_runtime(raw_path: str, workdir: Path) -> tuple[str, str]:
    value = str(raw_path or "").strip()
    if not value:
        raise SystemExit("--local-path cannot be empty.")

    host_root, container_root = _bundle_runtime_roots(workdir)
    managed_host_root, managed_container_root = _managed_bundle_runtime_roots(workdir)
    if _is_container_visible_path(value, container_root):
        normalized = posixpath.normpath(value.replace("\\", "/"))
        _require_mapped_bundle_directory(
            normalized,
            host_root=host_root,
            container_root=container_root,
        )
        return normalized, "container"
    if _is_container_visible_path(value, managed_container_root):
        normalized = posixpath.normpath(value.replace("\\", "/"))
        _require_mapped_bundle_directory(
            normalized,
            host_root=managed_host_root,
            container_root=managed_container_root,
        )
        return normalized, "managed-container"

    candidate = Path(value).expanduser().resolve()
    if managed_host_root is not None:
        try:
            rel = candidate.relative_to(managed_host_root)
        except ValueError:
            pass
        else:
            if not candidate.exists():
                raise SystemExit(f"Bundle local path does not exist on the host: {candidate}")
            if not candidate.is_dir():
                raise SystemExit(f"Bundle local path must be a directory: {candidate}")
            return posixpath.join(managed_container_root, rel.as_posix()), "managed-translated"
    if not candidate.exists():
        raise SystemExit(f"Bundle local path does not exist on the host: {candidate}")
    if not candidate.is_dir():
        raise SystemExit(f"Bundle local path must be a directory: {candidate}")
    if host_root is None:
        raise SystemExit(
            "Cannot translate host bundle path because the initialized runtime does not define "
            "paths.host_bundles_path or HOST_BUNDLES_PATH."
        )
    try:
        rel = candidate.relative_to(host_root)
    except ValueError as exc:
        raise SystemExit(
            "Bundle local path is not visible inside chat-proc.\n"
            f"  host path: {candidate}\n"
            f"  allowed host bundle root: {host_root}\n"
            f"  runtime bundle root: {container_root}\n"
            "Move or symlink the bundle under the host bundle root, pass the already "
            f"container-visible path under {container_root}, or use --git-repo."
        ) from exc

    return posixpath.join(container_root, rel.as_posix()), "translated"


def _bundle_apply_command(bundle_id: str, workdir: Path) -> str:
    return f"kdcube bundle reload {shlex.quote(bundle_id)} --workdir {shlex.quote(str(workdir))}"


def _print_bundle_apply_hint(console: Console, bundle_id: str, workdir: Path) -> None:
    console.print("[dim]Apply with:[/dim]")
    console.print(f"  {_bundle_apply_command(bundle_id, workdir)}")


def _bundle_items_from_descriptor(data: object) -> tuple[list[dict[str, object]], str | None]:
    if not isinstance(data, dict):
        return [], None
    raw_bundles = data.get("bundles")
    if isinstance(raw_bundles, dict):
        default_id = raw_bundles.get("default_bundle_id")
        raw_items = raw_bundles.get("items")
        if isinstance(raw_items, list):
            return [item for item in raw_items if isinstance(item, dict)], str(default_id or "").strip() or None
        items = []
        for key, value in raw_bundles.items():
            if key in {"items", "version", "default_bundle_id"} or not isinstance(value, dict):
                continue
            entry = dict(value)
            entry.setdefault("id", key)
            items.append(entry)
        return items, str(default_id or "").strip() or None
    if isinstance(raw_bundles, list):
        return [item for item in raw_bundles if isinstance(item, dict)], None
    return [], None


def _bundle_items_by_id(data: object) -> dict[str, dict[str, object]]:
    items, _default_id = _bundle_items_from_descriptor(data)
    result: dict[str, dict[str, object]] = {}
    for item in items:
        bundle_id = str(item.get("id", "") or "").strip()
        if bundle_id:
            result[bundle_id] = item
    return result


def _bundle_descriptor_default_id(data: object) -> str | None:
    _items, default_id = _bundle_items_from_descriptor(data)
    return default_id


def _canonical_descriptor_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def _changed_bundle_ids_between_descriptors(current: object, incoming: object) -> tuple[list[str], list[str]]:
    current_items = _bundle_items_by_id(current)
    incoming_items = _bundle_items_by_id(incoming)
    changed: set[str] = set()
    removed: set[str] = set()

    for bundle_id, incoming_item in incoming_items.items():
        current_item = current_items.get(bundle_id)
        if current_item is None or _canonical_descriptor_json(current_item) != _canonical_descriptor_json(incoming_item):
            changed.add(bundle_id)

    for bundle_id in current_items:
        if bundle_id not in incoming_items:
            removed.add(bundle_id)

    if _bundle_descriptor_default_id(current) != _bundle_descriptor_default_id(incoming):
        changed.update(incoming_items.keys())

    return sorted(changed), sorted(removed)


def _descriptor_objects_differ(current: object, incoming: object) -> bool:
    return _canonical_descriptor_json(current) != _canonical_descriptor_json(incoming)


def _config_apply_env_from_config_dir(config_dir: Path, assembly: dict) -> None:
    """Point the installer's descriptor-source env at config_dir for a prepare-only run."""
    os.environ["KDCUBE_DESCRIPTORS_LOCATION"] = str(config_dir)
    os.environ["KDCUBE_ASSEMBLY_DESCRIPTOR_PATH"] = str(config_dir / "assembly.yaml")
    os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "0"
    for env_key, env_name in (
        ("KDCUBE_SECRETS_DESCRIPTOR_PATH", "secrets.yaml"),
        ("KDCUBE_GATEWAY_DESCRIPTOR_PATH", "gateway.yaml"),
        ("KDCUBE_BUNDLES_DESCRIPTOR_PATH", "bundles.yaml"),
        ("KDCUBE_BUNDLES_SECRETS_PATH", "bundles.secrets.yaml"),
    ):
        env_path = config_dir / env_name
        if env_path.exists():
            os.environ[env_key] = str(env_path)
    os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "1" if bool(_get_nested(assembly, "bundles")) else "0"
    os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "1" if bool(_get_nested(assembly, "frontend")) else "0"
    os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
    os.environ["KDCUBE_USE_BUNDLES_DESCRIPTOR"] = "1" if (config_dir / "bundles.yaml").exists() else "0"
    os.environ["KDCUBE_USE_BUNDLES_SECRETS"] = "1" if (config_dir / "bundles.secrets.yaml").exists() else "0"
    os.environ["KDCUBE_INIT_PREPARE_ONLY"] = "1"


def _config_apply_dry_run(
    op_console: Console,
    *,
    repo: Path,
    workdir: Path,
    config_dir: Path,
    assembly_with_flags: dict,
    json_output: bool,
) -> None:
    """Render the reconfiguration into a throwaway copy and show the semantic diff.

    Copies the staged descriptors, runs the shared configurator against the copy with
    Docker actions disabled and Telegram left unconfigured, then reports how each
    descriptor would change. No live file is written and no runtime is restarted.
    """
    import tempfile
    import difflib

    saved_env = dict(os.environ)
    temp_root = Path(tempfile.mkdtemp(prefix="kdcube-config-apply-"))
    changes: list[dict] = []
    mount_root_changes: list[dict] = []
    path_warnings: list[str] = []
    try:
        temp_workdir = temp_root / "workdir"
        temp_config = temp_workdir / "config"
        shutil.copytree(config_dir, temp_config)
        installer_mod.save_release_descriptor(temp_config / "assembly.yaml", assembly_with_flags)

        _config_apply_env_from_config_dir(temp_config, assembly_with_flags)
        os.environ["KDCUBE_CLI_NONINTERACTIVE"] = "1"
        os.environ.pop("KDCUBE_ENABLE_TELEGRAM", None)

        quiet_console = Console(file=io.StringIO(), force_terminal=False)
        run_installer(
            quiet_console, repo, temp_workdir, "skip", None, None, True,
            runtime_workdir=workdir, path_warnings=path_warnings,
        )

        before_env = installer_mod.load_env_file(config_dir / ".env")
        after_env = installer_mod.load_env_file(temp_config / ".env")
        for field in (
            "host_bundles_path", "host_managed_bundles_path", "host_kdcube_storage_path",
            "host_bundle_storage_path", "host_exec_workspace_path", "host_react_debug_path",
        ):
            key = field.upper()
            before = before_env.entries.get(key, (None, None))[1]
            after = after_env.entries.get(key, (None, None))[1]
            if before != after:
                mount_root_changes.append({
                    "field": f"paths.{field}", "env_key": key,
                    "current": before, "proposed": after,
                })

        for name in installer_mod.CANONICAL_DESCRIPTOR_FILENAMES:
            live_obj = installer_mod.load_release_descriptor_soft(config_dir / name)
            new_obj = installer_mod.load_release_descriptor_soft(temp_config / name)
            if not _descriptor_objects_differ(live_obj, new_obj):
                continue
            live_text = yaml.safe_dump(live_obj, sort_keys=True, default_flow_style=False)
            new_text = yaml.safe_dump(new_obj, sort_keys=True, default_flow_style=False)
            diff = "".join(
                difflib.unified_diff(
                    live_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"current/{name}",
                    tofile=f"apply/{name}",
                )
            )
            changes.append({"descriptor": name, "diff": diff})
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(temp_root, ignore_errors=True)

    if json_output:
        _print_json(
            {
                "status": "dry-run",
                "action": "apply",
                "workdir": str(workdir),
                "changed_descriptors": [c["descriptor"] for c in changes],
                "changes": changes,
                "mount_root_changes": mount_root_changes,
                "path_warnings": path_warnings,
            }
        )
        return

    op_console.print("[bold]config apply (dry-run)[/bold] — no files written")
    op_console.print(f"[dim]workdir:[/dim] {workdir}")
    for warning in path_warnings:
        op_console.print(warning, markup=False)
    for change in mount_root_changes:
        op_console.print(
            f"{change['field']} ({change['env_key']}): {change['current']} -> {change['proposed']}",
            markup=False,
        )
    if not changes and not mount_root_changes:
        op_console.print("[dim]No descriptor changes.[/dim]")
        return
    for change in changes:
        op_console.print(f"\n[bold]{change['descriptor']}[/bold]")
        op_console.print(change["diff"].rstrip() or "[dim](structural change)[/dim]")


_SHARED_EXAMPLE_METADATA_FILE = ".kdcube-managed-bundle.json"
_SHARED_EXAMPLE_KIND = "shared_example_bundle"


def _shared_example_copy_metadata(path: Path) -> dict | None:
    try:
        data = json.loads((path / _SHARED_EXAMPLE_METADATA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("kind") != _SHARED_EXAMPLE_KIND:
        return None
    return data


def _renewed_shared_example_copy(raw_path: str, workdir: Path) -> str | None:
    """The live copy of an SDK example app whose descriptor path names a pruned copy.

    The platform shares each SDK example app into a managed copy named
    ``<app dir>__<platform ref>__<source hash>__<timestamp>``, makes a new copy when
    the example's source changes, and removes the older ones. The runtime always
    serves the current copy for an example id, whatever the descriptor says, so a
    descriptor that names a removed copy is stale, not wrong. Returns the newest
    existing copy of the same example (by its own metadata), or None when the path
    is not a missing shared-example copy or no live copy of that example exists.
    """
    managed_host_root, managed_container_root = _managed_bundle_runtime_roots(workdir)
    if managed_host_root is None or not _is_container_visible_path(raw_path, managed_container_root):
        return None
    normalized = posixpath.normpath(raw_path.replace("\\", "/"))
    relative = posixpath.relpath(normalized, posixpath.normpath(managed_container_root))
    if relative.startswith("..") or "/" in relative or "__" not in relative:
        return None
    if (managed_host_root / relative).exists():
        return None
    app_dir = relative.split("__", 1)[0]
    newest: tuple[float, Path] | None = None
    try:
        siblings = list(managed_host_root.iterdir())
    except OSError:
        return None
    for candidate in siblings:
        if not candidate.is_dir() or not candidate.name.startswith(f"{app_dir}__"):
            continue
        metadata = _shared_example_copy_metadata(candidate)
        if metadata is None or metadata.get("bundle_name") != app_dir:
            continue
        if not (candidate / "entrypoint.py").exists():
            continue
        created = metadata.get("created_at_epoch")
        created_epoch = float(created) if isinstance(created, (int, float)) else candidate.stat().st_mtime
        if newest is None or created_epoch > newest[0]:
            newest = (created_epoch, candidate)
    if newest is None:
        return None
    return posixpath.join(managed_container_root, newest[1].name)


def _normalize_bundle_descriptor_paths_for_runtime(data: object, workdir: Path) -> list[dict[str, str]]:
    translations: list[dict[str, str]] = []
    if not isinstance(data, dict):
        return translations
    items, _default_id = _bundle_items_from_descriptor(data)
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("repo"):
            continue
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        renewed = _renewed_shared_example_copy(raw_path, workdir)
        if renewed is not None:
            item["path"] = renewed
            translations.append(
                {
                    "bundle_id": str(item.get("id") or ""),
                    "source_path": raw_path,
                    "runtime_path": renewed,
                    "mode": "shared-example-renewed",
                }
            )
            continue
        runtime_path, mode = _resolve_bundle_local_path_for_runtime(raw_path, workdir)
        if runtime_path != raw_path:
            item["path"] = runtime_path
            translations.append(
                {
                    "bundle_id": str(item.get("id") or ""),
                    "source_path": raw_path,
                    "runtime_path": runtime_path,
                    "mode": mode,
                }
            )
    return translations


def apply_bundle_config_descriptors(
    console: Console,
    *,
    workdir: Path,
    descriptors_location: Path,
    dry_run: bool = False,
    reload_changed: bool = False,
    repo_root: Path | None = None,
    verbose: bool = False,
    quiet: bool = False,
    stage_secret_descriptor: bool = True,
) -> dict[str, object]:
    """Stage bundle content descriptors into an initialized runtime.

    This intentionally operates only on bundles.yaml and bundles.secrets.yaml.
    Platform descriptors remain owned by init/refresh.
    """
    config_dir = _canonical_descriptor_dir_from_initialized_workdir(workdir)
    if config_dir is None:
        raise SystemExit(
            f"Workdir is not initialized: {workdir}\n"
            "`kdcube bundle config apply` only operates on an existing runtime created by `kdcube init`."
        )

    source_dir = Path(descriptors_location).expanduser().resolve()
    if not source_dir.exists() or not source_dir.is_dir():
        raise SystemExit(f"Descriptor directory not found: {source_dir}")

    source_bundles_path = source_dir / "bundles.yaml"
    source_bundles_secrets_path = source_dir / "bundles.secrets.yaml"
    target_bundles_path = config_dir / "bundles.yaml"
    target_bundles_secrets_path = config_dir / "bundles.secrets.yaml"

    if not source_bundles_path.exists():
        raise SystemExit(f"bundles.yaml not found under {source_dir}")

    incoming_bundles = installer_mod.load_release_descriptor(source_bundles_path)
    path_translations = _normalize_bundle_descriptor_paths_for_runtime(incoming_bundles, workdir)
    current_bundles = (
        installer_mod.load_release_descriptor(target_bundles_path)
        if target_bundles_path.exists()
        else {"bundles": {"version": "1", "items": []}}
    )
    changed_bundle_ids, removed_bundle_ids = _changed_bundle_ids_between_descriptors(
        current_bundles,
        incoming_bundles,
    )

    files: list[dict[str, object]] = []
    bundles_changed = _descriptor_objects_differ(current_bundles, incoming_bundles)
    files.append(
        {
            "name": "bundles.yaml",
            "source": str(source_bundles_path),
            "target": str(target_bundles_path),
            "changed": bundles_changed,
            "path_translations": path_translations,
        }
    )

    secrets_changed_bundle_ids: list[str] = []
    secrets_removed_bundle_ids: list[str] = []
    secrets_will_apply = source_bundles_secrets_path.exists()
    if secrets_will_apply:
        incoming_secrets = installer_mod.load_release_descriptor(source_bundles_secrets_path)
        current_secrets = (
            installer_mod.load_release_descriptor(target_bundles_secrets_path)
            if target_bundles_secrets_path.exists()
            else {"bundles": {"version": "1", "items": []}}
        )
        secrets_changed_bundle_ids, secrets_removed_bundle_ids = _changed_bundle_ids_between_descriptors(
            current_secrets,
            incoming_secrets,
        )
        secrets_changed = _descriptor_objects_differ(current_secrets, incoming_secrets)
        files.append(
            {
                "name": "bundles.secrets.yaml",
                "source": str(source_bundles_secrets_path),
                "target": str(target_bundles_secrets_path),
                "changed": secrets_changed,
                "staged": stage_secret_descriptor,
            }
        )
    else:
        files.append(
            {
                "name": "bundles.secrets.yaml",
                "source": str(source_bundles_secrets_path),
                "target": str(target_bundles_secrets_path),
                "changed": False,
                "skipped": True,
                "reason": "source file is absent; runtime secrets descriptor is preserved",
            }
        )

    declared_bundle_ids = set(_bundle_items_by_id(incoming_bundles).keys())
    secret_only_changed_ids = sorted(set(secrets_changed_bundle_ids).difference(declared_bundle_ids))
    reload_bundle_ids = sorted(
        set(changed_bundle_ids).union(
            bundle_id for bundle_id in secrets_changed_bundle_ids if bundle_id in declared_bundle_ids
        )
    )
    removed_ids = sorted(set(removed_bundle_ids).union(secrets_removed_bundle_ids))

    if dry_run:
        if not quiet:
            console.print("[yellow]Dry run: bundle content descriptors were not modified.[/yellow]")
    else:
        installer_mod.save_release_descriptor(target_bundles_path, incoming_bundles)
        if secrets_will_apply and stage_secret_descriptor:
            copy_descriptor_file(source_bundles_secrets_path, target_bundles_secrets_path)
        if not quiet:
            console.print(f"[green]Applied bundle content descriptors:[/green] {source_dir}")

    if not quiet:
        for item in files:
            status = "skipped" if item.get("skipped") else ("changed" if item.get("changed") else "unchanged")
            console.print(f"[dim]{item['name']}:[/dim] {status}")
            if item.get("skipped") and item.get("reason"):
                console.print(f"[dim]  {item['reason']}[/dim]")
            translations = item.get("path_translations")
            if isinstance(translations, list):
                for translation in translations:
                    if not isinstance(translation, dict):
                        continue
                    console.print(
                        f"[dim]  path[/dim] {translation.get('bundle_id')}: "
                        f"{translation.get('source_path')} -> {translation.get('runtime_path')}"
                    )
        if reload_bundle_ids:
            verb = "would reload" if dry_run and reload_changed else "reload candidates"
            console.print(f"[dim]{verb}:[/dim] {', '.join(reload_bundle_ids)}")
        if removed_bundle_ids:
            verb = "would remove from runtime" if dry_run and reload_changed else "runtime removal candidates"
            console.print(f"[dim]{verb}:[/dim] {', '.join(removed_bundle_ids)}")
        secrets_only_removed_ids = sorted(set(secrets_removed_bundle_ids).difference(removed_bundle_ids))
        if secrets_only_removed_ids:
            console.print(
                "[dim]removed secrets-only bundle ids:[/dim] "
                + ", ".join(secrets_only_removed_ids)
            )
        if secret_only_changed_ids:
            console.print(
                "[yellow]Secret-only bundle ids are not reloaded because they are not declared in bundles.yaml:[/yellow] "
                + ", ".join(secret_only_changed_ids)
            )

    reload_results: list[dict[str, object]] = []
    removal_results: list[dict[str, object]] = []
    if reload_changed and (reload_bundle_ids or removed_bundle_ids) and not dry_run:
        if repo_root is None:
            raise SystemExit("repo_root is required when reload_changed=True")
        for bundle_id in reload_bundle_ids:
            result = reload_bundle_from_descriptor(
                console,
                repo_root=repo_root,
                workdir=workdir,
                bundle_id=bundle_id,
                verbose=verbose,
                json_output=False,
                quiet=quiet,
            )
            reload_results.append({"bundle_id": bundle_id, "result": result})
        for bundle_id in removed_bundle_ids:
            result = remove_bundle_from_runtime(
                console,
                repo_root=repo_root,
                workdir=workdir,
                bundle_id=bundle_id,
                verbose=verbose,
                quiet=quiet,
            )
            removal_results.append({"bundle_id": bundle_id, "result": result})

    return {
        "status": "dry-run" if dry_run else "ok",
        "source_dir": str(source_dir),
        "target_dir": str(config_dir),
        "files": files,
        "changed_bundle_ids": reload_bundle_ids,
        "removed_bundle_ids": removed_ids,
        "secret_only_changed_bundle_ids": secret_only_changed_ids,
        "reloaded": reload_results,
        "removed_from_runtime": removal_results,
    }


def _print_catalog_check_result(console: Console, result: dict[str, object]) -> None:
    in_sync = bool(result.get("in_sync"))
    differences = (
        result.get("differences") if isinstance(result.get("differences"), list) else []
    )
    status = str(result.get("status") or "unknown")
    state = "in sync" if in_sync else status.replace("_", " ")
    console.print(f"[bold]Delegated catalog:[/bold] {state}")
    console.print(
        "[dim]runtime:[/dim] "
        f"{result.get('tenant') or '<unknown>'}/{result.get('project') or '<unknown>'}"
    )
    if result.get("active_catalog_version"):
        console.print(f"[dim]serving version:[/dim] {result.get('active_catalog_version')}")
    contributors = result.get("contributors")
    if isinstance(contributors, list):
        console.print(
            "[dim]app declarations:[/dim] "
            + (", ".join(str(value) for value in contributors) or "<none>")
        )
    if result.get("reason"):
        console.print(f"[red]Unavailable:[/red] {result.get('reason')}")
    for difference in differences:
        if isinstance(difference, dict):
            line = Text("! ", style="yellow")
            line.append(str(difference.get("path") or ""))
            line.append(f" ({difference.get('kind')})", style="yellow")
            console.print(line)
            if difference.get("message"):
                console.print(Text(f"    {difference.get('message')}", style="dim"))
            owners = difference.get("owners")
            if isinstance(owners, list) and owners:
                console.print(Text(f"    owners: {', '.join(str(v) for v in owners)}", style="dim"))
            if difference.get("kind") == "value_mismatch":
                expected = difference.get("expected")
                actual = difference.get("actual")
                if not isinstance(expected, (dict, list)) and not isinstance(actual, (dict, list)):
                    console.print(Text(f"    declared: {expected!r}", style="dim"))
                    console.print(Text(f"    serving:  {actual!r}", style="dim"))
    console.print("[dim]Check is read-only. App declarations remain descriptor-owned.[/dim]")


def run_catalog_check_command(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    verbose: bool = False,
    json_output: bool = False,
) -> dict[str, object]:
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    env_proc_path = ctx.config_dir / ".env.proc"
    if not env_main_path.exists() or not env_proc_path.exists():
        raise SystemExit(
            f"Runtime env files not found under {ctx.config_dir}. "
            "Run the installer first for this workdir."
        )
    if "chat-proc" not in _compose_running_services(ctx.docker_dir, env_main_path):
        raise SystemExit(
            "chat-proc is not running for this workdir. "
            "Start the stack before checking its delegated catalog."
        )
    result = _post_local_bundle_control(
        console,
        ctx=ctx,
        env_main_path=env_main_path,
        endpoint="/internal/bundles/catalog/check",
        payload={},
        label="Delegated catalog check",
        verbose=verbose,
        require_ok_status=False,
    )
    if json_output:
        _print_json(result)
    else:
        _print_catalog_check_result(console, result)
    return result


@contextmanager
def _temporary_env(overrides: dict[str, str]):
    previous: dict[str, str | None] = {}
    for key, value in overrides.items():
        previous[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _descriptor_file_changed(source_path: Path, target_path: Path) -> bool:
    if not target_path.exists():
        return True
    try:
        return source_path.read_bytes() != target_path.read_bytes()
    except OSError:
        return True


CLI_MANAGED_ASSEMBLY_PATH_KEYS = (
    "host_kdcube_storage_path",
    "host_managed_bundles_path",
    "host_bundle_storage_path",
    "host_exec_workspace_path",
    "host_react_debug_path",
)
CLI_MANAGED_LOCAL_STORAGE_URIS = {
    ("storage", "kdcube"): {"file:///kdcube-storage", "/kdcube-storage"},
    ("storage", "bundles"): {"file:///bundle-storage", "/bundle-storage"},
}
CLI_MANAGED_SERVICE_LOG_DIR_PATHS = (
    ("platform", "services", "ingress", "log", "log_dir"),
    ("platform", "services", "proc", "log", "log_dir"),
)


def _denormalize_exported_assembly_descriptor(data: dict[str, object]) -> bool:
    changed = False
    for path in (("infra", "postgres", "host"), ("infra", "redis", "host")):
        value = _get_nested(data, *path)
        if isinstance(value, str) and value.strip() == "host.docker.internal":
            installer_mod._set_nested(data, list(path), "localhost")
            changed = True

    for key in CLI_MANAGED_ASSEMBLY_PATH_KEYS:
        value = _get_nested(data, "paths", key)
        if value is not None:
            installer_mod._set_nested(data, ["paths", key], None)
            changed = True

    for path, generated_values in CLI_MANAGED_LOCAL_STORAGE_URIS.items():
        value = _get_nested(data, *path)
        if isinstance(value, str) and value.strip() in generated_values:
            installer_mod._set_nested(data, list(path), None)
            changed = True

    for path in CLI_MANAGED_SERVICE_LOG_DIR_PATHS:
        value = _get_nested(data, *path)
        if isinstance(value, str) and value.strip() == "/logs":
            installer_mod._delete_nested(data, list(path))
            changed = True

    secret_backend = str(
        _get_nested(data, "secrets", "service", "backend") or ""
    ).strip()
    if secret_backend == "host-vault":
        # A host-vault identity and endpoint belong to one machine. A portable
        # descriptor export bootstraps through the literal private files, then
        # the recipient provisions and activates its own durable backend.
        installer_mod._set_nested(data, ["secrets", "provider"], "secrets-file")
        installer_mod._set_nested(
            data,
            ["secrets", "service", "backend"],
            "ephemeral",
        )
        for key in ("address", "server_name", "identity_dir"):
            installer_mod._set_nested(
                data,
                ["secrets", "service", "host_vault", key],
                None,
            )
        # local_service names this machine's vault home and interpreter. Null
        # it only where the source declared it, so an export gains no new key.
        if _get_nested(data, "secrets", "service", "host_vault", "local_service") is not None:
            installer_mod._set_nested(
                data,
                ["secrets", "service", "host_vault", "local_service"],
                None,
            )
        changed = True

    return changed


def _export_platform_descriptor_file(
    source: Path, target: Path, *, user_data_gate: bool | None = None
) -> tuple[int, int]:
    """Copy one platform descriptor. With ``user_data_gate`` set (a secrets-file bootstrap export),
    ``secrets.yaml`` is written already filtered, so its users root never reaches the output unless the gate
    is open. Returns (user entries left out, acquired tokens left out)."""
    if source.name == "secrets.yaml" and user_data_gate is not None:
        filtered, left_out, acquired = filter_user_secrets(
            yaml.safe_load(source.read_text(encoding="utf-8")) or {}, include_user_data=user_data_gate
        )
        if left_out or acquired:
            write_descriptor_text(target, yaml.safe_dump(filtered, sort_keys=False, allow_unicode=True))
        else:
            copy_descriptor_file(source, target)
        return left_out, acquired
    if source.name != "assembly.yaml":
        copy_descriptor_file(source, target)
        return 0, 0

    data = installer_mod.load_release_descriptor_soft(source)
    if not data or not _denormalize_exported_assembly_descriptor(data):
        copy_descriptor_file(source, target)
        return 0, 0

    write_descriptor_text(target, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return 0, 0


def _apply_platform_descriptor_file(
    source: Path,
    target: Path,
    *,
    preserve_secret_backend: bool,
) -> None:
    if source.name != "assembly.yaml" or not preserve_secret_backend:
        copy_descriptor_file(source, target)
        return
    incoming = installer_mod.load_release_descriptor_soft(source)
    current = installer_mod.load_release_descriptor_soft(target)
    current_secrets = current.get("secrets") if isinstance(current, dict) else None
    if isinstance(current_secrets, dict):
        incoming["secrets"] = current_secrets
    write_descriptor_text(target, yaml.safe_dump(incoming, sort_keys=False, allow_unicode=True))


def _configured_secrets_provider(config_dir: Path) -> str:
    assembly = installer_mod.load_release_descriptor_soft(
        config_dir / "assembly.yaml"
    )
    return installer_mod.normalize_secrets_provider(
        _get_nested(assembly, "secrets", "provider"),
        default="secrets-file",
    )


def _secret_import_summary(imported: object) -> dict[str, object]:
    return {
        "platform_secret_count": int(getattr(imported, "platform_count", 0)),
        "bundle_secret_count": int(getattr(imported, "bundle_count", 0)),
        "user_secret_count": int(getattr(imported, "user_count", 0)),
        "total_secret_count": int(getattr(imported, "total_count", 0)),
        "semantics": "upsert_present_values",
        "omitted_keys": "unchanged",
    }


def _export_platform_descriptors(
    console: Console,
    *,
    config_dir: Path,
    out_dir: Path,
    quiet: bool = False,
    include_secret_descriptor: bool = True,
    user_data_gate: bool | None = None,
) -> list[dict[str, object]]:
    files: list[dict[str, object]] = []
    for name in PLATFORM_DESCRIPTOR_FILENAMES:
        if name == "secrets.yaml" and not include_secret_descriptor:
            continue
        source = config_dir / name
        target = out_dir / name
        if not source.exists():
            raise SystemExit(f"{name} not found under runtime config directory: {config_dir}")
        out_dir.mkdir(parents=True, exist_ok=True)
        left_out, acquired = _export_platform_descriptor_file(source, target, user_data_gate=user_data_gate)
        entry: dict[str, object] = {
            "name": name,
            "source": str(source),
            "target": str(target),
            "size_bytes": target.stat().st_size,
        }
        if name == "secrets.yaml" and user_data_gate is not None:
            entry["user_entries_left_out"] = left_out
            entry["acquired_tokens_left_out"] = acquired
        files.append(entry)
    if not quiet:
        console.print("[green]Exported platform descriptors.[/green]")
        for item in files:
            console.print(f"[dim]  {item['name']}:[/dim] {item['target']}")
    return files


def _runtime_secrets_host_root(config_dir: Path) -> Path:
    """The host folder of the runtime secrets: ``secrets.runtime.root`` mapped under the config folder,
    else ``<config folder>/secrets``, resolved exactly as the installer mounts it."""
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    try:
        _, host_root = runtime_secrets_paths(
            assembly, host_config_dir=Path(config_dir).expanduser().resolve()
        )
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Invalid secrets.runtime configuration: {exc}") from exc
    return host_root


_USER_PROPS_EXPORT_SCRIPT = """
import asyncio, json, sys
from kdcube_ai_app.infra.props.manager import get_props_manager

async def main():
    excluded = json.loads(sys.argv[1])  # Connection Hub's prop prefixes: those rows never leave the database
    manager = get_props_manager()
    pool = await manager._pool()
    async with pool.acquire() as con:
        rows = await con.fetch(
            "SELECT user_id, bundle_id, key, subsystem, value_json::text AS value_json "
            f"FROM {manager._schema}.user_bundle_props "
            "WHERE NOT EXISTS (SELECT 1 FROM unnest($1::text[]) AS prefix WHERE starts_with(key, prefix)) "
            "ORDER BY user_id, bundle_id, key",
            excluded,
        )
    sys.stdout.write(json.dumps([dict(row) for row in rows], ensure_ascii=True) + "\\n")

asyncio.run(main())
"""


def _read_user_props(*, repo_root: Path, workdir: Path, config_dir: Path) -> list[dict[str, object]]:
    """user_bundle_props from inside the processor, with the runtime's own pool: no DSN on the host.
    The rows travel on stdout and are never printed."""
    env_file = config_dir / ".env"
    ctx = _build_paths_for_repo(repo_root, workdir)
    command = [*compose_command(env_file), "exec", "-T", "chat-proc",
               "python", "-c", _USER_PROPS_EXPORT_SCRIPT, json.dumps(list(EXCLUDED_USER_PROP_PREFIXES))]
    try:
        result = subprocess.run(command, cwd=ctx.docker_dir, env=installer_mod.compose_env(env_file),
                                text=True, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit("User props could not be read from the running processor.") from exc
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if result.returncode != 0 or not lines:
        raise SystemExit("User props could not be read from the running processor (is the runtime started?).")
    try:
        rows = json.loads(lines[-1])
    except ValueError as exc:
        raise SystemExit("User props could not be read from the running processor.") from exc
    if not isinstance(rows, list):
        raise SystemExit("User props could not be read from the running processor.")
    return rows


def _load_exported_user_props(source_dir: Path) -> tuple[list[dict[str, object]], int]:
    """The rows of an export's ``user-data/user_bundle_props.json``, without Connection Hub's props."""
    path = source_dir / "user-data" / "user_bundle_props.json"
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"--include-user-data needs {path} from `kdcube config export --include-user-data`.")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{path} is not readable.") from exc
    if not isinstance(document, dict):
        raise SystemExit(f"{path} is not a KDCube user props export.")
    rows = document.get("rows")
    if document.get("schema") != "kdcube.export.user_bundle_props.v1" or not isinstance(rows, list) or not all(
        isinstance(row, dict) for row in rows
    ):
        raise SystemExit(f"{path} is not a KDCube user props export.")
    return exportable_user_props(rows)


def _write_private_json(path: Path, payload: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=True, indent=2, sort_keys=True)
        stream.write("\n")
    os.chmod(path, 0o600)


def _validate_bootstrap_destination(out_dir: Path, *, replace: bool, include_user_data: bool) -> None:
    """Before a provider export discloses anything: the descriptor pair is replaced only with
    --replace-descriptor-files and is never a link, and secrets/ and the props file are new."""
    try:
        validate_existing_secret_descriptor_directory(out_dir, (), replace=replace)
    except ManagementCliError as exc:
        raise SystemExit(str(exc)) from exc
    for path in [out_dir / "secrets", *([out_dir / "user-data" / "user_bundle_props.json"] if include_user_data else [])]:
        if path.exists() or path.is_symlink():
            raise SystemExit(
                f"{path} already exists; remove it or choose another --out-dir, so the export holds only "
                "the current configuration."
            )


def _nest_platform_values(values: dict[str, str]) -> dict[str, object]:
    """``platform.*`` keys as the nested ``secrets.yaml`` the file provider reads; a key with a key below it
    cannot be nested and refuses rather than losing either value."""
    return nest_values(values, where="the platform")


def _write_bootstrap_export(
    console: Console,
    *,
    out_dir: Path,
    result: object,
    include_user_data: bool,
    source: str,
    quiet: bool = False,
) -> list[dict[str, object]]:
    """Approved provider values written exactly as a secrets-file export: ``secrets/``, the app
    secrets also as ``secrets:`` blocks in ``bundles.secrets.yaml``, ``platform.*`` in ``secrets.yaml``, and
    with ``include_user_data`` the user props. Counts only, never a name or value."""
    values = [
        (item.target.scope, item.target.bundle_id, item.target.user_id, item.target.key, item.value)
        for item in result.values
    ]
    exported = write_provider_values(out_dir, values, include_user_data=include_user_data)
    secrets_path = out_dir / "secrets.yaml"
    try:
        secrets_document = _nest_platform_values(exported.platform_values)
        if include_user_data and exported.user_secrets:
            # The users root the cloud secrets intake reads, from the same values as secrets/.
            secrets_document = merge_user_secrets(secrets_document, exported.user_secrets)
        bundles_document = merge_app_secrets({}, exported.app_secrets)
    except RuntimeSecretsExportError:
        shutil.rmtree(exported.target, ignore_errors=True)  # created by this export; a refusal leaves none
        raise
    write_descriptor_text(
        secrets_path,
        yaml.safe_dump(secrets_document, sort_keys=False, allow_unicode=True),
    )
    bundles_secrets_path = out_dir / "bundles.secrets.yaml"
    write_descriptor_text(
        bundles_secrets_path,
        yaml.safe_dump(bundles_document, sort_keys=False, allow_unicode=True),
    )
    files: list[dict[str, object]] = [
        {"name": "secrets.yaml", "source": source, "target": str(secrets_path),
         "platform_secret_count": len(exported.platform_values)},
        {"name": "bundles.secrets.yaml", "source": source, "target": str(bundles_secrets_path)},
        {"name": "secrets/", "source": source, "target": str(exported.target),
         "record_count": exported.record_count, "user_record_count": exported.user_record_count,
         "user_records_left_out": exported.user_records_left_out,
         "acquired_tokens_left_out": exported.acquired_tokens_left_out, "include_user_data": include_user_data},
    ]
    props: list[dict[str, object]] = []
    if include_user_data:
        # The runtime leaves the Connection Hub records out already; filtered again so no source can add them.
        props, props_left_out = exportable_user_props([dict(row) for row in result.user_props])
        props_path = out_dir / "user-data" / "user_bundle_props.json"
        _write_private_json(props_path, {"schema": "kdcube.export.user_bundle_props.v1", "rows": props})
        files.append({"name": "user-data/user_bundle_props.json", "target": str(props_path),
                      "row_count": len(props), "connection_hub_props_left_out": props_left_out})
    if not quiet:
        console.print("[green]Exported the configuration after one browser approval.[/green]")
        console.print(f"[dim]  secrets/:[/dim] {exported.target} ({exported.record_count} records)")
        if include_user_data:
            console.print(f"[dim]  user props:[/dim] {len(props)} rows")
    return files


def _export_runtime_secrets(
    console: Console,
    *,
    config_dir: Path,
    out_dir: Path,
    include_user_data: bool,
    quiet: bool = False,
    repo_root: Path | None = None,
    workdir: Path | None = None,
    legacy_yaml: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    """The runtime secrets folder as ``out_dir/secrets``, its app secrets also as ``secrets:`` blocks
    in ``bundles.secrets.yaml``, and with ``include_user_data`` the user props. Counts only, never a name or
    value."""
    exported = export_runtime_secrets_folder(
        _runtime_secrets_host_root(config_dir), out_dir, include_user_data=include_user_data
    )
    files: list[dict[str, object]] = [
        {
            "name": "secrets/",
            "source": "runtime secrets folder",
            "target": str(exported.target),
            "record_count": exported.record_count,
            "user_record_count": exported.user_record_count,
            "user_records_left_out": exported.user_records_left_out,
            "acquired_tokens_left_out": exported.acquired_tokens_left_out,
            "runtime_record_folders_left_out": exported.runtime_record_folders_left_out,
            "include_user_data": include_user_data,
        }
    ]
    legacy_user_entries = int((legacy_yaml or {}).get("user_entries_left_out") or 0)
    legacy_acquired = int((legacy_yaml or {}).get("acquired_tokens_left_out") or 0)
    files[0]["legacy_yaml_user_entries_left_out"] = legacy_user_entries
    files[0]["acquired_tokens_left_out"] += legacy_acquired
    secrets_path = out_dir / "secrets.yaml"
    bundles_secrets_path = out_dir / "bundles.secrets.yaml"
    try:
        # Both merged documents are built before either is written, so a refusal writes neither.
        merged_secrets = None
        if include_user_data and exported.user_secrets and secrets_path.exists():
            # The users root the cloud secrets intake reads, from the same values as secrets/.
            current_secrets = yaml.safe_load(secrets_path.read_text(encoding="utf-8")) or {}
            merged_secrets = merge_user_secrets(current_secrets, exported.user_secrets)
        merged_bundles = None
        if exported.app_secrets:
            current = (yaml.safe_load(bundles_secrets_path.read_text(encoding="utf-8"))
                       if bundles_secrets_path.exists() else {})
            merged_bundles = merge_app_secrets(current or {}, exported.app_secrets)
    except RuntimeSecretsExportError:
        # The export created this folder itself (it refuses an existing one): a refused export leaves none.
        shutil.rmtree(exported.target, ignore_errors=True)
        raise
    if merged_secrets is not None:
        write_descriptor_text(secrets_path, yaml.safe_dump(merged_secrets, sort_keys=False, allow_unicode=True))
    if merged_bundles is not None:
        write_descriptor_text(bundles_secrets_path,
                              yaml.safe_dump(merged_bundles, sort_keys=False, allow_unicode=True))
    props_count = 0
    if include_user_data:
        rows, props_left_out = exportable_user_props(
            _read_user_props(repo_root=repo_root, workdir=workdir, config_dir=config_dir))
        props_path = out_dir / "user-data" / "user_bundle_props.json"
        _write_private_json(props_path, {"schema": "kdcube.export.user_bundle_props.v1", "rows": rows})
        props_count = len(rows)
        files.append({"name": "user-data/user_bundle_props.json", "target": str(props_path), "row_count": props_count,
                      "connection_hub_props_left_out": props_left_out})
    if not quiet:
        console.print("[green]Exported the runtime secrets folder.[/green]")
        console.print(f"[dim]  secrets/:[/dim] {exported.target} ({exported.record_count} records)")
        if exported.app_secrets:
            console.print("[dim]  app secrets also written to bundles.secrets.yaml[/dim]")
        if include_user_data:
            console.print(f"[dim]  user props:[/dim] {props_count} rows")
        if exported.user_records_left_out:
            console.print(
                f"[dim]  per-user secrets left out: {exported.user_records_left_out} "
                "(add --include-user-data to export them)[/dim]"
            )
        if legacy_user_entries:
            console.print(f"[dim]  user entries of the legacy secrets.yaml left out: {legacy_user_entries}[/dim]")
        if exported.acquired_tokens_left_out or legacy_acquired:
            console.print(
                "[dim]  Connection Hub acquired tokens never exported: "
                f"{exported.acquired_tokens_left_out + legacy_acquired}[/dim]"
            )
    return files


def _apply_platform_config_descriptors(
    console: Console,
    *,
    config_dir: Path,
    descriptors_location: Path,
    dry_run: bool = False,
    quiet: bool = False,
    stage_secret_descriptor: bool = True,
    preserve_secret_backend: bool = False,
) -> list[dict[str, object]]:
    source_dir = descriptors_location.expanduser().resolve()
    if not source_dir.exists() or not source_dir.is_dir():
        raise SystemExit(f"Descriptor directory not found: {source_dir}")

    incoming = installer_mod.load_release_descriptor(source_dir / "assembly.yaml")
    if preserve_secret_backend:
        current = installer_mod.load_release_descriptor(config_dir / "assembly.yaml")
        if isinstance(current.get("secrets"), dict):
            incoming["secrets"] = current["secrets"]
    try:
        host_runtime_compose_environment(incoming, host_config_dir=config_dir.resolve())
    except HostVaultConfigurationError as exc:
        raise SystemExit(f"Invalid secrets.runtime configuration: {exc}") from exc

    files: list[dict[str, object]] = []
    for name in PLATFORM_DESCRIPTOR_FILENAMES:
        if name == "secrets.yaml" and not stage_secret_descriptor:
            continue
        source = source_dir / name
        target = config_dir / name
        if not source.exists():
            raise SystemExit(f"{name} not found under {source_dir}")
        changed = _descriptor_file_changed(source, target)
        files.append(
            {
                "name": name,
                "source": str(source),
                "target": str(target),
                "changed": changed,
            }
        )
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            _apply_platform_descriptor_file(
                source,
                target,
                preserve_secret_backend=preserve_secret_backend,
            )

    if not quiet:
        if dry_run:
            console.print("[yellow]Dry run: platform descriptors were not modified.[/yellow]")
        else:
            console.print(f"[green]Applied platform descriptors:[/green] {source_dir}")
        for item in files:
            marker = "changed" if item["changed"] else "unchanged"
            console.print(f"[dim]  {item['name']}:[/dim] {marker}")
    return files


def _regenerate_runtime_config_from_descriptors(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    quiet: bool = False,
) -> None:
    config_dir = workdir / "config"
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    frontend_data = _get_nested(assembly, "frontend")
    use_frontend = bool(
        isinstance(frontend_data, dict)
        and (_get_nested(frontend_data, "build", "repo") or frontend_data.get("image"))
    )
    env_overrides = {
        "KDCUBE_DESCRIPTORS_LOCATION": str(config_dir.resolve()),
        "KDCUBE_ASSEMBLY_DESCRIPTOR_PATH": str((config_dir / "assembly.yaml").resolve()),
        "KDCUBE_SECRETS_DESCRIPTOR_PATH": str((config_dir / "secrets.yaml").resolve()),
        "KDCUBE_BUNDLES_DESCRIPTOR_PATH": str((config_dir / "bundles.yaml").resolve()),
        "KDCUBE_BUNDLES_SECRETS_PATH": str((config_dir / "bundles.secrets.yaml").resolve()),
        "KDCUBE_GATEWAY_DESCRIPTOR_PATH": str((config_dir / "gateway.yaml").resolve()),
        "KDCUBE_ASSEMBLY_USER_SUPPLIED": "0",
        "KDCUBE_ASSEMBLY_USE_BUNDLES": "1" if bool(_get_nested(assembly, "bundles")) else "0",
        "KDCUBE_ASSEMBLY_USE_FRONTEND": "1" if use_frontend else "0",
        "KDCUBE_ASSEMBLY_USE_PLATFORM": "0",
        "KDCUBE_USE_BUNDLES_DESCRIPTOR": "1",
        "KDCUBE_USE_BUNDLES_SECRETS": "1",
        "KDCUBE_INIT_PREPARE_ONLY": "1",
        "KDCUBE_CLI_NONINTERACTIVE": "1",
    }
    with _temporary_env(env_overrides):
        run_installer(
            Console(file=_NullWriter()) if quiet else console,
            repo_root=repo_root,
            workdir=workdir,
            mode="skip",
            release_ref=None,
            docker_namespace=None,
            dry_run=True,
            runtime_workdir=workdir,
        )


def apply_config_descriptors(
    console: Console,
    *,
    workdir: Path,
    descriptors_location: Path,
    include_platform_descriptors: bool = False,
    dry_run: bool = False,
    reload_changed: bool = False,
    repo_root: Path | None = None,
    verbose: bool = False,
    quiet: bool = False,
    stage_secret_descriptors: bool = True,
) -> dict[str, object]:
    config_dir = _canonical_descriptor_dir_from_initialized_workdir(workdir)
    if config_dir is None:
        raise SystemExit(
            f"Workdir is not initialized: {workdir}\n"
            "`kdcube config import` only operates on an existing runtime created by `kdcube init`."
        )

    source_dir = descriptors_location.expanduser().resolve()
    if not (source_dir / "bundles.yaml").exists():
        raise SystemExit(f"bundles.yaml not found under {source_dir}")
    if include_platform_descriptors:
        missing_platform = [name for name in PLATFORM_DESCRIPTOR_FILENAMES if not (source_dir / name).exists()]
        if missing_platform:
            raise SystemExit(
                "Platform descriptor import requires the full platform descriptor set. "
                f"Missing under {source_dir}: {', '.join(missing_platform)}"
            )
    platform_files: list[dict[str, object]] = []
    if include_platform_descriptors:
        platform_files = _apply_platform_config_descriptors(
            console,
            config_dir=config_dir,
            descriptors_location=source_dir,
            dry_run=dry_run,
            quiet=quiet,
            stage_secret_descriptor=stage_secret_descriptors,
            preserve_secret_backend=not stage_secret_descriptors,
        )

    bundle_result = apply_bundle_config_descriptors(
        console,
        workdir=workdir,
        descriptors_location=source_dir,
        dry_run=dry_run,
        reload_changed=reload_changed,
        repo_root=repo_root,
        verbose=verbose,
        quiet=quiet,
        stage_secret_descriptor=stage_secret_descriptors,
    )

    regenerated = False
    if include_platform_descriptors and not dry_run:
        resolved_repo = repo_root or _resolve_subcommand_repo(
            str(DEFAULT_DIR),
            workdir=workdir,
            path_provided=False,
        )
        _regenerate_runtime_config_from_descriptors(
            console,
            repo_root=resolved_repo,
            workdir=workdir,
            quiet=quiet,
        )
        regenerated = True
        if not quiet:
            console.print(
                "[dim]Runtime env/config files regenerated. Restart the stack for service-level "
                f"descriptor changes to take effect: kdcube refresh --workdir {workdir}[/dim]"
            )

    if not dry_run:
        installer_mod.prepare_runtime_secrets(config_dir)

    return {
        "status": "dry-run" if dry_run else "ok",
        "workdir": str(workdir),
        "descriptors_location": str(source_dir),
        "include_platform_descriptors": include_platform_descriptors,
        "platform_files": platform_files,
        "bundle_result": bundle_result,
        "runtime_config_regenerated": regenerated,
        "secret_descriptors_staged": stage_secret_descriptors,
    }


def _find_bundle_item(data: object, bundle_id: str) -> tuple[dict[str, object] | None, str | None]:
    items, default_id = _bundle_items_from_descriptor(data)
    for item in items:
        if str(item.get("id") or "").strip() == bundle_id:
            return item, default_id
    return None, default_id


def _host_path_for_runtime_bundle_path(runtime_path: str, workdir: Path) -> str | None:
    value = str(runtime_path or "").strip()
    if not value:
        return None
    host_root, container_root = _bundle_runtime_roots(workdir)
    if host_root is None or not _is_container_visible_path(value, container_root):
        host_root, container_root = _managed_bundle_runtime_roots(workdir)
        if host_root is None or not _is_container_visible_path(value, container_root):
            return None
    normalized = posixpath.normpath(value.replace("\\", "/"))
    root = posixpath.normpath(container_root.rstrip("/") or "/")
    if normalized == root:
        return str(host_root)
    rel = normalized[len(root):].lstrip("/")
    if not rel:
        return str(host_root)
    return str(host_root.joinpath(*rel.split("/")))


def _resolve_local_git_commit(path: str | None, ref: str | None) -> str | None:
    if not path or not ref:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=DOCKER_STATUS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = (proc.stdout or "").strip()
    return value if proc.returncode == 0 and value else None


def _source_summary(
    entry: dict[str, object] | None,
    *,
    host_path: str | None = None,
) -> dict[str, object]:
    if not entry:
        return {"mode": "missing"}
    if entry.get("repo"):
        source = {
            "mode": "git",
            "repository": entry.get("repo"),
            "ref": entry.get("ref"),
            "subdir": entry.get("subdir"),
            "path": entry.get("path"),
        }
        if entry.get("git_commit"):
            source["git_commit"] = entry.get("git_commit")
        return source
    activation = entry.get("activation")
    activation_commit = (
        str(activation.get("commit") or "").strip()
        if isinstance(activation, dict)
        else ""
    )
    if activation_commit:
        source = {
            "mode": "snapshot",
            "mounted_path": entry.get("path"),
            "ref": activation_commit,
        }
        resolved_commit = _resolve_local_git_commit(host_path, activation_commit)
        if resolved_commit:
            source["commit"] = resolved_commit
        return source
    return {
        "mode": "local-path",
        "path": entry.get("path"),
    }


def _attestation_value(value: object) -> object:
    return value if value not in (None, "") else None


def _source_comparison(
    *,
    expected_scope: str,
    expected_field: str,
    expected: object,
    actual_scope: str,
    actual_field: str,
    actual: object,
) -> dict[str, object]:
    expected_value = _attestation_value(expected)
    actual_value = _attestation_value(actual)
    if expected_value is None or actual_value is None:
        status = "UNKNOWN"
    elif expected_value == actual_value:
        status = "MATCH"
    else:
        status = "MISMATCH"
    return {
        "status": status,
        "expected_scope": expected_scope,
        "expected_field": expected_field,
        "expected": expected_value,
        "actual_scope": actual_scope,
        "actual_field": actual_field,
        "actual": actual_value,
    }


def _bundle_source_attestation(
    descriptor_source: dict[str, object],
    live: dict[str, object] | None,
) -> dict[str, object]:
    comparisons: list[dict[str, object]] = []
    process = live.get("process") if isinstance(live, dict) else None
    loaded = process.get("loaded") if isinstance(process, dict) else None
    server_source = loaded.get("source") if isinstance(loaded, dict) else None
    if not isinstance(server_source, dict):
        server_source = live.get("source") if isinstance(live, dict) else None
    server_source = server_source if isinstance(server_source, dict) else {}

    comparisons.append(
        _source_comparison(
            expected_scope="descriptor",
            expected_field="mode",
            expected=descriptor_source.get("mode"),
            actual_scope="chat-proc",
            actual_field="source.mode",
            actual=server_source.get("mode"),
        )
    )
    descriptor_fields = {
        "git": ("repository", "ref", "subdir", "git_commit"),
        "snapshot": ("mounted_path", "ref", "commit"),
        "local-path": ("path",),
    }.get(str(descriptor_source.get("mode") or ""), ())
    for field in descriptor_fields:
        expected = descriptor_source.get(field)
        if expected in (None, ""):
            continue
        comparisons.append(
            _source_comparison(
                expected_scope="descriptor",
                expected_field=field,
                expected=expected,
                actual_scope="chat-proc",
                actual_field=f"source.{field}",
                actual=server_source.get(field),
            )
        )

    widget = live.get("widget") if isinstance(live, dict) else None
    widget_source = widget.get("source") if isinstance(widget, dict) else None
    if not isinstance(widget_source, dict) or not widget_source:
        comparisons.append(
            _source_comparison(
                expected_scope="chat-proc",
                expected_field="source",
                expected=server_source or None,
                actual_scope="widget",
                actual_field="source",
                actual=None,
            )
        )
    else:
        identity_fields = (
            "mode",
            "repository",
            "subdir",
            "ref",
            "commit",
            "tree",
            "head",
            "git_commit",
            "path",
            "mounted_path",
            "dirty",
            "error",
        )
        compared = False
        for field in identity_fields:
            if field not in server_source and field not in widget_source:
                continue
            compared = True
            comparisons.append(
                _source_comparison(
                    expected_scope="chat-proc",
                    expected_field=f"source.{field}",
                    expected=server_source.get(field),
                    actual_scope="widget",
                    actual_field=f"source.{field}",
                    actual=widget_source.get(field),
                )
            )
        if not compared:
            comparisons.append(
                _source_comparison(
                    expected_scope="chat-proc",
                    expected_field="source",
                    expected=server_source or None,
                    actual_scope="widget",
                    actual_field="source",
                    actual=widget_source or None,
                )
            )

    statuses = {str(item["status"]) for item in comparisons}
    overall = "MISMATCH" if "MISMATCH" in statuses else ("UNKNOWN" if "UNKNOWN" in statuses else "MATCH")
    return {
        "status": overall,
        "mismatch": overall == "MISMATCH",
        "comparisons": comparisons,
    }


def _bundle_status_exit_code(status: dict[str, object]) -> int:
    attestation = status.get("attestation")
    return 1 if isinstance(attestation, dict) and attestation.get("status") == "MISMATCH" else 0


def _runtime_proc_status(ctx: installer_mod.PathsContext, env_main_path: Path) -> dict[str, object]:
    running = _compose_running_services(ctx.docker_dir, env_main_path)
    return {
        "chat_proc_running": "chat-proc" in running,
        "running_services": sorted(running),
    }


# The gateway's default anonymous burst is 10 requests per 60 s. On a chat-proc without the batched form,
# per-app calls are paced across burst windows: at most this many requests per window (the rejected batch counts
# in the first), then the rest of the window is waited out, and the total extra wait is bounded. An app still not
# asked when the bound is reached is reported as not probed (coordinator, 2026-12-01: nothing passes unchecked).
PER_APP_REQUESTS_PER_WINDOW = 8
BURST_WINDOW_SECONDS = 60.0
PER_APP_MAX_EXTRA_WAIT_SECONDS = 120.0


def _batch_status_unsupported(answer: object) -> bool:
    """True when chat-proc rejected the batched form because it predates it (its request model still requires
    ``bundle_id``: FastAPI answers 422 naming that field), as opposed to a refused or failed probe."""
    if not isinstance(answer, dict) or answer.get("available") is not False:
        return False
    text = json.dumps(answer.get("raw")) if answer.get("raw") is not None else str(answer.get("reason") or "")
    text = text + str(answer.get("reason") or "")
    return '"bundle_id"' in text and ('"missing"' in text or "field required" in text.lower())


def _refused_by_burst_limit(answer: object) -> bool:
    return isinstance(answer, dict) and answer.get("available") is False and "Burst limit" in str(answer.get("reason"))


def _paced_per_app_status(
    ctx: installer_mod.PathsContext,
    env_main_path: Path,
    bundle_ids: list[str],
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, dict[str, object]]:
    """Ask each app on its own, paced across burst windows (see PER_APP_REQUESTS_PER_WINDOW)."""
    result: dict[str, dict[str, object]] = {}
    pending = list(bundle_ids)
    window_start, used, windows, waited = clock(), 1, 1, 0.0  # the rejected batch used one request
    attempts_left = len(bundle_ids) + 4  # refusals never loop: each costs an attempt
    while pending and attempts_left > 0:
        attempts_left -= 1
        if used >= PER_APP_REQUESTS_PER_WINDOW:
            wait = max(0.0, BURST_WINDOW_SECONDS - (clock() - window_start))
            if waited + wait > PER_APP_MAX_EXTRA_WAIT_SECONDS:
                break
            sleep(wait)
            waited += wait
            window_start, used, windows = clock(), 0, windows + 1
        bundle_id = pending[0]
        single = _live_bundle_status(ctx, env_main_path, bundle_id=bundle_id)
        used += 1
        if _refused_by_burst_limit(single):
            used = PER_APP_REQUESTS_PER_WINDOW  # the window is spent: wait it out, then ask this app again
            continue
        pending.pop(0)
        result[bundle_id] = single
    for bundle_id in pending:
        result[bundle_id] = {
            "available": False, "chat_proc_running": True, "not_probed": True,
            "reason": (f"not probed: this chat-proc predates batched status, and per-app calls paced across "
                       f"{windows} burst window(s) reached the {PER_APP_MAX_EXTRA_WAIT_SECONDS:g} s bound"),
        }
    for answer in result.values():
        if isinstance(answer, dict):
            answer["probe"] = "per_app"
            answer["probe_windows"] = windows
    return result


def _live_bundles_status(
    ctx: installer_mod.PathsContext,
    env_main_path: Path,
    *,
    bundle_ids: list[str],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, dict[str, object]]:
    """Live status of several apps in ONE ``docker compose exec`` and ONE request: the in-container probe
    is an anonymous caller, and one request per app tripped the gateway's anonymous burst limit. A probe that
    fails yields the same ``available: false`` answer for every id.

    A chat-proc built from a platform that predates the batched form rejects it (422, ``bundle_id`` required);
    then each app is asked on its own, as before, paced across burst windows with a bounded extra wait (any app
    still not asked is reported as not probed). Every answer names the form used as ``probe``: ``batched`` or
    ``per_app`` (with ``probe_windows``)."""
    batch = _live_bundle_status(ctx, env_main_path, bundle_id="", bundle_ids=bundle_ids)
    answers = batch.get("bundles") if isinstance(batch, dict) else None
    if not isinstance(answers, dict) and _batch_status_unsupported(batch):
        return _paced_per_app_status(ctx, env_main_path, bundle_ids, sleep=sleep, clock=clock)
    if not isinstance(answers, dict):
        return {bundle_id: {**dict(batch), "probe": "batched"} for bundle_id in bundle_ids}
    result: dict[str, dict[str, object]] = {}
    for bundle_id in bundle_ids:
        answer = answers.get(bundle_id)
        if isinstance(answer, dict):
            answer.setdefault("available", True)
            answer.setdefault("chat_proc_running", True)
            answer["probe"] = "batched"
            result[bundle_id] = answer
        else:
            result[bundle_id] = {"available": False, "chat_proc_running": True, "probe": "batched",
                                 "reason": "status endpoint returned no answer for this app"}
    return result


def _live_bundle_status(
    ctx: installer_mod.PathsContext, env_main_path: Path, *, bundle_id: str, bundle_ids: list[str] | None = None
) -> dict[str, object]:
    runtime = _runtime_proc_status(ctx, env_main_path)
    if not runtime.get("chat_proc_running"):
        return {
            "available": False,
            "chat_proc_running": False,
            "reason": "chat-proc is not running",
        }

    payload = json.dumps({"bundle_ids": list(bundle_ids)} if bundle_ids else {"bundle_id": bundle_id})
    script = "\n".join(
        [
            "import json,sys,urllib.request,urllib.error",
            f"data={payload!r}.encode('utf-8')",
            "req=urllib.request.Request(",
            "    'http://127.0.0.1:8020/internal/bundles/status',",
            "    data=data,",
            "    headers={'content-type':'application/json'},",
            "    method='POST',",
            ")",
            "try:",
            "    resp=urllib.request.urlopen(req, timeout=15)",
            "    sys.stdout.write(resp.read().decode('utf-8'))",
            "except urllib.error.HTTPError as e:",
            "    sys.stdout.write(e.read().decode('utf-8'))",
            "    sys.exit(2)",
        ]
    )
    cmd = [
        *compose_command(env_main_path),
        "exec",
        "-T",
        "chat-proc",
        "python",
        "-c",
        script,
    ]
    try:
        raw = _docker_output(cmd, env=_compose_env_from_cmd(cmd), cwd=ctx.docker_dir)
    except SystemExit as exc:
        return {
            "available": False,
            "chat_proc_running": True,
            "reason": str(exc),
        }
    try:
        payload_obj = json.loads(raw)
    except Exception:
        return {
            "available": False,
            "chat_proc_running": True,
            "reason": "status endpoint returned non-JSON output",
            "raw": raw,
        }
    if isinstance(payload_obj, dict):
        payload_obj.setdefault("available", True)
        payload_obj.setdefault("chat_proc_running", True)
        return payload_obj
    return {
        "available": False,
        "chat_proc_running": True,
        "reason": "status endpoint returned an unexpected JSON shape",
        "raw": payload_obj,
    }


def _collect_bundle_status(
    *,
    repo_root: Path,
    workdir: Path,
    bundle_id: str,
    include_live: bool = True,
    include_live_manifest: bool = False,
    live: dict[str, object] | None = None,
    runtime: dict[str, object] | None = None,
) -> dict[str, object]:
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    bundles_path = ctx.config_dir / "bundles.yaml"
    if not bundles_path.exists():
        raise SystemExit(
            f"bundles.yaml not found at {bundles_path}.\n"
            "Initialize the workdir first."
        )

    bundles_data = installer_mod.load_release_descriptor(bundles_path)
    entry, _default_id = _find_bundle_item(bundles_data, bundle_id)
    runtime_path = str((entry or {}).get("path") or "").strip()
    host_path = _host_path_for_runtime_bundle_path(runtime_path, workdir) if runtime_path else None
    source = _source_summary(entry, host_path=host_path)
    host_path_exists = None
    if host_path:
        host_path_exists = Path(host_path).exists()

    secrets_entry = None
    bundles_secrets_path = ctx.config_dir / "bundles.secrets.yaml"
    if bundles_secrets_path.exists():
        try:
            secrets_data = installer_mod.load_release_descriptor(bundles_secrets_path)
            secrets_entry, _ = _find_bundle_item(secrets_data, bundle_id)
        except Exception:
            secrets_entry = None

    result: dict[str, object] = {
        "bundle_id": bundle_id,
        "workdir": str(workdir),
        "descriptor": str(bundles_path),
        "declared": entry is not None,
        "entry": entry or None,
        "source": source,
        "runtime_path": runtime_path or None,
        "host_path": host_path,
        "host_path_exists": host_path_exists,
        "secrets_declared": secrets_entry is not None,
    }

    if include_live:
        if not env_main_path.exists():
            result["runtime"] = {
                "chat_proc_running": False,
                "reason": f"runtime env file not found: {env_main_path}",
            }
        else:
            result["runtime"] = runtime if runtime is not None else _runtime_proc_status(ctx, env_main_path)
            if include_live_manifest:
                result["live"] = live if live is not None else _live_bundle_status(ctx, env_main_path,
                                                                                    bundle_id=bundle_id)
                result["attestation"] = _bundle_source_attestation(
                    source,
                    result["live"] if isinstance(result["live"], dict) else None,
                )
    return result


def _collect_bundles_status(*, repo_root: Path, workdir: Path, bundle_ids: list[str]) -> dict[str, object]:
    """``kdcube bundle status --apps a,b --live``: every app's status and attestation from one live request."""
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    runtime = _runtime_proc_status(ctx, env_main_path) if env_main_path.exists() else None
    live = _live_bundles_status(ctx, env_main_path, bundle_ids=bundle_ids) if runtime is not None else {}
    return {"apps": {bundle_id: _collect_bundle_status(repo_root=repo_root, workdir=workdir, bundle_id=bundle_id,
                                                       include_live=True, include_live_manifest=True,
                                                       live=live.get(bundle_id), runtime=runtime)
                     for bundle_id in bundle_ids}}


def _format_bool(value: object) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "unknown"


def print_bundle_status(console: Console, status: dict[str, object]) -> None:
    def out(*args, **kwargs) -> None:
        # Never wrap: a verifier reads each label with its value on one line, and a long value (a 64-character
        # signature, a path) wrapped onto the next line read as empty.
        console.print(*args, soft_wrap=True, **kwargs)

    out("[bold]Bundle Status[/bold]")
    out(f"[dim]Bundle:[/dim] {status.get('bundle_id')}")
    out(f"[dim]Declared in staged descriptor:[/dim] {_format_bool(status.get('declared'))}")
    out(f"[dim]Descriptor:[/dim] {status.get('descriptor')}")

    source = status.get("source") if isinstance(status.get("source"), dict) else {}
    out(f"[dim]Source mode:[/dim] {source.get('mode') if isinstance(source, dict) else 'unknown'}")
    if status.get("runtime_path"):
        out(f"[dim]Runtime path:[/dim] {status.get('runtime_path')}")
    if status.get("host_path"):
        out(f"[dim]Host path:[/dim] {status.get('host_path')}")
        out(f"[dim]Host path exists:[/dim] {_format_bool(status.get('host_path_exists'))}")
    if isinstance(source, dict) and source.get("repo"):
        out(f"[dim]Git repo:[/dim] {source.get('repo')}")
        out(f"[dim]Git ref:[/dim] {source.get('ref') or 'unset'}")
        if source.get("subdir"):
            out(f"[dim]Git subdir:[/dim] {source.get('subdir')}")
    out(f"[dim]Secrets entry:[/dim] {_format_bool(status.get('secrets_declared'))}")

    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else None
    if runtime is None:
        return
    out("\n[bold]Runtime[/bold]")
    out(f"[dim]chat-proc running:[/dim] {_format_bool(runtime.get('chat_proc_running'))}")
    if runtime.get("reason"):
        out(f"[yellow]Runtime check limited:[/yellow] {runtime.get('reason')}")

    live = status.get("live") if isinstance(status.get("live"), dict) else None
    if live is None:
        return
    out("\n[bold]Loaded Bundle Source[/bold]")
    if not live.get("available"):
        out(f"[yellow]Live status unavailable:[/yellow] {live.get('reason') or 'unknown'}")
        return
    out(f"[dim]Declared in live registry:[/dim] {_format_bool(live.get('declared'))}")
    out(f"[dim]Prepared in this proc:[/dim] {_format_bool(live.get('loaded'))}")
    out(f"[dim]Path exists in proc:[/dim] {_format_bool(live.get('path_exists'))}")
    if live.get("authority"):
        out(f"[dim]Authority:[/dim] {live.get('authority')}")
    if live.get("last_error"):
        err = live.get("last_error")
        if isinstance(err, dict):
            out(f"[red]Last error:[/red] {err.get('type')}: {err.get('message')}")
            if err.get("where"):
                out(f"[dim]Where:[/dim] {err.get('where')}")
        else:
            out(f"[red]Last error:[/red] {err}")
    process = live.get("process") if isinstance(live.get("process"), dict) else {}
    out(
        f"[dim]Process:[/dim] component={process.get('component') or 'unknown'} "
        f"instance_id={process.get('instance_id') or 'unknown'} pid={process.get('pid') or 'unknown'}"
    )
    loaded = process.get("loaded") if isinstance(process.get("loaded"), dict) else {}
    server_source = loaded.get("source") if isinstance(loaded.get("source"), dict) else {}
    for field, value in server_source.items():
        out(f"[dim]chat-proc source.{field}:[/dim] {value}")
    # What this proc process's request path and Data Bus consumers load for the app.
    consumers = live.get("consumers") if isinstance(live.get("consumers"), dict) else None
    if consumers is not None:
        if consumers.get("refused"):
            out(f"[red]Request path and Data Bus (this proc):[/red] refused ({consumers.get('refused')})")
        else:
            out(f"[dim]Request path and Data Bus load (this proc):[/dim] {consumers.get('path') or 'unknown'}")
        if consumers.get("prepared_commit"):
            out(f"[dim]Prepared snapshot commit (this proc):[/dim] {consumers.get('prepared_commit')}")
    widget = live.get("widget") if isinstance(live.get("widget"), dict) else None
    if widget is None:
        out(
            "[dim]Widget publication:[/dim] none published "
            "(a reload removes it until the app's UI deploy republishes it; check again shortly; "
            "if it stays missing, check the app's UI deploy log)"
        )
    else:
        out(f"[dim]Widget deployment signature:[/dim] {widget.get('deployment_signature') or 'unknown'}")
        widget_source = widget.get("source") if isinstance(widget.get("source"), dict) else {}
        for field, value in widget_source.items():
            out(f"[dim]widget source.{field}:[/dim] {value}")

    attestation = status.get("attestation") if isinstance(status.get("attestation"), dict) else None
    if attestation is not None:
        state = str(attestation.get("status") or "UNKNOWN")
        style = "red" if state == "MISMATCH" else ("yellow" if state == "UNKNOWN" else "green")
        out(f"\n[bold]Source Attestation[/bold] [{style}]{state}[/{style}]")
        for comparison in attestation.get("comparisons") or []:
            if not isinstance(comparison, dict):
                continue
            out(
                f"{comparison.get('status')}: "
                f"{comparison.get('expected_scope')}.{comparison.get('expected_field')}="
                f"{json.dumps(comparison.get('expected'), sort_keys=True)}; "
                f"{comparison.get('actual_scope')}.{comparison.get('actual_field')}="
                f"{json.dumps(comparison.get('actual'), sort_keys=True)}"
            )


def _bundle_reload_summary_lines(
    result: dict[str, object],
    *,
    descriptor_path: Path,
    bundle_id: str,
    payload: dict[str, object] | None = None,
) -> list[str]:
    lines = [
        "Bundle reload accepted.",
        f"Bundle: {bundle_id}",
        f"Descriptor: {descriptor_path}",
    ]
    authority = str(result.get("authority") or "").strip()
    if authority:
        lines.append(f"Authority: {authority}")
    receivers = result.get("broadcast_receivers")
    if receivers is not None:
        lines.append(f"Broadcast receivers: {receivers}")
    eviction = result.get("eviction")
    if isinstance(eviction, dict) and eviction:
        parts = [f"{key}={value}" for key, value in sorted(eviction.items())]
        lines.append("Eviction: " + ", ".join(parts))
    elif eviction is not None:
        lines.append(f"Eviction: {eviction}")
    # What loaded, read from the receipt and checked against the pin.
    lines.extend(bundle_activation.activation_lines(result, payload or {"bundle_id": bundle_id}))
    activation = result.get("activation")
    if isinstance(activation, dict) and activation.get("mode") == "snapshot":
        lines.append("The next request will re-import that bundle from the snapshot above.")
    else:
        lines.append("The next request will re-import that bundle from the runtime workspace descriptor path.")
    return lines


def _print_bundle_reload_summary(
    console: Console,
    result: dict[str, object],
    *,
    descriptor_path: Path,
    bundle_id: str,
) -> None:
    lines = _bundle_reload_summary_lines(result, descriptor_path=descriptor_path, bundle_id=bundle_id)
    if not lines:
        return
    console.print(f"[green]{lines[0]}[/green]")
    for line in lines[1:]:
        console.print(f"[dim]{line}[/dim]")


def _post_local_bundle_control(
    console: Console,
    *,
    ctx: PathsContext,
    env_main_path: Path,
    endpoint: str,
    payload: dict[str, object],
    label: str,
    verbose: bool,
    require_ok_status: bool = True,
) -> dict[str, object]:
    payload_json = json.dumps(payload)
    script = (
        "import json,sys,urllib.request;"
        f"data={payload_json!r}.encode('utf-8');"
        "req=urllib.request.Request("
        f"'http://127.0.0.1:8020{endpoint}',"
        "data=data,"
        "headers={'content-type':'application/json'},"
        "method='POST');"
        "resp=urllib.request.urlopen(req);"
        "sys.stdout.write(resp.read().decode('utf-8'))"
    )
    cmd = [
        *compose_command(env_main_path),
        "exec",
        "-T",
        "chat-proc",
        "python",
        "-c",
        script,
    ]
    raw = _run_compose_capture(
        console,
        cmd,
        cwd=ctx.docker_dir,
        label=label,
        verbose=verbose,
    )
    try:
        result = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        if verbose and raw:
            raise SystemExit(f"{label} returned non-JSON output.") from exc
        detail = _tail_process_text(raw)
        message = f"{label} returned non-JSON output."
        if detail:
            message += f"\n{detail}"
        message += "\nRerun with --verbose to see the raw docker compose command and full proc output."
        raise SystemExit(message) from exc
    if not isinstance(result, dict):
        raise SystemExit(f"{label} returned an unexpected response shape.")
    if require_ok_status and result.get("status") != "ok":
        detail = json.dumps(result, ensure_ascii=False, indent=2)
        raise SystemExit(f"{label} failed.\n{detail}")
    return result


def _descriptor_bundle_path(descriptor_path: Path, bundle_id: str) -> str:
    """The container path a descriptor entry declares, or "" for a git-backed or pathless entry."""
    text = descriptor_path.read_text()
    data = yaml.safe_load(text) if descriptor_path.suffix.lower() in {".yaml", ".yml"} else json.loads(text)
    for spec in _iter_bundle_specs(data if isinstance(data, dict) else None):
        if str(spec.get("id") or "") == bundle_id:
            return str(spec.get("path") or "").strip() if not _has_value(spec.get("repo")) else ""
    return ""


def reload_bundle_from_descriptor(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    bundle_id: str,
    verbose: bool = False,
    json_output: bool = False,
    quiet: bool = False,
    commit: str | None = None,
    expect: str | None = None,
) -> dict[str, object]:
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    env_proc_path = ctx.config_dir / ".env.proc"
    if not env_main_path.exists() or not env_proc_path.exists():
        raise SystemExit(
            f"Runtime env files not found under {ctx.config_dir}. "
            "Run the installer first for this workdir."
        )

    env_main = installer_mod.load_env_file(env_main_path)
    env_proc = installer_mod.load_env_file(env_proc_path)
    descriptor_path = _resolve_bundle_reload_source(env_main, env_proc)
    bundle_ids = _load_bundle_ids_from_descriptor(descriptor_path)
    if bundle_id not in bundle_ids:
        known = ", ".join(sorted(bundle_ids)) or "<none>"
        raise SystemExit(
            f"Bundle '{bundle_id}' is not declared in {descriptor_path}. "
            f"Known bundles: {known}"
        )

    # An activation at a commit pins the ref on this host first, so a
    # ref that moves before the proc reads it is refused there, not loaded.
    host_bundle_path: Path | None = None
    if commit:
        host_root, container_root = _bundle_runtime_roots(workdir)
        host_bundle_path = bundle_activation.host_path_for(
            _descriptor_bundle_path(descriptor_path, bundle_id),
            host_root=host_root,
            container_root=container_root,
        )
    payload, pin_lines = bundle_activation.activation_payload(
        bundle_id=bundle_id, commit=commit, expect=expect, host_path=host_bundle_path
    )

    running = _compose_running_services(ctx.docker_dir, env_main_path)
    if "chat-proc" not in running:
        raise SystemExit(
            "chat-proc is not running for this workdir. "
            "Start the stack first, then rerun --bundle-reload."
        )

    if not quiet and not json_output:
        console.print(
            f"[dim]Reloading bundle[/dim] {bundle_id}\n"
            f"[dim]Descriptor[/dim] {descriptor_path}"
        )
        for line in pin_lines:
            console.print(f"[dim]{line}[/dim]")
    result = _post_local_bundle_control(
        console,
        ctx=ctx,
        env_main_path=env_main_path,
        endpoint="/internal/bundles/reload-authority",
        payload=payload,
        label="Bundle reload",
        verbose=verbose,
    )
    result.setdefault(
        "messages",
        _bundle_reload_summary_lines(result, descriptor_path=descriptor_path, bundle_id=bundle_id, payload=payload),
    )
    if json_output:
        _print_json(result)
    elif not quiet:
        _print_bundle_reload_summary(
            console,
            result,
            descriptor_path=descriptor_path,
            bundle_id=bundle_id,
        )
    return result


def deprovision_bundle_in_runtime(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    bundle_id: str,
    operation_id: str,
    purge_data: bool,
    force_retire: bool = False,
    verbose: bool = False,
    quiet: bool = False,
) -> dict[str, object]:
    """Run app-owned cleanup before descriptor authority is removed."""
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    env_proc_path = ctx.config_dir / ".env.proc"
    if not env_main_path.exists() or not env_proc_path.exists():
        raise SystemExit(
            f"Runtime env files not found under {ctx.config_dir}. "
            "Run the installer first for this workdir."
        )

    env_main = installer_mod.load_env_file(env_main_path)
    env_proc = installer_mod.load_env_file(env_proc_path)
    descriptor_path = _resolve_bundle_reload_source(env_main, env_proc)
    if bundle_id not in _load_bundle_ids_from_descriptor(descriptor_path):
        raise SystemExit(
            f"Bundle '{bundle_id}' is absent from {descriptor_path}; "
            "deprovision must run before descriptor removal."
        )

    running = _compose_running_services(ctx.docker_dir, env_main_path)
    if "chat-proc" not in running:
        if purge_data:
            raise SystemExit(
                "--purge-data requires the target chat-proc to be running so the installed "
                "app can execute its guarded deprovision hook."
            )
        if not quiet:
            console.print(
                "[yellow]App deprovision not run:[/yellow] chat-proc is stopped; "
                "app-owned cleanup may be incomplete."
            )
        return {
            "status": "not_run",
            "bundle_id": bundle_id,
            "operation_id": operation_id,
            "reason": "runtime_stopped",
            "cleanup_incomplete": True,
        }

    try:
        result = _post_local_bundle_control(
            console,
            ctx=ctx,
            env_main_path=env_main_path,
            endpoint="/internal/bundles/deprovision",
            payload={
                "bundle_id": bundle_id,
                "operation_id": operation_id,
                "purge_data": bool(purge_data),
            },
            label="Bundle deprovision",
            verbose=verbose,
        )
    except SystemExit as exc:
        if not force_retire:
            raise
        if not quiet:
            console.print(
                "[yellow]App cleanup failed; continuing because --force-retire was supplied.[/yellow]"
            )
        return {
            "status": "forced_retirement",
            "bundle_id": bundle_id,
            "operation_id": operation_id,
            "cleanup_incomplete": True,
            "error": str(exc),
        }

    if not quiet:
        if result.get("hook_present"):
            label = "purged permitted app data" if purge_data else "cleaned app resources"
            console.print(f"[green]App deprovision complete:[/green] {label}")
        else:
            console.print("[dim]App deprovision hook:[/dim] not declared")
    return result


def remove_bundle_from_runtime(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    bundle_id: str,
    verbose: bool = False,
    quiet: bool = False,
) -> dict[str, object]:
    """Retire one descriptor-absent bundle and preserve sibling runtime state."""
    ctx = _build_paths_for_repo(repo_root, workdir)
    env_main_path = ctx.config_dir / ".env"
    env_proc_path = ctx.config_dir / ".env.proc"
    if not env_main_path.exists() or not env_proc_path.exists():
        raise SystemExit(
            f"Runtime env files not found under {ctx.config_dir}. "
            "Run the installer first for this workdir."
        )

    env_main = installer_mod.load_env_file(env_main_path)
    env_proc = installer_mod.load_env_file(env_proc_path)
    descriptor_path = _resolve_bundle_reload_source(env_main, env_proc)
    if bundle_id in _load_bundle_ids_from_descriptor(descriptor_path):
        raise SystemExit(
            f"Bundle '{bundle_id}' is still declared in {descriptor_path}; "
            "runtime removal requires the descriptor entry to be absent."
        )

    running = _compose_running_services(ctx.docker_dir, env_main_path)
    if "chat-proc" not in running:
        result = {
            "status": "ok",
            "bundle_id": bundle_id,
            "runtime": "stopped",
            "descriptor": str(descriptor_path),
        }
        if not quiet:
            console.print(
                "[green]Bundle removal complete.[/green] "
                "chat-proc is stopped; the bundle will remain absent on the next start."
            )
        return result

    result = _post_local_bundle_control(
        console,
        ctx=ctx,
        env_main_path=env_main_path,
        endpoint="/internal/bundles/remove",
        payload={"bundle_id": bundle_id},
        label="Bundle removal",
        verbose=verbose,
    )
    if not quiet:
        console.print(f"[green]Removed from running runtime:[/green] {bundle_id!r}")
    return result


def delete_bundle_by_id(
    console: Console,
    *,
    repo_root: Path,
    workdir: Path,
    bundle_id: str,
    purge_data: bool = False,
    force_retire: bool = False,
    verbose: bool = False,
    quiet: bool = False,
) -> dict[str, object]:
    """Delete one bundle from descriptor authority and its running runtime."""
    normalized_id = str(bundle_id or "").strip()
    if not normalized_id:
        raise SystemExit("Bundle ID is required.")

    config_dir = workdir / "config"
    bundles_path = config_dir / "bundles.yaml"
    bundles_secrets_path = config_dir / "bundles.secrets.yaml"
    if not bundles_path.exists():
        raise SystemExit(
            f"bundles.yaml not found at {bundles_path}.\n"
            "Initialize the workdir first."
        )

    bundles_data = installer_mod.load_release_descriptor(bundles_path)
    bundles_block = bundles_data.get("bundles") if isinstance(bundles_data, dict) else None
    bundle_items = bundles_block.get("items", []) if isinstance(bundles_block, dict) else []
    bundle_index = next(
        (
            index
            for index, item in enumerate(bundle_items)
            if isinstance(item, dict) and str(item.get("id", "")) == normalized_id
        ),
        None,
    )
    if bundle_index is not None and _bundle_descriptor_default_id(bundles_data) == normalized_id:
        raise SystemExit(
            f"Bundle '{normalized_id}' is the default bundle. "
            "Select another default_bundle_id before deleting it."
        )

    transaction = load_bundle_delete_transaction(
        workdir=workdir,
        bundle_id=normalized_id,
    )
    deprovision_result: dict[str, object] = {
        "status": "not_run",
        "bundle_id": normalized_id,
        "reason": "descriptor_already_absent",
    }
    if bundle_index is not None:
        descriptor_item = bundle_items[bundle_index]
        transaction = begin_bundle_delete_transaction(
            workdir=workdir,
            bundle_id=normalized_id,
            descriptor_item=descriptor_item,
            purge_data=purge_data,
        )
        if transaction.phase == "deprovisioned":
            deprovision_result = {
                "status": "ok",
                "bundle_id": normalized_id,
                "operation_id": transaction.operation_id,
                "purge_data": transaction.purge_data,
                "replayed_from_cli_transaction": True,
            }
        else:
            deprovision_result = deprovision_bundle_in_runtime(
                console,
                repo_root=repo_root,
                workdir=workdir,
                bundle_id=normalized_id,
                operation_id=transaction.operation_id,
                purge_data=purge_data,
                force_retire=force_retire,
                verbose=verbose,
                quiet=quiet,
            )
            transaction = advance_bundle_delete_transaction(
                workdir=workdir,
                transaction=transaction,
                phase=(
                    "deprovisioned"
                    if deprovision_result.get("status") == "ok"
                    else "cleanup_incomplete"
                ),
            )
    elif transaction is not None and transaction.phase in {"deprovisioned", "complete"}:
        deprovision_result = {
            "status": "ok",
            "bundle_id": normalized_id,
            "operation_id": transaction.operation_id,
            "purge_data": transaction.purge_data,
            "replayed_from_cli_transaction": True,
        }
    elif transaction is not None and transaction.phase == "cleanup_incomplete":
        if purge_data and not force_retire:
            raise SystemExit(
                f"Bundle '{normalized_id}' is already absent from descriptor authority; "
                "its recorded purge cleanup is incomplete. Retry with --force-retire to "
                "finish runtime retirement without claiming that data was purged."
            )
        deprovision_result = {
            "status": "cleanup_incomplete",
            "bundle_id": normalized_id,
            "operation_id": transaction.operation_id,
            "purge_data": transaction.purge_data,
            "cleanup_incomplete": True,
            "replayed_from_cli_transaction": True,
        }
    elif purge_data:
        raise SystemExit(
            f"Bundle '{normalized_id}' is already absent from descriptor authority; "
            "KDCube cannot safely infer or execute a durable-data purge."
        )

    descriptor_removed = bundle_index is not None
    if bundle_index is not None:
        del bundle_items[bundle_index]
        installer_mod.save_release_descriptor(bundles_path, bundles_data)
        if not quiet:
            console.print(f"[green]Removed from bundles.yaml:[/green] {normalized_id!r}")
    elif not quiet:
        console.print(f"[dim]Already absent from bundles.yaml:[/dim] {normalized_id!r}")

    secrets_removed = False
    if bundles_secrets_path.exists():
        secrets_data = installer_mod.load_release_descriptor(bundles_secrets_path)
        secrets_block = secrets_data.get("bundles") if isinstance(secrets_data, dict) else None
        secret_items = secrets_block.get("items", []) if isinstance(secrets_block, dict) else []
        secret_index = next(
            (
                index
                for index, item in enumerate(secret_items)
                if isinstance(item, dict) and str(item.get("id", "")) == normalized_id
            ),
            None,
        )
        if secret_index is not None:
            del secret_items[secret_index]
            installer_mod.save_release_descriptor(bundles_secrets_path, secrets_data)
            secrets_removed = True
            if not quiet:
                console.print(f"[green]Removed from bundles.secrets.yaml:[/green] {normalized_id!r}")

    runtime_result = remove_bundle_from_runtime(
        console,
        repo_root=repo_root,
        workdir=workdir,
        bundle_id=normalized_id,
        verbose=verbose,
        quiet=quiet,
    )
    if transaction is not None:
        transaction = advance_bundle_delete_transaction(
            workdir=workdir,
            transaction=transaction,
            phase="complete",
        )
    clear_bundle_delete_transaction(workdir=workdir, bundle_id=normalized_id)
    return {
        "status": "ok",
        "bundle_id": normalized_id,
        "descriptor_removed": descriptor_removed,
        "secrets_removed": secrets_removed,
        "deprovision": deprovision_result,
        "runtime": runtime_result,
    }


def _docker_running_names() -> list[str]:
    try:
        output = _docker_output(["docker", "ps", "--format", "{{.Names}}"])
    except SystemExit:
        return []
    names = [line.strip() for line in output.splitlines() if line.strip()]
    return names


def _parse_secret_pairs(items: list[str]) -> dict[str, str]:
    secrets: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit(f"Invalid secret '{item}'. Use KEY=VALUE.")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise SystemExit(f"Invalid secret '{item}'. Key is empty.")
        secrets[key] = value
    return secrets


def _canonical_secret_key(key: str) -> str:
    stripped = str(key or "").strip()
    return SECRET_KEY_ALIASES.get(stripped, stripped)


def _parse_init_secret_pairs(items: list[list[str]] | None) -> dict[str, str]:
    secrets: dict[str, str] = {}
    for item in items or []:
        if len(item) != 2:
            raise SystemExit("Invalid --set-secret usage. Use: --set-secret KEY VALUE.")
        raw_key, value = item
        key = _canonical_secret_key(raw_key)
        if not key.startswith(("platform.", "bundles.", "users.")):
            raise SystemExit(
                f"Invalid secret key '{raw_key}'. Use an explicit platform.*, "
                "bundles.*.secrets.*, or users.* key."
            )
        secrets[key] = value
    return secrets


def _prompt_init_standard_secrets(console: Console, existing: dict[str, str]) -> dict[str, str]:
    secrets = dict(existing)
    for key, label in STANDARD_INIT_SECRET_PROMPTS:
        if key in secrets:
            continue
        value = Prompt.ask(f"{label} ({key}; leave blank to skip)", default="", password=True)
        if value:
            secrets[key] = value
    return secrets


def _select_option(console: Console, title: str, options: list[str], default_index: int = 0) -> str:
    def _debug_enabled() -> bool:
        raw = os.environ.get("KDCUBE_CLI_DEBUG_SELECTOR", "").strip().lower()
        return raw not in {"", "0", "false", "no"}

    def _debug(msg: str) -> None:
        if _debug_enabled():
            try:
                debug_path = Path(
                    os.environ.get("KDCUBE_CLI_DEBUG_SELECTOR_PATH", "/tmp/kdcube-cli-selector.log")
                )
                debug_path.parent.mkdir(parents=True, exist_ok=True)
                with debug_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[cli] {msg}\n")
            except Exception:
                pass

    def _plain_prompt_enabled() -> bool:
        raw = os.environ.get("KDCUBE_CLI_PLAIN_PROMPTS", "").strip().lower()
        return raw not in {"", "0", "false", "no"}

    def _use_alt_screen() -> bool:
        raw = os.environ.get("KDCUBE_CLI_ALT_SCREEN", "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        return any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))

    def _use_manual_redraw() -> bool:
        raw = os.environ.get("KDCUBE_CLI_MANUAL_REDRAW", "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
        term = os.environ.get("TERM", "").lower()
        return bool(os.environ.get("STY") or os.environ.get("TMUX") or term.startswith("screen"))

    def _prompt_numbered() -> str:
        console.print(f"[bold]{title}[/bold]")
        for i, option in enumerate(options, start=1):
            marker = " (default)" if i - 1 == default_index else ""
            console.print(f"  {i}. {option}{marker}")
        choice = Prompt.ask(
            "Select option number",
            choices=[str(i) for i in range(1, len(options) + 1)],
            default=str(default_index + 1),
        )
        return options[int(choice) - 1]

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        _debug("path=numbered reason=non-tty")
        return _prompt_numbered()

    if _plain_prompt_enabled():
        _debug("path=numbered reason=forced-plain")
        return _prompt_numbered()

    if not console.is_terminal or console.is_jupyter or os.environ.get("TERM", "").lower() == "dumb":
        _debug("path=numbered reason=terminal-capability")
        return _prompt_numbered()

    idx = max(0, min(default_index, len(options) - 1))

    def _render() -> Panel:
        text = Text()
        text.append(title + "\n\n", style="bold")
        for i, option in enumerate(options):
            if i == idx:
                text.append("➤ ", style="bold cyan")
                text.append(option, style="bold cyan")
            else:
                text.append("  " + option)
            text.append("\n")
        text.append("\nUse ↑/↓ and Enter. Press q to exit.", style="dim")
        return Panel(text, title="Select")

    if _use_manual_redraw():
        _debug(
            "path=manual-redraw "
            f"TERM={os.environ.get('TERM','')} "
            f"SSH_TTY={bool(os.environ.get('SSH_TTY'))} "
            f"STY={bool(os.environ.get('STY'))} "
            f"TMUX={bool(os.environ.get('TMUX'))}"
        )
        def _capture() -> tuple[str, int]:
            with console.capture() as capture:
                console.print(_render())
            rendered = capture.get()
            lines = rendered.splitlines()
            return rendered, max(1, len(lines))

        def _rewrite(rendered: str, line_count: int) -> None:
            if line_count > 0:
                sys.stdout.write(f"\x1b[{line_count}F")
            sys.stdout.write(rendered)
            sys.stdout.flush()

        rendered, line_count = _capture()
        sys.stdout.write(rendered)
        sys.stdout.flush()

        while True:
            k = read_tty_key()
            _debug(f"key={k!r}")
            if k in (KEY_UP, "k"):
                idx = (idx - 1) % len(options)
            elif k in (KEY_DOWN, "j"):
                idx = (idx + 1) % len(options)
            elif k == KEY_EOF:
                raise KeyboardInterrupt
            elif k == KEY_ENTER:
                return options[idx]
            elif k in ("q", KEY_ESCAPE):
                raise KeyboardInterrupt
            elif k == KEY_INTERRUPT:
                raise KeyboardInterrupt
            rendered, _ = _capture()
            _rewrite(rendered, line_count)

    with Live(
        _render(),
        console=console,
        screen=_use_alt_screen(),
        transient=True,
        auto_refresh=False,
        redirect_stdout=False,
        redirect_stderr=False,
    ) as live:
        _debug(
            "path=live "
            f"screen={_use_alt_screen()} "
            f"TERM={os.environ.get('TERM','')} "
            f"SSH_TTY={bool(os.environ.get('SSH_TTY'))} "
            f"STY={bool(os.environ.get('STY'))} "
            f"TMUX={bool(os.environ.get('TMUX'))}"
        )
        while True:
            k = read_tty_key()
            _debug(f"key={k!r}")
            if k in (KEY_UP, "k"):
                idx = (idx - 1) % len(options)
            elif k in (KEY_DOWN, "j"):
                idx = (idx + 1) % len(options)
            elif k == KEY_EOF:
                raise KeyboardInterrupt
            elif k == KEY_ENTER:
                return options[idx]
            elif k in ("q", KEY_ESCAPE):
                raise KeyboardInterrupt
            elif k == KEY_INTERRUPT:
                raise KeyboardInterrupt
            live.update(_render(), refresh=True)

def _extract_platform_ref(text: str) -> str | None:
    in_platform = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" "):
            in_platform = line.strip().startswith("platform:")
            continue
        if in_platform and "ref:" in line:
            _, value = line.split("ref:", 1)
            value = value.strip().strip('"').strip("'")
            return value or None
    return None


def _read_local_ref(repo_root: Path) -> str | None:
    path = repo_root / "release.yaml"
    if not path.exists():
        return None
    return _extract_platform_ref(path.read_text())


def _read_remote_ref(repo_root: Path) -> str | None:
    try:
        subprocess.run(["git", "fetch", "origin", "main"], cwd=repo_root, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError:
        return None
    try:
        proc = subprocess.run(
            ["git", "show", "origin/main:release.yaml"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        return None
    return _extract_platform_ref(proc.stdout)


def _get_nested(data: dict | None, *keys: str):
    cur = data
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _nested_key_exists(dct: dict, keys: list) -> bool:
    """True when ``keys`` names a node; nothing lies beneath a secret record (``_secret: v1``)."""
    cur: object = dct
    for key in keys:
        if not isinstance(cur, dict) or secret_records.is_record(cur) or key not in cur:
            return False
        cur = cur[key]
    return True


def _has_value(value: object | None) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    return bool(text) and not installer_mod.is_placeholder(text)


def _normalize_cors_origin(raw: str) -> str:
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return ""
    if "://" not in value:
        value = f"https://{value}"
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SystemExit(f"Invalid CORS origin: {raw!r}. Use an origin like https://example.ngrok-free.dev")
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _apply_cors_origins(assembly: dict, origins: list[str]) -> list[str]:
    if not origins:
        return []
    cors = assembly.get("cors")
    if not isinstance(cors, dict):
        cors = {}
        assembly["cors"] = cors
    allow_origins = cors.get("allow_origins")
    if not isinstance(allow_origins, list):
        allow_origins = []
        cors["allow_origins"] = allow_origins

    existing = {str(item).strip().rstrip("/") for item in allow_origins if str(item).strip()}
    added: list[str] = []
    for raw in origins:
        origin = _normalize_cors_origin(raw)
        if origin and origin not in existing:
            allow_origins.append(origin)
            existing.add(origin)
            added.append(origin)
    return added


def _apply_auth_flags(console: Console, assembly: dict, args) -> bool:
    """Seed the staged assembly auth block from init auth flags.

    --auth-type selects the platform method. For bundle (server-side
    login), --provider/--client-id/--bootstrap-admin-email are written under
    auth.bundle. For cognito/delegated, --cognito-* are written under auth.cognito
    so the setup wizard uses them without prompting. An unsupported bundle provider
    aborts. Returns True if the assembly changed.
    """
    auth_type = str(getattr(args, "auth_type", "") or "").strip().lower()
    provider = str(getattr(args, "provider", "") or "").strip().lower()
    client_id = str(getattr(args, "client_id", "") or "").strip()
    admin_email = str(getattr(args, "bootstrap_admin_email", "") or "").strip()
    cognito_values = {
        "region": str(getattr(args, "cognito_region", "") or "").strip(),
        "user_pool_id": str(getattr(args, "cognito_user_pool_id", "") or "").strip(),
        "app_client_id": str(getattr(args, "cognito_app_client_id", "") or "").strip(),
        "service_client_id": str(getattr(args, "cognito_service_client_id", "") or "").strip(),
    }
    any_cognito = any(cognito_values.values())

    auth = assembly.get("auth")
    if not isinstance(auth, dict):
        auth = {}
        assembly["auth"] = auth

    changed = False
    if auth_type and auth.get("type") != auth_type:
        auth["type"] = auth_type
        changed = True

    effective_type = str(auth.get("type") or "").strip().lower()
    if effective_type != "bundle":
        if provider or client_id or admin_email:
            raise SystemExit(
                "--provider/--client-id/--bootstrap-admin-email require --auth-type bundle."
            )
        if any_cognito:
            if effective_type not in ("cognito", "delegated"):
                raise SystemExit(
                    "--cognito-region/--cognito-user-pool-id/--cognito-app-client-id/"
                    "--cognito-service-client-id require --auth-type cognito or delegated."
                )
            cognito_block = auth.get("cognito")
            if not isinstance(cognito_block, dict):
                cognito_block = {}
                auth["cognito"] = cognito_block
            for key, value in cognito_values.items():
                if value and cognito_block.get(key) != value:
                    cognito_block[key] = value
                    changed = True
        return changed
    if any_cognito:
        raise SystemExit(
            "--cognito-region/--cognito-user-pool-id/--cognito-app-client-id/"
            "--cognito-service-client-id require --auth-type cognito or delegated."
        )

    seed = auth.get("bundle")
    if not isinstance(seed, dict):
        seed = {}
        auth["bundle"] = seed
    resolved_provider = installer_mod.validate_bundle_auth_provider(
        console, provider or str(seed.get("provider") or "google")
    )
    if seed.get("provider") != resolved_provider:
        seed["provider"] = resolved_provider
        changed = True
    if client_id and seed.get("client_id") != client_id:
        seed["client_id"] = client_id
        changed = True
    if admin_email and seed.get("bootstrap_admin_email") != admin_email:
        seed["bootstrap_admin_email"] = admin_email
        changed = True
    return changed


def _iter_bundle_specs(payload: dict | None):
    if not isinstance(payload, dict):
        return
    raw_bundles = payload.get("bundles") if "bundles" in payload else payload
    if not isinstance(raw_bundles, dict):
        return

    items = raw_bundles.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item
        return

    for key, value in raw_bundles.items():
        if key in {"version", "default_bundle_id"}:
            continue
        if isinstance(value, dict):
            spec = dict(value)
            spec.setdefault("id", str(key))
            yield spec


def _uses_local_path_bundles(payload: dict | None) -> bool:
    for spec in _iter_bundle_specs(payload):
        if _has_value(spec.get("path")):
            return True
    return False


def _local_path_bundles_need_host_root(payload: dict | None) -> bool:
    for spec in _iter_bundle_specs(payload):
        raw_path = spec.get("path")
        if not _has_value(raw_path):
            continue
        candidate = Path(str(raw_path).strip()).expanduser()
        normalized = str(candidate).replace("\\", "/")
        if normalized == "/bundles" or normalized.startswith("/bundles/"):
            return True
        if not candidate.is_absolute():
            return True
    return False


def _connection_hub_cognito_provider_config(assembly: dict, bundles_descriptor: dict | None) -> dict:
    ref = _get_nested(assembly, "auth", "connection_hub")
    if not isinstance(ref, dict):
        ref = _get_nested(assembly, "auth", "connectionHub")
    if not isinstance(ref, dict):
        ref = {}
    bundle_id = str(ref.get("bundle_id") or ref.get("bundleId") or "connection-hub@1-0").strip()
    authority_id = str(ref.get("authority_id") or ref.get("authorityId") or "kdcube.platform").strip()
    provider_id = str(ref.get("provider_id") or ref.get("providerId") or "cognito").strip()
    for spec in _iter_bundle_specs(bundles_descriptor):
        if str(spec.get("id") or "").strip() != bundle_id:
            continue
        config = spec.get("config")
        if not isinstance(config, dict):
            return {}
        authority = _get_nested(config, "authority_registry", "authorities", authority_id)
        if not isinstance(authority, dict):
            return {}
        provider = _get_nested(authority, "providers", provider_id)
        return provider if isinstance(provider, dict) else {}
    return {}


def _connection_hub_cognito_provider_has_fields(assembly: dict, bundles_descriptor: dict | None) -> bool:
    provider = _connection_hub_cognito_provider_config(assembly, bundles_descriptor)
    authenticator = provider.get("authenticator") if isinstance(provider.get("authenticator"), dict) else {}
    return all(
        _has_value(authenticator.get(key) or provider.get(key))
        for key in ("region", "user_pool_id", "app_client_id")
    )


def _bundle_login_client_id(assembly: dict, bundles_descriptor: dict | None) -> str:
    """Resolve the Google client id for a server-side login descriptor set.

    Reads assembly auth.bundle.client_id first, then the Connection Hub
    google_oidc provider's authenticator in the bundles descriptor.
    """
    direct = _get_nested(assembly, "auth", "bundle", "client_id")
    if _has_value(direct):
        return str(direct).strip()
    for spec in _iter_bundle_specs(bundles_descriptor):
        authorities = _get_nested(spec, "config", "authority_registry", "authorities")
        if not isinstance(authorities, dict):
            continue
        for authority in authorities.values():
            providers = authority.get("providers") if isinstance(authority, dict) else None
            if not isinstance(providers, dict):
                continue
            for prov in providers.values():
                if not isinstance(prov, dict):
                    continue
                if str(prov.get("type") or "").strip().lower() == "google":
                    cid = _get_nested(prov, "authenticator", "client_id")
                    if _has_value(cid):
                        return str(cid).strip()
    return ""


def _descriptor_fast_path_reasons(
    assembly: dict,
    *,
    have_secrets: bool,
    have_gateway: bool,
    bundles_descriptor: dict | None = None,
    latest: bool,
    upstream: bool = False,
    release: str | None = None,
) -> list[str]:
    reasons: list[str] = []
    if not have_secrets:
        reasons.append("missing secrets.yaml")
    if not have_gateway:
        reasons.append("missing gateway.yaml")

    provider = installer_mod.normalize_secrets_provider(
        _get_nested(assembly, "secrets", "provider"),
        default="secrets-service",
    )
    if provider != "secrets-file":
        reasons.append("assembly secrets.provider must be secrets-file")

    if not latest and not upstream and not _has_value(release) and not _has_value(_get_nested(assembly, "platform", "ref")):
        reasons.append("assembly platform.ref is required unless --latest, --upstream, or --release is used")

    for field in (("context", "tenant"), ("context", "project")):
        if not _has_value(_get_nested(assembly, *field)):
            reasons.append(f"assembly {'.'.join(field)} is required")

    auth_type = str(_get_nested(assembly, "auth", "type") or "").strip().lower()
    if auth_type not in {"simple", "cognito", "delegated", "bundle"}:
        reasons.append("assembly auth.type must be simple, cognito, delegated, or bundle")
    if auth_type == "bundle":
        provider = str(_get_nested(assembly, "auth", "bundle", "provider") or "google").strip().lower()
        if provider not in installer_mod.SUPPORTED_BUNDLE_AUTH_PROVIDERS:
            reasons.append(
                f"server-side authentication provider '{provider}' is not supported "
                "(currently supported: google)"
            )
        elif not _has_value(_bundle_login_client_id(assembly, bundles_descriptor)):
            reasons.append(
                "server-side login requires a Google client id "
                "(assembly auth.bundle.client_id or the Connection Hub google_oidc provider)"
            )
    if auth_type in {"cognito", "delegated"}:
        has_connection_hub_provider = _connection_hub_cognito_provider_has_fields(assembly, bundles_descriptor)
        if not has_connection_hub_provider:
            for field in (
                ("auth", "cognito", "region"),
                ("auth", "cognito", "user_pool_id"),
                ("auth", "cognito", "app_client_id"),
            ):
                if not _has_value(_get_nested(assembly, *field)):
                    reasons.append(
                        "Connection Hub platform Cognito provider or "
                        f"legacy assembly {'.'.join(field)} is required"
                    )

    if installer_mod.parse_bool(_get_nested(assembly, "proxy", "ssl")) and not _has_value(assembly.get("domain")):
        reasons.append("assembly domain is required when proxy.ssl=true")

    for storage_kind in ("workspace", "claude_code_session"):
        storage_type = str(_get_nested(assembly, "storage", storage_kind, "type") or "").strip().lower()
        if storage_type == "git" and not _has_value(_get_nested(assembly, "storage", storage_kind, "repo")):
            reasons.append(f"assembly storage.{storage_kind}.repo is required when type=git")

    uses_local_path_bundles = _uses_local_path_bundles(bundles_descriptor)
    if not uses_local_path_bundles:
        uses_local_path_bundles = _uses_local_path_bundles(assembly)
    if (
        uses_local_path_bundles
        and _local_path_bundles_need_host_root(bundles_descriptor if _uses_local_path_bundles(bundles_descriptor) else assembly)
        and not _has_value(_get_nested(assembly, "paths", "host_bundles_path"))
    ):
        reasons.append("assembly paths.host_bundles_path is required for non-interactive local bundle installs")

    frontend = assembly.get("frontend")
    if isinstance(frontend, dict) and frontend:
        frontend_image = frontend.get("image")
        if not _has_value(frontend_image):
            build = frontend.get("build") if isinstance(frontend.get("build"), dict) else frontend
            for field in ("repo", "ref", "dockerfile", "src"):
                if not _has_value(build.get(field) if isinstance(build, dict) else None):
                    reasons.append(f"assembly frontend.build.{field} is required when frontend.image is not set")

    return reasons


def _stage_descriptor_set(
    *,
    repo_root: Path,
    workdir: Path,
    descriptors_location: Path,
) -> dict[str, object]:
    return installer_mod.stage_descriptor_directory(
        workdir / "config",
        source_dir=descriptors_location,
        ai_app_root=repo_root / "app/ai-app",
        require_complete=True,
    )


def _ensure_runtime_repo_build_support_files(console: Console, *, repo_root: Path, workdir: Path) -> None:
    env_file = workdir / "config" / ".env"
    if not env_file.exists():
        return
    try:
        env_main = installer_mod.load_env_file(env_file)
    except Exception:
        return

    ui_context_raw = str(env_main.entries.get("UI_BUILD_CONTEXT", (None, None))[1] or "").strip()
    nginx_rel_raw = str(env_main.entries.get("NGINX_UI_CONFIG_FILE_PATH", (None, None))[1] or "").strip()
    if not ui_context_raw or not nginx_rel_raw:
        return
    nginx_rel = Path(nginx_rel_raw)
    if nginx_rel.is_absolute():
        return

    ui_context = Path(ui_context_raw).expanduser()
    if not ui_context.is_absolute():
        ui_context = repo_root / "app" / "ai-app" / ui_context
    ui_context = ui_context.resolve()
    target = (ui_context / nginx_rel).resolve()
    try:
        target.relative_to(ui_context)
    except ValueError:
        return
    if target.exists():
        return

    compose_mode = str(env_main.entries.get("KDCUBE_COMPOSE_MODE", (None, None))[1] or "").strip()
    if compose_mode == "custom-ui-managed-infra":
        source_rel = "deployment/docker/custom-ui-managed-infra/nginx/conf/nginx_ui.conf"
    else:
        source_rel = "deployment/docker/all_in_one_kdcube/nginx/conf/nginx_ui.conf"
    source = (repo_root / "app" / "ai-app" / source_rel).resolve()
    if not source.exists():
        console.print(f"[yellow]UI nginx config source missing after source restage: {source}[/yellow]")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    console.print(f"[dim]Restored runtime UI nginx build config:[/dim] {target}")


def _copy_dirty_local_source(console: Console, *, source_repo: Path, workdir: Path) -> Path:
    if not _is_git_repo(source_repo):
        raise SystemExit(f"init --path requires a local git repo: {source_repo}")

    target = _default_repo_path_for_workdir(workdir)
    if source_repo.resolve() == target.resolve():
        console.print(f"[dim]Local platform source already staged:[/dim] {target}")
        return target

    try:
        source_identity = platform_source_identity(source_repo)
    except DeploymentProvenanceError as exc:
        raise SystemExit(f"Could not identify local platform source at {source_repo}: {exc}") from exc

    console.print(f"[dim]Copying local platform source:[/dim] {source_repo} -> {target}")

    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=source_repo,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        raise SystemExit(f"Could not enumerate local source files in {source_repo}.{(' ' + details) if details else ''}") from exc

    files = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not files:
        raise SystemExit(f"No source files found to copy from {source_repo}")

    preserve_root = workdir / f".{DEFAULT_REPO_DIRNAME}.preserve-{os.getpid()}"
    shutil.rmtree(preserve_root, ignore_errors=True)
    if target.exists():
        for rel in (".kdcube", "app/ai-app/.kdcube"):
            src_preserve = target / rel
            if src_preserve.exists():
                dst_preserve = preserve_root / rel
                dst_preserve.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_preserve, dst_preserve, dirs_exist_ok=True)
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    copied = 0
    for rel in files:
        src = (source_repo / rel).resolve()
        try:
            src.relative_to(source_repo)
        except ValueError:
            continue
        if not src.exists() and not src.is_symlink():
            continue
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            link_to = os.readlink(src)
            dst.symlink_to(link_to)
        elif src.is_file():
            shutil.copy2(src, dst)
        copied += 1

    if preserve_root.exists():
        for preserved in preserve_root.rglob("*"):
            rel = preserved.relative_to(preserve_root)
            dst = target / rel
            if preserved.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif preserved.is_file() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(preserved, dst)
        shutil.rmtree(preserve_root, ignore_errors=True)

    _ensure_runtime_repo_build_support_files(console, repo_root=target, workdir=workdir)
    write_platform_source_marker(target, source_identity)
    console.print(f"[dim]Copied local platform source files:[/dim] {copied}")
    return target


def ensure_repo(console: Console, repo: str, target: Path) -> None:
    if _is_git_repo(target):
        console.print(f"Repo already exists at {target}")
        return

    if _is_platform_source_tree(target):
        console.print(f"[dim]Using local platform source at:[/dim] {target}")
        return

    normalized_repo = installer_mod.normalize_git_repo_source(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    console.print(f"Cloning {normalized_repo} to {target}")
    run(["git", "clone", normalized_repo, str(target)])


def _rehydrate_staged_platform_git_repo_for_release(
    console: Console,
    *,
    repo_path: Path,
    config_dir: Path,
) -> Path:
    """Replace a non-git staged platform source with a git clone.

    Older local-source init/refresh flows stage a file copy into
    ``<workdir>/repo``. That is valid for local development, but a later
    ``refresh --release`` needs git metadata so it can checkout the requested
    ref. In that case, rehydrate only the canonical staged repo from the
    descriptor's platform repo. Runtime data and staged descriptors stay intact.
    """
    assembly = installer_mod.load_release_descriptor_soft(config_dir / "assembly.yaml")
    platform_repo = _descriptor_platform_repo(assembly, DEFAULT_REPO)
    normalized_repo = installer_mod.normalize_git_repo_source(platform_repo)

    repo_path = repo_path.resolve()
    repo_path.parent.mkdir(parents=True, exist_ok=True)

    backup: Path | None = None
    if repo_path.exists():
        backup_base = repo_path.with_name(f"{repo_path.name}.nongit-backup-{os.getpid()}")
        backup = backup_base
        suffix = 0
        while backup.exists():
            suffix += 1
            backup = backup_base.with_name(f"{backup_base.name}.{suffix}")
        console.print(
            f"[dim]Replacing non-git staged platform source for release checkout:[/dim] "
            f"{repo_path}"
        )
        shutil.move(str(repo_path), str(backup))

    try:
        console.print(f"[dim]Cloning descriptor platform repo:[/dim] {normalized_repo} -> {repo_path}")
        run(["git", "clone", normalized_repo, str(repo_path)])
    except Exception as exc:
        shutil.rmtree(repo_path, ignore_errors=True)
        if backup is not None and backup.exists():
            shutil.move(str(backup), str(repo_path))
        raise SystemExit(
            f"Could not clone descriptor platform repo '{platform_repo}' into "
            f"the staged runtime repo at {repo_path}."
        ) from exc

    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    return repo_path


def _checkout_repo_ref(console: Console, repo_root: Path, ref: str) -> None:
    ref = str(ref or "").strip()
    if not ref:
        raise SystemExit("Release ref is required for source checkout.")
    console.print(f"[dim]Checking out repo ref:[/dim] {ref}")
    try:
        subprocess.run(["git", "fetch", "--tags", "origin"], cwd=repo_root, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError:
        # Best effort only; later checkout may still work for local refs/commits.
        pass

    candidates = [ref, f"origin/{ref}", f"refs/tags/{ref}", f"tags/{ref}"]
    last_error: subprocess.CalledProcessError | None = None
    for candidate in candidates:
        try:
            subprocess.run(
                ["git", "checkout", "--detach", candidate],
                cwd=repo_root,
                check=True,
                capture_output=True,
                text=True,
            )
            return
        except subprocess.CalledProcessError as exc:
            last_error = exc
            continue
    details = ""
    if last_error is not None:
        details = (last_error.stderr or last_error.stdout or "").strip()
    raise SystemExit(f"Could not checkout release ref '{ref}' in {repo_root}.{(' ' + details) if details else ''}")


def _checkout_repo_upstream(console: Console, repo_root: Path) -> str:
    console.print("[dim]Checking out latest upstream repo state:[/dim] origin/main")
    try:
        subprocess.run(
            ["git", "fetch", "origin", "main"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "checkout", "--detach", "origin/main"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        raise SystemExit(
            f"Could not checkout upstream repo state in {repo_root}.{(' ' + details) if details else ''}"
        ) from exc
    value = (proc.stdout or "").strip()
    if not value:
        raise SystemExit(f"Could not resolve HEAD after checking out origin/main in {repo_root}.")
    return value


def _prepare_default_init_source(
    console: Console,
    repo_root: Path,
    *,
    latest: bool,
    upstream: bool,
    release: str,
    build: bool,
) -> tuple[str, str]:
    """Select source before staging the default descriptors from that source."""
    if upstream:
        resolved_ref = _checkout_repo_upstream(console, repo_root)
        return resolved_ref, "upstream"

    resolved_ref = str(release or "").strip()
    if latest:
        resolved_ref = _read_remote_ref(repo_root) or _read_local_ref(repo_root) or ""
    if not resolved_ref:
        raise SystemExit(
            "Could not resolve the platform release. Check platform.repo or pass "
            "--release with a ref that exists in the platform repository."
        )

    _checkout_repo_ref(console, repo_root, resolved_ref)
    return resolved_ref, "skip" if build else "release"


def _read_install_meta(workdir: Path) -> dict | None:
    workdir = _resolve_cli_workdir(workdir)
    return _read_install_meta_raw(workdir)


def _git_status(repo_root: Path) -> tuple[str | None, str | None, str | None]:
    """Return (local_head, remote_head, status) where status is 'up-to-date'|'behind'|'diverged'|'ahead'|None."""
    try:
        subprocess.run(["git", "fetch", "origin", "main"], cwd=repo_root, check=True, capture_output=True, text=True)
        local_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        remote_head = subprocess.run(
            ["git", "rev-parse", "origin/main"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        counts = subprocess.run(
            ["git", "rev-list", "--left-right", "--count", "HEAD...origin/main"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        ahead, behind = (int(x) for x in counts.split())
        if ahead == 0 and behind == 0:
            status = "up-to-date"
        elif behind > 0 and ahead == 0:
            status = f"behind ({behind} commits)"
        elif ahead > 0 and behind == 0:
            status = f"ahead ({ahead} commits)"
        else:
            status = f"diverged (ahead {ahead}, behind {behind})"
        return local_head, remote_head, status
    except Exception:
        return None, None, None


def run_installer(
    console: Console,
    repo_root: Path,
    workdir: Path,
    mode: str,
    release_ref: str | None,
    docker_namespace: str | None,
    dry_run: bool,
    *,
    runtime_workdir: Path | None = None,
    path_warnings: list[str] | None = None,
) -> None:
    existing_runtime_options = {}
    if runtime_workdir is not None:
        existing_runtime_options["runtime_workdir"] = runtime_workdir
    if path_warnings is not None:
        existing_runtime_options["path_warnings"] = path_warnings
    installer_mod.run_setup(
        console,
        repo_root=repo_root,
        workdir=workdir,
        install_mode=mode,
        release_ref=release_ref,
        docker_namespace=docker_namespace,
        dry_run=dry_run,
        **existing_runtime_options,
    )


def _load_cli_defaults() -> dict:
    try:
        return json.loads(DEFAULT_DEFAULTS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cli_defaults(data: dict) -> None:
    DEFAULT_DEFAULTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_DEFAULTS_FILE.write_text(json.dumps(data, indent=2))


def _parse_workdir_namespace(workdir: Path) -> tuple[str, str]:
    meta = _read_install_meta_raw(workdir)
    if isinstance(meta, dict):
        tenant = str(meta.get("tenant") or "").strip()
        project = str(meta.get("project") or "").strip()
        if tenant and project:
            return tenant, project
    assembly = installer_mod.load_release_descriptor_soft(workdir / "config" / "assembly.yaml")
    tenant, project = installer_mod.descriptor_context_from_assembly(assembly)
    if tenant and project:
        return tenant, project
    name = workdir.name
    if "__" in name:
        tenant, _, project = name.partition("__")
        return tenant, project
    return "", name


def _aws_sm_flags_given(args: argparse.Namespace) -> bool:
    return bool(
        str(getattr(args, "aws_region", "") or "").strip()
        or str(getattr(args, "aws_profile", "") or "").strip()
        or str(getattr(args, "aws_sm_prefix", "") or "").strip()
    )


def _aws_sm_prefix_for(args: argparse.Namespace, cli_defaults: dict, workdir: Path) -> str:
    explicit = str(getattr(args, "aws_sm_prefix", "") or "").strip()
    if explicit:
        return resolve_aws_sm_prefix(tenant="", project="", explicit=explicit)
    tenant = str(args.tenant or cli_defaults.get("default_tenant", "") or "").strip()
    project = str(args.project or cli_defaults.get("default_project", "") or "").strip()
    if not (tenant and project):
        try:
            tenant, project = _parse_workdir_namespace(workdir)
        except Exception:
            pass
    if not (tenant and project):
        raise SystemExit(
            "AWS Secrets Manager mode needs --aws-sm-prefix, or --tenant and --project "
            "(prefix kdcube/<tenant>/<project>), or configured CLI defaults."
        )
    return resolve_aws_sm_prefix(tenant=tenant, project=project, explicit=None)


def _aws_sm_config_import(
    args: argparse.Namespace,
    *,
    cli_defaults: dict,
    workdir: Path,
    out: Console,
) -> None:
    """`kdcube config import` straight into AWS Secrets Manager (app and per-person secrets)."""
    _refused = [
        flag
        for flag, given in (
            ("--include-user-data", args.include_user_data),
            ("--skip-secret-values", args.skip_secret_values),
            ("--reload", args.reload_changed),
            ("--credential-stdin", args.credential_stdin),
            ("--no-open", args.no_open),
            ("--no-wait", args.no_wait),
            ("--out-dir", str(args.out_dir or "").strip()),
            ("--replace-descriptor-files", args.replace_descriptor_files),
        )
        if given
    ]
    if _refused:
        raise SystemExit(
            f"{', '.join(_refused)} cannot be used with `kdcube config import` into AWS Secrets Manager. "
            "User props move only through a running runtime."
        )
    if not str(args.descriptors_location or "").strip():
        raise SystemExit("--descriptors-location is required with `kdcube config import`.")
    write_rule = str(args.write_rule or aws_sm.WRITE_RULE_OVERWRITE)
    if not args.dry_run and not (args.yes and args.no_runtime_writers):
        raise SystemExit(
            "Writing to AWS Secrets Manager requires --yes and --no-runtime-writers after reviewing --dry-run: "
            "the runtime must not be writing secrets under the same prefix during the import."
        )
    prefix = _aws_sm_prefix_for(args, cli_defaults, workdir)
    source = Path(os.path.expanduser(args.descriptors_location)).resolve()
    values = aws_sm.import_values_from_descriptors(
        source, include_platform=bool(args.include_platform_descriptors)
    )
    cli = aws_sm.AwsSecretsCli(
        region=str(args.aws_region or "").strip() or None,
        profile=str(args.aws_profile or "").strip() or None,
    )
    try:
        declared = aws_sm.declared_pairs(source)
        if args.dry_run:
            result = aws_sm.ImportResult(
                plan=aws_sm.plan_import(cli, prefix, values),
                aggregate=aws_sm.plan_aggregate(cli, prefix, values, write_rule=write_rule),
                pairs=aws_sm.check_pairs(cli, prefix, values, write_rule=write_rule, declared=declared),
            )
        else:
            result = aws_sm.apply_import(cli, prefix, values, write_rule=write_rule, declared=declared)
    except aws_sm.AwsSecretsError as exc:
        raise SystemExit(str(exc)) from exc
    rows = [
        {"key": item.key, "document": item.document, "status": aws_sm.plan_label(item, write_rule)}
        for item in result.plan
    ]
    if args.json_output:
        _print_json(
            {
                "status": "ok",
                "action": "import",
                "target": "aws-sm",
                "prefix": prefix,
                "write_rule": write_rule,
                "dry_run": bool(args.dry_run),
                "keys": rows,
                "written_keys": result.written_keys,
                "written_documents": list(result.written_documents),
                "aggregate": {"document": aws_sm.aggregate_id(prefix), "status": result.aggregate},
                "pairs": [
                    {"name": pair.name, "status": pair.status, "declared": pair.declared} for pair in result.pairs
                ],
            }
        )
        _refuse_unequal_pairs(result)
        return
    out.print(f"[dim]AWS SM prefix:[/dim] {prefix}  [dim]write rule:[/dim] {write_rule}")
    for row in rows:
        out.print(f"  {row['status']:<16} {row['key']}  [dim]{row['document']}[/dim]")
    if result.aggregate != aws_sm.AGGREGATE_NONE:
        out.print(f"  {result.aggregate:<16} [dim]{aws_sm.aggregate_id(prefix)} (all apps, one document)[/dim]")
    for pair in result.pairs:
        out.print(f"  {pair.status:<16} [dim]matched pair: {pair.name}[/dim]")
    _refuse_unequal_pairs(result)
    if args.dry_run:
        out.print(f"[yellow]Dry run: {len(rows)} key(s) compared, nothing written.[/yellow]")
    else:
        out.print(
            f"[green]Wrote {result.written_keys} key(s) in {len(result.written_documents)} document(s).[/green]"
        )


def _refuse_unequal_pairs(result: "aws_sm.ImportResult") -> None:
    if any(pair.refused for pair in result.pairs):
        raise SystemExit(str(aws_sm.AwsSecretsPairMismatch(result.pairs)))


def _aws_sm_config_export(
    args: argparse.Namespace,
    *,
    cli_defaults: dict,
    workdir: Path,
    out_dir: Path,
    out: Console,
) -> None:
    """`kdcube config export` straight from AWS Secrets Manager: bundles.yaml and the literal secret pair."""
    if args.no_open or float(args.wait_seconds) != 300.0:
        raise SystemExit("--no-open and --wait-seconds apply only to the governed provider export.")
    if args.include_user_data:
        raise SystemExit(
            "--include-user-data cannot be used with an AWS Secrets Manager export: per-person secrets are "
            "always exported; user props move only through a running runtime."
        )
    prefix = _aws_sm_prefix_for(args, cli_defaults, workdir)
    region = str(args.aws_region or "").strip() or None
    profile = str(args.aws_profile or "").strip() or None
    cli = aws_sm.AwsSecretsCli(region=region, profile=profile)
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The target is checked before any value is read.
    validate_existing_secret_descriptor_directory(out_dir, [], replace=bool(args.replace_descriptor_files))
    try:
        has_meta = cli.get(f"{prefix}/bundles-meta") is not None
        values = aws_sm.export_values(cli, prefix, include_platform=bool(args.include_platform_descriptors))
    except aws_sm.AwsSecretsError as exc:
        raise SystemExit(str(exc)) from exc
    files = []
    if has_meta:
        export_live_bundle_descriptors(
            out,
            tenant="",
            project="",
            out_dir=out_dir,
            aws_region=region,
            aws_profile=profile,
            aws_sm_prefix=prefix,
            include_secrets=False,
        )
        files.append({"name": "bundles.yaml", "target": str(out_dir / "bundles.yaml")})
    else:
        out.print(f"[yellow]{prefix}/bundles-meta does not exist: bundles.yaml is not written.[/yellow]")
    written = aws_sm.write_values_to_descriptors(out_dir, values, replace=bool(args.replace_descriptor_files))
    files += [
        {"name": "secrets.yaml", "target": str(written.platform_path)},
        {"name": "bundles.secrets.yaml", "target": str(written.bundles_path)},
    ]
    if args.json_output:
        _print_json(
            {
                "status": "ok",
                "action": "export",
                "source": "aws-sm",
                "prefix": prefix,
                "out_dir": str(out_dir),
                "include_platform_descriptors": bool(args.include_platform_descriptors),
                "counts": {
                    "platform": written.platform_count,
                    "bundle": written.bundle_count,
                    "user": written.user_count,
                },
                "files": files,
            }
        )
        return
    out.print(f"[dim]AWS SM prefix:[/dim] {prefix}")
    out.print(
        f"[green]Exported {written.bundle_count} app, {written.user_count} per-person and "
        f"{written.platform_count} platform secret(s) to {out_dir} (owner-only).[/green]"
    )


def _read_cli_lock(workdir: Path | None = None) -> dict | None:
    try:
        return json.loads(_cli_lock_path(workdir).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _write_cli_lock(
    *,
    tenant: str,
    project: str,
    workdir: Path,
    docker_dir: Path,
    env_file: Path,
) -> None:
    lock_path = _cli_lock_path(workdir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps(
            {
                "tenant": tenant,
                "project": project,
                "workdir": str(workdir),
                "docker_dir": str(docker_dir),
                "env_file": str(env_file),
            },
            indent=2,
        )
    )


def _clear_cli_lock(workdir: Path | None = None) -> None:
    try:
        _cli_lock_path(workdir).unlink()
    except FileNotFoundError:
        pass


def _lock_running_services(lock: dict) -> set[str]:
    """Return the set of running Docker services for a lock entry, or empty set if stale/inaccessible."""
    docker_dir = Path(lock["docker_dir"]) if lock.get("docker_dir") else None
    env_file = Path(lock["env_file"]) if lock.get("env_file") else None
    if not (docker_dir and env_file and docker_dir.exists() and env_file.exists()):
        return set()
    try:
        return _compose_running_services(docker_dir, env_file)
    except Exception:
        return set()


def _same_runtime_workdir(left: object, right: object) -> bool:
    try:
        return Path(str(left)).expanduser().resolve() == Path(str(right)).expanduser().resolve()
    except Exception:
        return False


def _namespace_key(value: object) -> str:
    return str(value or "").strip().replace("_", "-")


def _lock_matches_target(
    lock: dict,
    *,
    tenant: str,
    project: str,
    workdir: Path | None = None,
) -> bool:
    lock_tenant = str(lock.get("tenant", "")).strip()
    lock_project = str(lock.get("project", "")).strip()
    if lock_tenant == tenant and lock_project == project:
        return True
    if (
        _namespace_key(lock_tenant) == _namespace_key(tenant)
        and _namespace_key(lock_project) == _namespace_key(project)
    ):
        return True
    if workdir is not None and lock.get("workdir") and _same_runtime_workdir(lock.get("workdir"), workdir):
        return True
    return False


def _check_before_start(
    console: Console,
    *,
    tenant: str,
    project: str,
    workdir: Path | None = None,
) -> None:
    """Raise SystemExit if a different deployment is already running. Clear stale locks silently."""
    lock = _read_cli_lock(workdir)
    if lock is None:
        return
    lock_tenant = str(lock.get("tenant", "")).strip()
    lock_project = str(lock.get("project", "")).strip()
    if _lock_matches_target(lock, tenant=tenant, project=project, workdir=workdir):
        return
    running = _lock_running_services(lock)
    if running:
        raise SystemExit(
            f"Another local KDCube deployment is already running.\n"
            f"  Tenant  : {lock_tenant}\n"
            f"  Project : {lock_project}\n"
            f"  Workdir : {lock.get('workdir', '?')}\n"
            f"  Services: {', '.join(sorted(running))}\n\n"
            f"Stop it first, then retry:\n"
            f"  kdcube stop --workdir {lock.get('workdir', '<workdir>')}"
        )
    _clear_cli_lock(workdir)


def _check_before_stop(workdir: Path, env_file: Path, docker_dir: Path) -> None:
    """Raise SystemExit if the target deployment is not running or a different one is."""
    running = set()
    try:
        running = _compose_running_services(docker_dir, env_file, strict=True)
    except Exception:
        pass

    if not running:
        raise SystemExit(
            f"Deployment is not running.\n"
            f"  Workdir: {workdir}"
        )

    target_tenant, target_project = _parse_workdir_namespace(workdir)
    lock = _read_cli_lock(workdir)
    if lock is not None:
        lock_tenant = str(lock.get("tenant", "")).strip()
        lock_project = str(lock.get("project", "")).strip()
        if not _lock_matches_target(lock, tenant=target_tenant, project=target_project, workdir=workdir):
            raise SystemExit(
                f"Cannot stop: a different deployment is currently running.\n"
                f"  Running  : {lock_tenant} / {lock_project}  ({lock.get('workdir', '?')})\n"
                f"  Requested: {target_tenant} / {target_project}  ({workdir})\n\n"
                f"Stop the running deployment first:\n"
                f"  kdcube stop --workdir {lock.get('workdir', '<workdir>')}"
            )


def _resolve_subcommand_workdir(
    workdir_arg: str | None,
    cli_defaults: dict,
    *,
    tenant_arg: str = "",
    project_arg: str = "",
) -> Path:
    """Resolve the namespaced runtime workdir for non-init subcommands.

    Precedence:
      1. ``--workdir <full-path>`` (explicit, takes precedence over everything).
      2. ``--tenant T --project P`` → compose under ``$DEFAULT_WORKDIR``
         (the platform-wide default base). Falls back to the
         ``safe_workspace_name`` form when the literal form is not initialized,
         for backward compatibility with older workdirs.
      3. ``cli_defaults["default_workdir"]`` (must be a full namespaced path).
      4. ``cli_defaults["default_tenant"]`` + ``["default_project"]`` →
         compose under ``$DEFAULT_WORKDIR``.
      5. Error.
    """
    if workdir_arg is not None and str(workdir_arg).strip():
        return Path(os.path.expanduser(workdir_arg)).resolve()

    tenant_arg = (tenant_arg or "").strip()
    project_arg = (project_arg or "").strip()

    def _compose_under_default(t: str, p: str) -> Path:
        base = Path(DEFAULT_WORKDIR).expanduser().resolve()
        literal = (base / f"{t}__{p}").resolve()
        if _read_install_meta_raw(literal) is not None:
            return literal
        safe = installer_mod.workspace_runtime_dir(base, t, p).resolve()
        if safe != literal and _read_install_meta_raw(safe) is not None:
            return safe
        return literal

    if tenant_arg and project_arg:
        return _compose_under_default(tenant_arg, project_arg)

    default_workdir = str(cli_defaults.get("default_workdir", "") or "").strip()
    if default_workdir:
        return Path(os.path.expanduser(default_workdir)).resolve()

    default_tenant = str(cli_defaults.get("default_tenant", "") or "").strip()
    default_project = str(cli_defaults.get("default_project", "") or "").strip()
    if default_tenant and default_project:
        return _compose_under_default(default_tenant, default_project)

    raise SystemExit(
        "No target workdir specified.\n"
        "Pass one of:\n"
        "  --tenant T --project P                            # primary form; "
        f"composes under {DEFAULT_WORKDIR}\n"
        "  --workdir <full-path>                             # explicit namespaced runtime\n"
        "or configure cli_defaults via:\n"
        "  kdcube defaults --default-tenant T --default-project P\n"
        "  kdcube defaults --default-workdir <full-path>"
    )


def _resolve_subcommand_repo(path_arg: str, *, workdir: Path, path_provided: bool = False) -> Path:
    if path_provided:
        return Path(os.path.expanduser(path_arg)).resolve()
    meta_repo = _repo_path_from_install_meta(_resolve_cli_workdir(workdir))
    if meta_repo is not None:
        return meta_repo
    return Path(os.path.expanduser(path_arg)).resolve()


def _descriptor_platform_repo(assembly: dict, fallback_repo: str) -> str:
    platform_repo = str(_get_nested(assembly, "platform", "repo") or fallback_repo).strip()
    return platform_repo or fallback_repo


def _ensure_descriptor_platform_repo(
    console: Console,
    *,
    repo_path: Path,
    path_provided: bool,
    assembly: dict,
    fallback_repo: str,
) -> None:
    if path_provided:
        if not _is_git_repo(repo_path):
            raise SystemExit(f"Provided --path is not a git repo: {repo_path}")
        return

    ensure_repo(console, _descriptor_platform_repo(assembly, fallback_repo), repo_path)







def _bootstrap_repo_for_defaults(
    console: Console,
    *,
    repo: str,
    repo_path: Path,
    path_provided: bool,
) -> tuple[Path, Path]:
    """Ensure the platform repo exists and return (repo_path, descriptors_location).

    Used when --descriptors-location is omitted but a source selector (--latest,
    --upstream, --release, --build) implies non-interactive mode.  The repo's
    deployment/ directory is used as the implicit descriptor source so that a
    plain ``kdcube --upstream`` works without pre-prepared descriptors.
    """
    if path_provided:
        if not _is_git_repo(repo_path):
            raise SystemExit(f"Provided --path is not a git repo: {repo_path}")
    else:
        ensure_repo(console, repo, repo_path)

    descriptors_location = repo_path / "app" / "ai-app" / "deployment"
    if not descriptors_location.is_dir() or not (descriptors_location / "assembly.yaml").exists():
        raise SystemExit(
            f"Could not find deployment descriptors under {descriptors_location}. "
            "Ensure the platform repo contains app/ai-app/deployment/assembly.yaml."
        )
    return repo_path, descriptors_location


def main() -> None:
    preparse_quiet = _cli_quiet_requested(sys.argv[1:])
    console = Console()
    if not preparse_quiet:
        print_cli_banner()
    parser = argparse.ArgumentParser(description="KDCube Apps bootstrap CLI")
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress the banner and routine success chatter",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help=argparse.SUPPRESS)
    parser.add_argument(
        "--path",
        default=str(DEFAULT_DIR),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--workdir",
        default=str(DEFAULT_WORKDIR),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--descriptors-location",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--upstream",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--release",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--reset-config",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--remove-volumes",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--secrets-set",
        action="append",
        default=[],
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--secrets-prompt",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--proxy-ssl",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--no-proxy-ssl",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dry-run-print-env",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--tenant",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--project",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--aws-region",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--aws-profile",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--aws-sm-prefix",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--default-tenant",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--default-project",
        default="",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--default-workdir",
        default="",
        help=argparse.SUPPRESS,
    )
    subparsers = parser.add_subparsers(dest="command")

    def _add_quiet_arg(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "-q",
            "--quiet",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Suppress the banner and routine success chatter",
        )

    def _add_bundle_activation_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--commit",
            default=None,
            dest="activation_commit",
            help=(
                "With `reload`, load the bundle's subtree at this commit, tag or branch as a snapshot "
                "instead of the mounted tree. Pinned on this host first; the proc refuses a ref that moved."
            ),
        )
        subparser.add_argument(
            "--expect",
            default=None,
            dest="activation_expect",
            help="With `reload --commit`, the full sha the ref must resolve to on the proc (default: the host pin).",
        )

    _sp = subparsers.add_parser(
        "authority",
        help="Preview or apply the durable authority generation cutover.",
    )
    configure_authority_parser(
        _sp,
        add_quiet=_add_quiet_arg,
        default_path=DEFAULT_DIR,
    )

    _sp = subparsers.add_parser("stop", help="Stop the local Docker Compose stack")
    _add_quiet_arg(_sp)
    _sp.add_argument("--tenant", default="", help="Tenant of the runtime to stop. With --project, composes under the platform default base.")
    _sp.add_argument("--project", default="", help="Project of the runtime to stop. Pair with --tenant.")
    _sp.add_argument("--workdir", default=None, help="(Advanced) Fully-qualified namespaced runtime workdir to stop")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument("--remove-volumes", action="store_true", help="Also pass -v to docker compose down")

    _sp = subparsers.add_parser("reload", help="Reload a bundle from its descriptor")
    _add_quiet_arg(_sp)
    _sp.add_argument("bundle_id", help="Bundle ID to reload")
    _sp.add_argument("--tenant", default="", help="Tenant of the runtime. With --project, composes under the platform default base.")
    _sp.add_argument("--project", default="", help="Project of the runtime. Pair with --tenant.")
    _sp.add_argument("--workdir", default=None, help="(Advanced) Fully-qualified namespaced runtime workdir")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _add_bundle_activation_args(_sp)
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON")
    _sp.add_argument(
        "--verbose",
        action="store_true",
        help="Show the raw docker compose command and proc response",
    )

    _sp = subparsers.add_parser("bundle", help="Create, update, delete, or inspect a staged bundle entry")
    _add_quiet_arg(_sp)
    _sp.add_argument(
        "bundle_id",
        nargs="?",
        help="Bundle ID to patch, or one of: status, reload, config, catalog, delete",
    )
    _sp.add_argument("status_bundle_id", nargs="?", help=argparse.SUPPRESS)
    _sp.add_argument("--tenant", default="", help="Tenant of the runtime. With --project, composes under the platform default base.")
    _sp.add_argument("--project", default="", help="Project of the runtime. Pair with --tenant.")
    _sp.add_argument("--workdir", default=None, help="(Advanced) Fully-qualified namespaced runtime workdir")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="With `bundle status`, `bundle reload`, `bundle config apply`, or `bundle catalog check`, print JSON",
    )
    _sp.add_argument(
        "--verbose",
        action="store_true",
        help="With `bundle reload`, `bundle delete`, `bundle catalog check`, or `bundle config apply --reload`, show the raw docker compose command and proc response",
    )
    _sp.add_argument(
        "--live",
        action="store_true",
        dest="live_status",
        help="With `bundle status`, ask local chat-proc to validate the explicit bundle id",
    )
    _sp.add_argument(
        "--apps",
        dest="status_apps",
        default="",
        help="With `bundle status --live --json`: comma-separated app ids, attested from ONE chat-proc request "
             "(`kdcube info --instance` uses it, so a receipt stays within the anonymous burst limit)",
    )
    # Source mode (mutually exclusive)
    _src_grp = _sp.add_mutually_exclusive_group()
    _src_grp.add_argument(
        "--local-path",
        metavar="PATH",
        default=None,
        dest="local_path",
        help="Set bundle source to a local/container-visible path (clears git fields)",
    )
    _src_grp.add_argument(
        "--git-repo",
        metavar="REPO",
        default=None,
        dest="git_repo",
        help="Set bundle source to a git repo URL (clears path field)",
    )
    _sp.add_argument(
        "--git-ref",
        metavar="REF",
        default=None,
        dest="git_ref",
        help="Git ref/tag (required with --git-repo)",
    )
    _sp.add_argument(
        "--git-subdir",
        metavar="SUBDIR",
        default=None,
        dest="git_subdir",
        help="Subdirectory within the git repo that contains the bundle",
    )
    # Identity fields
    _sp.add_argument("--name", default=None, help="Display name for the bundle")
    _sp.add_argument("--module", default=None, help="Python module name (default: entrypoint)")
    _sg = _sp.add_mutually_exclusive_group()
    _sg.add_argument(
        "--singleton",
        dest="singleton",
        action="store_const",
        const=True,
        default=None,
        help="Mark bundle as singleton",
    )
    _sg.add_argument(
        "--no-singleton",
        dest="singleton",
        action="store_const",
        const=False,
        help="Mark bundle as non-singleton",
    )
    # Config / secrets patch ops
    _sp.add_argument(
        "--set-config",
        nargs=2,
        metavar=("KEY", "VALUE"),
        action="append",
        default=[],
        dest="set_config",
        help="Set a config value by dotted key path",
    )
    _sp.add_argument(
        "--set-secret",
        nargs=2,
        metavar=("KEY", "VALUE"),
        action="append",
        default=[],
        dest="set_secret",
        help="Set a secret value by dotted key path",
    )
    _sp.add_argument(
        "--del-config",
        metavar="KEY",
        action="append",
        default=[],
        dest="del_config",
        help="Delete a config key by dotted path",
    )
    _sp.add_argument(
        "--del-secret",
        metavar="KEY",
        action="append",
        default=[],
        dest="del_secret",
        help="Delete a secret key by dotted path",
    )
    _sp.add_argument(
        "--delete",
        action="store_true",
        default=False,
        help="Compatibility form of `kdcube bundle delete <bundle_id>`",
    )
    _sp.add_argument(
        "--purge-data",
        action="store_true",
        help=(
            "With bundle delete, permit the installed app hook to remove durable app-owned "
            "data; requires a running chat-proc"
        ),
    )
    _sp.add_argument(
        "--force-retire",
        action="store_true",
        help=(
            "With bundle delete, continue retirement after deprovision failure and report "
            "cleanup incomplete; does not authorize or claim data purge"
        ),
    )
    _sp.add_argument(
        "--descriptors-location",
        default="",
        help="With `bundle config apply`, source directory containing bundles.yaml and optional bundles.secrets.yaml",
    )
    _sp.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview `bundle config apply` or standalone --set-config and --del-config edits without writing",
    )
    _sp.add_argument(
        "--reload",
        action="store_true",
        dest="reload_changed",
        help="With `bundle config apply`, reload changed IDs and retire removed IDs after staging descriptors",
    )
    _add_bundle_activation_args(_sp)
    _sp = subparsers.add_parser("config", help="Export or import runtime descriptors")
    _add_quiet_arg(_sp)
    _sp.add_argument("config_action", choices=("export", "import", "apply"), help="Descriptor operation")
    _sp.add_argument("--tenant", default="", help="Tenant of the runtime. With --project, composes under the platform default base.")
    _sp.add_argument("--project", default="", help="Project of the runtime. Pair with --tenant.")
    _sp.add_argument("--workdir", default=None, help="(Advanced) Fully-qualified namespaced runtime workdir")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument(
        "--auth-type",
        choices=("bundle", "cognito", "simple", "delegated"),
        default="",
        help="With `config apply`, the platform authentication method to reconfigure to.",
    )
    _sp.add_argument("--provider", default="", help="With `config apply --auth-type bundle`, the login provider. Supported: google.")
    _sp.add_argument("--client-id", default="", help="With `config apply --auth-type bundle`, the Google OAuth client id (Web application).")
    _sp.add_argument(
        "--bootstrap-admin-email",
        default="",
        help="With `config apply --auth-type bundle`, the verified Google email granted platform super-admin on first login.",
    )
    _sp.add_argument("--cognito-region", default="", help="With `config apply --auth-type cognito|delegated`, the Cognito region.")
    _sp.add_argument("--cognito-user-pool-id", default="", help="With `config apply --auth-type cognito|delegated`, the Cognito user pool id.")
    _sp.add_argument("--cognito-app-client-id", default="", help="With `config apply --auth-type cognito|delegated`, the Cognito app client id.")
    _sp.add_argument("--cognito-service-client-id", default="", help="With `config apply --auth-type cognito|delegated`, the Cognito service (machine) client id.")
    _sp.add_argument("--restart", action="store_true", help="With `config apply`, restart the runtime after writing the new configuration.")
    _sp.add_argument("-i", "--interactive", action="store_true", help="With `config apply`, prompt for auth fields not given as flags.")
    _sp.add_argument("--out-dir", default="", help="With `config export`, output directory for exported files")
    _sp.add_argument("--descriptors-location", default="", help="With `config import`, source directory containing descriptors")
    _sp.add_argument(
        "--include-platform-descriptors",
        action="store_true",
        help=(
            "Include assembly.yaml, secrets.yaml, and gateway.yaml in addition to bundle descriptors. "
            "With `config export` of a secrets-file runtime, also writes the runtime secrets folder "
            "(app secrets) as secrets/ in the layout the services read."
        ),
    )
    _sp.add_argument(
        "--include-user-data",
        action="store_true",
        help=(
            "With `config export --include-platform-descriptors`, also write per-user secrets "
            "(secrets/<bundle>/users/) and user props (user-data/user_bundle_props.json). With "
            "`config import`, insert those user props into the running runtime through delegated management "
            "(never overwriting; counts only). Tokens Connection Hub acquires and its own props never move."
        ),
    )
    _sp.add_argument(
        "--aws-region",
        default="",
        help="With `config export` or `config import`, read or write AWS Secrets Manager directly in this region.",
    )
    _sp.add_argument(
        "--aws-profile",
        default="",
        help="With `config export` or `config import`, read or write AWS Secrets Manager directly with this AWS profile.",
    )
    _sp.add_argument(
        "--aws-sm-prefix",
        default="",
        help=(
            "With `config export` or `config import`, the AWS Secrets Manager prefix to read or write directly "
            "(default kdcube/<tenant>/<project>)."
        ),
    )
    _sp.add_argument(
        "--write-rule",
        choices=aws_sm.WRITE_RULES,
        default=None,
        help=(
            "With `config import` into AWS Secrets Manager: overwrite (default) writes new and changed keys; "
            "write-new writes only keys that have no value yet."
        ),
    )
    _sp.add_argument(
        "--no-runtime-writers",
        action="store_true",
        help=(
            "With `config import` into AWS Secrets Manager, confirm that no runtime writes secrets under "
            "the prefix during the import. Required with --yes."
        ),
    )
    _sp.add_argument("--dry-run", action="store_true", help="With `config import` or `config apply`, show what would change without writing")
    _sp.add_argument(
        "--yes",
        action="store_true",
        help="With provider-backed `config import`, confirm governed secret upserts after a dry run.",
    )
    _sp.add_argument(
        "--credential-stdin",
        action="store_true",
        help="With provider-backed `config import`, read the delegated bearer from the first stdin line.",
    )
    _sp.add_argument(
        "--no-open",
        action="store_true",
        help="Print browser authorization recovery without opening it automatically.",
    )
    _sp.add_argument(
        "--no-wait",
        action="store_true",
        help="With provider-backed `config import`, do not wait for interactive consent retry.",
    )
    _sp.add_argument(
        "--wait-seconds",
        type=float,
        default=300.0,
        help="With provider-backed `config export`, browser approval timeout.",
    )
    _sp.add_argument(
        "--replace-descriptor-files",
        action="store_true",
        help="With provider-backed `config export`, replace an existing literal secret descriptor pair.",
    )
    _sp.add_argument(
        "--skip-secret-values",
        action="store_true",
        help=(
            "With `config import`, apply ordinary descriptors while preserving "
            "the target's current secret values and backend."
        ),
    )
    _sp.add_argument("--reload", action="store_true", dest="reload_changed", help="With `config import`, reload changed bundle ids after staging descriptors")
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON")
    _sp.add_argument(
        "--verbose",
        action="store_true",
        help="With `config import --reload`, show the raw docker compose command and proc response",
    )

    _sp = subparsers.add_parser(
        "secrets",
        help="Manage exact secrets and inspect or migrate their storage backend",
    )
    configure_secrets_parser(
        _sp,
        add_quiet=_add_quiet_arg,
        default_path=DEFAULT_DIR,
    )

    _sp = subparsers.add_parser("export", help="Export live bundle descriptors")
    _add_quiet_arg(_sp)
    _sp.add_argument("--workdir", default=None, help="Namespaced runtime workdir")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument("--tenant", default="", help="Tenant for AWS SM export")
    _sp.add_argument("--project", default="", help="Project for AWS SM export")
    _sp.add_argument("--out-dir", default="", help="Output directory for exported files")
    _sp.add_argument("--aws-region", default="", help="AWS region for AWS SM export")
    _sp.add_argument("--aws-profile", default="", help="AWS profile for AWS SM export")
    _sp.add_argument("--aws-sm-prefix", default="", help="AWS SM prefix override")

    _sp = subparsers.add_parser(
        "provision",
        help="Provision a KDCube instance from a prepared seed environment (several per host, each its own project)",
    )
    _add_quiet_arg(_sp)
    _sp.add_argument("--instance", required=True, help="Instance name: 1-40 lowercase letters, digits, hyphens")
    _sp.add_argument("--from", dest="seed", default="", help="Seed workdir (secrets-file, all-in-one) to copy")
    _sp.add_argument("--from-export", dest="from_export", default="",
                     help="Or a directory `kdcube config export --include-platform-descriptors` wrote")
    _sp.add_argument("--refs", required=True, help="kdcube=<ref>[,<app id>=<ref>...]")
    _sp.add_argument("--port-base", dest="port_base", type=int, required=True, help="First host port of the instance")
    _sp.add_argument("--lease-until", dest="lease_until", default="", help="UTC time the instance may be removed")
    _sp.add_argument("--platform-path", dest="platform_path", default="",
                     help="A clean tree of kdcube at the ref; without it, init uses --release <ref>")
    _sp.add_argument("--wait", action="store_true", help="Wait until chat-proc and ingress report ready")
    _sp.add_argument("--timeout", type=float, default=900.0, help="Seconds --wait waits (default 900)")
    _sp.add_argument("--instances-base", dest="instances_base", default="", help="Where instances live")
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print the receipt as JSON")

    _sp = subparsers.add_parser("deprovision", help="Remove one instance: its stack, its own images, its folder")
    _add_quiet_arg(_sp)
    _sp.add_argument("instance", help="Instance name")
    _sp.add_argument("--yes", action="store_true", help="Remove; without it, only list what would be removed")
    _sp.add_argument("--instances-base", dest="instances_base", default="", help="Where instances live")
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON")

    _sp = subparsers.add_parser("instances", help="List the instances on this host")
    _add_quiet_arg(_sp)
    _sp.add_argument("instances_action", choices=["list"], help="list")
    _sp.add_argument("--instances-base", dest="instances_base", default="", help="Where instances live")
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON")

    _sp = subparsers.add_parser("info", help="Show CLI defaults and runtime info")
    _add_quiet_arg(_sp)
    _sp.add_argument("--workdir", default="", help="Initialized runtime workdir to inspect")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument("--tenant", default="", help="Tenant for workdir resolution or disambiguation")
    _sp.add_argument("--project", default="", help="Project for workdir resolution or disambiguation")
    _sp.add_argument("--show-defaults", action="store_true", help="Show stored CLI defaults")
    _sp.add_argument("--instance", default="", help="Print an instance's receipt; exits nonzero on MISMATCH or not ready")
    _sp.add_argument("--instances-base", dest="instances_base", default="", help="Where instances live")
    _sp.add_argument("--remote", default="", help="Print the receipt of a deployment running on AWS ECS, read-only")
    _sp.add_argument("--region", default="", help="With --remote: the AWS region")
    _sp.add_argument("--cluster", default="", help="With --remote: the ECS cluster")
    _sp.add_argument("--descriptors", default="", help="With --remote: the deployment's descriptor folder")
    _sp.add_argument("--endpoint", action="append", default=[], help="With --remote: a health URL to check (repeatable)")
    _sp.add_argument("--aws-profile", dest="aws_profile", default="", help="With --remote: the AWS profile to read with")
    _sp.add_argument("--log-window-minutes", dest="log_window_minutes", type=int, default=180,
                     help="With --remote: how far back the chat-proc log scan may go")
    _sp.add_argument("--log-max-events", dest="log_max_events", type=int, default=1000,
                     help="With --remote: the most log events the scan reads")
    _sp.add_argument("--allow-unattested-apps", dest="allow_unattested_apps", action="store_true",
                     help="With --remote: an app with no marker in the scan (UNKNOWN) does not fail the receipt")
    _sp.add_argument(
        "--show-current-running-runtime",
        action="store_true",
        help="Show the currently running deployment",
    )
    _sp.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON")

    _sp = subparsers.add_parser("clean", help="Clean local Docker image/cache artifacts")
    _add_quiet_arg(_sp)

    _sp = subparsers.add_parser("defaults", help="Save persistent operator defaults")
    _add_quiet_arg(_sp)
    _sp.add_argument("--default-tenant", default="", help="Default tenant to persist")
    _sp.add_argument("--default-project", default="", help="Default project to persist")
    _sp.add_argument("--default-workdir", default="", help="Default workdir to persist")

    _sp = subparsers.add_parser("start", help="Start the Docker Compose stack for an initialized workdir")
    _add_quiet_arg(_sp)
    _sp.add_argument("--tenant", default="", help="Tenant of the runtime to start. With --project, composes under the platform default base.")
    _sp.add_argument("--project", default="", help="Project of the runtime to start. Pair with --tenant.")
    _sp.add_argument("--workdir", default=None, help="(Advanced) Fully-qualified namespaced runtime workdir to start")
    _sp.add_argument("--path", default=str(DEFAULT_DIR), help="Platform repo path")
    _sp.add_argument("--build", action="store_true", help="Build/rebuild images before starting")
    _sp.add_argument(
        "--no-docker-maintenance",
        action="store_true",
        help="With --build: skip the Docker storage maintenance around the build (KDCube's dangling images and "
             "the bounded BuildKit cache prune). kdcube provision always passes it.",
    )

    _sp = subparsers.add_parser(
        "init",
        help=(
            "First-time setup of a runtime workdir. Refuses if the target workdir is already initialized; "
            "use `kdcube refresh` for re-init."
        ),
    )
    _add_quiet_arg(_sp)
    _sp.add_argument(
        "--tenant",
        default="",
        help=(
            "Tenant name for the new runtime. With --project, composes the "
            "runtime path under the platform default base "
            "(~/.kdcube/kdcube-runtime/<tenant>__<project>). This is the "
            "recommended primary form."
        ),
    )
    _sp.add_argument(
        "--project",
        default="",
        help="Project name for the new runtime. Pair with --tenant.",
    )
    _sp.add_argument(
        "--workdir",
        default="",
        help=(
            "(Advanced) Fully-qualified namespaced runtime workdir to create "
            "(e.g. /opt/kdcube/<tenant>__<project>). Use when the runtime "
            "should live outside the default base."
        ),
    )
    _sp.add_argument(
        "--workdir-base",
        default="",
        help=(
            "(Advanced) Parent directory under which to create a new namespaced "
            "runtime. Requires --tenant and --project. Use only when the runtime "
            "should live outside the platform default base."
        ),
    )
    _sp.add_argument(
        "--path",
        default=str(DEFAULT_DIR),
        help="Local platform repo path. Without --upstream/--latest/--release, init copies this source into the runtime workdir.",
    )
    _sp.add_argument("--descriptors-location", default="", help="Directory containing the descriptor set")
    _sp.add_argument("--latest", action="store_true", help="Use the latest platform release")
    _sp.add_argument("--upstream", action="store_true", help="Use upstream repo state instead of assembly platform.ref")
    _sp.add_argument("--release", default="", help="Use a specific platform release ref")
    _sp.add_argument("--build", action="store_true", help="Build images after staging the runtime, without starting containers")
    _sp.add_argument(
        "--reset-config",
        action="store_true",
        help="Re-run config prompts and allow editing existing values",
    )
    _sp.add_argument(
        "--reset",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    _sp.add_argument(
        "--prompt-secrets",
        action="store_true",
        help="Prompt for standard secret values and stage them into config/secrets.yaml",
    )
    _sp.add_argument(
        "--set-secret",
        action="append",
        nargs=2,
        metavar=("KEY", "VALUE"),
        default=[],
        help="Stage one dotted secret key into config/secrets.yaml (repeatable)",
    )
    _sp.add_argument(
        "--cors-origin",
        action="append",
        metavar="ORIGIN",
        default=[],
        help="Append an allowed CORS origin to staged config/assembly.yaml (repeatable)",
    )
    _sp.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help=(
            "Run the first-time setup prompts. This is the default when stdin and "
            "stdout are attached to a terminal."
        ),
    )
    _sp.add_argument(
        "--non-interactive",
        action="store_true",
        help=(
            "Disable first-time prompts. Required auth/provider inputs must then be "
            "supplied as flags or in the descriptor set."
        ),
    )
    _sp.add_argument(
        "--auth-type",
        choices=("bundle", "cognito", "simple", "delegated"),
        default="",
        help=(
            "Platform authentication method. 'bundle' is server-side login "
            "(the app hosts the login page; KDCube accepts the result as a platform "
            "session). Overrides the auth method selected by the staged descriptor."
        ),
    )
    _sp.add_argument(
        "--provider",
        default="",
        help="Application-hosted login provider for --auth-type bundle. Supported: google.",
    )
    _sp.add_argument(
        "--client-id",
        default="",
        help="Google OAuth client id (Web application) for --auth-type bundle.",
    )
    _sp.add_argument(
        "--bootstrap-admin-email",
        default="",
        help=(
            "Verified Google email that receives the platform super-admin role on "
            "first login, for --auth-type bundle."
        ),
    )
    _sp.add_argument("--cognito-region", default="", help="Cognito region for --auth-type cognito|delegated.")
    _sp.add_argument("--cognito-user-pool-id", default="", help="Cognito user pool id for --auth-type cognito|delegated.")
    _sp.add_argument("--cognito-app-client-id", default="", help="Cognito app client id for --auth-type cognito|delegated.")
    _sp.add_argument("--cognito-service-client-id", default="", help="Cognito service (machine) client id for --auth-type cognito|delegated.")
    _sp.add_argument(
        "--enable-telegram",
        action="store_true",
        help=(
            "Configure the Telegram companion after server-side login setup. "
            "Reads the bot token from KDCUBE_TELEGRAM_BOT_TOKEN and needs --external-https-url."
        ),
    )
    _sp.add_argument(
        "--external-https-url",
        default="",
        help=(
            "Externally reachable HTTPS URL Telegram uses to reach the runtime "
            "(webhook and Mini App). Required with --enable-telegram."
        ),
    )

    _sp = subparsers.add_parser(
        "refresh",
        help=(
            "Refresh an already-initialized runtime: rebuild images (with --build) "
            "and restart the stack. Never modifies staged descriptors."
        ),
    )
    _add_quiet_arg(_sp)
    _sp.add_argument(
        "--tenant",
        default="",
        help=(
            "Tenant name of the runtime to refresh. With --project, composes "
            "the runtime path under the platform default base "
            "(~/.kdcube/kdcube-runtime/<tenant>__<project>). This is the "
            "recommended primary form."
        ),
    )
    _sp.add_argument(
        "--project",
        default="",
        help="Project name of the runtime to refresh. Pair with --tenant.",
    )
    _sp.add_argument(
        "--workdir",
        default="",
        help=(
            "(Advanced) Fully-qualified namespaced runtime workdir to refresh. "
            "Use when the runtime lives outside the default base."
        ),
    )
    _sp.add_argument(
        "--workdir-base",
        default="",
        help=(
            "(Advanced) Parent directory under which the runtime lives. "
            "Requires --tenant and --project. Use only when the runtime is "
            "not under the platform default base."
        ),
    )
    _sp.add_argument(
        "--path",
        default=str(DEFAULT_DIR),
        help="Local platform repo path (used for rebuilding images). Defaults to install-meta.json's repo_root when omitted.",
    )
    _sp.add_argument("--latest", action="store_true", help="Refresh against the latest platform release advertised by the selected repo.")
    _sp.add_argument("--upstream", action="store_true", help="Refresh against origin/main of the selected platform repo.")
    _sp.add_argument("--release", default="", help="Refresh against a specific platform git ref/tag before rebuilding.")
    _sp.add_argument("--build", action="store_true", help="Rebuild platform Docker images before restarting.")
    _sp.add_argument(
        "--maintainer-local-python-package",
        action="append",
        default=[],
        metavar="DIST=SOURCE_DIR",
        help=(
            "Build a distribution from a local checkout instead of the package index. "
            "Required with --build whenever the image pins a version that is only "
            "in your working tree, which is the normal case for a maintainer: "
            "without it pip resolves that distribution publicly, finds an unrelated "
            "placeholder, and the build fails. Repeat per distribution, "
            "e.g. app-foundation=/path/to/app-ecosystem/packages/app-foundation."
        ),
    )
    _sp.add_argument(
        "--no-restart",
        action="store_true",
        help="Do not restart the stack after refresh (useful for build-only invocations).",
    )

    args = parser.parse_args()
    args.quiet = bool(_cli_explicit_quiet_requested(sys.argv[1:]) or getattr(args, "quiet", False))
    if args.quiet and not bool(getattr(args, "json_output", False)):
        console = Console(file=_NullWriter())

    def _arg_provided(name: str) -> bool:
        return any(arg == name or arg.startswith(f"{name}=") for arg in sys.argv[1:])

    if args.command == "info" and str(getattr(args, "remote", "") or "").strip():
        from kdcube_cli.remote_receipt import run_remote_receipt

        raise SystemExit(run_remote_receipt(args, console))

    if args.command in ("provision", "deprovision", "instances") or (
        args.command == "info" and str(getattr(args, "instance", "") or "").strip()
    ):
        from kdcube_cli.instances_lifecycle import run_instances_command

        raise SystemExit(run_instances_command(args, console))

    if args.command == "init":
        args.interactive = _init_interactive_mode(
            explicit_interactive=bool(args.interactive),
            explicit_noninteractive=bool(args.non_interactive),
        )

    if args.dry_run and (args.secrets_set or args.secrets_prompt):
        console.print("[yellow]Dry run ignores --secrets-set/--secrets-prompt (env generation only).[/yellow]")
        args.secrets_set = []
        args.secrets_prompt = False

    repo_path = Path(os.path.expanduser(args.path)).resolve()
    path_provided = _arg_provided("--path")
    workdir_arg = _arg_provided("--workdir")
    workdir = Path(os.path.expanduser(args.workdir or str(DEFAULT_WORKDIR))).expanduser().resolve()
    cli_defaults = _load_cli_defaults()
    if not workdir_arg and "default_workdir" in cli_defaults:
        workdir = Path(cli_defaults["default_workdir"]).resolve()
    implicit_descriptors_location: Path | None = None
    if (
        workdir_arg
        and not args.descriptors_location
        and not args.secrets_set
        and not args.secrets_prompt
    ):
        implicit_descriptors_location = _canonical_descriptor_dir_from_initialized_workdir(workdir)
    effective_descriptors_location = (
        Path(os.path.expanduser(args.descriptors_location)).expanduser().resolve()
        if args.descriptors_location
        else implicit_descriptors_location
    )
    # The runtime-window lock a host watch reads (kdcube_cli/window_lock.py): held around start, refresh,
    # reload and bundle reload, released below whatever the outcome.
    _window: window_lock.WindowLock | None = None
    try:
        if args.command == "authority":
            _authority_workdir = _resolve_subcommand_workdir(
                args.workdir,
                cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _authority_repo = _resolve_subcommand_repo(
                args.path,
                workdir=_authority_workdir,
                path_provided=_arg_provided("--path"),
            )
            _authority_context = _build_paths_for_repo(
                _authority_repo,
                _authority_workdir,
            )
            output = run_authority_command(
                args,
                runtime=AuthorityCutoverRuntime(
                    docker_dir=_authority_context.docker_dir,
                    config_dir=_authority_context.config_dir,
                    env_file=_authority_context.config_dir / ".env",
                ),
            )
            if output.strip() and not args.verbose:
                console.print(output.rstrip())
            return
        if args.command == "secrets":
            _explicit_secret_workdir = bool(
                str(getattr(args, "workdir", "") or "").strip()
            )
            _effective_tenant = str(
                getattr(args, "tenant", "")
                or (
                    ""
                    if _explicit_secret_workdir
                    else cli_defaults.get("default_tenant", "")
                )
                or ""
            ).strip()
            _effective_project = str(
                getattr(args, "project", "")
                or (
                    ""
                    if _explicit_secret_workdir
                    else cli_defaults.get("default_project", "")
                )
                or ""
            ).strip()
            try:
                if is_management_secret_command(args):
                    _management_workdir = None
                    if not str(getattr(args, "endpoint", "") or "").strip():
                        _management_workdir = _resolve_subcommand_workdir(
                            args.workdir,
                            cli_defaults,
                            tenant_arg=_effective_tenant,
                            project_arg=_effective_project,
                        )
                    _exit_code = run_management_secret_command(
                        args,
                        local_workdir=_management_workdir,
                        tenant=_effective_tenant,
                        project=_effective_project,
                    )
                    if _exit_code:
                        raise SystemExit(_exit_code)
                    return
                if is_backend_status_command(args):
                    _status_workdir = _resolve_subcommand_workdir(
                        args.workdir,
                        cli_defaults,
                        tenant_arg=_effective_tenant,
                        project_arg=_effective_project,
                    )
                    _print_json(
                        backend_status(
                            workdir=_status_workdir,
                            tenant=_effective_tenant,
                            project=_effective_project,
                        )
                    )
                    return
                if is_secret_namespace_command(args):
                    if not args.dry_run and not args.yes:
                        raise SystemExit(
                            "Namespace migration requires --yes; run --dry-run first."
                        )
                    _namespace_workdir = _resolve_subcommand_workdir(
                        args.workdir,
                        cli_defaults,
                        tenant_arg=_effective_tenant,
                        project_arg=_effective_project,
                    )
                    result = migrate_platform_secret_namespace(
                        _namespace_workdir / "config",
                        dry_run=bool(args.dry_run),
                    )
                    _print_json(result.to_dict())
                    if result.conflicts:
                        raise SystemExit(3)
                    return
            except ManagementCliError as exc:
                raise SystemExit(f"error[{exc.code}]: {exc.message}") from exc
            except SecretNamespaceMigrationError as exc:
                raise SystemExit(f"error[secret_namespace_migration_failed]: {exc}") from exc
            if not is_host_vault_lifecycle_command(args) or args.secrets_action not in {
                "prepare",
                "stage",
                "activate",
                "recover",
                "renew",
            }:
                raise SystemExit("Unsupported secrets operation.")
            _workdir = _resolve_subcommand_workdir(
                args.workdir,
                cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _resolved = _resolve_cli_workdir(_workdir)
            _repo = _resolve_subcommand_repo(
                args.path,
                workdir=_resolved,
                path_provided=_arg_provided("--path"),
            )
            if args.secrets_action == "prepare":
                if args.wait_seconds < 5 or args.wait_seconds > 600:
                    raise SystemExit("--wait-seconds must be between 5 and 600.")
                prepare_host_vault_secrets(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    dry_run=bool(args.dry_run),
                    json_output=bool(args.json_output),
                    wait_seconds=float(args.wait_seconds),
                )
                return
            if args.secrets_action == "stage":
                stage_host_vault_secrets(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    dry_run=bool(args.dry_run),
                    json_output=bool(args.json_output),
                )
                return
            if args.secrets_action == "renew":
                if not args.dry_run and not args.yes:
                    if args.json_output or not sys.stdin.isatty():
                        raise SystemExit(
                            "Host-vault certificate renewal requires --yes in non-interactive "
                            "or JSON mode; run --dry-run first."
                        )
                    confirmed = Confirm.ask(
                        "Renew the host-vault server and client certificates and restart "
                        "the local vault service now?",
                        default=False,
                    )
                    if not confirmed:
                        console.print("[dim]Host-vault renewal cancelled; nothing was changed.[/dim]")
                        return
                renew_host_vault_certificates_cli(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    dry_run=bool(args.dry_run),
                    json_output=bool(args.json_output),
                    days=int(args.days),
                    vault_home=str(args.vault_home or ""),
                    vault_python=str(args.vault_python or ""),
                )
                return
            if args.wait_seconds < 5 or args.wait_seconds > 600:
                raise SystemExit("--wait-seconds must be between 5 and 600.")
            if args.secrets_action == "recover":
                if not args.yes:
                    if args.json_output or not sys.stdin.isatty():
                        raise SystemExit(
                            "Host-vault recovery requires --yes in non-interactive or JSON mode."
                        )
                    confirmed = Confirm.ask(
                        "Recover the interrupted activation to secrets-file with the "
                        "ephemeral sidecar now?",
                        default=False,
                    )
                    if not confirmed:
                        console.print(
                            "[dim]Host-vault recovery cancelled; no runtime was changed.[/dim]"
                        )
                        return
                recover_host_vault_secrets(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    json_output=bool(args.json_output),
                    wait_seconds=float(args.wait_seconds),
                )
                return
            if not args.dry_run and not args.yes:
                if args.json_output or not sys.stdin.isatty():
                    raise SystemExit(
                        "Host-vault activation requires --yes in non-interactive or JSON mode."
                    )
                confirmed = Confirm.ask(
                    "Switch chat-ingress and chat-proc to the staged host vault now?",
                    default=False,
                )
                if not confirmed:
                    console.print("[dim]Host-vault activation cancelled; no runtime was changed.[/dim]")
                    return
            activate_host_vault_secrets(
                console,
                repo_root=_repo,
                workdir=_resolved,
                dry_run=bool(args.dry_run),
                json_output=bool(args.json_output),
                wait_seconds=float(args.wait_seconds),
            )
            return
        if args.command == "defaults":
            updates: dict[str, str] = {}
            if args.default_tenant.strip():
                updates["default_tenant"] = args.default_tenant.strip()
            if args.default_project.strip():
                updates["default_project"] = args.default_project.strip()
            if args.default_workdir.strip():
                updates["default_workdir"] = str(
                    Path(os.path.expanduser(args.default_workdir)).resolve()
                )
            if not updates:
                raise SystemExit(
                    "Provide at least one of --default-tenant, --default-project, "
                    "or --default-workdir."
                )
            cli_defaults.update(updates)
            _save_cli_defaults(cli_defaults)
            console.print(f"[green]Defaults saved to {DEFAULT_DEFAULTS_FILE}:[/green]")
            for k, v in cli_defaults.items():
                console.print(f"  {k}: {v}")
            return
        if args.command == "clean":
            clean_docker_images(console)
            return
        if args.command == "info":
            _eff_tenant = str(args.tenant or cli_defaults.get("default_tenant", "") or "").strip() or None
            _eff_project = str(args.project or cli_defaults.get("default_project", "") or "").strip() or None
            if args.show_defaults:
                if args.json_output:
                    _print_json({"defaults": cli_defaults})
                    return
                console.print("[bold]KDCube CLI Defaults[/bold]")
                print_cli_defaults(console, cli_defaults)
                return
            if args.show_current_running_runtime:
                if args.json_output:
                    _print_json({"running_deployment": _collect_running_deployment_info()})
                    return
                print_running_deployment_info(console)
                return
            _workdir_str = str(args.workdir or "").strip()
            if _workdir_str:
                _workdir = Path(os.path.expanduser(args.workdir)).resolve()
                _resolved = _resolve_cli_workdir(_workdir, tenant=_eff_tenant, project=_eff_project)
                if not _runtime_env_exists(_resolved) and not (_resolved / "config").exists():
                    raise SystemExit(
                        f"Runtime workdir not found or not initialized: {_resolved}\n"
                        "Run `kdcube init` to initialize it first."
                    )
                _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
                if args.json_output:
                    _print_json(_collect_runtime_info(repo_root=_repo, workdir=_resolved))
                    return
                print_runtime_info(console, repo_root=_repo, workdir=_resolved)
            elif _arg_provided("--tenant") or _arg_provided("--project"):
                _def_base_raw = str(cli_defaults.get("default_workdir", "") or "").strip()
                _base = Path(_def_base_raw).expanduser().resolve() if _def_base_raw else DEFAULT_WORKDIR
                _workdir = installer_mod.workspace_runtime_dir(_base, _eff_tenant, _eff_project).resolve()
                if not _runtime_env_exists(_workdir) and not (_workdir / "config").exists():
                    raise SystemExit(
                        f"Runtime workdir not found or not initialized: {_workdir}\n"
                        "Run `kdcube init` to initialize it first."
                    )
                _repo = _resolve_subcommand_repo(args.path, workdir=_workdir, path_provided=_arg_provided("--path"))
                if args.json_output:
                    _print_json(_collect_runtime_info(repo_root=_repo, workdir=_workdir))
                    return
                print_runtime_info(console, repo_root=_repo, workdir=_workdir)
            else:
                if args.json_output:
                    payload: dict[str, object] = {
                        "defaults": cli_defaults,
                        "running_deployment": _collect_running_deployment_info(),
                    }
                    _def_base_raw = str(cli_defaults.get("default_workdir", "") or "").strip()
                    _def_tenant = str(cli_defaults.get("default_tenant", "") or "").strip() or None
                    _def_project = str(cli_defaults.get("default_project", "") or "").strip() or None
                    if _def_base_raw or _def_tenant or _def_project:
                        _def_base = Path(_def_base_raw).expanduser().resolve() if _def_base_raw else DEFAULT_WORKDIR
                        try:
                            _def_resolved = _resolve_cli_workdir(_def_base, tenant=_def_tenant, project=_def_project)
                        except SystemExit:
                            payload["default_runtime"] = None
                        else:
                            if _runtime_env_exists(_def_resolved) or (_def_resolved / "config").exists():
                                _def_repo = _resolve_subcommand_repo(args.path, workdir=_def_resolved, path_provided=_arg_provided("--path"))
                                payload["default_runtime"] = _collect_runtime_info(repo_root=_def_repo, workdir=_def_resolved)
                    _print_json(payload)
                    return
                print_global_info(console, cli_defaults)
                _def_base_raw = str(cli_defaults.get("default_workdir", "") or "").strip()
                _def_tenant = str(cli_defaults.get("default_tenant", "") or "").strip() or None
                _def_project = str(cli_defaults.get("default_project", "") or "").strip() or None
                if _def_base_raw or _def_tenant or _def_project:
                    _def_base = Path(_def_base_raw).expanduser().resolve() if _def_base_raw else DEFAULT_WORKDIR
                    try:
                        _def_resolved = _resolve_cli_workdir(_def_base, tenant=_def_tenant, project=_def_project)
                    except SystemExit:
                        pass
                    else:
                        if _runtime_env_exists(_def_resolved) or (_def_resolved / "config").exists():
                            _def_repo = _resolve_subcommand_repo(args.path, workdir=_def_resolved, path_provided=_arg_provided("--path"))
                            console.print()
                            print_runtime_info(console, repo_root=_def_repo, workdir=_def_resolved)
            return
        if args.command == "stop":
            # `kdcube stop` always targets a single deployment. When no flags
            # are given and there is no usable default, fall back to the
            # currently-recorded deployment in ~/.kdcube/cli-lock.json — it
            # is by definition the one that's running, so "stop with no args"
            # has the obvious meaning "stop what's running."
            _stop_tenant_arg = (getattr(args, "tenant", "") or "").strip()
            _stop_project_arg = (getattr(args, "project", "") or "").strip()
            _stop_workdir_arg = args.workdir
            _have_explicit_target = bool(
                (_stop_workdir_arg and str(_stop_workdir_arg).strip())
                or (_stop_tenant_arg and _stop_project_arg)
                or str(cli_defaults.get("default_workdir", "") or "").strip()
                or (
                    str(cli_defaults.get("default_tenant", "") or "").strip()
                    and str(cli_defaults.get("default_project", "") or "").strip()
                )
            )
            if not _have_explicit_target:
                _lock = _read_cli_lock()
                _lock_workdir = str((_lock or {}).get("workdir", "") or "").strip()
                if _lock_workdir:
                    console.print(
                        f"[dim]No --workdir/--tenant/--project passed; "
                        f"stopping currently-recorded deployment:[/dim] {_lock_workdir}"
                    )
                    _stop_workdir_arg = _lock_workdir
            _workdir = _resolve_subcommand_workdir(
                _stop_workdir_arg, cli_defaults,
                tenant_arg=_stop_tenant_arg,
                project_arg=_stop_project_arg,
            )
            _repo = _resolve_subcommand_repo(args.path, workdir=_workdir, path_provided=_arg_provided("--path"))
            stop_compose_stack(
                console,
                repo_root=_repo,
                workdir=_resolve_cli_workdir(_workdir),
                remove_volumes=args.remove_volumes,
            )
            return
        if args.command == "reload":
            _workdir = _resolve_subcommand_workdir(
                args.workdir, cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _repo = _resolve_subcommand_repo(args.path, workdir=_workdir, path_provided=_arg_provided("--path"))
            _window = window_lock.hold("reload", _resolve_cli_workdir(_workdir))
            reload_bundle_from_descriptor(
                console,
                repo_root=_repo,
                workdir=_resolve_cli_workdir(_workdir),
                bundle_id=str(args.bundle_id).strip(),
                verbose=bool(args.verbose),
                json_output=bool(args.json_output),
                quiet=bool(args.quiet),
                commit=getattr(args, "activation_commit", None),
                expect=getattr(args, "activation_expect", None),
            )
            return
        if args.command == "bundle":
            _workdir = _resolve_subcommand_workdir(
                args.workdir, cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _resolved = _resolve_cli_workdir(_workdir)
            _bundle_arg = str(args.bundle_id or "").strip()
            _status_bundle_arg = str(args.status_bundle_id or "").strip()
            _purge_data = bool(args.purge_data)
            _force_retire = bool(args.force_retire)
            _has_bundle_patch_flags = any(
                [
                    args.local_path is not None,
                    args.git_repo is not None,
                    args.git_ref is not None,
                    args.git_subdir is not None,
                    args.name is not None,
                    args.module is not None,
                    args.singleton is not None,
                    bool(args.set_config or []),
                    bool(args.set_secret or []),
                    bool(args.del_config or []),
                    bool(args.del_secret or []),
                    bool(args.delete),
                ]
            )
            if _bundle_arg != "reload" and (
                getattr(args, "activation_commit", None) or getattr(args, "activation_expect", None)
            ):
                raise SystemExit("--commit and --expect are only supported with `kdcube bundle reload <bundle_id>`.")
            if _bundle_arg == "catalog":
                if _status_bundle_arg != "check":
                    raise SystemExit("Usage: kdcube bundle catalog check --workdir <workdir>")
                if _has_bundle_patch_flags:
                    raise SystemExit(
                        "`kdcube bundle catalog` cannot be combined with bundle mutation flags."
                    )
                if _purge_data or _force_retire or args.live_status:
                    raise SystemExit(
                        "--purge-data, --force-retire, and --live are not supported "
                        "with `kdcube bundle catalog`."
                    )
                if args.descriptors_location or args.dry_run or args.reload_changed:
                    raise SystemExit(
                        "--descriptors-location, --dry-run, and --reload are not supported with "
                        "`kdcube bundle catalog check`; the check is read-only."
                    )
                _repo = _resolve_subcommand_repo(
                    args.path,
                    workdir=_resolved,
                    path_provided=_arg_provided("--path"),
                )
                result = run_catalog_check_command(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    verbose=bool(args.verbose),
                    json_output=bool(args.json_output),
                )
                if not bool(result.get("in_sync")):
                    raise SystemExit(1)
                return
            if _bundle_arg == "delete":
                if not _status_bundle_arg:
                    raise SystemExit("Usage: kdcube bundle delete <bundle_id> --workdir <workdir>")
                if _has_bundle_patch_flags:
                    raise SystemExit("`kdcube bundle delete` cannot be combined with bundle mutation flags.")
                if args.json_output or args.live_status:
                    raise SystemExit("--json and --live are not supported with `kdcube bundle delete`.")
                if args.descriptors_location or args.dry_run or args.reload_changed:
                    raise SystemExit(
                        "--descriptors-location, --dry-run, and --reload are only supported with "
                        "`kdcube bundle config apply`."
                    )
                _repo = _resolve_subcommand_repo(
                    args.path,
                    workdir=_resolved,
                    path_provided=_arg_provided("--path"),
                )
                delete_bundle_by_id(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    bundle_id=_status_bundle_arg,
                    purge_data=_purge_data,
                    force_retire=_force_retire,
                    verbose=bool(args.verbose),
                    quiet=bool(args.quiet),
                )
                return
            if _bundle_arg == "reload":
                if not _status_bundle_arg:
                    raise SystemExit("Usage: kdcube bundle reload <bundle_id> --workdir <workdir>")
                if _has_bundle_patch_flags:
                    raise SystemExit("`kdcube bundle reload` cannot be combined with bundle mutation flags.")
                if _purge_data or _force_retire:
                    raise SystemExit(
                        "--purge-data and --force-retire are only supported with `kdcube bundle delete`."
                    )
                if args.live_status:
                    raise SystemExit("--live is only supported with `kdcube bundle status <bundle_id>`.")
                if args.descriptors_location or args.dry_run or args.reload_changed:
                    raise SystemExit(
                        "--descriptors-location, --dry-run, and --reload are only supported with "
                        "`kdcube bundle config apply`."
                    )
                _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
                _window = window_lock.hold("bundle-reload", _resolved)
                reload_bundle_from_descriptor(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    bundle_id=_status_bundle_arg,
                    verbose=bool(args.verbose),
                    json_output=bool(args.json_output),
                    quiet=bool(args.quiet),
                    commit=getattr(args, "activation_commit", None),
                    expect=getattr(args, "activation_expect", None),
                )
                return
            if _bundle_arg == "config":
                if _status_bundle_arg != "apply":
                    raise SystemExit(
                        "Usage: kdcube bundle config apply "
                        "--descriptors-location <dir> --workdir <workdir> [--dry-run] [--reload]"
                    )
                if _has_bundle_patch_flags:
                    raise SystemExit("`kdcube bundle config apply` cannot be combined with bundle mutation flags.")
                if _purge_data or _force_retire:
                    raise SystemExit(
                        "--purge-data and --force-retire are only supported with `kdcube bundle delete`."
                    )
                if args.live_status:
                    raise SystemExit("--live is only supported with `kdcube bundle status <bundle_id>`.")
                if not str(args.descriptors_location or "").strip():
                    raise SystemExit("--descriptors-location is required with `kdcube bundle config apply`.")
                _repo = None
                if args.reload_changed:
                    _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
                _result = apply_bundle_config_descriptors(
                    console,
                    workdir=_resolved,
                    descriptors_location=Path(str(args.descriptors_location)),
                    dry_run=bool(args.dry_run),
                    reload_changed=bool(args.reload_changed),
                    repo_root=_repo,
                    verbose=bool(args.verbose),
                    quiet=bool(args.quiet or args.json_output),
                )
                if args.json_output:
                    _print_json(_result)
                return
            if _bundle_arg == "status":
                _status_apps = [item.strip() for item in str(getattr(args, "status_apps", "") or "").split(",")
                                if item.strip()]
                if _status_apps and _status_bundle_arg:
                    raise SystemExit("Give either a <bundle_id> or --apps, not both.")
                if not _status_bundle_arg and not _status_apps:
                    raise SystemExit("Usage: kdcube bundle status <bundle_id> --workdir <workdir>")
                if any(
                    [
                        args.local_path is not None,
                        args.git_repo is not None,
                        args.git_ref is not None,
                        args.git_subdir is not None,
                        args.name is not None,
                        args.module is not None,
                        args.singleton is not None,
                        bool(args.set_config or []),
                        bool(args.set_secret or []),
                        bool(args.del_config or []),
                        bool(args.del_secret or []),
                        bool(args.delete),
                        bool(args.descriptors_location),
                        bool(args.dry_run),
                        bool(args.reload_changed),
                        _purge_data,
                        _force_retire,
                    ]
                ):
                    raise SystemExit("`kdcube bundle status` cannot be combined with mutation flags.")
                _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
                if _status_apps:
                    if not (args.live_status and args.json_output):
                        raise SystemExit("--apps needs --live and --json.")
                    _all = _collect_bundles_status(repo_root=_repo, workdir=_resolved, bundle_ids=_status_apps)
                    _print_json(_all)
                    if any(_bundle_status_exit_code(item) for item in _all["apps"].values()):
                        raise SystemExit(1)
                    return
                _status = _collect_bundle_status(
                    repo_root=_repo,
                    workdir=_resolved,
                    bundle_id=_status_bundle_arg,
                    include_live=True,
                    include_live_manifest=bool(args.live_status),
                )
                if args.json_output:
                    _print_json(_status)
                else:
                    print_bundle_status(console, _status)
                _status_exit_code = _bundle_status_exit_code(_status)
                if _status_exit_code:
                    raise SystemExit(_status_exit_code)
                return
            if _status_bundle_arg:
                raise SystemExit(
                    f"Unexpected extra argument {_status_bundle_arg!r}. "
                    "Use `kdcube bundle status <bundle_id>` for status checks."
                )
            if args.json_output:
                raise SystemExit(
                    "--json is only supported with `kdcube bundle status`, "
                    "`kdcube bundle reload`, `kdcube bundle config apply`, or "
                    "`kdcube bundle catalog check`."
                )
            if args.live_status:
                raise SystemExit("--live is only supported with `kdcube bundle status <bundle_id>`.")
            if args.descriptors_location or args.reload_changed:
                raise SystemExit(
                    "--descriptors-location and --reload are only supported with "
                    "`kdcube bundle config apply`."
                )
            if (_purge_data or _force_retire) and not args.delete:
                raise SystemExit(
                    "--purge-data and --force-retire require `kdcube bundle delete <bundle_id>` "
                    "or the compatibility --delete form."
                )
            if not _bundle_arg:
                raise SystemExit(
                    "Bundle ID is required. Use `kdcube bundle <bundle_id> --...` or "
                    "`kdcube bundle status <bundle_id>`."
                )
            _config_dir = _resolved / "config"
            _bundles_path = _config_dir / "bundles.yaml"
            _bundles_secrets_path = _config_dir / "bundles.secrets.yaml"

            if not _bundles_path.exists():
                raise SystemExit(
                    f"bundles.yaml not found at {_bundles_path}.\n"
                    "Initialize the workdir first."
                )

            _bundle_id = _bundle_arg
            _local_path: str | None = args.local_path
            _git_repo: str | None = args.git_repo
            _git_ref: str | None = args.git_ref
            _git_subdir: str | None = args.git_subdir
            _b_name: str | None = args.name
            _b_module: str | None = args.module
            _b_singleton: bool | None = args.singleton
            _set_config_ops: list[list[str]] = args.set_config or []
            _set_secret_ops: list[list[str]] = args.set_secret or []
            _del_config_ops: list[str] = args.del_config or []
            _del_secret_ops: list[str] = args.del_secret or []
            _delete: bool = args.delete

            _has_source_op = _local_path is not None or _git_repo is not None
            _has_identity_op = _b_name is not None or _b_module is not None or _b_singleton is not None
            _has_config_op = bool(_set_config_ops or _del_config_ops)
            _has_secret_op = bool(_set_secret_ops or _del_secret_ops)

            if _git_subdir is not None and _git_repo is None:
                raise SystemExit("--git-subdir can only be used together with --git-repo.")

            _property_only = (_has_config_op or _has_secret_op) and not (
                _has_source_op or _has_identity_op or _delete
            )
            if args.dry_run and not (_property_only and _has_config_op and not _has_secret_op):
                raise SystemExit("--dry-run previews standalone --set-config and --del-config edits only.")

            if _property_only:
                try:
                    _updated = bundle_config_edit.apply_property_edits(
                        _config_dir, _bundle_id, _set_config_ops, _del_config_ops,
                        _set_secret_ops, _del_secret_ops, dry_run=bool(args.dry_run),
                    )
                except secret_records.SecretRecordError as exc:
                    raise SystemExit(f"Cannot change the bundle secret record: {exc}") from None
                except (KeyError, TypeError, ValueError, yaml.YAMLError):
                    # YAML exceptions can include a source line containing a secret.
                    raise SystemExit(
                        "Cannot edit bundle properties in place. Check the bundle ID, "
                        "keys, and descriptor YAML layout. No edit was planned."
                    ) from None
                if not args.dry_run:
                    for _path in _updated:
                        console.print(f"[green]Updated:[/green] {_path}")
                    if _updated:
                        _print_bundle_apply_hint(console, _bundle_id, _resolved)
                return

            if _delete and any([_has_source_op, _has_identity_op, _has_config_op, _has_secret_op]):
                raise SystemExit("--delete cannot be combined with other flags.")

            if not any([_delete, _has_source_op, _has_identity_op, _has_config_op, _has_secret_op]):
                raise SystemExit(
                    "No operations specified. Use --local-path, --git-repo, --name, --module, "
                    "--singleton/--no-singleton, --set-config, --set-secret, --del-config, --del-secret, or --delete."
                )

            if _git_repo is not None and not _git_ref:
                raise SystemExit("--git-ref is required when --git-repo is specified.")

            if _delete:
                _repo = _resolve_subcommand_repo(
                    args.path,
                    workdir=_resolved,
                    path_provided=_arg_provided("--path"),
                )
                delete_bundle_by_id(
                    console,
                    repo_root=_repo,
                    workdir=_resolved,
                    bundle_id=_bundle_id,
                    purge_data=_purge_data,
                    force_retire=_force_retire,
                    verbose=bool(args.verbose),
                    quiet=bool(args.quiet),
                )
                return

            # --- bundles.yaml operations (source mode + identity + config) ---
            if _has_source_op or _has_identity_op or _has_config_op:
                _bundles_data = installer_mod.load_release_descriptor(_bundles_path)
                _b_block = _bundles_data.get("bundles") if isinstance(_bundles_data, dict) else None
                _b_items = _b_block.get("items", []) if isinstance(_b_block, dict) else []
                _b_item = next(
                    (it for it in _b_items if isinstance(it, dict) and str(it.get("id", "")) == _bundle_id),
                    None,
                )
                if _b_item is None:
                    if not _has_source_op:
                        raise SystemExit(
                            f"Bundle '{_bundle_id}' not found in {_bundles_path}. "
                            "Provide --local-path or --git-repo to create a new entry."
                        )
                    _b_item = {"id": _bundle_id}
                    if isinstance(_b_block, dict):
                        _b_block.setdefault("items", []).append(_b_item)
                    console.print(f"[dim]creating new bundle entry[/dim] {_bundle_id!r}")

                if _local_path is not None:
                    _runtime_path, _path_mode = _resolve_bundle_local_path_for_runtime(_local_path, _resolved)
                    _b_item["path"] = _runtime_path
                    for _stale in ("repo", "ref", "subdir"):
                        _b_item.pop(_stale, None)
                    if _path_mode == "translated":
                        console.print(
                            f"[dim]set source[/dim] local-path = {_runtime_path!r} "
                            f"[dim](translated from host path {_local_path!r})[/dim]"
                        )
                    else:
                        console.print(
                            f"[dim]set source[/dim] local-path = {_runtime_path!r} "
                            "[dim](already runtime-visible)[/dim]"
                        )

                if _git_repo is not None:
                    _b_item["repo"] = _git_repo
                    _b_item["ref"] = _git_ref
                    if _git_subdir is not None:
                        _b_item["subdir"] = _git_subdir
                    else:
                        _b_item.pop("subdir", None)
                    _b_item.pop("path", None)
                    console.print(f"[dim]set source[/dim] git-repo = {_git_repo!r} ref = {_git_ref!r}")
                    if _git_subdir:
                        console.print(f"[dim]set source[/dim] git-subdir = {_git_subdir!r}")

                if _b_name is not None:
                    _b_item["name"] = _b_name
                    console.print(f"[dim]set name[/dim] {_b_name!r}")

                if _b_module is not None:
                    _b_item["module"] = _b_module
                    console.print(f"[dim]set module[/dim] {_b_module!r}")
                elif "module" not in _b_item:
                    _b_item["module"] = "entrypoint"

                if _b_singleton is not None:
                    _b_item["singleton"] = _b_singleton
                    console.print(f"[dim]set singleton[/dim] {_b_singleton!r}")
                elif "singleton" not in _b_item:
                    _b_item["singleton"] = False

                if _has_config_op:
                    _cfg = _b_item.setdefault("config", {})
                    if not isinstance(_cfg, dict):
                        _cfg = {}
                        _b_item["config"] = _cfg
                    for _key, _raw in _set_config_ops:
                        _val = bundle_config_edit.parse_value(_raw, structured=True)
                        installer_mod._set_nested(_cfg, _key.split("."), _val)
                        console.print(f"[dim]set config[/dim] {_key} = {_val!r}")
                    for _key in _del_config_ops:
                        _parts = _key.split(".")
                        if not _nested_key_exists(_cfg, _parts):
                            raise SystemExit(f"Config key '{_key}' not found in bundle '{_bundle_id}'")
                        installer_mod._delete_nested(_cfg, _parts)
                        console.print(f"[dim]del config[/dim] {_key}")

                installer_mod.save_release_descriptor(_bundles_path, _bundles_data)
                console.print(f"[green]Updated:[/green] {_bundles_path}")

            if _set_secret_ops or _del_secret_ops:
                _bs_data = (
                    installer_mod.load_release_descriptor(_bundles_secrets_path)
                    if _bundles_secrets_path.exists()
                    else {"bundles": {"version": "1", "items": []}}
                )
                _bs_block = _bs_data.setdefault("bundles", {})
                if not isinstance(_bs_block, dict):
                    _bs_block = {}
                    _bs_data["bundles"] = _bs_block
                _bs_items = _bs_block.setdefault("items", [])
                if not isinstance(_bs_items, list):
                    _bs_items = []
                    _bs_block["items"] = _bs_items
                _bs_item = next(
                    (it for it in _bs_items if isinstance(it, dict) and str(it.get("id", "")) == _bundle_id),
                    None,
                )
                if _bs_item is None:
                    _bs_item = {"id": _bundle_id, "secrets": {}}
                    _bs_items.append(_bs_item)
                _sec = _bs_item.setdefault("secrets", {})
                if not isinstance(_sec, dict):
                    _sec = {}
                    _bs_item["secrets"] = _sec
                try:
                    for _key, _raw in _set_secret_ops:
                        _val = bundle_config_edit.parse_value(_raw, structured=False)
                        installer_mod._set_nested(_sec, _key.split("."), _val)
                        console.print(f"[dim]set secret[/dim] {_key}")
                    for _key in _del_secret_ops:
                        _parts = _key.split(".")
                        if not _nested_key_exists(_sec, _parts):
                            raise SystemExit(f"Secret key '{_key}' not found in bundle '{_bundle_id}'")
                        installer_mod._delete_nested(_sec, _parts)
                        console.print(f"[dim]del secret[/dim] {_key}")
                except secret_records.SecretRecordError as exc:
                    # Nothing is saved: the descriptor is written only after every operation applied.
                    raise SystemExit(
                        f"Secret key '{_key}' in bundle '{_bundle_id}' cannot be changed: {exc} "
                        "(a secret record is one text value; set it as a whole)."
                    ) from None
                installer_mod.save_release_descriptor(_bundles_secrets_path, _bs_data)
                console.print(f"[green]Updated:[/green] {_bundles_secrets_path}")

            _print_bundle_apply_hint(console, _bundle_id, _resolved)
            return
        if args.command == "config":
            _workdir = _resolve_subcommand_workdir(
                args.workdir,
                cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _resolved = _resolve_cli_workdir(_workdir)
            _config_dir = _canonical_descriptor_dir_from_initialized_workdir(_resolved)
            _action = str(args.config_action or "").strip()
            _op_console = Console(file=_NullWriter()) if bool(args.json_output) else console
            if _action == "export":
                if not str(args.out_dir or "").strip():
                    raise SystemExit("--out-dir is required with `kdcube config export`.")
                if str(args.descriptors_location or "").strip():
                    raise SystemExit("--descriptors-location is only supported with `kdcube config import`.")
                if (
                    args.dry_run
                    or args.reload_changed
                    or args.verbose
                    or args.yes
                    or args.credential_stdin
                    or args.no_wait
                    or args.skip_secret_values
                    or args.write_rule
                    or args.no_runtime_writers
                ):
                    raise SystemExit(
                        "--dry-run, --reload, --verbose, --yes, --credential-stdin, "
                        "--no-wait, --skip-secret-values, --write-rule, and --no-runtime-writers "
                        "are only supported with `kdcube config import`."
                    )
                _out_dir = Path(os.path.expanduser(args.out_dir)).resolve()
                if _aws_sm_flags_given(args):
                    _aws_sm_config_export(
                        args,
                        cli_defaults=cli_defaults,
                        workdir=_resolved,
                        out_dir=_out_dir,
                        out=_op_console,
                    )
                    return
                if _config_dir is None:
                    raise SystemExit(
                        f"Workdir is not initialized: {_resolved}\n"
                        "`kdcube config export/import` requires an initialized local runtime workdir "
                        "unless `config export` is explicitly using AWS SM flags."
                    )
                _t, _p = _parse_workdir_namespace(_resolved)
                _secrets_provider = _configured_secrets_provider(_config_dir)
                _provider_backed_export = _secrets_provider != "secrets-file"
                if not _provider_backed_export and (
                    args.no_open
                    or args.replace_descriptor_files
                    or float(args.wait_seconds) != 300.0
                ):
                    raise SystemExit(
                        "--no-open, --wait-seconds, and --replace-descriptor-files "
                        "apply only to provider-backed config export."
                    )
                if _provider_backed_export and not args.include_platform_descriptors:
                    raise SystemExit(
                        "A provider-backed config export requires "
                        "--include-platform-descriptors so one browser-confirmed whole export "
                        "can reconstruct both ordinary secret descriptor files."
                    )
                if args.include_user_data and not args.include_platform_descriptors:
                    raise SystemExit(
                        "--include-user-data applies to `kdcube config export "
                        "--include-platform-descriptors`."
                    )
                export_live_bundle_descriptors(
                    _op_console,
                    tenant=_t,
                    project=_p,
                    out_dir=_out_dir,
                    aws_region=None,
                    aws_profile=None,
                    aws_sm_prefix=None,
                    bundles_path=_config_dir / "bundles.yaml",
                    bundles_secrets_path=_config_dir / "bundles.secrets.yaml",
                    include_secrets=not _provider_backed_export,
                )
                _platform_files: list[dict[str, object]] = []
                if args.include_platform_descriptors:
                    _platform_files = _export_platform_descriptors(
                        _op_console,
                        config_dir=_config_dir,
                        out_dir=_out_dir,
                        quiet=bool(args.quiet or args.json_output),
                        include_secret_descriptor=not _provider_backed_export,
                        # secrets.yaml is written already filtered, before anything else can fail.
                        user_data_gate=None if _provider_backed_export else bool(args.include_user_data),
                    )
                if args.include_platform_descriptors and not _provider_backed_export:
                    # App secrets, per-user secrets and runtime records live only in the runtime
                    # secrets folder since the move to folders; the export carries it as secrets/.
                    _platform_files.extend(
                        _export_runtime_secrets(
                            _op_console,
                            config_dir=_config_dir,
                            out_dir=_out_dir,
                            include_user_data=bool(args.include_user_data),
                            quiet=bool(args.quiet or args.json_output),
                            legacy_yaml=next(
                                (item for item in _platform_files if item.get("name") == "secrets.yaml"), {}
                            ),
                            repo_root=_resolve_subcommand_repo(
                                args.path, workdir=_resolved, path_provided=_arg_provided("--path")
                            )
                            if args.include_user_data
                            else None,
                            workdir=_resolved,
                        )
                    )
                _provider_export: dict[str, object] | None = None
                if _provider_backed_export:
                    _management_target = local_management_target(_resolved)
                    # The same output as a secrets-file export, from one browser-approved
                    # bootstrap exchange; the server filters before it reads any value. The destination
                    # is checked before anything is disclosed (codex-infra on #381).
                    _validate_bootstrap_destination(
                        _out_dir,
                        replace=bool(args.replace_descriptor_files),
                        include_user_data=bool(args.include_user_data),
                    )
                    _export_result = asyncio.run(
                        export_bootstrap_values(
                            target=_management_target,
                            user_data=bool(args.include_user_data),
                            timeout_seconds=float(args.wait_seconds),
                            no_open=bool(args.no_open),
                        )
                    )
                    _written = _write_bootstrap_export(
                        _op_console,
                        out_dir=_out_dir,
                        result=_export_result,
                        include_user_data=bool(args.include_user_data),
                        source=f"provider:{_secrets_provider}",
                        quiet=bool(args.quiet or args.json_output),
                    )
                    _provider_export = {
                        "provider": _secrets_provider,
                        "selection": "bootstrap",
                        "request_digest": _export_result.request_digest,
                        "approval": {
                            "assurance": _export_result.assurance,
                            "method": _export_result.approval_method,
                            "verified_at": _export_result.approval_verified_at,
                        },
                    }
                    _platform_files.extend(_written)
                if args.json_output:
                    _print_json(
                        {
                            "status": "ok",
                            "action": "export",
                            "workdir": str(_resolved),
                            "out_dir": str(_out_dir),
                            "include_platform_descriptors": bool(args.include_platform_descriptors),
                            "secrets_provider": _secrets_provider,
                            "provider_secret_export": _provider_export,
                            "files": [
                                {"name": "bundles.yaml", "target": str(_out_dir / "bundles.yaml")},
                                *(
                                    []
                                    if _provider_backed_export
                                    else [
                                        {
                                            "name": "bundles.secrets.yaml",
                                            "target": str(_out_dir / "bundles.secrets.yaml"),
                                        }
                                    ]
                                ),
                                *_platform_files,
                            ],
                        }
                    )
                return
            if _action == "import":
                if _aws_sm_flags_given(args):
                    _aws_sm_config_import(args, cli_defaults=cli_defaults, workdir=_resolved, out=_op_console)
                    return
                if args.write_rule or args.no_runtime_writers:
                    raise SystemExit(
                        "--write-rule and --no-runtime-writers apply only to `kdcube config import` "
                        "into AWS Secrets Manager (--aws-sm-prefix, --aws-region or --aws-profile)."
                    )
                if _config_dir is None:
                    raise SystemExit(
                        f"Workdir is not initialized: {_resolved}\n"
                        "`kdcube config import` only operates on a runtime created by `kdcube init`."
                    )
                if not str(args.descriptors_location or "").strip():
                    raise SystemExit("--descriptors-location is required with `kdcube config import`.")
                if str(args.out_dir or "").strip():
                    raise SystemExit("--out-dir is only supported with `kdcube config export`.")
                if args.replace_descriptor_files:
                    raise SystemExit(
                        "--replace-descriptor-files is only supported with `kdcube config export`."
                    )
                if float(args.wait_seconds) != 300.0:
                    raise SystemExit(
                        "--wait-seconds is only supported with `kdcube config export`."
                    )
                _source_dir = Path(
                    os.path.expanduser(args.descriptors_location)
                ).resolve()
                _repo = _resolve_subcommand_repo(
                    args.path,
                    workdir=_resolved,
                    path_provided=_arg_provided("--path"),
                )
                _secrets_provider = _configured_secrets_provider(_config_dir)
                _provider_backed_import = _secrets_provider != "secrets-file"
                _skip_secret_values = bool(args.skip_secret_values)
                _secret_import = None
                _secret_apply = None
                # --include-user-data imports the exported user props into the running runtime.
                _props_rows, _props_left_out = (
                    _load_exported_user_props(_source_dir) if args.include_user_data else ([], 0)
                )
                _bearer_cache: list[str] = []

                def _import_bearer() -> str:
                    if not _bearer_cache:
                        _bearer_cache.append(delegated_credential_from_input(args))
                    return _bearer_cache[0]

                if _provider_backed_import and not _skip_secret_values:
                    _secret_import = load_secret_descriptors(
                        _source_dir,
                        include_platform=bool(args.include_platform_descriptors),
                        allow_empty=True,
                    )
                    if not args.dry_run and _secret_import.total_count:
                        apply_config_descriptors(
                            Console(file=_NullWriter()),
                            workdir=_resolved,
                            descriptors_location=_source_dir,
                            include_platform_descriptors=bool(
                                args.include_platform_descriptors
                            ),
                            dry_run=True,
                            reload_changed=False,
                            repo_root=_repo,
                            verbose=False,
                            quiet=True,
                            stage_secret_descriptors=False,
                        )
                        if not args.yes:
                            raise SystemExit(
                                "Provider-backed config import requires --yes after reviewing --dry-run."
                            )
                        _management_target = local_management_target(_resolved)
                        _secret_apply = asyncio.run(
                            apply_secret_descriptor_import(
                                target=_management_target,
                                imported=_secret_import,
                                bearer=_import_bearer(),
                                no_open=bool(args.no_open),
                                no_wait=bool(args.no_wait),
                            )
                        )
                        if not _secret_apply.ok:
                            _denial_view = secret_import_result_view(
                                _management_target,
                                _secret_import,
                                _secret_apply,
                            )
                            if args.json_output:
                                _print_json(_denial_view)
                            else:
                                console.print_json(data=_denial_view)
                            raise SystemExit(3)
                elif (args.yes or args.credential_stdin or args.no_open or args.no_wait) and not _props_rows:
                    raise SystemExit(
                        "--yes, --credential-stdin, --no-open, and --no-wait apply only "
                        "when importing secret values into a provider-backed runtime, "
                        "or user props with --include-user-data."
                    )
                if _props_rows and not args.dry_run and not args.yes:
                    raise SystemExit(
                        "Importing user props requires --yes after reviewing --dry-run."
                    )
                _result = apply_config_descriptors(
                    _op_console,
                    workdir=_resolved,
                    descriptors_location=_source_dir,
                    include_platform_descriptors=bool(args.include_platform_descriptors),
                    dry_run=bool(args.dry_run),
                    reload_changed=bool(args.reload_changed),
                    repo_root=_repo,
                    verbose=bool(args.verbose),
                    quiet=bool(args.quiet or args.json_output),
                    stage_secret_descriptors=(
                        not _provider_backed_import and not _skip_secret_values
                    ),
                )
                _result["secrets_provider"] = _secrets_provider
                _result["secret_values"] = (
                    "preserved" if _skip_secret_values else "imported"
                )
                if _secret_import is not None:
                    _result["provider_secret_import"] = {
                        **_secret_import_summary(_secret_import),
                        "dry_run": bool(args.dry_run),
                        "applied": (
                            0 if _secret_apply is None else _secret_apply.applied
                        ),
                    }
                    if not bool(args.quiet or args.json_output):
                        verb = "would upsert" if args.dry_run else "upserted"
                        console.print(
                            f"[green]Selected-provider secrets {verb}:[/green] "
                            f"{_result['provider_secret_import']['total_secret_count']}"
                        )
                if args.include_user_data:
                    _props_view: dict[str, object] = {
                        "rows": len(_props_rows),
                        "connection_hub_props_left_out": _props_left_out,
                        "dry_run": bool(args.dry_run),
                    }
                    if _props_rows and not args.dry_run:
                        # After the descriptors: the runtime inserts, never overwrites, and reports counts.
                        _props_result = asyncio.run(
                            apply_user_props_import(
                                target=local_management_target(_resolved),
                                rows=_props_rows,
                                bearer=_import_bearer(),
                                no_open=bool(args.no_open),
                                no_wait=bool(args.no_wait),
                            )
                        )
                        _props_view.update(_props_result.view())
                        if not _props_result.ok:
                            _props_view["denial"] = management_view(
                                _props_result.failed_request, _props_result.denial
                            )
                            _result["user_props_import"] = _props_view
                            if args.json_output:
                                _print_json(_result)
                            else:
                                console.print_json(data=_props_view)
                            raise SystemExit(3)
                    _result["user_props_import"] = _props_view
                    if not bool(args.quiet or args.json_output):
                        if args.dry_run or not _props_rows:
                            console.print(f"[green]User props that would be imported:[/green] {len(_props_rows)}")
                        else:
                            console.print(
                                "[green]User props imported:[/green] "
                                f"{_props_view['inserted']} inserted, {_props_view['equal']} already equal, "
                                f"{_props_view['different']} already different (left unchanged)"
                            )
                        if _props_left_out:
                            console.print(
                                f"[dim]  Connection Hub props never imported: {_props_left_out}[/dim]"
                            )
                if args.json_output:
                    _print_json(_result)
                return
            if _action == "apply":
                if _config_dir is None:
                    raise SystemExit(
                        f"Workdir is not initialized: {_resolved}\n"
                        "`kdcube config apply` reconfigures a runtime created by `kdcube init`."
                    )
                if str(args.descriptors_location or "").strip() or str(args.out_dir or "").strip():
                    raise SystemExit("--descriptors-location/--out-dir are not used with `kdcube config apply`.")
                if (
                    args.yes
                    or args.credential_stdin
                    or args.no_open
                    or args.no_wait
                    or args.replace_descriptor_files
                    or args.skip_secret_values
                    or args.include_user_data
                    or float(args.wait_seconds) != 300.0
                ):
                    raise SystemExit(
                        "Secret export/import flags are not used with `kdcube config apply`."
                    )
                _assembly_path = _config_dir / "assembly.yaml"
                _assembly = installer_mod.load_release_descriptor_soft(_assembly_path)
                try:
                    host_runtime_compose_environment(_assembly, host_config_dir=_config_dir.resolve())
                except HostVaultConfigurationError as exc:
                    raise SystemExit(f"Config apply secrets preflight failed: {exc}") from exc
                materialize_service_url(_assembly)
                _apply_auth_flags(_op_console, _assembly, args)
                _effective_type = str(_get_nested(_assembly, "auth", "type") or "").strip().lower()
                _supported_types = {"bundle", "cognito", "simple", "delegated"}
                if _effective_type not in _supported_types:
                    raise SystemExit(
                        "`kdcube config apply` requires a supported --auth-type "
                        "(bundle, cognito, simple, or delegated)."
                    )
                _bundles = installer_mod.load_release_descriptor_soft(_config_dir / "bundles.yaml")
                if _effective_type == "bundle":
                    _client_id = _bundle_login_client_id(_assembly, _bundles)
                    if not args.interactive and not _has_value(_client_id):
                        raise SystemExit(
                            "`kdcube config apply --auth-type bundle` requires a Google client id "
                            "(--client-id, or an existing server-side login runtime)."
                        )
                _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
                if args.dry_run:
                    _config_apply_dry_run(
                        _op_console,
                        repo=_repo,
                        workdir=_resolved,
                        config_dir=_config_dir,
                        assembly_with_flags=_assembly,
                        json_output=bool(args.json_output),
                    )
                    return
                installer_mod.save_release_descriptor(_assembly_path, _assembly)
                _config_apply_env_from_config_dir(_config_dir, _assembly)
                if not args.interactive:
                    os.environ["KDCUBE_CLI_NONINTERACTIVE"] = "1"
                # Re-render env/bundles/frontend/nginx from the updated descriptors without Docker actions.
                run_installer(
                    _op_console, _repo, _resolved, "skip", None, None, True,
                    runtime_workdir=_resolved,
                )
                _t, _p = _parse_workdir_namespace(_resolved)
                if args.restart:
                    try:
                        stop_compose_stack(_op_console, repo_root=_repo, workdir=_resolved)
                    except SystemExit as _stop_exit:
                        if "Deployment is not running" not in str(_stop_exit):
                            raise
                    _check_before_start(_op_console, tenant=_t, project=_p, workdir=_resolved)
                    start_compose_stack(_op_console, repo_root=_repo, workdir=_resolved, build=False)
                else:
                    _op_console.print(
                        "[dim]config apply: descriptors updated. Run "
                        f"`kdcube refresh --workdir {_resolved}` (or pass --restart) to apply to the running stack.[/dim]"
                    )
                if args.json_output:
                    _print_json(
                        {
                            "status": "ok",
                            "action": "apply",
                            "workdir": str(_resolved),
                            "auth_type": _effective_type,
                            "restarted": bool(args.restart),
                        }
                    )
                return
            raise SystemExit("Usage: kdcube config <export|import|apply> ...")
        if args.command == "export":
            _workdir = _resolve_subcommand_workdir(
                args.workdir, cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _repo = _resolve_subcommand_repo(args.path, workdir=_workdir, path_provided=_arg_provided("--path"))
            _resolved = _resolve_cli_workdir(_workdir)
            _out_dir = Path(os.path.expanduser(args.out_dir or os.getcwd())).resolve()
            _bundles_path: Path | None = None
            _bundles_secrets_path: Path | None = None
            try:
                _ctx = _build_paths_for_repo(_repo, _resolved)
                _env_main = _ctx.config_dir / ".env"
                _env_proc = _ctx.config_dir / ".env.proc"
                if _env_main.exists() and _env_proc.exists():
                    _sources = _resolve_live_bundle_export_sources(
                        installer_mod.load_env_file(_env_main),
                        installer_mod.load_env_file(_env_proc),
                    )
                    if _sources is not None:
                        _bundles_path, _bundles_secrets_path = _sources
            except SystemExit:
                raise
            except Exception:
                pass
            export_live_bundle_descriptors(
                console,
                tenant=str(args.tenant or cli_defaults.get("default_tenant", "") or "").strip(),
                project=str(args.project or cli_defaults.get("default_project", "") or "").strip(),
                out_dir=_out_dir,
                aws_region=str(args.aws_region or "").strip() or None,
                aws_profile=str(args.aws_profile or "").strip() or None,
                aws_sm_prefix=str(args.aws_sm_prefix or "").strip() or None,
                bundles_path=_bundles_path,
                bundles_secrets_path=_bundles_secrets_path,
            )
            return
        if args.command == "start":
            _workdir = _resolve_subcommand_workdir(
                args.workdir, cli_defaults,
                tenant_arg=getattr(args, "tenant", "") or "",
                project_arg=getattr(args, "project", "") or "",
            )
            _resolved = _resolve_cli_workdir(_workdir)
            _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_arg_provided("--path"))
            _t, _p = _parse_workdir_namespace(_resolved)
            _check_before_start(console, tenant=_t, project=_p, workdir=_resolved)
            _window = window_lock.hold("start", _resolved)
            start_compose_stack(console, repo_root=_repo, workdir=_resolved, build=args.build,
                                docker_maintenance=not getattr(args, "no_docker_maintenance", False))
            return
        if args.command == "refresh":
            # `kdcube refresh` is the re-init / pick-up-platform-changes
            # command. It operates only on an already-initialized runtime
            # workdir and NEVER touches staged descriptors.
            #
            # Primary invocation (uses platform default base):
            #   kdcube refresh --tenant T --project P --build
            #
            # When no flags and no defaults are present, refresh falls back
            # to the currently-recorded deployment in ~/.kdcube/cli-lock.json
            # so `kdcube refresh --build` after editing platform code "just
            # works" against the running runtime.
            #
            # Behaviour:
            #   1. Resolve the target workdir (--tenant/--project compose
            #      under DEFAULT_WORKDIR; or --workdir / --workdir-base for
            #      explicit non-default forms; or cli-lock fallback).
            #   2. Refuse if the workdir is not initialized
            #      (no install-meta.json or missing canonical descriptors).
            #   3. If --build, rebuild platform Docker images from the staged
            #      repo (or from --path) while the running stack keeps
            #      serving; a failed build leaves it untouched.
            #   4. Stop the stack if it is running (the swap begins here).
            #   5. Unless --no-restart, start the stack again.
            _refresh_workdir_arg = args.workdir or ""
            _refresh_tenant_arg = (args.tenant or "").strip()
            _refresh_project_arg = (args.project or "").strip()
            _refresh_workdir_base_arg = (getattr(args, "workdir_base", "") or "").strip()
            _have_explicit_target = bool(
                str(_refresh_workdir_arg).strip()
                or _refresh_workdir_base_arg
                or (_refresh_tenant_arg and _refresh_project_arg)
                or str(cli_defaults.get("default_workdir", "") or "").strip()
                or (
                    str(cli_defaults.get("default_tenant", "") or "").strip()
                    and str(cli_defaults.get("default_project", "") or "").strip()
                )
            )
            if not _have_explicit_target:
                _lock = _read_cli_lock()
                _lock_workdir = str((_lock or {}).get("workdir", "") or "").strip()
                if _lock_workdir:
                    console.print(
                        f"[dim]No --workdir/--tenant/--project passed; "
                        f"refreshing currently-recorded deployment:[/dim] {_lock_workdir}"
                    )
                    _refresh_workdir_arg = _lock_workdir
            _resolved, _refresh_tenant, _refresh_project = (
                _resolve_namespaced_runtime_target(
                    workdir_arg=_refresh_workdir_arg,
                    workdir_base_arg=_refresh_workdir_base_arg,
                    tenant_arg=_refresh_tenant_arg,
                    project_arg=_refresh_project_arg,
                    cli_defaults=cli_defaults,
                    prefer_existing=True,
                )
            )
            _refresh_reuse_config = _canonical_descriptor_dir_from_initialized_workdir(_resolved)
            if _refresh_reuse_config is None:
                raise SystemExit(
                    f"Workdir is not initialized: {_resolved}\n"
                    "`kdcube refresh` only operates on a runtime that was previously created "
                    "by `kdcube init`. Either:\n"
                    "  - run `kdcube init --tenant T --project P` to set this workdir up, or\n"
                    "  - target a different existing initialized runtime."
                )
            _refresh_path_provided = _arg_provided("--path")
            _refresh_release = str(getattr(args, "release", "") or "").strip()
            _refresh_version_selector = bool(args.latest or args.upstream or _refresh_release)
            if sum([bool(args.latest), bool(args.upstream), bool(_refresh_release)]) > 1:
                raise SystemExit("Choose only one of --latest, --upstream, or --release.")
            try:
                _refresh_local_python_packages = parse_local_python_package_sources(
                    getattr(args, "maintainer_local_python_package", None)
                )
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            if _refresh_local_python_packages and not args.build:
                raise SystemExit(
                    "--maintainer-local-python-package requires --build because "
                    "the override is installed while constructing platform images."
                )

            _window = window_lock.hold("refresh-build" if args.build else "refresh", _resolved)
            _repo = _resolve_subcommand_repo(args.path, workdir=_resolved, path_provided=_refresh_path_provided)
            _refresh_selected_source = _repo.resolve() if _refresh_path_provided else None
            if _refresh_version_selector:
                if not _is_git_repo(_repo):
                    if _refresh_path_provided:
                        raise SystemExit(
                            f"Cannot use --latest/--upstream/--release with a non-git platform source tree: {_repo}"
                        )
                    _default_staged_repo = _default_repo_path_for_workdir(_resolved).resolve()
                    if _repo.resolve() != _default_staged_repo:
                        raise SystemExit(
                            f"Cannot use --latest/--upstream/--release with a non-git platform source tree: {_repo}\n"
                            "Pass --path <git-repo> or recreate the runtime from descriptors."
                        )
                    _repo = _rehydrate_staged_platform_git_repo_for_release(
                        console,
                        repo_path=_default_staged_repo,
                        config_dir=_refresh_reuse_config,
                    )
                if args.upstream:
                    _checkout_repo_upstream(console, _repo)
                elif args.latest:
                    _latest_ref = _read_remote_ref(_repo) or _read_local_ref(_repo)
                    if not _latest_ref:
                        raise SystemExit(
                            "Could not resolve the latest platform release. "
                            "Check platform.repo or pass --release <ref>."
                        )
                    _checkout_repo_ref(console, _repo, _latest_ref)
                else:
                    _checkout_repo_ref(console, _repo, _refresh_release)
                if _repo.resolve() != _default_repo_path_for_workdir(_resolved).resolve():
                    _repo = _copy_dirty_local_source(
                        console,
                        source_repo=_repo,
                        workdir=_resolved,
                    )
            elif _refresh_path_provided:
                _repo = _copy_dirty_local_source(
                    console,
                    source_repo=_repo,
                    workdir=_resolved,
                )
            _refresh_compose = _build_paths_for_repo(_repo, _resolved)
            try:
                require_compose_source(
                    _repo,
                    [*compose_command(_refresh_compose.config_dir / ".env")],
                    cwd=_refresh_compose.docker_dir,
                    environment=os.environ,
                    runtime_workdir=_resolved,
                )
            except ComposeSourceError as exc:
                raise SystemExit(str(exc)) from exc
            try:
                installer_mod.prepare_runtime_secrets(_refresh_reuse_config)
            except HostVaultConfigurationError as exc:
                raise SystemExit(f"Refresh secrets preflight failed: {exc}") from exc
            _refresh_runtime_proxy_config(console, repo_root=_repo, workdir=_resolved)
            _generated_refresh_secrets = installer_mod.ensure_generated_runtime_secrets(
                _refresh_reuse_config
            )
            if _generated_refresh_secrets:
                console.print(
                    "[dim]Refresh: generated missing platform runtime secrets in staged descriptors.[/dim]"
                )
            _t, _p = _parse_workdir_namespace(_resolved)

            def _refresh_stop() -> None:
                # Stop if running (no-op if already stopped). Called after the
                # build, so the running stack serves while the images build.
                try:
                    stop_compose_stack(console, repo_root=_repo, workdir=_resolved)
                except SystemExit as _stop_exit:
                    _stop_msg = str(_stop_exit)
                    if "Deployment is not running" in _stop_msg:
                        _clear_cli_lock(_resolved)
                        console.print(
                            f"[dim]Refresh: deployment was already stopped; continuing. Workdir: {_resolved}[/dim]"
                        )
                    else:
                        # stop_compose_stack already prints; re-raise so the user sees it.
                        raise
                except Exception as _stop_exc:
                    console.print(
                        f"[yellow]Refresh: stop_compose_stack reported {_stop_exc}; "
                        "continuing anyway.[/yellow]"
                    )

            def _record_refresh_source() -> None:
                if _refresh_selected_source is not None:
                    _record_install_meta_repo_root(console, _resolved, _refresh_selected_source)

            def _refresh_build() -> None:
                try:
                    if _refresh_local_python_packages:
                        stage_local_python_package_sources(
                            _repo,
                            _refresh_local_python_packages,
                        )
                        for _local_package in _refresh_local_python_packages:
                            console.print(
                                "[dim]Maintainer local Python package:[/dim] "
                                f"{_local_package.distribution} <- {_local_package.source}"
                            )
                    try:
                        build_compose_images(
                            console, repo_root=_repo, workdir=_resolved, stack_not_started_note=False,
                        )
                    except ImageReceiptError:
                        # The images were built; only their receipt failed, and the stack
                        # still starts on them (_build_and_restart).
                        _record_refresh_source()
                        raise
                    # Record on the build, not after the start: a start that fails
                    # still leaves these images to run on the next `kdcube start`.
                    _record_refresh_source()
                finally:
                    if _refresh_local_python_packages:
                        clear_local_python_package_sources(_repo)

            def _refresh_start() -> None:
                _check_before_start(console, tenant=_t, project=_p, workdir=_resolved)
                start_compose_stack(console, repo_root=_repo, workdir=_resolved, build=False)

            _build_and_restart(
                console,
                build=_refresh_build if args.build else None,
                stop=_refresh_stop,
                reclaim=lambda: _reclaim_replaced_images(console),
                start=None if args.no_restart else _refresh_start,
                workdir=_resolved,
            )
            return
        if args.command == "init":
            _init_path_provided = bool(_arg_provided("--path"))
            _init_repo = Path(os.path.expanduser(args.path)).resolve()
            _init_descriptors_location: Path | None = None
            _init_prepared_source: tuple[str, str] | None = None
            _init_uses_default_descriptors = not bool(str(args.descriptors_location or "").strip())
            _init_version_selector = bool(args.upstream or args.latest or str(args.release or "").strip())
            if sum([bool(args.latest), bool(args.upstream), bool(str(args.release or "").strip())]) > 1:
                raise SystemExit("Choose only one of --latest, --upstream, or --release.")
            _init_local_source_copy = _init_path_provided and not _init_version_selector

            # === Resolve target workdir under the strict contract. ===
            #
            # `kdcube init` is *first-time setup only*. It always lands on a
            # fully-qualified namespaced runtime path
            # `<base>/<tenant>__<project>`. See _resolve_namespaced_runtime_target
            # for the four supported input shapes. The most common shape is
            #
            #   kdcube init --tenant T --project P
            #
            # which composes the path under the platform default base
            # (~/.kdcube/kdcube-runtime). `--workdir <full>` and
            # `--workdir-base <base> --tenant T --project P` are advanced
            # forms for non-default placement.
            #
            # If the resolved target already has `install-meta.json` (i.e. a
            # previous successful init), `init` refuses with a clear error
            # pointing the user at `kdcube refresh`. This prevents the
            # silent-clobber bug where `init` would reseed descriptors on top
            # of a working runtime.
            _init_tenant, _init_project = _collect_init_target_inputs(
                console,
                interactive=bool(args.interactive),
                workdir_arg=args.workdir or "",
                workdir_base_arg=getattr(args, "workdir_base", "") or "",
                tenant_arg=args.tenant or "",
                project_arg=args.project or "",
                cli_defaults=cli_defaults,
            )
            args.tenant = _init_tenant
            args.project = _init_project
            _init_resolved, _init_preset_tenant, _init_preset_project = (
                _resolve_namespaced_runtime_target(
                    workdir_arg=args.workdir or "",
                    workdir_base_arg=getattr(args, "workdir_base", "") or "",
                    tenant_arg=_init_tenant,
                    project_arg=_init_project,
                    cli_defaults=cli_defaults,
                )
            )
            console.print(
                f"[dim]Target runtime workdir:[/dim] {_init_resolved}"
            )

            # Refusal guard: if the resolved workdir is already an initialized
            # runtime (has install-meta.json), `kdcube init` will NOT reseed
            # descriptors over it. This is the load-bearing fix for N9.
            _existing_meta = _read_install_meta_raw(_init_resolved) if _init_resolved.exists() else None
            if _existing_meta is not None:
                raise SystemExit(
                    f"An initialized runtime already exists at:\n"
                    f"  {_init_resolved}\n"
                    "`kdcube init` is for first-time setup only and refuses to overwrite "
                    "staged descriptors.\n\n"
                    "If you want to rebuild platform images / restart on this workdir, run:\n"
                    f"  kdcube refresh --workdir {_init_resolved}{' --build' if args.build else ''}\n\n"
                    "If you really want to recreate from scratch, remove the workdir first:\n"
                    f"  rm -rf {_init_resolved}\n"
                    "and then re-run kdcube init."
                )

            # Initial workdir is created from here on.
            _init_workdir = _init_resolved
            if str(args.descriptors_location or "").strip():
                _init_descriptors_location = Path(
                    os.path.expanduser(args.descriptors_location)
                ).resolve()
                os.environ.pop("KDCUBE_DEFAULT_DESCRIPTOR_BOOTSTRAP", None)
            else:
                # Fresh init without descriptors: bootstrap the platform repo
                # under <workdir>/repo and use its deployment/ directory as the
                # descriptor source.
                _init_resolved.mkdir(parents=True, exist_ok=True)
                _repo_target = _init_repo if _init_path_provided else _init_resolved / DEFAULT_REPO_DIRNAME
                _init_repo, _init_descriptors_location = _bootstrap_repo_for_defaults(
                    console,
                    repo=args.repo,
                    repo_path=_repo_target,
                    path_provided=_init_path_provided,
                )
                console.print(
                    f"[dim]No --descriptors-location provided. "
                    f"Using repo defaults from:[/dim] {_init_descriptors_location}"
                )
                if not _init_version_selector:
                    # No explicit version selector: default to latest release.
                    args.latest = True
                if not _init_local_source_copy and not _init_path_provided:
                    # The default descriptors belong to the selected source.
                    # Check out the CLI-managed repo before config/ is staged so
                    # config/ and repo/ cannot come from different revisions.
                    # Never detach a caller-owned explicit --path checkout here.
                    _init_prepared_source = _prepare_default_init_source(
                        console,
                        _init_repo,
                        latest=bool(args.latest),
                        upstream=bool(args.upstream),
                        release=str(args.release or ""),
                        build=bool(args.build),
                    )
                os.environ["KDCUBE_DEFAULT_DESCRIPTOR_BOOTSTRAP"] = "1"

            if _init_resolved is None:
                if _init_preset_tenant and _init_preset_project:
                    _init_resolved = installer_mod.workspace_runtime_dir(
                        _init_workdir, _init_preset_tenant, _init_preset_project
                    ).resolve()
                else:
                    _init_resolved = _resolve_cli_workdir(
                        _init_workdir, descriptors_location=_init_descriptors_location
                    )

            if str(args.descriptors_location or "").strip():
                _init_repo = _resolve_cli_repo_path(
                    _init_repo,
                    workdir=_init_resolved,
                    path_provided=_init_path_provided,
                    descriptors_location=_init_descriptors_location,
                )
            if _init_local_source_copy:
                _init_repo = _copy_dirty_local_source(
                    console,
                    source_repo=_init_repo,
                    workdir=_init_resolved,
                )
                _init_path_provided = True

            _descriptor_bootstrap = _stage_descriptor_set(
                repo_root=_init_repo,
                workdir=_init_resolved,
                descriptors_location=_init_descriptors_location,
            )
            _added_cors_origins = _apply_cors_origins(
                _descriptor_bootstrap["assembly"],
                list(args.cors_origin or []),
            )
            if _added_cors_origins:
                installer_mod.save_release_descriptor(
                    _descriptor_bootstrap["assembly_path"],
                    _descriptor_bootstrap["assembly"],
                )
                console.print(
                    "[dim]Added CORS origins to config/assembly.yaml:[/dim] "
                    + ", ".join(_added_cors_origins)
                )
            if _init_uses_default_descriptors:
                args.auth_type = _collect_default_init_auth_type(
                    console,
                    interactive=bool(args.interactive),
                    explicit_auth_type=str(getattr(args, "auth_type", "") or ""),
                    descriptor_auth_type=str(
                        _get_nested(_descriptor_bootstrap["assembly"], "auth", "type") or ""
                    ),
                )
            if _apply_auth_flags(console, _descriptor_bootstrap["assembly"], args):
                installer_mod.save_release_descriptor(
                    _descriptor_bootstrap["assembly_path"],
                    _descriptor_bootstrap["assembly"],
                )
                console.print("[dim]Applied authentication settings to config/assembly.yaml.[/dim]")
            if getattr(args, "enable_telegram", False):
                os.environ["KDCUBE_ENABLE_TELEGRAM"] = "1"
            _external_https_url = str(getattr(args, "external_https_url", "") or "").strip()
            if _external_https_url:
                os.environ["KDCUBE_TELEGRAM_EXTERNAL_HTTPS_URL"] = _external_https_url
            if getattr(args, "enable_telegram", False) and not _external_https_url:
                raise SystemExit("--enable-telegram requires --external-https-url.")
            _init_runtime_secrets = _parse_init_secret_pairs(args.set_secret)
            if args.prompt_secrets and not args.interactive:
                _init_runtime_secrets = _prompt_init_standard_secrets(console, _init_runtime_secrets)
            if _init_runtime_secrets:
                installer_mod.apply_runtime_secrets_to_file_descriptors(
                    config_dir=_init_resolved / "config",
                    runtime_secrets=_init_runtime_secrets,
                )
                console.print("[dim]Staged init secrets into config/secrets.yaml.[/dim]")

            if _init_preset_tenant and _init_preset_project:
                os.environ["KDCUBE_PRESET_TENANT"] = _init_preset_tenant
                os.environ["KDCUBE_PRESET_PROJECT"] = _init_preset_project

            # From this point on, the canonical descriptor set for this init run is
            # the staged workdir/config copy. CLI overrides such as --set-secret are
            # applied there; pointing the installer back at the original descriptor
            # directory would restage the pristine files and erase those overrides.
            os.environ["KDCUBE_DESCRIPTORS_LOCATION"] = str((_init_resolved / "config").resolve())
            os.environ["KDCUBE_ASSEMBLY_DESCRIPTOR_PATH"] = str(_descriptor_bootstrap["assembly_path"])
            os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = (
                "0" if _init_uses_default_descriptors else "1"
            )
            # Recommend server-side login as the interactive default only when the
            # auth type was not chosen explicitly: no user-supplied descriptor set and no
            # --auth-type flag. Otherwise the explicit choice is honored.
            os.environ["KDCUBE_RECOMMEND_BUNDLE_AUTH"] = (
                "1"
                if not str(args.descriptors_location or "").strip()
                and not str(getattr(args, "auth_type", "") or "").strip()
                else "0"
            )
            if _descriptor_bootstrap["secrets_path"]:
                os.environ["KDCUBE_SECRETS_DESCRIPTOR_PATH"] = str(_descriptor_bootstrap["secrets_path"])
            if _descriptor_bootstrap["gateway_path"]:
                os.environ["KDCUBE_GATEWAY_DESCRIPTOR_PATH"] = str(_descriptor_bootstrap["gateway_path"])
            if _descriptor_bootstrap["bundles_path"]:
                os.environ["KDCUBE_BUNDLES_DESCRIPTOR_PATH"] = str(_descriptor_bootstrap["bundles_path"])
            if _descriptor_bootstrap["bundles_secrets_path"]:
                os.environ["KDCUBE_BUNDLES_SECRETS_PATH"] = str(_descriptor_bootstrap["bundles_secrets_path"])
            _init_assembly = _descriptor_bootstrap["assembly"]
            if (
                str(args.descriptors_location or "").strip()
                and not (str(args.tenant or "").strip() or str(args.project or "").strip())
            ):
                _descriptor_tenant, _descriptor_project = installer_mod.descriptor_context_from_assembly(_init_assembly)
                if _descriptor_tenant and _descriptor_project:
                    _init_preset_tenant = _descriptor_tenant
                    _init_preset_project = _descriptor_project
            os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "1" if bool(_get_nested(_init_assembly, "bundles")) else "0"
            os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "1" if bool(_get_nested(_init_assembly, "frontend")) else "0"
            os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
            os.environ["KDCUBE_USE_BUNDLES_DESCRIPTOR"] = "1" if _descriptor_bootstrap["bundles_path"] else "0"
            os.environ["KDCUBE_USE_BUNDLES_SECRETS"] = "1" if _descriptor_bootstrap["bundles_secrets_path"] else "0"

            if not _init_local_source_copy:
                _ensure_descriptor_platform_repo(
                    console,
                    repo_path=_init_repo,
                    path_provided=_init_path_provided,
                    assembly=_init_assembly,
                    fallback_repo=args.repo,
                )

            if _init_version_selector and not _is_git_repo(_init_repo):
                raise SystemExit(
                    f"Cannot use --upstream/--latest/--release with a local source tree at {_init_repo} (not a git repo root).\n"
                    f"Remove {_init_repo} and re-run, or use --path to point to a git repo."
                )

            if _init_prepared_source is not None:
                _init_release_ref, _init_mode = _init_prepared_source
            else:
                _init_release_ref: str | None = None
                _init_mode = "release"
                if args.upstream:
                    _init_release_ref = _checkout_repo_upstream(console, _init_repo)
                    _init_mode = "upstream"
                elif args.latest:
                    _init_release_ref = _read_remote_ref(_init_repo) or _read_local_ref(_init_repo)
                    if not _init_release_ref:
                        raise SystemExit(
                            "Could not resolve the latest platform release. "
                            "Check platform.repo or pass a repo that contains release.yaml."
                        )
                elif str(args.release or "").strip():
                    _init_release_ref = str(args.release).strip()
                else:
                    _init_release_ref = (
                        str(_get_nested(_init_assembly, "platform", "ref") or "").strip() or None
                    )
                    if not _init_release_ref:
                        raise SystemExit(
                            "assembly platform.ref is required unless --latest, --upstream, or --release is used."
                        )

                if _init_local_source_copy:
                    _init_mode = "skip"
                if args.build:
                    if not args.upstream and not _init_local_source_copy:
                        _checkout_repo_ref(console, _init_repo, _init_release_ref)
                    if _init_mode != "upstream":
                        _init_mode = "skip"
                elif not _init_path_provided and not args.upstream and not _init_local_source_copy:
                    _checkout_repo_ref(console, _init_repo, _init_release_ref)

            if args.reset_config or args.reset:
                os.environ["KDCUBE_RESET_CONFIG"] = "1"
            if not args.interactive:
                os.environ["KDCUBE_CLI_NONINTERACTIVE"] = "1"
            os.environ["KDCUBE_INIT_PREPARE_ONLY"] = "1"
            _init_target = LocalDeploymentTarget(
                DeploymentTargetRef.local(
                    _init_resolved,
                    tenant=_init_preset_tenant or _init_tenant,
                    project=_init_preset_project or _init_project,
                ),
                repo_root=_init_repo,
                lock_file=_cli_lock_path(_init_resolved),
            )
            try:
                _init_target.initialize(
                    LocalInitializationRequest(
                        descriptor_source=(_init_resolved / "config").resolve(),
                        install_mode=_init_mode,
                        release_ref=_init_release_ref,
                        parameterize_defaults=_init_uses_default_descriptors,
                    ),
                    event_sink=_control_event_renderer(console),
                )
            except KDCubeControlError as exc:
                raise SystemExit(exc.summary) from exc
            if args.build:
                build_compose_images(console, repo_root=_init_repo, workdir=_init_resolved)
            return
        if args.clean:
            clean_docker_images(console)
            return
        selected_version_flags = int(bool(args.latest)) + int(bool(args.upstream)) + int(bool(str(args.release or "").strip()))
        if selected_version_flags > 1:
            raise SystemExit("Choose only one of --latest, --upstream, or --release.")
        if args.proxy_ssl and args.no_proxy_ssl:
            raise SystemExit("Choose only one of --proxy-ssl or --no-proxy-ssl.")
        if args.proxy_ssl:
            os.environ["KDCUBE_PROXY_SSL"] = "1"
        elif args.no_proxy_ssl:
            os.environ["KDCUBE_PROXY_SSL"] = "0"
        if args.dry_run_print_env:
            os.environ["KDCUBE_DRY_RUN_PRINT_ENV"] = "1"
        # No-descriptors fast path: when a source selector is given without
        # --descriptors-location (and no initialized workdir was found), bootstrap
        # the platform repo and use its deployment/ directory as the descriptor
        # source.  This lets operators run e.g. ``kdcube --upstream``
        # without pre-preparing a descriptor set.
        if (
            effective_descriptors_location is None
            and not args.secrets_set
            and not args.secrets_prompt
            and (args.latest or args.upstream or str(args.release or "").strip() or args.build)
        ):
            repo_path, effective_descriptors_location = _bootstrap_repo_for_defaults(
                console,
                repo=args.repo,
                repo_path=repo_path,
                path_provided=path_provided,
            )
            path_provided = True
            console.print(
                f"[dim]No --descriptors-location provided. "
                f"Using repo defaults from:[/dim] {effective_descriptors_location}"
            )

        if (
            not args.secrets_set
            and not args.secrets_prompt
            and effective_descriptors_location is None
            and not (args.dry_run and workdir_arg)
        ):
            workdir = Path(
                Prompt.ask("Compose workdir (config+data root)", default=str(workdir))
            ).expanduser().resolve()

        descriptor_bootstrap = None
        if effective_descriptors_location is not None and not args.secrets_set and not args.secrets_prompt:
            descriptors_location = effective_descriptors_location
            workdir = _resolve_cli_workdir(workdir, descriptors_location=descriptors_location)
            repo_path = _resolve_cli_repo_path(
                repo_path,
                workdir=workdir,
                path_provided=path_provided,
                descriptors_location=descriptors_location,
            )
            os.environ["KDCUBE_DESCRIPTORS_LOCATION"] = str(descriptors_location)
            descriptor_bootstrap = _stage_descriptor_set(
                repo_root=repo_path,
                workdir=workdir,
                descriptors_location=descriptors_location,
            )
            assembly_path = descriptor_bootstrap["assembly_path"]
            secrets_path = descriptor_bootstrap["secrets_path"]
            gateway_path = descriptor_bootstrap["gateway_path"]
            bundles_path = descriptor_bootstrap["bundles_path"]
            bundles_secrets_path = descriptor_bootstrap["bundles_secrets_path"]
            assembly = descriptor_bootstrap["assembly"]
            descriptor_is_runtime_config = descriptors_location.resolve() == (workdir / "config").resolve()

            os.environ["KDCUBE_ASSEMBLY_DESCRIPTOR_PATH"] = str(assembly_path)
            os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "0" if descriptor_is_runtime_config else "1"
            if secrets_path:
                os.environ["KDCUBE_SECRETS_DESCRIPTOR_PATH"] = str(secrets_path)
            if gateway_path:
                os.environ["KDCUBE_GATEWAY_DESCRIPTOR_PATH"] = str(gateway_path)
            if bundles_path:
                os.environ["KDCUBE_BUNDLES_DESCRIPTOR_PATH"] = str(bundles_path)
            if bundles_secrets_path:
                os.environ["KDCUBE_BUNDLES_SECRETS_PATH"] = str(bundles_secrets_path)

            os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "1" if bool(_get_nested(assembly, "bundles")) else "0"
            os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "1" if bool(_get_nested(assembly, "frontend")) else "0"
            os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
            os.environ["KDCUBE_USE_BUNDLES_DESCRIPTOR"] = "1" if bundles_path else "0"
            os.environ["KDCUBE_USE_BUNDLES_SECRETS"] = "1" if bundles_secrets_path else "0"

            reasons = _descriptor_fast_path_reasons(
                assembly,
                have_secrets=bool(descriptor_bootstrap["have_secrets"]),
                have_gateway=bool(descriptor_bootstrap["have_gateway"]),
                bundles_descriptor=descriptor_bootstrap.get("bundles_data"),
                latest=bool(args.latest),
                upstream=bool(args.upstream),
                release=str(args.release or "").strip() or None,
            )
            if reasons and not args.interactive:
                rendered = "\n".join(f"  - {reason}" for reason in reasons)
                raise SystemExit(
                    "Descriptor directory is not valid for non-interactive install.\n"
                    f"{rendered}\n\n"
                    "Use -i to configure missing fields interactively."
                )

            _ensure_descriptor_platform_repo(
                console,
                repo_path=repo_path,
                path_provided=path_provided,
                assembly=assembly,
                fallback_repo=args.repo,
            )

            release_ref = None
            install_mode = "release"
            if args.upstream:
                release_ref = _checkout_repo_upstream(console, repo_path)
                install_mode = "upstream"
            elif args.latest:
                release_ref = _read_remote_ref(repo_path)
                if not release_ref:
                    release_ref = _read_local_ref(repo_path)
                if not release_ref:
                    raise SystemExit(
                        "Could not resolve the latest platform release from the platform repo. "
                        "Check platform.repo or pass a repo that contains release.yaml."
                    )
            elif str(args.release or "").strip():
                release_ref = str(args.release).strip()
            else:
                release_ref = str(_get_nested(assembly, "platform", "ref") or "").strip() or None
                if not release_ref:
                    raise SystemExit("assembly platform.ref is required unless --latest, --upstream, or --release is used.")

            if args.build:
                if not args.upstream:
                    _checkout_repo_ref(console, repo_path, release_ref)
                if install_mode != "upstream":
                    install_mode = "skip"
                console.print("[green]Descriptor set is complete. Running non-interactive source build install.[/green]")
            elif not path_provided and not args.upstream:
                _checkout_repo_ref(console, repo_path, release_ref)
                console.print("[green]Descriptor set is complete. Running non-interactive release-image install.[/green]")
            else:
                console.print("[green]Descriptor set is complete. Running non-interactive release-image install.[/green]")
            if not args.interactive:
                os.environ["KDCUBE_CLI_NONINTERACTIVE"] = "1"
            if not args.dry_run:
                _t, _p = _parse_workdir_namespace(workdir)
                _check_before_start(console, tenant=_t, project=_p, workdir=workdir)
            run_installer(console, repo_path, workdir, install_mode, release_ref, None, args.dry_run)
            if not args.dry_run:
                try:
                    _lctx = _build_paths_for_repo(repo_path, workdir)
                    _write_cli_lock(
                        tenant=_t, project=_p, workdir=workdir,
                        docker_dir=_lctx.docker_dir, env_file=_lctx.config_dir / ".env",
                    )
                except Exception:
                    pass
            return

        assembly_descriptor_path: Path | None = None
        secrets_descriptor_path: Path | None = None
        bundles_descriptor_path: Path | None = None
        bundles_secrets_path: Path | None = None
        use_descriptor_bundles = False
        use_bundles_descriptor = False
        use_bundles_secrets = False
        use_descriptor_frontend = False
        bundles_default = False
        frontend_default = False
        if not args.secrets_set and not args.secrets_prompt and not descriptor_bootstrap:
            default_descriptors_dir = str((workdir / "config").resolve())
            raw_dir = Prompt.ask("Descriptors directory", default=default_descriptors_dir).strip()
            source_dir = Path(os.path.expanduser(raw_dir)).expanduser().resolve()
            workdir = _resolve_cli_workdir(workdir, descriptors_location=source_dir)
            repo_path = _resolve_cli_repo_path(
                repo_path,
                workdir=workdir,
                path_provided=path_provided,
                descriptors_location=source_dir,
            )
            staged = installer_mod.stage_descriptor_directory(
                workdir / "config",
                source_dir=source_dir,
                ai_app_root=repo_path / "app/ai-app",
                require_complete=False,
            )
            user_supplied = source_dir.resolve() != (workdir / "config").resolve()

            assembly_descriptor_path = staged["assembly_path"]
            secrets_descriptor_path = staged["secrets_path"]
            bundles_descriptor_path = staged["bundles_path"]
            bundles_secrets_path = staged["bundles_secrets_path"]
            gateway_descriptor_path = staged["gateway_path"]
            descriptor = staged["assembly"]

            os.environ["KDCUBE_ASSEMBLY_DESCRIPTOR_PATH"] = str(assembly_descriptor_path)
            os.environ["KDCUBE_ASSEMBLY_USER_SUPPLIED"] = "1" if user_supplied else "0"
            if secrets_descriptor_path:
                os.environ["KDCUBE_SECRETS_DESCRIPTOR_PATH"] = str(secrets_descriptor_path)
            if gateway_descriptor_path:
                os.environ["KDCUBE_GATEWAY_DESCRIPTOR_PATH"] = str(gateway_descriptor_path)
            if bundles_descriptor_path:
                os.environ["KDCUBE_BUNDLES_DESCRIPTOR_PATH"] = str(bundles_descriptor_path)
            if bundles_secrets_path:
                os.environ["KDCUBE_BUNDLES_SECRETS_PATH"] = str(bundles_secrets_path)

            bundles_default = isinstance(descriptor, dict) and bool(descriptor.get("bundles"))
            frontend_default = isinstance(descriptor, dict) and bool(descriptor.get("frontend"))
            use_bundles_descriptor = bool(bundles_descriptor_path)
            use_bundles_secrets = bool(bundles_secrets_path)

            if frontend_default:
                use_descriptor_frontend = Confirm.ask(
                    "Use assembly descriptor for frontend?",
                    default=True,
                )

            os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "0"
            os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "1" if use_descriptor_frontend else "0"
            os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
            if bundles_descriptor_path:
                os.environ["KDCUBE_USE_BUNDLES_DESCRIPTOR"] = "1" if use_bundles_descriptor else "0"
            if bundles_secrets_path:
                os.environ["KDCUBE_USE_BUNDLES_SECRETS"] = "1" if use_bundles_secrets else "0"
            if not assembly_descriptor_path:
                os.environ["KDCUBE_ASSEMBLY_USE_BUNDLES"] = "0"
                os.environ["KDCUBE_ASSEMBLY_USE_FRONTEND"] = "0"
                os.environ["KDCUBE_ASSEMBLY_USE_PLATFORM"] = "0"
        elif descriptor_bootstrap:
            assembly_descriptor_path = descriptor_bootstrap["assembly_path"]
            secrets_descriptor_path = descriptor_bootstrap["secrets_path"]
            bundles_descriptor_path = descriptor_bootstrap["bundles_path"]
            bundles_secrets_path = descriptor_bootstrap["bundles_secrets_path"]

        if args.secrets_set or args.secrets_prompt:
            secrets = _parse_secret_pairs(args.secrets_set)
            if args.secrets_prompt:
                openai = Prompt.ask("OpenAI API key (leave blank to skip)", default="", password=True)
                anthropic = Prompt.ask("Anthropic API key (leave blank to skip)", default="", password=True)
                git_http_token = Prompt.ask("Git HTTPS token (leave blank to skip)", default="", password=True)
                if openai:
                    secrets["OPENAI_API_KEY"] = openai
                if anthropic:
                    secrets["ANTHROPIC_API_KEY"] = anthropic
                if git_http_token:
                    secrets["GIT_HTTP_TOKEN"] = git_http_token
            if not secrets:
                console.print("[yellow]No secrets provided. Nothing to inject.[/yellow]")
                return
            ctx = _build_paths_for_repo(repo_path, workdir)
            _ensure_secrets_service_available(ctx.docker_dir)
            base_env = workdir / "config" / ".env"
            token_overrides = installer_mod.generate_runtime_tokens()
            runtime_env = installer_mod.write_env_overlay(base_env, token_overrides)
            try:
                console.print("[dim]Restarting secrets-enabled services with fresh tokens...[/dim]")
                # Ensure secrets sidecar is (re)created with the new tokens.
                _run_compose(
                    console,
                    [
                        *compose_command(runtime_env),
                        "up",
                        "-d",
                        "--force-recreate",
                        "kdcube-secrets",
                    ],
                    cwd=ctx.docker_dir,
                )
                installer_mod.apply_runtime_secrets(console, ctx, secrets, runtime_env)

                # Restart ingress/proc so they pick up new read tokens.
                _run_compose(
                    console,
                    [
                        *compose_command(runtime_env),
                        "up",
                        "-d",
                        "--force-recreate",
                        "chat-ingress",
                        "chat-proc",
                    ],
                    cwd=ctx.docker_dir,
                )

                # Restart proxy to refresh upstream resolution.
                available = _compose_services(ctx.docker_dir, runtime_env)
                if available:
                    console.print(f"[dim]Compose services:[/dim] {', '.join(sorted(available))}")
                running = _compose_running_services(ctx.docker_dir, runtime_env)
                if running:
                    console.print(f"[dim]Running services:[/dim] {', '.join(sorted(running))}")
                else:
                    names = _docker_running_names()
                    if names:
                        console.print(f"[dim]Running containers:[/dim] {', '.join(sorted(names))}")
                # Restart only known proxy service names from compose config.
                proxy_targets = [
                    name
                    for name in ("web-proxy", "kdcube-web-proxy")
                    if name in available
                ]
                if proxy_targets:
                    for proxy_name in proxy_targets:
                        _run_compose_optional(
                            console,
                            [
                                *compose_command(runtime_env),
                                "up",
                                "-d",
                                "--force-recreate",
                                proxy_name,
                            ],
                            cwd=ctx.docker_dir,
                            label=f"{proxy_name} restart skipped or failed",
                        )
                else:
                    # Fallback to container-level restart if compose service name was not detected.
                    names = _docker_running_names()
                    if "kdcube-web-proxy" in names:
                        _run_compose_optional(
                            console,
                            ["docker", "restart", "kdcube-web-proxy"],
                            cwd=ctx.docker_dir,
                            label="kdcube-web-proxy restart skipped or failed",
                        )
                    else:
                        console.print("[yellow]No web proxy service found to restart.[/yellow]")
                # Show final service state for debugging.
                _run_compose_optional(
                    console,
                    [
                        *compose_command(runtime_env),
                        "ps",
                    ],
                    cwd=ctx.docker_dir,
                    label="compose ps failed",
                )
            finally:
                runtime_env.unlink(missing_ok=True)
            return

        install_meta = _read_install_meta(workdir)
        if install_meta and install_meta.get("platform_ref"):
            console.print(f"[dim]Installed release (workdir):[/dim] {install_meta.get('platform_ref')}")
        elif (workdir / "config").exists():
            console.print("[dim]Installed release (workdir):[/dim] unknown (no metadata)")

        docker_namespace = None

        path_arg = _arg_provided("--path")
        if path_arg:
            # Explicit local repo path: use as-is for templates/builds, no source menu.
            if not _is_git_repo(repo_path):
                raise SystemExit(f"Provided --path is not a git repo: {repo_path}")
            local_ref = _read_local_ref(repo_path)
            if local_ref:
                console.print(f"[dim]Repo release.yaml:[/dim] {local_ref}")
            _, _, status = _git_status(repo_path)
            if status:
                console.print(f"[dim]Repo status:[/dim] {status}")
            mode = "skip"
            release_ref = None
        else:
            # Source selection menu (workspace, local, upstream, releases).
            workspace_repo = repo_path
            workspace_has_repo = _is_git_repo(workspace_repo)

            local_ref = None
            remote_ref = None
            if workspace_has_repo:
                local_ref = _read_local_ref(workspace_repo)
                remote_ref = _read_remote_ref(workspace_repo)
                if remote_ref:
                    console.print(f"[dim]Latest release (remote):[/dim] {remote_ref}")
                if local_ref:
                    console.print(f"[dim]Repo release.yaml:[/dim] {local_ref}")
                _, _, status = _git_status(workspace_repo)
                if status:
                    console.print(f"[dim]Repo status:[/dim] {status}")

            choices = ["upstream", "release-latest", "release-tag", "local"]
            if workspace_has_repo:
                choices.append("workspace")
            default_choice = "workspace" if workspace_has_repo else "upstream"
            default_index = choices.index(default_choice)
            console.print("[dim]Sources define templates + images. Only release-latest/release-tag pull images; all other choices build locally.[/dim]")
            choice = _select_option(
                console,
                "Install source",
                options=choices,
                default_index=default_index,
            )

            if choice == "local":
                default_local = str(repo_path) if _is_git_repo(repo_path) else ""
                while True:
                    local_path = Prompt.ask("Local repo path", default=default_local).strip()
                    if not local_path:
                        console.print("[yellow]Local repo path is required for 'local' source.[/yellow]")
                        continue
                    repo_path = Path(os.path.expanduser(local_path)).expanduser().resolve()
                    if not _is_git_repo(repo_path):
                        console.print(f"[yellow]Local repo path is not a git repo: {repo_path}[/yellow]")
                        continue
                    break
                mode = "skip"
                release_ref = None
            elif choice == "workspace":
                repo_path = workspace_repo
                if not workspace_has_repo:
                    console.print("[yellow]Workspace repo not found; falling back to upstream clone.[/yellow]")
                    mode = "upstream"
                else:
                    mode = "skip"
                release_ref = None
            elif choice == "upstream":
                repo_path = workspace_repo
                mode = "upstream"
                release_ref = None
            elif choice == "release-latest":
                repo_path = workspace_repo
                mode = "release"
                if not workspace_has_repo:
                    ensure_repo(console, args.repo, repo_path)
                release_ref = remote_ref or _read_remote_ref(repo_path) or Prompt.ask("Release version (platform.ref)")
            else:  # release-tag
                repo_path = workspace_repo
                mode = "release"
                if not workspace_has_repo:
                    ensure_repo(console, args.repo, repo_path)
                release_ref = Prompt.ask("Release version (platform.ref)")

            if mode in {"upstream", "skip"} and choice != "local":
                ensure_repo(console, args.repo, repo_path)
            if mode == "upstream":
                run(["git", "pull"], cwd=repo_path)

        if args.reset_config or args.reset:
            os.environ["KDCUBE_RESET_CONFIG"] = "1"
        if not args.dry_run:
            _resolved_wdir = _resolve_cli_workdir(workdir)
            _t, _p = _parse_workdir_namespace(_resolved_wdir)
            _check_before_start(console, tenant=_t, project=_p, workdir=_resolved_wdir)
        run_installer(console, repo_path, workdir, mode, release_ref, docker_namespace, args.dry_run)
        if not args.dry_run:
            try:
                _resolved_wdir = _resolve_cli_workdir(workdir)
                _lctx = _build_paths_for_repo(repo_path, _resolved_wdir)
                _write_cli_lock(
                    tenant=_t, project=_p, workdir=_resolved_wdir,
                    docker_dir=_lctx.docker_dir, env_file=_lctx.config_dir / ".env",
                )
            except Exception:
                pass
    except ManagementCliError as exc:
        raise SystemExit(f"error[{exc.code}]: {exc.message}") from exc
    except secret_records.SecretRecordError as exc:
        # A secret record in a staged descriptor that this command cannot use; the message names the key only.
        raise SystemExit(f"error[{exc}]: fix that secret in the descriptor (a record is one text value) "
                         "and run the command again.") from None
    except _AmbiguousWorkdirError as exc:
        tbl = Table(show_header=True, header_style="bold", box=None, padding=(0, 2))
        tbl.add_column("Tenant")
        tbl.add_column("Project")
        for candidate in exc.candidates:
            parts = candidate.name.split("__", 1)
            tbl.add_row(parts[0], parts[1] if len(parts) > 1 else "")
        console.print(f"[red]Multiple runtime workdirs found under {exc.base_workdir}:[/red]")
        console.print(tbl)
        console.print("Disambiguate with [bold]--tenant[/bold] / [bold]--project[/bold].")
        raise SystemExit(1)
    except FileNotFoundError as exc:
        detail = str(exc).strip()
        if detail:
            raise SystemExit(f"Missing dependency or file: {detail}") from exc
        raise SystemExit("Missing dependency or file (FileNotFoundError).") from exc
    except KeyboardInterrupt:
        console.print("\n[yellow]Setup cancelled.[/yellow]")
        raise SystemExit(130)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Command failed with exit code {exc.returncode}.") from exc
    finally:
        if _window is not None:
            _window.release()


if __name__ == "__main__":
    main()
