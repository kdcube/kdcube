# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""How the platform's own sign-in and signed-out pages look.

A deployment names its look in the login lane's descriptor, next to
``issuer.login_page`` and ``issuer.sign_in.title``::

    issuer:
      login_page: own
      sign_in:
        title: Sign in               # the sign-in page's heading (default "Sign in")
        name: Example App          # the application's name, beside its logo on both pages
        logo: /sites/example/logo.svg  # a same-origin path, or a data:image URL
        colors:
          background: "#f4f6f8"
          surface: "#ffffff"
          text: "#17212b"
          muted: "#738195"
          accent: "#3f6fc4"
          accent_text: "#ffffff"
          border: "#d8e0e8"

Every key is optional. Without them the pages use a neutral look that names no
product. A value that is not a colour (``#rgb`` or ``#rrggbb``) or not an
allowed logo is left out and logged, and its default stays: page settings are
never worth a failed sign-in.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

logger = logging.getLogger(__name__)

#: The neutral look: no product's colours.
DEFAULT_COLORS: dict[str, str] = {
    "background": "#f5f6f8",
    "surface": "#ffffff",
    "text": "#1d2733",
    "muted": "#5f6b7a",
    "accent": "#2f3b4c",
    "accent_text": "#ffffff",
    "border": "#d6dce3",
    "error": "#b42318",
}

_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
# A logo the page's Content-Security-Policy allows (img-src 'self' data:): a path on this origin, or an inline image.
_LOGO_PATH = re.compile(r"^/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$")
_LOGO_DATA = re.compile(r"^data:image/(?:png|svg\+xml|webp|jpeg|gif);base64,[A-Za-z0-9+/=]+$")
_LOGO_DATA_MAX = 64 * 1024


@dataclass(frozen=True)
class SignInLook:
    """The name, logo and colours both pages use."""

    name: str = ""
    logo: str = ""
    colors: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_COLORS))

    def css_variables(self) -> str:
        """The ``:root`` declarations, one ``--signin-<key>`` per colour."""
        return ";".join(f"--signin-{key.replace('_', '-')}:{value}" for key, value in self.colors.items())


def sign_in_look(sign_in_cfg: Mapping[str, Any] | None) -> SignInLook:
    """The look from ``issuer.sign_in``; anything invalid is logged and left at its default."""
    cfg = sign_in_cfg if isinstance(sign_in_cfg, Mapping) else {}
    name = str(cfg.get("name") or "").strip()
    logo = str(cfg.get("logo") or "").strip()
    if logo and not (_LOGO_PATH.match(logo) or (_LOGO_DATA.match(logo) and len(logo) <= _LOGO_DATA_MAX)):
        logger.warning("code=sign_in_look_logo_refused step=issuer.sign_in.logo reason=not_same_origin_path_or_image_data")
        logo = ""
    colors = dict(DEFAULT_COLORS)
    raw_colors = cfg.get("colors")
    if raw_colors is not None and not isinstance(raw_colors, Mapping):
        logger.warning("code=sign_in_look_colors_refused step=issuer.sign_in.colors reason=not_a_mapping")
        raw_colors = {}
    for key, value in (raw_colors or {}).items():
        key_text = str(key)
        if key_text not in DEFAULT_COLORS:
            logger.warning("code=sign_in_look_color_unknown step=issuer.sign_in.colors key=%s", key_text)
            continue
        text = str(value or "").strip()
        if not _COLOR.match(text):
            logger.warning("code=sign_in_look_color_refused step=issuer.sign_in.colors key=%s", key_text)
            continue
        colors[key_text] = text
    return SignInLook(name=name, logo=logo, colors=colors)


#: The compact layout both pages share; colours only through the variables.
BASE_CSS = (
    "*{box-sizing:border-box}"
    "body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--signin-background);"
    "color:var(--signin-text);font:14px/1.4 system-ui,-apple-system,\"Segoe UI\",sans-serif}"
    "main{width:min(360px,100% - 24px);background:var(--signin-surface);border:1px solid var(--signin-border);"
    "border-radius:8px;padding:20px 18px}"
    ".brand{display:flex;align-items:center;gap:8px;margin:0 0 14px;font-weight:600;font-size:14px}"
    ".brand img{width:22px;height:22px;object-fit:contain}"
    "h1{font-size:17px;margin:0 0 4px}"
    "p{margin:0 0 10px;color:var(--signin-muted);font-size:13px}"
    "a.button{display:block;width:100%;margin-top:12px;padding:6px 10px;font:inherit;font-weight:600;text-align:center;"
    "border-radius:6px;border:1px solid var(--signin-accent);background:var(--signin-accent);color:var(--signin-accent-text);"
    "text-decoration:none}"
    "a.button:focus-visible{outline:2px solid var(--signin-accent);outline-offset:2px}"
)


def brand_html(look: SignInLook) -> str:
    """The logo and name above a page's heading; nothing when neither is set."""
    if not look.name and not look.logo:
        return ""
    logo = f'<img src="{html.escape(look.logo, quote=True)}" alt="">' if look.logo else ""
    return f'<div class="brand">{logo}<span>{html.escape(look.name)}</span></div>'


def render_signed_out_page(
    sign_in: str,
    *,
    heading: str,
    look: SignInLook,
    target_top: bool = False,
    script: str = "",
    nonce: str = "",
) -> str:
    """The page a signed-out person sees: the brand, one line, and one Sign in button."""
    target = ' target="_top"' if target_top else ""
    nonce_attr = f' nonce="{html.escape(nonce, quote=True)}"' if nonce else ""
    title = html.escape(look.name) if look.name else "Signed out"
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{title}</title><style{nonce_attr}>:root{{{look.css_variables()}}}{BASE_CSS}</style></head>"
        f"<body><main>{brand_html(look)}<h1>{html.escape(heading)}</h1>"
        f"<a id=\"kdcube-sign-in\" class=\"button\" href=\"{html.escape(sign_in, quote=True)}\"{target}>Sign in</a>"
        f"</main>{script}</body></html>"
    )


__all__ = ["BASE_CSS", "DEFAULT_COLORS", "SignInLook", "brand_html", "render_signed_out_page", "sign_in_look"]
