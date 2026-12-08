"""BDD specs for the Piece sold notices (#1484, part 5): each artist hears by bell, email and push, the Billing
Administrators on the bell, once per sale and never for a released hold."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core import mail
from django.db import transaction

from billing.models import BillingSettings, PayoutAccount
from core.events.channels import push_channel_for
from core.models import Notification
from membership.models import AdminCapability, Member
from sell import notices, sales
from sell.models import Piece, PieceArtist, Sale, SaleArtist
from tests.membership.factories import MemberFactory
from tests.sell.checkout_spec import FakeStripe
from tests.sell.conftest import user_of
from tests.sell.factories import PieceFactory, SaleFactory

pytestmark = pytest.mark.django_db

SOLD = "sell.piece_sold"
SOLD_ADMIN = "sell.piece_sold_admin"
STRIPE = "billing.stripe_utils"
# Noon Pacific on Tuesday, December 8; the share falls due 48 hours later, on Thursday, December 10.
NOON_TUESDAY = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)


@pytest.fixture
def stripe() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with (
        patch(f"{STRIPE}.retrieve_payment_intent", side_effect=fake.retrieve_payment_intent),
        patch(f"{STRIPE}.capture_payment_intent", side_effect=fake.capture_payment_intent),
        patch(f"{STRIPE}.cancel_payment_intent", side_effect=fake.cancel_payment_intent),
    ):
        yield fake


@pytest.fixture
def push() -> Iterator[MagicMock]:
    with patch("core.events.channels.PushAdapter.deliver", return_value=True) as deliver:
        yield deliver


def _artists() -> tuple[Member, Member]:
    wren = MemberFactory(preferred_name="Wren", _pre_signup_email="wren@example.com")
    ada = MemberFactory(preferred_name="Ada", _pre_signup_email="ada@example.com")
    user_of(wren), user_of(ada)
    return wren, ada


def _piece(wren: Member, ada: Member, **fields: Any) -> Piece:
    """A $28 piece by Wren (60%) and Ada (40%)."""
    piece = PieceFactory(created_by=wren, price=Decimal("28.00"), **fields)
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=ada, share_percent=40)
    return piece


def _billing_admin() -> Member:
    member = MemberFactory(preferred_name="Bea", _pre_signup_email="bea.billing@example.com")
    user_of(member)
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _sell(stripe: FakeStripe, piece: Piece, name: str, capture: Any) -> sales.Outcome:
    session = stripe.hold(piece, name)
    with capture(execute=True):
        return sales.settle(piece.pk, payment_intent=f"pi_{name}", session_id=session)


def _sale(wren: Member, ada: Member) -> Sale:
    """A recorded sale at noon Tuesday, made without the task so a spec runs it by hand."""
    sale = SaleFactory(piece=_piece(wren, ada), sold_at=NOON_TUESDAY)
    SaleArtist.objects.create(sale=sale, member=wren, share_percent=60)
    SaleArtist.objects.create(sale=sale, member=ada, share_percent=40)
    return sale


def _email_to(address: str) -> Any:
    return next(message for message in mail.outbox if message.to == [address])


def describe_the_estimates():
    def it_takes_stripe_s_standard_card_rate():
        # 2.9% of $28 is 81.2 cents, rounded to 81, plus 30.
        assert sales.estimated_fee_cents(2800) == 111

    def it_keeps_twenty_percent_for_past_lives_until_part_6_reads_billing_settings():
        assert sales.past_lives_percent() == 20

    def it_takes_the_fee_then_past_lives_then_the_artist_s_share():
        # ($28.00 - $1.11) x 80% x 60% = $12.9072, to the cent.
        assert sales.estimated_share_cents(2800, 60) == 1291
        assert sales.estimated_share_cents(2800, 40) == 860
        assert sales.estimated_share_cents(2800, 100) == 2151


def describe_a_sale():
    def it_tells_each_artist_by_bell_email_and_push_with_estimates(stripe, push, django_capture_on_commit_callbacks):
        wren, ada = _artists()
        piece = _piece(wren, ada, quantity=2)
        assert _sell(stripe, piece, "a", django_capture_on_commit_callbacks) is sales.Outcome.BOUGHT

        bell = Notification.objects.get(trigger=SOLD, user=wren.user)
        assert bell.title == "Your piece sold: Speckled Moon Mug"
        assert bell.body.startswith("It sold for $28.00. Your share is about $12.91, paid by hand at the end of ")
        assert bell.body.endswith("Both are estimates until Stripe's fee is known.")
        assert bell.url == "/sell/"
        assert "about $8.60" in Notification.objects.get(trigger=SOLD, user=ada.user).body

        email = _email_to("wren@example.com")
        assert email.subject == "Your piece sold: Speckled Moon Mug"
        assert "Your share: about $12.91 (estimate)" in email.body
        assert "(estimate)" in email.body.split("Paid ", 1)[1].splitlines()[0]
        assert "Stripe's card fee of about $1.11, less Past Lives' 20%, times your 60% of what the artists get" in (
            email.body
        )
        html = email.alternatives[0][0]
        assert "Your share: about $12.91</strong>" in html and "/sell/" in html
        assert "about $8.60" in _email_to("ada@example.com").body

        assert {call.args[0] for call in push.call_args_list} == {wren.user, ada.user}
        assert push_channel_for(SOLD) == "general"  # the Android app files it in General

    def it_gives_the_billing_administrators_a_bell_item(stripe, push, django_capture_on_commit_callbacks):
        wren, ada = _artists()
        bea = _billing_admin()
        piece = _piece(wren, ada)
        _sell(stripe, piece, "a", django_capture_on_commit_callbacks)
        bell = Notification.objects.get(trigger=SOLD_ADMIN)
        assert bell.user == bea.user
        assert bell.title == "A piece sold: Speckled Moon Mug"
        assert bell.body == "A Shopper bought Speckled Moon Mug by Wren and Ada for $28.00."
        assert bell.url == f"/p/{piece.uuid}/"  # the members host sends it on to the public host
        assert not [message for message in mail.outbox if message.to == ["bea.billing@example.com"]]

    def it_waits_for_the_commit_and_tells_nobody_when_it_rolls_back(stripe, push, django_capture_on_commit_callbacks):
        wren, ada = _artists()
        piece = _piece(wren, ada)
        session = stripe.hold(piece, "a")
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError), transaction.atomic():
                sales.settle(piece.pk, payment_intent="pi_a", session_id=session)
                assert not Notification.objects.exists()
                raise RuntimeError("the commit is lost")
        assert not Sale.objects.exists()
        assert not Notification.objects.exists() and mail.outbox == []

    def it_tells_the_artists_once_however_often_the_settle_or_the_task_runs(
        stripe, push, django_capture_on_commit_callbacks
    ):
        wren, ada = _artists()
        _billing_admin()
        piece = _piece(wren, ada, quantity=3)
        _sell(stripe, piece, "a", django_capture_on_commit_callbacks)
        _sell(stripe, piece, "a", django_capture_on_commit_callbacks)  # the webhook after the return page
        notices.notify_sold.call(Sale.objects.get().pk)  # the worker runs the task again
        assert Notification.objects.filter(trigger=SOLD).count() == 2
        assert Notification.objects.filter(trigger=SOLD_ADMIN).count() == 1
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "ada@example.com",
            "wren@example.com",
        ]
        assert push.call_count == 2

    def it_tells_a_second_sale_s_artists_again(stripe, push, django_capture_on_commit_callbacks):
        wren, ada = _artists()
        piece = _piece(wren, ada, quantity=3)
        _sell(stripe, piece, "a", django_capture_on_commit_callbacks)
        _sell(stripe, piece, "b", django_capture_on_commit_callbacks)
        assert Notification.objects.filter(trigger=SOLD, user=wren.user).count() == 2


def describe_a_released_hold():
    def it_tells_nobody_about_the_shopper_who_missed_the_last_copy(stripe, push, django_capture_on_commit_callbacks):
        wren, ada = _artists()
        _billing_admin()
        piece = _piece(wren, ada, quantity=1)
        assert _sell(stripe, piece, "a", django_capture_on_commit_callbacks) is sales.Outcome.BOUGHT
        assert _sell(stripe, piece, "b", django_capture_on_commit_callbacks) is sales.Outcome.JUST_SOLD
        assert stripe.cancels == ["pi_b"]
        assert Notification.objects.filter(trigger=SOLD).count() == 2
        assert Notification.objects.filter(trigger=SOLD_ADMIN).count() == 1
        assert len(mail.outbox) == 2


def describe_when_it_is_paid():
    def it_says_about_48_hours_after_the_sale_when_payouts_go_through_stripe(push):
        wren, ada = _artists()
        settings = BillingSettings.load()
        BillingSettings.objects.filter(pk=settings.pk).update(connect_enabled=True)
        PayoutAccount.objects.create(
            member=wren,
            stripe_account_id="acct_wren",
            livemode=not settings.test_mode,
            status=PayoutAccount.Status.ACTIVE,
        )
        notices.notify_sold.call(_sale(wren, ada).pk)
        assert "paid about Thursday, December 10." in Notification.objects.get(trigger=SOLD, user=wren.user).body
        email = _email_to("wren@example.com")
        assert "Paid about Thursday, December 10 (estimate)" in email.body
        assert "Payouts aren't set up for you" not in email.body
        assert "A Shopper bought Speckled Moon Mug for $28.00 on Tuesday, December 8." in email.body

    def it_says_month_end_by_hand_without_payouts_set_up(push):
        wren, ada = _artists()
        notices.notify_sold.call(_sale(wren, ada).pk)
        body = _email_to("ada@example.com").body
        assert "Paid by hand at the end of December (estimate)" in body
        assert "Payouts aren't set up for you, so Past Lives pays your share by hand at the end of the month." in body

    @pytest.mark.parametrize("status", [PayoutAccount.Status.NEEDS_INFO, PayoutAccount.Status.PAUSED])
    def it_says_month_end_for_an_account_stripe_has_not_turned_on(push, status: str):
        wren, ada = _artists()
        settings = BillingSettings.load()
        BillingSettings.objects.filter(pk=settings.pk).update(connect_enabled=True)
        PayoutAccount.objects.create(
            member=wren, stripe_account_id="acct_wren", livemode=not settings.test_mode, status=status
        )
        notices.notify_sold.call(_sale(wren, ada).pk)
        assert "Paid by hand at the end of December" in _email_to("wren@example.com").body

    def it_says_month_end_while_payouts_are_off_even_with_an_active_account(push):
        wren, ada = _artists()
        PayoutAccount.objects.create(
            member=wren,
            stripe_account_id="acct_wren",
            livemode=not BillingSettings.load().test_mode,
            status=PayoutAccount.Status.ACTIVE,
        )
        notices.notify_sold.call(_sale(wren, ada).pk)
        assert "Paid by hand at the end of December" in _email_to("wren@example.com").body


def describe_the_email():
    def it_leaves_out_the_share_clause_for_a_piece_with_one_artist(push):
        wren, _ada = _artists()
        sale = SaleFactory(piece=PieceFactory(created_by=wren, price=Decimal("28.00")), sold_at=NOON_TUESDAY)
        SaleArtist.objects.create(sale=sale, member=wren, share_percent=100)
        notices.notify_sold.call(sale.pk)
        body = _email_to("wren@example.com").body
        assert "Your share: about $21.51 (estimate)" in body
        assert "less Past Lives' 20%. Stripe's exact fee" in body
        assert "of what the artists get" not in body

    def it_skips_an_artist_with_no_account_and_still_tells_the_rest(push):
        wren, ada = _artists()
        sale = _sale(wren, ada)
        Member.objects.filter(pk=ada.pk).update(user=None)
        notices.notify_sold.call(sale.pk)
        assert list(Notification.objects.filter(trigger=SOLD).values_list("user", flat=True)) == [wren.user.pk]
        assert [message.to for message in mail.outbox] == [["wren@example.com"]]
