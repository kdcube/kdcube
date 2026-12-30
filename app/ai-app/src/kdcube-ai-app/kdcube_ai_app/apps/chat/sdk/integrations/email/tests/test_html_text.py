# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""What a page of HTML says in plain words, however it is written, and without taking long over it."""

import time
from email.message import EmailMessage

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import email_html_to_text, icloud
from kdcube_ai_app.apps.chat.sdk.integrations.email.delivery import HTML_MOST


@pytest.mark.parametrize("piece", ["<!--", "<style>", "<", "<a", "<a>", "</", "<style></styl", "\n ", "<head><!--", "< ", "&lt", '<a b="', "<a b='>", "&"])
def test_no_letter_takes_long(piece):
    page = piece * (1_000_000 // len(piece))
    letter = EmailMessage()
    letter.set_content(page, subtype="html")
    for read, given in ((email_html_to_text, page), (icloud._plain_text_from_message, letter)):
        began = time.perf_counter()
        read(given)
        assert time.perf_counter() - began < 1


@pytest.mark.parametrize("page, text", [
    ("a < b and c > d", "a < b and c > d"), ("one<br>two<BR/>three", "one\ntwo\nthree"), ("<STYLE type=x>p{}</Style >seen", "seen"),
    ("before<!-- <p>hidden</p> -->after", "before after"), ("open <!-- to the end", "open <!-- to the end"), ("<style>never closed", "never closed"),
    ("half a <b", "half a <b"), ("", ""), ("5 &lt; 6 &amp; 7", "5 < 6 & 7"), ("<header>shown</header>", "shown")])
def test_what_is_text_stays(page, text):
    assert email_html_to_text(page) == text


def test_a_letter_is_read_up_to_a_limit():
    assert len(email_html_to_text("a" * (HTML_MOST + 5))) == HTML_MOST


def _in_two_parts(page: str) -> EmailMessage:
    """A letter whose words stand only in its page, beside a picture: this one is read through the page's own words."""
    letter = EmailMessage()
    letter.set_content(page, subtype="html")
    letter.add_attachment(b"x", maintype="image", subtype="png", filename="a.png")
    return letter


@pytest.mark.parametrize("piece", ["<", "<!--", '<a b="', "&#9", "&#"])
def test_a_letter_in_parts_takes_no_longer(piece):
    letter = _in_two_parts(piece * (1_000_000 // len(piece)))
    began = time.perf_counter()
    icloud._plain_text_from_message(letter)
    assert time.perf_counter() - began < 1


@pytest.mark.parametrize("page, text", [
    ("a &#" + "9" * 5000 + "; b", "a \ufffd b"), ("a &#" + "0" * 5000 + "65; b", "a A b"), ("a &#" + "9" * 5000, "a \ufffd"),
    ("a &#x" + "f" * 5000 + "; b", "a \ufffd b"), ("&#65;&#0065;&#x41;&#128512;", "AAA\U0001f600")])
def test_no_number_of_a_sign_stops_the_reading(page, text):
    assert email_html_to_text(page) == text
    assert icloud._plain_text_from_message(_in_two_parts(page)) == text


def test_a_letter_stays_readable_when_its_page_cannot_be_read(monkeypatch):
    def breaks(page):
        raise ValueError("a letter nobody thought of")

    monkeypatch.setattr(icloud, "email_html_to_text", breaks)
    assert icloud._plain_text_from_message(_in_two_parts("<p>the shelves\nare green</p>")) == "<p>the shelves are green</p>"
