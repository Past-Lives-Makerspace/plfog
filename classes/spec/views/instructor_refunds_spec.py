"""BDD specs for #1613: instructors refund their own classes, and Remove Student can refund in the same step."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
import stripe
from django.core import mail
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from billing.forms import RefundShareDecisionForm
from billing.models import PaymentRefund, Payout
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.forms import PaymentRefundForm
from classes.models import Registration
from classes.templatetags.classes_tags import cents_as_decimal
from membership.models import AdminCapability, Member
from tests.billing.factories import PaymentRefundFactory
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
TAKE_BACK = PaymentRefund.ShareDecision.TAKE_BACK
PL_COVERS = PaymentRefund.ShareDecision.PL_COVERS
SUCCEEDED = {"id": "re_1613", "status": "succeeded", "amount": 5000}


def _login(client, username: str, *, slug: str = "") -> Member:
    user = UserFactory(username=username)
    member = InstructorFactory(user=user, instructor_slug=slug)
    client.force_login(user)
    return member


def _paid(offering, **kwargs) -> Registration:
    defaults = {
        "class_offering": offering,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 5000,
        "stripe_payment_id": "pi_1613",
        "confirmed_at": timezone.now(),
        "email": "student@example.com",
    }
    defaults.update(kwargs)
    return RegistrationFactory(**defaults)


def _send_share(registration: Registration, payee: Member, *, share: int = 3500, reversed_cents: int = 0) -> Payout:
    return Payout.objects.create(
        registration=registration,
        payee=payee,
        amount_cents=share,
        reversed_cents=reversed_cents,
        due_at=timezone.now() - timedelta(days=1),
        status=Payout.Status.SENT,
        stripe_transfer_id="tr_1613",
        sent_at=timezone.now() - timedelta(days=1),
    )


def _guild_led_class(lead: Member):
    return ClassOfferingFactory(category=CategoryFactory(guild=GuildFactory(guild_lead=lead)))


def _remove(client, registration: Registration, data: dict[str, str]):
    return client.post(
        reverse("classes:registration_remove", args=[registration.pk]), {"row": "reg", **data}, headers=HTMX
    )


def _toast(response) -> dict[str, str]:
    return json.loads(response["HX-Trigger"])["showToast"]


def describe_the_refund_gate():
    def it_403s_a_guild_lead_who_does_not_teach_the_class(client):
        member = _login(client, "gate-lead-1613@example.com")
        registration = _paid(_guild_led_class(member))
        response = client.get(reverse("classes:admin_registration_refund_form", args=[registration.pk]))
        assert response.status_code == 403

    def it_refuses_a_missing_registration_to_a_non_refunder_with_403(client):
        _login(client, "gate-missing-1613@example.com")
        response = client.get(reverse("classes:admin_registration_refund_form", args=[999999]))
        assert response.status_code == 403

    def it_404s_a_missing_registration_for_an_admin(client):
        admin = UserFactory(username="gate-admin-1613@example.com", is_superuser=True, is_staff=True)
        client.force_login(admin)
        response = client.get(reverse("classes:admin_registration_refund_form", args=[999999]))
        assert response.status_code == 404

    def it_sends_a_signed_out_visitor_to_sign_in(client):
        registration = _paid(ClassOfferingFactory())
        response = client.get(reverse("classes:admin_registration_refund_form", args=[registration.pk]))
        assert response.status_code == 302


def describe_an_instructors_refund_after_the_share_was_sent():
    def it_states_the_share_is_taken_back_and_offers_no_choice(client):
        member = _login(client, "share-form-1613@example.com", slug="share-form-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        _send_share(registration, member)
        html = client.get(reverse("classes:admin_registration_refund_form", args=[registration.pk])).content.decode()
        assert 'name="share_decision"' not in html
        assert "data-share-taken-back" in html
        assert "so the same part of it is taken back" in html

    def it_takes_the_share_back_even_when_a_post_asks_past_lives_to_cover_it(client):
        member = _login(client, "share-post-1613@example.com", slug="share-post-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        _send_share(registration, member)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            response = client.post(
                reverse("classes:admin_registration_refund", args=[registration.pk]),
                {"amount": "50.00", "share_decision": PL_COVERS},
            )
        assert response.status_code == 204
        assert registration.refunds.get().share_decision == TAKE_BACK

    def it_still_asks_a_refunds_holder(client):
        member = _login(client, "share-holder-1613@example.com", slug="share-holder-1613")
        member.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        registration = _paid(ClassOfferingFactory(instructor=member))
        _send_share(registration, member)
        html = client.get(reverse("classes:admin_registration_refund_form", args=[registration.pk])).content.decode()
        assert 'name="share_decision"' in html
        assert 'value="pl_covers"' in html


def describe_the_share_choice_form():
    def it_is_not_applicable_when_no_share_was_sent():
        registration = _paid(ClassOfferingFactory())
        form = PaymentRefundForm({"amount": "50.00"}, registration=registration, may_choose_share=False)
        assert form.is_valid()
        assert form.chosen_share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE
        assert not form.asks_share_decision
        assert form.share_taken_back_note == ""

    def it_names_every_payee_whose_share_is_taken_back():
        registration = _paid(ClassOfferingFactory())
        first = MemberFactory(full_legal_name="Ada Lane", preferred_name="Ada")
        second = MemberFactory(full_legal_name="Bo Reyes", preferred_name="Bo")
        _send_share(registration, first)
        _send_share(registration, second)
        form = RefundShareDecisionForm()
        form._add_share_decision(registration, may_choose_share=False)
        assert form.share_taken_back_note.startswith(f"{first.finance_name} and {second.finance_name} already got")


def describe_retry_refund():
    def it_lets_the_classs_instructor_retry(client):
        member = _login(client, "retry-own-1613@example.com", slug="retry-own-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        failed = PaymentRefundFactory(registration=registration, amount_cents=5000, status=PaymentRefund.Status.FAILED)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            response = client.post(reverse("billing_payment_refund_retry", args=[failed.pk]))
        assert response.status_code == 204
        failed.refresh_from_db()
        assert failed.status == PaymentRefund.Status.SUCCEEDED

    def it_403s_an_instructor_of_another_class(client):
        _login(client, "retry-other-1613@example.com", slug="retry-other-1613")
        failed = PaymentRefundFactory(
            registration=_paid(ClassOfferingFactory()), amount_cents=5000, status=PaymentRefund.Status.FAILED
        )
        response = client.post(reverse("billing_payment_refund_retry", args=[failed.pk]))
        assert response.status_code == 403

    def it_403s_an_instructor_on_a_refund_that_is_no_classs(client):
        from tests.membership.factories import OrientationBookingFactory

        _login(client, "retry-orient-1613@example.com", slug="retry-orient-1613")
        booking = OrientationBookingFactory(amount_paid_cents=3000, stripe_payment_id="pi_ob_1613")
        failed = PaymentRefundFactory(
            registration=None, orientation_booking=booking, status=PaymentRefund.Status.FAILED
        )
        response = client.post(reverse("billing_payment_refund_retry", args=[failed.pk]))
        assert response.status_code == 403


def describe_the_remove_confirm():
    def it_offers_the_classs_instructor_a_refund_starting_at_everything_left(client):
        member = _login(client, "confirm-own-1613@example.com", slug="confirm-own-1613")
        offering = ClassOfferingFactory(instructor=member)
        registration = _paid(offering)
        PaymentRefundFactory(registration=registration, amount_cents=1000, status=PaymentRefund.Status.SUCCEEDED)
        html = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert f'id="remove-refund-{registration.pk}"' in html
        assert f'hx-include="#remove-refund-{registration.pk}"' in html
        assert 'name="refund-amount"' in html
        assert 'value="40.00"' in html
        assert "Up to $40.00. Edit for a partial refund." in html
        assert ">Remove without refunding<" in html
        assert "Removing does <strong>not</strong> refund them." not in html

    def it_shows_a_viewer_who_may_not_refund_the_old_confirm():
        # Only admins and the class's instructors open the roster tab, and both may refund, so
        # the "may remove, may not refund" viewer is held at the partial.
        registration = _paid(ClassOfferingFactory())
        html = render_to_string(
            "classes/partials/remove_confirm_body.html",
            {"reg": registration, "viewer_has_refund_authority": False, "claim_email_will_fire": False},
        )
        assert f'id="remove-refund-{registration.pk}"' not in html
        assert "Removing does <strong>not</strong> refund them." in html

    def it_keeps_the_old_confirm_for_an_eventbrite_ticket(client):
        member = _login(client, "confirm-eb-1613@example.com", slug="confirm-eb-1613")
        offering = ClassOfferingFactory(instructor=member)
        registration = _paid(offering, source=Registration.Source.EVENTBRITE, stripe_payment_id="")
        html = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert f'id="remove-refund-{registration.pk}"' not in html
        assert "Removing does <strong>not</strong> refund them." in html

    def it_tells_the_instructor_a_sent_share_is_taken_back(client):
        member = _login(client, "confirm-share-1613@example.com", slug="confirm-share-1613")
        offering = ClassOfferingFactory(instructor=member)
        _send_share(_paid(offering), member)
        html = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert "The instructor's share was already sent, so the same part of it is taken back." in html
        assert 'name="refund-share_decision"' not in html

    def it_asks_an_admin_about_a_sent_share(admin_user, client):
        client.force_login(admin_user)
        offering = ClassOfferingFactory()
        _send_share(_paid(offering), MemberFactory())
        html = client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode()
        assert 'name="refund-share_decision" value="take_back"' in html
        assert 'name="refund-share_decision" value="pl_covers"' in html

    def it_renders_no_include_when_the_confirm_does_not_ask(admin_user):
        html = render_to_string(
            "components/confirm_modal.html",
            {"confirm_id": "plain", "confirm_hx_post": "/x/", "confirm_message": "Sure?"},
        )
        assert "hx-include" not in html


def describe_remove_with_a_refund():
    def it_refunds_the_full_amount_with_the_removal(client, django_capture_on_commit_callbacks):
        member = _login(client, "remove-full-1613@example.com", slug="remove-full-1613")
        registration = _paid(ClassOfferingFactory(instructor=member, title="Raku Night"))
        mail.outbox.clear()
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED) as create:
            with django_capture_on_commit_callbacks(execute=True):
                response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00", "reason": "ill"})
        assert response.status_code == 200
        assert _toast(response)["message"] == f"{registration.first_name} removed from the class and refunded $50.00."
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED
        refund = registration.refunds.get()
        assert (refund.amount_cents, refund.reason, refund.initiated_by) == (5000, "ill", member.user)
        assert create.call_args.kwargs["amount_cents"] == 5000
        receipts = [m for m in mail.outbox if "student@example.com" in m.to and "$50.00" in m.body]
        assert receipts, "the existing refund receipt goes to the student"

    def it_refunds_an_edited_partial_amount(client):
        member = _login(client, "remove-part-1613@example.com", slug="remove-part-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        partial = {"id": "re_part_1613", "status": "succeeded", "amount": 2000}
        with patch("billing.stripe_utils.create_refund", return_value=partial):
            _remove(client, registration, {"refund": "yes", "refund-amount": "20.00"})
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
        assert registration.refunds.get().amount_cents == 2000

    def it_removes_without_refunding_when_asked(client):
        member = _login(client, "remove-none-1613@example.com", slug="remove-none-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        response = _remove(client, registration, {"refund": "no"})
        assert _toast(response)["message"] == f"{registration.first_name} removed from the class."
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
        assert not registration.refunds.exists()

    def it_removes_nobody_when_the_amount_is_over_what_is_left(client):
        member = _login(client, "remove-over-1613@example.com", slug="remove-over-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        response = _remove(client, registration, {"refund": "yes", "refund-amount": "80.00"})
        toast = _toast(response)
        assert toast["type"] == "error"
        assert toast["message"] == "Not removed: Enter an amount between $0.01 and $50.00."
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_403s_a_guild_lead_who_asks_for_a_refund(client):
        member = _login(client, "remove-lead-1613@example.com")
        registration = _paid(_guild_led_class(member))
        response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00"})
        assert response.status_code == 403
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_refuses_a_refund_on_an_eventbrite_ticket(client):
        member = _login(client, "remove-eb-1613@example.com", slug="remove-eb-1613")
        registration = _paid(
            ClassOfferingFactory(instructor=member), source=Registration.Source.EVENTBRITE, stripe_payment_id=""
        )
        response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00"})
        assert _toast(response)["message"] == "Not removed: This payment can't be refunded here. Use Refund instead."
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_still_removes_when_stripe_refuses_and_leaves_retry_on_the_row(client):
        member = _login(client, "remove-fail-1613@example.com", slug="remove-fail-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        with patch("billing.stripe_utils.create_refund", side_effect=stripe.StripeError("Card expired.")):
            response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00"})
        toast = _toast(response)
        assert toast["type"] == "error"
        assert toast["message"].startswith(f"{registration.first_name} was removed, but the refund failed:")
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
        assert registration.refunds.get().status == PaymentRefund.Status.FAILED
        assert ">Retry Refund</button>" in response.content.decode()

    def it_says_so_when_stripe_is_still_processing(client):
        member = _login(client, "remove-pend-1613@example.com", slug="remove-pend-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        pending = {"id": "re_pend_1613", "status": "pending", "amount": 5000}
        with patch("billing.stripe_utils.create_refund", return_value=pending):
            response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00"})
        expected = f"{registration.first_name} removed from the class. Refund sent; Stripe is processing it."
        assert _toast(response)["message"] == expected

    def it_takes_an_instructors_sent_share_back(client):
        member = _login(client, "remove-share-1613@example.com", slug="remove-share-1613")
        registration = _paid(ClassOfferingFactory(instructor=member))
        _send_share(registration, member)
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            _remove(
                client,
                registration,
                {"refund": "yes", "refund-amount": "50.00", "refund-share_decision": PL_COVERS},
            )
        assert registration.refunds.get().share_decision == TAKE_BACK

    def it_needs_an_admins_share_choice_before_removing(admin_user, client):
        client.force_login(admin_user)
        registration = _paid(ClassOfferingFactory())
        _send_share(registration, MemberFactory())
        response = _remove(client, registration, {"refund": "yes", "refund-amount": "50.00"})
        assert _toast(response)["message"].startswith("Not removed: Choose whether to take the share back")
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_records_an_admins_past_lives_covers(admin_user, client):
        client.force_login(admin_user)
        registration = _paid(ClassOfferingFactory())
        _send_share(registration, MemberFactory())
        with patch("billing.stripe_utils.create_refund", return_value=SUCCEEDED):
            _remove(
                client,
                registration,
                {"refund": "yes", "refund-amount": "50.00", "refund-share_decision": PL_COVERS},
            )
        assert registration.refunds.get().share_decision == PL_COVERS


def describe_refunds_on_remove():
    def it_is_false_for_a_waitlisted_seat():
        registration = _paid(ClassOfferingFactory(), status=Registration.Status.WAITLISTED)
        assert registration.refunds_on_remove is False

    def it_is_false_once_everything_was_refunded():
        registration = _paid(ClassOfferingFactory())
        PaymentRefundFactory(registration=registration, amount_cents=5000, status=PaymentRefund.Status.SUCCEEDED)
        assert registration.refunds_on_remove is False

    def it_is_false_for_a_seat_paid_by_hand():
        registration = _paid(ClassOfferingFactory(), stripe_payment_id="", hand_paid_cents=5000)
        assert registration.refunds_on_remove is False

    def it_returns_no_refund_from_a_plain_remove():
        registration = _paid(ClassOfferingFactory())
        assert registration.remove_by_staff(actor=None) is None


def describe_registration_ids_with_sent_share():
    def it_lists_only_shares_with_something_left_to_take_back():
        offering = ClassOfferingFactory()
        payee = MemberFactory()
        open_share = _paid(offering)
        _send_share(open_share, payee)
        spent = _paid(offering, email="spent@example.com")
        _send_share(spent, payee, share=3500, reversed_cents=3500)
        _paid(offering, email="none@example.com")
        assert offering.registration_ids_with_sent_share() == frozenset({open_share.pk})


def describe_cents_as_decimal():
    def it_gives_a_number_input_value():
        assert cents_as_decimal(123450) == "1234.50"
