"""End-to-end: Cancel on the self-serve cancel dialog leaves the registration alone (#1450).

The self-serve page sits under a body that htmx boosts, and a boosted submit ignored the form's
``onsubmit="return confirm(...)"``: answering Cancel on the dialog still posted the cancel. Since
#1450 a cancel 48 hours or more ahead also refunds, so a "no" that cancelled would move money.
The Django test client runs no JavaScript, so only a real browser can show the dialog is honoured.

Needs a browser. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, Registration

BUTTON = "form[data-self-cancel-form] button[type=submit]"


def _signup() -> Registration:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, slug="self-cancel-confirm")
    starts = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED, amount_paid_cents=0)


def _open(page, live_server, registration: Registration) -> None:
    page.goto(f"{live_server.url}{reverse('classes:my_registration', kwargs={'token': registration.self_serve_token})}")


def describe_the_self_serve_cancel_dialog():
    def it_leaves_the_registration_confirmed_when_the_dialog_is_dismissed(live_server, page):
        registration = _signup()
        _open(page, live_server, registration)
        seen: list[str] = []

        def dismiss(dialog) -> None:
            seen.append(dialog.message)
            dialog.dismiss()

        page.on("dialog", dismiss)
        posts: list[str] = []
        page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)

        page.locator(BUTTON).click()
        page.wait_for_timeout(1000)

        assert seen and seen[0].startswith("Cancel your registration?")
        assert not [url for url in posts if url.endswith("/cancel/")]
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_cancels_when_the_dialog_is_accepted(live_server, page):
        registration = _signup()
        _open(page, live_server, registration)
        page.on("dialog", lambda dialog: dialog.accept())

        with page.expect_navigation(url=re.compile(re.escape(registration.self_serve_token))):
            page.locator(BUTTON).click()

        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
