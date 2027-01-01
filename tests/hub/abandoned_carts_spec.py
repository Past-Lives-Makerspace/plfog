"""The Checkout page's abandoned carts, its classes and its weeks (#1951).

Who is listed and for how much, who came back, and the same numbers in the CSV and in print. How each kind of
cart comes to be is ``tests/classes/back_from_payment_spec.py`` and the webhook specs; here one of each goes
through the real sign-up, and the rest are made as those leave them.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.http import QueryDict
from django.test import Client
from django.urls import reverse

from classes.factories import RegistrationFactory, UserFactory
from classes.models import (
    EXPIRED_HOLD_CANCEL_REASON,
    WENT_BACK_CANCEL_REASON,
    CheckoutCount,
    ClassCheckoutCount,
    ClassOffering,
    Registration,
    RegistrationGift,
)
from classes.webhook_handlers import handle_checkout_session_async_payment_failed, handle_checkout_session_expired
from hub.checkout_report import CheckoutReport, checkout_report, report_form
from tests.classes.price_options import me, options_class
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    EXPIRE,
    JORDAN,
    SAM,
    checkout_session,
    order,
    paid_class,
    seats_on,
)

pytestmark = pytest.mark.django_db

PAGE = reverse("hub_admin_checkout")
CSV = reverse("hub_admin_checkout_csv")
PRINT = reverse("hub_admin_checkout_print")
PACIFIC = ZoneInfo("America/Los_Angeles")
# "Today" for every spec here: 24 February 2027 in Portland, so the page opens on February.
TODAY = datetime(2027, 2, 24, 12, 0, tzinfo=PACIFIC)
Status = Registration.Status


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: TODAY.astimezone(UTC))


@pytest.fixture
def admin() -> Client:
    client = Client()
    client.force_login(User.objects.create_superuser("carts_admin", "carts_admin@example.com", "pass"))
    return client


def _on(day: int, month: int = 2, hour: int = 15) -> datetime:
    return datetime(2027, month, day, hour, 30, tzinfo=PACIFIC)


def _cart(offering: ClassOffering, when: datetime, email: str = "wren@example.com", **fields: Any) -> Registration:
    """A sign-up let go unpaid at ``when``, an hour after it was started."""
    made = {
        "first_name": "Wren",
        "last_name": "Ashdown",
        "status": Status.CANCELLED,
        "cancellation_reason": EXPIRED_HOLD_CANCEL_REASON,
        "stripe_session_id": f"cs_{Registration.objects.count()}",
        "amount_paid_cents": 4500,
        **fields,
    }
    row: Registration = RegistrationFactory(class_offering=offering, email=email, **made)
    Registration.objects.filter(pk=row.pk).update(cancelled_at=when, registered_at=when - timedelta(hours=1))
    return row


def _paid(offering: ClassOffering, when: datetime, email: str = "wren@example.com", **fields: Any) -> Registration:
    row: Registration = RegistrationFactory(
        class_offering=offering,
        email=email,
        **{"status": Status.CONFIRMED, "amount_paid_cents": 4500, "confirmed_at": when, **fields},
    )
    return row


def _bought_by(row: Registration, **fields: Any) -> None:
    buyer = {"buyer_first_name": "Robin", "buyer_last_name": "Vale", "buyer_email": "robin@example.com"}
    RegistrationGift.objects.create(registration=row, kind=RegistrationGift.Kind.GROUP_SEAT, **{**buyer, **fields})


def _page(client: Client, query: str = "") -> CheckoutReport:
    report: CheckoutReport = client.get(PAGE + query).context["page"]
    return report


def _carts(client: Client, query: str = "") -> list[tuple[str, str, str]]:
    return [(cart.person, cart.unpaid_label, cart.since_label) for cart in _page(client, query).carts.carts]


def _csv(client: Client, query: str = "") -> list[list[str]]:
    return list(csv.reader(io.StringIO(client.get(CSV + query).content.decode())))


def describe_the_ways_a_cart_is_abandoned():
    def _signup(client: Client, offering: ClassOffering, sent: dict[str, str]) -> dict[str, Any]:
        """Go to the payment page; returns what Stripe was asked for."""
        with patch(CHECKOUT, return_value=checkout_session("cs_way")) as checkout:
            client.post(offering.register_path, sent)
        return dict(checkout.call_args.kwargs)

    def _end(client: Client, asked: dict[str, Any], way: str) -> None:
        event = {"data": {"object": {"id": "cs_way", "metadata": asked["metadata"]}}}
        if way == "back":
            with patch(EXPIRE):
                client.get(asked["cancel_url"].removeprefix("http://testserver"))
        elif way == "expired":
            handle_checkout_session_expired(event)
        else:
            handle_checkout_session_async_payment_failed(event)

    @pytest.mark.parametrize("way", ["back", "expired", "failed"])
    def it_is_one_cart_with_who_what_when_and_how_much(client: Client, admin: Client, way: str):
        sent = {**BUYER, "liability_signature": "Kristen Alvarez", "accepts_liability": "on"}
        _end(client, _signup(client, paid_class(), sent), way)
        [cart] = _page(admin).carts.carts
        assert (cart.person, cart.class_title, cart.when) == ("Kristen Alvarez", "Intro to Blacksmithing", TODAY)
        assert (cart.unpaid_cents, cart.came_back) == (4500, False)

    @pytest.mark.parametrize("way", ["back", "expired", "failed"])
    def it_is_one_cart_for_a_group_order_under_who_was_paying(client: Client, admin: Client, way: str):
        seats_on()
        _end(client, _signup(client, paid_class(), order(JORDAN, SAM)), way)
        assert _carts(admin) == [("Kristen Alvarez", "$90", "Not back")]

    def it_is_the_price_of_the_option_picked(client: Client, admin: Client):
        offering, walnut = options_class()
        _end(client, _signup(client, offering, me(walnut)), "back")
        assert _carts(admin) == [("Kristen Alvarez", "$150", "Not back")]

    def it_is_not_one_when_this_browser_starts_its_order_again(client: Client, admin: Client):
        seats_on()
        offering = paid_class()
        _signup(client, offering, order("me", JORDAN))
        with patch(CHECKOUT, return_value=checkout_session("cs_again")), patch(EXPIRE):
            client.post(offering.register_path, order("me", JORDAN, SAM))
        assert offering.registrations.filter(status=Status.CANCELLED).count() == 2
        assert _carts(admin) == []


def describe_what_was_left_unpaid():
    def it_is_what_the_card_would_have_paid(admin: Client):
        _cart(paid_class(), _on(3), released_credit_cents=2000)
        assert _carts(admin) == [("Wren Ashdown", "$25", "Not back")]

    def it_adds_up_over_the_period(admin: Client):
        offering = paid_class()
        _cart(offering, _on(3), amount_paid_cents=4550)
        _cart(offering, _on(4), "robin@example.com")
        report = _page(admin)
        assert (report.tiles[-1].value_label, report.tiles[-1].unit) == ("2", "$90.50 unpaid")


def describe_one_person_and_class():
    def it_shows_once_at_the_latest_time(admin: Client):
        offering = paid_class()
        _cart(offering, _on(3), amount_paid_cents=9000)
        _cart(offering, _on(9), "Wren@Example.com")
        _cart(paid_class(slug="later-dates", class_record=offering.class_record), _on(6))
        [cart] = _page(admin).carts.carts
        assert (cart.when, cart.unpaid_cents) == (_on(9), 4500)

    def it_shows_once_for_each_class(admin: Client):
        _cart(paid_class(), _on(3))
        _cart(paid_class(title="Weaving"), _on(4))
        assert [cart.class_title for cart in _page(admin).carts.carts] == ["Weaving", "Intro to Blacksmithing"]

    def it_shows_in_each_period_it_happened_in(admin: Client):
        offering = paid_class()
        _cart(offering, _on(20, month=1))
        _cart(offering, _on(3))
        assert len(_carts(admin)) == len(_carts(admin, "?month=2027-01")) == 1
        assert _page(admin).tiles[-1].delta.text == "Same as January"


def describe_coming_back():
    def it_says_so_for_a_later_sign_up_on_any_dates_and_still_counts_the_cart(admin: Client):
        offering = paid_class()
        _cart(offering, _on(3))
        _cart(offering, _on(4), "robin@example.com", first_name="Robin", last_name="Vale")
        _paid(paid_class(slug="other-dates", class_record=offering.class_record), _on(8), "WREN@example.com")
        report = _page(admin)
        assert _carts(admin) == [
            ("Robin Vale", "$45", "Not back"),
            ("Wren Ashdown", "$45", "Came back and paid"),
        ]
        assert report.carts.sub.endswith("2 in February, $90 unpaid; 1 came back and paid.")
        assert report.tiles[-1].value_label == "2"

    def it_follows_a_member_who_used_another_email(admin: Client):
        offering = paid_class()
        member = UserFactory().member
        _cart(offering, _on(3), member=member)
        _paid(offering, _on(8), "other@example.com", member=member)
        assert _carts(admin) == [("Wren Ashdown", "$45", "Came back and paid")]

    def it_follows_the_buyer_of_a_group_order(admin: Client):
        offering = paid_class()
        _bought_by(_cart(offering, _on(3), "jordan@example.com"))
        _bought_by(_paid(offering, _on(8), "sam@example.com"))
        assert _carts(admin) == [("Robin Vale", "$45", "Came back and paid")]

    def it_does_not_for_one_bought_while_waiting_for_the_place_then_offered(admin: Client):
        offering = paid_class()
        cart = _cart(offering, _on(9))
        Registration.objects.filter(pk=cart.pk).update(registered_at=_on(1), waitlist_notified_at=_on(8))
        _paid(offering, _on(4))
        assert _carts(admin) == [("Wren Ashdown", "$45", "Not back")]

    def it_counts_one_paid_in_another_tab_before_the_first_expired(admin: Client):
        offering = paid_class()
        _cart(offering, _on(3))
        _paid(offering, _on(3) - timedelta(minutes=30))
        assert _carts(admin) == [("Wren Ashdown", "$45", "Came back and paid")]

    @pytest.mark.parametrize(
        "other",
        [
            {"when": _on(1)},  # before the cart
            {"when": _on(8), "title": "Weaving"},
            {"when": _on(8), "email": "someone@example.com"},
            {"when": _on(8), "source": Registration.Source.GIFTED},
            {"when": _on(8), "amount_paid_cents": 0, "payment_due_cents": 4500},
        ],
    )
    def it_does_not_for_anything_else(admin: Client, other: dict[str, Any]):
        offering = paid_class()
        _cart(offering, _on(3))
        paid_for = paid_class(title=other.pop("title")) if "title" in other else offering
        _paid(paid_for, **other)
        assert _carts(admin) == [("Wren Ashdown", "$45", "Not back")]
        assert _page(admin).carts.sub.endswith("1 in February, $45 unpaid; none came back.")


def describe_the_card():
    def it_holds_back_all_but_the_newest_until_show_all(admin: Client):
        offering = paid_class()
        for day in range(1, 7):
            _cart(offering, _on(day), f"person{day}@example.com")
        body = admin.get(PAGE).content.decode()
        assert body.count("data-checkout-cart>") == 6
        assert body.count('hidden :hidden="!all" data-checkout-cart') == 2
        assert "Show all 6" in body and 'data-guidance-target="checkout.abandoned-carts"' in body
        assert "Feb 6, 3:30 PM" in body

    def it_needs_no_show_all_for_a_few(admin: Client):
        _cart(paid_class(), _on(1))
        assert "data-checkout-show-all" not in admin.get(PAGE).content.decode()

    def it_names_a_buyer_with_no_name_by_their_email(admin: Client):
        _cart(paid_class(), _on(1), first_name="", last_name="")
        assert _carts(admin) == [("wren@example.com", "$45", "Not back")]

    def it_says_when_nobody_left_one(admin: Client):
        _count(date(2027, 2, 2), opened=3)
        assert "Nobody who reached the payment page left without paying." in admin.get(PAGE).content.decode()

    def it_names_the_dates_asked_for(admin: Client):
        _cart(paid_class(), _on(1))
        sub = _page(admin, "?start=2027-02-01&end=2027-02-03").carts.sub
        assert "1 from February 1 to February 3, 2027, $45 unpaid; none came back." in sub


def _count(day: date, offering: ClassOffering | None = None, **parts: int) -> None:
    """Count ``parts`` on ``day``, for the page and, when given, for ``offering``'s class."""
    for key, count in parts.items():
        row, _ = CheckoutCount.objects.get_or_create(day=day, key=key, defaults={"count": 0})
        CheckoutCount.objects.filter(pk=row.pk).update(count=row.count + count)
        if offering is not None:
            ClassCheckoutCount.objects.create(day=day, part=key, class_record=offering.class_record, count=count)


