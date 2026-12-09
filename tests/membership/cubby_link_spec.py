"""BDD specs for Link Existing Subscription (#1533 part 3): membership/cubby_rentals.py's link half and its read model.

:func:`link_problem` (what a guild account subscription must be to become one rental),
:func:`members_by_email` (the default member), :func:`link_subscription` (one rental mirroring the
subscription, read fresh, no Stripe write, no email, under the guild and cubby locks), the database's
one rental to one subscription, and :class:`membership.cubbies.LinkRow` (the list's rows and chips).
Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, transaction
from django.utils import timezone

from membership import cubbies, cubby_rentals
from membership.cubby_rentals import CubbyRentalError, CubbyTakenError, CubbyUnavailableError
from membership.models import Cubby, CubbyRental, Guild, Member
from tests.billing.factories import StripeAccountFactory
from tests.membership.factories import (
    CubbyFactory,
    CubbyRentalFactory,
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    ShelfUnitFactory,
)

pytestmark = pytest.mark.django_db

Status = CubbyRental.Status
Source = CubbyRental.Source
_PERIOD_END = int(datetime(2027, 1, 3, 18, 0, tzinfo=UTC).timestamp())


def _person(username: str, name: str, email: str | None = None) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=email or f"{username}@example.com", password="x")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _guild() -> Guild:
    return GuildFactory(name="Brindlemoor Clay Guild", show_cubbies_tab=True, cubby_floor_cents=1500)


def _cubby(guild: Guild, label: str = "C3", **kwargs: Any) -> Cubby:
    unit = ShelfUnitFactory(guild=guild, name="Glaze Wall")
    return CubbyFactory(unit=unit, label=label, **kwargs)


def _sub(**overrides: Any) -> dict[str, Any]:
    """The dict ``stripe_utils.list_live_subscriptions`` gives for one guild account subscription, never plfog's."""
    snapshot: dict[str, Any] = {
        "id": "sub_wrenfield",
        "status": "active",
        "customer": "cus_wrenfield",
        "metadata": {},
        "cancel_at_period_end": False,
        "cancel_at": None,
        "default_payment_method": "pm_wrenfield",
        "latest_invoice": "in_wrenfield",
        "item_id": "si_wrenfield",
        "product_id": "prod_wrenfield",
        "unit_amount": 1200,
        "current_period_end": _PERIOD_END,
        "item_count": 1,
        "quantity": 1,
        "currency": "usd",
        "interval": "month",
        "interval_count": 1,
        "discounted": False,
        "collection_method": "charge_automatically",
        "customer_name": "Tamsin Wrenfield",
        "customer_email": "tamsin.wrenfield@example.com",
    }
    snapshot.update(overrides)
    return snapshot


def describe_link_problem():
    @pytest.mark.parametrize(
        ("overrides", "problem"),
        [
            ({}, ""),
            ({"status": "trialing"}, ""),
            ({"status": "past_due"}, ""),
            ({"status": "paused"}, ""),
            ({"unit_amount": 100}, ""),
            ({"unit_amount": 50000}, ""),
            ({"status": "unpaid"}, "Stripe stopped retrying its card"),
            ({"status": "canceled"}, "It isn't billing any more."),
            ({"status": "incomplete"}, "It isn't billing any more."),
            ({"item_count": 2}, "more than one thing"),
            ({"quantity": 2}, "more than one thing"),
            ({"currency": "cad"}, "It charges in CAD, not US dollars."),
            ({"currency": None}, "It charges in ANOTHER CURRENCY"),
            ({"interval": "year"}, "It doesn't charge once a month."),
            ({"interval_count": 3}, "It doesn't charge once a month."),
            ({"unit_amount": 99}, "It charges $0.99 a month. A cubby is $1 to $500."),
            ({"unit_amount": 50001}, "It charges $500.01 a month."),
            ({"unit_amount": None}, "It charges $0 a month."),
            ({"metadata": {"kind": "cubby_rental", "rental_pk": "9"}}, "The portal made it"),
            ({"metadata": None}, ""),
            ({"collection_method": "send_invoice"}, "It's paid by emailed invoice"),
            ({"collection_method": "charge_automatically"}, ""),
            ({"discounted": True}, "It has a discount"),
        ],
    )
    def it_links_only_one_monthly_cubby_in_dollars_between_one_and_five_hundred(overrides, problem):
        found = cubby_rentals.link_problem(_sub(**overrides))
        assert problem in found if problem else found == ""


