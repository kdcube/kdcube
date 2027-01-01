# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The platform's own sign-in page (``issuer.login_page: own``).

One self-contained HTML document: the email and password form, the steps
Cognito may ask for (a new password, an authenticator or emailed code,
choosing a way, enrolling an authenticator), the forgotten-password reset, and
one button per listed social provider. It posts JSON to the same origin only
and never sees a token: the session arrives as the platform's HttpOnly cookie.

Served with a strict Content-Security-Policy: scripts and styles only by this
response's nonce, requests only to this origin, no framing. When the
deployment turns Cloudflare Turnstile on, the page also loads Cloudflare's
widget (``challenges.cloudflare.com``, the only other origin it allows) in the
sign-in and reset views, and sends its token with those steps. Its name, logo and
colours come from the lane's descriptor (``issuer.sign_in``, see
``auth/bundle/sign_in_look.py``); without them it has a neutral look.
"""

from __future__ import annotations

import html
import json
import re
import secrets
from typing import Iterable, Mapping

from kdcube_ai_app.auth.bundle.sign_in_look import BASE_CSS, SignInLook, brand_html
from kdcube_ai_app.auth.bundle.login_lane import (
    CHALLENGE_ROUTE,
    LOGIN_ROUTE,
    PASSWORD_ROUTE,
    RESET_CONFIRM_ROUTE,
    RESET_ROUTE,
)

#: Provider names the page knows a label for; any other listed name reads "Continue with <name>".
PROVIDER_LABELS = {"Google": "Continue with Google", "LinkedIn": "Continue with LinkedIn"}


TURNSTILE_ORIGIN = "https://challenges.cloudflare.com"
TURNSTILE_SCRIPT = f"{TURNSTILE_ORIGIN}/turnstile/v0/api.js?render=explicit&onload=signInTurnstileReady"


def content_security_policy(nonce: str, *, turnstile: bool = False) -> str:
    extra = f" {TURNSTILE_ORIGIN}" if turnstile else ""
    directives = [
        "default-src 'none'",
        f"script-src 'nonce-{nonce}'{extra}",
        f"style-src 'nonce-{nonce}'",
        "img-src 'self' data:",
        f"connect-src 'self'{extra}",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    ]
    if turnstile:
        directives.insert(4, f"frame-src{extra}")
    return "; ".join(directives)


def render_sign_in_page(
    *,
    state: str,
    next_path: str,
    title: str = "",
    identity_providers: Iterable[str] = (),
    nonce: str | None = None,
    look: SignInLook | None = None,
    turnstile: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """The page and its CSP nonce. ``turnstile`` is the public widget settings
    (``siteKey``, optional ``action``) when the deployment turns Turnstile on."""
    nonce = nonce or secrets.token_urlsafe(18)
    look = look or SignInLook()
    heading = title or "Sign in"
    config = {
        "state": state,
        "next": next_path,
        "routes": {
            "password": PASSWORD_ROUTE,
            "challenge": CHALLENGE_ROUTE,
            "reset": RESET_ROUTE,
            "resetConfirm": RESET_CONFIRM_ROUTE,
            "login": LOGIN_ROUTE,
        },
        "providers": [{"name": name, "label": PROVIDER_LABELS.get(name, f"Continue with {name}")} for name in identity_providers],
    }
    if turnstile and turnstile.get("siteKey"):
        config["turnstile"] = {key: str(turnstile[key]) for key in ("siteKey", "action") if turnstile.get(key)}
        config["turnstileScript"] = TURNSTILE_SCRIPT
    # JSON in a script element: escape what could end the element or start markup.
    config_json = json.dumps(config).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    values = {
        "NONCE": nonce,
        "PAGE_TITLE": html.escape(f"{heading} · {look.name}" if look.name else heading),
        "VARS": look.css_variables(),
        "BASE_CSS": BASE_CSS,
        "BRAND": brand_html(look),
        "TITLE": html.escape(heading),
        "CONFIG": config_json,
    }
    # One pass over the template: a substituted value is never scanned again, so a
    # descriptor value that contains a placeholder name stays literal text.
    page = _PLACEHOLDER.sub(lambda m: values[m.group(1)], _TEMPLATE)
    return page, nonce


_PLACEHOLDER = re.compile(r"__(NONCE|PAGE_TITLE|VARS|BASE_CSS|BRAND|TITLE|CONFIG)__")


_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><title>__PAGE_TITLE__</title>
<style nonce="__NONCE__">
:root{__VARS__}
__BASE_CSS__
label{display:block;font-weight:600;font-size:13px;margin:10px 0 3px}
input{width:100%;padding:6px 9px;font:inherit;border:1px solid var(--signin-border);border-radius:6px;color:inherit;
background:var(--signin-surface)}
input:focus{outline:2px solid var(--signin-accent);outline-offset:1px}
button{display:block;width:100%;margin-top:12px;padding:6px 10px;font:inherit;font-weight:600;text-align:center;
border-radius:6px;border:1px solid var(--signin-accent);background:var(--signin-accent);color:var(--signin-accent-text);
cursor:pointer}
button.secondary,a.button.secondary{background:transparent;color:var(--signin-text);border-color:var(--signin-border);margin-top:8px}
button[disabled]{opacity:.6;cursor:progress}
.link{background:none;border:0;color:var(--signin-accent);padding:0;margin-top:10px;width:auto;font-weight:500;font-size:13px}
.divider{display:flex;align-items:center;gap:8px;margin:14px 0 4px;color:var(--signin-muted);font-size:12px}
.divider:before,.divider:after{content:"";flex:1;border-top:1px solid var(--signin-border)}
.message{min-height:1.4em;margin-top:10px;font-size:13px;color:var(--signin-error)}.message.ok{color:var(--signin-muted)}
code.secret{display:block;word-break:break-all;padding:6px;background:var(--signin-background);border-radius:6px;margin:6px 0}
.turnstile{margin-top:12px;min-height:65px}
[hidden]{display:none!important}
</style></head>
<body><main>
__BRAND__<h1 id="heading">__TITLE__</h1>
<p id="lead" hidden></p>

<form id="view-sign-in" novalidate>
  <label for="email">Email</label><input id="email" name="email" type="email" autocomplete="username" required>
  <label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required>
  <div class="turnstile" id="turnstile-sign-in" hidden></div>
  <button type="submit">Sign in</button>
  <button type="button" class="link" id="to-reset">Forgot your password?</button>
  <div id="providers" hidden><div class="divider">or</div></div>
</form>

<form id="view-new-password" novalidate hidden>
  <label for="new-password">New password</label><input id="new-password" type="password" autocomplete="new-password" required>
  <label for="new-password-again">New password again</label><input id="new-password-again" type="password" autocomplete="new-password" required>
  <button type="submit">Set password and sign in</button>
</form>

<form id="view-code" novalidate hidden>
  <label for="code">Code</label><input id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
  <button type="submit">Continue</button>
</form>

<form id="view-setup" novalidate hidden>
  <p>Add this account to your authenticator app with the key below or by opening the link on this device, then enter the code it shows.</p>
  <code class="secret" id="setup-secret"></code>
  <a class="button secondary" id="setup-link" href="#">Open in an authenticator app</a>
  <label for="setup-code">Code</label><input id="setup-code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
  <button type="submit">Verify and sign in</button>
</form>

<form id="view-select" novalidate hidden><div id="select-ways"></div></form>

<form id="view-reset" novalidate hidden>
  <label for="reset-email">Email</label><input id="reset-email" type="email" autocomplete="username" required>
  <div class="turnstile" id="turnstile-reset" hidden></div>
  <button type="submit">Send a reset code</button>
  <button type="button" class="link back">Back to sign in</button>
</form>

<form id="view-reset-confirm" novalidate hidden>
  <label for="reset-code">Code</label><input id="reset-code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
  <label for="reset-password">New password</label><input id="reset-password" type="password" autocomplete="new-password" required>
  <button type="submit">Set the new password</button>
  <button type="button" class="link back">Back to sign in</button>
</form>

<div class="message" id="message" role="status" aria-live="polite"></div>
</main>
<script id="sign-in-config" type="application/json" nonce="__NONCE__">__CONFIG__</script>
<script nonce="__NONCE__">
(function(){
  var cfg = JSON.parse(document.getElementById('sign-in-config').textContent);
  var state = cfg.state, resetEmail = '';
  var $ = function(id){ return document.getElementById(id); };
  var views = ['view-sign-in','view-new-password','view-code','view-setup','view-select','view-reset','view-reset-confirm'];
  var LEADS = {
    // The sign-in view needs no lead: its fields already say what to use.
    'view-sign-in': '',
    'view-new-password': 'Choose a new password for your account.',
    'view-code': 'Enter the code from your authenticator app.',
    'view-setup': 'Set up an authenticator app for this account.',
    'view-select': 'Choose how to confirm it is you.',
    'view-reset': 'We will email you a code to reset your password.',
    'view-reset-confirm': 'Enter the code we sent and a new password.'
  };
  var REASONS = {
    credentials_rejected: 'The email or password is not right.',
    account_deleted: 'This account was deleted. To use the service again, sign up as a new user.',
    credentials_missing: 'Enter your email and password.',
    code_rejected: 'That code is not right. Try again.',
    code_expired: 'That code has expired. Ask for a new one.',
    code_missing: 'Enter the code.',
    password_policy: 'That password is not strong enough.',
    password_reset_required: 'Your password must be reset first. Use “Forgot your password?”.',
    account_not_confirmed: 'Your account is not confirmed yet.',
    new_password_missing: 'Enter a new password.',
    try_later: 'Too many attempts. Wait a few minutes and try again.',
    not_invited: 'You don’t have access here yet. Ask the person who runs this place to add your address.',
    asked: 'We have your request. You can sign in as soon as somebody has let you in.',
    attempt_missing: 'This sign-in has expired. Start again.',
    binding_mismatch: 'This sign-in was started in another browser. Start again.',
    challenge_unsupported: 'This account needs a sign-in step this page does not offer.',
    origin_refused: 'This sign-in must be done on this site.',
    turnstile_missing: 'Wait for the check above to finish, then try again.',
    turnstile_failed: 'The check did not pass. Try again.',
    turnstile_unavailable: 'Sign-in is temporarily unavailable. Try again in a minute.'
  };
  // Cloudflare Turnstile, when the deployment turns it on: one widget in each view that sends a token.
  var ts = { widgets: {} };
  function tsToken(slot){ var id = ts.widgets[slot]; return (id !== undefined && window.turnstile) ? (window.turnstile.getResponse(id) || '') : ''; }
  // A token is single-use: every answer from a step that sent one needs a fresh token.
  function tsReset(slot){ var id = ts.widgets[slot]; if (id !== undefined && window.turnstile) window.turnstile.reset(id); }
  function withToken(slot, body){ if (cfg.turnstile) body.turnstileToken = tsToken(slot); return body; }
  if (cfg.turnstile) {
    window.signInTurnstileReady = function(){
      ['turnstile-sign-in', 'turnstile-reset'].forEach(function(slot){
        var el = document.getElementById(slot); el.hidden = false;
        var options = { sitekey: cfg.turnstile.siteKey };
        if (cfg.turnstile.action) options.action = cfg.turnstile.action;
        ts.widgets[slot] = window.turnstile.render(el, options);
      });
    };
    var script = document.createElement('script');
    script.src = cfg.turnstileScript; script.async = true; script.defer = true;
    document.head.appendChild(script);
  }
  // An empty lead is hidden, so the view leaves no gap where it would be.
  function setLead(text){ $('lead').textContent = text; $('lead').hidden = !text; }
  function show(id){ views.forEach(function(v){ $(v).hidden = (v !== id); }); setLead(LEADS[id] || '');
    var first = $(id).querySelector('input,button'); if (first) first.focus(); }
  function say(text, ok){ var m = $('message'); m.textContent = text || ''; m.className = ok ? 'message ok' : 'message'; }
  function restart(){ window.location.assign(cfg.routes.login + '?next=' + encodeURIComponent(cfg.next)); }
  function busy(form, on){ Array.prototype.forEach.call(form.querySelectorAll('button,input'), function(el){ el.disabled = on; }); }
  function post(route, body){
    return fetch(route, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function(r){ return r.json().catch(function(){ return { status: 'error', reason: 'sign_in_failed' }; }); });
  }
  function handle(answer){
    if (answer.status === 'signed_in') { say('Signed in.', true); window.location.assign(answer.redirect || '/'); return; }
    if (answer.status === 'challenge') { state = answer.state; say(''); step(answer.challenge, answer.public || {}); return; }
    if (answer.state) state = answer.state;
    var text = REASONS[answer.reason] || 'Sign-in did not complete. Try again.';
    if (answer.reason === 'password_policy' && answer.message) text = answer.message;
    say(text);
    // The server returns a state whenever the step may be tried again; without one the sign-in starts over.
    if (!answer.state) setTimeout(restart, 1500);
  }
  function step(name, pub){
    if (name === 'NEW_PASSWORD_REQUIRED') return show('view-new-password');
    if (name === 'SOFTWARE_TOKEN_MFA') { $('code').value = ''; return show('view-code'); }
    if (name === 'SMS_MFA' || name === 'EMAIL_OTP') { $('code').value = ''; show('view-code');
      setLead('Enter the code we sent' + (pub.destination ? ' to ' + pub.destination : '') + '.'); return; }
    if (name === 'MFA_SETUP') { $('setup-secret').textContent = pub.totp_secret || ''; $('setup-link').href = pub.totp_uri || '#';
      $('setup-code').value = ''; return show('view-setup'); }
    if (name === 'SELECT_MFA_TYPE') {
      var box = $('select-ways'); box.textContent = '';
      var words = { SOFTWARE_TOKEN_MFA: 'Authenticator app', SMS_MFA: 'Text message', EMAIL_OTP: 'Email' };
      (pub.mfa_types || []).forEach(function(way){ var b = document.createElement('button'); b.type = 'button'; b.className = 'secondary';
        b.textContent = words[way] || way; b.addEventListener('click', function(){ post(cfg.routes.challenge, { state: state, answers: { mfa_type: way } }).then(handle); });
        box.appendChild(b); });
      return show('view-select');
    }
    say(REASONS.challenge_unsupported);
  }
  function submit(form, run){ form.addEventListener('submit', function(e){ e.preventDefault(); busy(form, true); say('');
    run().then(function(a){ busy(form, false); handle(a); }, function(){ busy(form, false); say('The sign-in service did not answer. Try again.'); }); }); }

  submit($('view-sign-in'), function(){
    var sent = post(cfg.routes.password, withToken('turnstile-sign-in', { state: state, email: $('email').value, password: $('password').value }));
    return sent.then(function(a){ tsReset('turnstile-sign-in'); return a; }, function(e){ tsReset('turnstile-sign-in'); throw e; }); });
  submit($('view-new-password'), function(){
    if ($('new-password').value !== $('new-password-again').value) return Promise.resolve({ status: 'error', reason: 'mismatch', state: state });
    return post(cfg.routes.challenge, { state: state, answers: { new_password: $('new-password').value } }); });
  submit($('view-code'), function(){ return post(cfg.routes.challenge, { state: state, answers: { code: $('code').value } }); });
  submit($('view-setup'), function(){ return post(cfg.routes.challenge, { state: state, answers: { code: $('setup-code').value } }); });
  REASONS.mismatch = 'The two passwords are not the same.';

  $('view-reset').addEventListener('submit', function(e){ e.preventDefault(); var f = e.target; busy(f, true); resetEmail = $('reset-email').value;
    post(cfg.routes.reset, withToken('turnstile-reset', { email: resetEmail })).then(function(a){ busy(f, false); tsReset('turnstile-reset');
      if (a.status === 'error') { say(REASONS[a.reason] || 'Try again.'); return; }
      show('view-reset-confirm'); say('If that email has an account, a code is on its way.', true); }, function(){ busy(f, false); tsReset('turnstile-reset'); say('Try again.'); }); });
  $('view-reset-confirm').addEventListener('submit', function(e){ e.preventDefault(); var f = e.target; busy(f, true);
    post(cfg.routes.resetConfirm, { email: resetEmail, code: $('reset-code').value, new_password: $('reset-password').value }).then(function(a){ busy(f, false);
      if (a.status === 'reset') { show('view-sign-in'); $('email').value = resetEmail; say('Your password is changed. Sign in with it.', true); return; }
      say(a.reason === 'password_policy' && a.message ? a.message : (REASONS[a.reason] || 'Try again.')); }, function(){ busy(f, false); say('Try again.'); }); });
  $('to-reset').addEventListener('click', function(){ $('reset-email').value = $('email').value; say(''); show('view-reset'); });
  Array.prototype.forEach.call(document.querySelectorAll('.back'), function(b){ b.addEventListener('click', function(){ say(''); show('view-sign-in'); }); });

  if (cfg.providers.length) {
    var box = $('providers'); box.hidden = false;
    cfg.providers.forEach(function(p){ var a = document.createElement('a'); a.className = 'button secondary'; a.textContent = p.label;
      a.href = cfg.routes.login + '?idp=' + encodeURIComponent(p.name) + '&next=' + encodeURIComponent(cfg.next); box.appendChild(a); });
  }
  show('view-sign-in');
})();
</script>
</body></html>
"""

__all__ = ["PROVIDER_LABELS", "content_security_policy", "render_sign_in_page"]