def _through(opened: int, signed_up: int) -> dict[str, int]:
    return {**dict.fromkeys(CheckoutCount.Part.values, opened), "signed_up": signed_up}


def describe_by_class():
    def it_lists_each_class_the_most_opened_first(admin: Client):
        bowls, looms = paid_class(title="Bowl Turning"), paid_class(title="Tablet Weaving")
        _count(date(2027, 2, 2), bowls, **_through(10, 5))
        _count(date(2027, 2, 9), bowls, **_through(10, 5))
        _count(date(2027, 2, 9), looms, **_through(30, 3))
        _count(date(2027, 1, 9), looms, **_through(90, 90))
        _cart(looms, _on(9))
        assert [
            (row.title, row.opened_label, row.signed_up_label, row.abandoned, row.finished_label)
            for row in _page(admin).classes
        ] == [("Tablet Weaving", "30", "3", 1, "10%"), ("Bowl Turning", "20", "10", 0, "50%")]

    def it_leaves_what_was_counted_before_to_the_page(admin: Client):
        _count(date(2027, 2, 2), **_through(7, 2))
        _count(date(2027, 2, 3), paid_class(), **_through(4, 1))
        report = _page(admin)
        assert report.opened == 11 and [row.opened for row in report.classes] == [4]

    def it_says_so_when_every_visit_was_counted_before(admin: Client):
        _count(date(2027, 2, 2), opened=7)
        assert "counted before the page counted by class" in admin.get(PAGE).content.decode()

    def it_never_shows_more_sign_ups_than_visits(admin: Client):
        _count(date(2027, 2, 2), paid_class(), **_through(3, 5))
        assert [(row.opened, row.signed_up) for row in _page(admin).classes] == [(3, 3)]


