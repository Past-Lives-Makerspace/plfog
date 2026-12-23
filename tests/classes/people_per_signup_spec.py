"""How many people one sign-up covers (#1842 part 1).

Set on both composers and the live edit page, said to buyers at 2 or more and never at 1, and never
part of the price or the seat count. The API's side is in ``tests/api/``.
"""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.composer import step_for_field
from classes.emails import (
    send_gift_emails,
    send_payment_link_email,
    send_registration_confirmation,
    send_waitlist_promoted,
)
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.forms import ClassOfferingForm, TeachClassOfferingForm, TeachPublishedClassForm
from classes.models import ClassOffering, Registration, RegistrationGift
from classes.spec.live_edit import live_facts
from tests.classes.seat_orders import CHECKOUT, checkout_session, order, paid_class, seats_on

pytestmark = pytest.mark.django_db

NOTE = "Each spot is for 2 people"
SEAT_NOTE = "1 seat covers 2 people"


def _another_date(of: ClassOffering, **overrides: Any) -> ClassOffering:
    """A second live date of the same class, two weeks out."""
    run: ClassOffering = ClassOfferingFactory(
        title=of.title,
        slug=f"{of.slug}-later",
        category=of.category,
        class_record=of.class_record,
        status=ClassOffering.Status.PUBLISHED,
        **overrides,
    )
    starts = timezone.now() + timedelta(days=14)
    ClassSessionFactory(class_offering=run, starts_at=starts, ends_at=starts + timedelta(hours=3))
    return run


def _composer_data(**overrides: str) -> dict[str, Any]:
    return {
        "title": "Forge Night",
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
def composer_form(request: pytest.FixtureRequest) -> type[TeachClassOfferingForm] | type[ClassOfferingForm]:
    return request.param


def describe_setting_it():
    def it_sits_on_step_3_with_capacity():
        assert step_for_field("people_per_signup") == step_for_field("capacity")

    def it_starts_at_one_and_saves_from_the_composer(composer_form):
        assert composer_form()["people_per_signup"].value() == 1
        form = composer_form(data=_composer_data(people_per_signup="2"))
        assert form.is_valid(), form.errors
        assert form.save().people_per_signup == 2

    def it_reads_an_emptied_box_as_one(composer_form):
        offering = ClassOfferingFactory(people_per_signup=2)
        form = composer_form(data=_composer_data(people_per_signup=""), instance=offering)
        assert form.is_valid(), form.errors
        assert form.save().people_per_signup == 1

    def it_keeps_the_saved_number_when_the_post_has_no_box(composer_form):
        offering = ClassOfferingFactory(people_per_signup=2)
        form = composer_form(data=_composer_data(), instance=offering)
        assert form.is_valid(), form.errors
        assert form.save().people_per_signup == 2

    def it_refuses_zero_on_the_field(composer_form):
        form = composer_form(data=_composer_data(people_per_signup="0"))
        assert not form.is_valid()
        assert form.errors["people_per_signup"] == ["Ensure this value is greater than or equal to 1."]

    def it_shows_in_the_composer_for_a_flexible_class_too(client: Client):
        user = UserFactory()
        InstructorFactory(user=user)
        client.force_login(user)
        html = client.get(reverse("classes:teach_class_create")).content.decode()
        # Past the block a flexible class hides, so both kinds of class have it.
        assert html.count('name="people_per_signup"') == 1
        assert html.index('data-seats-block="flexible"') < html.index('name="people_per_signup"')

    @pytest.mark.parametrize("model", ClassOffering.SchedulingModel.values)
    def it_saves_from_the_live_edit_page_once_on_it(client: Client, model: str):
        user = UserFactory()
        offering = paid_class(instructor=InstructorFactory(user=user), scheduling_model=model)
        client.force_login(user)
        html = client.get(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk})).content.decode()
        assert html.count('name="people_per_signup"') == 1

        data = {**live_facts(offering), "description": "A hands-on class.", "people_per_signup": "2"}
        form = TeachPublishedClassForm(data=data, instance=offering, can_edit_dates=True)
        assert form.is_valid(), form.errors
        form.save()
        offering.refresh_from_db()
        assert offering.people_per_signup == 2


def describe_the_copies():
    @pytest.mark.parametrize("copy", ["duplicate", "duplicate_as_new_run"])
    def it_comes_across(copy: str):
        offering = ClassOfferingFactory(people_per_signup=2)
        source_pk = offering.pk
        made = getattr(offering, copy)()
        made.refresh_from_db()
        assert made.pk != source_pk
        assert made.people_per_signup == 2