def describe_members_by_email():
    def it_matches_a_login_email_a_verified_extra_address_and_a_pre_signup_one_ignoring_case():
        login = _person("tamsin_w", "Tamsin Wrenfield", "Tamsin.Wrenfield@example.com")
        extra = _person("orrin_k", "Orrin Kettleby")
        EmailAddress.objects.create(user=extra.user, email="orrin.studio@example.com", verified=True)
        EmailAddress.objects.create(user=extra.user, email="orrin.unverified@example.com", verified=False)
        pre = MemberFactory(full_legal_name="Pell Ashgrove", user=None, _pre_signup_email="pell@example.com")
        found = cubby_rentals.members_by_email(
            [
                "tamsin.wrenfield@EXAMPLE.com",
                " ORRIN.STUDIO@example.com",
                "pell@example.com",
                "orrin.unverified@example.com",
                "",
            ]
        )
        assert found == {
            "tamsin.wrenfield@example.com": login,
            "orrin.studio@example.com": extra,
            "pell@example.com": pre,
        }

    def it_leaves_out_an_address_two_members_share_and_one_nobody_has():
        # A verified address is one account's only (allauth), so a clash is a login and a pre-signup address.
        first = _person("bram_one", "Bram Oakhollow", "shared.studio@example.com")
        second = MemberFactory(
            full_legal_name="Bram Underhay", user=None, _pre_signup_email="SHARED.studio@example.com"
        )
        assert first.pk != second.pk
        assert cubby_rentals.members_by_email(["shared.studio@example.com", "nobody.here@example.com"]) == {}

    def it_asks_nothing_for_no_addresses():
        assert cubby_rentals.members_by_email(["", "  "]) == {}

    def it_lets_a_lapsed_account_with_the_same_address_leave_the_active_member_matched():
        active = _person("tamsin_w", "Tamsin Wrenfield", "tamsin.wrenfield@example.com")
        lapsed = _person("tamsin_old", "Tamsin Wrenfield")
        lapsed.status = Member.Status.FORMER
        lapsed.save(update_fields=["status"])
        EmailAddress.objects.create(user=lapsed.user, email="tamsin.old@example.com", verified=True)
        EmailAddress.objects.filter(user=active.user).delete()
        EmailAddress.objects.create(user=active.user, email="tamsin.wrenfield@example.com", verified=True)
        lapsed.user.email = "tamsin.wrenfield@example.com"
        lapsed.user.save(update_fields=["email"])
        assert cubby_rentals.members_by_email(["tamsin.wrenfield@example.com"]) == {
            "tamsin.wrenfield@example.com": active
        }

    def it_leaves_out_a_member_who_is_not_active():
        lapsed = _person("lapsed_q", "Quill Marrowby", "quill@example.com")
        lapsed.status = Member.Status.FORMER
        lapsed.save(update_fields=["status"])
        assert cubby_rentals.members_by_email(["quill@example.com"]) == {}


def _linked(**sub_overrides: Any) -> tuple[CubbyRental, Any, Any]:
    """Link ``_sub(**sub_overrides)`` to C3 for Tamsin with Stripe read only; returns the rental, the account row and the mock."""
    guild = _guild()
    row = StripeAccountFactory(guild=guild, secret_key="sk_live_brindle")
    member = _person("tamsin_w", "Tamsin Wrenfield")
    with patch("billing.stripe_utils.retrieve_subscription", return_value=_sub(**sub_overrides)) as mock_sub:
        rental = cubby_rentals.link_subscription(_cubby(guild), member, "sub_wrenfield", account_row=row)
    return rental, row, mock_sub


