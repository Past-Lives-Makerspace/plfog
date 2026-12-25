"""Places in a class with price options (#1842 part 2): a pair takes two, on the roster, the waitlist and everywhere staff act."""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.emails import (
    emit_instructor_new_registration,
    send_admin_registration_notification,
    send_waitlist_spot_opened,
)
from classes.exceptions import GiftRefusedError, RegistrationStateError
from classes.exports import stream_registrations_query_csv
from classes.factories import DiscountCodeFactory, InstructorFactory, UserFactory
from classes.forms import GiftClassForm, RegistrationMoveForm
from classes.models import ClassOffering, Registration, RegistrationRestoreCharge
from classes.views import _claim_email_needs_places
from social.class_posts import listed_price
from tests.classes.price_options import expired_claim, instructor_of, options_class, signup
from tests.classes.seat_orders import paid_class
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

WAITING = Registration.Status.WAITLISTED


def describe_counting_places():
    def it_counts_people_everywhere_at_once():
        offering, walnut = options_class(capacity=5, registration_cutoff_hours=24, minimum_signups=3)
        signup(offering, walnut)
        signup(offering)
        row = ClassOffering.objects.filter(pk=offering.pk)
        assert offering.seats_taken == offering.confirmed_signup_count == 3
        assert offering.spots_remaining == row.spots_remaining_map()[offering.pk] == 2
        assert row.with_minimum_signups().get().confirmed_signups == 3
        assert not row.under_minimum().exists()

    def it_counts_a_seat_nobody_picked_an_option_for_as_the_class_price():
        offering, _walnut = options_class(people_per_signup=2)
        row = Registration.objects.create(class_offering=offering, first_name="A", last_name="B", email="a@example.com")
        assert (row.option_name, row.places) == ("Pine frame", 2)


def describe_the_waitlist():
    def it_offers_one_place_to_the_first_person_it_fits():
        offering, walnut = options_class(capacity=2)
        leaving = signup(offering)
        signup(offering)
        pair = signup(offering, walnut, status=WAITING, email="pair@example.com")
        single = signup(offering, status=WAITING, email="single@example.com")
        leaving.cancel()
        pair.refresh_from_db()
        single.refresh_from_db()
        assert pair.waitlist_notified_at is None
        assert single.waitlist_notified_at is not None
        assert "Your option: Pine frame (1 person)" in mail.outbox[-1].body

    def it_offers_the_two_places_a_pair_leaves_to_two_people():
        offering, walnut = options_class(capacity=2)
        leaving = signup(offering, walnut)
        singles = [signup(offering, status=WAITING) for _ in range(3)]
        leaving.cancel()
        told = Registration.objects.filter(waitlist_notified_at__isnull=False)
        assert set(told) == set(singles[:2])

    def it_does_not_offer_a_place_twice():
        offering, walnut = options_class(capacity=3)
        signup(offering, walnut, status=WAITING, waitlist_notified_at=timezone.now())
        single = signup(offering, status=WAITING)
        late = signup(offering, status=WAITING)
        assert offering.promote_next_from_waitlist() == single
        assert offering.promote_next_from_waitlist() is None
        late.refresh_from_db()
        assert late.waitlist_notified_at is None

    def it_offers_a_place_again_once_the_time_to_claim_it_ran_out():
        offering, walnut = options_class(capacity=2)
        signup(offering, walnut, status=WAITING, waitlist_notified_at=expired_claim())
        single = signup(offering, status=WAITING)
        assert offering.promote_next_from_waitlist() == single

    def it_owes_the_price_agreed_when_staff_add_them():
        code = DiscountCodeFactory(discount_pct=10)
        offering, walnut = options_class(sale_enabled=True, sale_kind="percent", sale_percent=20)
        row = signup(offering, walnut, status=WAITING, discount_code=code)
        walnut.price_cents = 99900
        walnut.save()
        assert row.compute_promote_price_cents() == 12000  # the sale takes no codes on top
        row.promote_from_waitlist(None)
        assert row.payment_due_cents == 12000

    def it_warns_staff_before_a_pair_goes_over(client: Client):
        offering, walnut = instructor_of(client, capacity=2)
        signup(offering)
        signup(offering, walnut, status=WAITING)
        html = client.get(reverse("classes:teach_class_waitlist", args=[offering.pk])).content.decode()
        assert "Their option is for 2 people and this class has 1 spot left." in html
        assert "takes 2 spots immediately. Walnut frame costs" in html

    def it_says_on_remove_whether_someone_waiting_would_fit():
        offering, walnut = options_class(capacity=3)
        signup(offering, walnut)
        signup(offering)
        assert _claim_email_needs_places(offering) is None
        signup(offering, walnut, status=WAITING)
        assert _claim_email_needs_places(offering) == 2
        signup(offering, status=WAITING)
        assert _claim_email_needs_places(offering) == 1
        assert _claim_email_needs_places(paid_class(slug="plain")) is None


