"""Price for these times on My Hours (#1856): set on a person's own hours, shown on their summary, never lost."""

from __future__ import annotations

import re
from datetime import time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from hours.edit import HoursEdit, held_owners
from hours.models import Hours
from hours.open_all import kinds, open_all
from membership.models import Member, OrientationAvailability, OrientationType
from membership.orientation_pricing import PriceTerms
from tests.hours.editing_spec import DATES, _autosave, _new, _orientor, _post, _saved
from tests.membership.factories import OrientationAvailabilityFactory
from tests.tours.conftest import signed_in
from tours.models import FacilityTourSettings

pytestmark = pytest.mark.django_db

HALF = PriceTerms(price_kind="percent", percent_off=50)
SLIDING = PriceTerms(price_kind="sliding", sliding_minimum_cents=500, sliding_suggested_cents=2500)


def _paid_orientor() -> tuple[Member, str, OrientationType]:
    """An orientor of one $50 orientation, and their block's field name lead."""
    person, guild = _orientor()
    orientation_type = guild.orientation_types.get()
    orientation_type.price_cents = 5000
    orientation_type.save()
    return person, f"guild-{guild.pk}-", orientation_type


def _hours_at(person: Member, orientation_type: OrientationType, terms: PriceTerms, /, **fields: Any) -> Any:
    return OrientationAvailabilityFactory(
        guild=orientation_type.guild,
        **{"orienter": person, "orientation_type": orientation_type, **terms.fields(), **fields},
    )


def describe_setting_a_price():
    def it_saves_a_monthly_set_at_a_percent_off_and_leaves_the_others_regular():
        person, name, orientation_type = _paid_orientor()
        client = signed_in(person)
        anchor = timezone.localdate() + timedelta(days=7)
        monthly = {
            "weekday": str(anchor.weekday()),
            "start_time": "10:00",
            "end_time": "12:00",
            "cadence": "monthly",
            "anchor_date": anchor.isoformat(),
            f"{name}price_kind": "percent",
            f"{name}percent_off": "50",
        }
        regular = {"weekday": str((anchor.weekday() + 1) % 7), "start_time": "10:00", "end_time": "12:00"}
        rows = [_new(person, 0, **monthly), _new(person, 1, **regular)]
        assert _autosave(client, _post(person, rows)).status_code == 200
        by_cadence = {rule.cadence: rule for rule in OrientationAvailability.objects.all()}
        assert by_cadence["monthly"].terms == HALF and by_cadence["weekly"].terms == PriceTerms()
        assert {slot.terms for slot in by_cadence["monthly"].slots.all()} == {HALF}
        assert {slot.terms for slot in by_cadence["weekly"].slots.all()} == {PriceTerms()}

        page = client.get(reverse("hours:my_hours")).content.decode()
        assert "Intro to Print · fixed start times · 4 seats · 50% off" in page
        assert re.search(rf'<option value="{orientation_type.pk}"[^>]* data-priced', page)

    def it_saves_added_dates_on_a_sliding_scale():
        person, name, _type = _paid_orientor()
        day = timezone.localdate() + timedelta(days=9)
        data = {
            "member": str(person.pk),
            "dates": [day.isoformat()],
            "add_dates-start_time": "10:00",
            "add_dates-end_time": "12:00",
            f"add_dates-{name}on": "on",
            f"add_dates-{name}orientation_type": str(_type.pk),
            f"add_dates-{name}price_kind": "sliding",
            f"add_dates-{name}sliding_minimum": "5",
            f"add_dates-{name}sliding_suggested": "25",
        }
        signed_in(person).post(DATES, data)
        assert OrientationAvailability.objects.get(date=day).terms == SLIDING

    def it_answers_a_bad_number_on_its_field_and_saves_nothing():
        person, name, _type = _paid_orientor()
        changes = {f"{name}price_kind": "percent", f"{name}percent_off": "0"}
        row = _new(person, weekday="1", start_time="10:00", end_time="12:00", **changes)
        response = _autosave(signed_in(person), _post(person, [row]))
        assert response.status_code == 422
        assert list(response.json()["errors"]) == [f"weekly-0-{name}percent_off"]
        assert not Hours.objects.exists()

    def it_refuses_a_bad_number_when_adding_dates():
        person, name, _type = _paid_orientor()
        data = {
            "member": str(person.pk),
            "dates": [(timezone.localdate() + timedelta(days=9)).isoformat()],
            "add_dates-start_time": "10:00",
            "add_dates-end_time": "12:00",
            f"add_dates-{name}on": "on",
            f"add_dates-{name}orientation_type": str(_type.pk),
            f"add_dates-{name}price_kind": "percent",
        }
        assert "Enter a percent from 1 to 99." in signed_in(person).post(DATES, data).content.decode()
        assert not Hours.objects.exists()

    def it_ignores_a_crafted_price_on_any_orientation_and_on_a_free_one():
        person, name, orientation_type = _paid_orientor()
        client = signed_in(person)
        crafted = {f"{name}price_kind": "percent", f"{name}percent_off": "50"}
        times = {"weekday": "1", "start_time": "10:00", "end_time": "12:00"}
        any_row = _new(person, **times, **crafted, **{f"{name}orientation_type": None, f"{name}booking_style": "open"})
        response = _autosave(client, _post(person, [any_row]))
        assert response.status_code == 200, response.content
        rule = OrientationAvailability.objects.get()
        assert (rule.orientation_type, rule.terms) == (None, PriceTerms())
        rule.delete()

        orientation_type.price_cents = 0
        orientation_type.save()
        assert (
            _autosave(client, _post(person, [_new(person, **{**times, "weekday": "2"}, **crafted)])).status_code == 200
        )
        assert OrientationAvailability.objects.get().terms == PriceTerms()

    def it_refuses_another_persons_hours():
        person, name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, PriceTerms())
        other, _guild = _orientor()
        row = _saved(person, **{f"{name}price_kind": "percent", f"{name}percent_off": "50"})
        assert _autosave(signed_in(other), _post(person, [row], initial=1)).status_code == 403
        rule.refresh_from_db()
        assert rule.terms == PriceTerms()

    def it_skips_the_price_of_a_block_ticked_off():
        person, name, _type = _paid_orientor()
        changes = {f"{name}on": None, f"{name}price_kind": "percent", f"{name}percent_off": "x"}
        row = _new(person, weekday="1", start_time="10:00", end_time="12:00", **changes)
        assert _autosave(signed_in(person), _post(person, [row])).status_code == 200
        assert not OrientationAvailability.objects.exists()