def describe_link_subscription():
    def it_makes_one_active_rental_mirroring_the_subscription_under_the_floor_on_the_guilds_account():
        rental, row, mock_sub = _linked(cancel_at_period_end=True)
        mock_sub.assert_called_once_with(subscription_id="sub_wrenfield", account=row.account())
        rental.refresh_from_db()
        assert (rental.status, rental.source, rental.amount_cents, rental.stripe_account) == (
            Status.ACTIVE,
            Source.STRIPE,
            1200,  # under the guild's $15 minimum, kept as Stripe charges it
            row,
        )
        assert (
            rental.stripe_subscription_id,
            rental.stripe_customer_id,
            rental.stripe_subscription_item_id,
            rental.stripe_product_id,
        ) == ("sub_wrenfield", "cus_wrenfield", "si_wrenfield", "prod_wrenfield")
        assert rental.current_period_end == datetime.fromtimestamp(_PERIOD_END, tz=UTC)
        assert (rental.start_date, rental.cancel_at_period_end, rental.stripe_checkout_session_id) == (
            timezone.localdate(),
            True,
            None,
        )
        assert Cubby.objects.with_renter().get(pk=rental.cubby_id).state == Cubby.State.RENTED

    def it_writes_nothing_to_stripe_and_emails_nobody():
        with (
            patch("billing.stripe_utils.stripe.StripeClient") as mock_client_cls,
            patch("billing.stripe_utils.retrieve_subscription", return_value=_sub()),
        ):
            guild = _guild()
            row = StripeAccountFactory(guild=guild)
            cubby_rentals.link_subscription(
                _cubby(guild), _person("tamsin_w", "Tamsin Wrenfield"), "sub_wrenfield", account_row=row
            )
        assert mock_client_cls.mock_calls == []
        assert mail.outbox == []

    def it_mirrors_a_past_due_subscription_as_past_due():
        rental, _row, _mock = _linked(status="past_due")
        assert rental.status == Status.PAST_DUE

    def it_refuses_a_subscription_link_problem_names_and_makes_nothing():
        with pytest.raises(CubbyRentalError, match="more than one thing"):
            _linked(item_count=2)
        assert not CubbyRental.objects.exists()

    @patch("billing.stripe_utils.retrieve_subscription", return_value=_sub())
    def it_refuses_once_the_account_was_removed(_mock_sub):
        guild = _guild()
        row = StripeAccountFactory(guild=guild)
        StripeAccountFactory._meta.model.all_objects.filter(pk=row.pk).update(removed_at=timezone.now())
        with pytest.raises(CubbyUnavailableError, match="Stripe account was just removed"):
            cubby_rentals.link_subscription(
                _cubby(guild), _person("tamsin_w", "Tamsin Wrenfield"), "sub_wrenfield", account_row=row
            )
        assert not CubbyRental.objects.exists()

    def it_refuses_an_account_that_is_not_the_cubbys_guilds():
        guild = _guild()
        other = StripeAccountFactory()
        with pytest.raises(ValueError, match="is not Brindlemoor Clay Guild's"):
            cubby_rentals.link_subscription(
                _cubby(guild), _person("tamsin_w", "Tamsin Wrenfield"), "sub_wrenfield", account_row=other
            )

    @patch("billing.stripe_utils.retrieve_subscription", return_value=_sub())
    def it_refuses_a_rented_a_held_an_out_of_service_and_an_archived_cubby(_mock_sub):
        guild = _guild()
        row = StripeAccountFactory(guild=guild)
        member = _person("tamsin_w", "Tamsin Wrenfield")
        renter = _person("hobb_r", "Hobb Rushwick")
        rented = _cubby(guild, "A1")
        CubbyRentalFactory(cubby=rented, member=renter)
        with pytest.raises(CubbyTakenError, match="A1 is already rented by Hobb Rushwick"):
            cubby_rentals.link_subscription(rented, member, "sub_wrenfield", account_row=row)
        held = _cubby(guild, "A2")
        CubbyRentalFactory(cubby=held, status=Status.PENDING_PAYMENT, stripe_subscription_id=None)
        with pytest.raises(CubbyTakenError, match="A2 is being paid for"):
            cubby_rentals.link_subscription(held, member, "sub_wrenfield", account_row=row)
        with pytest.raises(CubbyUnavailableError, match="out of service"):
            cubby_rentals.link_subscription(
                _cubby(guild, "A3", out_of_service=True), member, "sub_wrenfield", account_row=row
            )
        archived = _cubby(guild, "A4", archived_at=timezone.now())
        with pytest.raises(CubbyUnavailableError, match="archived"):
            cubby_rentals.link_subscription(archived, member, "sub_wrenfield", account_row=row)

    @patch("billing.stripe_utils.retrieve_subscription", return_value=_sub())
    def it_refuses_a_subscription_another_rental_holds_even_an_ended_one(_mock_sub):
        guild = _guild()
        row = StripeAccountFactory(guild=guild)
        CubbyRentalFactory(
            cubby=_cubby(guild, "B2"), stripe_account=row, stripe_subscription_id="sub_wrenfield", status=Status.ENDED
        )
        with pytest.raises(CubbyRentalError, match="already linked to B2"):
            cubby_rentals.link_subscription(
                _cubby(guild), _person("tamsin_w", "Tamsin Wrenfield"), "sub_wrenfield", account_row=row
            )

    @patch("billing.stripe_utils.retrieve_subscription", return_value=_sub())
    def it_answers_a_race_the_unique_subscription_id_settles(_mock_sub):
        guild = _guild()
        row = StripeAccountFactory(guild=guild)
        cubby = _cubby(guild)
        with (
            patch.object(CubbyRental, "save", side_effect=IntegrityError("duplicate key")),
            pytest.raises(CubbyRentalError, match="just linked to another cubby"),
        ):
            cubby_rentals.link_subscription(
                cubby, _person("tamsin_w", "Tamsin Wrenfield"), "sub_wrenfield", account_row=row
            )
        assert not CubbyRental.objects.exists()

    @patch("billing.stripe_utils.move_subscription_card_to_customer")
    @patch("billing.stripe_utils.retrieve_subscription")
    def it_is_found_by_later_webhooks_with_no_plfog_metadata(mock_sub, mock_move):
        rental, row, _mock = _linked()
        mock_sub.return_value = _sub(unit_amount=1300)
        assert cubby_rentals.settle_subscription("sub_wrenfield", account=row.account()) == "settled"
        rental.refresh_from_db()
        assert rental.amount_cents == 1300
        mock_move.assert_not_called()
        assert mail.outbox == []


