"""BDD specs for a class's minimum signups (#1182).

An instructor sets a minimum beside Capacity; a day before registration closes the instructors
of a class still under it are warned; when registration closes still under it, the class
cancels itself and every paid signup is refunded in full. Page assertions anchor on markup
(a data attribute, a class name), never on copy the changelog could carry (STANDARDS.md section 8).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.exceptions import AlreadyRefundedError, RefundError
from billing.models import PaymentRefund
from classes.composer import step_for_field
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.forms import (
    close_would_cancel_message,
    MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE,
    ClassOfferingForm,
    TeachClassOfferingForm,
    TeachPublishedClassForm,
)
from classes.models import MINIMUM_SIGNUPS_CANCEL_REASON, ClassOffering, Registration
from classes.spec.live_edit import live_facts
from classes.tasks import (
    build_minimum_warning_occurrence,
    cancel_classes_under_minimum,
    enforce_class_minimums,
    minimum_warning_occurrences,
    refund_cancelled_class_payment,
)
from core.models import EventDelivery, Notification
from core.scheduled_jobs import JOBS_BY_KEY, Cadence
from core.services.email_queue import daily_email_sources
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

_serial = count(1)


def _send_warnings(now: datetime) -> int:
    """Send the warnings due in the day from ``now``, as the morning run would; return how many went."""
    return sum(1 for o in minimum_warning_occurrences(now, now + timedelta(days=1)) if o.fire().delivery_count)


def _instructor() -> Member:
    n = next(_serial)
    return InstructorFactory(
        user=UserFactory(username=f"min-teacher-{n}@example.com", email=f"min-teacher-{n}@example.com"),
        instructor_slug=f"min-teacher-{n}",
    )


def _paid(offering: ClassOffering, **overrides: Any) -> Registration:
    n = next(_serial)
    defaults: dict[str, Any] = {
        "class_offering": offering,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 5000,
        "stripe_payment_id": f"pi_min_{n}",
        "email": f"signup-{n}@example.com",
    }
    defaults.update(overrides)
    return RegistrationFactory(**defaults)


def _live_class(
    *,
    starts_in: timedelta,
    minimum: int | None = 4,
    cutoff: int | None = 48,
    confirmed: int = 1,
    **overrides: Any,
) -> ClassOffering:
    """A live dated class starting ``starts_in`` from now with ``confirmed`` paid signups."""
    offering = ClassOfferingFactory(
        status=ClassOffering.Status.PUBLISHED,
        minimum_signups=minimum,
        registration_cutoff_hours=cutoff,
        **overrides,
    )
    starts = timezone.now() + starts_in
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    for _ in range(confirmed):
        _paid(offering)
    return offering


def _closed_class(**kwargs: Any) -> ClassOffering:
    """Registration closed 8 hours ago (48h cutoff, first session 40h out), so the sweep decides it."""
    return _live_class(starts_in=timedelta(hours=40), **kwargs)


def _composer_data(**overrides: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "title": "Forge Basics",
        "category": str(CategoryFactory().pk),
        "instructors": [str(InstructorFactory().pk)],
        "description": "Hands-on intro.",
        "price_cents": "100.00",
        "capacity": "6",
        "scheduling_model": ClassOffering.SchedulingModel.FIXED,
        "scheduling_type": ClassOffering.SchedulingType.SINGLE_SESSION,
        "registration_cutoff_enabled": "on",
        "registration_cutoff_hours": "48",
    }
    data.update(overrides)
    return data


def _live_data(offering: ClassOffering, **overrides: str) -> dict[str, str]:
    return {**live_facts(offering), "description": "A hands-on class.", **overrides}


def _stripe_ok(**kwargs: Any) -> dict[str, Any]:
    return {"id": f"re_min_{next(_serial)}", "status": "succeeded", "amount": kwargs["amount_cents"]}


@pytest.fixture(autouse=True)
def mock_create() -> Any:
    """Stripe's refund call, answering each refund succeeded."""
    with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
        yield mocked


@pytest.fixture
def sweep(django_capture_on_commit_callbacks: Any) -> Any:
    """Run the cancel sweep and then its queued refund tasks, as the worker would after the commit."""

    def run(now: datetime) -> int:
        with django_capture_on_commit_callbacks(execute=True):
            return cancel_classes_under_minimum(now)

    return run


@pytest.fixture(params=[TeachClassOfferingForm, ClassOfferingForm], ids=["teach", "admin"])
def composer_form(request: pytest.FixtureRequest) -> type[TeachClassOfferingForm] | type[ClassOfferingForm]:
    return request.param


