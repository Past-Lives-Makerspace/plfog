"""Send Reminder (#1722): a guide sends the visitor's tour reminder now from an Upcoming tour's menu."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from core.events.scheduler import run_daily
from core.models import EventDelivery
from membership.models import Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, local
from tours.models import TourBooking
from tours.notify import (
    ReminderAlreadySentError,
    ReminderNotSentError,
    reminder_period,
    reminders_sent,
    send_reminder,
    tour_day_label,
    tour_reminder_occurrences,
)

pytestmark = pytest.mark.django_db

UPCOMING = reverse("tours:upcoming")
HTMX = {"HTTP_HX_REQUEST": "true"}


def _url(booking: TourBooking) -> str:
    return reverse("tours:booking_reminder", args=[booking.pk])


def _soon(guide: Member | None, hours: float = 5, **kwargs: Any) -> TourBooking:
    """A booked tour starting ``hours`` from now (an hour long)."""
    starts = timezone.now() + timedelta(hours=hours)
    kwargs.setdefault("visitor_name", "Sam Rivera")
    kwargs.setdefault("visitor_email", "sam@example.com")
    kwargs.setdefault("status", TourBooking.Status.BOOKED)
    return TourBookingFactory(guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1), **kwargs)


def _toast(response: Any) -> dict[str, str]:
    return json.loads(response["HX-Trigger"])["showToast"]


def _reminders() -> list[Any]:
    return [message for message in mail.outbox if message.subject.startswith("Reminder: your Past Lives tour is")]


@pytest.fixture
def dayzie(db) -> Member:
    return make_guide(full_legal_name="Dayzie Day", preferred_name="Dayzie")


def describe_the_upcoming_menu():
    def it_offers_send_reminder_to_the_tours_guide(dayzie: Member):
        booking = _soon(dayzie)
        content = signed_in(dayzie).get(UPCOMING).content.decode()
        assert f'data-tour-reminder="{booking.pk}"' in content
        assert 'hx-disabled-elt="find button"' in content

    def it_offers_it_to_an_admin_on_any_tour(admin: Member, dayzie: Member):
        booking = _soon(dayzie)
        assert f'data-tour-reminder="{booking.pk}"' in signed_in(admin).get(UPCOMING).content.decode()

    def it_hides_it_from_another_guide(dayzie: Member):
        booking = _soon(dayzie)
        other = make_guide(full_legal_name="Otto Other")
        content = signed_in(other).get(UPCOMING).content.decode()
        assert f'data-tour-reminder="{booking.pk}"' not in content
        assert f"tour-reminder-{booking.pk}" not in content

    def it_hides_it_on_a_request_and_a_walk_in_with_no_email(dayzie: Member):
        request = _soon(dayzie, status=TourBooking.Status.PENDING)
        no_email = _soon(dayzie, visitor_email="", visitor_phone="5035550100")
        content = signed_in(dayzie).get(UPCOMING).content.decode()
        assert f'data-tour-reminder="{request.pk}"' not in content
        assert f'data-tour-reminder="{no_email.pk}"' not in content

    def it_offers_send_again_behind_a_confirm_once_sent(dayzie: Member):
        booking = _soon(dayzie)
        send_reminder(booking)
        content = signed_in(dayzie).get(UPCOMING).content.decode()
        assert f'data-tour-reminder-again="{booking.pk}"' in content
        assert f'data-tour-reminder="{booking.pk}"' not in content
        assert f"$dispatch('open-confirm', 'tour-reminder-{booking.pk}')" in content
        assert "Send the Reminder Again?" in content
        assert f'hx-post="{_url(booking)}"' in content

    def it_renders_the_confirm_before_the_first_send_so_the_swapped_row_can_open_it(dayzie: Member):
        _soon(dayzie)
        assert "Send the Reminder Again?" in signed_in(dayzie).get(UPCOMING).content.decode()


def describe_send_reminder_view():
    def it_emails_the_visitor_the_reminder_with_the_invite(dayzie: Member):
        booking = _soon(dayzie)
        response = signed_in(dayzie).post(_url(booking), **HTMX)
        assert response.status_code == 200
        (sent,) = _reminders()
        assert sent.to == ["sam@example.com"]
        assert sent.attachments[0].get_param("method") == "REQUEST"
        assert f"Reminder: your Past Lives tour is {timezone.localtime(booking.starts_at):%a}" in sent.subject

    def it_swaps_the_row_with_a_toast_and_offers_send_again(dayzie: Member):
        booking = _soon(dayzie)
        response = signed_in(dayzie).post(_url(booking), **HTMX)
        assert _toast(response) == {"message": "Reminder sent to Sam Rivera.", "type": "success"}
        content = response.content.decode()
        assert content.strip().startswith("<tr")
        assert f'data-tour-reminder-again="{booking.pk}"' in content

    def it_sends_once_on_a_double_click_and_says_when_it_went(dayzie: Member):
        booking = _soon(dayzie)
        client = signed_in(dayzie)
        client.post(_url(booking), **HTMX)
        response = client.post(_url(booking), **HTMX)
        assert len(_reminders()) == 1
        today = timezone.localtime()
        assert _toast(response) == {"message": f"The reminder already went on {today:%b} {today.day}.", "type": "info"}

    def it_sends_again_on_the_confirmed_post(dayzie: Member):
        booking = _soon(dayzie)
        client = signed_in(dayzie)
        client.post(_url(booking), **HTMX)
        response = client.post(_url(booking), {"again": "1"}, **HTMX)
        assert _toast(response)["type"] == "success"
        assert len(_reminders()) == 2

    def it_redirects_a_plain_post_to_the_upcoming_tab_with_a_flash(dayzie: Member):
        booking = _soon(dayzie, visitor_name="Pia Park")
        response = signed_in(dayzie).post(_url(booking))
        assert (response.status_code, response["Location"]) == (302, UPCOMING)
        assert [str(m) for m in get_messages(response.wsgi_request)] == ["Reminder sent to Pia Park."]

    def it_refuses_another_guides_crafted_post(dayzie: Member):
        booking = _soon(dayzie)
        other = make_guide(full_legal_name="Otto Other")
        assert signed_in(other).post(_url(booking), **HTMX).status_code == 403
        assert mail.outbox == []

    def it_refuses_a_request_a_cancelled_or_started_tour_and_one_with_no_email(dayzie: Member):
        refused = [
            _soon(dayzie, status=TourBooking.Status.PENDING),
            _soon(dayzie, status=TourBooking.Status.CANCELLED),
            _soon(dayzie, hours=-0.5),
            _soon(dayzie, visitor_email="", visitor_phone="5035550100"),
        ]
        client = signed_in(dayzie)
        assert [client.post(_url(booking), **HTMX).status_code for booking in refused] == [400, 400, 400, 400]
        assert _reminders() == []

    def it_says_so_and_counts_nothing_when_the_send_fails(dayzie: Member):
        booking = _soon(dayzie)
        with patch("core.email._deliver", side_effect=OSError("smtp down")):
            response = signed_in(dayzie).post(_url(booking), **HTMX)
        assert _toast(response) == {"message": "The reminder did not send. Try again in a moment.", "type": "error"}
        assert reminders_sent([booking]) == {}
        assert f'data-tour-reminder="{booking.pk}"' in response.content.decode()


def describe_send_reminder():
    def it_raises_when_this_starts_reminder_already_went(dayzie: Member):
        booking = _soon(dayzie)
        send_reminder(booking)
        with pytest.raises(ReminderAlreadySentError):
            send_reminder(booking)

    def it_raises_when_the_send_fails(dayzie: Member):
        booking = _soon(dayzie)
        with patch("core.email._deliver", side_effect=OSError("smtp down")), pytest.raises(ReminderNotSentError):
            send_reminder(booking)

    def it_keeps_a_send_again_off_the_first_sends_slot(dayzie: Member):
        booking = _soon(dayzie)
        send_reminder(booking)
        first = reminders_sent([booking])[booking.pk]
        send_reminder(booking, again=True)
        assert reminders_sent([booking]) == {booking.pk: first}
        assert EventDelivery.objects.filter(period__startswith=f"tour:{booking.pk}:reminder:").count() == 2

    def it_reminds_a_moved_tour_afresh(dayzie: Member):
        booking = _soon(dayzie)
        send_reminder(booking)
        booking.starts_at += timedelta(hours=1)
        booking.ends_at += timedelta(hours=1)
        booking.save()
        assert reminders_sent([booking]) == {}
        send_reminder(booking)
        assert len(_reminders()) == 2


def describe_the_morning_run():
    def it_skips_a_tour_reminded_by_hand(dayzie: Member):
        tuesday = date(2030, 1, 8)
        booking = TourBookingFactory(guide=dayzie, starts_at=local(tuesday, 16), visitor_email="sam@example.com")
        send_reminder(booking)
        assert run_daily([tour_reminder_occurrences], now=local(tuesday - timedelta(days=1), 6)) == 0
        assert len(_reminders()) == 1

    def it_takes_one_slot_whatever_zone_the_start_is_held_in(dayzie: Member):
        tuesday = date(2030, 1, 8)
        booking = TourBookingFactory(guide=dayzie, starts_at=local(tuesday, 16), visitor_email="sam@example.com")
        assert reminder_period(booking) == f"tour:{booking.pk}:reminder:20300109T0000Z"
        booking.refresh_from_db()
        assert reminder_period(booking) == f"tour:{booking.pk}:reminder:20300109T0000Z"

    def it_says_the_day_relative_to_its_own_run(dayzie: Member):
        tuesday = date(2030, 1, 8)
        TourBookingFactory(guide=dayzie, starts_at=local(tuesday, 16), visitor_email="sam@example.com")
        run_daily([tour_reminder_occurrences], now=local(tuesday - timedelta(days=1), 6))
        assert "your tour of Past Lives Makerspace is tomorrow!" in _reminders()[0].body


def describe_tour_day_label():
    def it_says_today_tomorrow_or_the_day():
        tuesday = date(2030, 1, 8)
        now = local(tuesday, 9)
        assert tour_day_label(local(tuesday, 16), now) == "today"
        assert tour_day_label(local(tuesday + timedelta(days=1), 16), now) == "tomorrow"
        assert tour_day_label(local(tuesday + timedelta(days=3), 16), now) == "on Fri, Jan 11"

    def it_puts_the_day_in_the_email(dayzie: Member):
        booking = _soon(dayzie, hours=1)
        send_reminder(booking)
        label = tour_day_label(booking.starts_at, timezone.now())
        (sent,) = _reminders()
        assert f"your tour of Past Lives Makerspace is {label}!" in sent.body
        assert f"Your tour is {label}!" in sent.alternatives[0][0]


def describe_reminders_sent():
    def it_is_empty_for_no_bookings():
        assert reminders_sent([]) == {}

    def it_keeps_the_earliest_send_when_two_share_a_start(dayzie: Member):
        booking = _soon(dayzie)
        send_reminder(booking)
        period = EventDelivery.objects.get().period
        early = timezone.now() - timedelta(days=1)
        EventDelivery.objects.create(
            event_key="tour.visitor_update", target_ref="email:x@example.com", channel="email", period=period
        )
        EventDelivery.objects.filter(target_ref="email:x@example.com").update(created_at=early)
        assert reminders_sent([booking]) == {booking.pk: early}
        EventDelivery.objects.create(
            event_key="tour.visitor_update", target_ref="email:y@example.com", channel="email", period=period
        )
        assert reminders_sent([booking]) == {booking.pk: early}
