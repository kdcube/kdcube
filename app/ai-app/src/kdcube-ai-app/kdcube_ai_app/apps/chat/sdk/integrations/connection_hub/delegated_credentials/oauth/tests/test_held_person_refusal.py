# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What an agent hears whose person may not use the deployment now: try again later, never that its access ended."""

import json

from kdcube_ai_app.apps.chat.sdk.integrations.connection_hub.delegated_credentials.oauth.surface_guard import (
    _live_grant_refusal,
)


def test_a_held_person_is_a_wait_and_not_an_end():
    response = _live_grant_refusal("grantor_held")
    assert response.status_code == 503 and response.headers["retry-after"] == "300"
    said = json.loads(response.body)
    assert said["error"] == "temporarily_unavailable" and said["reason"] == "grantor_held"
    assert "revoked" not in said["error_description"]
