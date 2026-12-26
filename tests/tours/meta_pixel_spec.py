"""BDD specs for the Meta Pixel on the facility tour site (tours.pastlives.space).

The pixel counts tour bookings for PLM's Meta ads: a PageView on the booking page (the day and time
picker and the form) and on the confirmation, and one ``Schedule`` per booking on the confirmation.
The confirmation lives at ``/tour/booked/``, an address with no token, because Meta's script sends
the page's address. It never runs on a booking's own pages (``/tour/b/<token>/``, its Reschedule and
Cancel), the front desk kiosk, sign in, the member portal's tour screens, or anywhere when
``META_PIXEL_ID`` is unset. The event carries nothing about the visitor.
"""

from __future__ import annotations

import json
from datetime import UTC, date, timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.analytics import meta_pixel_serves
from membership.models import Member
from tests.tours.conftest import signed_in
from tests.tours.factories import TourBookingFactory, TourHoursFactory, local
from tours.models import FacilityTourSettings, TourBooking

pytestmark = pytest.mark.django_db

HOST = "tours.pastlives.space"
PIXEL_ID = "1234567890"
FBEVENTS = "connect.facebook.net/en_US/fbevents.js"
EVENT_TAG = '<script id="pl-meta-event" type="application/json">'
RULES_TAG = '<script id="pl-meta-pixel-rules" type="application/json">'
BOOKED = reverse("tours_public:booked")


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> None:
    cache.clear()


@pytest.fixture
def pixel(settings) -> None:
    settings.META_PIXEL_ID = PIXEL_ID


def _day() -> date:
    return timezone.localdate() + timedelta(days=4)


@pytest.fixture
def hours(guide: Member) -> Any:
    return TourHoursFactory(guide=guide, weekday=_day().weekday(), seats=4)


def _key(guide: Member, hour: int = 16) -> str:
    return f"{guide.pk}-{local(_day(), hour).astimezone(UTC):%Y%m%dT%H%MZ}"


def _client() -> Client:
    return Client(HTTP_HOST=HOST)


def _post(guide: Member) -> dict[str, str]:
    return {
        "tour": _key(guide),
        "name": "Sam Rivera",
        "email": "sam@example.com",
        "phone": "503 555 0142",
        "party_size": "2",
    }


def _event(body: str) -> dict[str, Any] | None:
    """The page's one pixel event, or None."""
    if EVENT_TAG not in body:
        return None
    assert body.count(EVENT_TAG) == 1
    start = body.index(EVENT_TAG) + len(EVENT_TAG)
    return json.loads(body[start : body.index("</script>", start)])


def _rules(body: str) -> dict[str, Any]:
    start = body.index(RULES_TAG) + len(RULES_TAG)
    return json.loads(body[start : body.index("</script>", start)])


def _book(client: Client, guide: Member) -> TourBooking:
    response = client.post("/", _post(guide))
    assert response.status_code == 302
    assert response["Location"] == BOOKED
    return TourBooking.objects.get()


def describe_the_pages_it_runs_on():
    def it_loads_once_on_the_day_and_time_picker(pixel: None, guide: Member, hours: Any):
        body = _client().get(f"/?date={_day():%Y-%m-%d}").content.decode()

        assert body.count(FBEVENTS) == 1
        assert body.count(f"fbq('init', '{PIXEL_ID}')") == 1
        assert _event(body) is None

    def it_loads_on_the_booking_form(pixel: None, guide: Member, hours: Any):
        body = _client().get(f"/?tour={_key(guide)}").content.decode()

        assert "data-tour-form" in body
        assert FBEVENTS in body

    def it_loads_on_the_confirmation(pixel: None, guide: Member, hours: Any):
        client = _client()
        _book(client, guide)

        assert FBEVENTS in client.get(BOOKED).content.decode()

    def it_hands_the_browser_the_tour_sites_rules(pixel: None, guide: Member, hours: Any):
        rules = _rules(_client().get("/").content.decode())

        assert rules["exact"] == ["/"]
        assert rules["prefixes"] == ["/tour/"]
        assert "/tour/b/" in rules["excluded"]
        assert "/classes/" not in rules["prefixes"]

    def it_sends_no_personal_data(pixel: None, guide: Member, hours: Any):
        body = _client().get("/").content.decode()

        assert f"fbq('init', '{PIXEL_ID}')" in body
        assert f"fbq('set', 'autoConfig', false, '{PIXEL_ID}')" in body
        assert "fbq.disablePushState = true" in body

    def it_loads_nothing_from_meta_when_unset(settings, guide: Member, hours: Any):
        settings.META_PIXEL_ID = ""

        body = _client().get("/").content.decode()

        assert "facebook" not in body
        assert "fbq(" not in body