def describe_the_roster():
    def it_shows_what_each_person_bought(client: Client):
        offering, walnut = instructor_of(client)
        signup(offering, walnut)
        signup(offering, walnut, status=WAITING)
        for name, args in (
            ("teach_class_registrations", [offering.pk]),
            ("teach_class_waitlist", [offering.pk]),
            ("teach_registrations", []),
        ):
            html = client.get(reverse(f"classes:{name}", args=args)).content.decode()
            assert "Walnut frame (2 people)" in html, name
        assert "2 / 10 spots taken" in " ".join(
            client.get(reverse("classes:teach_class_registrations", args=[offering.pk])).content.decode().split()
        )

    def it_counts_its_rows_on_the_tab_and_its_spots_in_the_header(client: Client):
        offering, walnut = instructor_of(client)
        signup(offering, walnut)
        response = client.get(reverse("classes:teach_class_registrations", args=[offering.pk]))
        assert (response.context["seat_holder_count"], response.context["seat_taken_count"]) == (1, 2)

    def it_lists_the_prices_on_the_overview(client: Client):
        offering, _walnut = instructor_of(client)
        html = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()
        assert "Walnut frame: <strong>$150</strong>, for 2 people" in html

    def it_tells_the_instructor_and_the_admins(client: Client):
        offering, walnut = options_class()
        UserFactory(is_superuser=True, is_staff=True, email="admin@example.com")
        row = signup(offering, walnut)
        with patch("core.events.senders.emit_flat_email") as flat:
            send_admin_registration_notification(row)
        assert "Option: Walnut frame (2 people)\n" in flat.call_args.kwargs["text_body"]
        emit_instructor_new_registration(row)
        assert any("Option: Walnut frame (2 people)" in message.body for message in mail.outbox)

    def it_exports_the_option_only_when_someone_picked_one():
        def lines(offering: ClassOffering) -> list[str]:
            response = stream_registrations_query_csv(offering.registrations.all(), filename_stem="x")
            return BytesIO(b"".join(response)).read().decode().splitlines()  # type: ignore[arg-type]

        offering, walnut = options_class()
        signup(offering, walnut)
        Registration.objects.filter(pk=signup(offering).pk).update(option_name="")
        header, *cells = lines(offering)
        assert header.endswith("Amount Paid,Option,People")
        assert sorted(cell.endswith(",Walnut frame,2") for cell in cells) == [False, True]
        plain = paid_class(slug="plain")
        signup(plain)
        assert lines(plain)[0].endswith("Amount Paid")


def describe_moving_someone():
    def it_keeps_what_they_bought_and_the_places_it_takes():
        source, walnut = options_class()
        target = paid_class(slug="target")
        row = signup(source, walnut)
        row.move_to(target)
        row.refresh_from_db()
        assert (row.option_name, row.places) == ("Walnut frame", 2)

    def it_keeps_what_they_bought_once_their_first_class_is_deleted():
        source, walnut = options_class()
        row = signup(source, walnut)
        row.move_to(paid_class(slug="target"))
        source.delete()
        row.refresh_from_db()
        assert (row.price_option, row.option_name, row.option_price_cents) == (None, "Walnut frame", 15000)

    def it_counts_the_people_of_a_plain_signup_moved_into_a_class_with_options():
        source = paid_class(slug="source", people_per_signup=2)
        target, _walnut = options_class()
        row = signup(source)
        row.move_to(target)
        assert target.seats_taken == 2
        row.move_to(source)
        assert row.places == 1

    def it_refuses_an_instructor_a_class_with_too_few_places():
        teacher = InstructorFactory()
        source, walnut = options_class(instructor=teacher)
        target = paid_class(slug="target", capacity=1, instructor=teacher)
        row = signup(source, walnut)
        form = RegistrationMoveForm({"target": target.pk}, current=source, instructor=teacher, moving=row)
        assert not form.is_valid()
        assert form.errors["target"] == ["Their signup is for 2 people and that class has 1 left."]


