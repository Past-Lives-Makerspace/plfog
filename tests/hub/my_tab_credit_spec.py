"""BDD specs for My Tab's credit section and Redeem a Code (#1490 part 3).

My Tab is the one page: the member's credit on top (dollars, machine hours, Redeem a Code,
recent activity), then the tab while tab billing is on. It is in the sidebar and the user menu
for every signed in member, and Home shows a credit card only while a balance is above zero.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import BillingSettings, Credit, GiftCertificate
from membership.models import Member
from membership.signals import ensure_user_has_member
from tests.features import hide, turn_on
from tests.membership.factories import EquipmentFactory, GuildFactory

pytestmark = pytest.mark.django_db

_REDEEM = "/tab/redeem/"


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    cache.clear()


def _member_client(client: Client, username: str = "credit_member") -> Member:
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    client.login(username=username, password="pass")
    member: Member = user.member
    return member


def _issued(code: str = "PL-7KQ4-M2XD", amount_cents: int = 5000) -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=amount_cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        message="For the mugs you keep promising me.",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=timezone.now(),
    )
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=amount_cents, certificate=certificate, kind=Credit.Kind.BOUGHT
    )
    return certificate


def _dollars(member: Member, cents: int) -> None:
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=cents, member=member, certificate=_issued(), kind=Credit.Kind.REDEEMED
    )


def _hours(member: Member, minutes: int, **equipment: Any) -> None:
    Credit.objects.create(
        unit=Credit.Unit.HOURS,
        amount=minutes,
        member=member,
        equipment=EquipmentFactory(**equipment),
        kind=Credit.Kind.GRANTED,
    )


def describe_the_credit_section():
    def it_shows_the_dollar_balance_large(client: Client):
        member = _member_client(client)
        _dollars(member, 4000)

        body = client.get("/tab/").content.decode()

        assert '<div class="pl-credit-amount">$40<span class="pl-credit-amount__cents">.00</span></div>' in body

    def it_shows_zero_and_redeem_a_code_with_no_credit_yet(client: Client):
        _member_client(client)

        body = client.get("/tab/").content.decode()

        assert "$0<span" in body
        assert "Redeem a Code" in body
        assert "No machine hours yet." in body
        assert "Recent Credit" not in body

    def it_lists_machine_hours_per_item_with_a_book_link(client: Client):
        member = _member_client(client)
        guild = GuildFactory(name="Wood Shop Guild")
        _hours(member, 120, name="ShopBot CNC", slug="shopbot-cnc", guild=guild)

        body = client.get("/tab/").content.decode()

        assert '<span class="pl-credit-hours__value">2 hrs</span>' in body
        assert "ShopBot CNC · Wood Shop Guild" in body
        assert 'href="/reservations/shopbot-cnc/"' in body
        assert "Hours work on that machine only" in body

    def it_tells_the_history_in_plain_words(client: Client):
        member = _member_client(client)
        client.post(_REDEEM, {"code": _issued().code, "shown": "PL-7KQ4-M2XD"})

        body = client.get("/tab/").content.decode()

        assert "Recent Credit" in body
        assert "Jordan sent you a gift certificate: <em>&ldquo;For the mugs you keep promising me.&rdquo;</em>" in body
        assert "code PL-7KQ4-M2XD" in body
        assert "+$50.00" in body
        assert Credit.objects.dollar_balance(member) == 5000

    def it_offers_buy_a_gift_certificate_only_while_selling(client: Client):
        _member_client(client)
        assert b'href="/tab/gift-certificate/"' not in client.get("/tab/").content
        settings_obj = BillingSettings.load()
        settings_obj.gift_certificates_enabled = True
        settings_obj.save(update_fields=["gift_certificates_enabled"])
        assert b'href="/tab/gift-certificate/"' in client.get("/tab/").content

    def it_puts_the_bill_below_the_credit_while_tab_billing_is_on(client: Client):
        _member_client(client)
        turn_on("my_tab")

        body = client.get("/tab/").content.decode()

        assert body.index("data-credit-balance") < body.index("tab-summary")
        assert "Tab History →" in body
        assert "You have no tab" not in body

    def it_shows_nothing_but_a_note_for_an_account_with_no_member(client: Client):
        post_save.disconnect(ensure_user_has_member, sender=User)
        try:
            User.objects.create_user(username="credit_orphan", password="pass")
            client.login(username="credit_orphan", password="pass")
            response = client.get("/tab/")
        finally:
            post_save.connect(ensure_user_has_member, sender=User)
        assert response.status_code == 200
        assert response.context["credit"] is None
        assert b"data-credit-balance" not in response.content


def describe_redeem_a_code():
    def it_shows_what_the_code_holds_before_adding_it(client: Client):
        member = _member_client(client)
        _issued()

        response = client.post(_REDEEM, {"code": "pl 7kq4 m2xd"})

        body = response.content.decode()
        assert response.status_code == 200
        assert "<strong>$50.00 from Jordan.</strong>" in body
        assert "Add $50.00 to Your Credit" in body
        assert 'name="shown" value="PL-7KQ4-M2XD"' in body
        assert Credit.objects.dollar_balance(member) == 0

    def it_adds_the_code_on_the_second_press_and_reloads_my_tab(client: Client):
        member = _member_client(client)
        _issued()

        response = client.post(_REDEEM, {"code": "PL-7KQ4-M2XD", "shown": "PL-7KQ4-M2XD"})

        assert response.status_code == 204
        assert response["HX-Redirect"] == reverse("hub_tab_detail")
        assert [str(m) for m in get_messages(response.wsgi_request)] == ["$50.00 added to your credit."]
        assert Credit.objects.dollar_balance(member) == 5000

    def it_refuses_a_second_redeem_with_a_clear_message(client: Client):
        _issued()
        first = Client()
        _member_client(first, "first_redeemer")
        first.post(_REDEEM, {"code": "PL-7KQ4-M2XD", "shown": "PL-7KQ4-M2XD"})
        second = _member_client(client, "second_redeemer")

        response = client.post(_REDEEM, {"code": "PL-7KQ4-M2XD", "shown": "PL-7KQ4-M2XD"})

        assert response.status_code == 200
        assert "This gift certificate has already been redeemed" in response.content.decode()
        assert Credit.objects.dollar_balance(second) == 0

    def it_says_a_wrong_code_matches_nothing(client: Client):
        _member_client(client)
        _issued()

        body = client.post(_REDEEM, {"code": "PL-7KQ4-M2XA"}).content.decode()

        assert "That code does not match a gift certificate." in body
        assert "Check Code" in body

    def it_stops_checking_after_too_many_wrong_codes(client: Client):
        _member_client(client)
        _issued()
        for _ in range(10):
            client.post(_REDEEM, {"code": "PL-AAAA-AAAA"})

        body = client.post(_REDEEM, {"code": "PL-7KQ4-M2XD"}).content.decode()

        assert "Too many codes that did not match." in body

    def it_asks_for_a_code_when_none_was_typed(client: Client):
        _member_client(client)
        body = client.post(_REDEEM, {"code": ""}).content.decode()
        assert "This field is required." in body

    def it_is_post_only(client: Client):
        _member_client(client)
        assert client.get(_REDEEM).status_code == 405

    def it_needs_a_member(client: Client):
        post_save.disconnect(ensure_user_has_member, sender=User)
        try:
            User.objects.create_user(username="redeem_orphan", password="pass")
            client.login(username="redeem_orphan", password="pass")
            response = client.post(_REDEEM, {"code": "PL-7KQ4-M2XD"})
        finally:
            post_save.connect(ensure_user_has_member, sender=User)
        assert response.status_code == 404

    def it_needs_a_signed_in_member(client: Client):
        response = client.post(_REDEEM, {"code": "PL-7KQ4-M2XD"})
        assert response.status_code == 302
        assert "/accounts/login/" in response.url


def describe_finding_my_tab():
    def it_shows_the_dollar_credit_beside_the_sidebar_entry(client: Client):
        member = _member_client(client)
        _dollars(member, 4000)
        body = client.get(reverse("hub_home")).content.decode()
        assert '<span class="pl-credit-side-amt" data-credit-pill>$40 credit</span>' in body

    def it_shows_no_pill_with_no_dollar_credit(client: Client):
        member = _member_client(client)
        _hours(member, 60)
        assert b"data-credit-pill" not in client.get(reverse("hub_home")).content

    def it_puts_my_tab_in_the_user_menu_whatever_the_switch_says(client: Client):
        _member_client(client)
        hide("my_tab")
        body = client.get(reverse("hub_home")).content.decode()
        assert '<a href="/tab/" class="pl-profile__dropdown-item" role="menuitem">My Tab</a>' in body


def describe_the_home_card():
    def it_shows_the_dollar_balance_and_any_hours(client: Client):
        member = _member_client(client)
        _dollars(member, 4000)
        _hours(member, 120, name="ShopBot CNC")
        _hours(member, 90, name="Laser Engraver")

        body = client.get(reverse("hub_home")).content.decode()

        assert "You Have $40.00 in Credit" in body
        assert "<strong>1.5 hrs</strong> on the Laser Engraver and <strong>2 hrs</strong> on the ShopBot CNC." in body

    def it_shows_hours_alone(client: Client):
        member = _member_client(client)
        _hours(member, 60, name="Kiln")

        body = client.get(reverse("hub_home")).content.decode()

        assert "You Have Machine Hours" in body
        assert "<strong>1 hr</strong> on the Kiln, off your next booking there." in body

    def it_lists_three_items_with_commas(client: Client):
        member = _member_client(client)
        for name in ("Anvil", "Bandsaw", "Chop Saw"):
            _hours(member, 60, name=name)
        body = client.get(reverse("hub_home")).content.decode()
        assert "on the Anvil, <strong>1 hr</strong> on the Bandsaw and <strong>1 hr</strong> on the Chop Saw" in body

    def it_is_not_there_with_nothing_above_zero(client: Client):
        _member_client(client)
        assert b"data-home-credit" not in client.get(reverse("hub_home")).content
