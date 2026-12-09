"""The admin secret endpoints read a secret record (``_secret: v1``) in a request as one key with its value."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from kdcube_ai_app.apps.chat.proc.rest.integrations import integrations


def test_a_record_in_a_set_request_is_one_key_with_its_value() -> None:
    flat: dict[str, str] = {}
    payload = {"token": {"_secret": "v1", "value": "v", "description": "d"}, "plain": "p"}
    integrations._flatten_secrets("bundles.app.secrets", payload, flat)
    assert flat == {"bundles.app.secrets.token": "v", "bundles.app.secrets.plain": "p"}


def test_a_malformed_record_is_refused_naming_only_its_key() -> None:
    with pytest.raises(HTTPException) as caught:
        integrations._flatten_secrets("bundles.app.secrets", {"token": {"_secret": "v2", "value": "hidden"}}, {})
    assert caught.value.status_code == 400
    assert "bundles.app.secrets.token" in caught.value.detail and "hidden" not in caught.value.detail


def test_a_record_in_a_clear_request_is_one_key() -> None:
    keys: set[str] = set()
    integrations._flatten_secret_keys("bundles.app.secrets", {"token": {"_secret": "v1", "value": ""}}, keys)
    assert keys == {"bundles.app.secrets.token"}
