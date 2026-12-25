"""Specs for the first orientation discount on the pages (#1856, part 2): who sets it and what a save keeps,
and what a new member, and one who is not, see, confirm and pay."""

from __future__ import annotations

import html
import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from membership.models import Equipment, Guild, Member, OrientationBooking, OrientationSlot, OrientationType
from membership.orientation_pricing import PriceTerms
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

_SESSION = {"id": "cs_first_view", "url": "https://checkout.stripe.example/cs_first_view"}
CHECKOUT = "billing.stripe_utils.create_checkout_session"
FIFTH = PriceTerms(price_kind="percent", percent_off=20)
AUTOSAVE = {"HTTP_X_AUTOSAVE": "1"}
CHIP = "data-first-price>First orientation 50% off, $25</span>"
LINE = "The regular price is $50. Your first Zz Tech Guild orientation is 50% off, so you pay $25."
CHANGED = "The price for this time just changed. Check the new price and book again."


def _login(client: Client, username: str = "fd_member", **member_fields: Any) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    Member.objects.filter(pk=user.member.pk).update(**member_fields)
    user.member.refresh_from_db()
    user.member.sync_user_permissions()
    client.login(username=username, password="pass")
    return Member.objects.get(pk=user.member.pk)


def _admin(client: Client) -> Member:
    return _login(client, "fd_admin", fog_role=Member.FogRole.ADMIN)


def _guild(*, custom: bool = False) -> Guild:
    guild = GuildFactory(name="Zz Tech Guild")
    GuildOrientationSettingsFactory(guild=guild, allow_custom_requests=custom)
    return guild


def _type(owner: Guild | Equipment | None = None, name: str = "Lathe", **fields: Any) -> OrientationType:
    owner = owner or _guild()
    fields = {"price_cents": 5000, "first_discount_percent": 50, **fields}
    if isinstance(owner, Equipment):
        return OrientationTypeFactory(guild=None, equipment=owner, name=name, **fields)
    return OrientationTypeFactory(guild=owner, name=name, **fields)


def _slot(orientation_type: OrientationType, terms: PriceTerms = PriceTerms(), *, days: float = 3) -> OrientationSlot:
    start = (timezone.now() + timedelta(days=days)).replace(second=0, microsecond=0)
    return OrientationSlotFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        **terms.fields(),
    )


