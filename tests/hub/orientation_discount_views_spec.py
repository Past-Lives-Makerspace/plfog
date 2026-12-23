"""Specs for discounted orientation times on the pages (#1856, part 1): who sets a price and where, and
what a member sees, confirms and pays."""

from __future__ import annotations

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

from hub.calendar_entries import orientation_page_entries
from hub.forms import OrientationAvailabilityForm, OrientationSlotForm
from hub.manage_bookings import _orientation_meta
from membership.models import (
    Guild,
    Member,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationSlot,
    OrientationType,
)
from membership.orientation_pricing import PriceTerms
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationAvailabilityFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

_SESSION = {"id": "cs_discount_view", "url": "https://checkout.stripe.example/cs_discount_view"}
HALF = PriceTerms(price_kind="percent", percent_off=50)
SLIDING = PriceTerms(price_kind="sliding", sliding_minimum_cents=500, sliding_suggested_cents=2500)
SLIDING_FREE = PriceTerms(price_kind="sliding")
AUTOSAVE = {"HTTP_X_AUTOSAVE": "1"}


def _login(client: Client, username: str, **member_fields: Any) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    Member.objects.filter(pk=user.member.pk).update(**member_fields)
    if member_fields.get("fog_role") == Member.FogRole.ADMIN:
        user.member.refresh_from_db()
        user.member.sync_user_permissions()
    client.login(username=username, password="pass")
    return Member.objects.get(pk=user.member.pk)


def _guild(lead: Member | None = None) -> Guild:
    guild = GuildFactory(name="Zz Metal Guild", guild_lead=lead)
    GuildOrientationSettingsFactory(guild=guild, allow_custom_requests=True)
    return guild


def _type(guild: Guild | None = None, **fields: Any) -> OrientationType:
    fields.setdefault("price_cents", 5000)
    return OrientationTypeFactory(guild=guild or _guild(), name=fields.pop("name", "Lathe"), **fields)


def _slot(orientation_type: OrientationType, terms: PriceTerms = PriceTerms(), **fields: Any) -> OrientationSlot:
    return OrientationSlotFactory(
        guild=orientation_type.guild, orientation_type=orientation_type, **{**terms.fields(), **fields}
    )


def _messages(response: Any) -> list[str]:
    return [str(message) for message in response.context["messages"]]


def _slot_post(orientation_type: OrientationType | None, **changes: str) -> dict[str, str]:
    day = timezone.localdate() + timedelta(days=3)
    return {
        "booking_style": "fixed",
        "orientation_type": str(orientation_type.pk) if orientation_type is not None else "",
        "date": day.isoformat(),
        "start_time": "10:00",
        "duration_minutes": "60",
        "seats": "2",
        "location": "",
        **changes,
    }


def describe_the_guild_one_off():
    def _add(client: Client, guild: Guild, data: dict[str, str]) -> Any:
        return client.post(reverse("hub_guild_orientation_slot_add", args=[guild.pk]), data, follow=True)

    def it_saves_a_fixed_time_at_a_percent_off(client: Client):
        guild = _guild(_login(client, "od_fixed"))
        _add(client, guild, _slot_post(_type(guild), price_kind="percent", percent_off="50"))
        assert OrientationSlot.objects.get().terms == HALF

    def it_saves_an_open_window_on_a_sliding_scale(client: Client):
        lead = _login(client, "od_window")
        guild = _guild(lead)
        data = _slot_post(
            _type(guild),
            booking_style="open",
            end_time="13:00",
            orienter=str(lead.pk),
            price_kind="sliding",
            sliding_minimum="5",
            sliding_suggested="25",
        )
        _add(client, guild, data)
        assert OrientationAvailabilityBlock.objects.get().terms == SLIDING

    def it_stays_at_the_regular_price_when_nothing_was_picked(client: Client):
        guild = _guild(_login(client, "od_none"))
        _add(client, guild, _slot_post(_type(guild)))
        assert OrientationSlot.objects.get().terms == PriceTerms()

    @pytest.mark.parametrize("fields", [{"price_cents": 0}, {"is_donation": True}])
    def it_ignores_a_crafted_price_on_a_type_with_no_fixed_price(client: Client, fields: dict[str, Any]):
        guild = _guild(_login(client, "od_crafted"))
        _add(client, guild, _slot_post(_type(guild, **fields), price_kind="percent", percent_off="50"))
        assert OrientationSlot.objects.get().terms == PriceTerms()

    def it_ignores_a_crafted_price_on_any_orientation(client: Client):
        lead = _login(client, "od_any")
        guild = _guild(lead)
        _type(guild)
        data = _slot_post(
            None,
            booking_style="open",
            end_time="13:00",
            orienter=str(lead.pk),
            price_kind="percent",
            percent_off="50",
        )
        _add(client, guild, data)
        window = OrientationAvailabilityBlock.objects.get()
        assert (window.orientation_type, window.terms) == (None, PriceTerms())

    @pytest.mark.parametrize("percent", ["", "0", "100", "-5", "x"])
    def it_refuses_a_percent_outside_1_to_99(client: Client, percent: str):
        guild = _guild(_login(client, "od_bad"))
        response = _add(client, guild, _slot_post(_type(guild), price_kind="percent", percent_off=percent))
        assert any(message.startswith("percent_off: ") for message in _messages(response))
        assert not OrientationSlot.objects.exists()

    def it_refuses_someone_who_runs_nothing_here(client: Client):
        _login(client, "od_stranger")
        guild = _guild()
        data = _slot_post(_type(guild), price_kind="percent", percent_off="50")
        assert client.post(reverse("hub_guild_orientation_slot_add", args=[guild.pk]), data).status_code == 403
        assert not OrientationSlot.objects.exists()