def describe_setting_the_minimum():
    """AC1: Minimum signups beside Capacity when building or editing a class, live ones too."""

    def it_sits_on_step_3_with_capacity():
        assert step_for_field("minimum_signups") == step_for_field("capacity") == 3

    def it_saves_from_the_composer(composer_form):
        form = composer_form(data=_composer_data(minimum_signups="3"))
        assert form.is_valid(), form.errors
        assert form.save().minimum_signups == 3

    def it_stores_blank_as_no_minimum(composer_form):
        form = composer_form(data=_composer_data(minimum_signups=""))
        assert form.is_valid(), form.errors
        assert form.save().minimum_signups is None

    def it_stores_zero_as_no_minimum(composer_form):
        form = composer_form(data=_composer_data(minimum_signups="0"))
        assert form.is_valid(), form.errors
        assert form.save().minimum_signups is None

    def it_stores_none_for_a_flexible_class(composer_form):
        data = _composer_data(minimum_signups="3", scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        form = composer_form(data=data)
        assert form.is_valid(), form.errors
        assert form.save().minimum_signups is None

    def it_starts_a_new_class_at_one(composer_form):
        assert composer_form().initial["minimum_signups"] == 1

    def it_keeps_a_saved_class_at_its_own_minimum(composer_form):
        offering = ClassOfferingFactory(minimum_signups=None)
        assert composer_form(instance=offering).initial["minimum_signups"] is None

    def it_stores_none_when_the_starting_one_is_left_on_a_class_with_the_cutoff_off(composer_form):
        data = _composer_data(minimum_signups="1")
        del data["registration_cutoff_enabled"]
        form = composer_form(data=data)
        assert form.is_valid(), form.errors
        assert form.save().minimum_signups is None

    def it_refuses_a_saved_minimum_left_alone_when_the_cutoff_goes_off(composer_form):
        offering = ClassOfferingFactory(minimum_signups=3)
        data = _composer_data(minimum_signups="3")
        del data["registration_cutoff_enabled"]
        form = composer_form(data=data, instance=offering)
        assert not form.is_valid()
        assert form.errors["minimum_signups"] == [MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE]
        offering.refresh_from_db()
        assert offering.minimum_signups == 3

    def it_renders_one_in_the_new_class_composer(client: Client):
        client.force_login(_instructor().user)
        html = client.get(reverse("classes:teach_class_create")).content.decode()
        box = html[html.index('name="minimum_signups"') :]
        assert box[: box.index(">")].count('value="1"') == 1

    def it_saves_on_a_live_class():
        offering = _live_class(starts_in=timedelta(days=10), minimum=None)
        form = TeachPublishedClassForm(
            data=_live_data(offering, minimum_signups="2"), instance=offering, can_edit_dates=True
        )
        assert form.is_valid(), form.errors
        form.save()
        offering.refresh_from_db()
        assert offering.minimum_signups == 2

    def it_has_no_box_on_a_live_flexible_class():
        offering = ClassOfferingFactory(
            status=ClassOffering.Status.PUBLISHED, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE
        )
        assert "minimum_signups" not in TeachPublishedClassForm(instance=offering).fields

    def it_renders_in_the_closing_choice_under_capacity_in_the_composer(client: Client):
        instructor = _instructor()
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_class_create")).content.decode()
        seats = html[html.index('data-seats-block="fixed"') : html.index('data-seats-block="flexible"')]
        assert (
            seats.index('name="capacity"')
            < seats.index("data-registration-cutoff")
            < seats.index('name="minimum_signups"')
        )
        assert "pl-seats-pair" not in html

    def it_renders_in_the_closing_choice_under_capacity_on_the_live_edit_page(client: Client):
        instructor = _instructor()
        offering = _live_class(starts_in=timedelta(days=10), instructor=instructor)
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk})).content.decode()
        assert (
            html.index('name="capacity"')
            < html.index("data-registration-cutoff")
            < html.index('name="minimum_signups"')
        )
        assert html.count('name="minimum_signups"') == 1


def describe_refusing_a_minimum():
    """AC2: never over Capacity, needs the cutoff on, and locked once registration has closed."""

    def it_refuses_more_than_the_capacity_on_the_composer(composer_form):
        form = composer_form(data=_composer_data(capacity="5", minimum_signups="6"))
        assert not form.is_valid()
        assert form.errors["minimum_signups"] == ["The minimum cannot be more than the class's 5 seats."]

    def it_accepts_a_minimum_equal_to_the_capacity(composer_form):
        form = composer_form(data=_composer_data(capacity="5", minimum_signups="5"))
        assert form.is_valid(), form.errors

    def it_refuses_a_minimum_with_the_cutoff_off_on_the_composer(composer_form):
        data = _composer_data(minimum_signups="3")
        del data["registration_cutoff_enabled"]
        form = composer_form(data=data)
        assert not form.is_valid()
        assert form.errors["minimum_signups"] == [MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE]

    def it_leaves_a_bad_hours_box_to_its_own_error(composer_form):
        form = composer_form(data=_composer_data(minimum_signups="3", registration_cutoff_hours="0"))
        assert not form.is_valid()
        assert "registration_cutoff_hours" in form.errors
        assert "minimum_signups" not in form.errors

    def it_refuses_more_than_the_capacity_on_a_live_class():
        offering = _live_class(starts_in=timedelta(days=10), minimum=None)
        form = TeachPublishedClassForm(
            data=_live_data(offering, capacity="3", minimum_signups="4"), instance=offering, can_edit_dates=True
        )
        assert not form.is_valid()
        assert form.errors["minimum_signups"] == ["The minimum cannot be more than the class's 3 seats."]

    def it_refuses_a_minimum_on_a_live_class_with_the_cutoff_off():
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, cutoff=None)
        form = TeachPublishedClassForm(
            data=_live_data(offering, minimum_signups="2"), instance=offering, can_edit_dates=True
        )
        assert not form.is_valid()
        assert form.errors["minimum_signups"] == [MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE]

    def describe_once_registration_has_closed():
        # #1827: nothing locks after the close, for anyone; the guard refuses only a cancel.
        def it_leaves_the_admin_composers_box_and_switch_open():
            form = ClassOfferingForm(instance=_closed_class(minimum=2))
            assert form.fields["minimum_signups"].disabled is False
            assert form.fields["minimum_signups_enabled"].disabled is False

        def it_saves_a_lower_minimum_from_the_admin_composer():
            offering = _closed_class(minimum=2, confirmed=3)
            form, formset = _admin_post(
                offering, cutoff="48", starts_at=offering.sessions.get().starts_at, minimum_signups="1"
            )
            assert form.accepts_registration_close(formset) is True
            form.save()
            offering.refresh_from_db()
            assert offering.minimum_signups == 1

        def it_refuses_an_admin_minimum_that_would_cancel_the_class():
            offering = _closed_class(minimum=2, confirmed=3)
            form, formset = _admin_post(
                offering, cutoff="48", starts_at=offering.sessions.get().starts_at, minimum_signups="5"
            )
            assert form.accepts_registration_close(formset) is False
            assert form.errors["minimum_signups"] == [
                close_would_cancel_message(signed_up=3, minimum=5, already_closed=True)
            ]

        def it_leaves_the_box_open_for_the_classs_own_instructors():
            offering = _closed_class(minimum=2, confirmed=3)
            form = TeachPublishedClassForm(instance=offering, can_edit_dates=True)
            assert form.fields["minimum_signups"].disabled is False

        def it_saves_a_lower_minimum_after_the_close():
            offering = _closed_class(minimum=2, confirmed=3)
            form = TeachPublishedClassForm(
                data=_live_data(offering, minimum_signups="1"), instance=offering, can_edit_dates=True
            )
            assert form.is_valid(), form.errors
            assert form.accepts_registration_close(None)
            form.save()
            offering.refresh_from_db()
            assert offering.minimum_signups == 1

        def it_leaves_the_box_open_before_the_close():
            offering = _live_class(starts_in=timedelta(days=10), minimum=2)
            assert ClassOfferingForm(instance=offering).fields["minimum_signups"].disabled is False

        def it_never_locks_a_draft():
            offering = _closed_class(minimum=2)
            offering.status = ClassOffering.Status.DRAFT
            assert offering.minimum_signups_locked is False