def describe_the_pages_it_never_runs_on():
    def it_is_absent_from_a_bookings_own_pages(pixel: None, guide: Member):
        booking = TourBookingFactory(guide=guide, starts_at=timezone.now() + timedelta(days=3))
        token = booking.self_serve_token
        client = _client()

        for name in ("manage", "reschedule", "cancel"):
            response = client.get(reverse(f"tours_public:{name}", args=[token]))
            assert response.status_code == 200, name
            assert FBEVENTS not in response.content.decode(), name
        landing = client.get(f"{reverse('tours_public:manage', args=[token])}?booked=1").content.decode()
        assert FBEVENTS not in landing

    def it_is_absent_from_an_unknown_token(pixel: None):
        response = _client().get(reverse("tours_public:manage", args=["not-a-token"]))

        assert response.status_code == 404
        assert FBEVENTS not in response.content.decode()

    def it_is_absent_from_sign_in(pixel: None):
        response = _client().get(reverse("account_login"))

        assert response.status_code == 200
        assert FBEVENTS not in response.content.decode()

    def it_is_absent_from_the_front_desk_kiosk(pixel: None, guide: Member, hours: Any):
        rules = FacilityTourSettings.load()
        rules.rotate_kiosk_key()
        rules.refresh_from_db()
        client = _client()
        client.get(f"/kiosk/?key={rules.kiosk_key}")

        for path in ("/kiosk/", f"/kiosk/book/?tour={_key(guide)}"):
            response = client.get(path)
            assert response.status_code == 200, path
            assert FBEVENTS not in response.content.decode(), path

    def it_is_absent_from_the_tour_guides_screens_on_the_members_host(pixel: None, guide: Member):
        response = signed_in(guide).get(reverse("tours:upcoming"))

        assert response.status_code == 200
        assert FBEVENTS not in response.content.decode()


def describe_meta_pixel_serves_on_the_tour_site():
    def it_serves_the_booking_page_and_the_confirmation():
        assert meta_pixel_serves("/", "tours")
        assert meta_pixel_serves("/tour/", "tours")
        assert meta_pixel_serves("/tour/booked/", "tours")

    def it_refuses_a_bookings_token_pages():
        assert not meta_pixel_serves("/tour/b/abc123/", "tours")
        assert not meta_pixel_serves("/tour/b/abc123/reschedule/", "tours")
        assert not meta_pixel_serves("/tour/b/abc123/cancel/", "tours")

    def it_refuses_the_kiosk_and_sign_in():
        assert not meta_pixel_serves("/kiosk/", "tours")
        assert not meta_pixel_serves("/kiosk/book/", "tours")
        assert not meta_pixel_serves("/accounts/login/", "tours")

    def it_keeps_each_sites_pages_to_its_own_host():
        assert not meta_pixel_serves("/classes/", "tours")
        assert not meta_pixel_serves("/", "public")
        assert not meta_pixel_serves("/tour/", "public")
        assert not meta_pixel_serves("/", "members")
        assert not meta_pixel_serves("/classes/", "members")


def describe_the_schedule_event():
    def it_fires_once_per_booking_on_the_confirmation(pixel: None, guide: Member, hours: Any):
        client = _client()
        _book(client, guide)

        first = _event(client.get(BOOKED).content.decode())
        again = _event(client.get(BOOKED).content.decode())

        assert first == {"name": "Schedule", "data": {"content_name": "Facility Tour"}, "drop_params": []}
        assert again is None

    def it_carries_nothing_about_the_visitor(pixel: None, guide: Member, hours: Any):
        client = _client()
        booking = _book(client, guide)

        body = client.get(BOOKED).content.decode()
        payload = json.dumps(_event(body))

        for secret in ("Sam", "Rivera", "sam@example.com", "503", booking.self_serve_token, '"2"'):
            assert secret not in payload, secret
        assert "party" not in payload

    def it_fires_again_for_a_second_booking(pixel: None, guide: Member, hours: Any):
        client = _client()
        _book(client, guide)
        client.get(BOOKED)
        second = TourBookingFactory(guide=guide, starts_at=local(_day(), 17))
        session = client.session
        session["tours_booked_pks"] = [*session["tours_booked_pks"], second.pk]
        session.save()

        assert _event(client.get(BOOKED).content.decode()) is not None

    def it_is_not_fired_on_the_booking_form(pixel: None, guide: Member, hours: Any):
        assert _event(_client().get(f"/?tour={_key(guide)}").content.decode()) is None

    def it_writes_nothing_to_the_session_without_the_setting(settings, guide: Member, hours: Any):
        settings.META_PIXEL_ID = ""
        client = _client()
        _book(client, guide)

        assert _event(client.get(BOOKED).content.decode()) is None
        assert "tours_meta_scheduled" not in client.session


def describe_the_confirmation_page():
    def it_shows_the_booking_just_made(guide: Member, hours: Any):
        client = _client()
        _book(client, guide)

        body = client.get(BOOKED).content.decode()

        assert "You're Booked</h1>" in body
        assert "data-tour-confirmed>We emailed sam@example.com a confirmation" in body
        assert 'data-tour-step="confirm"' in body
        assert "data-tour-draft-clear" in body
        assert "data-tour-reschedule>Reschedule</a>" in body

    def it_sends_a_browser_that_booked_nothing_to_the_booking_page(guide: Member):
        TourBookingFactory(guide=guide)

        response = _client().get(BOOKED)

        assert response.status_code == 302
        assert response["Location"] == "/"

    def it_sends_a_browser_whose_booking_is_gone_to_the_booking_page(guide: Member, hours: Any):
        client = _client()
        _book(client, guide)
        TourBooking.objects.all().delete()

        response = client.get(BOOKED)

        assert response.status_code == 302
        assert response["Location"] == "/"

    def it_404s_on_the_members_host(guide: Member):
        assert signed_in(guide).get(BOOKED).status_code == 404