def describe_one_rental_to_one_subscription():
    def it_holds_a_subscription_to_one_rental_in_the_database():
        guild = _guild()
        CubbyRentalFactory(cubby=_cubby(guild, "A1"), stripe_subscription_id="sub_once")
        with pytest.raises(IntegrityError), transaction.atomic():
            CubbyRentalFactory(cubby=_cubby(guild, "A2"), stripe_subscription_id="sub_once")

    @pytest.mark.parametrize("status", [Status.ACTIVE, Status.PAST_DUE])
    @pytest.mark.parametrize("missing", [None, ""])
    def it_refuses_a_billing_stripe_rental_with_no_subscription(status, missing):
        with pytest.raises(IntegrityError, match="ck_cubbyrental_billing_has_subscription"), transaction.atomic():
            CubbyRentalFactory(cubby=_cubby(_guild()), status=status, stripe_subscription_id=missing)

    def it_lets_a_hold_an_ended_rental_and_an_assigned_one_go_without():
        guild = _guild()
        CubbyRentalFactory(cubby=_cubby(guild, "A1"), status=Status.PENDING_PAYMENT, stripe_subscription_id=None)
        CubbyRentalFactory(cubby=_cubby(guild, "A2"), status=Status.ENDED, stripe_subscription_id=None)
        CubbyRentalFactory(cubby=_cubby(guild, "A3"), source=Source.COMPED, amount_cents=0, stripe_subscription_id=None)
        assert CubbyRental.objects.count() == 3