def describe_week_by_week():
    def it_covers_every_week_the_month_touches_a_quiet_one_too(admin: Client):
        _count(date(2027, 1, 1), **_through(4, 1))
        _count(date(2027, 1, 3), **_through(1, 1))
        _count(date(2027, 1, 31), **_through(6, 2))
        _count(date(2027, 2, 1), **_through(50, 50))
        weeks = _page(admin, "?month=2027-01").weeks.weeks
        assert [(week.name, week.opened, week.signed_up) for week in weeks] == [
            ("Dec 28", 5, 2),
            ("Jan 4", 0, 0),
            ("Jan 11", 0, 0),
            ("Jan 18", 0, 0),
            ("Jan 25", 6, 2),
        ]
        assert weeks[0].title == "Week of Dec 28 (Jan 1 to Jan 3)"

    def it_measures_each_bar_against_the_busiest_week(admin: Client):
        _count(date(2027, 2, 1), **_through(40, 20))
        _count(date(2027, 2, 8), **_through(20, 0))
        chart = _page(admin).weeks
        assert [[bar.height for bar in week.bars] for week in chart.weeks] == [[128, 64], [64, 0], [0, 0], [0, 0]]
        assert all(bar.y + bar.height == 170 for week in chart.weeks for bar in week.bars)
        assert chart.shows_values and chart.weeks[0].label == "Week of Feb 1"

    def it_thins_its_labels_over_a_long_range(admin: Client):
        _count(date(2027, 2, 1), **_through(40, 20))
        chart = _page(admin, "?start=2026-03-01&end=2027-02-28").weeks
        labels = [week.label for week in chart.weeks]
        assert len(labels) == 53 and not chart.shows_values
        assert labels[0] == "Feb 23" and labels[1:3] == ["", ""]
        edges = [bar.x + chart.bar_width for week in chart.weeks for bar in week.bars]
        starts = [bar.x for week in chart.weeks for bar in week.bars]
        assert all(end <= start for end, start in zip(edges, starts[1:], strict=False))