def describe_the_warning():
    """AC3: a day before registration closes, each instructor of a class under its minimum gets one email."""

    def _warned_class(**kwargs: Any) -> ClassOffering:
        # Registration closes 24h05m from now (48h cutoff), so the warning fires 5 minutes in.
        return _live_class(starts_in=timedelta(hours=72, minutes=5), **kwargs)

    def it_emails_each_instructor_once_with_the_count_minimum_and_time():
        first, second = _instructor(), _instructor()
        offering = _warned_class(minimum=4, confirmed=1, instructors=[first, second])
        mail.outbox.clear()
        now = timezone.now()
        assert _send_warnings(now) == 1
        warnings = [m for m in mail.outbox if offering.title in m.subject and "more signups" in m.subject]
        assert sorted(address for m in warnings for address in m.to) == sorted([first.user.email, second.user.email])
        body = warnings[0].body
        assert "has 1 confirmed signups" in body
        assert "It needs 4 to run, so 3 more" in body
        decided = offering.registration_closes_at
        assert decided is not None
        assert timezone.localtime(decided).strftime("%B %-d at %-I:%M %p") in body

    def describe_saying_which_date_it_is_about():
        """#1955: an instructor with several runs of one class can tell which one is short."""

        # 8:30 PM and 6:00 PM in Portland, where the UTC date is already the next day.
        FIRST_RUN = datetime(2027, 11, 21, 4, 30, tzinfo=UTC)
        SECOND_RUN = datetime(2027, 11, 22, 2, 0, tzinfo=UTC)

        def _run(teacher: Member, starts_at: datetime) -> ClassOffering:
            offering = ClassOfferingFactory(
                title="Make Two Mugs",
                slug=f"make-two-mugs-{starts_at:%m-%d}",
                status=ClassOffering.Status.PUBLISHED,
                minimum_signups=4,
                registration_cutoff_hours=48,
                instructors=[teacher],
            )
            # The later session first: the warning names the earliest one, not the first added.
            for start in (starts_at + timedelta(days=7), starts_at):
                ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
            return offering

        def _warn() -> None:
            mail.outbox.clear()
            for occurrence in minimum_warning_occurrences(FIRST_RUN - timedelta(days=4), SECOND_RUN):
                occurrence.fire()

        def _html(message: Any) -> str:
            return next(content for content, mimetype in message.alternatives if mimetype == "text/html")

        def it_gives_the_first_date_in_the_subject_and_the_date_and_time_in_the_first_sentence():
            _run(_instructor(), FIRST_RUN)
            _warn()
            (message,) = mail.outbox
            assert message.subject == "Make Two Mugs on Saturday, November 20 needs 4 more signups to run"
            when = "on Saturday, November 20 at 8:30 PM has 0 confirmed signups."
            assert f"Your class Make Two Mugs {when}" in message.body
            assert f"Your class <strong>Make Two Mugs</strong> {when}" in _html(message)
            closes = "registration closes on"
            assert f"{closes} Thursday, November 18 at 8:30 PM" in message.body
            assert f"{closes} <strong>Thursday, November 18 at 8:30 PM</strong>" in _html(message)

        def it_gives_the_first_date_in_the_notification():
            teacher = _instructor()
            _run(teacher, FIRST_RUN)
            _warn()
            notification = Notification.objects.get(user=teacher.user)
            assert notification.title == "Make Two Mugs on Saturday, November 20 needs 4 more signups"

        def it_tells_two_runs_with_one_title_apart():
            teacher = _instructor()
            _run(teacher, FIRST_RUN)
            _run(teacher, SECOND_RUN)
            _warn()
            assert sorted(m.subject for m in mail.outbox) == [
                "Make Two Mugs on Saturday, November 20 needs 4 more signups to run",
                "Make Two Mugs on Sunday, November 21 needs 4 more signups to run",
            ]
            assert sorted(Notification.objects.filter(user=teacher.user).values_list("title", flat=True)) == [
                "Make Two Mugs on Saturday, November 20 needs 4 more signups",
                "Make Two Mugs on Sunday, November 21 needs 4 more signups",
            ]

        def it_reads_whole_for_a_class_with_no_dates():
            teacher = _instructor()
            offering = ClassOfferingFactory(title="Make Two Mugs", minimum_signups=4, instructors=[teacher])
            # The daily source lists dated classes only, so the annotations are set by hand.
            offering.first_session_at = None  # type: ignore[attr-defined]
            offering.minimum_decided_at = FIRST_RUN  # type: ignore[attr-defined]
            offering.confirmed_signups = 1  # type: ignore[attr-defined]
            mail.outbox.clear()
            build_minimum_warning_occurrence(offering).fire()
            (message,) = mail.outbox
            assert message.subject == "Make Two Mugs needs 3 more signups to run"
            assert "Your class Make Two Mugs has 1 confirmed signups." in message.body
            assert "Your class <strong>Make Two Mugs</strong> has 1 confirmed signups." in _html(message)
            notification = Notification.objects.get(user=teacher.user)
            assert notification.title == "Make Two Mugs needs 3 more signups"
            for text in (message.subject, message.body, _html(message), notification.title, notification.body):
                assert "[missing" not in text
                assert "None" not in text

    def it_sends_nothing_more_on_a_later_run():
        _warned_class(minimum=4, confirmed=1)
        now = timezone.now()
        _send_warnings(now)
        assert _send_warnings(now) == 0

    def it_skips_a_class_at_its_minimum():
        _warned_class(minimum=2, confirmed=2)
        now = timezone.now()
        assert list(minimum_warning_occurrences(now, now + timedelta(days=1))) == []

    def it_skips_a_class_whose_warning_falls_after_the_next_run():
        # Closes 56 hours out (48h cutoff), so its warning is 32 hours out: tomorrow's batch.
        _live_class(starts_in=timedelta(hours=104), minimum=4, confirmed=1)
        now = timezone.now()
        assert list(minimum_warning_occurrences(now, now + timedelta(days=1))) == []

    def it_refuses_to_build_a_warning_without_a_minimum():
        offering = ClassOfferingFactory(minimum_signups=None)
        offering.minimum_decided_at = timezone.now()  # type: ignore[attr-defined]
        offering.confirmed_signups = 0  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match="no minimum"):
            build_minimum_warning_occurrence(offering)

    def it_is_listed_with_the_timed_emails():
        from classes.tasks import minimum_warning_occurrences as source

        assert source in daily_email_sources()


