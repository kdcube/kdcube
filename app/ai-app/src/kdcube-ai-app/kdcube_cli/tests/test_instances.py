from pathlib import Path

import pytest
import yaml

from kdcube_cli import instances as inst


def _seed_export(root: Path, *, tenant="t1", project="p1", git_app=True) -> Path:
    """A staged seed export in the shape ``kdcube config export --include-platform-descriptors`` writes."""
    staging = root / "seed-export"
    (staging / "secrets" / "connection-hub@1-0").mkdir(parents=True)
    (staging / "assembly.yaml").write_text(yaml.safe_dump({
        "context": {"tenant": tenant, "project": project},
        "ports": {"ingress": "8010", "proc": "8020", "ui": "80"},
        "platform": {"repo": "git@github.com:kdcube/kdcube.git", "ref": "2026.09.01.110"},
    }))
    item = {"id": "connection-hub@1-0", "module": "entrypoint"}
    if git_app:
        item.update({"repo": "https://example.invalid/app-ecosystem.git", "ref": "main", "subdir": "apps/hub"})
    else:
        item.update({"path": "/bundles/app-ecosystem/apps/hub"})
    (staging / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"version": "1", "items": [item]}}))
    (staging / "gateway.yaml").write_text(yaml.safe_dump({"gateway": {}}))
    (staging / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"llm": {"openai_key": "value-a"}}}))
    (staging / "bundles.secrets.yaml").write_text(yaml.safe_dump({"bundles": {"items": []}}))
    (staging / "secrets" / "connection-hub@1-0" / "signing_secret.json").write_text('{"value": "value-b"}')
    return staging


@pytest.mark.parametrize("name", ["kc-7f3a", "a", "fold-baseline-1", "x" * 40])
def test_valid_instance_names(name):
    assert inst.validate_instance_name(name) == name


@pytest.mark.parametrize("name", ["", "-lead", "Upper", "under_score", "x" * 41, "a/b", "a..b"])
def test_invalid_instance_names_are_refused(name):
    with pytest.raises(inst.InstanceError) as raised:
        inst.validate_instance_name(name)
    assert raised.value.code == "instance_name_invalid"


def test_instance_paths_keep_the_tenant_project_workdir_contract(tmp_path):
    paths = inst.instance_paths("kc-7f3a", base=tmp_path)
    assert paths.root == tmp_path.resolve() / "kc-7f3a"
    assert paths.record.name == "instance.json"
    assert paths.workdir("t1", "p1").name == "t1__p1"


def test_ports_derive_from_one_base():
    assert inst.derive_ports(18000) == {"ui": 18000, "ui_ssl": 18001, "ingress": 18010, "proc": 18020,
                                        "metrics": 18090, "postgres": 18032, "clamav": 18033, "pgadmin": 18050,
                                        "redis": 18079}


def test_two_bases_100_apart_never_share_a_port():
    first, second = inst.derive_ports(18000), inst.derive_ports(18100)
    assert not set(first.values()) & set(second.values())
    # Nor do they land on an existing runtime's default ports.
    assert not ({80, 443, 8010, 8020, 8090, 5432, 6379, 3310, 5050} & (set(first.values()) | set(second.values())))


@pytest.mark.parametrize("base", [80, 70000, "abc", None])
def test_a_port_base_out_of_range_is_refused(base):
    with pytest.raises(inst.InstanceError) as raised:
        inst.derive_ports(base)
    assert raised.value.code == "port_base_invalid"


def test_taken_ports_names_every_derived_port_the_infrastructure_ones_included():
    busy = {18010, 18032}
    taken = inst.taken_ports(inst.derive_ports(18000), probe=lambda port: port not in busy)
    assert taken == [("ingress", 18010), ("postgres", 18032)]
    with pytest.raises(inst.InstanceError) as raised:
        inst.refuse_taken_ports(inst.derive_ports(18000), probe=lambda port: port not in busy)
    assert raised.value.code == "ports_taken"
    assert "postgres 18032" in raised.value.message and "ingress 18010" in raised.value.message
    # An existing runtime's default infrastructure ports are no longer checked: an instance does not bind them.
    assert inst.taken_ports(inst.derive_ports(18000), probe=lambda port: port not in {5432, 6379, 3310, 5050}) == []


