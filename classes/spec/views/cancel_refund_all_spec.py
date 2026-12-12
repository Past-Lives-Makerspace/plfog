"""BDD specs for Refund all on the Cancel class box (#1613): the class's instructor, or any refunder,
refunds every paid site signup with the cancel; an instructor's sent share always comes back."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from billing.models import PaymentRefund, Payout
from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassOffering, Registration, RegistrationSource
from classes.tasks import refund_cancelled_class_payment
from core.models import Notification
from membership.models import AdminCapability, Member

pytestmark = pytest.mark.django_db

SUCCEEDED = {"id": "re_1613c", "status": "succeeded", "amount": 5000}
TAKE_BACK = PaymentRefund.ShareDecision.TAKE_BACK
NOTICE = "class_cancelled_admin_notice"


def _instructor(username: str) -> Member:
    return InstructorFactory(user=UserFactory(username=username), instructor_slug=username.split("@")[0])


def _live(instructor: Member) -> ClassOffering:
    offering = ClassOfferingFactory(
        instructor=instructor, status=ClassOffering.Status.PUBLISHED, published_at=timezone.now()
    )
    start = timezone.now() + timedelta(days=3)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def _paid(offering: ClassOffering, email: str = "paid-1613c@example.com", **kwargs) -> Registration:
    defaults = {
        "class_offering": offering,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 5000,
        "stripe_payment_id": "pi_1613c",
        "confirmed_at": timezone.now(),
        "email": email,
    }
    defaults.update(kwargs)
    return RegistrationFactory(**defaults)


def _admin(username: str) -> Member:
    member = Member.objects.get(user=UserFactory(username=username, email=username))
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def _cancel(client, offering: ClassOffering, **data: str):
    return client.post(reverse("classes:teach_class_cancel", kwargs={"pk": offering.pk}), {"reason": "Sick", **data})


def _messages(response) -> list[str]:
    return [m.message for m in get_messages(response.wsgi_request)]


def describe_the_cancel_box():
    def it_offers_refund_all_with_the_count_and_total_and_the_move_first_line(client):
        member = _instructor("box-1613c@example.com")
        offering = _live(member)
        _paid(offering)
        client.force_login(member.user)
        html = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
        assert "data-cancel-refund-all" in html
        assert "Refund all 1 paid student ($50.00)" in html
        assert "Moving anyone to another date?" in html
        assert reverse("classes:teach_class_registrations", kwargs={"pk": offering.pk}) in html
        assert "An admin handles the refunds." not in html

    def it_shows_no_refund_line_on_a_free_class(client):
        member = _instructor("box-free-1613c@example.com")
        offering = _live(member)
        client.force_login(member.user)
        html = client.get(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})).content.decode()
        assert "data-cancel-refund-all" not in html
        assert "data-cancel-move-first" not in html


def describe_refund_all_on_cancel():
    def it_refunds_every_paid_site_signup_when_the_instructor_ticks_it(client):
        member = _instructor("all-1613c@example.com")
        offering = _live(member)
        registration = _paid(offering)
        client.force_login(member.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED) as create_refund:
            response = _cancel(client, offering, refund_paid="on")
        assert response.status_code == 302
        assert create_refund.call_count == 1
        assert registration.refunds.get().status == PaymentRefund.Status.SUCCEEDED
        assert "Class cancelled. Everyone registered has been told. Their refunds are on the way." in _messages(
            response
        )
        assert not Notification.objects.filter(trigger=NOTICE).exists()

    def it_takes_the_instructors_sent_share_back(client):
        member = _instructor("share-1613c@example.com")
        offering = _live(member)
        registration = _paid(offering)
        Payout.objects.create(
            registration=registration,
            payee=member,
            amount_cents=3500,
            due_at=timezone.now() - timedelta(days=1),
            status=Payout.Status.SENT,
            stripe_transfer_id="tr_1613c",
            sent_at=timezone.now() - timedelta(days=1),
        )
        client.force_login(member.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            _cancel(client, offering, refund_paid="on")
        assert registration.refunds.get().share_decision == TAKE_BACK

    def it_leaves_the_share_unasked_for_an_admin(client):
        admin = _admin("all-admin-1613c@example.com")
        offering = _live(_instructor("all-admin-teacher-1613c@example.com"))
        registration = _paid(offering)
        client.force_login(admin.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            _cancel(client, offering, refund_paid="on")
        assert registration.refunds.get().share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE

    def it_refunds_nothing_when_left_unticked_and_tells_the_refunders(client):
        _admin("untick-admin-1613c@example.com")
        member = _instructor("untick-1613c@example.com")
        offering = _live(member)
        registration = _paid(offering)
        client.force_login(member.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED) as create_refund:
            response = _cancel(client, offering)
        assert create_refund.call_count == 0
        assert not registration.refunds.exists()
        assert "An admin will handle refunds." in " ".join(_messages(response))
        assert Notification.objects.filter(trigger=NOTICE).exists()

    def it_tells_the_refunders_only_about_what_it_could_not_refund(client):
        _admin("left-admin-1613c@example.com")
        member = _instructor("left-1613c@example.com")
        offering = _live(member)
        _paid(offering)
        _paid(offering, email="eb-1613c@example.com", stripe_payment_id="", source=RegistrationSource.EVENTBRITE)
        client.force_login(member.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED) as create_refund:
            _cancel(client, offering, refund_paid="on")
        assert create_refund.call_count == 1
        notice = Notification.objects.filter(trigger=NOTICE).first()
        assert notice is not None
        assert "1" in notice.body

    def it_leaves_the_share_unasked_for_a_refunds_holder(client):
        holder = _instructor("holder-1613c@example.com")
        holder.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        offering = _live(holder)
        registration = _paid(offering)
        client.force_login(holder.user)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            _cancel(client, offering, refund_paid="on")
        assert registration.refunds.get().share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE


def describe_the_refund_task():
    def it_passes_the_share_choice_through(db):
        offering = _live(_instructor("task-1613c@example.com"))
        registration = _paid(offering)
        Payout.objects.create(
            registration=registration,
            payee=offering.instructor,
            amount_cents=3500,
            due_at=timezone.now() - timedelta(days=1),
            status=Payout.Status.SENT,
            stripe_transfer_id="tr_1613t",
            sent_at=timezone.now() - timedelta(days=1),
        )
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            refund_cancelled_class_payment.call(registration.pk, TAKE_BACK)
        assert registration.refunds.get().share_decision == TAKE_BACK
