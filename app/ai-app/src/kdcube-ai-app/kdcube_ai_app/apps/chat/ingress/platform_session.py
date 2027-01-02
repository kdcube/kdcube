# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform's browser sign-in routes: the only place FastAPI meets the
server-held browser session.

    GET /api/platform/session/login?next=<same-origin path>
        starts a one-time login attempt, sets the attempt cookie, redirects
        the browser to the authenticator (Cognito's hosted UI, any OIDC issuer).
    GET /api/platform/session/callback?code=&state=
        completes the attempt: code exchange, ID-token verification, the
        platform user record, the session cookie; redirects to the validated
        ``next``. A failed sign-in answers a small page with the reason and
        a link to try again, never a stack.
    GET /api/platform/session/signed-out
        the identity provider's post-logout target, one fixed URL per
        origin; continues to the destination the logout stored in the
        return cookie.
    GET /api/platform/session/status
        whether the lane is configured on this deployment, and its routes.

When the lane's ``issuer.login_page`` is ``own``, the login route sends the
browser to the platform's own sign-in page instead of the authenticator's,
or to ``issuer.sign_in.page_url`` when the deployment names one (a same-origin
path, such as an app's public sign-in operation), unless it names a listed
social provider (``?idp=Google``), which goes straight to that provider:

    GET  /api/platform/session/sign-in?next=      the page, with a fresh attempt;
                                                   with ``Accept: application/json``
                                                   the attempt as JSON (state, next,
                                                   identity providers, step routes),
                                                   for a sign-in page an app hosts
    POST /api/platform/session/password            {state, email, password[, turnstileToken]}
    POST /api/platform/session/challenge           {state, answers}
    POST /api/platform/session/reset               {email[, turnstileToken]}
    POST /api/platform/session/reset/confirm       {email, code, new_password}

Every POST must come from this origin (its ``Origin`` header), is bound to the
attempt cookie where it continues a sign-in, and is throttled per client
address, per name from one address, per started sign-in (codes) and per
account (``auth.sign_in_limits``). When the deployment turns Cloudflare Turnstile on
(``auth.turnstile``), the password and reset steps also need the widget's
token, checked with Siteverify after the origin and the per-address throttle,
before the per-name and per-account throttles count the request and before the
authenticator is asked (``kdcube_ai_app.auth.bundle.turnstile``); the
attempt JSON and the platform's page carry the site key. Answers are JSON: ``signed_in`` with the session
cookie set, ``challenge`` with the next step's state, or ``error`` with a
reason that never says whether an account exists.

The flow is built per request from the deployment's descriptors
(``kdcube_ai_app.auth.bundle.login_lane``); a test injects its own
through ``flow_provider``.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from connection_hub.server_side_login.flow import (
    BrowserSessionFlow,
    LoginAttemptRejected,
    LoginCompleted,
    LoginRejected,
    PasswordRejected,
    PasswordStep,
)
from connection_hub.server_side_login.model import CookieSpec
from connection_hub.server_side_login.next_url import safe_next_target

from kdcube_ai_app.auth.client_address import forwarded_client_address
from kdcube_ai_app.auth.AuthManager import AuthenticationError
from kdcube_ai_app.auth.bundle.first_sign_in import FirstSignInRefused
from kdcube_ai_app.auth.bundle.platform_principal import PlatformSignInRemoved
from kdcube_ai_app.auth.bundle.login_lane import (
    CALLBACK_ROUTE,
    CHALLENGE_ROUTE,
    LOGIN_ROUTE,
    PASSWORD_ROUTE,
    RESET_CONFIRM_ROUTE,
    RESET_ROUTE,
    RETURN_COOKIE_TTL_SECONDS,
    SIGN_IN_PAGE_ROUTE,
    LOGOUT_ROUTE,
    PROFILE_ROUTE,
    SIGNED_OUT_ROUTE,
    platform_login_flow,
    public_origin,
)
from kdcube_ai_app.auth.bundle.sign_in_throttle import AddressAttempt, SignInThrottle, default_throttle
from kdcube_ai_app.auth.bundle.turnstile import TOKEN_FIELD, TurnstileRefused, TurnstileVerifier, default_verifier
from kdcube_ai_app.auth.bundle.turnstile_switch import turnstile_switch
from kdcube_ai_app.apps.chat.ingress.sign_in_page import content_security_policy, render_sign_in_page
from kdcube_ai_app.auth.bundle.sign_in_look import BASE_CSS, SignInLook, brand_html
from kdcube_ai_app.infra.redis.one_time_state import OneTimeStateUnavailable
from kdcube_ai_app.auth.sessions import UserType
from kdcube_ai_app.apps.middleware.gateway import STATE_SESSION

logger = logging.getLogger(__name__)

FlowProvider = Callable[[Request], Awaitable[BrowserSessionFlow | None]]
TurnstileProvider = Callable[[Request], TurnstileVerifier | None]

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
REQUIRE_SESSION_ROUTE = "/api/platform/require-session"
LOGIN_LOCATION_HEADER = "X-KDCube-Login-Location"
_ACCOUNT_REFUSALS = frozenset({"no_place_left", "taken_off", "not_invited", "email_not_confirmed", "asked"})
_REFUSALS = _ACCOUNT_REFUSALS | {"has_account", "now_linked", "unavailable"}
_SIGNUP_REFUSALS = _REFUSALS - {"asked"}  # only the platform's own list keeps requests
_SIGNUP_REFUSAL = re.compile(r"(?:^|[\s(])signup:([a-z_]+)(?=$|[\s,;)]|\.(?!\S))")



SIGNED_OUT_MARKER = "signed_out"


def with_signed_out_marker(destination: str) -> str:
    """The destination with ``signed_out=1`` in its query, so the page that loads shows it is signed out.

    Only a path on this origin carries it: another listed website (a return
    origin) is not this platform's app and keeps its URL as given.
    """

    parts = urlsplit(destination or "/")
    if parts.scheme or parts.netloc:
        return destination
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != SIGNED_OUT_MARKER]
    query.append((SIGNED_OUT_MARKER, "1"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", urlencode(query), parts.fragment))

def _has_platform_user(request: Request) -> bool:
    session = getattr(request.state, STATE_SESSION, None)
    if session is None:
        return False
    user_type = getattr(session, "user_type", UserType.ANONYMOUS)
    value = str(getattr(user_type, "value", user_type)).lower()
    return value != UserType.ANONYMOUS.value


def apply_cookie(response: Response, spec: CookieSpec) -> None:
    """Write one ``CookieSpec`` as the framework's Set-Cookie."""
    if spec.clears:
        response.delete_cookie(spec.name, path=spec.path, domain=spec.domain or None, secure=spec.secure, httponly=spec.http_only, samesite=spec.same_site)
        return
    response.set_cookie(
        spec.name,
        spec.value,
        max_age=spec.max_age,
        path=spec.path,
        domain=spec.domain or None,
        secure=spec.secure,
        httponly=spec.http_only,
        samesite=spec.same_site,
    )


def _failure_page(
    reason: str,
    detail: str,
    *,
    retry_url: str,
    status_code: int = 400,
) -> HTMLResponse:
    text = html.escape(detail or reason.replace("_", " "))
    look = _default_page_look(None)
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Sign-in did not complete</title>"
        f"<style>:root{{{look.css_variables()}}}{BASE_CSS}"
        "code{background:var(--signin-background);padding:.1em .3em;border-radius:3px}</style></head>"
        f"<body><main>{brand_html(look)}<h1>Sign-in did not complete</h1><p>{text}</p>"
        f"<p>Reason code: <code>{html.escape(reason)}</code></p>"
        f"<a class='button' href='{html.escape(retry_url)}'>Try again</a></main></body></html>"
    )
    return HTMLResponse(body, status_code=status_code, headers=NO_STORE)


def _no_access_page(email: str, *, another_url: str, asked: bool = False) -> HTMLResponse:
    """For somebody who proved who they are and isn't let in here (``first_sign_in``): nothing failed, so no error,
    no reason code and no "try again"; which address they used, whom to ask, and the way to use another one."""
    look = _default_page_look(None)
    text = ("We have your request. You can sign in as soon as somebody has let you in." if asked
            else "Ask the person who runs this place to add your address.")
    signed_in_as = f" You signed in as <strong>{html.escape(email)}</strong>." if email else ""
    body = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>No access yet</title>"
        f"<style>:root{{{look.css_variables()}}}{BASE_CSS}strong{{overflow-wrap:anywhere}}</style></head>"
        f"<body><main>{brand_html(look)}<h1>You don't have access here yet</h1>"
        f"<p>{text}{signed_in_as}</p>"
        f"<a class='button' href='{html.escape(another_url)}'>Sign in with another account</a></main></body></html>"
    )
    return HTMLResponse(body, status_code=403, headers=NO_STORE)


async def _default_flow_provider(request: Request) -> BrowserSessionFlow | None:
    def remember_next(next_path: str) -> None:
        request.state.platform_login_next = next_path

    return await platform_login_flow(origin=public_origin(request), on_attempt_taken=remember_next)


def _lane_config():
    from kdcube_ai_app.auth.bundle.login_lane import bundle_login_config

    try:
        return bundle_login_config()
    except Exception:  # noqa: BLE001 - page settings are never worth a failed page
        return None


def _default_page_title(_request: Request) -> str:
    config = _lane_config()
    return config.sign_in_title if config is not None else ""


def _default_page_look(_request: Request | None) -> SignInLook:
    config = _lane_config()
    return config.look if config is not None else SignInLook()


def _default_sign_in_url(_request: Request) -> str:
    config = _lane_config()
    return (config.sign_in_page_url if config is not None else "") or SIGN_IN_PAGE_ROUTE


def _wants_json(request: Request) -> bool:
    """A sign-in page hosted elsewhere (an app) asks for the attempt as JSON."""
    accept = str(request.headers.get("accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


def _with_next(target: str, raw_next: str | None) -> str:
    if not raw_next:
        return target
    return f"{target}{'&' if '?' in target else '?'}{urlencode({'next': raw_next})}"


def _signup_refusal(detail: str) -> str:
    if not detail or detail.count("signup:") != 1:
        return "failed"
    code = _SIGNUP_REFUSAL.search(detail)
    return code[1] if code and code[1] in _SIGNUP_REFUSALS else "failed"


def _refusal_url(target: str, reason: str, next_path: str | None) -> str:
    parts = urlsplit(target)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key not in {"refused", "next"}]
    query.append(("refused", reason))
    if next_path:
        query.append(("next", next_path))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _default_turnstile(_request: Request) -> TurnstileVerifier | None:
    if turnstile_switch().is_off():
        return None
    try:
        return default_verifier()
    except Exception:  # noqa: BLE001 - an unreadable setting is "off", as the descriptor reads
        logger.warning("auth.turnstile could not be read; Turnstile is off", exc_info=True)
        return None


def _default_proxy_hops(_request: Request) -> int:
    config = _lane_config()
    return config.trusted_proxy_hops if config is not None else 0


def client_address(request: Request, trusted_proxy_hops: int = 0) -> str:
    """The browser's address for the sign-in throttle.

    The platform's nginx appends its own peer to X-Forwarded-For, so the
    rightmost entry is the one no client can forge; every entry left of it may
    be the client's own invention. With ``trusted_proxy_hops`` proxies in front
    of nginx (``issuer.sign_in.trusted_proxy_hops``, each appending its peer),
    the browser is that many entries further left. A header shorter than that
    falls back to the leftmost entry the trusted chain could have written, never
    further left. Without the header: the peer.
    """
    peer = request.client.host if request.client else ""
    return forwarded_client_address(request.headers.get("x-forwarded-for"), peer, trusted_proxy_hops)


def _same_origin(request: Request) -> bool:
    """A sign-in POST must come from a page on this origin."""
    origin = str(request.headers.get("origin") or "").rstrip("/").lower()
    return bool(origin) and origin == public_origin(request).rstrip("/").lower()


def _answer(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers=NO_STORE)


def _error(reason: str, *, state: str = "", message: str = "", status_code: int = 400) -> JSONResponse:
    payload: dict[str, Any] = {"status": "error", "reason": reason, "state": state}
    if message:
        payload["message"] = message
    return _answer(payload, status_code)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - a broken body is a refused step
        return {}
    return body if isinstance(body, dict) else {}


def create_platform_session_router(
    *,
    flow_provider: FlowProvider | None = None,
    throttle: SignInThrottle | None = None,
    page_title: Callable[[Request], str] | None = None,
    proxy_hops: Callable[[Request], int] | None = None,
    page_look: Callable[[Request], SignInLook] | None = None,
    sign_in_url: Callable[[Request], str] | None = None,
    turnstile: TurnstileProvider | None = None,
) -> APIRouter:
    provider = flow_provider or _default_flow_provider
    title_for = page_title or _default_page_title
    look_for = page_look or _default_page_look
    hops_for = proxy_hops or _default_proxy_hops
    sign_in_url_for = sign_in_url or _default_sign_in_url
    turnstile_for = turnstile or _default_turnstile

    def address(request: Request) -> str:
        return client_address(request, hops_for(request))
    router = APIRouter(tags=["platform-session"])

    def limiter() -> SignInThrottle:
        return throttle or default_throttle()

    def refused_redirect(
        flow: BrowserSessionFlow, request: Request, page: str, reason: str, *, end_provider_session: bool,
    ) -> RedirectResponse:
        # The callback has verified the attempt's browser binding by this point.
        attempted_next = getattr(request.state, "platform_login_next", None)
        next_path = safe_next_target(attempted_next, allowed_origins=flow.policy.return_origins) if attempted_next else None
        back = _refusal_url(page, reason, next_path)
        upstream = ""
        if end_provider_session:
            upstream = flow.upstream.logout_url(post_logout_redirect=f"{public_origin(request)}{SIGNED_OUT_ROUTE}")
        response = RedirectResponse(upstream or back, status_code=302, headers=NO_STORE)
        if upstream:
            apply_cookie(response, flow.cookies.return_cookie(back, max_age=RETURN_COOKIE_TTL_SECONDS))
        apply_cookie(response, flow.cookies.clear_attempt_cookie())
        return response

    def attempt_refused(
        flow: BrowserSessionFlow, request: Request, reason: str, detail: str, *, status_code: int = 400,
    ) -> Response:
        page = sign_in_url_for(request)
        if page == SIGN_IN_PAGE_ROUTE:
            response = _failure_page(reason, detail, retry_url=LOGIN_ROUTE, status_code=status_code)
        else:
            # The attempt was not verified, so start again without its destination.
            response = RedirectResponse(_refusal_url(page, reason, None), status_code=302, headers=NO_STORE)
        apply_cookie(response, flow.cookies.clear_attempt_cookie())
        return response

    async def turnstile_refusal(request: Request, body: dict[str, Any]) -> TurnstileRefused | None:
        """Check the step's Turnstile token when Turnstile is on; the refusal, or ``None``."""
        verifier = turnstile_for(request)
        if verifier is None:
            return None
        try:
            await verifier.check(body.get(TOKEN_FIELD), remote_ip=address(request))
        except TurnstileRefused as exc:
            return exc
        return None

    @router.get(LOGIN_ROUTE)
    async def session_login(request: Request) -> Response:
        flow = await provider(request)
        if flow is None:
            return JSONResponse({"detail": "platform session sign-in is not configured"}, status_code=404, headers=NO_STORE)
        identity_provider = str(request.query_params.get("idp") or "").strip()
        if flow.password_enabled and not identity_provider:
            # issuer.login_page: own: the deployment's sign-in page (issuer.sign_in.page_url,
            # else the platform's own), never the authenticator's.
            target = _with_next(sign_in_url_for(request), request.query_params.get("next"))
            return RedirectResponse(target, status_code=302, headers=NO_STORE)
        try:
            start = await flow.begin_login(request.query_params.get("next"), identity_provider=identity_provider)
        except OneTimeStateUnavailable as exc:
            return _failure_page(exc.code, exc.reason, retry_url=LOGIN_ROUTE, status_code=503)
        except LoginRejected as exc:
            return _failure_page(exc.reason, "This sign-in provider is not offered here.", retry_url=LOGIN_ROUTE)
        if not start.redirect_url:
            return JSONResponse({"detail": "the configured authenticator does not redirect"}, status_code=500, headers=NO_STORE)
        response = RedirectResponse(start.redirect_url, status_code=302, headers=NO_STORE)
        apply_cookie(response, start.attempt_cookie)
        return response

    @router.get(SIGN_IN_PAGE_ROUTE, include_in_schema=False)
    async def sign_in_page(request: Request) -> Response:
        flow = await provider(request)
        if flow is None:
            return JSONResponse({"detail": "platform session sign-in is not configured"}, status_code=404, headers=NO_STORE)
        raw_next = request.query_params.get("next")
        as_json = _wants_json(request)
        if not flow.password_enabled:
            target = _with_next(LOGIN_ROUTE, raw_next)
            if as_json:
                # No password sign-in here: the page sends the browser to the login route.
                return _answer({"status": "redirect", "location": target})
            return RedirectResponse(target, status_code=302, headers=NO_STORE)
        try:
            start = await flow.begin_password(raw_next)
        except OneTimeStateUnavailable as exc:
            if as_json:
                return _error(exc.code, message=exc.reason, status_code=503)
            return _failure_page(exc.code, exc.reason, retry_url=SIGN_IN_PAGE_ROUTE, status_code=503)
        next_path = safe_next_target(raw_next, allowed_origins=flow.policy.return_origins)
        verifier = turnstile_for(request)
        if as_json:
            # The same attempt the platform's page starts, for a sign-in page an
            # app hosts: the attempt cookie is set here (HttpOnly), the state and
            # the providers come back as data. No look travels with it.
            response = _answer({
                "status": "attempt",
                "state": start.state,
                "next": next_path,
                "identityProviders": list(flow.identity_providers),
                **({"turnstile": verifier.config.public()} if verifier is not None else {}),
                "routes": {
                    "login": LOGIN_ROUTE,
                    "password": PASSWORD_ROUTE,
                    "challenge": CHALLENGE_ROUTE,
                    "reset": RESET_ROUTE,
                    "resetConfirm": RESET_CONFIRM_ROUTE,
                },
            })
            response.headers["X-Content-Type-Options"] = "nosniff"
            if start.attempt_cookie is not None:
                apply_cookie(response, start.attempt_cookie)
            return response
        page, nonce = render_sign_in_page(
            state=start.state,
            next_path=next_path,
            title=title_for(request),
            identity_providers=flow.identity_providers,
            look=look_for(request),
            turnstile=verifier.config.public() if verifier is not None else None,
        )
        response = HTMLResponse(page, headers={
            **NO_STORE,
            "Content-Security-Policy": content_security_policy(nonce, turnstile=verifier is not None),
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        })
        if start.attempt_cookie is not None:
            apply_cookie(response, start.attempt_cookie)
        return response

    async def _password_result(flow: BrowserSessionFlow, run, *attempts: AddressAttempt) -> JSONResponse:
        try:
            result = await run()
        except OneTimeStateUnavailable as exc:
            return _error(exc.code, status_code=503)
        except PasswordRejected as exc:
            logger.info("platform sign-in step refused: %s", exc.reason)
            return _error(exc.reason, state=exc.state, message=exc.detail if exc.reason == "password_policy" else "")
        except LoginAttemptRejected as exc:
            return _error(exc.reason)
        except LoginRejected as exc:
            return _error(exc.reason)
        except PlatformSignInRemoved:
            logger.info("platform sign-in step refused: account_deleted")
            return _error("account_deleted", status_code=403)
        except FirstSignInRefused as exc:
            logger.info("platform sign-in refused: %s", exc.reason)
            return _error(exc.reason, status_code=403)
        except AuthenticationError:
            logger.error("platform sign-in could not resolve its platform identity", exc_info=True)
            return _error("platform_identity_unavailable", status_code=503)
        for attempt in attempts:
            await attempt.give_back()
        if isinstance(result, PasswordStep):
            return _answer({"status": "challenge", "state": result.state, "challenge": result.challenge, "public": dict(result.public)})
        assert isinstance(result, LoginCompleted)
        response = _answer({"status": "signed_in", "redirect": result.redirect_to})
        apply_cookie(response, result.session_cookie)
        apply_cookie(response, result.clear_attempt_cookie)
        logger.info(
            "platform session issued subject=%s session=%s provider=%s method=password",
            result.session.subject, result.session.session_id, result.identity.provider,
        )
        return response

    async def _password_flow(request: Request) -> BrowserSessionFlow | JSONResponse:
        if not _same_origin(request):
            return _error("origin_refused", status_code=403)
        flow = await provider(request)
        if flow is None or not flow.password_enabled:
            return _error("password_sign_in_off", status_code=404)
        return flow

    @router.post(PASSWORD_ROUTE, include_in_schema=False)
    async def password_sign_in(request: Request) -> Response:
        flow = await _password_flow(request)
        if isinstance(flow, JSONResponse):
            return flow
        body = await _json_body(request)
        state = str(body.get("state") or "")
        email = str(body.get("email") or "").strip()
        attempt = await limiter().address_attempt(address(request))
        if not attempt.allowed:
            # Refused before the attempt is touched: the same state stays usable.
            return _error("try_later", state=state, status_code=429)
        refused = await turnstile_refusal(request, body)
        if refused is not None:
            # Refused before the authenticator is asked; the attempt stays usable.
            return _error(refused.reason, state=state, status_code=refused.status_code)
        # The account is counted only after the Turnstile check, so requests
        # without a valid token cannot use up a person's sign-in attempts.
        named = await limiter().name_attempt(address(request), email)
        if not named.allowed or not await limiter().allow_account(email):
            return _error("try_later", state=state, status_code=429)
        binding = request.cookies.get(flow.cookies.clear_attempt_cookie().name)
        return await _password_result(flow, lambda: flow.password_sign_in(
            state, email, str(body.get("password") or ""), attempt_binding=binding,
        ), attempt, named)

    @router.post(CHALLENGE_ROUTE, include_in_schema=False)
    async def password_challenge(request: Request) -> Response:
        flow = await _password_flow(request)
        if isinstance(flow, JSONResponse):
            return flow
        body = await _json_body(request)
        state = str(body.get("state") or "")
        answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
        attempt = await limiter().address_attempt(address(request))
        if not attempt.allowed:
            return _error("try_later", state=state, status_code=429)
        binding = request.cookies.get(flow.cookies.clear_attempt_cookie().name)
        answer = await limiter().code_attempt(binding or "")
        if not answer.allowed:
            return _error("try_later", state=state, status_code=429)
        return await _password_result(flow, lambda: flow.password_answer(state, answers, attempt_binding=binding), attempt, answer)

    @router.post(RESET_ROUTE, include_in_schema=False)
    async def password_reset(request: Request) -> Response:
        flow = await _password_flow(request)
        if isinstance(flow, JSONResponse):
            return flow
        body = await _json_body(request)
        email = str(body.get("email") or "").strip()
        if not email:
            return _error("email_missing")
        if not await limiter().allow_address(address(request), reset=True):
            return _error("try_later", status_code=429)
        refused = await turnstile_refusal(request, body)
        if refused is not None:
            # Says nothing about the account: it is refused before Cognito is asked.
            return _error(refused.reason, status_code=refused.status_code)
        if not await limiter().allow_account(email, reset=True):
            return _error("try_later", status_code=429)
        try:
            await flow.request_password_reset(email)
        except PasswordRejected as exc:
            # Cognito's rate limit and a failed delivery only happen to real
            # accounts: passing them on would tell, so they answer "sent" too.
            logger.info("platform password reset refused: %s", exc.reason)
        # The same answer whether or not the account exists.
        return _answer({"status": "sent"})

    @router.post(RESET_CONFIRM_ROUTE, include_in_schema=False)
    async def password_reset_confirm(request: Request) -> Response:
        flow = await _password_flow(request)
        if isinstance(flow, JSONResponse):
            return flow
        body = await _json_body(request)
        email = str(body.get("email") or "").strip()
        if not await limiter().allow(address=address(request), email=email, reset=True):
            return _error("try_later", status_code=429)
        try:
            await flow.confirm_password_reset(email, str(body.get("code") or ""), str(body.get("new_password") or ""))
        except PasswordRejected as exc:
            return _error(exc.reason, message=exc.detail if exc.reason == "password_policy" else "")
        return _answer({"status": "reset"})

    @router.get(REQUIRE_SESSION_ROUTE, include_in_schema=False)
    async def require_session(request: Request) -> Response:
        """Authorize a protected browser page before its app shell is served."""

        if _has_platform_user(request):
            return Response(status_code=204, headers=NO_STORE)

        flow = await provider(request)
        if flow is None:
            # Deployments without the server-held session lane keep their
            # existing frontend-owned authentication flow.
            return Response(status_code=204, headers=NO_STORE)

        requested = request.headers.get("x-kdcube-original-uri") or "/"
        destination = safe_next_target(
            requested,
            allowed_origins=flow.policy.return_origins,
        )
        login_location = f"{LOGIN_ROUTE}?{urlencode({'next': destination})}"
        return Response(
            status_code=401,
            headers={
                **NO_STORE,
                LOGIN_LOCATION_HEADER: login_location,
            },
        )

    @router.get(CALLBACK_ROUTE)
    async def session_callback(request: Request) -> Response:
        flow = await provider(request)
        if flow is None:
            return JSONResponse({"detail": "platform session sign-in is not configured"}, status_code=404, headers=NO_STORE)
        binding = request.cookies.get(flow.cookies.clear_attempt_cookie().name)
        try:
            done = await flow.complete_login(dict(request.query_params), attempt_binding=binding)
        except OneTimeStateUnavailable as exc:
            return attempt_refused(flow, request, exc.code, exc.reason, status_code=503)
        except LoginAttemptRejected as exc:
            logger.info("platform session sign-in refused: %s", exc.reason)
            return attempt_refused(
                flow, request, exc.reason,
                "The sign-in attempt is unknown, expired, or was started in another browser.",
            )
        except LoginRejected as exc:
            reason = _signup_refusal(exc.detail)
            logger.warning("platform session sign-in rejected by the authenticator: %s", reason)
            page = sign_in_url_for(request)
            if page != SIGN_IN_PAGE_ROUTE:
                return refused_redirect(flow, request, page, reason, end_provider_session=reason in _ACCOUNT_REFUSALS)
            legacy_code = exc.reason if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", exc.reason or "") else "unavailable"
            return _failure_page(legacy_code, "The identity provider did not confirm the sign-in.", retry_url=LOGIN_ROUTE)
        except FirstSignInRefused as exc:
            reason = exc.reason if exc.reason in _REFUSALS else "unavailable"
            logger.info("platform session sign-in refused: %s", reason)
            back = sign_in_url_for(request)
            if back != SIGN_IN_PAGE_ROUTE:
                return refused_redirect(flow, request, back, reason, end_provider_session=reason in _ACCOUNT_REFUSALS)
            if reason == "unavailable":
                response = _failure_page(
                    reason, "Sign-in is temporarily unavailable. Try again in a moment.",
                    retry_url=LOGIN_ROUTE, status_code=503,
                )
                apply_cookie(response, flow.cookies.clear_attempt_cookie())
                return response
            # The identity provider still has them signed in and would send the same account again: the button ends
            # that first, then comes back here to the sign-in page.
            upstream = flow.upstream.logout_url(post_logout_redirect=f"{public_origin(request)}{SIGNED_OUT_ROUTE}")
            response = _no_access_page(exc.email, another_url=upstream or back, asked=reason == "asked")
            if upstream:
                apply_cookie(response, flow.cookies.return_cookie(back, max_age=RETURN_COOKIE_TTL_SECONDS))
            apply_cookie(response, flow.cookies.clear_attempt_cookie())
            return response
        except PlatformSignInRemoved:
            logger.info("platform session sign-in refused: account_deleted")
            back = sign_in_url_for(request)
            if back != SIGN_IN_PAGE_ROUTE:
                return refused_redirect(flow, request, back, "account_deleted", end_provider_session=False)
            return _failure_page(
                "account_deleted",
                "This account was deleted. To use the service again, sign up as a new user.",
                retry_url=LOGIN_ROUTE,
                status_code=403,
            )
        except AuthenticationError:
            page = sign_in_url_for(request)
            if page != SIGN_IN_PAGE_ROUTE:
                logger.warning("platform session sign-in could not resolve its platform identity")
                return refused_redirect(flow, request, page, "unavailable", end_provider_session=False)
            logger.error("platform session sign-in could not resolve its platform identity", exc_info=True)
            return _failure_page(
                "platform_identity_unavailable",
                "The platform could not resolve this sign-in identity. Try again after the identity service recovers.",
                retry_url=LOGIN_ROUTE,
                status_code=503,
            )
        response = RedirectResponse(done.redirect_to, status_code=302, headers=NO_STORE)
        apply_cookie(response, done.session_cookie)
        apply_cookie(response, done.clear_attempt_cookie)
        logger.info(
            "platform session issued subject=%s session=%s provider=%s",
            done.session.subject, done.session.session_id, done.identity.provider,
        )
        return response

    @router.get(SIGNED_OUT_ROUTE)
    async def session_signed_out(request: Request) -> Response:
        """Where the identity provider sends the browser after its sign-out.
        One fixed URL per origin is registered there; the destination the
        logout carried in the return cookie decides where to go next."""
        flow = await provider(request)
        cookie_name = flow.cookies.clear_return_cookie().name if flow is not None else ""
        destination = safe_next_target(
            request.cookies.get(cookie_name) if cookie_name else None,
            allowed_origins=flow.policy.return_origins if flow is not None else (),
        )
        # The page the browser lands on must know the person just signed out:
        # a fresh load would otherwise start a login, and a provider still
        # signed in upstream (a federated one) signs the browser straight
        # back in (review on kdcube#302).
        response = RedirectResponse(
            with_signed_out_marker(destination), status_code=302, headers=NO_STORE
        )
        if flow is not None:
            apply_cookie(response, flow.cookies.clear_return_cookie())
        return response

    @router.get("/api/platform/session/status")
    async def session_status(request: Request) -> JSONResponse:
        flow = await provider(request)
        payload: dict[str, Any] = {
            "configured": flow is not None,
            "loginUrl": LOGIN_ROUTE,
            "callbackUrl": CALLBACK_ROUTE,
            "signedOutUrl": SIGNED_OUT_ROUTE,
            "logoutUrl": LOGOUT_ROUTE,
            "profileUrl": PROFILE_ROUTE,
        }
        payload["loginPage"] = "own" if flow is not None and flow.password_enabled else "hosted"
        if flow is not None and flow.password_enabled:
            payload["signInUrl"] = sign_in_url_for(request)
            payload["signInAttemptUrl"] = SIGN_IN_PAGE_ROUTE
            verifier = turnstile_for(request)
            if verifier is not None:
                payload["turnstile"] = verifier.config.public()
        if flow is not None:
            payload["identityProviders"] = list(flow.identity_providers)
            payload["authenticator"] = flow.upstream.name
            payload["idleTtlSeconds"] = flow.policy.idle_ttl_seconds
            payload["maxTtlSeconds"] = flow.policy.max_ttl_seconds
        return JSONResponse(payload, headers=NO_STORE)

    return router


__all__ = [
    "client_address",
    "LOGIN_LOCATION_HEADER",
    "REQUIRE_SESSION_ROUTE",
    "apply_cookie",
    "create_platform_session_router",
]
