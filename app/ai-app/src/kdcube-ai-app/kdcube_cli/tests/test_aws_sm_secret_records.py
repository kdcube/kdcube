"""The CLI's AWS document helpers treat a secret record (``_secret: v1``) as one leaf, as the provider does."""
from __future__ import annotations

import pytest

from kdcube_cli import aws_sm_secrets as sm


def _record(value: str, **meta) -> dict:
    return {"_secret": "v1", "value": value, **meta}


def test_a_read_returns_the_records_value_and_nothing_beneath_it() -> None:
    doc = {"group": {"token": _record("v", description="d")}}
    assert sm.get_nested(doc, "group.token") == "v"
    assert sm.get_nested(doc, "group.token.value") is None


def test_a_write_keeps_the_records_metadata() -> None:
    doc = {"token": _record("old", description="d", labels=["a"])}
    sm.set_nested(doc, "token", "new")
    assert doc["token"]["value"] == "new"
    assert doc["token"]["description"] == "d" and doc["token"]["labels"] == ["a"]
    assert "updated_at" in doc["token"]


def test_a_write_beneath_a_record_is_refused_and_changes_nothing() -> None:
    doc = {"token": _record("kept")}
    with pytest.raises(sm.AwsSecretsError, match="secret_key_beneath_record"):
        sm.set_nested(doc, "token.inner", "x")
    assert doc == {"token": _record("kept")}


def test_an_invalid_record_is_refused_never_read_as_text() -> None:
    with pytest.raises(sm.AwsSecretsError):
        sm.get_nested({"token": {"_secret": "v2", "value": "x"}}, "token")


def test_status_compares_a_records_value_and_refuses_beneath_it() -> None:
    key = "bundles.app@1.secrets.token"
    doc = {"token": _record("same")}
    assert sm._status(doc, key, "same") == sm.STATUS_EQUAL
    assert sm._status(doc, key, "other") == sm.STATUS_DIFFERENT
    with pytest.raises(sm.AwsSecretsError):
        sm._status(doc, "bundles.app@1.secrets.token.inner", "x")


def test_the_aggregate_keeps_a_record_whole() -> None:
    record = _record("v", description="")
    assert sm._clean({"token": record, "empty": ""}) == {"token": record}
    assert sm._clean({"token": _record("")}) == {}