def describe_reading_the_price_fields():
    def _form(orientation_type: OrientationType, **data: str) -> OrientationSlotForm:
        return OrientationSlotForm(_slot_post(orientation_type, **data), guild=orientation_type.guild)

    @pytest.mark.parametrize(
        ("minimum", "suggested", "field", "message"),
        [
            ("0.50", "", "sliding_minimum", "Set the minimum to $0 or at least $1."),
            ("501", "", "sliding_minimum", "Enter an amount up to $500."),
            ("10", "5", "sliding_suggested", "Set the suggestion to at least $10, or leave it blank."),
            ("", "0.99", "sliding_suggested", "Set the suggestion to at least $1, or leave it blank."),
            ("", "501", "sliding_suggested", "Enter an amount up to $500."),
            ("lots", "", "sliding_minimum", "Enter a number."),
        ],
    )
    def it_holds_a_sliding_scale_to_the_types_own_rules(minimum: str, suggested: str, field: str, message: str):
        form = _form(_type(), price_kind="sliding", sliding_minimum=minimum, sliding_suggested=suggested)
        assert form.errors == {field: [message]}

    @pytest.mark.parametrize("minimum", ["50", "60"])
    def it_refuses_a_sliding_minimum_that_is_no_discount(minimum: str):
        form = _form(_type(), price_kind="sliding", sliding_minimum=minimum, sliding_suggested="70")
        assert form.errors == {"sliding_minimum": ["Set the minimum below the regular price, $50."]}

    def it_lets_the_suggestion_be_above_the_regular_price():
        form = _form(_type(), price_kind="sliding", sliding_minimum="49.99", sliding_suggested="70")
        assert form.is_valid(), form.errors

    def it_never_stops_a_save_for_a_number_the_picked_option_hides():
        form = _form(_type(), price_kind="regular", percent_off="x", sliding_minimum="x")
        assert form.is_valid(), form.errors
        assert form.terms == PriceTerms()

    def it_refuses_an_option_that_is_not_one():
        assert "price_kind" in _form(_type(), price_kind="gift").errors
        assert _form(_type(name="Tour", price_cents=0), price_kind="gift").is_valid()

    def it_marks_the_types_with_a_fixed_price_in_the_picker():
        guild = _guild()
        paid, free = _type(guild), _type(guild, name="Tour", price_cents=0)
        sliding = _type(guild, name="Kiln", is_donation=True)
        html = str(OrientationSlotForm(guild=guild)["orientation_type"])
        priced = re.findall(r'<option value="(\d*)"[^>]*data-priced', html)
        assert priced == [str(paid.pk)]
        assert f'value="{free.pk}"' in html and f'value="{sliding.pk}"' in html

    def it_starts_from_the_rows_own_terms():
        rule = OrientationAvailabilityFactory(guild=_guild(), **SLIDING.fields())
        form = OrientationAvailabilityForm(instance=rule)
        values = [form[name].value() for name in ("price_kind", "percent_off", "sliding_minimum", "sliding_suggested")]
        assert values == ["sliding", None, 5, 25]


