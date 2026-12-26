"""End-to-end: what the Meta Pixel queues on the class site, in a real browser.

The pixel's privacy rules run client-side (an hx-boost navigation never asks the server), so only a
browser can prove them. These specs block Meta's script and read ``window.fbq.queue``, where the base
code queues every call until fbevents.js arrives: nothing leaves the harness, and the assertions read
exactly what Meta would have been handed. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from django.urls import reverse
from django.utils import timezone

PIXEL_ID = "1234567890"


def _setup(live_server: Any, page: Any, settings: Any) -> None:
    settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
    settings.META_PIXEL_ID = PIXEL_ID
    page.route("https://connect.facebook.net/**", lambda route: route.abort())


def _queue(page: Any) -> list[list[Any]]:
    return page.evaluate("() => (window.fbq && window.fbq.queue || []).map(a => Array.from(a))")


def _tracked(page: Any) -> list[list[Any]]:
    return [call[1:] for call in _queue(page) if call[0] == "track"]


def _offering(**fields: Any) -> Any:
    from classes.factories import ClassOfferingFactory, ClassSessionFactory
    from classes.models import ClassOffering

    fields.setdefault("status", ClassOffering.Status.PUBLISHED)
    offering = ClassOfferingFactory(**fields)
    start = timezone.now() + timedelta(days=6)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def describe_the_meta_pixel_in_a_browser():
    def it_sends_a_page_view_then_the_class_on_a_class_page(live_server, page, settings):
        _setup(live_server, page, settings)
        offering = _offering(title="Forge Basics", slug="forge-basics")

        page.goto(f"{live_server.url}{offering.public_path}")

        assert ["init", PIXEL_ID] in _queue(page)
        assert _tracked(page) == [
            ["PageView"],
            [
                "ViewContent",
                {"content_name": "Forge Basics", "content_ids": [str(offering.pk)], "content_type": "product"},
            ],
        ]

    def it_sends_a_page_view_for_a_boosted_navigation(live_server, page, settings):
        _setup(live_server, page, settings)
        offering = _offering(title="Forge Basics", slug="forge-basics")
        page.goto(f"{live_server.url}{reverse('classes:public_list')}")

        page.locator(f'a[href="{offering.public_path}"]').first.click()
        page.wait_for_url(f"**{offering.public_path}")
        page.wait_for_function("() => window.fbq.queue.filter(a => a[0] === 'track').length >= 3")

        assert [call[0] for call in _tracked(page)] == ["PageView", "PageView", "ViewContent"]

    def it_sends_nothing_for_a_catalog_search(live_server, page, settings):
        _setup(live_server, page, settings)
        _offering()

        page.goto(f"{live_server.url}{reverse('classes:public_list')}?q=someone@example.com")

        assert _tracked(page) == []

    def it_takes_the_token_off_the_thank_you_page_before_the_purchase(live_server, page, settings):
        from classes.factories import RegistrationFactory
        from classes.models import Registration

        _setup(live_server, page, settings)
        offering = _offering(title="Forge Basics", slug="forge-basics", price_cents=4500)
        row = RegistrationFactory(
            class_offering=offering, member=None, status=Registration.Status.CONFIRMED, amount_paid_cents=4500
        )
        # The browser that booked it: the register view's session list, set the way it sets it.
        page.goto(f"{live_server.url}{reverse('classes:public_list')}")
        from django.contrib.sessions.backends.db import SessionStore

        session = SessionStore()
        session["classes_registration_pks"] = [row.pk]
        session.create()
        page.context.add_cookies(
            [{"name": settings.SESSION_COOKIE_NAME, "value": session.session_key, "url": live_server.url}]
        )
        success = reverse("classes:register_success", kwargs=offering.register_kwargs)

        page.goto(f"{live_server.url}{success}?reg={row.self_serve_token}")

        assert row.self_serve_token not in page.url
        assert row.self_serve_token not in str(_queue(page))
        assert _tracked(page) == [
            ["PageView"],
            [
                "Purchase",
                {
                    "content_name": "Forge Basics",
                    "content_ids": [str(offering.pk)],
                    "content_type": "product",
                    "num_items": 1,
                    "value": 45,
                    "currency": "USD",
                },
            ],
        ]


def describe_the_meta_pixel_on_the_tour_site():
    """tours.pastlives.space: PageView on the booking page and the confirmation, one Schedule per booking."""

    def _tours(live_server: Any, page: Any, settings: Any) -> Any:
        from tests.e2e.tour_booking_spec import _make_guide
        from tests.tours.factories import TourHoursFactory

        settings.TOURS_HOSTS = [urlparse(live_server.url).hostname]
        settings.TOURS_BASE_URL = live_server.url
        settings.META_PIXEL_ID = PIXEL_ID
        page.route("https://connect.facebook.net/**", lambda route: route.abort())
        guide = _make_guide()
        day = timezone.localdate() + timedelta(days=4)
        TourHoursFactory(guide=guide, weekday=day.weekday(), seats=4)
        return day, guide

    def it_counts_a_booking_once_and_sends_nothing_about_the_visitor(live_server, page, settings):
        from tours.models import TourBooking

        day, _ = _tours(live_server, page, settings)
        page.goto(f"{live_server.url}/?date={day:%Y-%m-%d}")
        assert ["init", PIXEL_ID] in _queue(page)
        assert _tracked(page) == [["PageView"]]

        page.locator(".pl-tourpub__time").filter(has_text="4:00 PM").click()
        page.locator("[data-tour-form]").wait_for()
        page.locator('input[name="name"]').fill("Sam Rivera")
        page.locator('input[name="email"]').fill("sam.rivera@example.com")
        page.locator('input[name="phone"]').fill("503 555 0142")
        with page.expect_navigation():
            page.locator("[data-tour-form] button[type=submit]").click()
        page.locator("[data-tour-confirmed]").wait_for()

        booking = TourBooking.objects.get()
        assert page.url == f"{live_server.url}/tour/booked/"
        assert _tracked(page)[-2:] == [["PageView"], ["Schedule", {"content_name": "Facility Tour"}]]
        queued = str(_queue(page))
        for secret in (booking.self_serve_token, "Sam", "sam.rivera", "555"):
            assert secret not in queued, secret

        page.reload()
        page.locator("[data-tour-confirmed]").wait_for()
        assert _tracked(page) == [["PageView"]]

    def it_sends_nothing_on_a_bookings_own_pages(live_server, page, settings):
        from tests.tours.factories import TourBookingFactory

        _, guide = _tours(live_server, page, settings)
        booking = TourBookingFactory(guide=guide, starts_at=timezone.now() + timedelta(days=3))
        for path in ("", "reschedule/", "cancel/"):
            page.goto(f"{live_server.url}/tour/b/{booking.self_serve_token}/{path}")
            assert _queue(page) == [], path

        # The booking page reached from a token page sends nothing either: Meta would read the referrer.
        page.goto(f"{live_server.url}/tour/b/{booking.self_serve_token}/")
        page.evaluate("() => { window.location.href = '/'; }")
        page.wait_for_url(f"{live_server.url}/")
        assert _tracked(page) == []
