"""The Checkout page under Manage (#1937): its numbers, its CSV and print page, and who may open them."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from classes.models import CheckoutCount
from core.reports import Step, steps
from hub.checkout_report import CheckoutReport

pytestmark = pytest.mark.django_db

PAGE = reverse("hub_admin_checkout")
CSV = reverse("hub_admin_checkout_csv")
PRINT = reverse("hub_admin_checkout_print")
ROADS = (PAGE, CSV, PRINT)
# "Today" for every spec here: 9 February 2027 in Portland, so the page opens on February.
TODAY = datetime(2027, 2, 9, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
FEBRUARY = dict(opened=200, details=170, questions=155, waiver=145, next=105, payment=102, signed_up=90)
JANUARY = dict(opened=182, details=150, questions=140, waiver=130, next=95, payment=90, signed_up=78)
STOPPED = dict(not_signed=14, not_ticked=9, bad_discount=6, bad_email=4, class_full=1)


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: TODAY.astimezone(UTC))


@pytest.fixture
def admin(client: Client) -> Client:
    client.force_login(User.objects.create_superuser("checkout_admin", "checkout_admin@example.com", "pass"))
    return client


def _count(day: date, **totals: int) -> None:
    CheckoutCount.objects.bulk_create(CheckoutCount(day=day, key=key, count=count) for key, count in totals.items())


@pytest.fixture
def counted() -> None:
    _count(date(2027, 1, 31), **JANUARY)
    _count(date(2027, 2, 1), **{key: count - 1 for key, count in FEBRUARY.items()})
    _count(date(2027, 2, 28), **dict.fromkeys(FEBRUARY, 1), **STOPPED)


def _page(client: Client, query: str = "") -> CheckoutReport:
    report: CheckoutReport = client.get(PAGE + query).context["page"]
    return report


def _body(client: Client, url: str) -> str:
    return client.get(url).content.decode()


def describe_who_may_open_it():
    @pytest.mark.parametrize("url", ROADS)
    def it_opens_for_an_admin(admin: Client, url: str):
        assert admin.get(url).status_code == 200

    @pytest.mark.parametrize("url", ROADS)
    def it_refuses_a_member(client: Client, url: str):
        client.force_login(User.objects.create_user("plain", "plain@example.com", "pass"))
        assert client.get(url).status_code == 403

    @pytest.mark.parametrize("url", ROADS)
    def it_refuses_an_admin_previewing_as_a_member(admin: Client, url: str):
        session = admin.session
        session["view_as_role"] = "member"
        session.save()
        assert admin.get(url).status_code == 403

    @pytest.mark.parametrize("url", ROADS)
    def it_asks_a_visitor_to_sign_in(client: Client, url: str):
        assert client.get(url).status_code == 302

    def it_is_a_card_under_manage(admin: Client):
        body = _body(admin, reverse("hub_admin_tools"))
        assert f'href="{PAGE}" data-tool-checkout' in body


def describe_the_page():
    def it_names_where_most_people_leave(admin: Client, counted: None):
        body = _body(admin, PAGE)
        assert "More people leave at the Waiver than anywhere else." in body
        assert "40 of the 110 people who did not finish stopped there." in body

    def it_compares_four_tiles_with_the_month_before(admin: Client, counted: None):
        tiles = [(tile.label, tile.value_label + tile.unit, tile.delta.text) for tile in _page(admin).tiles]
        assert tiles == [
            ("Opened the checkout page", "200", "▲ 18 (+10%) vs January"),
            ("Signed up", "90", "▲ 12 vs January"),
            ("Finished", "45%", "▲ 2 points vs January"),
            ("Abandoned carts", "0$0 unpaid", "Nothing in January to compare"),
        ]

    def it_lists_each_part_with_who_reached_it_and_who_left(admin: Client, counted: None):
        report = _page(admin)
        assert [(step.name, step.reached, step.left, step.is_worst) for step in report.steps.steps] == [
            ("Opened the checkout page", 200, 30, False),
            ("Your details", 170, 15, False),
            ("Questions", 155, 10, False),
            ("Waiver", 145, 40, True),
            ("Pressed Next", 105, 3, False),
            ("Payment page", 102, 12, False),
        ]
        assert report.steps.foot == ("Signed up", "90")
        assert _body(admin, PAGE).count("Most leave here") == 1

    def it_lists_what_stopped_them_most_often_first(admin: Client, counted: None):
        assert [(row.name, row.meta, row.value_label) for row in _page(admin).reasons.rows] == [
            ("Waiver not signed", "Waiver", "14"),
            ("Waiver box not ticked", "Waiver", "9"),
            ("Discount code not valid", "Questions", "6"),
            ("Email missing or mistyped", "Your details", "4"),
            ("Class filled up", "Pressed Next", "1"),
        ]

    def it_shows_the_month_or_dates_asked_for(admin: Client, counted: None):
        assert _page(admin, "?month=2027-01").opened == 182
        assert _page(admin, "?start=2027-02-28&end=2027-02-28").opened == 1
        assert _page(admin, "?start=2027-01-31&end=2027-02-01").opened == 182 + 199

    def it_says_what_is_wrong_with_the_dates(admin: Client, counted: None):
        response = admin.get(PAGE + "?start=2027-02-10&end=2027-02-01")
        assert response.context["page"] is None and "From must be on or before To." in response.content.decode()

    def it_says_the_day_counting_began(admin: Client, counted: None):
        assert "Counting began January 31, 2027." in _body(admin, PAGE)
        assert "Counting began January 31, 2027." in _body(admin, PRINT)

    @pytest.mark.parametrize("url", [PAGE, PRINT])
    def it_shows_the_empty_state_for_a_period_with_nothing_counted(admin: Client, counted: None, url: str):
        body = _body(admin, url + "?month=2026-12")
        assert (
            "data-checkout-report-empty" in body
            and "No visits to the sign-up form were counted in December 2026, and nobody left a cart." in body
        )
        assert "data-checkout-report-totals" not in body and "Counting began January 31, 2027." in body

    def it_is_ready_before_anything_is_counted(admin: Client):
        assert "Counting begins with the next person who opens the form." in _body(admin, PAGE)

    def it_reads_the_totals_in_the_same_queries_however_many_days(
        admin: Client, counted: None, django_assert_num_queries: Any
    ):
        from django.http import QueryDict

        from hub.checkout_report import checkout_report, report_form

        form = report_form(QueryDict(), date(2027, 1, 31))
        assert form.is_valid()
        with django_assert_num_queries(6):
            checkout_report(form)


def describe_a_part_counted_twice():
    """A browser report crossing the sign-up it came with can leave a part above the one before it."""

    @pytest.fixture(autouse=True)
    def _crossed() -> None:
        _count(date(2027, 1, 5), opened=4, details=4, questions=4, waiver=4, next=4, payment=4, signed_up=5)
        _count(date(2027, 2, 5), opened=5, details=6, questions=4, waiver=5, next=3, payment=3, signed_up=4)

    def it_never_shows_more_than_the_part_before(admin: Client):
        report = _page(admin)
        assert [(step.reached, step.left) for step in report.steps.steps] == [
            (5, 0),
            (5, 1),
            (4, 0),
            (4, 1),
            (3, 0),
            (3, 0),
        ]
        assert report.steps.foot == ("Signed up", "3")
        assert [tile.value_label for tile in report.tiles] == ["5", "3", "60", "0"]
        assert report.tiles[2].delta.text == "▼ 40 points vs January"

    def it_shows_the_same_in_the_csv_and_in_print(admin: Client):
        rows = list(csv.reader(io.StringIO(admin.get(CSV).content.decode())))
        assert [row[1:] for row in rows[1:9]] == [
            ["5", "0"],
            ["5", "1"],
            ["4", "0"],
            ["4", "1"],
            ["3", "0"],
            ["3", "0"],
            ["3", ""],
            ["60%", ""],
        ]
        assert admin.get(PRINT).context["page"] == _page(admin)


def describe_the_sentence():
    def _says(client: Client, **totals: int) -> tuple[str, str]:
        _count(date(2027, 2, 2), **totals)
        answer = _page(client).answer
        return answer.headline, answer.detail

    def it_says_when_everybody_signed_up(admin: Client):
        assert _says(admin, **dict.fromkeys(FEBRUARY, 3)) == (
            "Everyone who opened the checkout page signed up.",
            "Nobody left part way through.",
        )

    def it_counts_one_person(admin: Client):
        assert _says(admin, opened=1) == (
            "More people leave right after opening the checkout page than anywhere else.",
            "The 1 person who did not finish stopped there.",
        )

    def it_names_every_part_that_ties(admin: Client):
        assert _says(admin, opened=5, details=5, questions=5, waiver=5, next=3, payment=3, signed_up=1) == (
            "Most people leave at the Waiver and at the Payment Page.",
            "2 stopped at each, of the 4 people who did not finish.",
        )


def describe_the_finished_tile():
    def _delta(client: Client, before: tuple[int, int], now: tuple[int, int]) -> str:
        for day, (opened, signed_up) in ((date(2027, 1, 5), before), (date(2027, 2, 5), now)):
            _count(day, **{**dict.fromkeys(FEBRUARY, opened), "signed_up": signed_up})
        return _page(client).tiles[2].delta.text

    def it_compares_with_a_month_when_nobody_finished(admin: Client):
        assert _delta(admin, (10, 0), (10, 1)) == "▲ 10 points vs January"

    def it_says_when_nobody_finished_either_month(admin: Client):
        assert _delta(admin, (10, 0), (10, 0)) == "Same as January"

    def it_counts_one_point(admin: Client):
        assert _delta(admin, (100, 41), (100, 40)) == "▼ 1 point vs January"

    def it_has_nothing_to_compare_with_an_empty_month(admin: Client):
        assert _delta(admin, (0, 0), (10, 5)) == "Nothing in January to compare"


def describe_the_csv():
    def it_holds_the_pages_numbers(admin: Client, counted: None):
        response = admin.get(CSV)
        assert response["Content-Disposition"] == 'attachment; filename="checkout-2027-02.csv"'
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        assert rows == [
            ["Part of the form", "Reached", "Left here"],
            ["Opened the checkout page", "200", "30"],
            ["Your details", "170", "15"],
            ["Questions", "155", "10"],
            ["Waiver", "145", "40"],
            ["Pressed Next", "105", "3"],
            ["Payment page", "102", "12"],
            ["Signed up", "90", ""],
            ["Finished", "45%", ""],
            [],
            ["Reason", "Part of the form", "Times"],
            ["Waiver not signed", "Waiver", "14"],
            ["Waiver box not ticked", "Waiver", "9"],
            ["Discount code not valid", "Questions", "6"],
            ["Email missing or mistyped", "Your details", "4"],
            ["Class filled up", "Pressed Next", "1"],
            [],
            ["Abandoned cart", "Class", "When", "Unpaid", "Since then"],
            ["0 abandoned", "", "", "0.00", ""],
            [],
            ["Class", "Opened", "Signed up", "Abandoned carts", "Finished"],
            [],
            ["Week of", "Opened the checkout page", "Signed up"],
            ["2027-02-01", "199", "89"],
            ["2027-02-08", "0", "0"],
            ["2027-02-15", "0", "0"],
            ["2027-02-22", "1", "1"],
        ]

    @pytest.mark.parametrize("url", [CSV, PRINT])
    def it_sends_bad_dates_to_the_page(admin: Client, url: str):
        assert admin.get(url + "?start=2027-02-10")["Location"] == PAGE + "?start=2027-02-10"


def describe_the_print_page():
    def it_shows_the_pages_numbers(admin: Client, counted: None):
        sheet = admin.get(PRINT)
        page = _page(admin)
        assert sheet.context["page"] == page
        body = sheet.content.decode()
        assert page.answer.headline in body and "Most leave here" in body and "Waiver not signed" in body
        assert "Printed February 9, 2027" in body and "data-tip-value" not in body


def describe_a_step_list():
    def it_measures_each_bar_against_the_first_step():
        first, second = steps([("Asked", 4), ("Booked", 3), ("Came", 3)])
        assert first == Step(1, "Asked", 4, 1, "75.0", "25.0", True, "1 left here · 25% of them")
        assert (second.left, second.is_worst, second.kept_fill, second.left_fill) == (0, False, "75.0", "0.0")

    def it_never_says_fewer_than_nobody_left():
        assert steps([("Asked", 2), ("Booked", 3)])[0].left == 0