def test_free_ports_pass():
    inst.refuse_taken_ports(inst.derive_ports(18000), probe=lambda port: True)


def test_refs_name_the_platform():
    assert inst.parse_refs("kdcube=fix/x, connection-hub@1-0=main") == {"kdcube": "fix/x",
                                                                       "connection-hub@1-0": "main"}
    for raw in ("connection-hub@1-0=main", "kdcube", "kdcube=", "=x"):
        with pytest.raises(inst.InstanceError) as raised:
            inst.parse_refs(raw)
        assert raised.value.code == "refs_invalid"


def test_overrides_write_ports_and_refs_and_nothing_else(tmp_path):
    staging = _seed_export(tmp_path)
    before_gateway = (staging / "gateway.yaml").read_text()
    inst.apply_overrides(staging, ports=inst.derive_ports(18000),
                         refs={"kdcube": "fix/x", "connection-hub@1-0": "abc123"})
    assembly = yaml.safe_load((staging / "assembly.yaml").read_text())
    # ui / ui_ssl are host-only; ingress / proc / metrics are the in-container listen ports, pinned to the compose
    # container side, with their host side as <name>_host.
    assert assembly["ports"]["ui"] == "18000" and assembly["ports"]["ui_ssl"] == "18001"
    assert (assembly["ports"]["ingress"], assembly["ports"]["proc"], assembly["ports"]["metrics"]) == \
        ("8010", "8020", "8090")
    assert (assembly["ports"]["ingress_host"], assembly["ports"]["proc_host"], assembly["ports"]["metrics_host"]) == \
        ("18010", "18020", "18090")
    assert assembly["platform"] == {"repo": "git@github.com:kdcube/kdcube.git", "ref": "fix/x"}
    assert assembly["context"] == {"tenant": "t1", "project": "p1"}
    [item] = yaml.safe_load((staging / "bundles.yaml").read_text())["bundles"]["items"]
    assert item["ref"] == "abc123" and item["subdir"] == "apps/hub"
    assert (staging / "gateway.yaml").read_text() == before_gateway


def test_overrides_write_the_infrastructure_host_ports_and_the_exec_image_tag(tmp_path):
    staging = _seed_export(tmp_path)
    inst.apply_overrides(staging, ports=inst.derive_ports(18000), refs={"kdcube": "fix/x"},
                         image_tag="git-0123456789ab")
    assembly = yaml.safe_load((staging / "assembly.yaml").read_text())
    assert {key: assembly["ports"][key] for key in ("postgres", "redis", "clamav", "pgadmin")} == \
        {"postgres": "18032", "redis": "18079", "clamav": "18033", "pgadmin": "18050"}
    assert assembly["platform"]["services"]["proc"]["exec"]["py_code_exec_image"] == "py-code-exec:git-0123456789ab"
    assert assembly["platform"]["ref"] == "fix/x"


def test_a_ref_for_a_local_path_app_or_an_unknown_app_is_refused(tmp_path):
    staging = _seed_export(tmp_path, git_app=False)
    with pytest.raises(inst.InstanceError) as raised:
        inst.apply_overrides(staging, ports={}, refs={"kdcube": "main", "connection-hub@1-0": "x"})
    assert raised.value.code == "app_ref_needs_git_app"
    with pytest.raises(inst.InstanceError) as raised:
        inst.apply_overrides(staging, ports={}, refs={"kdcube": "main", "news@1": "x"})
    assert raised.value.code == "app_not_in_seed"


def test_the_seed_context_comes_from_its_assembly(tmp_path):
    assert inst.seed_context(_seed_export(tmp_path)) == ("t1", "p1")
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "assembly.yaml").write_text("context: {}\n")
    with pytest.raises(inst.InstanceError) as raised:
        inst.seed_context(empty)
    assert raised.value.code == "seed_context_missing"


