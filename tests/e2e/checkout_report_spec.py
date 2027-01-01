"""End to end (#1937): a visitor fills the class sign-up form part way in a real browser, and an admin sees where.

What the browser alone knows is proved here: the form opening, the part being typed in, and a press of Next
the browser refuses, which never becomes a submit. The rules behind the totals are
``tests/classes/checkout_visits_spec.py``.

Run with ``pytest -m e2e`` (deselected from the default suite).
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from classes.models import CheckoutCount, ClassOffering
from membership.models import Member
from tests.classes.seat_orders import paid_class
from tests.membership.factories import MembershipPlanFactory

ADMIN_EMAIL = "checkout-admin@example.com"


def _counts() -> dict[str, int]:
    return {row.key: row.count for row in CheckoutCount.objects.all()}


def _settled(page: Any) -> dict[str, int]:
    """The totals once every report the page has sent is answered."""
    page.wait_for_function("window.plCheckoutReports && window.plCheckoutReports.then(() => true)")
    return _counts()


def _open(page: Any, live_server: Any, offering: ClassOffering) -> None:
    page.goto(f"{live_server.url}{offering.register_path}")
    page.locator("#reg-form").wait_for()


def _press_next(page: Any) -> None:
    """Press Next on a form the browser refuses, which reports the press instead of sending the form."""
    _settled(page)  # so the response waited for is this press's own
    with page.expect_response(lambda response: response.url.endswith("/count/")):
        page.locator('#reg-form button[type="submit"]').click()


def describe_filling_the_form_part_way():
    def it_counts_what_the_visitor_did_and_an_admin_sees_it(page, live_server, login_via_code):
        offering = paid_class()
        _open(page, live_server, offering)
        assert _settled(page) == {"opened": 1}

        page.fill("#id_first_name", "Wren")
        page.fill("#id_last_name", "Ashdown")
        page.fill("#id_email", "wren@example.com")
        page.locator("#id_email").press("Tab")  # the price refresh is not another visit
        assert _settled(page) == {"opened": 1, "details": 1}

        page.reload()
        assert _settled(page) == {"opened": 1, "details": 1}

        for field, value in (("first_name", "Wren"), ("last_name", "Ashdown"), ("email", "wren@example.com")):
            page.fill(f"#id_{field}", value)
        _press_next(page)
        refused = {"opened": 1, "details": 1, "questions": 1, "waiver": 1, "next": 1, "not_signed": 1, "not_ticked": 1}
        assert _settled(page) == refused

        page.fill("#id_liability_signature", "Wren Ashdown")
        _press_next(page)
        assert _settled(page) == {**refused, "not_ticked": 2}

        MembershipPlanFactory()
        user = get_user_model().objects.create_user(username=ADMIN_EMAIL, email=ADMIN_EMAIL)
        Member.objects.filter(pk=user.member.pk).update(fog_role=Member.FogRole.ADMIN)
        user.member.refresh_from_db()
        user.member.sync_user_permissions()
        login_via_code(ADMIN_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_admin_tools')}")
        page.locator("[data-tool-checkout]").click()
        page.locator("[data-checkout-report-totals]").wait_for()
        expect(page.locator("[data-total=opened]")).to_have_text("1")
        expect(page.locator("[data-total=signed_up]")).to_have_text("0")
        expect(page.locator("[data-checkout-answer]")).to_contain_text("right after pressing Next")
        expect(page.locator("[data-checkout-report-table=reasons]")).to_contain_text("Waiver box not ticked")

    def it_counts_a_form_reached_by_a_boosted_link_and_binds_once(page, live_server):
        first, second = paid_class(title="Bowl Turning"), paid_class(title="Tablet Weaving")
        for opened, offering in enumerate((first, second), start=1):
            page.goto(f"{live_server.url}{offering.public_path}")
            page.evaluate(
                """(href) => {
                    window.sameDocument = true;
                    const link = Object.assign(document.createElement("a"), { href, textContent: "Register" });
                    link.id = "to-the-form";
                    document.querySelector(".cp-page").prepend(link);
                    window.htmx.process(link);
                }""",
                offering.register_path,
            )
            page.locator("#to-the-form").click()
            page.locator("#reg-form").wait_for()
            assert page.evaluate("window.sameDocument") is True
            page.wait_for_function("window.plCheckoutReports")
            assert _settled(page) == {"opened": opened}
        # The same document again, by the same road: still one listener, so one press is one refusal.
        page.evaluate("(href) => window.htmx.ajax('GET', href, 'body')", first.register_path)
        page.get_by_text("Bowl Turning").first.wait_for()
        page.locator("#reg-form").wait_for()
        _press_next(page)
        assert _settled(page)["not_signed"] == 1