def _browser(row: dict[str, Any], name: str, *, index: int, offered: bool, kind: str = "regular") -> dict[str, Any]:
    """``row`` as the browser posts it: no disabled control, so no price block, or no number of an option not picked."""
    lead = f"weekly-{index}-{name}"
    numbers = {"percent": {"percent_off"}, "sliding": {"sliding_minimum", "sliding_suggested"}}.get(kind, set())
    left_out = {"percent_off", "sliding_minimum", "sliding_suggested"} - numbers
    if not offered:
        left_out = {"price_kind", "percent_off", "sliding_minimum", "sliding_suggested"}
    return {key: value for key, value in row.items() if key not in {f"{lead}{field}" for field in left_out}}


def describe_rows_nobody_touched():
    """Each autosave posts every row; one with no price to set posts no price block at all."""

    def _free_orientor() -> tuple[Member, str, OrientationType]:
        person, name, orientation_type = _paid_orientor()
        orientation_type.price_cents = 0
        orientation_type.save()
        return person, name, orientation_type

    def _rows(person: Member, name: str, *, offered: bool = False, **edited: Any) -> list[dict[str, Any]]:
        """Every saved set as the browser posts it, ``edited`` applied to the first."""
        count = Hours.objects.filter(member=person, date__isnull=True).count()
        return [
            _browser(_saved(person, index, **(edited if index == 0 else {})), name, index=index, offered=offered)
            for index in range(count)
        ]

    def it_leaves_a_paused_row_and_an_off_grid_row_out_of_another_sets_save():
        person, name, orientation_type = _free_orientor()
        edited = _hours_at(person, orientation_type, PriceTerms(), weekday=0, start_time=time(9), end_time=time(10))
        paused = _hours_at(person, orientation_type, PriceTerms(), weekday=1, is_active=False)
        off_grid = _hours_at(
            person, orientation_type, PriceTerms(), weekday=2, start_time=time(9, 15), end_time=time(10, 15)
        )
        rows = _rows(person, name, **{f"{name}seats": "2"})
        written: list[int] = []
        real_save = OrientationAvailability.save

        def save(self: OrientationAvailability, *args: Any, **kwargs: Any) -> None:
            written.append(self.pk)
            real_save(self, *args, **kwargs)

        with patch.object(OrientationAvailability, "save", save):
            response = _autosave(signed_in(person), _post(person, rows, initial=3))
        assert response.status_code == 200, response.content
        edited.refresh_from_db()
        assert edited.seats == 2
        assert set(written) == {edited.pk}
        assert not {paused.pk, off_grid.pk} & set(written)

    @pytest.mark.parametrize("terms", [PriceTerms(), HALF, SLIDING])
    @pytest.mark.parametrize("price", [0, 5000])
    def it_writes_nothing_when_no_row_changed(terms: PriceTerms, price: int):
        person, name, orientation_type = _paid_orientor()
        for weekday in range(5):
            _hours_at(person, orientation_type, terms, weekday=weekday)
        orientation_type.price_cents = price
        orientation_type.save()
        rows = [
            _browser(_saved(person, index), name, index=index, offered=price > 0, kind=terms.price_kind)
            for index in range(5)
        ]
        with patch.object(HoursEdit, "save") as save, patch.object(HoursEdit, "problems") as problems:
            assert _autosave(signed_in(person), _post(person, rows, initial=5)).status_code == 200
        save.assert_not_called()
        problems.assert_not_called()

    def it_leaves_any_orientation_alone():
        person, name, orientation_type = _paid_orientor()
        _hours_at(person, orientation_type, PriceTerms(), orientation_type=None, booking_style="open")
        rows = _rows(person, name)
        with patch.object(HoursEdit, "save") as save:
            assert _autosave(signed_in(person), _post(person, rows, initial=1)).status_code == 200
        save.assert_not_called()

    def it_does_not_refuse_a_stored_minimum_the_price_has_dropped_to():
        person, name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, SLIDING)
        orientation_type.price_cents = 400
        orientation_type.save()
        row = _browser(_saved(person, **{f"{name}seats": "2"}), name, index=0, offered=True, kind="sliding")
        assert _autosave(signed_in(person), _post(person, [row], initial=1)).status_code == 200
        rule.refresh_from_db()
        assert (rule.seats, rule.terms) == (2, SLIDING)

    def it_still_saves_a_real_switch_back_to_the_regular_price():
        person, name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, HALF)
        row = _browser(_saved(person, **{f"{name}price_kind": "regular"}), name, index=0, offered=True)
        assert f"weekly-0-{name}percent_off" not in row
        assert _autosave(signed_in(person), _post(person, [row], initial=1)).status_code == 200
        rule.refresh_from_db()
        assert rule.terms == PriceTerms()

    def it_refuses_a_new_minimum_at_the_regular_price():
        person, name, orientation_type = _paid_orientor()
        _hours_at(person, orientation_type, PriceTerms())
        changes = {f"{name}price_kind": "sliding", f"{name}sliding_minimum": "50"}
        response = _autosave(signed_in(person), _post(person, [_saved(person, **changes)], initial=1))
        assert response.json()["errors"] == {
            f"weekly-0-{name}sliding_minimum": ["Set the minimum below the regular price, $50."]
        }