def describe_restoring_someone():
    def _refunded(offering: ClassOffering, option: Any) -> Registration:
        row = signup(offering, option, status=Registration.Status.CANCELLED, amount_paid_cents=15000)
        return row

    def it_needs_every_place_their_option_takes():
        offering, walnut = options_class(capacity=2)
        row = _refunded(offering, walnut)
        signup(offering)
        with pytest.raises(RegistrationStateError, match="for 2 people and this class has 1 spot left"):
            row.restore(None, RegistrationRestoreCharge.NO_CHARGE)

    def it_keeps_the_places_offered_to_the_waitlist():
        offering, walnut = options_class(capacity=3)
        row = _refunded(offering, walnut)
        signup(offering, walnut, status=WAITING, waitlist_notified_at=timezone.now())
        assert row.restore_refusal.startswith("Someone on the waitlist was offered this spot")

    def it_copies_the_option_onto_the_fresh_row_of_a_refunded_signup():
        offering, walnut = options_class()
        row = _refunded(offering, walnut)
        walnut.price_cents = 99900
        walnut.save()
        fresh = row._fresh_seat_owing(15000)
        assert fresh.payment_due_cents == 15000
        assert fresh.holds_choice(None) is False
        assert (fresh.price_option, fresh.option_name, fresh.option_price_cents, fresh.places) == (
            walnut,
            "Walnut frame",
            15000,
            2,
        )


def describe_gift_a_class():
    def it_gives_the_class_price_and_says_so():
        offering, _walnut = options_class(people_per_signup=2)
        giver = offering.instructor_list[0]
        label = str(GiftClassForm(giver=giver, sees_every_class=False)["offering"])
        assert "10 seats left · Pine frame, for 2 people" in label
        row = offering.gift_seat("friend@example.com", giver=giver)
        assert (row.option_name, row.places, row.amount_paid_cents) == ("Pine frame", 2, 0)

    def it_needs_every_place_the_gift_takes():
        offering, _walnut = options_class(capacity=3, people_per_signup=2)
        signup(offering)
        assert not ClassOffering.objects.giftable().exists()
        with pytest.raises(GiftRefusedError, match="just filled up"):
            offering.gift_seat("friend@example.com", giver=MemberFactory())


def describe_other_places_the_price_shows():
    def it_leads_a_social_post_with_from():
        offering, walnut = options_class()
        assert listed_price(offering) == "From $100"
        walnut.delete()
        assert listed_price(offering) == "$100"

    def it_names_the_option_when_a_place_opens():
        offering, walnut = options_class()
        send_waitlist_spot_opened(signup(offering, walnut, status=WAITING))
        assert "Your option: Walnut frame (2 people)" in mail.outbox[-1].body

    def it_counts_people_on_the_officer_card():
        from hub.officer_cards import _class_seats

        offering, walnut = options_class()
        signup(offering, walnut)
        session = offering.sessions.get()
        with patch("hub.officer_cards._local_class_session_pk", return_value=session.pk):
            assert _class_seats([SimpleNamespace(uid="x")]) == {session.pk: "2 of 10 signed up"}  # type: ignore[list-item]


def describe_the_minimum():
    def it_runs_on_the_people_signed_up_not_the_signups():
        offering, walnut = options_class(registration_cutoff_hours=24 * 8, minimum_signups=2)
        now = timezone.now()
        ClassOffering.objects.filter(pk=offering.pk).update(published_at=now - timedelta(days=30))
        signup(offering)
        assert ClassOffering.objects.due_minimum_cancel(now).exists()
        Registration.objects.all().delete()
        signup(offering, walnut)
        assert not ClassOffering.objects.due_minimum_cancel(now).exists()
