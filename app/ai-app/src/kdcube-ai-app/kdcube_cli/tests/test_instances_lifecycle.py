import json
import shutil
from pathlib import Path

import pytest
import yaml

from kdcube_cli import instances as inst
from kdcube_cli import instances_lifecycle as life
from kdcube_cli.instances_lifecycle import CommandResult, ProvisionRequest


def _write_export(target: Path) -> None:
    (target / "secrets" / "connection-hub@1-0").mkdir(parents=True)
    (target / "assembly.yaml").write_text(yaml.safe_dump({"context": {"tenant": "t1", "project": "p1"},
                                                          "ports": {}, "platform": {"ref": "old"}}))
    (target / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": []}}))
    (target / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"k": "value-a"}}))
    (target / "secrets" / "connection-hub@1-0" / "signing_secret.json").write_text('{"value": "value-b"}')


class FakeRunner:
    """Records every command; `config export` writes an export, `init` makes the workdir."""

    def __init__(self, *, projects=(), fail=None, info=None, apps=None, images=(), in_use=(), outputs=None,
                 containers=None):
        self.apps = apps or {}
        self.images = set(images)        # image IDs present on the "host"
        self.in_use = set(in_use)        # image IDs a container uses
        self.outputs = outputs or {}     # verb -> CommandResult
        self.containers = dict(containers or {})  # container id -> its volume names (the instance's stack)
        self.volumes = {name for names in self.containers.values() for name in names}
        self.calls = []
        self.projects = list(projects)
        self.fail = fail or set()
        self.info = info or {"deployment": {"status": "MATCH", "services": []}, "logs_dir": "/logs"}

    def __call__(self, command):
        self.calls.append(list(command))
        words = command[3:5] if command[:3][1:] == ["-m", "kdcube_cli.cli"] else command[:3]
        verb = " ".join(words)
        if verb in self.outputs:
            return self.outputs[verb]
        if any(verb.startswith(item) for item in self.fail):
            return CommandResult(1, "", "boom")
        if command[:2] == ["docker", "images"]:
            return CommandResult(0, "".join(f"{image}\n" for image in sorted(self.images)))
        if command[:3] == ["docker", "image", "inspect"]:
            return CommandResult(0 if command[-1] in self.images else 1, "")
        if command[:2] == ["docker", "ps"] and "com.docker.compose.project.working_dir=" in command[-1]:
            return CommandResult(0, "".join(f"{c}\n" for c in self.containers))
        if command[:2] == ["docker", "inspect"]:
            return CommandResult(0, " ".join(self.containers.get(command[-1], [])))
        if command[:3] == ["docker", "volume", "inspect"]:
            return CommandResult(0 if command[-1] in self.volumes else 1, "")
        if command[:2] == ["docker", "ps"]:
            ancestor = command[-1].split("=", 1)[1]
            return CommandResult(0, "c1\n" if ancestor in self.in_use else "")
        if command[:3] == ["docker", "image", "rm"]:
            self.images.discard(command[-1])
            return CommandResult(0, "")
        if command[:2] == ["docker", "run"]:
            mount = Path(command[command.index("--volume") + 1].split(":/instance")[0])
            for path in sorted(mount.rglob("*"), reverse=True):
                if path.is_dir():
                    path.chmod(0o700)
            for child in mount.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
            return CommandResult(0, "")
        if command[:3] == ["docker", "compose", "ls"]:
            return CommandResult(0, json.dumps([{"Name": name, "Status": "running(5)"} for name in self.projects]))
        if verb == "config export":
            _write_export(Path(command[command.index("--out-dir") + 1]))
        if verb.startswith("init"):
            base = Path(command[command.index("--workdir-base") + 1])
            (base / "t1__p1" / "config").mkdir(parents=True, exist_ok=True)
            (base / "t1__p1" / "config" / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-one\n")
        if verb.startswith("stop"):
            self.containers.clear()  # compose down -v: containers and their volumes go, unless kept on purpose
            self.volumes = set(getattr(self, "keep_volumes", set()))
        if verb.startswith("info"):
            return CommandResult(0, json.dumps(self.info))
        if verb == "bundle status":
            app_ids = command[command.index("--apps") + 1].split(",")
            self.status_calls = getattr(self, "status_calls", 0) + 1
            return CommandResult(0, json.dumps({"apps": {app_id: self._status(app_id) for app_id in app_ids}}))
        return CommandResult(0, "")

    def _status(self, app_id):
        state = self.apps.get(app_id, "MATCH")
        if isinstance(state, list):  # a state per call: the first answer, then the next
            state = state[min(self.status_calls, len(state)) - 1]
        if state == "NOT_LOADED_LIVE":  # chat-proc answered from a process that has not loaded the app
            return {"attestation": {"status": "UNKNOWN"},
                    "live": {"status": "ok", "loaded": False, "process": {"pid": 41}}}
        if state == "NOT_PROBED":  # beyond the per-app cap on an older chat-proc
            return {"attestation": {"status": "UNKNOWN"},
                    "live": {"available": False, "not_probed": True, "probe": "per_app",
                             "reason": "not probed: this chat-proc predates batched status"}}
        if state == "PROBE_FAIL_PER_APP":  # a per-app call the gateway refused
            return {"attestation": {"status": "UNKNOWN"},
                    "live": {"available": False, "probe": "per_app", "reason": "Burst limit exceeded (11/10)"}}
        if state == "PROBE_FAIL":  # the gateway refused the in-container probe
            return {"attestation": {"status": "UNKNOWN"},
                    "live": {"available": False, "reason": 'Docker command failed: ... {"detail":"Burst limit '
                                                           'exceeded (11/10)","user_type":"anonymous"}'}}
        live = {"status": "ok", "loaded": True, "probe": self.probe}
        if self.probe == "per_app":
            live["probe_windows"] = 2
        return {"attestation": {"status": state}, "live": live}

    probe = "batched"

    def verbs(self):
        out = []
        for command in self.calls:
            if command[1:3] == ["-m", "kdcube_cli.cli"]:
                out.append(" ".join(command[3:5]))
            else:
                out.append(" ".join(command[:3]))
        return out


@pytest.fixture
def seed(tmp_path):
    workdir = tmp_path / "seed" / "t1__p1"
    (workdir / "config").mkdir(parents=True)
    (workdir / "config" / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-one\n")
    return workdir


@pytest.fixture(autouse=True)
def no_default_runtimes(monkeypatch, tmp_path):
    monkeypatch.setattr(life, "DEFAULT_RUNTIME_ROOT", tmp_path / "no-default-runtimes")


def _request(tmp_path, seed, **overrides):
    values = dict(name="kc-1", seed=seed, refs="kdcube=2026.08.19.120", port_base=18000, base=tmp_path / "instances")
    values.update(overrides)
    return ProvisionRequest(**values)


def _ready(url):
    return 200


def test_provision_exports_inits_places_secrets_starts_and_records(tmp_path, seed):
    runner = FakeRunner()
    state = {"started": False}

    def fetch(url):
        return 200 if state["started"] else 0

    def run(command):
        result = runner(command)
        if command[3:4] == ["start"]:
            state["started"] = True
        return result

    report = life.provision(_request(tmp_path, seed, wait=True), runner=run, fetch=fetch, port_probe=lambda p: True)

    # docker images twice: the baseline before the build, and the images the build made (built_images) after it.
    assert runner.verbs() == ["config export", "docker compose ls", "init --workdir-base", "docker images --no-trunc",
                             "start --workdir", "docker images --no-trunc", "info --workdir"]
    init = runner.calls[2]
    assert init[init.index("--release") + 1] == "2026.08.19.120"
    assert "--build" in runner.calls[4] and "--no-docker-maintenance" in runner.calls[4]
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    record = inst.load_record(paths)
    assert record.state == "running" and record.workdir == str(paths.workdir("t1", "p1"))
    placed = paths.workdir("t1", "p1") / "config" / "secrets" / "connection-hub@1-0" / "signing_secret.json"
    assert placed.exists() and (placed.stat().st_mode & 0o777) == 0o600
    assert report["changed"] is True and report["receipt"]["health"]["ready"] is True
    assert report["receipt"]["schema"] == "kdcube.instance-receipt.v1" and report["receipt"]["kind"] == "local"
    assert yaml.safe_load((paths.staging / "assembly.yaml").read_text())["ports"]["ui"] == "18000"


def test_provision_again_with_the_same_inputs_changes_nothing(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    again = FakeRunner()
    report = life.provision(_request(tmp_path, seed), runner=again, fetch=_ready, port_probe=lambda p: True)
    assert report["changed"] is False
    assert "init --workdir-base" not in again.verbs() and "start --workdir" not in again.verbs()


def test_provision_with_changed_inputs_is_refused(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed, port_base=19000), runner=FakeRunner(), fetch=_ready,
                       port_probe=lambda p: True)
    assert raised.value.code == "instance_inputs_changed" and "port_base" in raised.value.message


def test_another_kdcube_on_the_host_refuses_before_anything_is_created(tmp_path, seed):
    runner = FakeRunner(projects=["all_in_one_kdcube"])
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed), runner=runner, fetch=_ready, port_probe=lambda p: True)
    assert raised.value.code == "other_runtime_on_host"
    assert "init --workdir-base" not in runner.verbs()
    assert not (tmp_path / "instances" / "kc-1").exists()
    assert not (tmp_path / "instances" / ".kc-1.staging").exists()


