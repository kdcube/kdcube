"""Every CLI path that walks a secrets descriptor treats a secret record (``_secret: v1``) as one leaf:
its value is read, written, moved and exported whole, and nothing is read or written beneath it."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kdcube_cli import installer, runtime_secrets_export, secret_records, secrets_migration, secrets_namespace
from kdcube_cli import cli as cli_mod
from kdcube_cli.management import secret_descriptors
from kdcube_cli.management.errors import ManagementCliError


def _record(value: str, **meta) -> dict:
    return {"_secret": "v1", "value": value, **meta}


# The installer's nested helpers serve every descriptor; records change nothing for plain documents.

def test_the_installer_reads_a_records_value_and_nothing_beneath_it() -> None:
    doc = {"a": {"token": _record("v", description="d")}, "plain": {"x": 1}}
    assert installer._get_nested(doc, "a", "token") == "v"
    assert installer._get_nested(doc, "a", "token", "value") is None
    assert installer._has_nested(doc, "a", "token") is True
    assert installer._has_nested(doc, "a", "token", "value") is False
    assert installer._get_nested(doc, "plain", "x") == 1


def test_the_installer_writes_a_records_value_and_keeps_its_metadata() -> None:
    doc = {"token": _record("old", description="d")}
    installer._set_nested(doc, ["token"], "new")
    assert doc["token"]["value"] == "new" and doc["token"]["description"] == "d"
    assert doc["token"]["_secret"] == "v1" and "updated_at" in doc["token"]


def test_the_installer_refuses_a_write_or_delete_beneath_a_record() -> None:
    doc = {"token": _record("kept")}
    with pytest.raises(secret_records.SecretRecordError):
        installer._set_nested(doc, ["token", "inner"], "x")
    with pytest.raises(secret_records.SecretRecordError):
        installer._delete_nested(doc, ["token", "value"])
    assert doc == {"token": _record("kept")}
    installer._delete_nested(doc, ["token"])
    assert doc == {}


def test_a_generated_secret_stored_as_a_record_is_kept(tmp_path: Path) -> None:
    secrets_doc = {"platform": {"services": {
        "federated_token": {"secret": _record("kept-federated", description="d")},
        "session_token": {"secret": _record("kept-session")},
    }}}
    (tmp_path / "secrets.yaml").write_text(yaml.safe_dump(secrets_doc))
    assert installer.ensure_generated_runtime_secrets(tmp_path) == {}
    assert yaml.safe_load((tmp_path / "secrets.yaml").read_text()) == secrets_doc


def test_the_cli_key_check_sees_nothing_beneath_a_record() -> None:
    doc = {"token": _record("v")}
    assert cli_mod._nested_key_exists(doc, ["token"]) is True
    assert cli_mod._nested_key_exists(doc, ["token", "value"]) is False


# Import, migration and namespace moves.

def test_an_import_descriptor_reads_a_record_as_its_value() -> None:
    out: dict[str, str] = {}
    secret_descriptors._flatten_values("bundles.app", {"token": _record("v", labels=["x"])}, out)
    assert out == {"bundles.app.token": "v"}
    with pytest.raises(ManagementCliError):
        secret_descriptors._flatten_values("bundles.app", {"token": {"_secret": "v2", "value": "v"}}, {})


def test_the_host_vault_migration_moves_a_records_value() -> None:
    values: dict[str, str] = {}
    skipped = secrets_migration._flatten("platform", {"token": _record("v")}, values, is_placeholder=lambda _: False)
    assert (skipped, values) == (0, {"platform.token": "v"})
    with pytest.raises(secrets_migration.HostVaultStageError):
        secrets_migration._flatten("p", {"t": {"_secret": "v1"}}, {}, is_placeholder=lambda _: False)


def test_the_namespace_migration_moves_a_record_whole() -> None:
    destination: dict = {}
    conflicts: list[str] = []
    record = _record("v", description="d")
    assert secrets_namespace._merge(destination, "token", record, identity="token", conflicts=conflicts) == (1, 0)
    assert destination == {"token": record}
    assert secrets_namespace._merge(destination, "token", dict(record), identity="token", conflicts=conflicts) == (0, 1)
    secrets_namespace._merge(destination, "token", _record("other"), identity="token", conflicts=conflicts)
    assert conflicts == ["token"] and destination["token"] == record


# Export.

def test_the_export_keeps_a_yaml_record_and_takes_the_folder_value() -> None:
    document = {"bundles": {"version": "1", "items": [
        {"id": "app", "secrets": {"token": _record("old", description="d"), "plain": "p"}},
    ]}}
    merged = runtime_secrets_export.merge_app_secrets(document, {"app": {"token": "new", "other": "o"}})
    secrets = merged["bundles"]["items"][0]["secrets"]
    assert secrets["token"]["value"] == "new" and secrets["token"]["description"] == "d"
    assert secrets["plain"] == "p" and secrets["other"] == "o"


def test_the_export_refuses_a_key_beneath_a_record() -> None:
    with pytest.raises(runtime_secrets_export.RuntimeSecretsExportError):
        runtime_secrets_export.nest_values({"token": _record("v"), "token.inner": "x"}, where="application app")


def test_the_installer_refusals_name_the_key_and_what_is_wrong() -> None:
    with pytest.raises(secret_records.SecretRecordError, match=r"secret_key_beneath_record: token\.inner"):
        installer._set_nested({"token": _record("v")}, ["token", "inner"], "x")
    with pytest.raises(secret_records.SecretRecordError, match=r"secret_record_value_not_text: token"):
        installer._set_nested({"token": _record("v")}, ["token"], {"a": "b"})
    with pytest.raises(secret_records.SecretRecordError, match=r"secret_record_invalid: token"):
        installer._set_nested({"token": {"_secret": "v1", "value": "v", "typo": "x"}}, ["token"], "new")


def test_one_malformed_record_does_not_hide_the_rest_of_the_document() -> None:
    out: dict[str, str] = {}
    invalid: list[str] = []
    document = {"a": _record("ok"), "b": {"_secret": "v1", "value": "x", "descripton": "typo"}, "c": "plain"}
    secret_records.flatten("", document, out, invalid=invalid)
    assert out == {"a": "ok", "c": "plain"} and invalid == ["b"]
    with pytest.raises(secret_records.SecretRecordError, match=r"secret_record_invalid: b"):
        secret_records.flatten("", document, {})