def describe_the_shared_guild_hours():
    def _save(client: Client, guild: Guild, rule: OrientationAvailability, **changes: str) -> Any:
        row = {
            "id": str(rule.pk),
            "orientation_type": str(rule.orientation_type_id),
            "weekday": str(rule.weekday),
            "start_time": "18:00",
            "end_time": "19:00",
            "seats": "4",
            "is_active": "on",
            **changes,
        }
        data = {
            "orienter_scope": "",
            "guild_rules-TOTAL_FORMS": "1",
            "guild_rules-INITIAL_FORMS": "1",
            "guild_rules-MIN_NUM_FORMS": "0",
            "guild_rules-MAX_NUM_FORMS": "1000",
            **{f"guild_rules-0-{name}": value for name, value in row.items()},
        }
        return client.post(reverse("hub_guild_orientation_hours_save", args=[guild.pk]), data, **AUTOSAVE)

    def it_saves_a_price_and_puts_it_on_the_times(client: Client):
        guild = _guild(_login(client, "od_shared"))
        rule = OrientationAvailabilityFactory(guild=guild, orientation_type=_type(guild))
        assert _save(client, guild, rule, price_kind="percent", percent_off="50").status_code == 200
        rule.refresh_from_db()
        assert rule.terms == HALF
        assert {slot.terms for slot in rule.slots.all()} == {HALF}
        page = client.get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert 'name="guild_rules-0-price_kind"' in page
        assert '<span class="pl-price-chip pl-price-chip--time">50% off</span>' in page

    @pytest.mark.parametrize("terms", [PriceTerms(), HALF, SLIDING])
    def it_reads_a_price_block_that_was_not_posted_as_untouched(terms: PriceTerms):
        rule = OrientationAvailabilityFactory(guild=_guild(), **terms.fields())
        prices = {"price_kind", "percent_off", "sliding_minimum", "sliding_suggested"}
        assert not prices & set(OrientationAvailabilityForm({"seats": "3"}, instance=rule).changed_data)

    def it_goes_back_to_the_regular_price_when_that_is_picked(client: Client):
        guild = _guild(_login(client, "od_shared_back"))
        rule = OrientationAvailabilityFactory(guild=guild, orientation_type=_type(guild), **HALF.fields())
        # The percent box is disabled once Regular price is picked, so only the kind is posted.
        assert _save(client, guild, rule, price_kind="regular").status_code == 200
        rule.refresh_from_db()
        assert rule.terms == PriceTerms()

    def it_answers_a_bad_percent_on_its_field(client: Client):
        guild = _guild(_login(client, "od_shared_bad"))
        rule = OrientationAvailabilityFactory(guild=guild, orientation_type=_type(guild))
        response = _save(client, guild, rule, price_kind="percent", percent_off="150")
        assert response.status_code == 422
        assert "guild_rules-0-percent_off" in response.json()["errors"]

    def it_keeps_the_terms_while_the_type_is_free_and_drops_them_for_another_type(client: Client):
        guild = _guild(_login(client, "od_shared_free"))
        orientation_type = _type(guild)
        rule = OrientationAvailabilityFactory(guild=guild, orientation_type=orientation_type, **HALF.fields())
        orientation_type.price_cents = 0
        orientation_type.save()
        assert _save(client, guild, rule, seats="3").status_code == 200
        rule.refresh_from_db()
        assert (rule.seats, rule.terms) == (3, HALF)
        other = _type(guild, name="Mill", price_cents=0)
        _save(client, guild, rule, orientation_type=str(other.pk), price_kind="percent", percent_off="50")
        rule.refresh_from_db()
        assert (rule.orientation_type, rule.terms) == (other, PriceTerms())