def test_a_taken_port_refuses_before_anything_is_created(tmp_path, seed):
    runner = FakeRunner()
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed), runner=runner, fetch=_ready, port_probe=lambda p: p != 18010)
    assert raised.value.code == "ports_taken"
    assert not (tmp_path / "instances" / "kc-1").exists()
    assert not (tmp_path / "instances" / ".kc-1.staging").exists()


def test_a_leftover_folder_without_a_record_is_refused(tmp_path, seed):
    (tmp_path / "instances" / "kc-1").mkdir(parents=True)
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    assert raised.value.code == "instance_record_missing"


def test_exactly_one_seed_source(tmp_path, seed):
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, None), runner=FakeRunner(), fetch=_ready)
    assert raised.value.code == "seed_required"


def test_a_ready_export_can_be_given_instead_of_a_seed(tmp_path):
    export = tmp_path / "export"
    _write_export(export)
    runner = FakeRunner()
    life.provision(_request(tmp_path, None, from_export=export, platform_path=tmp_path / "kdcube-tree"),
                   runner=runner, fetch=_ready, port_probe=lambda p: True)
    assert "config export" not in runner.verbs()
    init = runner.calls[runner.verbs().index("init --workdir-base")]
    assert "--path" in init and "--release" not in init


def test_deprovision_without_yes_removes_nothing(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    runner = FakeRunner()
    report = life.deprovision("kc-1", yes=False, base=tmp_path / "instances", runner=runner)
    # Without --yes only read-only listing runs (its images come from the record; its volumes from docker ps).
    assert report["ok"] is False and runner.verbs() == ["docker ps -a"]
    assert (tmp_path / "instances" / "kc-1").exists()


def _receipt(tmp_path, *ids):
    receipt = inst.instance_paths("kc-1", tmp_path / "instances").workdir("t1", "p1") / ".kdcube" \
        / "deployment-images.v1.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps({"images": {image: {"image_id": image} for image in ids}}))


def test_deprovision_removes_only_its_own_images_and_folder_then_is_repeat_safe(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(images={"sha256:old"}), fetch=_ready,
                   port_probe=lambda p: True)
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    _receipt(tmp_path, "sha256:aaa", "sha256:bbb")
    neighbour = tmp_path / "instances" / "kc-2"
    neighbour.mkdir()

    runner = FakeRunner(images={"sha256:old", "sha256:aaa", "sha256:bbb"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=runner)

    verbs = runner.verbs()
    assert verbs.index("stop --workdir") < verbs.index("docker image rm")
    assert [call[-1] for call in runner.calls if call[:3] == ["docker", "image", "rm"]] == ["sha256:aaa", "sha256:bbb"]
    assert runner.images == {"sha256:old"}
    assert not paths.root.exists() and neighbour.exists()
    assert not life.removal_paths(paths)[0].exists() and not life.removal_paths(paths)[1].exists()
    assert report["changed"] is True
    again = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=FakeRunner())
    assert again == {"ok": True, "changed": False, "removed": [], "message": "No instance kc-1; nothing to do."}


def test_deprovision_finds_the_images_of_a_build_that_stopped_before_its_receipt(tmp_path, seed):
    """Trial 1 on spark1: start failed after three images were built, so no image receipt was written."""
    runner = FakeRunner(images={"sha256:other-project"}, fail={"start"})
    with pytest.raises(inst.InstanceError):
        life.provision(_request(tmp_path, seed), runner=runner, fetch=lambda url: 0, port_probe=lambda p: True)
    host = FakeRunner(images={"sha256:other-project", "sha256:secrets", "sha256:chat-proc"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    assert host.images == {"sha256:other-project"}
    assert {"image sha256:secrets", "image sha256:chat-proc"} <= set(report["removed"])


def test_deprovision_keeps_an_own_image_a_container_still_uses(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    _receipt(tmp_path, "sha256:aaa")
    host = FakeRunner(images={"sha256:aaa"}, in_use={"sha256:aaa"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    assert report["kept"] == ["image sha256:aaa (used by a container)"] and host.images == {"sha256:aaa"}


def _container_owned(paths):
    data = paths.workdir("t1", "p1") / "data" / "postgres"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("16")
    data.chmod(0o500)  # as a container UID would leave it: the host user cannot remove its entries
    return data


def test_deprovision_removes_container_owned_files_through_a_container(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    _container_owned(paths)
    _receipt(tmp_path, "sha256:aaa")
    host = FakeRunner(images={"sha256:aaa"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    [run] = [call for call in host.calls if call[:2] == ["docker", "run"]]
    assert run[run.index("--volume") + 1] == f"{life.removal_paths(paths)[0]}:/instance"
    assert "--pull" in run and run[run.index("--pull") + 1] == "never" and "sha256:aaa" in run
    assert not paths.root.exists() and not life.removal_paths(paths)[0].exists()
    assert "folder" in report["removed"][1] and "container sha256:aaa" in report["removed"][1]
    assert host.images == set()


def test_a_deprovision_that_stopped_part_way_is_finished_by_the_same_command(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    data = _container_owned(paths)
    _receipt(tmp_path, "sha256:aaa")
    # No local image to run the removal with: it stops, keeping the moved folder and its plan.
    with pytest.raises(inst.InstanceError) as raised:
        life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=FakeRunner())
    assert raised.value.code == "data_not_removable"
    folder, plan_file = life.removal_paths(paths)
    assert folder.exists() and plan_file.exists() and not paths.root.exists()
    assert inst.list_records(tmp_path / "instances") == []
    with pytest.raises(inst.InstanceError) as blocked:
        life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    assert blocked.value.code == "deprovision_unfinished"

    plan = life.deprovision("kc-1", yes=False, base=tmp_path / "instances", runner=FakeRunner())
    assert plan["plan"][0] == f"finish removing {folder}"
    host = FakeRunner(images={"sha256:aaa"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    assert "stop --workdir" not in host.verbs()
    assert not folder.exists() and not plan_file.exists() and report["changed"] is True
    assert host.images == set()
    del data


def test_a_second_deprovision_after_a_removed_workdir_does_not_call_stop(tmp_path, seed):
    """Trial 1: the first run's partial delete removed config/, and the second run failed in `kdcube stop`."""
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    shutil.rmtree(paths.workdir("t1", "p1") / "config")
    host = FakeRunner(fail={"stop"})
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    assert "stop --workdir" not in host.verbs() and report["ok"] is True and not paths.root.exists()


def test_a_failed_start_reports_its_output_tail_and_log_with_secrets_redacted(tmp_path, seed):
    """Trial 1: the start_failed cause was dropped. The bootstrap's own reason line must reach the report."""
    output = CommandResult(1, "Building chat-proc\nopenai value-a leaked\n",
                           "Connection Hub signing secret bootstrap failed; application startup refused. "
                           "Reason: provider_write_failed.\n")
    runner = FakeRunner(outputs={"start --workdir": output})
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed), runner=runner, fetch=lambda url: 0, port_probe=lambda p: True)
    message = raised.value.message
    assert raised.value.code == "start_failed"
    assert message.startswith("kdcube start failed (exit 1). Command: kdcube start --workdir ")
    assert "Reason: provider_write_failed." in message and "value-a" not in message and "<redacted>" in message
    log = inst.instance_paths("kc-1", tmp_path / "instances").root / "logs" / "provision.log"
    assert f"Full output: {log}" in message
    text = log.read_text()
    assert "Building chat-proc" in text and "value-a" not in text and (log.stat().st_mode & 0o777) == 0o600


def test_provision_never_issues_a_host_wide_prune_or_clean(tmp_path, seed):
    runner = FakeRunner()
    life.provision(_request(tmp_path, seed), runner=runner, fetch=lambda url: 0, port_probe=lambda p: True)
    _receipt(tmp_path, "sha256:aaa")
    runner.images = {"sha256:aaa"}
    life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=runner)
    for command in runner.calls:
        words = set(command)
        assert "prune" not in words and "clean" not in words and "system" not in words, command
    [start] = [call for call in runner.calls if call[3:4] == ["start"]]
    assert "--no-docker-maintenance" in start


def test_list_shows_state_lease_and_port_base(tmp_path, seed):
    life.provision(_request(tmp_path, seed, lease_until="2026-12-02T23:00:00Z"), runner=FakeRunner(), fetch=_ready,
                   port_probe=lambda p: True)
    [row] = life.list_instances(tmp_path / "instances")
    assert (row["name"], row["state"], row["lease_until"], row["port_base"]) == (
        "kc-1", "running", "2026-12-02T23:00:00Z", 18000)


@pytest.mark.parametrize("status,ready,code", [("MATCH", True, 0), ("MISMATCH", True, 1), ("MATCH", False, 1),
                                               ("UNKNOWN", True, 1)])
def test_info_exits_nonzero_on_mismatch_or_not_ready(tmp_path, seed, status, ready, code):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    runner = FakeRunner(info={"deployment": {"status": status, "services": []}, "logs_dir": "/logs"})
    receipt, exit_code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner,
                                            fetch=lambda url: 200 if ready else 503)
    assert exit_code == code and receipt["running"]["attestation"] == status


def test_wait_ready_names_the_failing_check_on_timeout():
    clock = iter([0.0, 1.0, 2.0, 99.0])
    with pytest.raises(inst.InstanceError) as raised:
        life.wait_ready({"proc": 18020, "ingress": 18010}, timeout_seconds=10,
                        fetch=lambda url: 200 if "18010" in url else 503,
                        sleep=lambda s: None, clock=lambda: next(clock))
    assert raised.value.code == "not_ready" and "chat-proc 503" in raised.value.message


def _with_app(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    workdir = inst.instance_paths("kc-1", tmp_path / "instances").workdir("t1", "p1")
    (workdir / "config" / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": [{"id": "news@1"}]}}))
    return workdir


def test_an_app_mismatch_fails_the_receipt(tmp_path, seed):
    _with_app(tmp_path, seed)
    receipt, exit_code = life.instance_info("kc-1", base=tmp_path / "instances",
                                            runner=FakeRunner(apps={"news@1": "MISMATCH"}), fetch=_ready)
    assert exit_code == 1
    assert receipt["running"]["apps"] == [{"id": "news@1", "attestation": "MISMATCH", "comparisons": [],
                                           "probe": "batched"}]


def test_the_receipt_keeps_running_facts_requested_refs_and_local_facts_apart(tmp_path, seed):
    _with_app(tmp_path, seed)
    info = {"deployment": {"status": "MATCH", "selected_source": {"version": "git:abc"},
                           "services": [{"service": "chat-proc", "image_id": "sha256:1",
                                         "source": {"version": "git:abc"}, "status": "MATCH"}]},
            "logs_dir": "/logs", "docker_dir": "/repo/app/ai-app/deployment/docker/all_in_one_kdcube"}
    receipt, exit_code = life.instance_info("kc-1", base=tmp_path / "instances", runner=FakeRunner(info=info),
                                            fetch=_ready)
    assert exit_code == 0
    assert receipt["running"]["platform_source"] == "git:abc"
    assert receipt["running"]["components"] == [{"service": "chat-proc", "image_id": "sha256:1",
                                                 "source_version": "git:abc", "attestation": "MATCH"}]
    assert receipt["requested"] == {"refs": {"kdcube": "2026.08.19.120"}}
    assert set(receipt["local"]) == {"workdir", "port_base", "ports", "compose_project", "lease_until", "state"}
    assert receipt["local"]["compose_project"] == "all_in_one_kdcube"
    assert "port_base" not in receipt and "workdir" not in receipt
    assert receipt["config_digest"].startswith("sha256:")


@pytest.mark.parametrize("argv,command", [
    (["-q", "provision", "--instance", "kc-1", "--from", "/seed", "--refs", "kdcube=main", "--port-base", "18000"],
     "provision"),
    (["-q", "deprovision", "kc-1", "--yes"], "deprovision"),
    (["-q", "instances", "list", "--json"], "instances"),
    (["-q", "info", "--instance", "kc-1", "--json"], "info"),
])
def test_the_cli_dispatches_instance_commands_before_any_runtime_setup(monkeypatch, argv, command):
    from kdcube_cli import cli as cli_mod

    seen = []

    def fake(args, console):
        seen.append(args.command)
        return 0

    monkeypatch.setattr(life, "run_instances_command", fake)
    monkeypatch.setattr("sys.argv", ["kdcube", *argv])
    with pytest.raises(SystemExit) as raised:
        cli_mod.main()
    assert raised.value.code == 0 and seen == [command]


class _Console:
    def __init__(self):
        self.lines = []

    def print(self, line):
        self.lines.append(str(line))


def test_the_cli_entry_returns_2_on_a_refusal_and_prints_its_message(tmp_path, capsys):
    from types import SimpleNamespace

    args = SimpleNamespace(command="provision", instance="Bad Name", seed="/seed", from_export="", refs="kdcube=main",
                           port_base=18000, lease_until="", platform_path="", wait=False, timeout=1.0,
                           instances_base=str(tmp_path), json_output=True)
    assert life.run_instances_command(args, _Console()) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "instance_name_invalid"


def test_the_cli_entry_lists_and_deprovisions_without_yes(tmp_path, seed):
    from types import SimpleNamespace

    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    console = _Console()
    base = str(tmp_path / "instances")
    assert life.run_instances_command(SimpleNamespace(command="instances", instances_action="list",
                                                      instances_base=base, json_output=False), console) == 0
    assert console.lines[0].startswith("kc-1  running  port base 18000")
    report_code = life.run_instances_command(SimpleNamespace(command="deprovision", instance="kc-1", yes=False,
                                                             instances_base=base, json_output=False), console)
    assert report_code == 2 and any(line.startswith("  would remove:") for line in console.lines)
    assert (tmp_path / "instances" / "kc-1").exists()


def test_deprovision_names_the_instances_volumes_and_checks_they_went_with_the_stack(tmp_path, seed):
    """Trial 3: pgadmin's anonymous volume was removed by `compose down -v`, but the plan did not name it."""
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    stack = {"c-pgadmin": ["8f0c6c1e"], "c-proc": []}
    plan = life.deprovision("kc-1", yes=False, base=tmp_path / "instances", runner=FakeRunner(containers=stack))
    assert "remove its volume 8f0c6c1e (with the stack)" in plan["plan"]
    host = FakeRunner(containers=stack)
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    label = next(c for c in host.calls if c[:2] == ["docker", "ps"] and "working_dir=" in c[-1])[-1]
    assert label.endswith(str(paths.workdir("t1", "p1") / "repo" / "app" / "ai-app" / "deployment" / "docker"
                              / "all_in_one_kdcube"))
    assert "volume 8f0c6c1e" in report["removed"] and "kept" not in report


def test_a_volume_left_after_the_stop_is_reported_not_removed_by_hand(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    host = FakeRunner(containers={"c-pgadmin": ["8f0c6c1e"]})
    host.keep_volumes = {"8f0c6c1e"}
    report = life.deprovision("kc-1", yes=True, base=tmp_path / "instances", runner=host)
    assert report["kept"] == ["volume 8f0c6c1e (still present after the stop)"]
    assert not any(c[:3] == ["docker", "volume", "rm"] for c in host.calls)


def test_an_exited_one_shot_services_image_is_the_instances_too(tmp_path, seed):
    """Trial 5: the receipt (written for running services) missed postgres-setup's image, and deprovision left it."""
    runner = FakeRunner(images={"sha256:other"})

    def run(command):
        if command[3:4] == ["start"]:
            runner.images |= {"sha256:proc", "sha256:postgres-setup"}  # what the build makes
        return runner(command)

    life.provision(_request(tmp_path, seed), runner=run, fetch=lambda url: 0, port_probe=lambda p: True)
    _receipt(tmp_path, "sha256:proc")  # running services only
    record = inst.load_record(inst.instance_paths("kc-1", tmp_path / "instances"))
    assert record.extra["built_images"] == ["sha256:postgres-setup", "sha256:proc"]
    later = FakeRunner(images=runner.images | {"sha256:built-later-by-someone-else"})
    assert life.own_image_ids(record, later) == ["sha256:postgres-setup", "sha256:proc"]


def test_provision_again_after_a_failed_init_finishes_every_step(tmp_path, seed):
    """Review of b2cb346f0: a re-run after init_failed skipped init, the secrets and --build."""
    with pytest.raises(inst.InstanceError) as raised:
        life.provision(_request(tmp_path, seed), runner=FakeRunner(fail={"init"}), fetch=lambda url: 0,
                       port_probe=lambda p: True)
    assert raised.value.code == "init_failed"
    paths = inst.instance_paths("kc-1", tmp_path / "instances")
    assert inst.load_record(paths).state == "provisioning"
    runner = FakeRunner()
    report = life.provision(_request(tmp_path, seed), runner=runner, fetch=_ready, port_probe=lambda p: True)
    verbs = runner.verbs()
    assert "init --workdir-base" in verbs and "docker images --no-trunc" in verbs
    [start] = [c for c in runner.calls if c[3:4] == ["start"]]
    assert "--build" in start and "--no-docker-maintenance" in start
    record = inst.load_record(paths)
    assert record.state == "running" and record.extra["init_done"] is True and "secrets_placed" in record.extra
    assert report["changed"] is True


def test_provision_again_after_a_failed_start_builds_again_without_a_second_init(tmp_path, seed):
    with pytest.raises(inst.InstanceError):
        life.provision(_request(tmp_path, seed), runner=FakeRunner(fail={"start"}), fetch=lambda url: 0,
                       port_probe=lambda p: True)
    runner = FakeRunner()
    life.provision(_request(tmp_path, seed), runner=runner, fetch=_ready, port_probe=lambda p: True)
    # No second init and no second baseline: the only image read is the post-build one (built_images).
    assert "init --workdir-base" not in runner.verbs() and runner.verbs().count("docker images --no-trunc") == 1
    [start] = [c for c in runner.calls if c[3:4] == ["start"]]
    assert "--build" in start and "--no-docker-maintenance" in start
    assert inst.load_record(inst.instance_paths("kc-1", tmp_path / "instances")).state == "running"


def test_with_an_image_receipt_only_its_images_are_the_instances(tmp_path, seed):
    """Review: an image another runtime built after provision must not count as the instance's."""
    life.provision(_request(tmp_path, seed), runner=FakeRunner(images={"sha256:old"}), fetch=_ready,
                   port_probe=lambda p: True)
    _receipt(tmp_path, "sha256:aaa")
    record = inst.load_record(inst.instance_paths("kc-1", tmp_path / "instances"))
    host = FakeRunner(images={"sha256:old", "sha256:aaa", "sha256:other-runtime-later"})
    assert life.own_image_ids(record, host) == ["sha256:aaa"]


@pytest.mark.parametrize("app_state,expected_code", [("NOT_LOADED_LIVE", 0), ("UNKNOWN", 1), ("MISMATCH", 1)])
def test_an_app_not_loaded_in_the_answering_process_is_reported_not_failed(tmp_path, seed, app_state, expected_code):
    """Trial 5: every app was UNKNOWN on a ready instance, because chat-proc answers per process and loads apps
    lazily. Not loaded is reported; UNKNOWN for a loaded app, and MISMATCH, still fail."""
    paths = _with_app(tmp_path, seed)
    runner = FakeRunner(apps={"news@1": app_state})
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    [app] = receipt["running"]["apps"]
    assert code == expected_code
    if app_state == "NOT_LOADED_LIVE":
        assert app["attestation"] == "NOT_LOADED" and "pid 41" in app["reason"]
    del paths


def test_a_component_unknown_fails_the_receipt(tmp_path, seed):
    life.provision(_request(tmp_path, seed), runner=FakeRunner(), fetch=_ready, port_probe=lambda p: True)
    info = {"deployment": {"status": "MATCH", "services": [{"service": "chat-proc", "status": "UNKNOWN"}]},
            "logs_dir": "/logs"}
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=FakeRunner(info=info), fetch=_ready)
    assert code == 1


@pytest.fixture
def no_probe_wait(monkeypatch):
    monkeypatch.setattr(life, "PROBE_RETRY_SECONDS", 0.0)


def test_the_receipt_asks_for_every_app_in_one_call(tmp_path, seed):
    """Trial 6: one call per app tripped chat-proc's anonymous burst limit (10 per 60 s)."""
    workdir = _with_app(tmp_path, seed)
    (workdir / "config" / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": [
        {"id": "news@1"}, {"id": "hub@1"}, {"id": "website@1"}]}}))
    runner = FakeRunner()
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    [call] = [c for c in runner.calls if c[3:5] == ["bundle", "status"]]
    assert call[call.index("--apps") + 1] == "news@1,hub@1,website@1" and "--live" in call
    assert [app["attestation"] for app in receipt["running"]["apps"]] == ["MATCH"] * 3 and code == 0


def test_an_unavailable_probe_is_retried_once_then_fails(tmp_path, seed, no_probe_wait):
    _with_app(tmp_path, seed)
    runner = FakeRunner(apps={"news@1": "PROBE_FAIL"})
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    [app] = receipt["running"]["apps"]
    assert runner.status_calls == 2 and code == 1
    assert app["attestation"] == "PROBE_UNAVAILABLE" and "Burst limit exceeded" in app["reason"]


def test_a_probe_that_answers_on_the_retry_passes(tmp_path, seed, no_probe_wait):
    _with_app(tmp_path, seed)
    runner = FakeRunner(apps={"news@1": ["PROBE_FAIL", "MATCH"]})
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    assert runner.status_calls == 2 and code == 0 and receipt["running"]["apps"][0]["attestation"] == "MATCH"


def test_the_receipt_names_the_probe_form(tmp_path, seed):
    _with_app(tmp_path, seed)
    runner = FakeRunner()
    runner.probe = "per_app"  # a chat-proc from a platform before batched status
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    assert receipt["running"]["apps"][0]["probe"] == "per_app" and receipt["running"]["apps"][0]["probe_windows"] == 2
    assert code == 0


def _apps_workdir(tmp_path, seed, ids):
    workdir = _with_app(tmp_path, seed)
    (workdir / "config" / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": [{"id": i} for i in ids]}}))


def test_a_batched_retry_re_asks_only_the_apps_left_unanswered(tmp_path, seed, no_probe_wait):
    """Review of 4bbf64b6f: the retry re-asked every app and its answers replaced the good ones."""
    _apps_workdir(tmp_path, seed, ["news@1", "hub@1"])
    runner = FakeRunner(apps={"news@1": "MATCH", "hub@1": ["PROBE_FAIL", "MATCH"]})
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    calls = [c for c in runner.calls if c[3:5] == ["bundle", "status"]]
    assert [c[c.index("--apps") + 1] for c in calls] == ["news@1,hub@1", "hub@1"]
    assert [a["attestation"] for a in receipt["running"]["apps"]] == ["MATCH", "MATCH"] and code == 0


def test_a_per_app_round_is_never_retried_and_capped_apps_are_not_probed(tmp_path, seed, no_probe_wait):
    _apps_workdir(tmp_path, seed, ["news@1", "hub@1", "late@1"])
    runner = FakeRunner(apps={"news@1": "MATCH", "hub@1": "PROBE_FAIL_PER_APP", "late@1": "NOT_PROBED"})
    runner.probe = "per_app"
    receipt, code = life.instance_info("kc-1", base=tmp_path / "instances", runner=runner, fetch=_ready)
    assert runner.status_calls == 1 and code == 1
    states = {a["id"]: a["attestation"] for a in receipt["running"]["apps"]}
    assert states == {"news@1": "MATCH", "hub@1": "PROBE_UNAVAILABLE", "late@1": "NOT_PROBED"}
