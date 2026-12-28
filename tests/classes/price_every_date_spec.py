"""A live class's price asks which dates get it, and the class page prices each date when they differ (#1898)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassSessionFactory, InstructorFactory, RegistrationFactory, UserFactory
from classes.forms import PRICE_SCOPE_REQUIRED, ClassOfferingForm, TeachPublishedClassForm
from classes.models import ClassOffering, Registration
from classes.spec.live_edit import live_facts
from tests.classes.seat_orders import paid_class

pytestmark = pytest.mark.django_db

Status = ClassOffering.Status
ONE, ALL = TeachPublishedClassForm.ONE_DATE, TeachPublishedClassForm.ALL_DATES


def _another_date(offering: ClassOffering, *, days: int = 21, **fields: Any) -> ClassOffering:
    """Another date of ``offering``'s class, as Run it again makes one, live unless ``fields`` say otherwise."""
    run = ClassOffering.objects.get(pk=offering.pk).duplicate_as_new_run()
    starts = timezone.now() + timedelta(days=days)
    ClassSessionFactory(class_offering=run, starts_at=starts, ends_at=starts + timedelta(hours=3))
    ClassOffering.objects.filter(pk=run.pk).update(**{"status": Status.PUBLISHED, **fields})
    return ClassOffering.objects.get(pk=run.pk)


def _form(offering: ClassOffering, **posted: str) -> TeachPublishedClassForm:
    """The live edit form as the class's own instructor posts it."""
    return TeachPublishedClassForm(
        live_facts(offering, **posted),
        instance=ClassOffering.objects.get(pk=offering.pk),
        teaching_member=offering.instructor_list[0],
    )


def _price(offering: ClassOffering) -> int:
    return ClassOffering.objects.get(pk=offering.pk).price_cents


def _saved(offering: ClassOffering, **posted: str) -> None:
    form = _form(offering, **posted)
    assert form.is_valid(), form.errors
    form.save()


def describe_the_question():
    def it_names_the_other_dates_and_what_each_costs():
        offering = paid_class(price_cents=18500)
        other = _another_date(offering, price_cents=23500)
        form = _form(offering)
        assert [(run.pk, run.price_cents) for run in form.price_dates] == [(other.pk, 23500)]

    def it_is_not_asked_on_a_class_with_one_date():
        assert "price_scope" not in _form(paid_class()).fields

    def it_is_not_asked_before_the_class_is_live():
        offering = paid_class()
        _another_date(offering)
        draft = _another_date(offering, status=Status.DRAFT)
        assert "price_scope" not in ClassOfferingForm(instance=draft).fields

    def it_is_not_asked_on_a_new_class():
        assert "price_scope" not in ClassOfferingForm().fields

    def it_refuses_a_new_price_with_no_answer():
        offering = paid_class(price_cents=18500)
        _another_date(offering)
        assert _form(offering, price_cents="235.00").errors == {"price_scope": [PRICE_SCOPE_REQUIRED]}

    def it_needs_no_answer_when_the_price_stays():
        offering = paid_class(price_cents=18500)
        other = _another_date(offering, price_cents=23500)
        _saved(offering, title=offering.title)
        assert (_price(offering), _price(other)) == (18500, 23500)

    def it_leaves_a_refused_price_to_the_price_box():
        offering = paid_class()
        _another_date(offering)
        assert list(_form(offering, price_cents="").errors) == ["price_cents"]


def describe_the_answer():
    def it_changes_just_this_date():
        offering = paid_class(price_cents=18500)
        other = _another_date(offering)
        _saved(offering, price_cents="235.00", price_scope=ONE)
        assert (_price(offering), _price(other)) == (23500, 18500)

    def it_changes_every_upcoming_date():
        offering = paid_class(price_cents=18500)
        others = [_another_date(offering, days=days) for days in (14, 30)]
        _saved(offering, price_cents="235.00", price_scope=ALL)
        assert [_price(run) for run in (offering, *others)] == [23500] * 3

    def it_ignores_an_answer_when_the_price_stays():
        offering = paid_class(price_cents=18500)
        other = _another_date(offering, price_cents=23500)
        _saved(offering, price_scope=ALL)
        assert _price(other) == 23500

    @pytest.mark.parametrize(
        ("days", "fields"),
        [
            (-3, {}),
            (21, {"status": Status.DRAFT}),
            (21, {"status": Status.CANCELLED}),
            (21, {"is_private": True}),
        ],
        ids=["past", "draft", "cancelled", "private"],
    )
    def it_leaves_alone_a_date_nobody_can_book(days: int, fields: dict[str, Any]):
        offering = paid_class(price_cents=18500)
        _another_date(offering)
        kept = _another_date(offering, days=days, **fields)
        _saved(offering, price_cents="235.00", price_scope=ALL)
        assert _price(kept) == 18500

    def it_leaves_a_date_someone_else_teaches_alone():
        offering = paid_class(price_cents=18500)
        mine, theirs = _another_date(offering), _another_date(offering, days=30)
        theirs.instructor_rows.all().delete()
        theirs.instructor_rows.create(member=InstructorFactory())
        form = _form(offering, price_cents="235.00", price_scope=ALL)
        assert [run.pk for run in form.price_dates] == [mine.pk]
        assert form.fields["price_scope"].choices[1] == (ALL, "All upcoming dates listed above")
        assert form.is_valid(), form.errors
        form.save()
        assert (_price(mine), _price(theirs)) == (23500, 18500)

    def it_asks_nothing_when_someone_else_teaches_every_other_date():
        offering = paid_class(price_cents=18500)
        theirs = _another_date(offering)
        theirs.instructor_rows.all().delete()
        assert "price_scope" not in _form(offering).fields

    def it_leaves_another_class_alone():
        offering, stranger = paid_class(price_cents=18500), paid_class(title="Raku Firing", price_cents=18500)
        _another_date(offering)
        _saved(offering, price_cents="235.00", price_scope=ALL)
        assert _price(stranger) == 18500

    def it_never_changes_what_someone_paid():
        offering = paid_class(price_cents=18500)
        other = _another_date(offering)
        paid = RegistrationFactory(class_offering=other, status=Registration.Status.CONFIRMED, amount_paid_cents=18500)
        _saved(offering, price_cents="235.00", price_scope=ALL)
        paid.refresh_from_db()
        assert paid.amount_paid_cents == 18500

    def it_queues_a_listed_date_to_send_eventbrite_its_price():
        offering = paid_class(price_cents=18500)
        sync = ClassOffering.EventbriteSyncState
        listed = {"eventbrite_sync_state": sync.LISTED, "eventbrite_rules_agreed_at": timezone.now()}
        moved = _another_date(offering, **listed)
        already = _another_date(offering, days=30, price_cents=23500, **listed)
        _saved(offering, price_cents="235.00", price_scope=ALL)
        states = [ClassOffering.objects.get(pk=run.pk).eventbrite_sync_state for run in (moved, already)]
        assert states == [sync.PENDING, sync.LISTED]