def describe_equipment():
    def it_saves_a_price_on_a_one_off_and_on_the_shared_hours(client: Client):
        _login(client, "od_equipment", fog_role=Member.FogRole.ADMIN)
        equipment = EquipmentFactory()
        orientation_type = OrientationTypeFactory(guild=None, equipment=equipment, name="Laser", price_cents=5000)
        data = _slot_post(orientation_type, price_kind="percent", percent_off="50")
        client.post(reverse("hub_equipment_orientation_slot_add", args=[equipment.slug]), data)
        assert orientation_type.slots.get().terms == HALF

        rule = OrientationAvailabilityFactory(guild=None, orientation_type=orientation_type, slot_minutes=60)
        row = {
            "id": str(rule.pk),
            "orientation_type": str(orientation_type.pk),
            "weekday": str(rule.weekday),
            "start_time": "18:00",
            "end_time": "20:00",
            "seats": "1",
            "slot_minutes": "60",
            "is_active": "on",
            "price_kind": "sliding",
            "sliding_minimum": "5",
            "sliding_suggested": "25",
        }
        formset = {
            "orienter_scope": "",
            "formset_prefix": "modal_rules",
            "modal_rules-TOTAL_FORMS": "1",
            "modal_rules-INITIAL_FORMS": "1",
            "modal_rules-MIN_NUM_FORMS": "0",
            "modal_rules-MAX_NUM_FORMS": "1000",
            **{f"modal_rules-0-{name}": value for name, value in row.items()},
        }
        save = reverse("hub_equipment_orientation_hours_save", args=[equipment.slug])
        assert client.post(save, formset, HTTP_HX_REQUEST="true").status_code == 204
        rule.refresh_from_db()
        assert rule.terms == SLIDING
        page = client.get(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=orientation").content.decode()
        assert "60 min slots · Sliding scale" in page
        assert 'name="price_kind"' in page

    def it_shows_a_bad_percent_on_the_reopened_form(client: Client):
        _login(client, "od_equipment_bad", fog_role=Member.FogRole.ADMIN)
        equipment = EquipmentFactory()
        orientation_type = OrientationTypeFactory(guild=None, equipment=equipment, name="Laser", price_cents=5000)
        data = _slot_post(orientation_type, price_kind="percent", percent_off="100")
        response = client.post(reverse("hub_equipment_orientation_slot_add", args=[equipment.slug]), data)
        assert "Enter a percent from 1 to 99." in response.content.decode()
        assert not orientation_type.slots.exists()

    def it_shows_the_price_on_the_tools_page(client: Client):
        _login(client, "od_equipment_member")
        orientation_type = OrientationTypeFactory(equipment_owned=True, name="Laser", price_cents=5000)
        slot = _slot(orientation_type, HALF)
        page = client.get(reverse("hub_equipment_detail", args=[orientation_type.owner.slug])).content.decode()
        assert "data-time-price>50% off, $25</span>" in page
        assert f'name="quote" value="{slot.price.quote}"' in page


def describe_what_a_member_sees():
    def _pages(guild: Guild) -> list[str]:
        return [reverse("hub_orientations"), f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations"]

    def it_puts_the_discount_on_the_time_and_both_prices_on_the_confirm_step(client: Client):
        _login(client, "od_sees")
        orientation_type = _type()
        _slot(orientation_type, HALF)
        for url in _pages(orientation_type.guild):
            page = client.get(url).content.decode()
            assert '<span class="pl-price-chip">$50</span>' in page
            assert page.count("data-time-price>50% off, $25</span>") == 1
            assert "The regular price is $50. This time is 50% off, so you pay $25." in page
            assert "Our secure checkout holds $25 on your card." in page

    def it_offers_the_suggestion_at_a_sliding_scale_time(client: Client):
        _login(client, "od_sees_sliding")
        orientation_type = _type()
        _slot(orientation_type, SLIDING)
        for url in _pages(orientation_type.guild):
            page = client.get(url).content.decode()
            assert "data-time-price>Sliding scale, $25 suggested</span>" in page
            assert "The regular price is $50. This time is on a sliding scale." in page
            assert "At least $5, paid by card when you book." in page
            assert "amount: &#x27;25&#x27;" in page or "amount: '25'" in page

    def it_says_nothing_extra_at_the_regular_price(client: Client):
        _login(client, "od_sees_regular")
        orientation_type = _type()
        _slot(orientation_type)
        for url in _pages(orientation_type.guild):
            page = client.get(url).content.decode()
            assert "data-time-price" not in page and "data-price-line" not in page
            assert "Our secure checkout holds $50 on your card." in page

    def it_marks_a_discounted_window_and_its_start_form(client: Client):
        _login(client, "od_window_sees")
        orientation_type = _type()
        window = OrientationAvailabilityBlockFactory(
            guild=orientation_type.guild, orientation_type=orientation_type, **HALF.fields()
        )
        for url in _pages(orientation_type.guild):
            assert "data-time-price>50% off, $25</span>" in client.get(url).content.decode()
        form = client.get(reverse("hub_orientation_block_starts", args=[window.pk, orientation_type.pk]))
        page = form.content.decode()
        assert "so you pay $25." in page and "Your card is held for $25 when you book" in page

        OrientationAvailabilityBlock.objects.filter(pk=window.pk).update(**SLIDING.fields())
        page = client.get(
            reverse("hub_orientation_block_starts", args=[window.pk, orientation_type.pk])
        ).content.decode()
        assert "This time is on a sliding scale." in page
        assert re.search(r'name="amount" value="25"', page)

    def it_names_the_discount_on_the_calendar():
        orientation_type = _type()
        _slot(orientation_type, HALF)
        _slot(
            orientation_type, starts_at=timezone.now() + timedelta(days=3), ends_at=timezone.now() + timedelta(days=4)
        )
        today = timezone.localdate()
        entries = orientation_page_entries([orientation_type], today, today + timedelta(days=9))
        titles = sorted(entry.title for entry in entries)
        assert titles == [
            "Lathe · Zz Metal Guild · 4 seats left",
            "Lathe · Zz Metal Guild · 4 seats left · 50% off, $25",
        ]

    def it_tells_staff_adding_a_member_what_the_time_costs(client: Client):
        guild = _guild(_login(client, "od_add_member"))
        slot = _slot(_type(guild), HALF)
        page = client.get(f"{reverse('hub_orientations')}?view=bookings").content.decode()
        assert f'"{slot.pk}": "50% off, $25"' in page.replace("&quot;", '"')

    def it_costs_the_same_queries_with_one_discounted_time_as_with_five(client: Client):
        _login(client, "od_queries")
        orientation_type = _type()

        def add(count: int) -> None:
            for index in range(count):
                start = timezone.now() + timedelta(days=2 + index, hours=OrientationSlot.objects.count())
                _slot(orientation_type, HALF, starts_at=start, ends_at=start + timedelta(hours=1))

        add(1)
        for url in _pages(orientation_type.guild):
            client.get(url)
            with CaptureQueriesContext(connection) as before:
                client.get(url)
            add(4)
            with CaptureQueriesContext(connection) as after:
                assert "data-time-price" in client.get(url).content.decode()
            assert len(after) == len(before)


def describe_booking():
    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_charges_the_price_shown_whatever_else_was_posted(mock_create: Any, client: Client):
        _login(client, "od_book")
        slot = _slot(_type(), HALF)
        data = {"quote": slot.price.quote, "amount": "1"}
        response = client.post(reverse("hub_orientation_book", args=[slot.pk]), data)
        assert response.url == _SESSION["url"]
        assert mock_create.call_args.kwargs["amount_cents"] == 2500
        assert OrientationBooking.objects.get().discount_percent == 50

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_refuses_when_the_price_changed_since_the_page_was_drawn(mock_create: Any, client: Client):
        _login(client, "od_stale")
        slot = _slot(_type(), HALF)
        shown = slot.price.quote
        OrientationSlot.objects.filter(pk=slot.pk).update(**PriceTerms().fields())
        response = client.post(reverse("hub_orientation_book", args=[slot.pk]), {"quote": shown}, follow=True)
        assert _messages(response) == ["The price for this time just changed. Check the new price and book again."]
        mock_create.assert_not_called()
        assert not OrientationBooking.objects.exists()

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_takes_the_members_amount_on_a_sliding_scale(mock_create: Any, client: Client):
        _login(client, "od_sliding")
        slot = _slot(_type(), SLIDING)
        url = reverse("hub_orientation_book", args=[slot.pk])
        assert _messages(client.post(url, {"amount": "4"}, follow=True)) == ["The minimum for this orientation is $5."]
        assert client.post(url, {"amount": "7.50"}).url == _SESSION["url"]
        assert mock_create.call_args.kwargs["amount_cents"] == 750

    def it_books_zero_as_a_free_request(client: Client):
        _login(client, "od_zero")
        slot = _slot(_type(), SLIDING_FREE)
        client.post(reverse("hub_orientation_book", args=[slot.pk]), {"amount": "0", "quote": slot.price.quote})
        booking = OrientationBooking.objects.get()
        assert (booking.status, booking.discount_kind) == (OrientationBooking.Status.REQUESTED, "sliding")

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_books_inside_a_window_at_the_windows_price(mock_create: Any, client: Client):
        _login(client, "od_window_book")
        orientation_type = _type()
        window = OrientationAvailabilityBlockFactory(
            guild=orientation_type.guild, orientation_type=orientation_type, **HALF.fields()
        )
        url = reverse("hub_orientation_block_book", args=[window.pk])
        data = {
            "orientation_type": str(orientation_type.pk),
            "starts_at": timezone.localtime(window.starts_at).strftime("%Y-%m-%dT%H:%M"),
        }
        stale = {**data, "quote": orientation_type.price_at(None).quote}
        assert "just changed" in _messages(client.post(url, stale, follow=True))[0]
        assert client.post(url, {**data, "quote": orientation_type.price_at(window).quote}).url == _SESSION["url"]
        assert mock_create.call_args.kwargs["amount_cents"] == 2500

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_charges_the_regular_price_for_a_custom_time(mock_create: Any, client: Client):
        _login(client, "od_custom")
        orientation_type = _type()
        _slot(orientation_type, HALF)
        starts = timezone.localtime(timezone.now() + timedelta(days=4)).strftime("%Y-%m-%dT%H:%M")
        client.post(
            reverse("hub_guild_orientation_request_custom", args=[orientation_type.guild.pk]),
            {"orientation_type": str(orientation_type.pk), "starts_at": starts},
        )
        assert mock_create.call_args.kwargs["amount_cents"] == 5000


def describe_changing_time():
    def it_offers_only_times_at_the_same_price_and_refuses_a_crafted_one(client: Client):
        member = _login(client, "od_change")
        orientation_type = _type()

        def at(days: int, terms: PriceTerms) -> OrientationSlot:
            start = timezone.now() + timedelta(days=days)
            return _slot(orientation_type, terms, starts_at=start, ends_at=start + timedelta(hours=1))

        booking = OrientationBookingFactory(
            slot=at(3, HALF), member=member, regular_price_cents=5000, discount_kind="percent", discount_percent=50
        )
        same, regular = at(4, HALF), at(5, PriceTerms())
        url = reverse("hub_orientation_change_mine", args=[booking.pk])
        picker = client.get(url).content.decode()
        assert f'value="slot:{same.pk}"' in picker and f'value="slot:{regular.pk}"' not in picker
        client.post(url, {"time": f"slot:{regular.pk}"})
        booking.refresh_from_db()
        assert booking.slot_id not in (same.pk, regular.pk)
        client.post(url, {"time": f"slot:{same.pk}"})
        booking.refresh_from_db()
        assert booking.slot_id == same.pk

    def it_says_why_when_only_times_at_another_price_are_open(client: Client):
        member = _login(client, "od_change_none")
        orientation_type = _type()
        booking = OrientationBookingFactory(
            slot=_slot(orientation_type, HALF),
            member=member,
            regular_price_cents=5000,
            discount_kind="percent",
            discount_percent=50,
        )
        url = reverse("hub_orientation_change_mine", args=[booking.pk])
        assert "No other open times right now. Write to the Orientors" in client.get(url).content.decode()
        start = timezone.now() + timedelta(days=5)
        _slot(orientation_type, starts_at=start, ends_at=start + timedelta(hours=1))
        with CaptureQueriesContext(connection) as one:
            page = client.get(url).content.decode()
        assert "No other open times have the same price as yours right now. Write to the Orientors" in page
        for day in (6, 7, 8):
            start = timezone.now() + timedelta(days=day)
            _slot(orientation_type, starts_at=start, ends_at=start + timedelta(hours=1))
        with CaptureQueriesContext(connection) as four:
            client.get(url)
        assert len(four) == len(one)


def describe_the_words():
    def it_says_sliding_scale_on_manage_bookings():
        assert _orientation_meta(_type(is_donation=True)) == "60 min · Sliding scale"
