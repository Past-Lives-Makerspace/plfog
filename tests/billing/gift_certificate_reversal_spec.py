"""BDD specs for a gift certificate whose payment goes back: a dispute or a refund in Stripe.

A stolen card buys a certificate, or a buyer spends it and then disputes the charge. Either way
Past Lives no longer has the money, so what the code and its redeemer's credit drawn from it still
hold is frozen (a negative FROZEN line on each owner, and ``frozen_at`` for a dispute or a full
refund, which keeps anything given back later unspendable), and the Billing Administrators are
emailed the certificate, what was frozen and what was already spent.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals

from billing import gift_certificates, views as billing_views, webhook_handlers
from billing.exceptions import GiftCodeUsedError
from billing.models import Credit, GiftCertificate
from billing.payments_panel import PanelWindow
from billing.reconciliation import _gift_flows
from classes import webhook_handlers as classes_webhook_handlers
from membership.models import AdminCapability, Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

APPROVER_EMAIL = "gift-billing-approver@example.com"


def _approver() -> Member:
    member = MemberFactory(_pre_signup_email=APPROVER_EMAIL)
    with mute_signals(post_save):
        user = User.objects.create_user(username=f"gba{member.pk}", email=APPROVER_EMAIL)
    member.user = user
    member.save(update_fields=["user"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _issued(cents: int = 5000, payment_intent: str = "pi_gift_rev") -> GiftCertificate:
    """An issued certificate, its code holding ``cents``."""
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Tamsin",
        buyer_name="Tamsin Lee",
        buyer_email="tamsin@example.com",
        stripe_session_id="cs_gift_rev",
    )
    assert (
        gift_certificates.mark_issued(
            certificate.pk, payment_intent=payment_intent, session_id="cs_gift_rev", amount_total=cents
        )
        == "issued"
    )
    certificate.refresh_from_db()
    return certificate


def _redeemed_and_spent(certificate: GiftCertificate, spent: int) -> Member:
    """Redeem ``certificate`` to a new member, then spend ``spent`` of it."""
    member = MemberFactory()
    certificate.redeem_to(member)
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=-spent, member=member, certificate=certificate, kind=Credit.Kind.SPENT
    )
    return member


def _dispute(payment_intent: str = "pi_gift_rev", dispute_id: str = "dp_1") -> dict[str, Any]:
    return {
        "data": {"object": {"id": dispute_id, "charge": "ch_gift", "amount": 5000, "payment_intent": payment_intent}}
    }


def _refunded(refunded_cents: int, *, full: bool, payment_intent: str = "pi_gift_rev") -> dict[str, Any]:
    return {
        "data": {
            "object": {
                "id": "ch_gift",
                "payment_intent": payment_intent,
                "amount": 5000,
                "amount_refunded": refunded_cents,
                "refunded": full,
            }
        }
    }


def _alerts() -> list[Any]:
    return [m for m in mail.outbox if m.to == [APPROVER_EMAIL]]


def _frozen_lines(certificate: GiftCertificate) -> list[tuple[int | None, int]]:
    lines = Credit.objects.filter(certificate=certificate, kind=Credit.Kind.FROZEN).order_by("pk")
    return list(lines.values_list("member_id", "amount"))


def describe_a_disputed_certificate():
    def describe_with_its_code_unredeemed():
        def it_freezes_the_whole_code_so_nobody_can_redeem_or_spend_it():
            _approver()
            certificate = _issued()
            mail.outbox.clear()
            webhook_handlers.handle_charge_dispute_created(_dispute())
            certificate.refresh_from_db()
            assert certificate.frozen_at is not None
            assert _frozen_lines(certificate) == [(None, -5000)]
            assert Credit.objects.code_balance(certificate) == 0
            with pytest.raises(GiftCodeUsedError):
                certificate.redeem_to(MemberFactory())

        def it_emails_the_billing_administrators_the_certificate_and_what_was_frozen():
            _approver()
            certificate = _issued()
            mail.outbox.clear()
            webhook_handlers.handle_charge_dispute_created(_dispute())
            [alert] = _alerts()
            assert alert.subject == f"Gift certificate {certificate.code} payment disputed"
            assert (
                f"$50 for Sam Okafor, code {certificate.code}, bought by Tamsin Lee (tamsin@example.com)" in alert.body
            )
            assert "Spent before this, or held by a checkout: $0.00." in alert.body
            assert "Frozen now: $50.00. Frozen in all: $50.00." in alert.body
            assert "https://dashboard.stripe.com/payments/pi_gift_rev" in alert.body

    def describe_with_its_code_redeemed_and_partly_spent():
        def it_freezes_what_the_redeemer_still_holds_from_it_and_keeps_their_other_credit():
            _approver()
            certificate = _issued()
            member = _redeemed_and_spent(certificate, 3000)
            Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=1000, member=member, kind=Credit.Kind.REFUNDED)
            mail.outbox.clear()
            webhook_handlers.handle_charge_dispute_created(_dispute())
            assert _frozen_lines(certificate) == [(member.pk, -2000)]
            assert Credit.objects.dollar_balance(member) == 1000
            assert Credit.objects.member_sources(member.pk) == [(None, 1000)]
            [alert] = _alerts()
            assert "Spent before this, or held by a checkout: $30.00." in alert.body
            assert "Frozen now: $20.00. Frozen in all: $20.00." in alert.body

        def it_keeps_credit_a_later_refund_gives_back_from_it_unspendable():
            certificate = _issued()
            member = _redeemed_and_spent(certificate, 3000)
            webhook_handlers.handle_charge_dispute_created(_dispute())
            Credit.objects.create(
                unit=Credit.Unit.DOLLARS, amount=3000, member=member, certificate=certificate, kind=Credit.Kind.RESTORED
            )
            assert Credit.objects.dollar_balance(member) == 0
            assert Credit.objects.member_sources(member.pk) == []

    def it_writes_and_emails_nothing_more_when_stripe_sends_the_dispute_again():
        _approver()
        certificate = _issued()
        mail.outbox.clear()
        webhook_handlers.handle_charge_dispute_created(_dispute())
        webhook_handlers.handle_charge_dispute_created(_dispute())
        assert _frozen_lines(certificate) == [(None, -5000)]
        assert len(_alerts()) == 1

    def it_ignores_a_dispute_on_a_charge_that_is_no_certificates():
        _approver()
        certificate = _issued()
        mail.outbox.clear()
        webhook_handlers.handle_charge_dispute_created(_dispute(payment_intent="pi_someone_else"))
        webhook_handlers.handle_charge_dispute_created({"data": {"object": {"charge": "ch_x", "amount": 100}}})
        assert _frozen_lines(certificate) == []
        assert _alerts() == []


def describe_a_refunded_certificate():
    def it_freezes_all_of_it_on_a_full_refund_through_the_webhook_dispatch():
        _approver()
        certificate = _issued()
        member = _redeemed_and_spent(certificate, 1000)
        mail.outbox.clear()
        billing_views._dispatch_charge_refunded(_refunded(5000, full=True))
        certificate.refresh_from_db()
        assert certificate.frozen_at is not None
        assert _frozen_lines(certificate) == [(member.pk, -4000)]
        [alert] = _alerts()
        assert alert.subject == f"Gift certificate {certificate.code} payment refunded in full"
        assert "Nothing left on it, or on credit redeemed from it, can be spent." in alert.body

    def describe_a_partial_refund():
        def it_freezes_only_the_refunded_amount_and_leaves_the_rest_spendable():
            _approver()
            certificate = _issued()
            mail.outbox.clear()
            webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
            certificate.refresh_from_db()
            assert certificate.frozen_at is None
            assert _frozen_lines(certificate) == [(None, -2000)]
            assert Credit.objects.code_balance(certificate) == 3000
            [alert] = _alerts()
            assert alert.subject == f"Gift certificate {certificate.code} payment partly refunded"
            assert "partly refunded ($20.00 of $50.00)" in alert.body
            assert "The rest of it can still be spent." in alert.body

        def it_freezes_only_what_a_second_refund_adds_and_alerts_once_per_refunded_total():
            _approver()
            certificate = _issued()
            mail.outbox.clear()
            webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
            webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
            webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(3000, full=False))
            assert _frozen_lines(certificate) == [(None, -2000), (None, -1000)]
            assert Credit.objects.code_balance(certificate) == 2000
            assert len(_alerts()) == 2

        def it_takes_the_code_first_then_the_redeemer_and_says_what_was_spent():
            _approver()
            certificate = _issued()
            member = _redeemed_and_spent(certificate, 4500)
            mail.outbox.clear()
            webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
            assert _frozen_lines(certificate) == [(member.pk, -500)]
            assert Credit.objects.dollar_balance(member) == 0
            [alert] = _alerts()
            assert "Spent before this, or held by a checkout: $45.00." in alert.body
            assert "Frozen now: $5.00." in alert.body

        def describe_when_spent_credit_comes_back_after_it():
            """A partial refund can freeze only what is left; what it could not take must not come back later."""

            def it_keeps_a_redeemers_credit_given_back_later_to_what_the_refund_left():
                certificate = _issued()
                member = _redeemed_and_spent(certificate, 3000)
                webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2500, full=False))
                assert Credit.objects.dollar_balance(member) == 0
                Credit.objects.create(
                    unit=Credit.Unit.DOLLARS,
                    amount=3000,
                    member=member,
                    certificate=certificate,
                    kind=Credit.Kind.RESTORED,
                )
                # $50 paid, $25 refunded, nothing spent any more: $25 is all it may still pay.
                assert Credit.objects.dollar_balance(member) == 2500
                assert Credit.objects.member_sources(member.pk) == [(certificate.pk, 2500)]

            def it_keeps_a_codes_released_hold_to_what_the_refund_left():
                certificate = _issued()
                hold = Credit.objects.create(
                    unit=Credit.Unit.DOLLARS, amount=-4000, certificate=certificate, kind=Credit.Kind.SPENT
                )
                webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
                assert Credit.objects.code_balance(certificate) == 0
                hold.delete()  # the checkout is abandoned and its hold released
                assert Credit.objects.code_balance(certificate) == 3000
                line = certificate.redeem_to(MemberFactory())
                assert line.amount == 3000
                assert Credit.objects.code_balance(certificate) == 0

            def it_hides_nothing_once_the_refund_was_frozen_in_full():
                certificate = _issued()
                member = _redeemed_and_spent(certificate, 1000)
                webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(2000, full=False))
                Credit.objects.create(
                    unit=Credit.Unit.DOLLARS,
                    amount=1000,
                    member=member,
                    certificate=certificate,
                    kind=Credit.Kind.RESTORED,
                )
                assert Credit.objects.dollar_balance(member) == 3000

    def it_ignores_a_refund_event_with_nothing_refunded_or_no_payment():
        certificate = _issued()
        webhook_handlers.handle_gift_certificate_charge_refunded(_refunded(0, full=False))
        webhook_handlers.handle_gift_certificate_charge_refunded({"data": {"object": {"id": "ch_x"}}})
        assert _frozen_lines(certificate) == []

    def it_ignores_a_refund_of_a_payment_that_is_no_certificates():
        assert gift_certificates.reverse_payment("pi_class", reason="refund", cents=None, period="refund:1") is None

    def it_still_reconciles_class_refunds_on_the_same_event():
        assert billing_views._WEBHOOK_HANDLERS["charge.refunded"] is billing_views._dispatch_charge_refunded
        assert billing_views._CHARGE_REFUNDED_HANDLERS == [
            classes_webhook_handlers.handle_charge_refunded,
            webhook_handlers.handle_gift_certificate_charge_refunded,
        ]


def describe_the_gift_credit_card():
    def it_unsells_what_a_freeze_took_so_the_card_still_rolls_forward():
        certificate = _issued()
        _redeemed_and_spent(certificate, 1000)
        webhook_handlers.handle_charge_dispute_created(_dispute())
        today = timezone.localdate()
        flows = _gift_flows(PanelWindow(start=today - timedelta(days=1), end=today))
        assert (flows["sold"], flows["sold_count"]) == (1000, 1)
