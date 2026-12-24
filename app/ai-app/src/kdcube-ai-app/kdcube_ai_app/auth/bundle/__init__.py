# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""Bundle-owned platform session auth helpers."""

from kdcube_ai_app.auth.bundle.session_issuance import BoundIssuance, IssuanceContext
from kdcube_ai_app.auth.bundle.sessions import (
    BUNDLE_SESSION_SECRET_KEY,
    SESSION_TOKEN_PREFIX,
    SESSION_TOKEN_SCHEMA,
    BundleSessionAuthManager,
    SessionOrTokenAuthManager,
    BundleSessionError,
    BundleSessionExpired,
    BundleSessionGrant,
    BundleSessionInvalid,
    BundleSessionUser,
    BundleSessionUserRemoved,
    BundleSessionVerification,
    BundleSessionAuthority,
    delete_bundle_session_user,
    get_bundle_session_authority,
    invalidate_bundle_session_user,
    login_bundle_session,
    login_or_register_bundle_session,
    logout_bundle_session,
    register_bundle_session_user,
    validate_bundle_session_token,
)

__all__ = [
    "BoundIssuance",
    "IssuanceContext",
    "BUNDLE_SESSION_SECRET_KEY",
    "SESSION_TOKEN_PREFIX",
    "SESSION_TOKEN_SCHEMA",
    "BundleSessionAuthManager",
    "SessionOrTokenAuthManager",
    "BundleSessionAuthority",
    "BundleSessionError",
    "BundleSessionExpired",
    "BundleSessionGrant",
    "BundleSessionInvalid",
    "BundleSessionUser",
    "BundleSessionUserRemoved",
    "BundleSessionVerification",
    "delete_bundle_session_user",
    "get_bundle_session_authority",
    "invalidate_bundle_session_user",
    "login_bundle_session",
    "login_or_register_bundle_session",
    "logout_bundle_session",
    "register_bundle_session_user",
    "validate_bundle_session_token",
]
