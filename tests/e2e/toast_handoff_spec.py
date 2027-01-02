"""A saved message belongs to the page on its way, not to a small update landing on the page being left (#1952).

A boosted save carries its message to the next page in the ``pl_toast`` cookie. A live check still out can land
between the save's answer and the new page; it must not show the message on the old page and lose it there.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

EMAIL = "handoff@example.com"

_SEND = """() => {
    document.cookie = 'pl_toast=' + encodeURIComponent(JSON.stringify([{message: 'Class updated.', type: 'success'}])) + '; path=/';
    window.__save = new XMLHttpRequest();
    document.body.dispatchEvent(new CustomEvent('htmx:beforeSend', {detail: {boosted: true, xhr: window.__save}}));
    document.body.dispatchEvent(new CustomEvent('htmx:afterRequest', {detail: {xhr: new XMLHttpRequest()}}));
    document.body.dispatchEvent(new CustomEvent('htmx:afterSettle', {detail: {}}));
}"""
_ARRIVE = """() => {
    document.body.dispatchEvent(new CustomEvent('htmx:afterRequest', {detail: {boosted: true, xhr: window.__save}}));
    document.body.dispatchEvent(new CustomEvent('htmx:afterSettle', {detail: {boosted: true}}));
}"""


def it_keeps_the_message_for_the_next_page_when_a_live_check_lands_first(live_server, page, login_via_code):
    MembershipPlanFactory()
    member = User.objects.create_user(username=EMAIL, email=EMAIL, password="x").member
    member.status = Member.Status.ACTIVE
    member.save()
    login_via_code(EMAIL)
    page.goto(f"{live_server.url}{reverse('hub_user_settings')}")
    message = page.locator(".plt-toast", has_text="Class updated.")

    page.evaluate(_SEND)
    assert "pl_toast=%5B" in page.evaluate("document.cookie")
    expect(message).to_have_count(0)

    page.evaluate(_ARRIVE)
    expect(message).to_be_visible()
    assert "pl_toast=%5B" not in page.evaluate("document.cookie")
