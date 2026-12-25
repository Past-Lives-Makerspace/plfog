"""One signup open in two tabs: a tab only finishes the signup as it stands, with the credit it still holds (#1842)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing import credit_spend
from billing.credit_spend import hold_for_order, hold_for_registration, release_request_hold
from billing.exceptions import SignupMovedOnError
from billing.models import Credit
from classes import views
from classes.exceptions import RegistrationStateError
from classes.factories import DiscountCodeFactory, UserFactory
from classes.models import EXPIRED_HOLD_CANCEL_REASON, ClassOffering, Registration
from classes.webhook_handlers import handle_checkout_session_expired
from membership.models import Member
from tests.classes.price_options import choice, me, options_class, signup
from tests.classes.seat_orders import CHECKOUT, EXPIRE, JORDAN, checkout_session, order, paid_class, seats_on

pytestmark = pytest.mark.django_db

RETRIEVE = "billing.stripe_utils.retrieve_checkout_session"
HOLD = "billing.credit_spend.hold_for_registration"
Status = Registration.Status


@pytest.fixture
def member(client: Client) -> Member:
    """Signed in, with $200 of credit."""
    user = UserFactory()
    client.force_login(user)
    result: Member = user.member
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=20000, member=result, kind=Credit.Kind.REDEEMED)
    return result


@pytest.fixture
def checkout() -> Any:
    with patch(CHECKOUT) as mock:
        mock.return_value = checkout_session("cs_one")
        yield mock


def _with_credit(cents: int, **extra: str) -> dict[str, str]:
    return me(None, use_credit="on", credit_shown_cents=str(cents), **extra)


def _open(session_id: str = "cs_one") -> dict[str, Any]:
    return {"id": session_id, "status": "open", "payment_status": "unpaid", "amount_total": 1, "url": "https://x.test"}


def _after_the_hold(change: Any) -> Any:
    """The other tab's ``change`` lands between this tab's credit hold and its confirm."""

    def slow(registration: Registration, *args: Any, **kwargs: Any) -> Any:
        spend = hold_for_registration(registration, *args, **kwargs)
        change(Registration.objects.get(pk=registration.pk))
        return spend

    return patch(HOLD, slow)


def describe_a_signup_its_credit_covers():
    def _drop_the_credit(row: Registration) -> None:
        hold_for_registration(row, None, price_cents=10000, shown_cents=0)

    def it_is_not_confirmed_once_its_credit_went_back(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)
        with _after_the_hold(_drop_the_credit):
            response = client.post(offering.register_path, _with_credit(10000))
        assert Registration.objects.get().status == Status.PENDING
        assert response.url.startswith(offering.register_path)
        assert Credit.objects.dollar_balance(member) == 20000

    def it_is_not_confirmed_when_only_the_ledger_disagrees(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)
        with _after_the_hold(lambda row: Credit.objects.held_by(row).delete()):
            client.post(offering.register_path, _with_credit(10000))
        assert Registration.objects.get().status == Status.PENDING

    def it_is_not_confirmed_once_it_was_let_go(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)
        with _after_the_hold(lambda row: row.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)):
            response = client.post(offering.register_path, _with_credit(10000))
        assert Registration.objects.get().status == Status.CANCELLED
        assert response.url == offering.register_path
        assert "Sign up again" in str(list(get_messages(response.wsgi_request))[0])
        assert Credit.objects.dollar_balance(member) == 20000

    def it_gives_its_own_hold_back_when_another_tab_changed_the_option(member, checkout, client: Client):
        offering, walnut = options_class()

        def pick_walnut(row: Registration) -> None:
            row.take_choice(choice(offering, walnut))
            row.save()

        with _after_the_hold(pick_walnut):
            response = client.post(offering.register_path, _with_credit(10000))
        row = Registration.objects.get()
        assert (row.status, row.option_name, row.credit_cents) == (Status.PENDING, "Walnut frame", 0)
        assert response.url == f"{offering.register_path}?price_option={walnut.pk}"
        assert Credit.objects.dollar_balance(member) == 20000

    def it_pays_with_what_it_holds(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)
        client.post(offering.register_path, _with_credit(10000))
        row = Registration.objects.get()
        assert (row.status, row.credit_cents, row.amount_paid_cents) == (Status.CONFIRMED, 10000, 10000)
        assert Credit.objects.dollar_balance(member) == 10000
        checkout.assert_not_called()

    def it_records_the_code_it_was_priced_with(checkout, client: Client):
        offering = paid_class(price_cents=10000)
        code = DiscountCodeFactory(code="FREE", discount_pct=100)
        with _after_the_hold(lambda row: Registration.objects.filter(pk=row.pk).update(discount_code=None)):
            client.post(offering.register_path, me(None, discount_code="FREE"))
        assert Registration.objects.get().discount_code == code


def describe_holding_credit():
    @pytest.mark.parametrize("status", [Status.CONFIRMED, Status.CANCELLED])
    def it_leaves_a_signup_that_is_no_longer_unpaid_alone(member, status: str):
        row = signup(paid_class(price_cents=10000), status=Status.PENDING)
        hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        Registration.objects.update(status=status)
        with pytest.raises(SignupMovedOnError):
            hold_for_registration(row, None, price_cents=10000, shown_cents=0)
        row.refresh_from_db()
        assert row.credit_cents == 10000
        assert Credit.objects.dollar_balance(member) == 10000

    def it_reads_what_the_saved_row_holds(member):
        row = signup(paid_class(price_cents=10000), status=Status.PENDING)
        stale = Registration.objects.get(pk=row.pk)
        hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        hold_for_registration(stale, None, price_cents=10000, shown_cents=0)
        row.refresh_from_db()
        assert row.credit_cents == 0
        assert Credit.objects.dollar_balance(member) == 20000

    def it_gives_back_only_the_hold_it_made(member):
        row = signup(paid_class(price_cents=10000), status=Status.PENDING)
        ours = hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        release_request_hold(row, ours)
        assert Credit.objects.dollar_balance(member) == 10000

    def it_never_gives_back_what_a_paid_signup_was_paid_with(member):
        row = signup(paid_class(price_cents=10000), status=Status.PENDING)
        ours = hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        Registration.objects.update(status=Status.CONFIRMED)
        release_request_hold(row, ours)
        assert Credit.objects.dollar_balance(member) == 10000

    @pytest.mark.postgres_only
    def it_locks_the_signup_before_the_member_as_the_webhook_does(member):
        row = signup(paid_class(price_cents=10000), status=Status.PENDING)
        with CaptureQueriesContext(connection) as queries:
            hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        assert '"classes_registration"' in locks[0]
        assert '"membership_member"' in locks[-1]


def describe_coming_back_to_a_signup():
    def it_does_not_take_the_credit_off_one_confirmed_meanwhile(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)
        client.post(offering.register_path, me(None))

        def other_tab(**_: Any) -> dict[str, Any]:
            row = Registration.objects.get()
            hold_for_registration(row, member, price_cents=10000, shown_cents=10000)
            Registration.objects.update(status=Status.CONFIRMED, amount_paid_cents=10000)
            return _open()

        with patch(RETRIEVE, side_effect=other_tab), patch(EXPIRE):
            client.post(offering.register_path, me(None, discount_code=""))
        row = Registration.objects.get()
        assert (row.status, row.credit_cents, row.amount_paid_cents) == (Status.CONFIRMED, 10000, 10000)
        assert Credit.objects.dollar_balance(member) == 10000
        assert checkout.call_count == 1

    def it_does_not_take_the_credit_off_one_confirmed_just_before_the_hold(member, checkout, client: Client):
        offering = paid_class(price_cents=10000)

        def confirmed_first(registration: Registration, *args: Any, **kwargs: Any) -> Any:
            Registration.objects.update(status=Status.CONFIRMED)
            return hold_for_registration(registration, *args, **kwargs)

        with patch(HOLD, confirmed_first):
            response = client.post(offering.register_path, me(None))
        assert Registration.objects.get().self_serve_token in response.url
        checkout.assert_not_called()

    def it_closes_the_old_page_only_once_the_new_one_is_on_the_signup(checkout, client: Client):
        """Stripe tells us at once that a page closed, and that must not let go of the signup being repriced."""
        offering = paid_class(price_cents=10000)
        DiscountCodeFactory(code="HALF", discount_pct=50)
        client.post(offering.register_path, me(None))
        pk = Registration.objects.get().pk
        checkout.return_value = checkout_session("cs_two")

        def closed(*, session_id: str) -> None:
            metadata = {"kind": "class_registration", "registration_id": str(pk)}
            handle_checkout_session_expired({"data": {"object": {"id": session_id, "metadata": metadata}}})

        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE, side_effect=closed) as expire:
            response = client.post(offering.register_path, me(None, discount_code="HALF"))
        expire.assert_called_once_with(session_id="cs_one")
        assert response.url == checkout_session("cs_two")["url"]
        row = Registration.objects.get()
        assert (row.status, row.stripe_session_id) == (Status.PENDING, "cs_two")

    def it_says_so_without_naming_an_option_on_a_class_with_one_price(checkout, client: Client):
        offering = paid_class(price_cents=10000)

        def slow(**_: Any) -> dict[str, str]:
            Registration.objects.update(stripe_session_id="cs_second_tab")
            return checkout_session("cs_first_tab")

        checkout.side_effect = slow
        with patch(EXPIRE) as expire:
            response = client.post(offering.register_path, me(None))
        expire.assert_called_once_with(session_id="cs_first_tab")
        assert "option" not in str(list(get_messages(response.wsgi_request))[0])
        assert response.url == offering.register_path

    def it_keeps_a_signup_whose_option_changes_when_its_old_page_closes(checkout, client: Client):
        offering, walnut = options_class()
        client.post(offering.register_path, me(None))
        pk = Registration.objects.get().pk
        checkout.return_value = checkout_session("cs_two")

        def closed(*, session_id: str) -> None:
            metadata = {"kind": "class_registration", "registration_id": str(pk)}
            handle_checkout_session_expired({"data": {"object": {"id": session_id, "metadata": metadata}}})

        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE, side_effect=closed):
            client.post(offering.register_path, me(walnut))
        row = Registration.objects.get()
        assert (row.status, row.stripe_session_id, row.option_name) == (Status.PENDING, "cs_two", "Walnut frame")

    def it_never_deletes_one_paid_while_they_come_back_from_stripe(checkout, client: Client):
        offering = paid_class(price_cents=10000)
        client.post(offering.register_path, me(None))
        row = Registration.objects.get()

        def paid(**_: Any) -> None:
            Registration.objects.update(status=Status.CONFIRMED)

        with patch(EXPIRE, side_effect=paid):
            client.get(
                reverse("classes:register_cancelled", kwargs=offering.register_kwargs), {"reg": row.self_serve_token}
            )
        assert Registration.objects.get().status == Status.CONFIRMED


def describe_a_free_order():
    def _order(offering: ClassOffering, **extra: str) -> dict[str, str]:
        return order("me", JORDAN, **extra)

    def it_confirms_every_seat_with_its_share(member, checkout, client: Client):
        seats_on()
        offering = paid_class(price_cents=5000)
        client.post(offering.register_path, _order(offering, use_credit="on", credit_shown_cents="10000"))
        assert {(r.status, r.credit_cents, r.amount_paid_cents) for r in Registration.objects.all()} == {
            (Status.CONFIRMED, 5000, 5000)
        }
        assert Credit.objects.dollar_balance(member) == 10000

    def it_confirms_none_once_it_was_started_again(member, checkout, client: Client):
        seats_on()
        offering = paid_class(price_cents=5000)

        def started_again(rows: list[Registration], *args: Any, **kwargs: Any) -> Any:
            held = hold_for_order(rows, *args, **kwargs)
            Registration.objects.get(pk=rows[0].pk).release_hold(reason="Started again")
            return held

        with patch.object(credit_spend, "hold_for_order", started_again):
            response = client.post(
                offering.register_path, _order(offering, use_credit="on", credit_shown_cents="10000")
            )
        assert {r.status for r in Registration.objects.all()} == {Status.CANCELLED}
        assert Credit.objects.dollar_balance(member) == 20000
        assert response.url == offering.register_path

    def it_holds_nothing_on_an_order_already_let_go(member, checkout, client: Client):
        seats_on()
        offering = paid_class(price_cents=5000)

        def let_go_first(rows: list[Registration], *args: Any, **kwargs: Any) -> Any:
            for row in Registration.objects.filter(pk__in=[r.pk for r in rows]):
                row.release_hold(reason="Started again")
            return hold_for_order(rows, *args, **kwargs)

        with patch.object(credit_spend, "hold_for_order", let_go_first):
            client.post(offering.register_path, _order(offering, use_credit="on", credit_shown_cents="10000"))
        assert Credit.objects.dollar_balance(member) == 20000
        assert not Registration.objects.filter(status=Status.CONFIRMED).exists()


def describe_the_emails_of_a_free_seat():
    def it_sends_them_once_the_confirm_is_saved(checkout, client: Client):
        offering = paid_class(price_cents=10000)
        DiscountCodeFactory(code="FREE", discount_pct=100)
        outside = len(connection.savepoint_ids)
        depths: list[int] = []
        with patch.object(
            views, "send_registration_confirmation", lambda _row: depths.append(len(connection.savepoint_ids))
        ):
            client.post(offering.register_path, me(None, discount_code="FREE"))
        assert depths == [outside]


def describe_a_payment_that_lands_during_a_cancel():
    """The signup was read unpaid, and the payment confirmed it before the cancel took its lock."""

    @pytest.fixture
    def row(checkout) -> Registration:
        return signup(paid_class(price_cents=10000), status=Status.PENDING)

    def _paid_first(row: Registration) -> Any:
        """Patch the read so the page's copy is from before the payment."""

        def read(*_args: Any, **_kwargs: Any) -> Registration:
            stale = Registration.objects.get(pk=row.pk)
            Registration.objects.update(status=Status.CONFIRMED, amount_paid_cents=10000, stripe_payment_id="pi_one")
            return stale

        return read

    def _still_paid(row: Registration) -> bool:
        row.refresh_from_db()
        return (row.status, row.stripe_payment_id, row.cancelled_at) == (Status.CONFIRMED, "pi_one", None)

    def it_keeps_the_seat_and_says_so_to_the_registrant(row, client: Client):
        with patch.object(views, "get_object_or_404", _paid_first(row)):
            response = client.post(reverse("classes:my_registration_cancel", args=[row.self_serve_token]))
        assert _still_paid(row)
        assert "just paid" in str(list(get_messages(response.wsgi_request))[0])

    def it_keeps_the_seat_and_says_so_to_an_admin(row, admin_client: Client):
        with patch.object(views, "get_object_or_404", _paid_first(row)):
            response = admin_client.post(reverse("classes:admin_registration_cancel", args=[row.pk]))
        assert _still_paid(row)
        assert "just paid" in str(list(get_messages(response.wsgi_request))[0])

    def it_keeps_the_seat_when_staff_remove_them(row):
        stale = _paid_first(row)()
        with pytest.raises(RegistrationStateError, match="just paid"):
            stale.remove_by_staff(None)
        assert _still_paid(row)

    def it_leaves_a_claim_that_was_cancelled_meanwhile_cancelled(row):
        stale = Registration.objects.get(pk=row.pk)
        row.cancel()
        stale.return_to_waitlist()
        row.refresh_from_db()
        assert row.status == Status.CANCELLED

    def it_says_a_second_cancel_is_already_done(row):
        stale = Registration.objects.get(pk=row.pk)
        row.cancel()
        with pytest.raises(RegistrationStateError, match="already cancelled"):
            stale.cancel()


def describe_offering_a_freed_place():
    @pytest.mark.parametrize("leave", ["release", "self_cancel"])
    def it_waits_until_the_leaving_signup_is_saved_and_unlocked(leave: str):
        """Locking the next person while holding the leaver's lock could deadlock with a save of the options."""
        offering, _walnut = options_class(capacity=1)
        leaver = signup(offering, status=Status.PENDING)
        waiting = signup(offering, status=Status.WAITLISTED)
        outside = len(connection.savepoint_ids)
        depths: list[int] = []
        promote = ClassOffering.promote_next_from_waitlist

        def watched(self: ClassOffering) -> Any:
            depths.append(len(connection.savepoint_ids))
            return promote(self)

        with patch.object(ClassOffering, "promote_next_from_waitlist", watched):
            if leave == "release":
                leaver.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
            else:
                leaver.cancel_by_registrant(None)
        assert depths == [outside]
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is not None
