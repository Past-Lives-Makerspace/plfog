"""End-to-end: Log in with password, then Set your password (#1659, part 1).

A real browser opens Log in with password on the login page, signs in with the admin's temporary
password, is sent to Set your password before any other page, and lands in the portal after
picking its own. A wrong password keeps the form open with one generic error. Run with
``pytest -m e2e``.
"""

from __future__ import annotations

import re

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.cache import cache
from playwright.sync_api import Page, expect

from membership.models import Member
from tests.membership.factories import MembershipPlanFactory, acting_admin

EMAIL = "pw-e2e@example.com"
TEMP = "temp-pw-1659"


def _turned_on() -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username="pw-e2e", email=EMAIL)
    EmailAddress.objects.update_or_create(user=user, email=EMAIL, defaults={"verified": True, "primary": True})
    member = user.member
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["status"])
    member.set_password_sign_in(password=TEMP, shared_device=False, by=acting_admin())
    cache.clear()
    return user


def _sign_in(page: Page, base: str, password: str) -> None:
    page.goto(f"{base}/accounts/login/")
    page.get_by_text("Log in with password").click()
    page.fill("#id_password_login", EMAIL)
    page.fill("#id_password", password)
    page.locator("details form button[type=submit]").click()


def describe_log_in_with_password():
    def it_signs_in_and_asks_for_the_members_own_password_first(live_server, page: Page):
        user = _turned_on()
        _sign_in(page, live_server.url, TEMP)
        expect(page).to_have_url(re.compile(r"/accounts/password/choose/$"))

        page.goto(f"{live_server.url}/home/")
        expect(page).to_have_url(re.compile(r"/accounts/password/choose/$"))

        page.fill('input[name="new_password1"]', "Member-Picked-77")
        page.fill('input[name="new_password2"]', "Member-Picked-77")
        page.get_by_role("button", name="Save Password").click()
        expect(page).not_to_have_url(re.compile(r"/accounts/"))
        user.member.refresh_from_db()
        assert user.member.password_sign_in == Member.PasswordSignIn.CHOSEN

    def it_keeps_the_form_open_with_one_error_for_a_wrong_password(live_server, page: Page):
        _turned_on()
        _sign_in(page, live_server.url, "not-the-password")
        expect(page.locator("details.auth-password")).to_have_attribute("open", "")
        expect(page.get_by_role("alert")).to_have_text(
            "The email address and/or password you specified are not correct."
        )

    def it_shows_the_error_on_the_classes_look_too(live_server, page: Page, settings):
        # The classes look is boosted (hub/base.html); a boosted reply at the login path is
        # reloaded by hub_boot.js, which would drop the error, so the form is never boosted.
        _turned_on()
        settings.PUBLIC_HOSTS = ["localhost"]
        page.goto(f"{live_server.url}/accounts/login/")
        page.get_by_text("Log in with password").click()
        page.fill("#id_password_login", EMAIL)
        page.fill("#id_password", "not-the-password")
        page.locator("details form button[type=submit]").click()
        expect(page.locator("details.bk-auth-password")).to_have_attribute("open", "")
        expect(page.get_by_role("alert")).to_have_text(
            "The email address and/or password you specified are not correct."
        )