def describe_cancelling_at_the_close():
    """AC4 and AC5: still under at the close, the class cancels itself and every paid signup is refunded."""

    def it_cancels_through_cancel_with_the_reason_and_tells_registrants(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=2)
        emails = sorted(offering.registrations.values_list("email", flat=True))
        mail.outbox.clear()
        assert sweep(timezone.now()) == 1
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.CANCELLED
        assert offering.cancellation_reason == MINIMUM_SIGNUPS_CANCEL_REASON
        assert offering.cancelled_by is None
        assert EventDelivery.objects.filter(
            event_key="class_cancelled", period=f"offering:{offering.pk}:cancelled"
        ).exists()
        told = sorted({a for m in mail.outbox if MINIMUM_SIGNUPS_CANCEL_REASON in m.body for a in m.to})
        assert told == emails

    def it_cancels_a_class_once_however_often_the_sweep_runs(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=1)
        now = timezone.now()
        assert sweep(now) == 1
        assert sweep(now) == 0
        assert offering.cancel_for_minimum(now) is False
        assert mock_create.call_count == 1

    def it_does_not_count_a_class_another_run_took_first(mock_create, sweep):
        _closed_class(minimum=4, confirmed=1)
        with patch.object(ClassOffering, "cancel_for_minimum", return_value=False):
            assert sweep(timezone.now()) == 0

    def it_refunds_every_paid_site_signup_in_full(mock_create, sweep):
        offering = _closed_class(minimum=5, confirmed=2)
        eventbrite = _paid(offering, source=Registration.Source.EVENTBRITE, stripe_payment_id="")
        free = _paid(offering, amount_paid_cents=0, stripe_payment_id="")
        sweep(timezone.now())
        site = offering.registrations.exclude(pk__in=[eventbrite.pk, free.pk])
        for registration in site:
            refund = registration.refunds.get()
            assert (refund.status, refund.amount_cents) == (PaymentRefund.Status.SUCCEEDED, 5000)
            assert refund.reason == MINIMUM_SIGNUPS_CANCEL_REASON
            assert registration.status == Registration.Status.REFUNDED
        assert not PaymentRefund.objects.filter(registration__in=[eventbrite, free]).exists()

    def it_gives_back_a_signup_paid_wholly_with_credit(mock_create, sweep):
        from django.contrib.auth.models import User

        from billing.models import Credit

        offering = _closed_class(minimum=5, confirmed=0)
        member = User.objects.create_user(username="credit-payer").member
        credit_only = _paid(offering, stripe_payment_id="", credit_cents=5000, member=member)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-5000, member=member, kind=Credit.Kind.SPENT, registration=credit_only
        )
        sweep(timezone.now())
        refund = credit_only.refunds.get()
        assert (refund.status, refund.credit_cents) == (PaymentRefund.Status.SUCCEEDED, 5000)
        assert Credit.objects.filter(registration=credit_only, kind=Credit.Kind.RESTORED).get().amount == 5000
        mock_create.assert_not_called()

    def it_does_not_send_the_manual_refund_notice(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=1)
        sweep(timezone.now())
        assert not EventDelivery.objects.filter(
            event_key="class_cancelled_admin_notice", target_ref__contains=str(offering.pk)
        ).exists()
        assert not EventDelivery.objects.filter(event_key="class_cancelled_admin_notice").exists()

    def it_alerts_billing_when_stripe_refuses_and_still_refunds_the_rest(mock_create, sweep):
        import stripe

        offering = _closed_class(minimum=5, confirmed=2)
        refused, ok = offering.registrations.order_by("pk")
        mock_create.side_effect = lambda **kw: (
            (_ for _ in ()).throw(stripe.InvalidRequestError("card closed", param=None))
            if kw["payment_intent_id"] == refused.stripe_payment_id
            else _stripe_ok(**kw)
        )
        with patch("billing.refunds._emit_refund_failed_alert") as alert:
            sweep(timezone.now())
        failed = refused.refunds.get()
        assert failed.status == PaymentRefund.Status.FAILED
        alert.assert_called_once_with(failed)
        assert ok.refunds.get().status == PaymentRefund.Status.SUCCEEDED

    def describe_the_refund_task():
        def it_is_safe_to_run_twice(mock_create, sweep):
            offering = _closed_class(minimum=4, confirmed=1)
            sweep(timezone.now())
            registration = offering.registrations.get()
            refund_cancelled_class_payment.call(registration.pk)
            assert registration.refunds.count() == 1

        def it_stops_quietly_when_the_refund_was_already_taken(mock_create):
            registration = _paid(_closed_class(minimum=4, confirmed=0))
            with patch.object(Registration, "issue_refund", side_effect=AlreadyRefundedError("done")):
                refund_cancelled_class_payment.call(registration.pk)

        def it_raises_a_refusal_that_left_no_ledger_row(mock_create):
            registration = _paid(_closed_class(minimum=4, confirmed=0))
            with patch.object(Registration, "issue_refund", side_effect=RefundError("odd")):
                with pytest.raises(RefundError):
                    refund_cancelled_class_payment.call(registration.pk)

    def it_leaves_a_class_whose_registration_is_still_open(mock_create, sweep):
        offering = _live_class(starts_in=timedelta(days=10), minimum=4, confirmed=1)
        assert sweep(timezone.now()) == 0
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_leaves_a_class_that_has_started(mock_create, sweep):
        offering = _live_class(starts_in=-timedelta(hours=1), minimum=4, confirmed=1)
        assert sweep(timezone.now()) == 0
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_still_cancels_the_others_when_one_fails_then_reports_it(mock_create, sweep):
        broken = _closed_class(minimum=4, confirmed=1)
        fine = _closed_class(minimum=4, confirmed=1)
        real = ClassOffering.cancel_for_minimum

        def cancel(self: ClassOffering, now: datetime) -> bool:
            if self.pk == broken.pk:
                raise RuntimeError("boom")
            return real(self, now)

        with patch.object(ClassOffering, "cancel_for_minimum", cancel):
            with pytest.raises(RuntimeError, match=str(broken.pk)):
                sweep(timezone.now())
        fine.refresh_from_db()
        assert fine.status == ClassOffering.Status.CANCELLED


