# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
"""Secret records (``_secret: v1``): one leaf for readers and writers, in the SDK and in the host CLI's copy."""
from __future__ import annotations

import copy
import importlib

import pytest

from kdcube_ai_app.infra.secrets import records as sdk_records

try:  # the host CLI keeps its own copy, because it does not import the SDK
    cli_records = importlib.import_module("kdcube_cli.secret_records")
except ModuleNotFoundError:  # pragma: no cover - the CLI source is not on this interpreter's path
    cli_records = None

IMPLEMENTATIONS = [pytest.param(sdk_records, id="sdk")] + (
    [pytest.param(cli_records, id="cli")] if cli_records is not None else [])

RECORD = {"_secret": "v1", "value": "synthetic-cookie", "description": "YouTube cookie for the fetcher"}


def _doc():
    return {"youtube": {"cookie": copy.deepcopy(RECORD), "plain": "synthetic-plain"},
            "legacy": {"value": "synthetic-legacy"}}


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_a_record_reads_as_its_value_and_nothing_lies_beneath_it(impl):
    doc = _doc()
    assert impl.resolve(doc, "youtube.cookie") == "synthetic-cookie"
    assert impl.resolve(doc, "youtube.cookie.description") is None
    assert impl.resolve(doc, "youtube.cookie.value") is None
    assert impl.resolve(doc, "youtube.plain") == "synthetic-plain"
    # an unmarked mapping keeps its old meaning: a namespace with a key named "value"
    assert impl.resolve(doc, "legacy.value") == "synthetic-legacy"
    assert impl.resolve(doc, "missing.key") is None


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_flattening_counts_a_record_as_one_key(impl):
    out: dict[str, str] = {}
    impl.flatten("platform", _doc(), out)
    assert out == {"platform.youtube.cookie": "synthetic-cookie", "platform.youtube.plain": "synthetic-plain",
                   "platform.legacy.value": "synthetic-legacy"}


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_a_value_only_write_keeps_the_description(impl):
    doc = _doc()
    impl.set_value(doc, "youtube.cookie", "synthetic-new")
    record = doc["youtube"]["cookie"]
    assert record["_secret"] == "v1" and record["value"] == "synthetic-new"
    assert record["description"] == "YouTube cookie for the fetcher"
    assert record["updated_at"]
    impl.set_value(doc, "youtube.plain", "synthetic-plain-2")
    assert doc["youtube"]["plain"] == "synthetic-plain-2"


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_a_write_or_delete_beneath_a_record_is_refused_and_changes_nothing(impl):
    doc = _doc()
    before = copy.deepcopy(doc)
    with pytest.raises(impl.SecretRecordError, match="secret_key_beneath_record"):
        impl.set_value(doc, "youtube.cookie.extra", "synthetic-x")
    with pytest.raises(impl.SecretRecordError, match="secret_key_beneath_record"):
        impl.delete(doc, "youtube.cookie.description")
    assert doc == before


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_a_delete_removes_a_record_whole_and_prunes_empty_namespaces(impl):
    doc = {"youtube": {"cookie": copy.deepcopy(RECORD)}, "other": "synthetic-o"}
    impl.delete(doc, "youtube.cookie")
    assert doc == {"other": "synthetic-o"}


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_a_malformed_or_newer_record_is_refused_never_read_as_text(impl):
    for bad in ({"_secret": "v2", "value": "x"}, {"_secret": "v1"}, {"_secret": "v1", "value": 3},
                {"_secret": "v1", "value": "x", "child": "y"}):
        doc = {"k": bad}
        with pytest.raises(impl.SecretRecordError, match="secret_record_invalid"):
            impl.resolve(doc, "k")
        with pytest.raises(impl.SecretRecordError, match="secret_record_invalid"):
            impl.flatten("", doc, {})
        with pytest.raises(impl.SecretRecordError, match="secret_record_invalid"):
            impl.set_value(doc, "k", "synthetic-new")


@pytest.mark.parametrize("impl", IMPLEMENTATIONS)
def test_per_secret_file_records_take_metadata_and_a_value_only_write_keeps_it(impl):
    assert impl.read_file_record({"value": "v"}, max_value_bytes=16) == "v"
    assert impl.read_file_record({"value": "v", "description": "d", "labels": {"a": "b"}},
                                 max_value_bytes=16) == "v"
    for bad in ({"value": "v", "other": 1}, {"description": "d"}, {"value": 1}, {"value": "x" * 17}):
        with pytest.raises(impl.SecretRecordError):
            impl.read_file_record(bad, max_value_bytes=16)
    assert impl.file_record_for_write("new", None) == {"value": "new"}
    assert impl.file_record_for_write("new", {"value": "old"}) == {"value": "new"}
    kept = impl.file_record_for_write("new", {"value": "old", "description": "d"})
    assert kept["value"] == "new" and kept["description"] == "d" and kept["updated_at"]


def test_the_cli_copy_states_the_same_rules():
    if cli_records is None:
        pytest.skip("the host CLI source is not importable here")
    for name in ("RECORD_MARKER", "RECORD_VERSION", "METADATA_FIELDS", "RECORD_FIELDS", "FILE_RECORD_FIELDS",
                 "BENEATH_RECORD", "RECORD_INVALID"):
        assert getattr(cli_records, name) == getattr(sdk_records, name), name


def test_the_global_secrets_descriptor_reads_a_record_as_its_value(tmp_path, monkeypatch):
    """W203: config's secret lookups (_load_global_secret_plain) treat a record as one leaf."""
    from kdcube_ai_app.apps.chat.sdk import config_scopes

    path = tmp_path / "secrets.yaml"
    path.write_text(
        "secrets:\n"
        "  services:\n"
        "    postgres:\n"
        "      password: {_secret: v1, value: pg-value, description: db}\n"
        "    redis:\n"
        "      password: plain-value\n"
        "    broken: {_secret: v2, value: x}\n"
    )
    monkeypatch.setenv("GLOBAL_SECRETS_YAML", str(path))
    monkeypatch.setattr(config_scopes, "_descriptor_path", lambda **_: path)
    assert config_scopes._load_global_secret_plain("services.postgres.password") == "pg-value"
    assert config_scopes._load_global_secret_plain("services.postgres.password.value") is None
    assert config_scopes._load_global_secret_plain("services.redis.password") == "plain-value"
    assert config_scopes._load_global_secret_plain("services.broken") is None