def test_a_managed_infra_seed_is_refused(tmp_path):
    seed = tmp_path / "seed"
    (seed / "config").mkdir(parents=True)
    (seed / "config" / ".env").write_text("KDCUBE_COMPOSE_MODE=custom-ui-managed-infra\n")
    with pytest.raises(inst.InstanceError) as raised:
        inst.refuse_non_all_in_one(seed)
    assert raised.value.code == "seed_not_all_in_one"
    (seed / "config" / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-one\n")
    inst.refuse_non_all_in_one(seed)
    (seed / "config" / ".env").write_text("KDCUBE_COMPOSE_MODE=all-in-onee\n")  # an allow-list, not a deny-list
    with pytest.raises(inst.InstanceError):
        inst.refuse_non_all_in_one(seed)


def test_the_fingerprint_counts_secret_names_not_values(tmp_path):
    staging = _seed_export(tmp_path)
    first = inst.inputs_fingerprint(staging)
    assert inst.inputs_fingerprint(staging) == first

    # A changed secret value does not change it.
    (staging / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"llm": {"openai_key": "value-z"}}}))
    (staging / "secrets" / "connection-hub@1-0" / "signing_secret.json").write_text('{"value": "value-y"}')
    assert inst.inputs_fingerprint(staging) == first

    # A new secret name does.
    (staging / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"llm": {"openai_key": "v", "other": "w"}}}))
    second = inst.inputs_fingerprint(staging)
    assert second != first

    # A descriptor change does.
    inst.apply_overrides(staging, ports=inst.derive_ports(19000), refs={"kdcube": "main"})
    assert inst.inputs_fingerprint(staging) != second


def test_records_round_trip_and_list(tmp_path):
    paths = inst.instance_paths("kc-1", base=tmp_path)
    record = inst.InstanceRecord(name="kc-1", seed="/seed", inputs_fingerprint="f", tenant="t1", project="p1",
                                 workdir=str(paths.workdir("t1", "p1")), port_base=18000,
                                 ports=inst.derive_ports(18000), refs={"kdcube": "main"}, lease_until="2026-12-02T23:00Z")
    inst.save_record(paths, record)
    assert inst.load_record(paths) == record
    (tmp_path / "not-an-instance").mkdir()
    (tmp_path / "Upper").mkdir()
    assert [item.name for item in inst.list_records(tmp_path)] == ["kc-1"]
    assert inst.load_record(inst.instance_paths("absent", base=tmp_path)) is None


def test_an_unknown_record_schema_is_refused(tmp_path):
    paths = inst.instance_paths("kc-2", base=tmp_path)
    paths.root.mkdir(parents=True)
    paths.record.write_text('{"schema": "other"}')
    with pytest.raises(inst.InstanceError) as raised:
        inst.load_record(paths)
    assert raised.value.code == "instance_record_invalid"


def _config_dir(root: Path, *, host="demo.example.com", port="8010", path="/srv/a", secret="v1", extra="x") -> Path:
    root.mkdir(parents=True)
    (root / "secrets" / "app@1").mkdir(parents=True)
    (root / "assembly.yaml").write_text(yaml.safe_dump({
        "context": {"tenant": "t1", "project": "p1"}, "domain": host, "ports": {"ingress": port},
        "paths": {"host_bundles_path": path}, "cors": {"allow_origins": [f"https://{host}"]},
        "platform": {"ref": "2026.08.19.120"}, "auth": {"type": "bundle", "extra": extra}}))
    (root / "bundles.yaml").write_text(yaml.safe_dump({"bundles": {"items": [
        {"id": "app@1", "repo": "https://github.com/x/y.git", "ref": "main", "subdir": "src/app",
         "config": {"public_base_url": f"https://{host}:443/app", "local": f"{path}/data"}}]}}))
    (root / "secrets.yaml").write_text(yaml.safe_dump({"platform": {"key": secret}}))
    (root / "secrets" / "app@1" / "token.json").write_text(f'{{"value": "{secret}"}}')
    return root


def test_the_config_digest_ignores_host_ports_paths_refs_and_secret_values(tmp_path):
    first = inst.config_digest(_config_dir(tmp_path / "a"))
    assert first.startswith("sha256:")
    other_host = inst.config_digest(_config_dir(tmp_path / "b", host="new.example.org", port="18010",
                                                path="/home/lena/w", secret="v2"))
    assert other_host == first


