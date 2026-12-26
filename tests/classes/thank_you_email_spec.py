"""The after class thank you email: once per seat, the morning after the class's last date."""

from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassOffering, Registration
from classes.tasks import class_thank_you_occurrences
from core.events.scheduler import run_daily
from core.models import EventDelivery, UserProfile
from core.services.email_queue import daily_email_sources

pytestmark = pytest.mark.django_db

REVIEW_URL = "https://g.page/r/CfZgCOUQ4RjOEBM/review"


def _local(day_offset: int, hour: int, minute: int = 0) -> datetime:
    """``day_offset`` days from today at ``hour`` Portland time, in UTC as ``timezone.now()`` returns it."""
    day = timezone.localdate() + timedelta(days=day_offset)
    return timezone.make_aware(datetime.combine(day, time(hour, minute))).astimezone(UTC)


@pytest.fixture(autouse=True)
def _morning_run() -> Iterator[None]:
    """Every case runs as the morning run does, at 6 AM Portland time today, unless it says otherwise."""
    with patch("django.utils.timezone.now", return_value=_local(0, 6)):
        yield


def _class(*, last_day: int = -1, days: tuple[int, ...] = (), status: str = ClassOffering.Status.PUBLISHED, **kw):
    """A class with a session on each of ``days`` (offsets from today) and its last one on ``last_day``, 6 to 9 PM."""
    kw.setdefault("title", "Intro to Welding")
    offering = ClassOfferingFactory(status=status, **kw)
    for day in (*days, last_day):
        ClassSessionFactory(class_offering=offering, starts_at=_local(day, 18), ends_at=_local(day, 21))
    return offering


def _seat(offering: ClassOffering, **kw) -> Registration:
    kw.setdefault("status", Registration.Status.CONFIRMED)
    kw.setdefault("first_name", "Robin")
    seat: Registration = RegistrationFactory(class_offering=offering, **kw)  # type: ignore[assignment]  # factory_boy returns the model
    return seat


def _send(now: datetime | None = None) -> int:
    return run_daily([class_thank_you_occurrences], now=now or timezone.now())


def describe_when_it_goes():
    def it_goes_the_morning_after_the_last_session():
        seat = _seat(_class(last_day=-1))
        assert _send() == 1
        assert [message.to for message in mail.outbox] == [[seat.email]]
        assert mail.outbox[0].subject == "Thanks for taking Intro to Welding"

    def it_waits_for_a_class_that_ended_today():
        _seat(_class(last_day=0))
        with patch("django.utils.timezone.now", return_value=_local(0, 23)):
            assert _send() == 0
        assert mail.outbox == []

    def it_waits_for_a_class_that_has_not_happened():
        _seat(_class(last_day=2))
        assert _send() == 0

    def it_waits_for_the_final_date_of_a_class_with_several():
        offering = _class(days=(-1,), last_day=6)
        _seat(offering)
        assert _send() == 0
        with patch("django.utils.timezone.now", return_value=_local(7, 6)):
            assert _send() == 1

    def it_catches_up_the_next_morning_after_a_missed_run():
        _seat(_class(last_day=-2))
        assert _send() == 1

    def it_never_goes_to_a_class_that_ended_before_that():
        # Nothing older than the catch up day goes out, so the first run after deploy
        # does not thank every student of every past class.
        _seat(_class(last_day=-3))
        _seat(_class(last_day=-30, title="Intro to Brazing"))
        assert _send() == 0
        assert mail.outbox == []

    def it_goes_once_however_many_runs():
        _seat(_class(last_day=-1))
        assert _send() == 1
        assert _send() == 0
        with patch("django.utils.timezone.now", return_value=_local(1, 6)):
            assert _send() == 0
        assert len(mail.outbox) == 1
        assert EventDelivery.objects.filter(event_key="classes.thank_you").count() == 1

    def it_is_listed_with_the_timed_emails():
        assert class_thank_you_occurrences in daily_email_sources()

    def it_rides_the_daily_reminders_job():
        from core.management.commands.send_daily_reminders import DAILY_SOURCES

        assert class_thank_you_occurrences in DAILY_SOURCES


