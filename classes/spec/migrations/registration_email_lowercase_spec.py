"""Data-migration spec for classes 0114 (#421): registration emails lowercased, collisions kept.

Rows are written against the 0113 state with the historical model, which has none of
``Registration.save``'s lowercasing, so a capitalised address can be stored the way production
holds its legacy rows. The classes are built with the ordinary factory at head first.
"""

from __future__ import annotations

from itertools import count
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from classes.factories import ClassOfferingFactory
from classes.spec.migrations._head import migrate_all_to_head

pytestmark = pytest.mark.django_db(transaction=True)

_APP = "classes"
_BEFORE = "0113_class_offering_space_open"
_AFTER = "0114_registration_email_lowercase"
_ORDER_NUMBERS = count(1)


def _migrate(target: str) -> Any:
    """Migrate the classes app to ``target`` and return that state's historical apps."""
    executor = MigrationExecutor(connection)
    executor.migrate([(_APP, target)])
    return executor.loader.project_state([(_APP, target)]).apps


def _seat(
    apps: Any,
    offering_id: int,
    email: str,
    *,
    status: str = "confirmed",
    paid: int = 0,
    payment_id: str = "",
) -> int:
    """Write one registration with the historical model, address exactly as given; return its pk."""
    number = next(_ORDER_NUMBERS)
    row = apps.get_model(_APP, "Registration").objects.create(
        class_offering_id=offering_id,
        first_name="Sam",
        last_name="Smith",
        email=email,
        status=status,
        amount_paid_cents=paid,
        stripe_payment_id=payment_id,
        self_serve_token=f"token-0114-{number}",
        order_number=f"PL-{number:04d}-26",
    )
    return row.pk


def _paid(apps: Any, offering_id: int, email: str, payment_id: str) -> int:
    return _seat(apps, offering_id, email, paid=10000, payment_id=payment_id)


def _row(apps: Any, pk: int) -> Any:
    return apps.get_model(_APP, "Registration").objects.get(pk=pk)


def describe_migration_0114_registration_email_lowercase():
    def it_leaves_both_rows_of_each_paid_case_variant_pair_untouched(capsys: pytest.CaptureFixture[str]):
        first, second = ClassOfferingFactory(slug="pair-one"), ClassOfferingFactory(slug="pair-two")
        try:
            apps = _migrate(_BEFORE)
            pairs = [
                _paid(apps, first.pk, "sam@example.com", "pi_a1"),
                _paid(apps, first.pk, "Sam@Example.com", "pi_a2"),
                _paid(apps, second.pk, "Ada@Example.com", "pi_b1"),
                _paid(apps, second.pk, "ADA@example.com", "pi_b2"),
            ]
            before = {pk: _row(apps, pk) for pk in pairs}

            apps = _migrate(_AFTER)

            for pk, was in before.items():
                now = _row(apps, pk)
                assert (now.email, now.status, now.amount_paid_cents, now.stripe_payment_id) == (
                    was.email,
                    was.status,
                    was.amount_paid_cents,
                    was.stripe_payment_id,
                )
            out = capsys.readouterr().out
            assert f"class {first.pk}: regs {pairs[0]}, {pairs[1]}" in out
            assert f"class {second.pk}: regs {pairs[2]}, {pairs[3]}" in out
        finally:
            migrate_all_to_head()

    def it_lowercases_a_capitalised_address_with_no_twin_in_its_class(capsys: pytest.CaptureFixture[str]):
        offering = ClassOfferingFactory(slug="clean-row")
        try:
            apps = _migrate(_BEFORE)
            pk = _paid(apps, offering.pk, "Lee@Example.COM", "pi_c1")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == "lee@example.com"
            assert capsys.readouterr().out == ""
        finally:
            migrate_all_to_head()

    def it_lowercases_a_row_whose_only_twin_no_longer_holds_a_seat():
        offering = ClassOfferingFactory(slug="cancelled-twin")
        try:
            apps = _migrate(_BEFORE)
            _seat(apps, offering.pk, "kim@example.com", status="cancelled")
            pk = _seat(apps, offering.pk, "Kim@Example.com")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == "kim@example.com"
        finally:
            migrate_all_to_head()

    def it_lowercases_the_same_address_in_another_class():
        first, second = ClassOfferingFactory(slug="class-a"), ClassOfferingFactory(slug="class-b")
        try:
            apps = _migrate(_BEFORE)
            _seat(apps, first.pk, "jo@example.com")
            pk = _seat(apps, second.pk, "Jo@Example.com")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == "jo@example.com"
        finally:
            migrate_all_to_head()

    def it_normalizes_a_capitalised_row_that_holds_no_seat_beside_a_seated_twin(
        capsys: pytest.CaptureFixture[str],
    ):
        offering = ClassOfferingFactory(slug="refunded-variant")
        try:
            apps = _migrate(_BEFORE)
            _paid(apps, offering.pk, "ray@example.com", "pi_d1")
            pk = _seat(apps, offering.pk, "Ray@Example.com", status="refunded")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == "ray@example.com"
            assert capsys.readouterr().out == ""
        finally:
            migrate_all_to_head()

    def it_strips_the_spaces_around_an_address():
        offering = ClassOfferingFactory(slug="spaced-row")
        try:
            apps = _migrate(_BEFORE)
            pk = _seat(apps, offering.pk, "  pat@example.com ")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == "pat@example.com"
        finally:
            migrate_all_to_head()

    def it_keeps_a_seated_row_that_differs_from_its_seated_twin_only_by_spaces(
        capsys: pytest.CaptureFixture[str],
    ):
        offering = ClassOfferingFactory(slug="spaced-pair")
        try:
            apps = _migrate(_BEFORE)
            twin = _paid(apps, offering.pk, "max@example.com", "pi_e1")
            pk = _paid(apps, offering.pk, " max@example.com", "pi_e2")

            apps = _migrate(_AFTER)

            assert _row(apps, pk).email == " max@example.com"
            assert f"class {offering.pk}: regs {min(twin, pk)}, {max(twin, pk)}" in capsys.readouterr().out
        finally:
            migrate_all_to_head()