def describe_what_buyers_read():
    def _pages(client: Client, offering: ClassOffering) -> list[str]:
        paths = [reverse("classes:public_list"), offering.public_path]
        return [client.get(path).content.decode() for path in paths]

    def it_says_it_once_on_the_card_and_the_class_page(client: Client):
        for page in _pages(client, paid_class(people_per_signup=2)):
            assert page.count(NOTE) == 1

    def it_says_the_classs_own_number(client: Client):
        for page in _pages(client, paid_class(people_per_signup=4)):
            assert "Each spot is for 4 people" in page

    def it_says_nothing_at_one(client: Client):
        for page in _pages(client, paid_class()):
            assert "Each spot is for" not in page

    @pytest.mark.parametrize("counter", [True, False])
    def it_says_it_once_on_register_as_seats(client: Client, counter: bool):
        if counter:
            seats_on()
        page = client.get(paid_class(people_per_signup=2, capacity=2).register_path).content.decode()
        assert page.count(SEAT_NOTE) == 1
        assert "Each spot is for" not in page
        assert "Only 2 seats left" in page
        assert ("data-seats-shared" in page) is counter
        assert "Add Another Person" not in page

    def it_puts_it_at_the_seats_counter(client: Client):
        seats_on()
        page = client.get(paid_class(people_per_signup=4).register_path).content.decode()
        counter = page[page.index('class="pl-seats-count"') : page.index("pl-seats-count__left")]
        assert "1 seat covers 4 people" in counter
        assert "The people sharing their seat do not need a row." in page
        assert "Add Another Seat" in page

    def it_leaves_register_as_it_was_at_one(client: Client):
        seats_on()
        page = client.get(paid_class(capacity=2).register_path).content.decode()
        assert "seat covers" not in page and "data-seats-shared" not in page
        assert "Only 2 spots left" in page and "Add Another Person" in page

    def it_says_it_on_the_waitlist_form(client: Client):
        offering = paid_class(people_per_signup=2, capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        assert SEAT_NOTE in client.get(f"{offering.register_path}?waitlist=1").content.decode()

    def it_says_it_on_each_date(client: Client):
        first = paid_class(people_per_signup=2)
        _another_date(first, people_per_signup=2)
        html = client.get(first.public_path).content.decode()
        assert html.count(f'cp-detail__other-date-people">{NOTE}<') == 2
        assert client.get(reverse("classes:public_list")).content.decode().count(NOTE) == 1

    def it_keeps_each_date_to_its_own_number_and_the_card_quiet_when_they_differ(client: Client):
        first = paid_class(people_per_signup=2)
        second = _another_date(first)
        html = client.get(first.public_path).content.decode()
        row = html[html.index(f'id="date-{second.pk}"') :]
        assert html.count(f'cp-detail__other-date-people">{NOTE}<') == 1
        assert "Each spot is for" not in row[: row.index("</li>")]
        assert "Each spot is for" not in client.get(reverse("classes:public_list")).content.decode()


def describe_the_emails():
    def _bodies() -> list[str]:
        message = mail.outbox[-1]
        return [message.body, message.alternatives[0][0]]  # type: ignore[attr-defined]

    @pytest.mark.parametrize(("people", "times"), [(2, 1), (1, 0)])
    def it_says_it_in_the_confirmation(people: int, times: int):
        offering = paid_class(people_per_signup=people)
        send_registration_confirmation(
            RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        )
        assert [body.count("Each spot is for") for body in _bodies()] == [times, times]

    @pytest.mark.parametrize("send", [send_waitlist_promoted, partial(send_payment_link_email, actor=None)])
    @pytest.mark.parametrize(("people", "times"), [(2, 1), (1, 0)])
    def it_says_it_when_staff_add_someone_from_the_waitlist(people: int, times: int, send: Any):
        send(
            RegistrationFactory(
                class_offering=paid_class(people_per_signup=people),
                status=Registration.Status.CONFIRMED,
                payment_due_cents=4500,
            )
        )
        assert [body.count("Each spot is for") for body in _bodies()] == [times, times]

    @pytest.mark.parametrize(("people", "times"), [(2, 1), (1, 0)])
    def it_says_it_in_a_paid_gifts_email(people: int, times: int):
        seat = RegistrationFactory(
            class_offering=paid_class(people_per_signup=people), status=Registration.Status.CONFIRMED
        )
        RegistrationGift.objects.create(
            registration=seat, buyer_first_name="Kristen", buyer_last_name="Alvarez", buyer_email="k@example.com"
        )
        send_gift_emails(seat)
        assert [body.count("Each spot is for") for body in _bodies()] == [times, times]

    @pytest.mark.parametrize(("people", "times"), [(2, 1), (1, 0)])
    def it_says_it_in_a_free_gifted_seats_email(people: int, times: int, django_capture_on_commit_callbacks: Any):
        giver = InstructorFactory(user=UserFactory())
        offering = paid_class(people_per_signup=people, instructor=giver)
        with django_capture_on_commit_callbacks(execute=True):
            offering.gift_seat("rosa@example.com", giver=giver)
        gifted = next(message for message in mail.outbox if message.to == ["rosa@example.com"])
        bodies = [gifted.body, gifted.alternatives[0][0]]  # type: ignore[attr-defined]
        assert [body.count("Each spot is for") for body in bodies] == [times, times]


def describe_the_eventbrite_ticket():
    def it_names_how_many_people_it_is_for():
        assert ClassOfferingFactory.build(people_per_signup=2).ticket_name == "Ticket for 2 people"
        series = ClassOfferingFactory.build(
            people_per_signup=2, scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE
        )
        assert series.ticket_name == "Series ticket for 2 people"

    def it_stays_ticket_at_one():
        assert ClassOfferingFactory.build().ticket_name == "Ticket"


def describe_the_money_and_the_seats():
    def it_charges_one_price_and_takes_one_seat(client: Client):
        offering = paid_class(people_per_signup=2, price_cents=4500, capacity=6)
        data = {key: value for key, value in order("me").items() if not key.startswith("seat-")}
        with patch(CHECKOUT, return_value=checkout_session()) as checkout:
            response = client.post(offering.register_path, data)
        assert response.status_code == 302, response.content
        assert checkout.call_args.kwargs["amount_cents"] == 4500
        assert ClassOffering.objects.get(pk=offering.pk).spots_remaining == 5
