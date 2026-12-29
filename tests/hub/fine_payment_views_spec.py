"""BDD specs for a fine's page once it is invoiced (#1676, part 2): Pay, the way back from Stripe, changes and refunds."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.urls import reverse

from billing import fines, refunds
from billing.models import Fine
from membership.models import AdminCapability, Member
from membership.services.account_deletion import delete_own_account
from tests.billing.fine_payments_spec import FakeStripe
from tests.hub.fine_views_spec import _as, _draft, _executor, _officer, _person, _said
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def fake() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with fake.patched():
        yield fake


def _past_deadline(fine: Fine) -> Fine:
    assert fine.sent_at is not None
    Fine.objects.filter(pk=fine.pk).update(
        sent_at=fine.sent_at - timedelta(days=3), contest_deadline=fine.sent_at - timedelta(days=1)
    )
    return Fine.objects.get(pk=fine.pk)


@pytest.fixture
def due() -> Fine:
    """A sent $20 fine whose 48 hours are over and whose invoice has not gone out."""
    guild = GuildFactory()
    return _past_deadline(fines.submit(_draft(_officer(guild), guild)))


@pytest.fixture
def invoiced(due: Fine) -> Fine:
    assert fines.invoice(due) == "sent"
    return Fine.objects.get(pk=due.pk)


def _url(name: str, fine: Fine) -> str:
    return reverse(name, args=[fine.pk])


def _page(member: Member, fine: Fine) -> str:
    return str(_as(member).get(_url("hub_fine", fine)).content.decode())


def _pay_through(fake: FakeStripe, fine: Fine) -> Any:
    client = _as(fine.member)
    client.post(_url("hub_fine_pay", fine))
    fake.pay("cs_1")
    return client.get(_url("hub_fine_return", fine))


def describe_before_the_invoice():
    def it_promises_an_invoice_and_offers_no_pay(due):
        theirs = _page(due.member, due)
        assert "We'll email you an invoice." in theirs and "data-fine-pay" not in theirs
        assert "invoice" not in _page(due.issued_by, due).split("data-fine-stands>")[1].split("</div>")[0]

    def it_tells_the_officer_when_no_invoice_can_reach_the_member(due):
        assert "data-fine-unreachable" not in _page(due.issued_by, due)
        delete_own_account(due.member)
        assert "so the invoice can't reach them" in _page(due.issued_by, due)

    def it_says_an_uncontested_fine_is_invoiced_and_never_names_the_tab():
        guild = GuildFactory()
        fine = fines.submit(_draft(_officer(guild), guild))
        page = _page(fine.member, fine)
        assert "If you don't, we'll email you an invoice." in page and "on your tab" not in page


def describe_paying():
    def it_shows_the_member_alone_a_pay_button_and_never_charges_on_a_get(fake, invoiced):
        page = _page(invoiced.member, invoiced)
        assert "Pay $20.00" in page and "data-fine-outcome>Unpaid<" in page
        assert not fake.opened
        officer = _page(invoiced.issued_by, invoiced)
        assert "data-fine-outcome>Unpaid<" in officer and "data-fine-pay" not in officer
        for name in ("hub_fine_pay", "hub_fine_return"):
            method = "post" if name == "hub_fine_pay" else "get"
            assert getattr(_as(invoiced.issued_by), method)(_url(name, invoiced)).status_code == 403
            assert getattr(_as(_person("Plain Member")), method)(_url(name, invoiced)).status_code == 404

    def it_goes_to_checkout_and_reads_paid_on_the_way_back(fake, invoiced):
        client = _as(invoiced.member)
        response = client.post(_url("hub_fine_pay", invoiced))
        assert response["Location"] == "https://checkout.stripe.com/cs_1"
        waiting = client.get(_url("hub_fine_return", invoiced))
        assert "data-fine-pending" in waiting.content.decode() and "Pay $20.00" in waiting.content.decode()
        fake.pay("cs_1")
        landed = client.get(_url("hub_fine_return", invoiced))
        assert (landed["Location"], "Paid. Thank you." in _said(landed)) == (_url("hub_fine", invoiced), True)
        for member in (invoiced.member, invoiced.issued_by):
            page = _page(member, invoiced)
            assert "data-fine-outcome>Paid<" in page and "$20.00 on " in page and "data-fine-pay>" not in page
        assert "already paid" in _said(client.post(_url("hub_fine_pay", invoiced)))

    def it_says_so_when_stripe_is_down(fake, invoiced):
        fake.down = True
        response = _as(invoiced.member).post(_url("hub_fine_pay", invoiced))
        assert "couldn't open the payment page" in _said(response)

    def it_refuses_a_fine_that_is_not_invoiced(fake, due):
        assert "nothing to pay" in _said(_as(due.member).post(_url("hub_fine_pay", due)))

    def it_says_a_payment_after_a_void_comes_back(fake, invoiced):
        client = _as(invoiced.member)
        client.post(_url("hub_fine_pay", invoiced))
        fake.process("cs_1")
        fines.decide(invoiced, by=_executor(), decision="void", note="No.")
        fake.pay("cs_1")
        said = _said(client.get(_url("hub_fine_return", invoiced)))
        assert "voided before your payment came in" in said and "Thank you" not in said


def describe_changing_it_after():
    def it_is_offered_before_the_invoice_too(due):
        executor = _executor()
        assert "Reduce or Void This Fine" in _page(executor, due)
        Fine.objects.update(status="sent")
        said = _said(_as(executor).post(_url("hub_fine_decide", due), {"decision": "void", "note": "No."}))
        assert "Decided. We emailed Finn Fined." in said and Fine.objects.get().is_void

    def it_warns_the_officer_of_a_suspended_member_the_portal_locks_out(due):
        Member.objects.filter(pk=due.member_id).update(status=Member.Status.SUSPENDED)
        assert _as(due.member).get(_url("hub_fine", due))["Location"].startswith(reverse("account_locked"))
        assert fines.invoice(due) == "unreachable"
        assert "so the invoice can't reach them" in _page(due.issued_by, due)

    def it_tells_the_decider_only_what_happened_after_a_dashboard_refund(fake, invoiced):
        _pay_through(fake, invoiced)
        executor = _executor()
        fake.refusing = True
        url = _url("hub_fine_decide", invoiced)
        _as(executor).post(url, {"decision": "reduce", "amount": "10", "note": "Half."})
        fake.refusing = False
        fresh = Fine.objects.get()
        refunds.reconcile_dashboard_refund(fresh, stripe_refund_id="re_d", amount_cents=1000, stripe_status="succeeded")
        assert "data-fine-refund-failed" not in _page(executor, invoiced)
        said = _said(_as(executor).post(url, {"decision": "void", "note": "None."}))
        assert "Decided. We emailed Finn Fined." in said and "Stripe refused" not in said.split("Decided.")[-1]
        assert fake.refunds == [("pi_cs_1", 1000)]

    def it_offers_the_decider_reduce_or_void(fake, invoiced):
        executor = _executor()
        page = _page(executor, invoiced)
        assert "Reduce or Void This Fine" in page and 'value="uphold"' not in page
        assert "data-fine-decide" not in _page(invoiced.issued_by, invoiced)
        url = _url("hub_fine_decide", invoiced)
        client = _as(executor)
        assert "note" in client.post(url, {"decision": "void"}).context["decision_form"].errors
        assert "decision" in client.post(url, {"decision": "uphold", "note": "x"}).context["decision_form"].errors
        assert "We emailed Finn Fined" in _said(client.post(url, {"decision": "reduce", "amount": "10", "note": "x"}))
        assert "Pay $10.00" in _page(invoiced.member, invoiced)
        client.post(url, {"decision": "void", "note": "No."})
        page = _page(invoiced.member, invoiced)
        assert "Your fine was voided. You owe nothing." in page and "data-fine-pay" not in page

    def it_shows_what_was_refunded_to_both(fake, invoiced):
        _pay_through(fake, invoiced)
        _as(_executor()).post(
            _url("hub_fine_decide", invoiced), {"decision": "reduce", "amount": "5", "note": "Shared."}
        )
        for member in (invoiced.member, invoiced.issued_by):
            page = _page(member, invoiced)
            assert "data-fine-refunded" in page and "$15.00 on " in page and "data-fine-outcome>Paid<" in page

    def it_shows_a_refused_refund_and_lets_only_refunders_retry_it(fake, invoiced):
        _pay_through(fake, invoiced)
        fake.refusing = True
        executor = _executor()
        said = _said(_as(executor).post(_url("hub_fine_decide", invoiced), {"decision": "void", "note": "No."}))
        assert "Stripe refused the refund" in said
        assert "We owe you a $20.00 refund." in _page(invoiced.member, invoiced)
        page = _page(executor, invoiced)
        assert "The $20.00 refund didn&#x27;t go through" in page or "The $20.00 refund didn't go through" in page
        assert "data-fine-refund-retry" not in page
        executor.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        assert "data-fine-refund-retry" in _page(executor, invoiced)
        fake.refusing = False
        retry = reverse("billing_payment_refund_retry", args=[invoiced.refunds.get().pk])
        assert _as(executor).post(retry).status_code == 204
        assert fake.refunds == [("pi_cs_1", 2000)]
        assert "data-fine-refunded" in _page(invoiced.member, invoiced)

    def it_shows_a_refund_stripe_is_still_sending(fake, invoiced):
        _pay_through(fake, invoiced)
        with patch("billing.stripe_utils.create_refund", return_value={"id": "re_1", "status": "pending"}):
            _as(_executor()).post(_url("hub_fine_decide", invoiced), {"decision": "void", "note": "No."})
        assert "Refund on its way" in _page(invoiced.member, invoiced)

    def it_says_so_when_the_invoice_did_not_go_out_with_the_decision():
        guild = GuildFactory()
        fine = fines.contest(fines.submit(_draft(_officer(guild), guild)), text="No.")
        with patch("billing.fines._email_member", return_value=False):
            said = _said(_as(_executor()).post(_url("hub_fine_decide", fine), {"decision": "uphold", "note": "Yes."}))
        assert "The invoice did not go out." in said


def describe_what_part_1_left():
    def it_says_what_to_do_with_a_waiting_fine_that_no_longer_needs_approval():
        guild, admin = GuildFactory(), _person("Ad Min", admin=True)
        officer = _officer(guild)
        fine = _draft(officer, guild)
        Fine.objects.update(status="awaiting_approval")
        page = _page(officer, fine)
        assert "It no longer needs approval" in page and "Olive Officer can press Edit and send it" in page
        officer.guild_staff_roles.all().delete()
        page = _page(admin, fine)
        assert "an admin can approve it as it is." in page and "press Edit" not in page

    def it_says_nobody_was_emailed_when_the_member_is_gone():
        guild = GuildFactory()
        fine = fines.submit(_draft(_officer(guild), guild))
        User.objects.filter(pk=fine.member.user_id).update(is_active=False)
        said = _said(_as(fine.issued_by).post(_url("hub_fine_cancel", fine)))
        assert "has no working account and email, so nobody was emailed." in said and "We emailed" not in said
