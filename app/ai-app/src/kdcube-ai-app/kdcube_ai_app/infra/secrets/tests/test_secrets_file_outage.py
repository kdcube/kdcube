"""A secrets file whose store does not answer is not an empty secrets file."""
import pytest

import kdcube_ai_app.storage.storage as storage
from kdcube_ai_app.infra.secrets.manager import SecretsManagerError, _load_yaml_mapping_from_storage


def test_an_outage_is_not_read_as_no_secrets(tmp_path, monkeypatch):
    uri = f"file://{tmp_path}/secrets.yaml"
    assert _load_yaml_mapping_from_storage(uri, missing_ok=True) == {}

    def unavailable(self, path):
        raise storage.StorageUnavailableError(path, retryable=True, code="SlowDown")

    monkeypatch.setattr(storage.LocalFileSystemBackend, "exists", unavailable)
    with pytest.raises(SecretsManagerError):
        _load_yaml_mapping_from_storage(uri, missing_ok=True)
