"""An SVG is accepted as a picture and refused as a document.

Project Board renders a diagram attached to a report, and until this existed no
diagram could ever reach that renderer: the preflight refused image/svg+xml as
an unsupported type, so the render path was unreachable and the refusal reached
the sender only as a 422 after five silent retries.

Allowing the type outright was not the fix. An SVG can run script, animate, and
fetch while it is being drawn, so a surface that renders an arbitrary one has
become an execution surface. Each case below is a construct that turns a
picture back into a page.
"""
from __future__ import annotations

import asyncio

from kdcube_ai_app.infra.gateway.safe_preflight import PreflightConfig, preflight_async

DRAWING = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 20">'
    b'<rect width="40" height="20" fill="#fff"/>'
    b'<text x="4" y="14" font-size="9">ok</text>'
    b"</svg>"
)


def _check(payload: bytes, **config):
    return asyncio.run(
        preflight_async(payload, "diagram.svg", "image/svg+xml", PreflightConfig(av_scan=False, **config))
    )


def test_a_plain_drawing_is_allowed():
    result = _check(DRAWING)
    assert result.allowed, list(result.reasons)
    assert result.meta["mime"] == "image/svg+xml"


def test_script_is_refused():
    result = _check(DRAWING.replace(b"<rect", b"<script>fetch('http://x/')</script><rect", 1))
    assert not result.allowed
    assert any("<script>" in reason for reason in result.reasons)


def test_an_event_attribute_is_refused():
    result = _check(DRAWING.replace(b"<svg ", b'<svg onload="alert(1)" ', 1))
    assert not result.allowed
    assert any("onload" in reason for reason in result.reasons)


def test_foreign_object_is_refused():
    result = _check(DRAWING.replace(b"<rect", b"<foreignObject/><rect", 1))
    assert not result.allowed
    assert any("foreignobject" in reason.lower() for reason in result.reasons)


def test_an_external_reference_is_refused():
    """Rendering would become a request from the reader's browser.

    That leaks who opened the report and when, to whoever hosts the URL, which
    is a disclosure the reader never agreed to and cannot see.
    """

    result = _check(DRAWING.replace(b"<rect", b'<image href="https://tracker.example/p.png"/><rect', 1))
    assert not result.allowed
    assert any("external" in reason for reason in result.reasons)


def test_a_script_uri_is_refused():
    result = _check(DRAWING.replace(b"<rect", b'<a href="javascript:alert(1)"/><rect', 1))
    assert not result.allowed
    assert any("script URI" in reason for reason in result.reasons)


def test_a_declared_entity_is_refused():
    """The shape of an XXE read, refused before the parser is asked to decide."""

    result = _check(b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]>' + DRAWING)
    assert not result.allowed
    assert any("DOCTYPE" in reason or "entity" in reason for reason in result.reasons)


def test_malformed_xml_is_refused_rather_than_guessed_at():
    result = _check(b"<svg><rect")
    assert not result.allowed


def test_policy_can_turn_svg_off_entirely():
    result = _check(DRAWING, allow_svg=False)
    assert not result.allowed
    assert any("policy" in reason for reason in result.reasons)


def test_an_oversized_svg_is_refused():
    result = _check(DRAWING + b"<!-- " + b"x" * 4096 + b" -->", svg_max_bytes=512)
    assert not result.allowed
    assert any("too large" in reason for reason in result.reasons)


# External references written as CSS. Shown in <img> nothing is fetched, but an SVG
# opened as a document, through <object> or inline, makes the reader's browser
# request the address, which tells whoever hosts it who opened the picture and when.


def _refused_through_css(payload: bytes) -> bool:
    result = _check(payload)
    return not result.allowed and any("through CSS" in reason for reason in result.reasons)


