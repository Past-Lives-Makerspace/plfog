"""Unanswered orientation requests auto-decline (#1469).

The 15 minute sweep declines every request still unconfirmed 72 hours after it was made, or at
its start time if that comes sooner, free or paid, releasing any card hold and emailing the
member that nobody answered in time. A card hold's own deadline still applies when it comes
first (``orientation_card_hold_spec``). Every sweep is handed its ``now``, so nothing here
depends on the time of day the suite runs.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.utils import timezone

from core.models import SiteActivity
from membership import orientations
from membership.models import OrientationBooking, OrientationSlot
from tests.membership.factories import (
    GuildOrientationSettingsFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)
from tests.membership.stripe_intents import CANCEL, intent

pytestmark = pytest.mark.django_db

Status = OrientationBooking.Status
WINDOW = OrientationBooking.UNANSWERED_WINDOW
NO_ANSWER = "Nobody confirmed your request in time, so we closed it."


def _slot(starts_at: datetime, price_cents: int = 0) -> OrientationSlot:
    settings_obj = GuildOrientationSettingsFactory()
    OrientationTypeFactory(guild=settings_obj.guild, price_cents=price_cents)
    return OrientationSlotFactory(guild=settings_obj.guild, starts_at=starts_at, ends_at=starts_at + timedelta(hours=1))


def _request(
    *, asked: datetime, starts_at: datetime, status: str = Status.REQUESTED, **fields: object
) -> OrientationBooking:
    """A request made at ``asked`` for a slot starting at ``starts_at``; free unless ``fields`` say otherwise."""
    booking = OrientationBookingFactory(slot=_slot(starts_at), status=status, **fields)
    OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=asked)
    booking.refresh_from_db()
    return booking


def _declined_emails(booking: OrientationBooking) -> list[EmailMessage]:
    return [
        m
        for m in mail.outbox
        if booking.member.primary_email in m.to and "about your orientation request" in m.subject.lower()
    ]


def _status(booking: OrientationBooking) -> str:
    booking.refresh_from_db()
    return booking.status


def describe_the_unanswered_request_sweep():
    def it_declines_a_free_request_unanswered_for_72_hours():
        now = timezone.now()
        booking = _request(asked=now - WINDOW - timedelta(minutes=1), starts_at=now + timedelta(days=5))
        mail.outbox.clear()

        assert orientations.release_unconfirmed_holds(now=now) == (1, 0)

        assert _status(booking) == Status.DECLINED
        (declined,) = _declined_emails(booking)
        assert NO_ANSWER in declined.body
        assert "hold" not in declined.body.lower()
        activity = SiteActivity.objects.get(kind=SiteActivity.Kind.ORIENTATION_DECLINED)
        assert activity.payload == {"automatic": True, "note": "Nobody confirmed the request in time."}

    def it_leaves_a_free_request_still_inside_72_hours():
        now = timezone.now()
        booking = _request(asked=now - WINDOW + timedelta(minutes=1), starts_at=now + timedelta(days=5))

        assert orientations.release_unconfirmed_holds(now=now) == (0, 0)
        assert _status(booking) == Status.REQUESTED

    def it_declines_a_paid_request_unanswered_for_72_hours_and_releases_its_hold():
        now = timezone.now()
        booking = _request(
            asked=now - WINDOW - timedelta(minutes=5),
            starts_at=now + timedelta(days=5),
            authorized_cents=15000,
            authorized_at=now - WINDOW - timedelta(minutes=1),
            hold_release_by=now + timedelta(days=3),
            stripe_payment_id="pi_hold",
        )
        mail.outbox.clear()

        with patch(CANCEL, return_value=intent("canceled")) as cancel:
            assert orientations.release_unconfirmed_holds(now=now) == (1, 0)

        cancel.assert_called_once_with(payment_intent_id="pi_hold")
        booking.refresh_from_db()
        assert (booking.status, booking.hold_state) == (Status.DECLINED, "released")
        (declined,) = _declined_emails(booking)
        assert NO_ANSWER in declined.body
        assert "We released the $150 hold on your card. You were not charged." in declined.body

    def it_declines_at_the_start_when_the_orientation_starts_sooner_than_72_hours():
        now = timezone.now()
        start = now + timedelta(hours=5)
        booking = _request(asked=now - timedelta(hours=1), starts_at=start)

        assert orientations.release_unconfirmed_holds(now=start - timedelta(minutes=1)) == (0, 0)
        assert orientations.release_unconfirmed_holds(now=start) == (1, 0)

        assert _status(booking) == Status.DECLINED
        assert NO_ANSWER in _declined_emails(booking)[0].body

    def it_emails_only_the_member():
        now = timezone.now()
        booking = _request(asked=now - WINDOW - timedelta(hours=1), starts_at=now + timedelta(days=5))
        mail.outbox.clear()

        orientations.release_unconfirmed_holds(now=now)

        assert mail.outbox
        assert all(m.to == [booking.member.primary_email] for m in mail.outbox)

    def it_declines_a_request_whose_time_passed_before_deploy_once_with_the_email():
        now = timezone.now()
        booking = _request(asked=now - timedelta(days=35), starts_at=now - timedelta(days=31))
        mail.outbox.clear()

        assert orientations.release_unconfirmed_holds(now=now) == (1, 0)
        assert orientations.release_unconfirmed_holds(now=now + timedelta(minutes=15)) == (0, 0)

        assert _status(booking) == Status.DECLINED
        (declined,) = _declined_emails(booking)
        assert NO_ANSWER in declined.body

    @patch("billing.refunds.issue_refund")
    def it_refunds_a_request_paid_in_full_before_card_holds(mock_issue: MagicMock):
        now = timezone.now()
        booking = _request(
            asked=now - timedelta(days=35),
            starts_at=now - timedelta(days=31),
            amount_paid_cents=15000,
            stripe_payment_id="pi_old",
        )

        assert orientations.release_unconfirmed_holds(now=now) == (1, 0)

        assert _status(booking) == Status.DECLINED
        mock_issue.assert_called_once()

    def it_never_declines_a_checkout_still_in_progress():
        now = timezone.now()
        booking = _request(
            asked=now - timedelta(days=5), starts_at=now - timedelta(days=1), status=Status.PENDING_PAYMENT
        )

        assert orientations.release_unconfirmed_holds(now=now) == (0, 0)
        assert _status(booking) == Status.PENDING_PAYMENT
