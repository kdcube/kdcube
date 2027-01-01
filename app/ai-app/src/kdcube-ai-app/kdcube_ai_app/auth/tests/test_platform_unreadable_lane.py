"""An unreadable bundle login lane must leave the upstream verifier disabled."""

from types import SimpleNamespace

import pytest
from kdcube_ai_app.apps.middleware.platform_auth import create_platform_auth_manager
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle import BundleSessionAuthManager, BundleSessionAuthority, sessions
from kdcube_ai_app.auth.implementations import multi_cognito
from kdcube_ai_app.auth.tests.test_bundle_sessions import FakeRedis


@pytest.mark.asyncio
async def test_unreadable_lane_keeps_only_the_platform_session_verifier(monkeypatch):
    def unreadable():
        raise OSError('synthetic registry read failure')

    def no_upstream_verifier(*args, **kwargs):
        pytest.fail('A bundle lane with unavailable settings instantiated an upstream verifier')

    settings = SimpleNamespace(
        AUTH_PROVIDER='',
        AUTH=SimpleNamespace(COGNITO_TRUSTED_PROVIDERS=[SimpleNamespace()]),
        plain=lambda path, default=None: 'bundle' if path == 'auth.type' else default,
        connection_hub_platform_auth_config=unreadable,
    )
    authority = BundleSessionAuthority(tenant='review', project='unreadable', redis=FakeRedis(), secret='fixture')
    monkeypatch.setattr(sessions, 'get_bundle_session_authority', lambda: authority)
    monkeypatch.setattr(multi_cognito, 'MultiCognitoAuthManager', no_upstream_verifier)
    manager = create_platform_auth_manager(settings=settings)
    assert type(manager) is BundleSessionAuthManager
    with pytest.raises(AuthenticationError):
        await manager.authenticate_with_both('fixture-upstream-credential', None)
