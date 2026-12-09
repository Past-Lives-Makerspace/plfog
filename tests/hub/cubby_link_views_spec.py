"""BDD specs for Link Existing Subscription's page (#1533 part 3): hub/cubby_staff_views.py and its templates.

The open cubby panel's "Already Paying on Stripe?" block (only an open cubby, only with the guild's
own account linked), the page (the count, chips, search, the house table and its Actions menu, the
Stripe-did-not-answer card), ``?link=`` opening the modal with the matched member filled in, Link
making the rental, and every refusal reopening the modal. A 404 for anyone who does not run the
guild, and for a guild with no account of its own. Stripe is read only and always mocked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse

from membership.models import Cubby, CubbyRental, Guild, Member
from tests.billing.factories import StripeAccountFactory
from tests.membership.factories import (
    CubbyFactory,
    CubbyRentalFactory,
    GuildFactory,
    MembershipPlanFactory,
    ShelfUnitFactory,
)

pytestmark = pytest.mark.django_db

_LIST = "billing.stripe_utils.list_live_subscriptions"
_RETRIEVE = "billing.stripe_utils.retrieve_subscription"
_PERIOD_END = int(datetime(2027, 1, 3, 18, 0, tzinfo=UTC).timestamp())


def _account(username: str, name: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    member = user.member
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["fog_role", "status", "full_legal_name"])
    member.sync_user_permissions()
    return member


def _staff(client: Client, *, linked: bool = True) -> tuple[Guild, Any]:
    lead = _account("vellum_lead", "Vellum Harrowgate")
    client.login(username="vellum_lead", password="pass")
    guild = GuildFactory(
        name="Kettlewick Pottery Guild", guild_lead=lead, show_cubbies_tab=True, cubby_floor_cents=1500
    )
    row = StripeAccountFactory(guild=guild) if linked else None
    return guild, row


def _cubby(guild: Guild, label: str = "C3", **kwargs: Any) -> Cubby:
    unit = ShelfUnitFactory(guild=guild, name="Glaze Wall")
    return CubbyFactory(unit=unit, label=label, **kwargs)


def _sub(**overrides: Any) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "id": "sub_odessa",
        "status": "active",
        "customer": "cus_odessa",
        "metadata": {},
        "cancel_at_period_end": False,
        "cancel_at": None,
        "default_payment_method": "",
        "latest_invoice": "in_odessa",
        "item_id": "si_odessa",
        "product_id": "prod_odessa",
        "unit_amount": 2200,
        "current_period_end": _PERIOD_END,
        "item_count": 1,
        "quantity": 1,
        "currency": "usd",
        "interval": "month",
        "interval_count": 1,
        "discounted": False,
        "collection_method": "charge_automatically",
        "customer_name": "Odessa Rainwhistle",
        "customer_email": "odessa_r@example.com",
    }
    snapshot.update(overrides)
    return snapshot


def _url(cubby: Cubby, **query: str) -> str:
    url = reverse("hub_cubby_link", args=[cubby.pk])
    if query:
        url += "?" + "&".join(f"{key}={value}" for key, value in query.items())
    return url


def describe_the_panel_block():
    def it_offers_link_on_an_open_cubby_of_a_guild_with_its_own_account(client: Client):
        guild, _row = _staff(client)
        cubby = _cubby(guild)
        content = client.get(reverse("hub_cubby_edit", args=[cubby.pk])).content.decode()
        assert "Already Paying on Stripe?" in content
        assert f'href="{_url(cubby)}" class="pl-btn pl-btn--secondary pl-btn--sm" data-cubby-link-open' in content

    def it_offers_nothing_without_an_account_or_on_a_rented_or_out_of_service_cubby(client: Client):
        guild, _row = _staff(client, linked=False)
        open_cubby = _cubby(guild)
        assert "data-cubby-link-cta" not in client.get(reverse("hub_cubby_edit", args=[open_cubby.pk])).content.decode()
        StripeAccountFactory(guild=guild)
        rented = _cubby(guild, "A1")
        CubbyRentalFactory(cubby=rented)
        out = _cubby(guild, "A2", out_of_service=True)
        for cubby in (rented, out):
            assert "data-cubby-link-cta" not in client.get(reverse("hub_cubby_edit", args=[cubby.pk])).content.decode()
        new_square = reverse("hub_cubby_add", args=[open_cubby.unit_id]) + "?row=4&column=4"
        assert "data-cubby-link-cta" not in client.get(new_square).content.decode()


def describe_the_page():
    def it_is_a_404_to_someone_who_does_not_run_the_guild_and_for_a_guild_without_its_own_account(client: Client):
        guild, _row = _staff(client)
        cubby = _cubby(guild)
        _account("stranger_m", "Mott Stranger")
        outsider = Client()
        outsider.login(username="stranger_m", password="pass")
        with patch(_LIST) as mock_list:
            assert outsider.get(_url(cubby)).status_code == 404
            assert outsider.post(_url(cubby), {"subscription": "sub_odessa", "member": "x"}).status_code == 404
            bare, _none = (
                GuildFactory(name="Unlinked Guild", guild_lead=Member.objects.get(user__username="vellum_lead")),
                None,
            )
            assert client.get(_url(_cubby(bare, "Z1"))).status_code == 404
        mock_list.assert_not_called()

    @patch(_LIST)
    def it_sends_a_cubby_that_is_not_open_back_to_its_page(mock_list, client: Client):
        guild, _row = _staff(client)
        cubby = _cubby(guild)
        CubbyRentalFactory(cubby=cubby)
        response = client.get(_url(cubby), follow=True)
        assert response.redirect_chain[0][0] == reverse("hub_cubby_edit", args=[cubby.pk])
        assert "C3 isn&#x27;t open, so no subscription can be linked to it." in response.content.decode()
        mock_list.assert_not_called()

    def it_lists_the_accounts_live_subscriptions_with_the_matched_member_and_a_link_action(client: Client):
        guild, row = _staff(client)
        cubby = _cubby(guild)
        _account("odessa_r", "Odessa Rainwhistle")
        holder = _account("sable_h", "Sable Hightower")
        CubbyRentalFactory(
            cubby=_cubby(guild, "B2"), member=holder, stripe_account=row, stripe_subscription_id="sub_linked"
        )
        subscriptions = [
            _sub(unit_amount=1200),
            _sub(id="sub_linked", customer_name="Sable Hightower", customer_email="sable@example.com"),
            _sub(id="sub_kelp", customer_name="Kelp Studio", customer_email="kelp@example.com"),
            _sub(id="sub_two", customer_name="Abel Twoitem", customer_email="abel@example.com", item_count=2),
        ]
        with patch(_LIST, return_value=subscriptions) as mock_list:
            content = client.get(_url(cubby)).content.decode()
        mock_list.assert_called_once_with(account=row.account())
        assert "Link a Subscription to C3" in content
        assert "4 live subscriptions, 3 not linked yet" in content
        assert "Not Linked (3)" in content and "Linked (1)" in content and "All (4)" in content
        assert 'class="pl-members-table pl-cubby-subs-table"' in content
        assert 'data-cubby-link-row="sub_odessa" data-cubby-link-state="matched"' in content
        assert "Under the $15 minimum, kept as is" in content
        assert 'data-cubby-link-row="sub_kelp" data-cubby-link-state="no_member"' in content
        assert 'data-cubby-link-row="sub_two" data-cubby-link-state="blocked"' in content
        assert 'data-cubby-link-row="sub_linked"' not in content  # Not Linked is the default chip
        assert content.count("data-cubby-link-pick=") == 2  # only the linkable rows get Link
        assert 'href="?link=sub_odessa"' in content and "Link to C3" in content
        assert 'id="cubby-link-members"' not in content  # no modal until a row is picked

    def it_shows_the_linked_chip_and_searches_by_name_or_email(client: Client):
        guild, row = _staff(client)
        cubby = _cubby(guild)
        holder = _account("sable_h", "Sable Hightower")
        CubbyRentalFactory(
            cubby=_cubby(guild, "B2"), member=holder, stripe_account=row, stripe_subscription_id="sub_linked"
        )
        subscriptions = [
            _sub(),
            _sub(id="sub_linked", customer_name="Sable Hightower", customer_email="sable@example.com"),
        ]
        with patch(_LIST, return_value=subscriptions):
            linked = client.get(_url(cubby, show="linked")).content.decode()
            searched = client.get(_url(cubby, show="all", q="sable")).content.decode()
            nothing = client.get(_url(cubby, q="nobody")).content.decode()
        assert 'data-cubby-link-row="sub_linked" data-cubby-link-state="linked"' in linked
        assert "to B2, Sable Hightower" in linked and 'data-cubby-link-row="sub_odessa"' not in linked
        assert 'data-cubby-link-row="sub_linked"' in searched and 'data-cubby-link-row="sub_odessa"' not in searched
        assert 'value="sable"' in searched
        assert 'No subscription matches "nobody".' in nothing

    @pytest.mark.parametrize(
        ("subscriptions", "show", "empty"),
        [
            ([], "unlinked", "has no live subscriptions."),
            ([_sub(id="sub_linked")], "unlinked", "Every live subscription is linked."),
            ([_sub()], "linked", "No subscription is linked yet."),
        ],
    )
    def it_says_why_the_list_is_empty(client: Client, subscriptions, show, empty):
        guild, row = _staff(client)
        cubby = _cubby(guild)
        CubbyRentalFactory(cubby=_cubby(guild, "B2"), stripe_account=row, stripe_subscription_id="sub_linked")
        with patch(_LIST, return_value=subscriptions):
            content = client.get(_url(cubby, show=show)).content.decode()
        assert "data-cubby-link-empty" in content and empty in content

    @patch(_LIST, side_effect=stripe.APIConnectionError("down"))
    def it_says_stripe_did_not_answer_and_offers_try_again(_mock_list, client: Client):
        guild, _row = _staff(client)
        cubby = _cubby(guild)
        content = client.get(_url(cubby)).content.decode()
        assert "data-cubby-link-error" in content and "Stripe didn't answer." in content
        assert f'href="{_url(cubby)}" class="pl-btn pl-btn--secondary pl-btn--sm">Try Again' in content
        response = client.post(_url(cubby), {"subscription": "sub_odessa", "member": "Odessa Rainwhistle"})
        assert response.status_code == 200 and "data-cubby-link-error" in response.content.decode()
        assert not CubbyRental.objects.exists()


def describe_the_link_modal():
    @patch(_LIST)
    def it_opens_on_the_picked_row_with_the_matched_member_filled_in(mock_list, client: Client):
        guild, _row = _staff(client)
        cubby = _cubby(guild)
        _account("odessa_r", "Odessa Rainwhistle")
        mock_list.return_value = [_sub()]
        content = client.get(_url(cubby, link="sub_odessa")).content.decode()
        assert "Link This Subscription to C3?" in content
        assert 'name="subscription" value="sub_odessa"' in content
        assert 'value="Odessa Rainwhistle"' in content and "Matched by email." in content
        assert "C3 becomes theirs today at $22 a month." in content
        assert "$dispatch(&#x27;open-modal&#x27;, &#x27;cubby-link&#x27;)" in content or "open-modal" in content

    @patch(_LIST)
    def it_opens_with_an_empty_member_box_when_nobody_matched(mock_list, client: Client):
        guild, _row = _staff(client)
        mock_list.return_value = [_sub(customer_email="kelp@example.com")]
        content = client.get(_url(_cubby(guild), link="sub_odessa")).content.decode()
        assert "No single member has this email. Type to find who rents it." in content
        assert 'name="member" value=' not in content

    @patch(_LIST)
    def it_opens_nothing_for_a_row_that_cannot_be_linked(mock_list, client: Client):
        guild, _row = _staff(client)
        mock_list.return_value = [_sub(item_count=2)]
        content = client.get(_url(_cubby(guild), link="sub_odessa")).content.decode()
        assert 'id="cubby-link-members"' not in content


def describe_link():
    @patch(_RETRIEVE)
    @patch(_LIST)
    def it_links_the_subscription_and_lands_on_the_now_rented_cubby(mock_list, mock_retrieve, client: Client):
        guild, row = _staff(client)
        cubby = _cubby(guild)
        renter = _account("odessa_r", "Odessa Rainwhistle")
        mock_list.return_value = [_sub()]
        mock_retrieve.return_value = _sub()
        response = client.post(_url(cubby), {"subscription": "sub_odessa", "member": "Odessa Rainwhistle"}, follow=True)
        assert response.redirect_chain[0][0] == reverse("hub_cubby_edit", args=[cubby.pk])
        rental = CubbyRental.objects.get()
        assert (rental.cubby, rental.member, rental.stripe_account, rental.stripe_subscription_id) == (
            cubby,
            renter,
            row,
            "sub_odessa",
        )
        content = response.content.decode()
        assert "C3 is linked to Odessa Rainwhistle&#x27;s subscription. Nothing changed on Stripe." in content
        assert "data-cubby-link-cta" not in content
        assert mail.outbox == []

    @patch(_LIST)
    def it_reopens_the_modal_when_no_member_was_picked(mock_list, client: Client):
        guild, _row = _staff(client)
        mock_list.return_value = [_sub()]
        content = client.post(
            _url(_cubby(guild)), {"subscription": "sub_odessa", "member": "Nobody Atall"}
        ).content.decode()
        assert "Pick a member from the list." in content and "Link This Subscription to C3?" in content
        assert not CubbyRental.objects.exists()

    @patch(_RETRIEVE)
    @patch(_LIST)
    def it_reopens_the_modal_with_the_refusal_when_linking_is_refused(mock_list, mock_retrieve, client: Client):
        guild, _row = _staff(client)
        _account("odessa_r", "Odessa Rainwhistle")
        mock_list.return_value = [_sub()]
        mock_retrieve.return_value = _sub(status="canceled")  # cancelled on Stripe since the page was drawn
        content = client.post(
            _url(_cubby(guild)), {"subscription": "sub_odessa", "member": "Odessa Rainwhistle"}
        ).content.decode()
        assert "It isn&#x27;t billing any more." in content and "Link This Subscription to C3?" in content
        assert not CubbyRental.objects.exists()

    @patch(_RETRIEVE, side_effect=stripe.APIConnectionError("down"))
    @patch(_LIST)
    def it_says_nothing_was_linked_when_stripe_does_not_answer(mock_list, _mock_retrieve, client: Client):
        guild, _row = _staff(client)
        _account("odessa_r", "Odessa Rainwhistle")
        mock_list.return_value = [_sub()]
        content = client.post(
            _url(_cubby(guild)), {"subscription": "sub_odessa", "member": "Odessa Rainwhistle"}
        ).content.decode()
        assert "Stripe didn&#x27;t answer, so nothing was linked." in content
        assert not CubbyRental.objects.exists()

    @patch(_LIST)
    def it_says_so_when_the_subscription_cannot_be_linked_any_more(mock_list, client: Client):
        guild, _row = _staff(client)
        _account("odessa_r", "Odessa Rainwhistle")
        mock_list.return_value = [_sub(item_count=2)]
        content = client.post(
            _url(_cubby(guild)), {"subscription": "sub_odessa", "member": "Odessa Rainwhistle"}
        ).content.decode()
        assert "That subscription can&#x27;t be linked any more. Pick another." in content
        assert 'id="cubby-link-members"' not in content
        assert not CubbyRental.objects.exists()

    def it_refuses_anything_but_get_and_post(client: Client):
        guild, _row = _staff(client)
        assert client.put(_url(_cubby(guild))).status_code == 405
