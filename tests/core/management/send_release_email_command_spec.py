"""BDD specs for the ``send_release_email_test`` command: the release email to one inbox.

It renders the multi-line release email ``announce_release`` sends, so a ``--lines`` draft
previews what members get. Tests use the locmem outbox, never a real send.
"""

from __future__ import annotations


import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError


pytestmark = pytest.mark.django_db

# Stable feature titles from the real CHANGELOG, used to prove which lines an email spans.
V20_TITLE = "A home base when you sign in"  # a 0.20 feature
V21_TITLE = "Your notifications, cleaned up"  # a 0.21 feature


def _html_part(message) -> str:
    return next((content for content, mime in message.alternatives if mime == "text/html"), "")


def describe_send_release_email_test_command():
    def it_renders_the_spanned_email_to_one_address():
        mail.outbox.clear()

        call_command("send_release_email_test", to="me@x.com", lines="0.20,0.21")

        assert len(mail.outbox) == 1  # single-recipient draft, spine bypassed
        assert mail.outbox[0].to == ["me@x.com"]
        html = _html_part(mail.outbox[0])
        assert V20_TITLE in html  # the 0.20 + 0.21 span
        assert V21_TITLE in html

    def it_errors_on_a_malformed_lines_value():
        with pytest.raises(CommandError):
            call_command("send_release_email_test", to="me@x.com", lines="0.20.5")
