# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""A letter that has only HTML is read line by line, without what is never shown."""

from email.message import EmailMessage

import pytest

from kdcube_ai_app.apps.chat.sdk.integrations.email import icloud

PAGE = "<html><head><style>p{color:red}</style></head><body><p>Open on Sunday</p><script>run()</script><p>from 10</p></body></html>"


@pytest.mark.parametrize("several_parts", [False, True])
def test_a_letter_of_html_alone_is_its_text(several_parts):
    letter = EmailMessage()
    letter.set_content(PAGE, subtype="html")
    if several_parts:
        letter.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="plan.pdf")
    assert [line.strip() for line in icloud._plain_text_from_message(letter).splitlines() if line.strip()] == ["Open on Sunday", "from 10"]
