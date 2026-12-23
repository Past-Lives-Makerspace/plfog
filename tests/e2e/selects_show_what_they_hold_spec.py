"""End-to-end: a select whose options Alpine draws shows the value the form holds (#1839).

``x-model`` sets a select's value before ``x-for`` has drawn its options, so the browser fell back to
the first option it could pick: the class date row read 6:00 AM and 1 hour while Add saved 10:00 AM
and 2 hours, and a recipient added to a product's revenue split read Admin while it held a guild. Every scenario reads what is on
screen before it touches a select, because ``select_option`` always fires a change event and so
hides the fault. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import pytest
from django.urls import reverse
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, expect

from classes.factories import ClassOfferingFactory, InstructorFactory, UserFactory
from classes.models import ClassOffering
from membership.models import Guild, Member
from tests.billing.factories import ProductFactory, ProductRevenueSplitFactory
from tests.features import turn_on
from tests.membership.factories import GuildFactory, MembershipPlanFactory

TEACHER_EMAIL = "selects-teacher@example.com"
ADMIN_EMAIL = "selects-admin@example.com"
TIME = "#session-add-time"
DURATION = "#session-add-duration"
RECIPIENTS = "select[x-model='row.recipient']"


@pytest.fixture(autouse=True)
def _settle_before_the_database_is_truncated(page, live_server, transactional_db):
    """Let the browser go quiet before teardown truncates (see class_composer_steps_spec)."""
    yield
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightError:
        pass


def _open_the_date_row(page: Page, live_server, login_via_code) -> None:
    """The Dates step of a draft that already has one session, its instructor signed in."""
    MembershipPlanFactory()
    teacher = InstructorFactory(
        user=UserFactory(username=TEACHER_EMAIL), full_legal_name="Selects Teacher", instructor_slug="selects-teacher"
    )
    offering = ClassOfferingFactory(instructor=teacher, status=ClassOffering.Status.DRAFT, ready=True)
    login_via_code(TEACHER_EMAIL)
    page.goto(f"{live_server.url}{reverse('classes:teach_class_edit', kwargs={'pk': offering.pk})}?step=3")
    expect(page.locator("#session-add-date")).to_be_visible()


def _expect_the_date_row_shows_what_it_holds(page: Page, time: str, duration: str) -> None:
    expect(page.locator(f"{TIME} option:checked")).to_have_text(time)
    expect(page.locator(f"{DURATION} option:checked")).to_have_text(duration)
    shown = page.evaluate(
        "([time, duration]) => [document.querySelector(time).value, Number(document.querySelector(duration).value)]",
        [TIME, DURATION],
    )
    held = page.locator(TIME).evaluate("el => [Alpine.$data(el).newTime, Alpine.$data(el).newDuration]")
    assert shown == held


def _add_date(page: Page, day: str) -> None:
    page.locator("#session-add-date").fill(day)
    page.locator(".session-cal__add-btn").click()


def _expect_added(page: Page, n: int, starts_at: str, ends_at: str) -> None:
    """The nth session the form will post, counted from the one the draft came with."""
    expect(page.locator(f"input[name='sessions-{n}-starts_at']")).to_have_value(starts_at)
    expect(page.locator(f"input[name='sessions-{n}-ends_at']")).to_have_value(ends_at)


def _login_as_admin(login_via_code) -> None:
    turn_on("my_tab")
    MembershipPlanFactory()
    login_via_code(ADMIN_EMAIL)
    member = Member.objects.get(user__username=ADMIN_EMAIL)
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()


def _expect_recipients(page: Page, *guilds: Guild) -> None:
    """One row for Admin and one per guild, in any order, each select showing the recipient its row holds."""
    selects = page.locator(RECIPIENTS)
    expect(selects).to_have_count(len(guilds) + 1)
    held = selects.first.evaluate("el => Alpine.$data(el).rows.map(row => row.recipient)")
    assert set(held) == {"admin", *(f"guild:{guild.pk}" for guild in guilds)}
    for n, value in enumerate(held):
        expect(selects.nth(n)).to_have_value(value)


def describe_the_class_date_row():
    def it_opens_on_the_time_and_length_that_add_saves(live_server, page, login_via_code):
        _open_the_date_row(page, live_server, login_via_code)
        _expect_the_date_row_shows_what_it_holds(page, "10:00 AM", "2 hours")

        _add_date(page, "2027-03-01")

        _expect_added(page, 1, "2027-03-01T10:00", "2027-03-01T12:00")
        _expect_the_date_row_shows_what_it_holds(page, "10:00 AM", "2 hours")

    def it_adds_the_picked_length_and_shows_the_defaults_again_after(live_server, page, login_via_code):
        _open_the_date_row(page, live_server, login_via_code)
        page.locator(TIME).select_option("14:00")
        page.locator(DURATION).select_option("1")
        _expect_the_date_row_shows_what_it_holds(page, "2:00 PM", "1 hour")

        _add_date(page, "2027-03-01")

        _expect_added(page, 1, "2027-03-01T14:00", "2027-03-01T15:00")
        _expect_the_date_row_shows_what_it_holds(page, "10:00 AM", "2 hours")

        _add_date(page, "2027-03-02")

        _expect_added(page, 2, "2027-03-02T10:00", "2027-03-02T12:00")


def describe_the_revenue_split():
    def it_shows_each_rows_recipient_on_a_new_guild_product(live_server, page, login_via_code):
        first, own = GuildFactory(name="Ash Guild"), GuildFactory(name="Birch Guild")
        _login_as_admin(login_via_code)
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[own.slug])}")
        page.get_by_role("button", name="Buyables").click()

        page.get_by_role("button", name="Add Product").click()

        _expect_recipients(page, own)
        page.get_by_role("button", name="Add recipient").click()
        _expect_recipients(page, own, first)

    def it_shows_all_three_recipients_of_a_saved_product(live_server, page, login_via_code):
        own, second = GuildFactory(name="Birch Guild"), GuildFactory(name="Ash Guild")
        product = ProductFactory(name="Oak offcut", guild=own)
        product.splits.filter(guild=own).update(percent=50)
        ProductRevenueSplitFactory(product=product, guild=second, percent=30)
        _login_as_admin(login_via_code)
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[own.slug])}")
        page.get_by_role("button", name="Buyables").click()

        page.get_by_role("button", name="Edit Oak offcut").click()

        _expect_recipients(page, own, second)