def describe_classes_left_alone():
    """AC6: at or over the minimum, or with no minimum, the close changes nothing."""

    def it_leaves_a_class_at_its_minimum(sweep):
        offering = _closed_class(minimum=2, confirmed=2)
        assert sweep(timezone.now()) == 0
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_leaves_a_class_with_no_minimum(sweep):
        offering = _closed_class(minimum=None, confirmed=0)
        assert sweep(timezone.now()) == 0
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_counts_only_confirmed_signups():
        offering = _closed_class(minimum=2, confirmed=1)
        _paid(offering, status=Registration.Status.PENDING)
        _paid(offering, status=Registration.Status.WAITLISTED)
        assert list(ClassOffering.objects.due_minimum_cancel(timezone.now())) == [offering]


def describe_the_waitlist_on_a_cancelled_class():
    """A refund on a cancelled class frees a seat in a class that will not run: nobody is offered it."""

    def it_offers_no_seat_after_the_minimum_cancels_it(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=1, capacity=1)
        waiting = _paid(offering, status=Registration.Status.WAITLISTED, amount_paid_cents=0, stripe_payment_id="")
        sweep(timezone.now())
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is None

    def it_offers_no_seat_when_an_admin_cancels_then_refunds(mock_create):
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=1, capacity=1)
        waiting = _paid(offering, status=Registration.Status.WAITLISTED, amount_paid_cents=0, stripe_payment_id="")
        offering.cancel(actor=None, reason="Instructor is ill.")
        offering.registrations.get(status=Registration.Status.CONFIRMED).issue_refund()
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is None


def describe_the_class_page():
    """AC7: the public page says how many signups the class needs and when that is decided."""

    def it_says_the_minimum_and_when_it_is_decided(client: Client):
        offering = _live_class(starts_in=timedelta(days=10), minimum=3)
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        line = html[html.index('data-minimum-signups="3"') :]
        line = line[: line.index("</div>")]
        assert "needs 3 signups to run" in line
        decided = offering.registration_closes_at
        assert decided is not None
        assert timezone.localtime(decided).strftime("%b %-d") in line

    def it_says_nothing_without_a_minimum(client: Client):
        offering = _live_class(starts_in=timedelta(days=10), minimum=None)
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        assert "data-minimum-signups" not in html


def describe_the_job():
    def it_runs_hourly_from_the_registry(mock_create):
        job = JOBS_BY_KEY["enforce_class_minimums"]
        assert (job.command, job.cadence) == ("enforce_class_minimums", Cadence.HOURLY)

    def it_cancels_and_leaves_the_warning_to_the_daily_reminders(mock_create):
        _live_class(starts_in=timedelta(hours=72, minutes=5), minimum=4, confirmed=1, instructor=_instructor())
        _closed_class(minimum=4, confirmed=1)
        mail.outbox.clear()
        assert enforce_class_minimums() == 1
        assert not [m for m in mail.outbox if "more signups" in m.subject]

    def it_reports_what_it_did(mock_create, capsys: pytest.CaptureFixture[str]):
        _closed_class(minimum=4, confirmed=1)
        call_command("enforce_class_minimums")
        assert "Cancelled 1 class(es)." in capsys.readouterr().out


# --- Review fixes (#1182, round 1) ---------------------------------------------------------------


def _late_session(registration: Registration, payment_intent: str = "pi_late_1") -> dict[str, Any]:
    return {
        "id": f"cs_{payment_intent}",
        "payment_intent": payment_intent,
        "amount_total": 5000,
        "payment_status": "paid",
        "metadata": {"kind": "class_registration", "registration_id": str(registration.pk)},
    }


def _pending(offering: ClassOffering) -> Registration:
    n = next(_serial)
    return RegistrationFactory(
        class_offering=offering, status=Registration.Status.PENDING, email=f"late-{n}@example.com", amount_paid_cents=0
    )


def describe_a_payment_that_lands_on_a_cancelled_class():
    """Fix 1: refunded in full, the seat cancelled, and the payer gets the class_cancelled email with its reason."""

    def _land(registration: Registration, django_capture_on_commit_callbacks: Any) -> str:
        from classes.webhook_handlers import apply_paid_class_session

        with django_capture_on_commit_callbacks(execute=True):
            return apply_paid_class_session(registration.pk, _late_session(registration))

    def it_refunds_and_tells_the_payer_after_the_minimum_cancelled_it(
        mock_create, sweep, django_capture_on_commit_callbacks
    ):
        offering = _closed_class(minimum=4, confirmed=1)
        late = _pending(offering)
        sweep(timezone.now())
        mail.outbox.clear()
        assert _land(late, django_capture_on_commit_callbacks) == "class_cancelled"
        late.refresh_from_db()
        refund = late.refunds.get()
        assert (refund.status, refund.amount_cents) == (PaymentRefund.Status.SUCCEEDED, 5000)
        assert late.status == Registration.Status.REFUNDED
        assert late.confirmed_at is not None
        to_payer = [m for m in mail.outbox if late.email in m.to]
        assert any(MINIMUM_SIGNUPS_CANCEL_REASON in m.body for m in to_payer)
        assert not any("confirmed" in m.subject.lower() for m in to_payer)

    def it_does_the_same_after_a_manual_cancel(mock_create, django_capture_on_commit_callbacks):
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=0)
        late = _pending(offering)
        offering.cancel(actor=None, reason="The kiln is down for repair.")
        mail.outbox.clear()
        assert _land(late, django_capture_on_commit_callbacks) == "class_cancelled"
        late.refresh_from_db()
        assert late.status == Registration.Status.REFUNDED
        assert late.refunds.get().reason == "The kiln is down for repair."
        to_payer = [m for m in mail.outbox if late.email in m.to]
        assert len(to_payer) == 2  # the cancellation notice and the refund receipt
        assert any("The kiln is down for repair." in m.body for m in to_payer)

    def it_emails_only_the_payer(mock_create, django_capture_on_commit_callbacks):
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=0)
        late = _pending(offering)
        offering.cancel(actor=None, reason="The kiln is down for repair.")
        before = EventDelivery.objects.filter(event_key="class_cancelled").count()
        _land(late, django_capture_on_commit_callbacks)
        added = EventDelivery.objects.filter(event_key="class_cancelled").order_by("pk")[before:]
        assert [row.target_ref for row in added] == [f"email:{late.email}"]

    def it_still_confirms_on_a_live_class(mock_create, django_capture_on_commit_callbacks):
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=0)
        late = _pending(offering)
        assert _land(late, django_capture_on_commit_callbacks) == "confirmed"
        late.refresh_from_db()
        assert late.status == Registration.Status.CONFIRMED
        assert not late.refunds.exists()


