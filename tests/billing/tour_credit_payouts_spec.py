"""#1311 part 2: a tour or referral credit paid as a ``Payout`` and shown to its earner.

A credit is an ``Earning`` of kind ``tour_credit``: its earner's fixed $50, due 48 hours after it is
recorded, owed and in the Billing Administrators' 8 AM digest until an admin settles it or sends it through
Stripe (#1896, tests/billing/tour_credit_hold_spec.py), from the platform's balance (no charge behind it).
Names are made up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from billing import payouts
from billing.models import BillingSettings, Payout, PayoutAccount, TourCredit
from billing.notifications import _payout_item
from core.events.resolvers import open_request_urls
from core.models import EventDelivery
from membership.models import AdminCapability, Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


def _turn_on() -> None:
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=NOW - timedelta(days=30))


def _member(name: str, **kwargs: Any) -> Member:
    return MemberFactory(full_legal_name=name, preferred_name="", **kwargs)


def _connect(member: Member, since: datetime | None = None) -> PayoutAccount:
    return PayoutAccount.objects.create(
        member=member,
        stripe_account_id=f"acct_{member.pk}",
        livemode=False,
        status=PayoutAccount.Status.ACTIVE,
        active_since=since or NOW - timedelta(days=20),
    )


def _credit(
    earner: Member,
    *,
    kind: str = TourCredit.Kind.TOUR,
    recorded: datetime | None = None,
    new_member: Member | None = None,
) -> TourCredit:
    """A credit recorded at ``recorded`` (default three days ago, so it fell due a day ago)."""
    joined = new_member or _member("Olivia Vantongeren", join_date=date(2026, 11, 30))
    credit = TourCredit.objects.create(
        kind=kind,
        earner=earner,
        new_member=joined,
        matched_by=TourCredit.MatchedBy.EMAIL,
        origin=TourCredit.Origin.JOINED,
    )
    TourCredit.objects.filter(pk=credit.pk).update(created_at=recorded or NOW - timedelta(days=3))
    credit.refresh_from_db()
    return credit


def _choose_stripe(credit: TourCredit) -> None:
    """Record the due credit, then choose Send through Stripe for it (#1896), as an admin does."""
    assert payouts.send_credits_through_stripe([credit.pk], payee_pk=credit.earner_id, by=None, now=NOW) == 1


class _Stripe:
    """The Stripe calls a send makes, mocked; ``refuse`` makes every transfer a definite refusal."""

    def __init__(self, refuse: Exception | None = None) -> None:
        self.transfers: list[dict[str, Any]] = []
        self.refuse = refuse
        self.charges: list[str] = []

    def __enter__(self) -> _Stripe:
        def transfer(**kwargs: Any) -> str:
            if self.refuse is not None:
                raise self.refuse
            self.transfers.append(kwargs)
            return f"tr_{len(self.transfers)}"

        def charge(**kwargs: Any) -> str:
            self.charges.append(kwargs["payment_intent_id"])
            return "ch_x"

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfer", return_value=None),
            patch("billing.stripe_utils.charge_for_payment_intent", side_effect=charge),
            patch("billing.stripe_utils.create_transfer", side_effect=transfer),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


def _billing_admin() -> Member:
    user = User.objects.create_user(username="credit-biller", password="pass", email="credit-biller@example.com")
    member: Member = user.member  # type: ignore[attr-defined]
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _digest_rows() -> list[EventDelivery]:
    """The owed credit's queued digest lines: each waits, PENDING, for the 8 AM email."""
    return list(EventDelivery.objects.filter(event_key="billing.tour_credit_owed_admin", channel="digest"))


def describe_the_line_text():
    def it_names_the_toured_member_and_the_day_they_joined():
        credit = _credit(_member("Wren Halvorsen"))
        assert credit.line_text == "Tour credit: toured Olivia V., joined Nov 30"

    def it_names_who_was_referred():
        credit = _credit(_member("Wren Halvorsen"), kind=TourCredit.Kind.REFERRAL)
        assert credit.line_text == "Referral credit: referred Olivia V."

    def it_falls_back_to_the_day_it_was_recorded_without_a_join_date():
        credit = _credit(_member("Wren Halvorsen"), new_member=_member("Olivia Vantongeren", join_date=None))
        assert credit.line_text == "Tour credit: toured Olivia V., joined Dec 11"


def describe_the_one_rule():
    def it_never_sends_a_credit_on_its_own_whatever_the_earners_account():
        _turn_on()
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        (earning,) = payouts._earnings([], [], tour_credits=payouts._tour_credits().filter(pk=credit.pk))
        since = NOW - timedelta(days=30)
        assert payouts.goes_through_stripe(earning, _connect(earner), since) is False
        assert payouts.goes_through_stripe(earning, None, since) is False

    def it_says_why_a_credit_is_owed():
        _turn_on()
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        (earning,) = payouts._earnings([], [], tour_credits=payouts._tour_credits().filter(pk=credit.pk))
        account = _connect(earner, since=NOW - timedelta(days=1))
        assert payouts._owed_reason(earning, account) == Payout.OwedReason.AWAITING_CHOICE
        account.status = PayoutAccount.Status.NEEDS_INFO
        assert payouts._owed_reason(earning, account) == Payout.OwedReason.NOT_CONNECTED
        assert payouts._owed_reason(earning, None) == Payout.OwedReason.NOT_CONNECTED


def describe_the_send_run():
    def it_sends_a_chosen_credit_from_the_platform_balance_and_shows_sent():
        _turn_on()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        credit = _credit(earner)
        _choose_stripe(credit)
        with _Stripe() as fake:
            run = payouts.run_payouts(NOW)
        payout = Payout.objects.get(tour_credit=credit)
        assert (run.created, run.sent) == (0, 1)
        assert payout.status == Payout.Status.SENT
        assert payout.payee == earner and payout.amount_cents == 5000
        assert payout.source == credit and payout.source_kind == "tour_credit" and payout.paid_on == credit.created_at
        (sent,) = fake.transfers
        assert sent["source_transaction"] is None
        assert sent["amount_cents"] == 5000
        assert fake.charges == []
        rows = payouts.payee_earnings(earner, NOW).rows
        assert [(row.item, row.state) for row in rows] == [("Tour credit: toured Olivia V., joined Nov 30", "sent")]

    def it_waits_48_hours_after_the_credit_is_recorded():
        _turn_on()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        _credit(earner, recorded=NOW - timedelta(hours=10))
        with _Stripe() as fake:
            run = payouts.run_payouts(NOW)
        assert run.created == 0 and fake.transfers == []
        assert [row.state for row in payouts.payee_earnings(earner, NOW).rows] == ["waiting"]

    def it_records_a_credit_owed_by_hand_for_an_unconnected_earner_and_tells_the_billing_admins():
        _turn_on()
        biller = _billing_admin()
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        with _Stripe() as fake:
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(tour_credit=credit)
        assert payout.status == Payout.Status.OWED_MANUALLY
        assert payout.owed_reason == Payout.OwedReason.NOT_CONNECTED
        assert fake.transfers == []
        (row,) = _digest_rows()
        assert row.status == EventDelivery.Status.PENDING
        assert row.target_ref == f"user:{biller.user_id}"
        assert row.period == f"tour_credit_owed:{credit.pk}"
        assert "Tour credit: toured Olivia V., joined Nov 30" in row.body
        assert "$" not in f"{row.title}{row.body}"  # the amount is a holder of Financials' to see (#1892)
        assert row.url == reverse("billing_reconciliation_tour_credit", args=[credit.pk])

    def it_drops_the_digest_line_once_the_credit_is_marked_paid():
        _turn_on()
        _billing_admin()
        credit = _credit(_member("Wren Halvorsen"))
        with _Stripe():
            payouts.run_payouts(NOW)
        rows = _digest_rows()
        assert open_request_urls("billing.tour_credit_owed_admin", rows) == {rows[0].url}
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, credit.earner_id)], by=None)
        assert open_request_urls("billing.tour_credit_owed_admin", rows) == set()

    def it_drops_the_digest_line_once_the_credit_is_paid_by_credit():
        _turn_on()
        _billing_admin()
        credit = _credit(_member("Wren Halvorsen"))
        with _Stripe():
            payouts.run_payouts(NOW)
        rows = _digest_rows()
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, credit.earner_id)], by=None, paid_as=Payout.PaidAs.CREDIT)
        assert open_request_urls("billing.tour_credit_owed_admin", rows) == set()

    def it_fails_loudly_on_a_short_balance_and_retries():
        _turn_on()
        _billing_admin()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        credit = _credit(earner)
        _choose_stripe(credit)
        short = stripe.InvalidRequestError(
            "Insufficient funds in your Stripe balance.", None, code="balance_insufficient"
        )
        with _Stripe(refuse=short):
            run = payouts.run_payouts(NOW)
        payout = Payout.objects.get(tour_credit=credit)
        assert run.failed == 1
        assert payout.status == Payout.Status.FAILED
        assert "Insufficient funds" in payout.failure_reason
        assert EventDelivery.objects.filter(event_key="billing.payout_failed_admin", channel="email").count() == 1
        with _Stripe() as fake:
            payouts.run_payouts(NOW + timedelta(days=1))
        payout.refresh_from_db()
        assert payout.status == Payout.Status.SENT and payout.attempt == 2
        assert fake.transfers[0]["source_transaction"] is None

    def it_owes_by_hand_and_digests_a_credit_stripe_gave_up_on():
        _turn_on()
        _billing_admin()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        credit = _credit(earner)
        _choose_stripe(credit)
        short = stripe.InvalidRequestError(
            "Insufficient funds in your Stripe balance.", None, code="balance_insufficient"
        )
        with _Stripe(refuse=short):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(tour_credit=credit)
        with _Stripe():
            assert payout.give_up("Stripe kept refusing it.", lookup=False) is True
        assert payout.status == Payout.Status.OWED_MANUALLY
        assert [row.request_ref for row in _digest_rows()] == [f"tour_credit_owed:{credit.pk}"]

    def it_names_the_credit_in_the_admins_alert():
        _turn_on()
        credit = _credit(_member("Wren Halvorsen"))
        with _Stripe():
            payouts.run_payouts(NOW)
        assert _payout_item(Payout.objects.get(tour_credit=credit)) == "Tour credit: toured Olivia V., joined Nov 30"

    def it_never_flags_a_refund_on_a_credit():
        _turn_on()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        credit = _credit(earner)
        _choose_stripe(credit)
        with _Stripe():
            payouts.run_payouts(NOW)
        payouts.flag_refunds_past_a_send(Payout.objects.get(tour_credit=credit))  # nothing to read, nothing raised

    def it_keeps_the_amount_when_it_retries():
        _turn_on()
        earner = _member("Wren Halvorsen")
        _connect(earner)
        credit = _credit(earner)
        _choose_stripe(credit)
        with _Stripe():
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(tour_credit=credit)
        assert payouts._current_earnings(payout)[0].share_cents == 5000


def describe_the_earner():
    def it_makes_a_member_with_only_a_credit_a_payee():
        earner = _member("Wren Halvorsen")
        assert payouts.has_earning(earner) is False
        _credit(earner)
        assert payouts.has_earning(earner) is True

    def it_shows_the_credit_on_settings_payouts_not_paid_yet_and_then_sent(client: Client):
        _turn_on()
        user = User.objects.create_user(username="wren", password="pass", email="wren@example.com")
        earner: Member = user.member  # type: ignore[attr-defined]
        credit = _credit(earner, kind=TourCredit.Kind.REFERRAL)
        client.login(username="wren", password="pass")
        url = f"{reverse('hub_user_settings')}?tab=payouts"
        content = client.get(url).content.decode()
        assert "Referral credit: referred Olivia V." in content
        assert "Not paid yet" in content
        assert "Paid at month end" not in content
        with _Stripe():
            payouts.run_payouts(NOW)
        _connect(earner, since=NOW - timedelta(days=10))
        Payout.objects.filter(tour_credit=credit).update(status=Payout.Status.SENT, sent_at=NOW)
        content = client.get(url).content.decode()
        assert "Referral credit: referred Olivia V." in content
        assert "Sent Dec 14" in content