def describe_keeping_a_price():
    def it_shows_a_saved_price_and_keeps_it_through_another_edit():
        person, name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, SLIDING)
        row = _saved(person, **{f"{name}seats": "2"})
        assert row[f"weekly-0-{name}sliding_suggested"] == "25"
        assert _autosave(signed_in(person), _post(person, [row], initial=1)).status_code == 200
        rule.refresh_from_db()
        assert (rule.seats, rule.terms) == (2, SLIDING)

    def it_keeps_the_terms_of_a_row_whose_orientation_turned_free():
        person, name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, HALF)
        orientation_type.price_cents = 0
        orientation_type.save()
        # The page disables the hidden control, so its fields are not posted.
        gone = {f"{name}{field}": None for field in ("price_kind", "percent_off")}
        row = _saved(person, **{f"{name}seats": "2"}, **gone)
        assert _autosave(signed_in(person), _post(person, [row], initial=1)).status_code == 200
        rule.refresh_from_db()
        assert (rule.seats, rule.terms) == (2, HALF)

    def it_survives_open_all_hours_to_for_another_kind():
        person, _name, orientation_type = _paid_orientor()
        rule = _hours_at(person, orientation_type, HALF, start_time=time(10), end_time=time(12))
        tours = kinds(person, gives_tours=True, owners=held_owners(person))[0]
        with transaction.atomic():
            open_all(person, tours, defaults=FacilityTourSettings.load())
        rule.refresh_from_db()
        assert rule.hours.tour_hours.exists()
        assert rule.terms == HALF