def describe_refunds_queued_with_the_cancel():
    """Fix 2: the refund tasks are queued inside the cancel's transaction, so both persist or neither."""

    def it_queues_each_refund_before_the_commit(mock_create, django_capture_on_commit_callbacks):
        from django.db import connection

        offering = _closed_class(minimum=4, confirmed=2)
        seen: list[tuple[bool, str]] = []

        def record(task: Any, registration_id: int) -> None:
            assert task is refund_cancelled_class_payment
            status = ClassOffering.objects.get(pk=offering.pk).status
            seen.append((connection.in_atomic_block, status))

        on_commit_tasks: list[Any] = []

        with django_capture_on_commit_callbacks(execute=False):
            with (
                patch("core.tasks.enqueue_in_transaction", side_effect=record),
                patch(
                    "core.tasks.enqueue_on_commit",
                    side_effect=lambda task, *args, **kwargs: on_commit_tasks.append(task),
                ),
                patch("core.mailchimp_tags.queue_tag_sync"),
            ):
                assert offering.cancel_for_minimum(timezone.now()) is True
        assert seen == [(True, ClassOffering.Status.CANCELLED)] * 2
        # Whatever else the cancel defers to the commit (the activity log's post, #1330; the Google
        # Calendar reconcile of the class's dates, #1512; the registrants' Mailchimp tag syncs,
        # #1396, patched out above), a refund is never among it: it rides in the transaction.
        assert refund_cancelled_class_payment not in on_commit_tasks

    def it_leaves_the_class_live_when_a_refund_cannot_be_queued(mock_create):
        offering = _closed_class(minimum=4, confirmed=1)
        with patch("core.tasks.enqueue_in_transaction", side_effect=RuntimeError("queue down")):
            with pytest.raises(RuntimeError):
                offering.cancel_for_minimum(timezone.now())
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_refuses_a_task_argument_that_is_not_json():
        from core.tasks import enqueue_in_transaction

        with pytest.raises(TypeError):
            enqueue_in_transaction(refund_cancelled_class_payment, object())

    def it_refuses_bytes_that_are_not_utf8():
        from core.tasks import enqueue_in_transaction

        with pytest.raises(TypeError, match="JSON"):
            enqueue_in_transaction(refund_cancelled_class_payment, b"\xff")


def describe_paid_seats_the_cancel_cannot_refund():
    """Fix 3: the refunders hear how many paid seats were left to them; nothing when every seat was refunded."""

    def it_names_the_eventbrite_and_unrecorded_payments(mock_create, sweep):
        from classes.models import MINIMUM_SIGNUPS_CANCELLED_BY

        offering = _closed_class(minimum=5, confirmed=1)
        _paid(offering, source=Registration.Source.EVENTBRITE, stripe_payment_id="")
        _paid(offering, stripe_payment_id="")
        with patch.object(ClassOffering, "_notify_refund_authority") as notify:
            sweep(timezone.now())
        notify.assert_called_once_with(actor=None, cancelled_by=MINIMUM_SIGNUPS_CANCELLED_BY, paid_count=2)

    def it_sends_the_existing_notice(mock_create, sweep):
        offering = _closed_class(minimum=5, confirmed=0)
        _paid(offering, source=Registration.Source.EVENTBRITE, stripe_payment_id="")
        with patch("core.events.emit.emit") as emit:
            sweep(timezone.now())
        notices = [c for c in emit.call_args_list if c.args[0] == "class_cancelled_admin_notice"]
        assert len(notices) == 1
        assert notices[0].kwargs["context"]["paid_count"] == "1"
        assert notices[0].kwargs["context"]["class_title"] == offering.title

    def it_leaves_money_paid_by_hand_to_them_and_gives_back_the_credit(mock_create, sweep):
        from django.contrib.auth.models import User

        from billing.models import Credit
        from classes.models import MINIMUM_SIGNUPS_CANCELLED_BY

        offering = _closed_class(minimum=5, confirmed=0)
        member = User.objects.create_user(username="cash-and-credit").member
        mixed = _paid(
            offering,
            stripe_payment_id="",
            amount_paid_cents=3500,
            credit_cents=1500,
            hand_paid_cents=2000,
            member=member,
        )
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-1500, member=member, kind=Credit.Kind.SPENT, registration=mixed
        )
        with patch.object(ClassOffering, "_notify_refund_authority") as notify:
            sweep(timezone.now())
        notify.assert_called_once_with(actor=None, cancelled_by=MINIMUM_SIGNUPS_CANCELLED_BY, paid_count=1)
        refund = mixed.refunds.get()
        assert (refund.amount_cents, refund.credit_cents) == (1500, 1500)
        mock_create.assert_not_called()

    def it_says_nothing_when_every_paid_seat_was_refunded(mock_create, sweep):
        _closed_class(minimum=5, confirmed=2)
        with patch.object(ClassOffering, "_notify_refund_authority") as notify:
            sweep(timezone.now())
        notify.assert_not_called()