def test_an_import_in_a_style_sheet_is_refused():
    assert _refused_through_css(DRAWING.replace(b"<rect", b"<style>@import url(https://t.example/a.css);</style><rect", 1))
    assert _refused_through_css(DRAWING.replace(b"<rect", b'<style>@import "https://t.example/a.css";</style><rect', 1))


def test_a_url_in_a_style_sheet_is_refused():
    sheet = b"<style><![CDATA[rect { fill: url('https://t.example/p.png') }]]></style>"
    assert _refused_through_css(DRAWING.replace(b"<rect", sheet + b"<rect", 1))


def test_a_url_in_a_style_attribute_is_refused():
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'style="fill:url(https://t.example/p.png)"', 1))


def test_a_url_in_a_presentation_attribute_is_refused():
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'fill="url(https://t.example/p.png#g)"', 1))
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'filter="url(//t.example/f.svg#f)"', 1))


def test_an_image_set_with_a_bare_address_is_refused():
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b"style=\"background:image-set('https://t.example/p.png' 1x)\"", 1))


def test_a_disguised_url_is_read_as_the_browser_reads_it():
    """CSS escapes and comments are undone before the check."""

    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'style="fill:u\\72l(https://t.example/p.png)"', 1))
    assert _refused_through_css(DRAWING.replace(b"<rect", b"<style>@im\\70ort 'https://t.example/a.css';</style><rect", 1))
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'style="fill:/* x */url(https://t.example/p.png)"', 1))
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'style="fill:url(https://t.example/p.png"', 1))


def test_a_relative_or_file_reference_is_external_too():
    assert _refused_through_css(DRAWING.replace(b'fill="#fff"', b'fill="url(pattern.svg#p)"', 1))
    result = _check(DRAWING.replace(b"<rect", b'<use href="file:///etc/icons.svg#i"/><rect', 1))
    assert not result.allowed and any("external" in reason for reason in result.reasons)


def test_references_inside_the_picture_stay_allowed():
    """Gradients, patterns, markers and inline data are part of a drawing."""

    drawing = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 20">'
        b'<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient>'
        b'<marker id="m"><path d="M0 0L4 2L0 4z"/></marker></defs>'
        b"<style>.a { fill: url(#g); stroke: url( '#g' ) }</style>"
        b'<rect class="a" width="40" height="20" style="fill:url(&quot;#g&quot;)"/>'
        b'<path d="M0 0L40 20" fill="url(#g)" marker-end="url(#m)"/>'
        b'<use href="#m"/>'
        b'<image href="data:image/png;base64,iVBORw0KGgo="/>'
        b"</svg>"
    )
    result = _check(drawing)
    assert result.allowed, list(result.reasons)


def test_a_document_level_style_sheet_instruction_is_refused():
    """The default XML tree drops processing instructions, so they are refused at parsing."""

    for instruction in (
        b'<?xml-stylesheet type="text/css" href="https://t.example/a.css"?>',
        b'<?xml-stylesheet href="local.css"?>',
        b"<?php echo 1 ?>",
    ):
        result = _check(b'<?xml version="1.0" encoding="UTF-8"?>' + instruction + DRAWING)
        assert not result.allowed, instruction
        assert any("processing instruction" in reason for reason in result.reasons)
    inner = _check(DRAWING.replace(b"<rect", b'<?xml-stylesheet href="https://t.example/a.css"?><rect', 1))
    assert not inner.allowed


def test_the_xml_declaration_alone_is_not_an_instruction():
    result = _check(b'<?xml version="1.0" encoding="UTF-8"?>' + DRAWING)
    assert result.allowed, list(result.reasons)


def test_xml_base_is_refused_so_a_fragment_stays_local():
    """xml:base would turn url(#g) and href="#m" into requests to another address."""

    result = _check(DRAWING.replace(b"<svg ", b'<svg xml:base="https://t.example/" ', 1).replace(b'fill="#fff"', b'fill="url(#g)"', 1))
    assert not result.allowed
    assert any("xml:base" in reason for reason in result.reasons)