def describe_a_period_with_carts_and_no_counted_visit():
    @pytest.fixture(autouse=True)
    def _before_counting() -> None:
        _count(date(2027, 1, 1), **_through(4, 1))
        _cart(paid_class(), datetime(2026, 10, 9, 10, 5, tzinfo=PACIFIC))

    @pytest.mark.parametrize("url", [PAGE, PRINT])
    def it_shows_its_carts_and_says_no_visit_was_counted(admin: Client, url: str):
        response = admin.get(url + "?month=2026-10")
        body = response.content.decode()
        assert "No visits were counted in October 2026." in body and "Wren Ashdown" in body
        assert "data-checkout-report-empty" not in body
        assert "How Far People Get" not in body and "Week by Week" not in body
        assert [tile.key for tile in response.context["page"].tiles] == ["abandoned"]

    def it_does_not_guess_who_opened_the_form(admin: Client):
        [row] = _page(admin, "?month=2026-10").classes
        assert (row.opened_label, row.signed_up_label, row.abandoned, row.finished_label) == ("—", "—", 1, "—")

    def it_keeps_only_what_it_has_in_the_csv(admin: Client):
        assert _csv(admin, "?month=2026-10") == [
            ["Abandoned cart", "Class", "When", "Unpaid", "Since then"],
            ["Wren Ashdown", "Intro to Blacksmithing", "2026-10-09 10:05", "45.00", "Not back"],
            ["1 abandoned", "", "", "45.00", ""],
            [],
            ["Class", "Opened", "Signed up", "Abandoned carts", "Finished"],
            ["Intro to Blacksmithing", "", "", "1", ""],
        ]

    def it_lets_the_month_picker_go_back_to_the_oldest_cart(admin: Client):
        _cart(paid_class(title="Weaving"), datetime(2025, 11, 9, tzinfo=PACIFIC))
        assert admin.get(PAGE).context["form"].fields["month"].choices[-1][0] == "2025-11"


