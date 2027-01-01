# SPDX-License-Identifier: MIT

"""A page is written by anybody: taking the pictures out of it, or finding its date, takes no longer the stranger it is."""

import time

import pytest

from kdcube_ai_app.apps.chat.sdk.tools.web.web_extractors import _strip_data_image_embeds
from kdcube_ai_app.tools.scrap_utils import _parse_human_date

ONE_MB = 1_000_000
PIECES = ("![", "![](data:image", "![a](data:image/png", "[", "<", "<img ", "<img src=", "<img src=\"data:image", "<img src='data:image\"",
          " src=\"data:image\"", "src='data:image'", "<img src=\"data:image\"", "<img>", "\"", ">", " ")


@pytest.mark.parametrize("piece", PIECES)
@pytest.mark.parametrize("before", ("", "<img ", "<img src=\"data:image/png,"))
@pytest.mark.parametrize("after", ("", ">", "\U0001f642>"))
def test_one_mb_takes_less_than_a_second(piece, before, after):
    page = before + (piece * (ONE_MB // len(piece) + 1))[:ONE_MB] + after
    began = time.perf_counter()
    _strip_data_image_embeds(page)
    assert time.perf_counter() - began < 1


@pytest.mark.parametrize("piece", ("a", "1", " ", "May 1", "May 1, "))
def test_a_date_of_one_mb_takes_less_than_a_second(piece):
    began = time.perf_counter()
    _parse_human_date((piece * ONE_MB)[:ONE_MB])
    assert time.perf_counter() - began < 1


@pytest.mark.parametrize(("page", "left"), (
    ("a ![x](data:image/png;base64,AA==) b", "a  b"),
    ("a ![x]( data:image/png;base64,AA==) b", "a  b"),
    ("a ![x](https://books.test/a.png) b", "a ![x](https://books.test/a.png) b"),
    ("a <img alt='x' src=\"data:image/png;base64,AA==\" width=1> b", "a  b"),
    ("a <IMG SRC='DATA:image/png;base64,AA=='/> b", "a  b"),
    ("a <img src=\"data:image/svg+xml;utf8,<svg width=1></svg>\" alt=1> b", "a  b"),
    ("a <img src=\"https://books.test/a.png\"> b", "a <img src=\"https://books.test/a.png\"> b"),
    ("a <img src=\"https://books.test/a.png\"> b <img src=\"data:image/png,A\"> c", "a <img src=\"https://books.test/a.png\"> b  c"),
    ("a <img src=\"data:image/png,A\"><img src=\"data:image/png,B\"> c", "a  c"),
    ("write src=\"data:image/png\" there <b>", "write src=\"data:image/png\" there <b>"),
    ("a <img src=\"data:image/png,A", "a <img src=\"data:image/png,A"),
    ("src=\"data:image never ends <img src='data:image/png,A'> c", "src=\"data:image never ends  c"),
    ("", ""),
))
def test_only_pictures_that_stand_in_the_page_itself_go(page, left):
    assert _strip_data_image_embeds(page) == left


def test_many_sources_without_a_picture_stay_quick():
    page = "src=\"data:image\" " * 500_000 + "\U0001f642>"   # 8 MB: looked through twice, it would take minutes
    began = time.perf_counter()
    assert _strip_data_image_embeds(page) == page
    assert time.perf_counter() - began < 5


def test_a_date_is_still_found():
    assert _parse_human_date("Published on September 19, 2025 by Ana") == "2025-09-19"
    assert _parse_human_date("no date") is None