def describe_a_sale_on_another_date():
    def _on_sale(offering: ClassOffering) -> ClassOffering:
        return _another_date(
            offering, sale_enabled=True, sale_kind=ClassOffering.SaleKind.FIXED, sale_amount_cents=8000
        )

    def it_refuses_a_price_that_sale_would_bring_to_nothing():
        offering = paid_class(price_cents=18500)
        run = _on_sale(offering)
        errors = _form(offering, price_cents="50.00", price_scope=ALL).errors
        assert list(errors) == ["price_scope"]
        assert f"The {run.short_dates} date is on sale for {run.sale_savings_display}." in errors["price_scope"][0]

    def it_takes_a_price_the_sale_suits():
        offering = paid_class(price_cents=18500)
        run = _on_sale(offering)
        _saved(offering, price_cents="235.00", price_scope=ALL)
        assert _price(run) == 23500


def describe_the_edit_pages():
    def it_asks_the_instructor(client: Client):
        user = UserFactory()
        offering = paid_class(instructor=InstructorFactory(user=user), price_cents=18500)
        other = _another_date(offering, price_cents=23500)
        client.force_login(user)
        html = client.get(reverse("classes:teach_class_edit", args=[offering.pk])).content.decode()
        assert f"<li>{other.short_dates}: <strong>$235</strong></li>" in html
        assert html.count('name="price_scope"') == 2
        assert "checked" not in html.split("data-price-scope", 1)[1].split("</div>", 1)[0]

    def it_asks_an_admin_on_the_composer(admin_client: Client):
        offering = paid_class(price_cents=18500)
        other = _another_date(offering, price_cents=23500)
        html = admin_client.get(reverse("classes:teach_class_edit", args=[offering.pk])).content.decode()
        assert f"<li>{other.short_dates}: <strong>$235</strong></li>" in html
        assert html.count('name="price_scope"') == 2

    def it_shows_no_question_for_one_date(admin_client: Client):
        html = admin_client.get(reverse("classes:teach_class_edit", args=[paid_class().pk])).content.decode()
        assert 'name="price_scope"' not in html
        assert "data-price-dates" not in html

    def it_calls_a_flexible_date_flexible():
        offering = paid_class(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        assert offering.short_dates == "Flexible"


def describe_the_authoring_api():
    def _reprice(client: Client, offering: ClassOffering) -> None:
        from rest_framework.authtoken.models import Token

        admin = get_user_model().objects.create_superuser("api-admin", "api-admin@example.com", "pw")
        response = client.patch(
            f"/api/v1/classes/manage/{offering.pk}/",
            json.dumps({"price_cents": 23500}),
            content_type="application/json",
            headers={"authorization": f"Token {Token.objects.create(user=admin).key}"},
        )
        assert response.status_code == 200, response.content

    def it_reprices_the_one_class_it_names(client: Client):
        offering = paid_class(price_cents=18500)
        other = _another_date(offering)
        _reprice(client, offering)
        assert (_price(offering), _price(other)) == (23500, 18500)

    def it_reprices_a_class_with_one_date(client: Client):
        offering = paid_class(price_cents=18500)
        _reprice(client, offering)
        assert _price(offering) == 23500


def describe_the_public_page():
    def _page(client: Client, offering: ClassOffering) -> str:
        return client.get(offering.public_path, follow=True).content.decode()

    def it_prices_each_date_when_they_differ(client: Client):
        offering = paid_class(price_cents=23500)
        _another_date(offering, price_cents=18500)
        html = _page(client, offering)
        assert [part.split("<", 1)[0] for part in html.split("data-date-price>")[1:]] == ["$235", "$185"]

    def it_shows_a_date_at_its_sale_price(client: Client):
        offering = paid_class(price_cents=20000)
        _another_date(offering, sale_enabled=True, sale_kind=ClassOffering.SaleKind.PERCENT, sale_percent=50)
        html = _page(client, offering)
        assert [part.split("<", 1)[0] for part in html.split("data-date-price>")[1:]] == ["$200", "$100"]

    def it_leaves_the_prices_out_when_they_match(client: Client):
        offering = paid_class()
        _another_date(offering)
        html = _page(client, offering)
        assert 'id="upcoming-dates"' in html
        assert "data-date-price" not in html