def _admin_post(offering: ClassOffering, *, cutoff: str, starts_at: datetime, **extra: str) -> tuple[Any, Any]:
    from classes.forms import ClassSessionFormSet

    session = offering.sessions.get()
    local = timezone.localtime(starts_at)
    data = _composer_data(
        title=offering.title,
        instructors=[str(offering.instructor_id)],
        category=str(offering.category_id),
        capacity=str(offering.capacity),
        minimum_signups=str(offering.minimum_signups or ""),
        registration_cutoff_hours=cutoff,
        **{
            "sessions-TOTAL_FORMS": "1",
            "sessions-INITIAL_FORMS": "1",
            "sessions-MIN_NUM_FORMS": "0",
            "sessions-MAX_NUM_FORMS": "1000",
            "sessions-0-id": str(session.pk),
            "sessions-0-class_offering": str(offering.pk),
            "sessions-0-starts_at": local.strftime("%Y-%m-%dT%H:%M"),
            "sessions-0-ends_at": (local + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
        },
    )
    data.update(extra)
    form = ClassOfferingForm(data=data, instance=offering)
    formset = ClassSessionFormSet(data, instance=offering, prefix="sessions")
    assert form.is_valid(), form.errors
    assert formset.is_valid(), formset.errors
    return form, formset


def describe_a_date_change_that_would_close_registration():
    """Fix 4: a save moving the close from the future into the past on a class under its minimum is refused."""

    def _open_class() -> ClassOffering:
        # Registration closes in 12 hours (48h cutoff, first session 60h out), one of four signups.
        return _live_class(starts_in=timedelta(hours=60), minimum=4, confirmed=1)

    def it_refuses_raising_the_cutoff_past_now_on_the_hours_box():
        offering = _open_class()
        first = offering.sessions.get().starts_at
        form, formset = _admin_post(offering, cutoff="72", starts_at=first)
        assert form.accepts_registration_close(formset) is False
        assert form.errors["registration_cutoff_hours"] == [
            close_would_cancel_message(signed_up=1, minimum=4, already_closed=False)
        ]

    def it_refuses_moving_the_first_session_earlier_on_the_minimum():
        offering = _open_class()
        form, formset = _admin_post(offering, cutoff="48", starts_at=timezone.now() + timedelta(hours=30))
        assert form.accepts_registration_close(formset) is False
        assert form.errors["minimum_signups"] == [
            "1 person is signed up and registration closes on this save, so a minimum of 4 would cancel "
            "the class right away. Lower the minimum, or turn cancelling off."
        ]

    def it_accepts_the_same_move_with_the_minimum_cleared():
        offering = _open_class()
        form, formset = _admin_post(
            offering, cutoff="72", starts_at=offering.sessions.get().starts_at, minimum_signups=""
        )
        assert form.accepts_registration_close(formset) is True

    def it_accepts_a_class_at_its_minimum():
        offering = _live_class(starts_in=timedelta(hours=60), minimum=1, confirmed=1)
        form, formset = _admin_post(offering, cutoff="72", starts_at=offering.sessions.get().starts_at)
        assert form.accepts_registration_close(formset) is True

    def it_accepts_a_close_that_stays_ahead():
        offering = _open_class()
        form, formset = _admin_post(offering, cutoff="24", starts_at=offering.sessions.get().starts_at)
        assert form.accepts_registration_close(formset) is True

    def it_accepts_a_switch_to_flexible():
        offering = _open_class()
        form, formset = _admin_post(
            offering,
            cutoff="72",
            starts_at=offering.sessions.get().starts_at,
            scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE,
        )
        assert form.accepts_registration_close(formset) is True

    def it_accepts_a_new_class():
        from classes.forms import ClassSessionFormSet

        form = ClassOfferingForm(data=_composer_data(minimum_signups="3"))
        assert form.is_valid(), form.errors
        assert form.accepts_registration_close(ClassSessionFormSet(prefix="sessions")) is True

    def it_refuses_the_admin_composer_save(client: Client):
        from django.contrib.auth.models import User

        MembershipPlanFactory()
        admin = User.objects.create_user(username="min-admin@example.com", email="min-admin@example.com")
        admin.member.fog_role = Member.FogRole.ADMIN
        admin.member.save(update_fields=["fog_role"])
        admin.member.sync_user_permissions()
        offering = _open_class()
        form, _ = _admin_post(offering, cutoff="72", starts_at=offering.sessions.get().starts_at)
        client.force_login(admin)
        payload = {key: value for key, value in form.data.items()}
        payload.update({"action": "save", "faq-TOTAL_FORMS": "0", "faq-INITIAL_FORMS": "0"})
        response = client.post(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk}), payload)
        assert response.status_code == 200
        assert response.context["form"].errors["registration_cutoff_hours"] == [
            close_would_cancel_message(signed_up=1, minimum=4, already_closed=False)
        ]
        offering.refresh_from_db()
        assert offering.registration_cutoff_hours == 48

    def describe_the_model_check():
        def _check(offering: ClassOffering, **overrides: Any) -> bool:
            args: dict[str, Any] = {
                "first_session_at": offering.sessions.get().starts_at,
                "cutoff_hours": 72,
                "minimum": offering.minimum_signups,
                "now": timezone.now(),
            }
            args.update(overrides)
            return offering.close_would_cancel_for_minimum(**args)

        def it_is_true_for_the_move_that_closes_it():
            assert _check(_open_class()) is True

        def it_is_false_for_a_draft():
            offering = _open_class()
            offering.status = ClassOffering.Status.DRAFT
            assert _check(offering) is False

        def it_is_false_without_dates_or_cutoff():
            offering = _open_class()
            assert _check(offering, cutoff_hours=None) is False
            assert _check(offering, first_session_at=None) is False

        def it_is_true_after_registration_has_closed_under_the_minimum():
            # #1827: the class's own instructors may raise the minimum after the close.
            assert _check(_closed_class(minimum=4, confirmed=1)) is True

        def it_is_false_after_registration_has_closed_at_the_minimum():
            assert _check(_closed_class(minimum=4, confirmed=4)) is False

        def it_is_false_for_a_session_already_started():
            assert _check(_open_class(), first_session_at=timezone.now() - timedelta(minutes=5)) is False


def describe_a_class_published_after_its_close():
    """Fix 5: the sweep cancels only a class that was live before its registration closed."""

    def it_leaves_a_class_published_after_the_close(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=1, published_at=timezone.now() - timedelta(hours=1))
        assert sweep(timezone.now()) == 0
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED

    def it_cancels_a_class_published_before_the_close(mock_create, sweep):
        offering = _closed_class(minimum=4, confirmed=1, published_at=timezone.now() - timedelta(days=3))
        assert sweep(timezone.now()) == 1
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.CANCELLED


def describe_a_refund_already_in_flight():
    """Fix 6: a PENDING refund is money on its way, and the alert names the newest FAILED row."""

    def it_sends_no_second_refund_while_one_is_pending(mock_create):
        from tests.billing.factories import PaymentRefundFactory

        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=1)
        registration = offering.registrations.get()
        PaymentRefundFactory(registration=registration, amount_cents=5000, status=PaymentRefund.Status.PENDING)
        refund_cancelled_class_payment.call(registration.pk)
        mock_create.assert_not_called()
        assert registration.refunds.count() == 1

    def it_alerts_on_the_newest_failed_row(mock_create):
        import stripe

        from tests.billing.factories import PaymentRefundFactory

        offering = _live_class(starts_in=timedelta(days=10), minimum=None, confirmed=1)
        offering.cancel(actor=None, reason="The kiln is down for repair.")
        registration = offering.registrations.get()
        PaymentRefundFactory(registration=registration, amount_cents=5000, status=PaymentRefund.Status.FAILED)
        mock_create.side_effect = stripe.InvalidRequestError("card closed", param=None)
        with patch("billing.refunds._emit_refund_failed_alert") as alert:
            refund_cancelled_class_payment.call(registration.pk)
        newest = registration.refunds.filter(status=PaymentRefund.Status.FAILED).order_by("-created_at", "-pk").first()
        assert newest is not None and newest.reason == "The kiln is down for repair."
        alert.assert_called_once_with(newest)