def describe_who_gets_it():
    def it_skips_seats_nobody_holds():
        offering = _class(last_day=-1)
        for status in (
            Registration.Status.PENDING,
            Registration.Status.WAITLISTED,
            Registration.Status.CANCELLED,
            Registration.Status.REFUNDED,
        ):
            _seat(offering, status=status)
        held = _seat(offering)
        assert _send() == 1
        assert [message.to for message in mail.outbox] == [[held.email]]

    def it_skips_a_class_that_was_cancelled_or_never_went_live():
        _seat(_class(last_day=-1, status=ClassOffering.Status.CANCELLED))
        _seat(_class(last_day=-1, status=ClassOffering.Status.DRAFT, title="Intro to Brazing"))
        assert _send() == 0

    def it_skips_a_class_with_flexible_dates():
        _seat(_class(last_day=-1, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE))
        assert _send() == 0

    def it_skips_a_seat_cancelled_after_the_class_ran():
        seat = _seat(_class(last_day=-1))
        Registration.objects.filter(pk=seat.pk).update(status=Registration.Status.CANCELLED)
        assert _send() == 0

    def it_still_thanks_the_students_of_a_class_archived_after_it_ran():
        _seat(_class(last_day=-1, status=ClassOffering.Status.ARCHIVED))
        assert _send() == 1


def _body() -> str:
    assert len(mail.outbox) == 1
    return str(mail.outbox[0].body)


def _html() -> str:
    message = mail.outbox[0]
    assert isinstance(message, EmailMultiAlternatives)
    return str(message.alternatives[0][0])


def describe_what_it_says():
    def it_thanks_them_for_the_class_with_its_instructors():
        teacher = InstructorFactory(full_legal_name="Ana Diaz")
        other = InstructorFactory(full_legal_name="Bo Lee")
        offering = _class(last_day=-1, instructors=[teacher, other])
        _seat(offering)
        _send()
        body = _body()
        assert body.startswith("Hi Robin,")
        assert "Thank you for taking Intro to Welding with Ana Diaz and Bo Lee at Past Lives Makerspace." in body

    def it_leaves_out_with_when_nobody_is_listed():
        _seat(_class(last_day=-1, instructor=None))
        _send()
        assert "Thank you for taking Intro to Welding at Past Lives Makerspace." in _body()

    def it_asks_for_a_google_review():
        _seat(_class(last_day=-1))
        _send()
        body = _body()
        assert f"If you had a nice time, please leave us a Google review: {REVIEW_URL}" in body
        assert "Reviews make a big difference in helping the public find our instructors' classes." in body
        assert REVIEW_URL in _html()

    def it_reads_the_review_link_from_settings(settings):
        settings.GOOGLE_REVIEW_URL = "https://example.com/review"
        _seat(_class(last_day=-1))
        _send()
        assert "https://example.com/review" in _body()

    def it_signs_off_from_past_lives():
        _seat(_class(last_day=-1))
        _send()
        assert "Thank you,\nPast Lives Makerspace" in _body()


NEWSLETTER_LINE = "Sign up for our newsletter for new classes and events, twice a month:"


def describe_the_newsletter_line():
    def it_invites_someone_not_known_to_be_subscribed():
        _seat(_class(last_day=-1))
        _send()
        assert NEWSLETTER_LINE in _body()
        assert "pastlives.space/#footer-sections" in _body()
        assert "newsletter" in _html()

    def it_leaves_it_out_for_a_seat_that_subscribed():
        _seat(_class(last_day=-1), subscribed_to_mailchimp=True)
        _send()
        assert NEWSLETTER_LINE not in _body()
        assert "footer-sections" not in _html()

    def it_leaves_it_out_when_an_earlier_booking_at_that_address_subscribed():
        RegistrationFactory(email="robin@example.com", subscribed_to_mailchimp=True)
        _seat(_class(last_day=-1), email="Robin@Example.com")
        _send()
        assert NEWSLETTER_LINE not in _body()

    def it_leaves_it_out_for_an_account_that_subscribed():
        user = UserFactory()
        UserProfile.objects.update_or_create(user=user, defaults={"subscribed_to_mailchimp_at": timezone.now()})
        _seat(_class(last_day=-1), member=user.member)  # type: ignore[attr-defined]  # signal-made member
        _send()
        assert NEWSLETTER_LINE not in _body()
