"""Setting up price options (#1842 part 2): the editor on the three class forms, its refusals, and what copies.

What buyers do with them is in ``price_options_register_spec.py``; the API's side is in ``tests/api/``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.composer import step_for_field
from classes.factories import CategoryFactory, ClassOfferingFactory, InstructorFactory
from classes.forms import (
    PRICE_FLOOR_MESSAGE,
    PRICE_OPTIONS_CHECK,
    PRICE_OPTIONS_UNREADABLE,
    ClassOfferingForm,
    ClassSaleForm,
    TeachClassOfferingForm,
    TeachPublishedClassForm,
)
from classes.models import ClassOffering, ClassPriceOption
from classes.pricing import EVENTBRITE_REFUSAL, EVENTBRITE_REFUSAL_ON_COMPOSER
from classes.spec.live_edit import live_facts
from core.integrations.eventbrite import EventbriteClient
from tests.classes.price_options import add_option, instructor_of, options_class, rows, signup
from tests.classes.seat_orders import paid_class

pytestmark = pytest.mark.django_db


def _composer_data(**overrides: Any) -> dict[str, Any]:
    return {
        "title": "Paint and Frame",
        "category": str(CategoryFactory().pk),
        "instructors": [str(InstructorFactory().pk)],
        "description": "Hands-on intro.",
        "price_cents": "100.00",
        "capacity": "6",
        "scheduling_model": ClassOffering.SchedulingModel.FIXED,
        "scheduling_type": ClassOffering.SchedulingType.SINGLE_SESSION,
        **overrides,
    }


@pytest.fixture(params=[TeachClassOfferingForm, ClassOfferingForm], ids=["teach", "admin"])
def composer_form(request: pytest.FixtureRequest) -> Any:
    return request.param


def _live_form(offering: ClassOffering, **posted: str) -> TeachPublishedClassForm:
    return TeachPublishedClassForm(live_facts(offering, **posted), instance=ClassOffering.objects.get(pk=offering.pk))


def describe_the_editor():
    def it_sits_on_step_3_with_the_people_per_signup():
        for name in ("price_options", "standard_option_name", "standard_option_included"):
            assert step_for_field(name) == step_for_field("people_per_signup")

    def it_saves_new_options_in_order_from_a_new_class(composer_form):
        posted = rows({}, {"name": "Oak frame", "price": "120", "people": 1, "included": "One canvas"})
        form = composer_form(data=_composer_data(price_options=posted, standard_option_name="Pine frame"))
        assert form.is_valid(), form.errors
        offering = form.save()
        assert [(c.name, c.price_cents, c.people, c.included) for c in offering.price_choices] == [
            ("Pine frame", 10000, 1, ""),
            ("Walnut frame", 15000, 2, ""),
            ("Oak frame", 12000, 1, "One canvas"),
        ]

    def it_edits_and_takes_off_sale_without_deleting_the_row():
        offering, walnut = options_class()
        oak = add_option(offering, name="Oak frame", sort_order=1)
        form = _live_form(
            offering, price_options=rows({"id": walnut.pk, "price": "160"}, {"id": oak.pk, "removed": True})
        )
        assert form.is_valid(), form.errors
        saved = form.save()
        assert [option.name for option in saved.live_price_options] == ["Walnut frame"]
        walnut.refresh_from_db()
        oak.refresh_from_db()
        assert walnut.price_cents == 16000
        assert oak.removed_at is not None

    def it_leaves_an_option_the_page_never_had_alone():
        offering, walnut = options_class()
        form = _live_form(offering, price_options="[]")
        assert form.is_valid(), form.errors
        form.save()
        assert ClassPriceOption.objects.get(pk=walnut.pk).removed_at is None

    def it_changes_nothing_when_the_post_has_no_editor():
        offering, walnut = options_class()
        form = _live_form(offering)
        assert form.is_valid(), form.errors
        saved = form.save()
        assert saved.standard_option_name == "Pine frame"
        assert [option.pk for option in saved.live_price_options] == [walnut.pk]

    def it_passes_over_a_removal_someone_else_already_saved():
        offering, walnut = options_class()
        ClassPriceOption.objects.filter(pk=walnut.pk).update(removed_at=timezone.now())
        form = _live_form(offering, price_options=rows({"id": walnut.pk, "removed": True}, {"removed": True}))
        assert form.is_valid(), form.errors
        assert not form.save().has_price_options

    def it_redraws_every_row_as_typed_with_its_errors(composer_form):
        form = composer_form(data=_composer_data(price_options=rows({"name": "", "price": "0.50", "people": 0})))
        assert not form.is_valid()
        assert form.errors["price_options"] == [PRICE_OPTIONS_CHECK]
        [row] = form.price_options_state()["rows"]
        assert row["price"] == "0.50"
        assert row["errors"] == {
            "name": ["Give this option a name."],
            "price": [PRICE_FLOOR_MESSAGE],
            "people": ["An option covers at least 1 person."],
        }

    @pytest.mark.parametrize("posted", ["{nope", '{"a": 1}', "[1]", '[{"id": 999999, "name": "x"}]'])
    def it_refuses_what_the_editor_never_writes(composer_form, posted):
        form = composer_form(data=_composer_data(price_options=posted))
        assert not form.is_valid()
        assert form.errors["price_options"] == [PRICE_OPTIONS_UNREADABLE]

    def it_draws_on_the_composer_and_the_live_edit_page(client: Client):
        offering, _walnut = instructor_of(client)
        live = client.get(reverse("classes:teach_class_edit", args=[offering.pk])).content.decode()
        new = client.get(reverse("classes:teach_class_create")).content.decode()
        for html in (live, new):
            assert html.count('name="price_options"') == 1
            assert "data-price-options-rule" in html
        assert '"name": "Walnut frame"' in live


def describe_capacity_that_counts_people():
    def it_refuses_an_option_bigger_than_the_class(composer_form):
        form = composer_form(data=_composer_data(capacity="1", price_options=rows({})))
        assert not form.is_valid()
        assert form.price_options_state()["rows"][0]["errors"] == {"people": ["This class holds 1 person."]}

    def it_refuses_a_class_price_bigger_than_the_class(composer_form):
        form = composer_form(data=_composer_data(capacity="2", people_per_signup="3", price_options=rows({})))
        assert not form.is_valid()
        assert form.errors["people_per_signup"] == ["This class holds 2 people."]

    def it_has_no_limit_on_a_flexible_class(composer_form):
        data = _composer_data(scheduling_model="flexible", capacity="1", price_options=rows({}))
        form = composer_form(data=data)
        assert form.is_valid(), form.errors

    def it_turns_earlier_signups_into_the_people_they_cover():
        offering = paid_class(capacity=6, people_per_signup=2)
        signup(offering)
        assert offering.seats_taken == 1
        form = _live_form(offering, people_per_signup="2", price_options=rows({}))
        assert form.is_valid(), form.errors
        saved = form.save()
        assert saved.seats_taken == 2
        assert saved.spots_remaining == 4

    def it_refuses_first_options_that_would_leave_people_without_a_place():
        offering = paid_class(capacity=3, people_per_signup=2)
        signup(offering)
        signup(offering)
        form = _live_form(offering, people_per_signup="2", price_options=rows({}))
        assert not form.is_valid()
        assert form.errors["capacity"] == [
            "With price options, capacity counts people, and 4 people already have a place. Set it to 4 or more."
        ]

    def it_keeps_capacity_over_the_people_booked():
        offering, walnut = options_class(capacity=4)
        signup(offering, walnut)
        signup(offering, walnut)
        form = _live_form(offering, capacity="3")
        assert not form.is_valid()
        assert form.errors["capacity"] == ["4 people already hold a seat, so capacity cannot go below 4."]


def describe_a_sale():
    def it_works_on_every_option():
        offering, _walnut = options_class(sale_enabled=True, sale_kind="percent", sale_percent=20)
        assert [c.sale_price_cents for c in offering.price_choices] == [8000, 12000]
        assert offering.price_label == "From $100"
        assert offering.sale_price_label == "From $80"

    def it_may_not_take_the_cheapest_option_to_nothing():
        offering, _walnut = options_class()
        add_option(offering, name="Unframed", price_cents=2000, people=1)
        form = ClassSaleForm({"sale_kind": "fixed", "sale_amount_cents": "20.00"}, instance=offering)
        assert not form.is_valid()
        assert form.errors["sale_amount_cents"] == ["The amount off must be less than the lowest price option, $20."]

    @pytest.mark.parametrize(
        "sale",
        [{"sale_kind": "fixed", "sale_amount_cents": 2000}, {"sale_kind": "percent", "sale_percent": 99}],
        ids=["fixed", "percent"],
    )
    def it_refuses_an_option_priced_under_the_sale_running_now(sale):
        offering, walnut = options_class(sale_enabled=True, **sale)
        form = _live_form(offering, price_options=rows({"id": walnut.pk, "price": "20"}))
        assert not form.is_valid()
        [message] = form.price_options_state()["rows"][0]["errors"]["price"]
        assert message.startswith("Too low for the sale running now")


def describe_eventbrite():
    @pytest.fixture(autouse=True)
    def eventbrite_on():
        with patch.object(EventbriteClient, "from_settings") as client:
            client.return_value.enabled = True
            yield

    def it_refuses_options_on_a_class_going_to_eventbrite(composer_form):
        form = composer_form(data=_composer_data(eventbrite_enabled="on", price_options=rows({})))
        assert not form.is_valid()
        assert form.errors["eventbrite_enabled"] == [EVENTBRITE_REFUSAL_ON_COMPOSER]

    def it_refuses_eventbrite_on_a_draft_that_has_options(composer_form):
        offering, _walnut = options_class()
        ClassOffering.objects.filter(pk=offering.pk).update(status="draft")
        offering.refresh_from_db()
        form = composer_form(data=_composer_data(eventbrite_enabled="on"), instance=offering)
        assert not form.is_valid()
        assert form.errors["eventbrite_enabled"] == [EVENTBRITE_REFUSAL_ON_COMPOSER]

    @pytest.mark.parametrize(
        "listing",
        [{"eventbrite_enabled": True}, {"eventbrite_event_id": "9", "eventbrite_sync_state": "listed"}],
        ids=["switched_on", "still_listed"],
    )
    def it_refuses_options_on_a_live_class_that_is_on_eventbrite(listing):
        offering = paid_class(**listing)
        form = _live_form(offering, price_options=rows({}))
        assert not form.is_valid()
        assert form.errors["price_options"] == [EVENTBRITE_REFUSAL]
        assert not ClassPriceOption.objects.exists()

    def it_takes_options_once_the_listing_has_ended():
        offering = paid_class(eventbrite_event_id="9", eventbrite_sync_state="ended")
        assert _live_form(offering, price_options=rows({})).is_valid()

    def it_refuses_options_on_a_draft_whose_listing_still_stands(composer_form):
        offering = paid_class(status="draft", eventbrite_event_id="9", eventbrite_sync_state="failed")
        form = composer_form(data=_composer_data(price_options=rows({})), instance=offering)
        assert not form.is_valid()
        assert form.errors["price_options"] == [EVENTBRITE_REFUSAL]

    def it_takes_options_once_an_older_drafts_box_is_unticked(composer_form):
        offering = paid_class(status="draft", eventbrite_enabled=True)
        form = composer_form(data=_composer_data(price_options=rows({})), instance=offering)
        assert form.is_valid(), form.errors
        assert form.cleaned_data["eventbrite_enabled"] is False

    def it_refuses_submit_on_the_eventbrite_tab_and_says_why(client: Client):
        offering, _walnut = instructor_of(client)
        tab = client.get(reverse("classes:teach_class_eventbrite", args=[offering.pk])).content.decode()
        assert "data-eventbrite-options" in tab
        assert "data-eventbrite-fees" not in tab
        response = client.post(reverse("classes:teach_class_eventbrite_submit", args=[offering.pk]), follow=True)
        assert EVENTBRITE_REFUSAL in [str(message) for message in response.context["messages"]]
        offering.refresh_from_db()
        assert not offering.eventbrite_enabled

    def it_never_lists_a_class_with_options_even_if_both_were_saved():
        offering, _walnut = options_class()
        offering.eventbrite_enabled = True
        assert not offering.wants_eventbrite_listing


def describe_copies():
    @pytest.mark.parametrize("copy", ["duplicate", "duplicate_as_new_run"])
    def it_carries_the_options_still_offered(copy):
        offering, walnut = options_class()
        add_option(offering, name="Retired frame", removed_at=timezone.now())
        original = [c.name for c in offering.price_choices]
        clone = getattr(ClassOffering.objects.prefetch_related("price_options").get(pk=offering.pk), copy)()
        assert [c.name for c in clone.price_choices] == original == ["Pine frame", "Walnut frame"]
        assert clone.price_options.get().pk != walnut.pk


def describe_a_class_with_one_price():
    def it_reads_as_it_always_has():
        offering = ClassOfferingFactory(price_cents=9500)
        assert offering.price_choices == []
        assert offering.price_label == offering.sale_price_label == "$95"
        assert offering.fewest_places == 1

    def it_names_the_class_price_standard_until_someone_names_it():
        offering = ClassOfferingFactory(price_cents=15000)
        option = add_option(offering)
        assert offering.price_choices[0].name == "Standard"
        assert offering.price_label == "$150"  # same price both ways, so no From
        assert str(option) == f"Walnut frame (class {offering.pk})"