def describe_the_minimum_beside_capacity():
    """Wherever capacity is listed, the minimum the class needs to run sits beside it."""

    def it_shows_in_the_class_header_and_the_overview_capacity_row(client: Client):
        instructor = _instructor()
        offering = _live_class(starts_in=timedelta(days=10), minimum=3, instructor=instructor)
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
        assert html.count('data-minimum-signups="3"') == 2
        assert 'class="pl-min-signups-note"' in html

    def it_shows_nothing_on_the_class_screen_without_a_minimum(client: Client):
        instructor = _instructor()
        offering = _live_class(starts_in=timedelta(days=10), minimum=None, instructor=instructor)
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
        assert "data-minimum-signups" not in html

    def it_shows_in_the_instructor_class_list(client: Client):
        instructor = _instructor()
        _live_class(starts_in=timedelta(days=10), minimum=3, instructor=instructor)
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_dashboard")).content.decode()
        assert 'data-minimum-signups="3"' in html

    def it_shows_in_the_admin_class_list(admin_user: Any, client: Client):
        _live_class(starts_in=timedelta(days=10), minimum=3, instructor=_instructor())
        client.force_login(admin_user)
        html = client.get(reverse("classes:admin_classes")).content.decode()
        assert 'data-minimum-signups="3"' in html

    def it_shows_beside_the_max_class_size_on_the_public_page(client: Client):
        offering = _live_class(starts_in=timedelta(days=10), minimum=3)
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        meta = html[html.index("data-minimum-signups-meta") :]
        assert "<strong>3</strong>" in meta[: meta.index("</li>")]

    def it_tells_the_instructor_in_the_new_registration_email(django_capture_on_commit_callbacks: Any):
        from classes.emails import emit_instructor_new_registration

        offering = _live_class(starts_in=timedelta(days=10), minimum=3, confirmed=0, instructor=_instructor())
        with django_capture_on_commit_callbacks(execute=True):
            emit_instructor_new_registration(_paid(offering))
        sent = [m for m in mail.outbox if offering.title in m.subject]
        assert sent
        assert "Needs 3 to run" in sent[-1].body

    def it_shows_nothing_once_the_class_has_started_or_was_cancelled(client: Client):
        instructor = _instructor()
        started = _live_class(starts_in=timedelta(hours=-1), minimum=3, instructor=instructor)
        cancelled = _live_class(starts_in=timedelta(days=10), minimum=3, instructor=instructor)
        cancelled.status = ClassOffering.Status.CANCELLED
        cancelled.save(update_fields=["status"])
        client.force_login(instructor.user)
        for offering in (started, cancelled):
            html = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
            assert "data-minimum-signups" not in html
        assert "data-minimum-signups" not in client.get(reverse("classes:teach_dashboard")).content.decode()

    def it_shows_nothing_on_a_row_whose_cutoff_is_off(admin_user: Any, client: Client):
        _live_class(starts_in=timedelta(days=10), minimum=3, cutoff=None, instructor=_instructor())
        client.force_login(admin_user)
        assert "data-minimum-signups" not in client.get(reverse("classes:admin_classes")).content.decode()

    def it_shows_on_the_review_page(admin_user: Any, client: Client):
        offering = _live_class(starts_in=timedelta(days=10), minimum=3, instructor=_instructor())
        offering.status = ClassOffering.Status.PENDING
        offering.save(update_fields=["status"])
        client.force_login(admin_user)
        html = client.get(reverse("classes:admin_class_review", kwargs={"pk": offering.pk})).content.decode()
        assert 'data-minimum-signups="3"' in html

    def it_tells_the_admins_in_their_new_registration_email(settings: Any):
        from classes.emails import send_admin_registration_notification

        settings.CLASS_ADMIN_NOTIFY_EMAILS = ""
        admin = UserFactory(username="min-admin@example.com", email="min-admin@example.com").member  # type: ignore[attr-defined]
        admin.fog_role = Member.FogRole.ADMIN
        admin.save(update_fields=["fog_role"])
        offering = _live_class(starts_in=timedelta(days=10), minimum=3, confirmed=0, instructor=_instructor())
        send_admin_registration_notification(_paid(offering))
        body = "\n".join(m.body for m in mail.outbox if m.to == ["min-admin@example.com"])
        assert "Needs 2 more to run by " in body

    def it_answers_the_class_lists_with_no_query_per_row(client: Client):
        instructor = _instructor()
        _live_class(starts_in=timedelta(days=10), minimum=3, instructor=instructor)
        client.force_login(instructor.user)
        client.get(reverse("classes:teach_dashboard"))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as one:
            client.get(reverse("classes:teach_dashboard"))
        for _ in range(3):
            _live_class(starts_in=timedelta(days=10), minimum=3, instructor=instructor)
        with CaptureQueriesContext(connection) as four:
            client.get(reverse("classes:teach_dashboard"))
        assert len(four) == len(one)

    def it_shows_nothing_on_a_draft_past_its_close(admin_user: Any, client: Client):
        offering = _closed_class(minimum=3, instructor=_instructor())
        offering.status = ClassOffering.Status.PENDING
        offering.save(update_fields=["status"])
        client.force_login(admin_user)
        html = client.get(reverse("classes:admin_class_review", kwargs={"pk": offering.pk})).content.decode()
        assert "data-minimum-signups" not in html

    def it_shows_nothing_on_a_class_published_after_its_close(client: Client):
        offering = _closed_class(minimum=3)
        offering.published_at = timezone.now()
        offering.save(update_fields=["published_at"])
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        assert "data-minimum-signups-meta" not in html

    def it_still_shows_past_the_close_on_a_class_live_before_it(client: Client):
        offering = _closed_class(minimum=3)
        offering.published_at = timezone.now() - timedelta(days=5)
        offering.save(update_fields=["published_at"])
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        assert "data-minimum-signups-meta" in html