def test_the_config_digest_changes_with_the_configuration(tmp_path):
    first = inst.config_digest(_config_dir(tmp_path / "a"))
    assert inst.config_digest(_config_dir(tmp_path / "b", extra="y")) != first
    root = _config_dir(tmp_path / "c")
    (root / "secrets" / "app@1" / "another.json").write_text('{"value": "z"}')
    assert inst.config_digest(root) != first


COMPOSE = Path(__file__).resolve().parents[4] / "deployment" / "docker" / "all_in_one_kdcube" / "docker-compose.yaml"


def _interpolate(text: str, env: dict) -> str:
    """Compose's ${VAR:-default} interpolation, nested defaults included, for the variables a test sets."""
    import re
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^${}]*|\$\{[^}]*\}))?\}")
    while True:
        new = pattern.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), text)
        if new == text:
            return new
        text = new


def test_the_port_base_moves_only_host_ports_and_the_containers_still_listen_where_compose_maps(tmp_path):
    """Trial 4: the services listened on 18010/18020 inside while compose mapped host 18010 to container 8010."""
    staging = _seed_export(tmp_path)
    ports = inst.derive_ports(18000)
    inst.apply_overrides(staging, ports=ports, refs={"kdcube": "main"})
    assembly_ports = yaml.safe_load((staging / "assembly.yaml").read_text())["ports"]
    env = {**_installer_env(assembly_ports), "KDCUBE_UI_PORT": assembly_ports["ui"]}
    services = yaml.safe_load(COMPOSE.read_text())["services"]

    def mapping(service):
        [entry] = services[service]["ports"]
        parts = _interpolate(entry, env).split(":")
        return int(parts[-2]), int(parts[-1])  # host, container

    for service, port_key in (("chat-ingress", "ingress"), ("chat-proc", "proc"), ("metrics", "metrics")):
        host, container = mapping(service)
        assert host == ports[port_key], service                       # the host side moved
        assert container == int(assembly_ports[port_key]), service    # the service listens where compose maps
    assert mapping("web-proxy") == (ports["ui"], 80)
    assert "127.0.0.1:8020/" in " ".join(services["chat-proc"]["healthcheck"]["test"])


def _installer_env(ports_block: dict, env_text: str = "") -> dict:
    """What the installer's port step writes into config/.env from assembly ports (init and config apply)."""
    import tempfile
    from kdcube_cli import installer
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / ".env"
        path.write_text(env_text)
        env = installer.load_env_file(path)
        installer.apply_service_host_ports(env, ports_block)
        return {key: value for key, (_, value) in env.entries.items()}


def test_config_apply_then_refresh_keep_the_instance_host_ports(tmp_path):
    """Review of d9954abcd: config apply re-ran the installer's port step from ports.ingress (now 8010) and moved
    the instance back to the default host ports."""
    staging = _seed_export(tmp_path)
    inst.apply_overrides(staging, ports=inst.derive_ports(18000), refs={"kdcube": "main"})
    ports_block = dict(yaml.safe_load((staging / "assembly.yaml").read_text())["ports"])
    first = _installer_env(ports_block)                                   # init
    again = _installer_env(ports_block, "CHAT_APP_PORT=8010\n")          # config apply over an existing .env
    for env in (first, again):
        assert (env["CHAT_APP_PORT"], env["CHAT_PROCESSOR_PORT"], env["METRICS_PORT"]) == ("18010", "18020", "18090")
    assert (ports_block["ingress"], ports_block["ingress_host"]) == ("8010", "18010")  # the listen port never moves


def test_without_host_keys_the_installer_behaves_as_before():
    ports_block = {"ingress": "9010", "proc": "9020"}
    env = _installer_env(ports_block)
    assert (env["CHAT_APP_PORT"], env["CHAT_PROCESSOR_PORT"], env["METRICS_PORT"]) == ("9010", "9020", "8090")
    assert ports_block == {"ingress": "9010", "proc": "9020", "metrics": "8090"}