def describe_the_same_numbers_everywhere():
    @pytest.fixture
    def filled() -> ClassOffering:
        offering = paid_class()
        _count(date(2027, 2, 2), offering, **_through(40, 10))
        for day in range(1, 7):
            _cart(offering, _on(day), f"person{day}@example.com", first_name=f"Person {day}", last_name="")
        _paid(offering, _on(20), "person1@example.com")
        return offering

    def it_lists_every_cart_class_and_week_in_the_csv(admin: Client, filled: ClassOffering):
        rows = _csv(admin)
        start = rows.index(["Abandoned cart", "Class", "When", "Unpaid", "Since then"])
        assert rows[start + 1] == [
            "Person 6",
            "Intro to Blacksmithing",
            "2027-02-06 15:30",
            "45.00",
            "Not back",
        ]
        assert rows[start + 6][4] == "Came back and paid"
        assert rows[start + 7] == ["6 abandoned", "", "", "270.00", ""]
        assert ["Intro to Blacksmithing", "40", "10", "6", "25%"] in rows
        assert rows[-4:] == [["2027-02-01", "40", "10"], *([f"2027-02-{day}", "0", "0"] for day in ("08", "15", "22"))]

    def it_prints_every_cart(admin: Client, filled: ClassOffering):
        sheet = admin.get(PRINT)
        body = sheet.content.decode()
        assert sheet.context["page"] == _page(admin)
        assert all(f"Person {day}" in body for day in range(1, 7)) and "Show all" not in body
        assert "By Class" in body and "Week by Week" in body and "data-tip-value" not in body

    def it_opens_a_name_as_text_in_a_spreadsheet(admin: Client):
        _cart(paid_class(title="=1+1"), _on(3), first_name='=HYPERLINK("x")', last_name="")
        assert _csv(admin)[1][:2] == ['\'=HYPERLINK("x")', "'=1+1"]

    def it_reads_them_in_the_same_queries_however_many(filled: ClassOffering, django_assert_num_queries: Any):
        form = report_form(QueryDict(), None)
        assert form.is_valid()
        with django_assert_num_queries(7):
            checkout_report(form)


def describe_who_may_see_the_names():
    @pytest.mark.parametrize("url", [PAGE, CSV, PRINT])
    def it_is_admins_alone(admin: Client, client: Client, url: str):
        _cart(paid_class(), _on(3), cancellation_reason=WENT_BACK_CANCEL_REASON)
        assert "Wren Ashdown" in admin.get(url).content.decode()
        client.force_login(User.objects.create_user("plain", "plain@example.com", "pass"))
        refused = client.get(url)
        assert refused.status_code == 403 and "Wren Ashdown" not in refused.content.decode()
