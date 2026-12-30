"""BDD specs for Gift a Class (#1703): an instructor or admin gives one free seat, the holder finishes it.

The picker and its gate, the free confirmed seat, the gifted email and the staff notices, the
finish form that takes the holder's name, the roster's Gifted wording, and money totals that
leave the seat out.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes import tasks
from classes.eventbrite_finish import eventbrite_offers_account, needs_finishing, resend_unsent_finish_emails
from classes.exceptions import GiftRefusedError
from classes.exports import _registration_cells
from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
    _MembershipPlanFactory,
)
from classes.forms import GiftClassForm
from classes.models import ClassOffering, Registration, Waiver
from core.events.registry import CLASSES_GIFTED_SEAT
from core.models import EventDelivery
from membership.models import Member

pytestmark = pytest.mark.django_db

Status = Registration.Status
GIFTED = Registration.Source.GIFTED
SIGNED = {"liability_signature": "Rosa Medina", "accepts_liability": "on"}


@pytest.fixture(autouse=True)
def _setup() -> None:
    _MembershipPlanFactory()
    mail.outbox = []
    # The outgoing email circuit breaker lives in the cache; a spec that failed a send on this
    # worker must not leave it open for these.
    cache.clear()


def _teacher(slug: str = "ana", name: str = "Ana Ruiz") -> Member:
    user = UserFactory(username=f"{slug}@example.com", email=f"{slug}@example.com")
    return InstructorFactory(user=user, full_legal_name=name, instructor_slug=slug)


def _admin(slug: str = "gadmin") -> Member:
    user = get_user_model().objects.create_user(username=slug, email=f"{slug}@example.com")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = Member.FogRole.ADMIN
    member.full_legal_name = "Ada Admin"
    member.save()
    member.sync_user_permissions()
    return member


def _plain_member(slug: str = "plain") -> Member:
    user = get_user_model().objects.create_user(username=slug, email=f"{slug}@example.com")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.save()
    return member


def _live(
    instructor: Member, *, title: str = "Wheel Throwing Basics", capacity: int = 6, days: int = 5
) -> ClassOffering:
    offering = ClassOfferingFactory(
        title=title, instructor=instructor, capacity=capacity, status=ClassOffering.Status.PUBLISHED
    )
    start = timezone.now() + timedelta(days=days)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def _signed_in(member: Member) -> Client:
    client = Client()
    client.force_login(member.user)
    return client


def _gift(client: Client, offering: ClassOffering, email: str = "rosa@example.com"):
    return client.post(reverse("classes:gift_class"), {"offering": offering.pk, "email": email}, HTTP_HX_REQUEST="true")


def describe_giftable_classes():
    def it_lists_a_live_class_with_a_seat_open():
        offering = _live(_teacher())
        assert list(ClassOffering.objects.giftable()) == [offering]

    def it_leaves_out_a_full_class():
        offering = _live(_teacher(), capacity=1)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        assert not ClassOffering.objects.giftable().exists()

    def it_leaves_out_a_draft_and_a_class_already_started():
        teacher = _teacher()
        ClassOfferingFactory(instructor=teacher, status=ClassOffering.Status.DRAFT)
        _live(teacher, title="Started", days=-1)
        assert not ClassOffering.objects.giftable().exists()

    def it_keeps_a_flexible_class_which_never_fills():
        offering = ClassOfferingFactory(
            instructor=_teacher(),
            status=ClassOffering.Status.PUBLISHED,
            scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE,
            capacity=0,
        )
        assert list(ClassOffering.objects.giftable()) == [offering]


def describe_the_picker():
    def it_offers_an_instructor_only_their_own_open_classes():
        ana, bo = _teacher(), _teacher("bo", "Bo Lee")
        mine = _live(ana)
        _live(bo, title="Not Mine")
        form = GiftClassForm(giver=ana, sees_every_class=False)
        assert list(form.fields["offering"].queryset) == [mine]

    def it_offers_an_admin_every_open_class_with_its_instructor():
        _live(_teacher(), title="Glaze Mixing")
        _live(_teacher("bo", "Bo Lee"), title="Slab Mugs")
        form = GiftClassForm(giver=_admin(), sees_every_class=True)
        labels = [label for _, label in form.fields["offering"].choices][1:]
        assert len(labels) == 2
        assert any("Bo Lee" in label and "6 seats left" in label for label in labels)

    def it_names_every_instructor_in_one_query_however_many_classes():
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def queries_for_labels() -> int:
            form = GiftClassForm(giver=_admin(f"a{ClassOffering.objects.count()}"), sees_every_class=True)
            with CaptureQueriesContext(connection) as captured:
                list(form.fields["offering"].choices)
            return len(captured)

        _live(_teacher("one", "One Teacher"), title="First")
        one_class = queries_for_labels()
        _live(_teacher("two", "Two Teacher"), title="Second")
        _live(_teacher("three", "Three Teacher"), title="Third")
        assert queries_for_labels() == one_class

    def it_names_a_flexible_class_without_a_seat_count():
        offering = ClassOfferingFactory(
            title="Open Studio",
            instructor=_teacher(),
            status=ClassOffering.Status.PUBLISHED,
            scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE,
        )
        offering = ClassOffering.objects.giftable().get(pk=offering.pk)
        label = GiftClassForm(giver=_admin(), sees_every_class=False).fields["offering"].label_from_instance(offering)
        assert label == "Open Studio · Flexible dates"

    def it_says_one_seat_left_in_the_singular():
        offering = _live(_teacher(), capacity=2)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        form = GiftClassForm(giver=offering.instructor, sees_every_class=False)
        assert "1 seat left" in form.fields["offering"].label_from_instance(form.fields["offering"].queryset.get())


def describe_the_gate():
    def it_sends_a_signed_out_visitor_to_log_in(client: Client):
        response = client.get(reverse("classes:gift_class"))
        assert response.status_code == 302

    def it_refuses_a_member_who_does_not_teach():
        response = _signed_in(_plain_member()).get(reverse("classes:gift_class"))
        assert response.status_code == 403

    def it_refuses_an_account_with_no_active_membership(rf):
        from django.core.exceptions import PermissionDenied

        from classes.views import _gift_class_giver

        member = _plain_member()
        Member.objects.filter(pk=member.pk).update(status=Member.Status.FORMER)
        request = rf.get("/")
        request.user = member.user
        with pytest.raises(PermissionDenied):
            _gift_class_giver(request)

    def it_refuses_a_post_naming_another_instructors_class():
        ana = _teacher()
        _live(ana, title="Mine")
        theirs = _live(_teacher("bo", "Bo Lee"))
        response = _gift(_signed_in(ana), theirs)
        assert response.status_code == 200
        assert b"Pick one of your classes with a seat open." in response.content
        assert not Registration.objects.filter(class_offering=theirs).exists()

    def it_lets_an_admin_gift_a_class_they_do_not_teach():
        offering = _live(_teacher())
        response = _gift(_signed_in(_admin()), offering)
        assert response.status_code == 204
        assert Registration.objects.get().gifted_by.fog_role == Member.FogRole.ADMIN


def describe_the_modal():
    def it_shows_the_picker_and_email():
        ana = _teacher()
        _live(ana)
        body = _signed_in(ana).get(reverse("classes:gift_class")).content.decode()
        assert "data-gift-class-form" in body
        assert "Wheel Throwing Basics" in body
        assert 'name="email"' in body

    def it_says_so_when_no_class_has_a_seat_open():
        body = _signed_in(_teacher()).get(reverse("classes:gift_class")).content.decode()
        assert "data-gift-class-empty" in body
        assert "None of your classes has a seat open right now." in body

    def it_words_the_empty_state_for_an_admin():
        body = _signed_in(_admin()).get(reverse("classes:gift_class")).content.decode()
        assert "No class has a seat open right now." in body


def describe_gifting_a_seat():
    def it_makes_one_free_confirmed_gifted_seat_with_no_stripe():
        ana = _teacher()
        offering = _live(ana)
        with patch("billing.stripe_utils.create_class_checkout_session") as checkout:
            response = _gift(_signed_in(ana), offering)
        assert response.status_code == 204
        assert response["HX-Refresh"] == "true"
        checkout.assert_not_called()
        seat = Registration.objects.get()
        assert seat.status == Status.CONFIRMED
        assert seat.source == GIFTED
        assert seat.gifted_by == ana
        assert seat.amount_paid_cents == 0
        assert seat.stripe_session_id == ""
        assert seat.discount_code is None
        assert seat.full_name == ""
        assert seat.confirmed_at is not None

    def it_refuses_an_email_that_already_holds_a_seat_whatever_its_case():
        ana = _teacher()
        offering = _live(ana)
        RegistrationFactory(class_offering=offering, email="rosa@example.com", status=Status.CONFIRMED)
        response = _gift(_signed_in(ana), offering, email="Rosa@Example.com")
        assert b"That person already has a seat in this class." in response.content
        assert Registration.objects.count() == 1

    def it_refuses_a_class_that_filled_since_the_page_loaded():
        offering = _live(_teacher(), capacity=1)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        with pytest.raises(GiftRefusedError, match="just filled up") as refusal:
            offering.gift_seat("rosa@example.com", giver=offering.instructor)
        assert refusal.value.field == "offering"

    def it_refuses_a_class_that_closed():
        offering = _live(_teacher())
        offering.status = ClassOffering.Status.CANCELLED
        offering.save(update_fields=["status"])
        with pytest.raises(GiftRefusedError, match="no longer open"):
            offering.gift_seat("rosa@example.com", giver=offering.instructor)

    def it_redraws_a_seat_refusal_inside_the_open_form():
        ana = _teacher()
        offering = _live(ana)
        RegistrationFactory(class_offering=offering, email="rosa@example.com", status=Status.CONFIRMED)
        response = _gift(_signed_in(ana), offering)
        assert b"That person already has a seat in this class." in response.content
        assert b"data-gift-class-form" in response.content
        assert b'aria-invalid="true"' in response.content or b"pl-field-error" in response.content


def describe_the_notices():
    def it_emails_the_holder_that_they_have_been_gifted_the_class(django_capture_on_commit_callbacks):
        ana = _teacher()
        offering = _live(ana)
        with django_capture_on_commit_callbacks(execute=True):
            offering.gift_seat("rosa@example.com", giver=ana)
        gifted = [m for m in mail.outbox if m.to == ["rosa@example.com"]]
        assert len(gifted) == 1
        assert gifted[0].subject == f"{ana.display_name} gifted you a class: Wheel Throwing Basics"
        assert "Hi there," in gifted[0].body
        assert "nothing to pay" in gifted[0].body
        assert '"Wheel Throwing Basics", a class they teach.' in gifted[0].body
        assert "$" not in gifted[0].body
        seat = Registration.objects.get()
        assert reverse("classes:my_registration", kwargs={"token": seat.self_serve_token}) in gifted[0].body
        assert EventDelivery.objects.filter(event_key=CLASSES_GIFTED_SEAT, period=f"reg:{seat.pk}:gifted").exists()

    def it_names_the_instructors_when_an_admin_gave_it():
        from classes.emails import gifted_seat_context

        offering = _live(_teacher())
        seat = offering.gift_seat("rosa@example.com", giver=_admin())
        assert gifted_seat_context(seat)["giver_teaches"] is False

    def it_tells_the_admins_who_gave_it():
        offering = _live(_teacher())
        seat = offering.gift_seat("rosa@example.com", giver=offering.instructor)
        with patch("core.events.senders.emit_flat_email") as flat:
            from classes.emails import send_admin_registration_notification

            send_admin_registration_notification(Registration.objects.get(pk=seat.pk))
        body = flat.call_args.kwargs["text_body"]
        assert f"Paid: Gifted by {offering.instructor.staff_label} (free seat)\n" in body
        assert "$" not in body
        subject = flat.call_args.kwargs["subject"]
        assert subject.startswith("New Registration! Wheel Throwing Basics · ")
        assert subject.endswith(" · 5 of 6 left · Gift")
        assert "rosa@example.com" in body

    def it_says_gifted_when_the_giver_has_gone():
        offering = _live(_teacher())
        seat = offering.gift_seat("rosa@example.com", giver=offering.instructor)
        Registration.objects.filter(pk=seat.pk).update(gifted_by=None)
        with patch("core.events.senders.emit_flat_email") as flat:
            from classes.emails import send_admin_registration_notification

            send_admin_registration_notification(Registration.objects.get(pk=seat.pk))
        assert "Gifted (free seat)" in flat.call_args.kwargs["text_body"]

    def it_skips_the_instructor_notice_when_the_instructor_gave_it():
        ana = _teacher()
        seat = _live(ana).gift_seat("rosa@example.com", giver=ana)
        with (
            patch("classes.emails.emit_instructor_new_registration") as notice,
            patch("classes.emails.send_admin_registration_notification"),
        ):
            tasks.send_gifted_seat_notices.call(seat.pk)
        notice.assert_not_called()

    def it_tells_the_instructor_when_an_admin_gave_it():
        seat = _live(_teacher()).gift_seat("rosa@example.com", giver=_admin())
        with (
            patch("classes.emails.emit_instructor_new_registration") as notice,
            patch("classes.emails.send_admin_registration_notification"),
        ):
            tasks.send_gifted_seat_notices.call(seat.pk)
        notice.assert_called_once()

    def it_sends_nothing_for_a_seat_cancelled_before_the_task_ran():
        seat = _live(_teacher()).gift_seat("rosa@example.com", giver=_admin())
        Registration.objects.filter(pk=seat.pk).update(status=Status.CANCELLED)
        with patch("classes.emails.send_gifted_seat_email") as gifted:
            tasks.send_gifted_seat_notices.call(seat.pk)
        gifted.assert_not_called()

    def it_shows_the_instructor_notice_as_gifted_with_no_blank_name():
        from classes.emails import emit_instructor_new_registration

        seat = _live(_teacher()).gift_seat("rosa@example.com", giver=_admin())
        with patch("core.events.emit.emit") as emit:
            emit_instructor_new_registration(Registration.objects.get(pk=seat.pk))
        message = next(iter(emit.call_args.kwargs["messages"].values()))
        assert message.title == "New registration: rosa@example.com for Wheel Throwing Basics"
        assert "rosa@example.com just registered" in message.body
        assert "gifted by Ada Admin, free seat" in message.body


def describe_finishing_the_seat():
    def _seat() -> Registration:
        offering = _live(_teacher())
        return offering.gift_seat("rosa@example.com", giver=offering.instructor)

    def it_is_unfinished_until_the_waiver_is_signed():
        seat = _seat()
        assert needs_finishing(seat)
        assert not eventbrite_offers_account(seat)

    def it_asks_for_a_name_on_the_registration_page(client: Client):
        seat = _seat()
        body = client.get(reverse("classes:my_registration", kwargs={"token": seat.self_serve_token})).content.decode()
        assert "data-finish-gifted" in body
        assert 'name="first_name"' in body
        assert "gifted by Ana Ruiz" in body

    def it_saves_the_name_and_the_waiver(client: Client):
        seat = _seat()
        response = client.post(
            reverse("classes:my_registration_finish", kwargs={"token": seat.self_serve_token}),
            {"first_name": " Rosa ", "last_name": "Medina", **SIGNED},
        )
        assert response.status_code == 302
        seat.refresh_from_db()
        assert seat.full_name == "Rosa Medina"
        assert Waiver.objects.filter(registration=seat, kind=Waiver.Kind.LIABILITY).exists()
        assert not needs_finishing(seat)

    def it_needs_the_name(client: Client):
        seat = _seat()
        response = client.post(
            reverse("classes:my_registration_finish", kwargs={"token": seat.self_serve_token}), SIGNED
        )
        assert response.status_code == 200
        assert not Waiver.objects.filter(registration=seat).exists()

    def it_resends_an_unsent_gifted_email_on_the_retry():
        seat = _seat()
        assert resend_unsent_finish_emails(limit=10).tried == 1
        assert [m.to for m in mail.outbox] == [["rosa@example.com"]]
        assert "gifted you a class" in mail.outbox[0].subject
        assert resend_unsent_finish_emails(limit=10).tried == 0
        assert seat.greeting_name == "there"


def describe_the_roster():
    def it_shows_gifted_by_the_giver_and_what_is_still_to_come():
        ana = _teacher()
        offering = _live(ana)
        offering.gift_seat("rosa@example.com", giver=ana)
        body = (
            _signed_in(ana)
            .get(reverse("classes:teach_class_registrations", kwargs={"pk": offering.pk}))
            .content.decode()
        )
        assert 'data-roster-flag="gifted">Gifted' in body
        assert f"By {ana.staff_label}" in body
        assert "data-roster-name-pending" in body
        assert 'data-roster-flag="finish-pending"' in body

    def it_drops_the_pending_notes_once_finished():
        ana = _teacher()
        offering = _live(ana)
        seat = offering.gift_seat("rosa@example.com", giver=ana)
        Registration.objects.filter(pk=seat.pk).update(first_name="Rosa", last_name="Medina")
        Waiver.objects.create(registration=seat, kind=Waiver.Kind.LIABILITY, waiver_text="w", signature_text="Rosa")
        body = (
            _signed_in(ana)
            .get(reverse("classes:teach_class_registrations", kwargs={"pk": offering.pk}))
            .content.decode()
        )
        assert "Rosa Medina" in body
        assert "data-roster-name-pending" not in body
        assert 'data-roster-flag="finish-pending"' not in body


def describe_money():
    def it_lists_the_seat_as_gifted_in_the_export():
        offering = _live(_teacher())
        seat = offering.gift_seat("rosa@example.com", giver=offering.instructor)
        seat.class_first_session = None
        seat.class_last_session = None
        cells = _registration_cells(seat, [])
        assert "Gifted" in cells
        assert cells[-1] == "0.00"

    def it_makes_no_payout():
        from billing.payouts import _registrations, has_earning

        offering = _live(_teacher())
        offering.gift_seat("rosa@example.com", giver=offering.instructor)
        assert not _registrations().exists()
        assert not has_earning(offering.instructor)

    def it_counts_toward_the_class_minimum():
        offering = _live(_teacher())
        ClassOffering.objects.filter(pk=offering.pk).update(minimum_signups=1, registration_cutoff_hours=24)
        offering.gift_seat("rosa@example.com", giver=offering.instructor)
        assert ClassOffering.objects.with_minimum_signups().get(pk=offering.pk).confirmed_signups == 1


def describe_the_entry_points():
    def it_puts_gift_a_class_on_my_classes():
        ana = _teacher()
        body = _signed_in(ana).get(reverse("classes:teach_dashboard")).content.decode()
        assert "data-gift-class" in body
        assert reverse("classes:gift_class") in body

    def it_puts_gift_a_class_on_manage_classes_for_admins():
        body = _signed_in(_admin()).get(reverse("classes:admin_classes")).content.decode()
        assert "data-gift-class" in body


def describe_names():
    def it_shows_staff_the_email_until_the_name_comes():
        seat = RegistrationFactory(first_name="", last_name="", email="rosa@example.com")
        assert seat.display_name == "rosa@example.com"
        assert seat.greeting_name == "there"
        named = RegistrationFactory(first_name="Rosa", last_name="Medina")
        assert named.display_name == "Rosa Medina"
        assert named.greeting_name == "Rosa"
        assert not named.is_gifted