def describe_link_rows():
    def it_marks_each_subscription_and_sorts_by_customer_name():
        guild = _guild()
        cubby = _cubby(guild)
        tamsin = _person("tamsin_w", "Tamsin Wrenfield", "tamsin.wrenfield@example.com")
        row_account = StripeAccountFactory(guild=guild)
        holder = _person("sable_h", "Sable Hightower")
        CubbyRentalFactory(
            cubby=_cubby(guild, "B2"), member=holder, stripe_account=row_account, stripe_subscription_id="sub_linked"
        )
        subscriptions = [
            _sub(),
            _sub(id="sub_linked", customer_name="Sable Hightower", customer_email="sable@example.com"),
            _sub(
                id="sub_two",
                customer_name="Abel Twoitem",
                customer_email="abel@example.com",
                item_count=2,
                unit_amount=4000,
            ),
            _sub(
                id="sub_nobody",
                customer_name="",
                customer_email="kelp.studio@example.com",
                unit_amount=2000,
                status="past_due",
            ),
        ]
        rows = cubbies.LinkRow.build_all(subscriptions, cubby=cubby)
        assert [row.subscription_id for row in rows] == ["sub_two", "sub_nobody", "sub_linked", "sub_wrenfield"]
        two, nobody, linked, matched = rows
        assert (matched.state, matched.member, matched.member_note, matched.state_label, matched.state_tone) == (
            "matched",
            tamsin,
            "by email",
            "Matched",
            "ok",
        )
        assert (matched.amount, matched.amount_note, matched.next_main, matched.next_note) == (
            "$12 a month",
            "Under the $15 minimum, kept as is",
            "Jan 3",
            "",
        )
        assert matched.is_linkable and nobody.is_linkable
        assert (nobody.state, nobody.name, nobody.member, nobody.state_tone) == (
            "no_member",
            "kelp.studio@example.com",
            None,
            "warn",
        )
        assert (nobody.amount_note, nobody.next_note) == ("", "Last charge declined, retrying")
        assert (linked.state, linked.member_note, linked.state_label, linked.state_tone, linked.is_linkable) == (
            "linked",
            "to B2, Sable Hightower",
            "Linked",
            "neutral",
            False,
        )
        assert (two.state, two.state_label, two.state_tone, two.amount, two.amount_note, two.is_linkable) == (
            "blocked",
            "Can't link",
            "danger",
            "$40 a month",
            "More than one item",
            False,
        )
        assert two.member_note.startswith("It pays for more than one thing")

    @pytest.mark.parametrize(
        ("overrides", "amount", "amount_note", "next_note"),
        [
            ({"quantity": 3}, "$12 a month", "Quantity 3", ""),
            ({"interval": "year", "unit_amount": 12000}, "$120 a year", "", ""),
            ({"interval": None}, "$12 a month", "", ""),  # not monthly: blocked, so no minimum note
            ({"status": "unpaid"}, "$12 a month", "", "Card declined, no more retries"),
            ({"status": "paused", "unit_amount": 2000}, "$20 a month", "", "Paused"),
            ({"status": "trialing", "unit_amount": 2000}, "$20 a month", "", "Trial"),
            ({"cancel_at_period_end": True, "unit_amount": 2000}, "$20 a month", "", "Cancelling: ends then"),
            ({"cancel_at": _PERIOD_END, "unit_amount": 2000}, "$20 a month", "", "Cancelling: ends then"),
        ],
    )
    def it_words_the_amount_and_next_charge(overrides, amount, amount_note, next_note):
        [row] = cubbies.LinkRow.build_all([_sub(**overrides)], cubby=_cubby(_guild()))
        assert (row.amount, row.amount_note, row.next_note) == (amount, amount_note, next_note)

    def it_names_a_customer_with_neither_name_nor_email():
        [row] = cubbies.LinkRow.build_all([_sub(customer_name="", customer_email="")], cubby=_cubby(_guild()))
        assert (row.name, row.state, row.member) == ("No name on Stripe", "no_member", None)

    def it_filters_by_chip_and_by_a_name_or_email_search():
        guild = _guild()
        cubby = _cubby(guild)
        account_row = StripeAccountFactory(guild=guild)
        CubbyRentalFactory(cubby=_cubby(guild, "B2"), stripe_account=account_row, stripe_subscription_id="sub_linked")
        rows = cubbies.LinkRow.build_all(
            [_sub(), _sub(id="sub_linked", customer_name="Sable Hightower", customer_email="sable@example.com")],
            cubby=cubby,
        )
        ids = lambda shown: [row.subscription_id for row in shown]  # noqa: E731
        assert ids(cubbies.link_rows_shown(rows, "unlinked", "")) == ["sub_wrenfield"]
        assert ids(cubbies.link_rows_shown(rows, "nonsense", "")) == ["sub_wrenfield"]
        assert ids(cubbies.link_rows_shown(rows, "linked", "")) == ["sub_linked"]
        assert ids(cubbies.link_rows_shown(rows, "all", "")) == ["sub_linked", "sub_wrenfield"]
        assert ids(cubbies.link_rows_shown(rows, "all", "  SABLE@ ")) == ["sub_linked"]
        assert ids(cubbies.link_rows_shown(rows, "all", "tamsin  wrenfield")) == ["sub_wrenfield"]
        assert ids(cubbies.link_rows_shown(rows, "all", "nobody")) == []


def describe_end_rental_on_a_linked_rental():
    def it_says_the_subscription_on_the_guilds_account_is_cancelled():
        rental, _row, _mock = _linked()
        message = cubbies.RentalRow.build(
            CubbyRental.objects.select_related("cubby__unit__guild", "member").get(pk=rental.pk)
        ).end_message
        assert (
            "Tamsin's subscription on the Brindlemoor Clay Guild's Stripe account is cancelled. Nothing is refunded."
            in message
        )