def _page(client: Client, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200
    return html.unescape(response.content.decode())


def _card_url() -> str:
    return reverse("hub_orientations")


def _guild_url(guild: Guild) -> str:
    return f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations"


def _tool_url(tool: Equipment) -> str:
    return reverse("hub_equipment_detail", args=[tool.slug])


def _messages(response: Any) -> list[str]:
    return [str(message) for message in response.context["messages"]]


def _starts(days: int = 4) -> str:
    return timezone.localtime(timezone.now() + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M")


def _row(orientation_type: OrientationType | None = None, **changes: str | None) -> dict[str, str]:
    row: dict[str, str | None] = {
        "id": str(orientation_type.pk) if orientation_type is not None else "",
        "name": "Lathe",
        "duration_minutes": "60",
        "price": "50",
        "default_seats": "4",
        "sort_order": "0",
        "is_active": "on",
        **changes,
    }
    return {
        "otypes-TOTAL_FORMS": "1",
        "otypes-INITIAL_FORMS": "0" if orientation_type is None else "1",
        "otypes-MIN_NUM_FORMS": "0",
        "otypes-MAX_NUM_FORMS": "1000",
        **{f"otypes-0-{key}": value for key, value in row.items() if value is not None},
    }


def _stored() -> tuple[int | None, str]:
    orientation_type = OrientationType.objects.get()
    return orientation_type.first_discount_percent, orientation_type.first_discount_scope


def describe_the_editor():
    def _save(client: Client, guild: Guild, data: dict[str, str]) -> Any:
        return client.post(reverse("hub_guild_orientation_types_save", args=[guild.pk]), data, **AUTOSAVE)

    def it_saves_a_percent_and_who_gets_it(client: Client):
        guild = _guild()
        guild.guild_lead = _login(client, "fd_lead")
        guild.save()
        saved = _save(client, guild, _row(first_discount_percent="50", first_discount_scope="past_lives"))
        assert saved.status_code == 200
        assert _stored() == (50, "past_lives")

    def it_gives_it_to_members_new_to_the_guild_unless_told_otherwise(client: Client):
        _admin(client)
        _save(client, _guild(), _row(first_discount_percent="25"))
        assert _stored() == (25, "guild")

    def it_takes_blank_for_none(client: Client):
        _admin(client)
        orientation_type = _type(first_discount_scope="past_lives")
        data = _row(orientation_type, first_discount_percent="")
        assert _save(client, orientation_type.guild, data).status_code == 200
        # Who gets it was hidden with the percent, so it was not posted and is kept for next time.
        assert _stored() == (None, "past_lives")

    @pytest.mark.parametrize("changes", [{}, {"price": ""}, {"is_donation": "on"}])
    def it_keeps_what_is_stored_when_the_control_was_not_there_to_post(client: Client, changes: dict[str, str]):
        _admin(client)
        orientation_type = _type(first_discount_scope="past_lives")
        assert _save(client, orientation_type.guild, _row(orientation_type, **changes)).status_code == 200
        assert _stored() == (50, "past_lives")

    @pytest.mark.parametrize("changes", [{"price": ""}, {"is_donation": "on"}])
    def it_never_lets_a_hidden_number_stop_a_save(client: Client, changes: dict[str, str]):
        _admin(client)
        orientation_type = _type()
        bad = {"first_discount_percent": "abc", "first_discount_scope": "nobody", **changes}
        assert _save(client, orientation_type.guild, _row(orientation_type, **bad)).status_code == 200
        assert _stored() == (50, "guild")

    @pytest.mark.parametrize("percent", ["0", "100", "-5"])
    def it_refuses_a_percent_outside_one_to_ninety_nine(client: Client, percent: str):
        _admin(client)
        refused = _save(client, _guild(), _row(first_discount_percent=percent))
        assert refused.status_code == 422
        assert refused.json()["errors"] == {
            "otypes-0-first_discount_percent": ["Enter a percent from 1 to 99, or leave it blank for none."]
        }
        assert not OrientationType.objects.exists()

    def it_still_checks_the_percent_beside_a_refused_price(client: Client):
        _admin(client)
        refused = _save(client, _guild(), _row(price="9999", first_discount_percent="100"))
        assert set(refused.json()["errors"]) == {"otypes-0-price", "otypes-0-first_discount_percent"}

    def it_refuses_a_choice_that_is_not_one(client: Client):
        _admin(client)
        refused = _save(client, _guild(), _row(first_discount_percent="50", first_discount_scope="nobody"))
        assert list(refused.json()["errors"]) == ["otypes-0-first_discount_scope"]

    def it_reads_an_empty_choice_as_unchanged(client: Client):
        _admin(client)
        orientation_type = _type(first_discount_scope="past_lives")
        _save(
            client, orientation_type.guild, _row(orientation_type, first_discount_percent="40", first_discount_scope="")
        )
        assert _stored() == (40, "past_lives")

    def it_refuses_someone_who_does_not_run_the_guild(client: Client):
        _login(client)
        orientation_type = _type()
        data = _row(orientation_type, first_discount_percent="99")
        assert _save(client, orientation_type.guild, data).status_code == 403
        assert _stored() == (50, "guild")

    def it_shows_the_stored_choice_on_the_guilds_page(client: Client):
        _admin(client)
        orientation_type = _type(first_discount_scope="past_lives")
        page = _page(client, reverse("hub_guild_orientations", args=[orientation_type.guild.pk]))
        percent = re.search(r'<input type="number" name="otypes-0-first_discount_percent"[^>]*>', page)
        assert percent is not None
        assert 'value="50"' in percent[0]
        assert 'data-guidance-target="orientations.first-discount"' in page
        assert re.search(r'name="otypes-0-first_discount_scope" value="past_lives"[^>]*checked', page)
        assert "New to this guild" in page and "New to Past Lives" in page
        # Add New Orientation + clones this row: New to this guild is picked there already.
        assert re.search(r'name="otypes-__prefix__-first_discount_scope" value="guild"[^>]*checked', page)

    @pytest.mark.parametrize(("has_guild", "words"), [(True, "New to this guild"), (False, "New to this equipment")])
    def it_saves_on_equipment_and_says_who_is_new_there(client: Client, has_guild: bool, words: str):
        _admin(client)
        tool = EquipmentFactory(guild=_guild() if has_guild else None)
        url = reverse("hub_equipment_orientation_types_save", args=[tool.slug])
        client.post(url, _row(first_discount_percent="50", first_discount_scope="guild", uses_equipment=str(tool.pk)))
        assert _stored() == (50, "guild")
        page = _page(client, f"{reverse('hub_equipment_manage', args=[tool.slug])}?tab=orientation")
        labels = set(re.findall(r"New to this \w+", page))
        assert labels == {words}

    def it_saves_from_add_an_orientation(client: Client):
        _admin(client)
        guild = _guild()
        data = {key.removeprefix("otypes-0-"): value for key, value in _row(first_discount_percent="30").items()}
        page = _page(client, reverse("hub_orientation_add"))
        assert "First orientation discount" in page
        assert re.search(r'name="first_discount_scope" value="guild"[^>]*checked', page)
        client.post(reverse("hub_orientation_add"), {**data, "guild": str(guild.pk)})
        assert _stored() == (30, "guild")

    def it_leaves_an_orientation_made_with_new_equipment_at_no_discount(client: Client):
        _admin(client)
        data = {
            "name": "Laser",
            "kind": "tool",
            "is_active": "on",
            "new_orientation": "1",
            "new_type-name": "Laser Basics",
            "new_type-duration_minutes": "60",
            "new_type-default_seats": "2",
            "new_type-price": "50",
        }
        client.post(reverse("hub_equipment_add"), data)
        assert _stored() == (None, "guild")


def describe_a_new_member():
    def it_sees_the_chip_by_the_price_and_the_line_before_booking(client: Client):
        _login(client)
        orientation_type = _type()
        _slot(orientation_type)
        for url in (_card_url(), _guild_url(orientation_type.guild)):
            page = _page(client, url)
            assert page.count(CHIP) == 1
            assert re.search(r"\$50(\.00)?</span>\s*<span class=\"pl-price-chip pl-price-chip--first\"", page)
            assert LINE in page
            assert "Our secure checkout holds $25 on your card." in page
            assert "data-time-price" not in page

    def it_sees_it_on_the_equipment_page(client: Client):
        _login(client)
        tool = EquipmentFactory(name="Kiln")
        _slot(_type(tool))
        page = _page(client, _tool_url(tool))
        assert CHIP in page
        assert "Your first Kiln orientation is 50% off, so you pay $25." in page

    def it_keeps_a_discounted_times_own_price_beside_it(client: Client):
        _login(client)
        orientation_type = _type()
        _slot(orientation_type)
        _slot(orientation_type, FIFTH, days=4)
        for url in (_card_url(), _guild_url(orientation_type.guild)):
            page = _page(client, url)
            assert CHIP in page
            assert re.findall(r"data-time-price>([^<]+)<", page) == ["20% off, $40"]
            assert LINE in page and "This time is 20% off, so you pay $40." in page

    def it_is_not_told_of_a_discount_no_open_time_would_give(client: Client):
        _login(client)
        guild, tool = _guild(), EquipmentFactory(name="Kiln")
        for owner in (guild, tool):
            _slot(_type(owner), FIFTH)
        for url in (_card_url(), _guild_url(guild), _tool_url(tool)):
            page = _page(client, url)
            assert "data-first-price" not in page and "20% off, $40" in page

    def it_still_sees_it_on_the_guild_page_when_they_may_propose_a_time(client: Client):
        _login(client)
        orientation_type = _type(_guild(custom=True))
        _slot(orientation_type, FIFTH)
        assert CHIP in _page(client, _guild_url(orientation_type.guild))

    def it_sees_it_while_no_time_is_posted(client: Client):
        _login(client)
        orientation_type = _type()
        for url in (_card_url(), _guild_url(orientation_type.guild)):
            assert CHIP in _page(client, url)

    def it_is_shown_nothing_on_a_paused_card(client: Client):
        _login(client)
        orientation_type = _type()
        orientation_type.guild.orientation_settings.is_closed = True
        orientation_type.guild.orientation_settings.save()
        page = _page(client, _card_url())
        assert "Paused</span>" in page and "data-first-price" not in page

    def it_sees_it_on_the_info_page(client: Client):
        _login(client)
        guild = _guild()
        _type(guild)
        _type(guild, "Mill", first_discount_percent=None)
        assert _page(client, reverse("hub_orientation_info", args=[guild.pk])).count(CHIP) == 1

    def it_follows_the_guild_pages_rule_on_the_info_page(client: Client):
        _login(client)
        orientation_type = _type()
        url = reverse("hub_orientation_info", args=[orientation_type.guild.pk])
        _slot(orientation_type, FIFTH)
        assert "data-first-price" not in _page(client, url)
        window = OrientationAvailabilityBlockFactory(guild=orientation_type.guild, orientation_type=orientation_type)
        assert CHIP in _page(client, url)
        window.cancel()
        _slot(orientation_type, days=5)
        assert CHIP in _page(client, url)

    @pytest.mark.parametrize("fields", [{"is_enabled": False}, {"is_closed": True}, None])
    def it_is_shown_nothing_on_the_info_page_while_the_guild_takes_no_bookings(
        client: Client, fields: dict[str, bool] | None
    ):
        _login(client)
        guild = _guild(custom=True)
        _slot(_type(guild))
        if fields is None:
            guild.orientation_settings.delete()
        else:
            type(guild.orientation_settings).objects.filter(guild=guild).update(**fields)
        page = _page(client, reverse("hub_orientation_info", args=[guild.pk]))
        assert "$50" in page and "data-first-price" not in page

    def it_reads_it_on_the_calendar(client: Client):
        _login(client)
        orientation_type = _type()
        _slot(orientation_type)
        _slot(orientation_type, FIFTH, days=4)
        for url in (f"{_card_url()}?view=calendar", reverse("hub_orientations_calendar_events")):
            pages = "".join(_page(client, f"{url}{'&' if '?' in url else '?'}month_offset={month}") for month in (0, 1))
            assert "4 seats left · First orientation 50% off, $25" in pages
            assert "4 seats left · 20% off, $40" in pages

    def it_reads_it_in_a_windows_start_form(client: Client):
        _login(client)
        orientation_type = _type()
        window = OrientationAvailabilityBlockFactory(guild=orientation_type.guild, orientation_type=orientation_type)
        page = _page(client, reverse("hub_orientation_block_starts", args=[window.pk, orientation_type.pk]))
        assert LINE in page and "Your card is held for $25 when you book" in page

    def it_reads_it_in_both_custom_time_forms(client: Client):
        _login(client)
        guild = _guild(custom=True)
        tool = EquipmentFactory(name="Kiln", allow_custom_requests=True)
        orientation_type, tool_type = _type(guild), _type(tool)
        _type(guild, "Mill", first_discount_percent=None)
        card = _page(client, _card_url())
        assert card.count(LINE) == 1 and card.count("Your first Kiln orientation is 50% off") == 1
        assert card.count('name="quote"') == 3
        page = _page(client, _guild_url(guild))
        assert re.findall(r'data-first-price-for="(\d+)"', page) == [str(orientation_type.pk)]
        assert orientation_type.price_at(None, is_new=True).quote in page
        kiln = _page(client, _tool_url(tool))
        assert f'name="quote" value="{tool_type.price_at(None, is_new=True).quote}"' in kiln

    def it_reads_a_guild_name_as_text_everywhere(client: Client):
        _login(client)
        guild = _guild(custom=True)
        Guild.objects.filter(pk=guild.pk).update(name="Zz <b>'O\"Tech</b>")
        orientation_type = _type(guild)
        _slot(orientation_type)
        for url in (_card_url(), _guild_url(guild)):
            page = client.get(url).content.decode()
            assert "Your first Zz &lt;b&gt;&#x27;O&quot;Tech&lt;/b&gt; orientation" in page
            assert "Your first Zz <b>" not in page


def describe_a_member_who_is_not_new():
    def it_sees_the_page_as_if_there_were_no_discount(client: Client):
        member = _login(client)
        guild = _guild(custom=True)
        tool = EquipmentFactory(name="Kiln", guild=guild, allow_custom_requests=True)
        orientation_type = _type(guild)
        _type(tool)
        _slot(orientation_type)
        window = OrientationAvailabilityBlockFactory(guild=guild, orientation_type=orientation_type)
        OrientationRecordFactory(member=member, orientation_type=_type(guild, "Mill"))
        urls = [
            _card_url(),
            _guild_url(guild),
            _tool_url(tool),
            reverse("hub_orientation_info", args=[guild.pk]),
            reverse("hub_orientation_block_starts", args=[window.pk, orientation_type.pk]),
        ]
        strip = re.compile(r'name="csrfmiddlewaretoken" value="[^"]+"|["\'][A-Za-z0-9]{64}["\']')

        def read() -> list[str]:
            return [strip.sub("", client.get(url).content.decode()) for url in urls]

        offered = read()
        assert not any("First orientation" in page or "Your first" in page for page in offered)
        OrientationType.objects.update(first_discount_percent=None)
        assert read() == offered

    def it_sees_none_without_a_member_profile(client: Client):
        user = User.objects.create_user(username="fd_nobody", password="pass")
        Member.objects.filter(user=user).delete()
        client.login(username="fd_nobody", password="pass")
        orientation_type = _type()
        _slot(orientation_type)
        for url in (_card_url(), reverse("hub_orientation_info", args=[orientation_type.guild.pk])):
            assert "data-first-price" not in _page(client, url)


def describe_booking_from_the_page():
    def _quote(page: str) -> str:
        found = re.search(r'name="quote" value="([^"]+)"', page)
        assert found is not None
        return found[1]

    @patch(CHECKOUT, return_value=_SESSION)
    def it_charges_the_price_the_card_showed(mock_create: Any, client: Client):
        member = _login(client)
        slot = _slot(_type())
        quote = _quote(_page(client, _card_url()))
        assert client.post(reverse("hub_orientation_book", args=[slot.pk]), {"quote": quote}).url == _SESSION["url"]
        assert mock_create.call_args.kwargs["amount_cents"] == 2500
        booking = member.orientation_bookings.get()
        assert (booking.regular_price_cents, booking.discount_kind, booking.discount_percent) == (5000, "first", 50)

    @patch(CHECKOUT, return_value=_SESSION)
    def it_refuses_every_road_once_another_orientation_took_it(mock_create: Any, client: Client):
        member = _login(client)
        guild = _guild(custom=True)
        tool = EquipmentFactory(name="Kiln", guild=guild, allow_custom_requests=True)
        orientation_type, tool_type = _type(guild), _type(tool)
        slot = _slot(orientation_type)
        window = OrientationAvailabilityBlockFactory(guild=guild, orientation_type=orientation_type)
        quote = slot.price_for(member).quote
        OrientationRecordFactory(member=member, orientation_type=_type(guild, "Mill"))
        kind = {"orientation_type": str(orientation_type.pk), "quote": quote}
        at_window = timezone.localtime(window.starts_at).strftime("%Y-%m-%dT%H:%M")
        roads = [
            (reverse("hub_orientation_book", args=[slot.pk]), {"quote": quote}),
            (reverse("hub_orientation_block_book", args=[window.pk]), {**kind, "starts_at": at_window}),
            (reverse("hub_guild_orientation_request_custom", args=[guild.pk]), {**kind, "starts_at": _starts()}),
            (
                reverse("hub_equipment_orientation_request_custom", args=[tool.slug]),
                {**kind, "orientation_type": str(tool_type.pk), "starts_at": _starts()},
            ),
        ]
        for url, data in roads:
            assert _messages(client.post(url, data, follow=True)) == [CHANGED]
        mock_create.assert_not_called()
        assert not OrientationBooking.objects.exists()

    @patch(CHECKOUT, return_value=_SESSION)
    def it_charges_a_custom_time_at_the_discount(mock_create: Any, client: Client):
        member = _login(client)
        orientation_type = _type(_guild(custom=True))
        data = {
            "orientation_type": str(orientation_type.pk),
            "starts_at": _starts(),
            "quote": orientation_type.price_at(None, member).quote,
        }
        client.post(reverse("hub_guild_orientation_request_custom", args=[orientation_type.guild.pk]), data)
        assert mock_create.call_args.kwargs["amount_cents"] == 2500

    @patch(CHECKOUT, return_value=_SESSION)
    def it_tells_a_second_tab_on_the_same_orientation_that_it_is_booked(mock_create: Any, client: Client):
        member = _login(client)
        orientation_type = _type()
        slot, later = _slot(orientation_type), _slot(orientation_type, days=5)
        data = {"quote": slot.price_for(member).quote}
        client.post(reverse("hub_orientation_book", args=[slot.pk]), data)
        again = client.post(reverse("hub_orientation_book", args=[later.pk]), data, follow=True)
        assert _messages(again) == [
            "You already have a checkout in progress for this orientation. Resume or cancel it first."
        ]
        assert mock_create.call_count == 1


def describe_queries():
    def it_costs_the_same_however_many_orientations_a_member_and_the_pages_have(client: Client):
        member = _login(client)
        guild = _guild(custom=True)
        tool = EquipmentFactory(name="Kiln", guild=guild)
        wood = GuildFactory(name="Wood Guild")
        GuildOrientationSettingsFactory(guild=wood)

        def add(count: int) -> None:
            for index in range(count):
                stamp = f"{OrientationType.objects.count()}-{index}"
                for owner in (guild, tool, wood):
                    _slot(_type(owner, f"Kind {stamp} {owner.pk}"), days=2 + index / 4)
                elsewhere = GuildFactory(name=f"Hidden {stamp}", is_active=False)
                done = _type(elsewhere, "Done")
                OrientationBookingFactory(slot=_slot(done), member=member, status="cancelled")
                OrientationRecordFactory(member=member, orientation_type=done)

        urls = [
            _card_url(),
            f"{_card_url()}?view=calendar",
            _guild_url(guild),
            _tool_url(tool),
            reverse("hub_orientation_info", args=[guild.pk]),
        ]

        def counts() -> list[int]:
            totals = []
            for url in urls:
                client.get(url)
                with CaptureQueriesContext(connection) as captured:
                    assert "First orientation 50% off, $25" in _page(client, url)
                totals.append(len(captured))
            return totals

        add(1)
        few = counts()
        add(4)
        assert counts() == few
