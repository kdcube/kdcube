# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""The look of the platform's own sign-in and signed-out pages, from ``issuer.sign_in``."""

from __future__ import annotations

import logging

from kdcube_ai_app.apps.chat.ingress.sign_in_page import render_sign_in_page
from kdcube_ai_app.auth.bundle.sign_in_look import DEFAULT_COLORS, SignInLook, render_signed_out_page, sign_in_look

EXAMPLE = {
    "name": "Example App",
    "logo": "/sites/example/logo.svg",
    "colors": {"background": "#f4f6f8", "accent": "#3f6fc4", "text": "#17212b"},
}


def test_the_descriptor_names_the_look_and_the_rest_keeps_the_neutral_default() -> None:
    look = sign_in_look(EXAMPLE)
    assert look.name == "Example App" and look.logo == "/sites/example/logo.svg"
    assert look.colors["accent"] == "#3f6fc4" and look.colors["background"] == "#f4f6f8"
    assert look.colors["surface"] == DEFAULT_COLORS["surface"]
    assert "--signin-accent:#3f6fc4" in look.css_variables()
    assert "--signin-accent-text:#ffffff" in look.css_variables()


def test_nothing_configured_is_a_neutral_look_that_names_no_product() -> None:
    for cfg in (None, {}, {"title": "Sign in to the workspace"}):
        look = sign_in_look(cfg)
        assert look == SignInLook()
    page, _ = render_sign_in_page(state="s", next_path="/")
    assert "#009C92" not in page.upper() and "KDCUBE" not in page.upper()
    assert 'class="brand"' not in page


def test_a_value_that_is_not_a_colour_or_an_allowed_logo_is_logged_and_left_at_its_default(caplog) -> None:
    caplog.set_level(logging.WARNING)
    look = sign_in_look({
        "logo": "https://elsewhere.example/logo.png",
        "colors": {"accent": "red; background:url(x)", "text": "#12345", "unknown": "#ffffff", "border": "#abc"},
    })
    assert look.logo == ""
    assert look.colors["accent"] == DEFAULT_COLORS["accent"] and look.colors["text"] == DEFAULT_COLORS["text"]
    assert look.colors["border"] == "#abc" and "unknown" not in look.colors
    codes = " ".join(record.getMessage() for record in caplog.records)
    for code in ("sign_in_look_logo_refused", "sign_in_look_color_refused", "sign_in_look_color_unknown"):
        assert f"code={code}" in codes
    assert sign_in_look({"logo": "//elsewhere.example/x.svg"}).logo == ""
    assert sign_in_look({"logo": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="}).logo.startswith("data:image/svg+xml")
    assert sign_in_look({"logo": "data:text/html;base64,PHNjcmlwdD4="}).logo == ""
    assert sign_in_look({"colors": "blue"}).colors == DEFAULT_COLORS


def test_the_sign_in_page_shows_the_name_and_logo_in_its_colours_with_compact_controls() -> None:
    page, nonce = render_sign_in_page(state="s", next_path="/", look=sign_in_look(EXAMPLE))
    assert f'<style nonce="{nonce}">' in page
    assert "--signin-accent:#3f6fc4" in page
    assert '<div class="brand"><img src="/sites/example/logo.svg" alt=""><span>Example App</span></div>' in page
    assert "<title>Sign in · Example App</title>" in page
    assert '<h1 id="heading">Sign in</h1>' in page
    # compact controls: small padding
    assert "input{width:100%;padding:6px 9px" in page and "padding:6px 10px" in page


def test_a_descriptor_value_that_names_a_placeholder_stays_literal_text() -> None:
    page, _ = render_sign_in_page(
        state="s", next_path="/a", look=sign_in_look({"name": "__CONFIG__", "logo": "/__CONFIG__"}),
    )
    assert '<div class="brand"><img src="/__CONFIG__" alt=""><span>__CONFIG__</span></div>' in page
    assert page.count('"next": "/a"') == 1


def test_the_signed_out_page_is_one_line_and_one_sign_in_button_in_the_same_look() -> None:
    body = render_signed_out_page("/signin/?next=%2F", heading="You are signed out.", look=sign_in_look(EXAMPLE))
    assert "<h1>You are signed out.</h1>" in body
    assert '<a id="kdcube-sign-in" class="button" href="/signin/?next=%2F">Sign in</a>' in body
    assert "--signin-accent:#3f6fc4" in body and "<span>Example App</span>" in body
    assert body.index('href="') == body.index('href="/signin/'), "the Sign in link is the page's first link"
    framed = render_signed_out_page("/signin/", heading="Sign in to continue.", look=SignInLook(), target_top=True)
    assert 'target="_top"' in framed and 'class="brand"' not in framed
