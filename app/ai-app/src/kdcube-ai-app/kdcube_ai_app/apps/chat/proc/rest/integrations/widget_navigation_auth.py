# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Elena Viter

from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import Response

from kdcube_ai_app.auth.AuthManager import HTTP_401_UNAUTHORIZED, RequireUser
from kdcube_ai_app.auth.http_refusals import refusal_for_caller
from kdcube_ai_app.auth.sessions import UserSession
from kdcube_ai_app.apps.chat.proc.rest.integrations.browser_navigation_auth import (
    enforce_platform_session_user,
    is_browser_html_navigation,
    platform_sign_in_redirect,
)


def enforce_protected_widget_user(
    request: Request,
    session: UserSession,
) -> Response | None:
    """Require a platform user, with login continuation for browser documents."""

    try:
        sign_in = enforce_platform_session_user(request, session)
    except HTTPException as exc:
        # Preserve the protected widget route's existing JSON denial status.
        raise refusal_for_caller(session, 403, exc.detail) from exc
    if sign_in is not None:
        return sign_in

    validation_error = RequireUser().validate_requirement(session)
    if validation_error is None:
        return None

    if (
        validation_error.code == HTTP_401_UNAUTHORIZED
        and is_browser_html_navigation(request)
    ):
        return platform_sign_in_redirect(request)

    # Preserve the protected widget route's existing JSON denial status. The
    # gateway currently presents requirement failures as authorization errors.
    raise refusal_for_caller(session, 403, validation_error.message)
