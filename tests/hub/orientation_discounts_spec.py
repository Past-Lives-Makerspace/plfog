"""The Discounts tab on the Orientations page (#1856, part 3): who opens it, the period and filters, the figures,
the bookings table, the CSV and the print page. What counts at all is ``discounted_bookings_spec.py``'s."""

from __future__ import annotations

import csv
import html
import io
import re
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from membership.models import AdminCapability, Equipment, Guild, Member, OrientationBooking, OrientationType
from tests.billing.factories import PaymentRefundFactory
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

PACIFIC = ZoneInfo("America/Los_Angeles")
PAGE = reverse("hub_orientation_discounts")
CSV = reverse("hub_orientation_discounts_csv")
PRINT = reverse("hub_orientation_discounts_print")
ROADS = (PAGE, CSV, PRINT)
# "Today" for every spec here: 9 December 2026 in Portland, so the tab opens on December 2026.
TODAY = datetime(2026, 12, 9, 12, 0, tzinfo=PACIFIC)
PERCENTS = {"percent": 50, "first": 25}


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("django.utils.timezone.now", lambda: TODAY.astimezone(UTC))


def _login(client: Client, username: str = "viewer", **member_fields: Any) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    Member.objects.filter(pk=user.member.pk).update(**member_fields)
    user.member.refresh_from_db()
    user.member.sync_user_permissions()
    client.login(username=username, password="pass")
    return Member.objects.get(pk=user.member.pk)


@pytest.fixture
def admin(client: Client) -> Client:
    _login(client, "admin", fog_role=Member.FogRole.ADMIN)
    return client


def _type(owner: Guild | Equipment, name: str = "Lathe") -> OrientationType:
    owned = {"guild": None, "equipment": owner} if isinstance(owner, Equipment) else {"guild": owner}
    return OrientationTypeFactory(name=name, price_cents=5000, **owned)


def _at(day: date, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PACIFIC)


def _give(
    orientation_type: OrientationType,
    *,
    kind: str = "percent",
    paid: int = 2500,
    on: date | datetime = date(2026, 12, 5),
    member: str | Member = "Wren Ashdown",
    **fields: Any,
) -> OrientationBooking:
    """A discount given: a $50 booking of ``kind`` with ``paid`` cents in hand since ``on``."""
    at = on if isinstance(on, datetime) else _at(on)
    return OrientationBookingFactory(
        slot=OrientationSlotFactory(orientation_type=orientation_type, guild=orientation_type.guild),
        member=member if isinstance(member, Member) else MemberFactory(full_legal_name=member),
        **{
            "status": OrientationBooking.Status.CONFIRMED,
            "regular_price_cents": 5000,
            "discount_kind": kind,
            "discount_percent": PERCENTS.get(kind),
            "amount_paid_cents": paid,
            "paid_at": at if paid else None,
            "confirmed_at": at,
            **fields,
        },
    )


def _html(client: Client, url: str = PAGE, **query: str) -> str:
    response = client.get(url, query)
    assert response.status_code == 200
    return html.unescape(response.content.decode())


def _csv(client: Client, **query: str) -> list[dict[str, str]]:
    response = client.get(CSV, query)
    assert response.status_code == 200
    return list(csv.DictReader(io.StringIO(response.content.decode())))


def _tiles(client: Client, **query: str) -> dict[str, tuple[str, str]]:
    return {t.key: (t.value_label, t.delta.text) for t in client.get(PAGE, query).context["page"].tiles}


def _rows(page: str) -> list[int]:
    return [int(pk) for pk in re.findall(r'data-discount-row="(\d+)"', page)]


def describe_who_opens_it():
    @pytest.mark.parametrize("url", ROADS)
    def it_refuses_a_member_who_runs_nothing(client: Client, url: str):
        _login(client)
        assert client.get(url).status_code == 403

    @pytest.mark.parametrize("url", ROADS)
    def it_sends_a_signed_out_visitor_to_sign_in(client: Client, url: str):
        assert client.get(url).status_code == 302

    @pytest.mark.parametrize("url", ROADS)
    def it_refuses_an_admin_previewing_as_a_member(admin: Client, url: str):
        _give(_type(GuildFactory(name="Woodshop")))
        assert admin.get(url).status_code == 200
        session = admin.session
        session["view_as_role"] = "member"
        session.save()
        assert admin.get(url).status_code == 403

    @pytest.mark.parametrize("fields", [{"fog_role": Member.FogRole.ADMIN}, {}])
    def it_puts_the_tab_on_Orientations_only_for_whoever_may_open_it(client: Client, fields: dict[str, Any]):
        _login(client, **fields)
        page = _html(client, reverse("hub_orientations"))
        assert (f'href="{PAGE}"' in page) is bool(fields)
        assert client.get(PAGE).status_code == (200 if fields else 403)

    def it_lights_Orientations_in_the_sidebar(admin: Client):
        assert re.search(rf'<a href="{reverse("hub_orientations")}" class="hub-sidebar__link active"', _html(admin))


def describe_what_each_viewer_sees():
    @pytest.fixture
    def given() -> dict[str, Any]:
        wood, clay = GuildFactory(name="Woodshop"), GuildFactory(name="Ceramics")
        saw, lathe = EquipmentFactory(name="Table Saw", guild=wood), EquipmentFactory(name="Old Lathe")
        return {
            "wood": wood,
            "saw": saw,
            "lathe": lathe,
            "bookings": {
                "wood": _give(_type(wood)).pk,
                "clay": _give(_type(clay)).pk,
                "saw": _give(_type(saw)).pk,
                "lathe": _give(_type(lathe)).pk,
            },
        }

    def _sees(client: Client, given: dict[str, Any]) -> set[str]:
        names = {pk: name for name, pk in given["bookings"].items()}
        on_page = {names[pk] for pk in _rows(_html(client))}
        assert {names[pk] for pk in _rows(_html(client, PRINT))} == on_page
        assert len(_csv(client)) == len(on_page)
        return on_page

    def _options(client: Client) -> list[str]:
        response = client.get(PAGE)
        labels = [label for _, label in response.context["form"].fields["guild"].choices]
        assert ('name="guild"' in response.content.decode()) is (len(labels) > 2)
        return labels[1:]

    def it_is_every_guild_and_tool_for_an_admin(admin: Client, given: dict[str, Any]):
        assert _sees(admin, given) == {"wood", "clay", "saw", "lathe"}
        assert _options(admin) == ["Ceramics", "Old Lathe", "Woodshop"]

    @pytest.mark.parametrize("lead", [True, False])
    def it_is_a_leads_or_staffers_guild_with_its_equipment(client: Client, given: dict[str, Any], lead: bool):
        member = _login(client)
        if lead:
            Guild.objects.filter(pk=given["wood"].pk).update(guild_lead=member)
        else:
            GuildStaffMembershipFactory(guild=given["wood"], member=member)
        assert _sees(client, given) == {"wood", "saw"}
        # One guild is nothing to filter by, so the filter is not there.
        assert _options(client) == ["Woodshop"]

    def it_is_an_equipment_managers_own_equipment(client: Client, given: dict[str, Any]):
        member = _login(client)
        EquipmentStaffMembershipFactory(equipment=given["saw"], member=member)
        assert _sees(client, given) == {"saw"}
        EquipmentStaffMembershipFactory(equipment=given["lathe"], member=member)
        assert _sees(client, given) == {"saw", "lathe"}
        assert _options(client) == ["Old Lathe", "Woodshop"]

    def it_is_all_equipment_for_the_equipment_capability(client: Client, given: dict[str, Any]):
        _login(client).admin_capabilities.create(capability=AdminCapability.Capability.EQUIPMENT)
        assert _sees(client, given) == {"saw", "lathe"}

    @pytest.mark.parametrize("url", ROADS)
    def it_refuses_a_crafted_filter_for_a_guild_they_do_not_run(client: Client, given: dict[str, Any], url: str):
        member = _login(client)
        Guild.objects.filter(pk=given["wood"].pk).update(guild_lead=member)
        clay = Guild.objects.get(name="Ceramics")
        for crafted in (str(clay.pk), f"equipment-{given['lathe'].pk}", f"equipment-{given['saw'].pk}", "x"):
            response = client.get(url, {"guild": crafted}, follow=True)
            page = html.unescape(response.content.decode())
            assert "Pick a guild from the list." in page
            assert _rows(page) == []
            assert "Ceramics" not in page.split("data-discounts-report")[1]


def describe_the_period():
    def it_opens_on_this_month_and_keeps_to_it(admin: Client):
        lathe = _type(GuildFactory())
        ours = _give(lathe, on=_at(date(2026, 12, 1), 0))
        last = _give(lathe, on=_at(date(2026, 12, 31), 23, 59))
        _give(lathe, on=_at(date(2026, 11, 30), 23, 59))
        _give(lathe, on=_at(date(2027, 1, 1), 0))
        page = _html(admin)
        assert "December 2026</h2>" in page
        assert "December 1 to December 31, 2026 · compared with November 2026" in page
        assert _rows(page) == [last.pk, ours.pk]

    def it_keeps_to_Portland_days_across_a_clock_change(admin: Client):
        lathe = _type(GuildFactory())
        # Clocks went back on 1 November 2026: the first hours are on UTC-7, the last on UTC-8.
        first = _give(lathe, on=datetime(2026, 11, 1, 7, 0, tzinfo=UTC))
        last = _give(lathe, on=datetime(2026, 12, 1, 7, 59, tzinfo=UTC))
        _give(lathe, on=datetime(2026, 11, 1, 6, 59, tzinfo=UTC))
        _give(lathe, on=datetime(2026, 12, 1, 8, 0, tzinfo=UTC))
        assert _rows(_html(admin, month="2026-11")) == [last.pk, first.pk]
        assert _rows(_html(admin, start="2026-11-01", end="2026-11-01")) == [first.pk]
        assert _csv(admin, month="2026-11")[0]["Date"] == "2026-11-30"

    def it_compares_with_the_month_before(admin: Client):
        lathe = _type(GuildFactory())
        _give(lathe, on=date(2026, 11, 3), paid=4000)
        _give(lathe, paid=2500)
        _give(lathe, paid=4000)
        assert _tiles(admin) == {
            "discount": ("$35", "▲ $25 vs November"),
            "bookings": ("2", "▲ 1 vs November"),
            "paid": ("$65", "▲ $25 vs November"),
        }

    def it_compares_a_range_with_the_same_number_of_days_before(admin: Client):
        lathe = _type(GuildFactory())
        _give(lathe, on=date(2026, 12, 2), paid=0, kind="sliding")
        _give(lathe, on=date(2026, 11, 30), paid=2500)
        _give(lathe, on=date(2026, 11, 28), paid=2500)
        assert _tiles(admin, start="2026-12-01", end="2026-12-02") == {
            "discount": ("$50", "▲ $25 vs the previous 2 days"),
            "bookings": ("1", "Same as the previous 2 days"),
            "paid": ("$0", "▼ $25 vs the previous 2 days"),
        }

    def it_offers_months_back_to_the_viewers_first_discount(client: Client):
        wood = GuildFactory(guild_lead=_login(client))
        _give(_type(wood), on=date(2025, 3, 3))
        _give(_type(GuildFactory()), on=date(2024, 1, 3))
        choices = client.get(PAGE).context["form"].fields["month"].choices
        assert (choices[0][0], choices[-1][0]) == ("2026-12", "2025-03")

    @pytest.mark.parametrize("url", [CSV, PRINT])
    def it_sends_a_bad_range_on_a_download_back_to_the_tab(admin: Client, url: str):
        response = admin.get(url, {"start": "2026-02-10", "end": "2026-02-01"})
        assert (response.status_code, response["Location"]) == (302, f"{PAGE}?start=2026-02-10&end=2026-02-01")
        page = _html(admin, start="2026-02-10", end="2026-02-01")
        assert "From must be on or before To." in page
        assert "data-discounts-report-csv" not in page


def describe_the_filters():
    @pytest.fixture
    def given() -> dict[str, Any]:
        wood, clay, lathe = GuildFactory(name="Woodshop"), GuildFactory(name="Clay"), EquipmentFactory(name="Lathe")
        types = {"wood": _type(wood), "clay": _type(clay), "lathe": _type(lathe)}
        for owner in types.values():
            _give(owner, kind="percent")
            _give(owner, kind="sliding", paid=1000)
        return {"wood": str(wood.pk), "clay": str(clay.pk), "lathe": f"equipment-{lathe.pk}"}

    @pytest.mark.parametrize(("owner", "name"), [("wood", "Woodshop"), ("lathe", "Lathe")])
    def it_narrows_to_one_guild_or_one_tool(admin: Client, given: dict[str, str], owner: str, name: str):
        report = admin.get(PAGE, {"guild": given[owner]}).context["page"]
        assert [row.name for row in report.owners.rows] == [name]
        assert (report.totals.bookings, report.totals.discount_cents, report.owners.foot) == (2, 6500, None)
        assert {row["Guild"] for row in _csv(admin, guild=given[owner])} == {name}

    def it_narrows_to_one_type_and_names_no_other(admin: Client, given: dict[str, str]):
        report = admin.get(PAGE, {"kind": "sliding"}).context["page"]
        assert [(part.name, part.value, part.share) for part in report.split] == [("Sliding scale time", 3, 100)]
        assert report.totals.discount_cents == 12000

    def it_combines_them_with_the_period(admin: Client, given: dict[str, str]):
        _give(OrientationType.objects.get(guild_id=given["clay"]), kind="sliding", on=date(2026, 11, 2))
        rows = _csv(admin, guild=given["clay"], kind="sliding", start="2026-11-01", end="2026-11-30")
        assert [(row["Date"], row["Guild"], row["Discount type"]) for row in rows] == [
            ("2026-11-02", "Clay", "Sliding scale time")
        ]

    @pytest.mark.parametrize("period", [{"month": "2026-12"}, {"start": "2026-10-01", "end": "2026-12-31"}])
    def it_carries_the_period_and_filters_through_every_link_and_form(
        admin: Client, given: dict[str, str], period: dict[str, str]
    ):
        filters = {"guild": given["wood"], "kind": "percent"}
        lathe = OrientationType.objects.get(guild_id=given["wood"])
        for _ in range(30):
            _give(lathe)
        page = _html(admin, **period, **filters)
        report = page[page.index('<div class="pl-report"') : page.index("js/reports.js")]
        links = [dict(parse_qsl(urlsplit(href).query)) for href in re.findall(r'href="([^"#]*\?[^"]*)"', report)]
        assert links
        for link in links:
            assert {key: link[key] for key in filters} == filters
        steps = [link for link in links if link.keys() == {"month", "guild", "kind"}]
        assert steps
        for road in (CSV, PRINT):
            assert dict(parse_qsl(re.findall(rf'href="{road}\?([^"]*)"', report)[0])) == {**period, **filters}
        hidden = r'<input type="hidden" name="(\w+)" value="([^"]*)">'
        forms = [dict(re.findall(hidden, form)) for form in re.findall(r"<form.*?</form>", report, re.S)]
        assert forms == [filters, filters, period]

    def it_opens_the_print_page_named_for_what_was_chosen(admin: Client, given: dict[str, str]):
        page = _html(admin, PRINT, guild=given["wood"], kind="percent")
        assert "Past Lives Makerspace · Woodshop" in page
        assert "Only discounts of the type Percent off time" in page

    def it_refuses_a_type_it_does_not_know(admin: Client):
        assert "Pick a discount type from the list." in _html(admin, kind="coupon")


def describe_the_figures():
    def it_splits_by_type_and_ranks_guilds_and_orientations(admin: Client):
        wood, clay = GuildFactory(name="Woodshop"), GuildFactory(name="Clay")
        saw = EquipmentFactory(name="Table Saw", guild=wood)
        lathe, safety, wheel = _type(wood, "Lathe"), _type(saw, "Safety"), _type(clay, "Wheel")
        _give(lathe, kind="percent", paid=2500)
        _give(safety, kind="sliding", paid=0)
        _give(wheel, kind="first", paid=3750)
        _give(wheel, kind="bill", paid=4000)
        report = admin.get(PAGE).context["page"]
        assert [(p.name, p.value_label, p.share, p.slot) for p in report.split] == [
            ("Sliding scale time", "1 booking", 25, "1"),
            ("Percent off time", "1 booking", 25, "2"),
            ("Bill below the regular price", "1 booking", 25, "3"),
            ("First orientation", "1 booking", 25, "4"),
        ]
        assert report.split[0].tip_more == "$50 off · 25% of 4 bookings"
        assert [(r.name, r.value_label, r.meta, r.share, r.fill) for r in report.owners.rows] == [
            ("Woodshop", "$75", "2 bookings", 77, "100.0"),
            ("Clay", "$22.50", "2 bookings", 23, "30.0"),
        ]
        assert report.owners.foot == ("Total", "$97.50")
        assert [(r.name, r.value_label, r.tip_more) for r in report.types.rows] == [
            ("Safety, Table Saw", "$50", "1 booking · 51% of all discounts"),
            ("Lathe, Woodshop", "$25", "1 booking · 26% of all discounts"),
            ("Wheel, Clay", "$22.50", "2 bookings · 23% of all discounts"),
        ]
        assert "All types" in _html(admin)

    def it_keeps_two_tools_of_one_name_apart(admin: Client):
        for paid in (1000, 2000):
            _give(_type(EquipmentFactory(name="Bandsaw")), paid=paid)
        report = admin.get(PAGE).context["page"]
        assert [(row.name, row.value_label) for row in report.owners.rows] == [("Bandsaw", "$40"), ("Bandsaw", "$30")]

    def it_shares_out_nothing_when_every_member_paid_the_regular_price_or_more(admin: Client):
        lathe = _type(GuildFactory())
        _give(lathe, kind="sliding", paid=5000)
        _give(lathe, kind="sliding", paid=8000)
        page = admin.get(PAGE)
        report = page.context["page"]
        assert (report.totals.bookings, report.totals.discount_cents, report.totals.paid_cents) == (2, 0, 13000)
        assert not report.types.shows_share
        assert [(row.fill, row.tip_more) for row in report.types.rows] == [("0.0", "2 bookings")]
        assert ">Share<" not in page.content.decode()

    def it_adds_a_row_a_month_only_when_the_period_covers_more_than_one(admin: Client):
        lathe = _type(GuildFactory())
        _give(lathe, on=_at(date(2026, 10, 31), 23, 30))
        _give(lathe, paid=0, kind="sliding")
        _give(lathe)
        report = admin.get(PAGE, {"start": "2026-10-01", "end": "2026-12-31"}).context["page"]
        assert [(m.label, m.bookings, m.paid, m.discount) for m in report.months] == [
            ("October 2026", 1, "$25", "$25"),
            ("December 2026", 2, "$25", "$75"),
        ]
        assert "data-discounts-months" not in _html(admin)
        assert "data-discounts-months" not in _html(admin, start="2026-12-02", end="2026-12-08")

    def it_leaves_out_what_was_refunded_in_full(admin: Client):
        booking = _give(_type(GuildFactory()))
        PaymentRefundFactory(registration=None, orientation_booking=booking, amount_cents=2500, status="succeeded")
        page = _html(admin)
        assert "No Discounts to Report in December 2026" in page
        assert "Bookings refunded in full or still waiting on payment are not counted." in page

    def it_counts_a_booking_once_for_a_lead_who_is_also_staff(client: Client):
        lead = _login(client)
        guild = GuildFactory(guild_lead=lead)
        for role in ("co_lead", "orienter"):
            GuildStaffMembershipFactory(guild=guild, member=lead, role=role)
        _give(_type(guild))
        assert _tiles(client)["bookings"][0] == "1"


def describe_an_empty_report():
    def it_says_there_were_none_in_the_period(admin: Client):
        page = _html(admin)
        assert "No Discounts to Report in December 2026" in page
        assert "There are no orientation discounts to report in December 2026." in page
        assert "data-discounts-report-totals" not in page
        assert "data-discounts-clear" not in page
        assert "data-discounts-report-csv" in page
        assert _csv(admin) == []
        assert "There are no orientation discounts to report in December 2026." in _html(admin, PRINT)

    def it_names_a_single_empty_day_once(admin: Client):
        page = _html(admin, start="2026-11-03", end="2026-11-03")
        assert "No Discounts to Report on November 3, 2026" in page
        assert "to November 3" not in page

    def it_says_there_were_none_for_the_filters_and_clears_them(admin: Client):
        wood = GuildFactory(name="Woodshop")
        _give(_type(wood))
        _give(_type(GuildFactory(name="Clay")))
        page = _html(admin, month="2026-12", guild=str(wood.pk), kind="bill")
        assert "No Discounts to Report for These Filters" in page
        assert (
            "There are no discounts of the type Bill below the regular price to report for Woodshop in December 2026."
            in page
        )
        assert 'href="?month=2026-12" class="hub-btn hub-btn--sm pl-discounts-clear"' in page
        assert "data-discounts-clear" not in _html(admin, PRINT, guild=str(wood.pk), kind="bill")


def describe_the_bookings_table():
    def it_shows_each_booking_with_its_price_paid_and_discount(admin: Client):
        saw = EquipmentFactory(name="Table Saw", guild=GuildFactory(name="Woodshop"))
        booking = _give(_type(saw, "Safety"), paid=2550)
        row = _html(admin).split(f'data-discount-row="{booking.pk}"')[1].split("</tr>")[0]
        text = " ".join(re.sub(r"<[^>]+>", " ", row.split(">", 1)[1]).split())
        assert text == "Dec 5, 2026 Wren Ashdown Safety, Table Saw Woodshop Percent off time (50%) $50 $25.50 $24.50"

    def it_links_a_member_to_the_booking_but_not_the_viewers_own(client: Client):
        lead = _login(client, full_legal_name="Quinn Lead")
        lathe = _type(GuildFactory(guild_lead=lead))
        theirs, mine = _give(lathe), _give(lathe, member=lead)
        page = _html(client)
        assert f'<a href="{reverse("hub_orientation_respond", args=[theirs.pk])}">Wren Ashdown</a>' in page
        assert reverse("hub_orientation_respond", args=[mine.pk]) not in page
        assert ">You</td>" in page
        assert "Quinn Lead" in _html(client, PRINT)

    def it_names_a_member_with_no_account(admin: Client):
        _give(_type(GuildFactory()), member=MemberFactory(full_legal_name="Ivy Paper", user=None))
        for page in (_html(admin), _html(admin, PRINT)):
            assert "Ivy Paper" in page
        assert _csv(admin)[0]["Member"] == "Ivy Paper"

    def it_opens_for_a_viewer_with_no_member_record(client: Client):
        MembershipPlanFactory()
        user = User.objects.create_superuser(username="root", password="pass", email="root@example.com")
        Member.objects.filter(user=user).delete()
        client.login(username="root", password="pass")
        _give(_type(GuildFactory()))
        response = client.get(PAGE)
        assert response.status_code == (200 if response.wsgi_request.view_as.is_admin else 403)

    @pytest.mark.parametrize(
        ("sort", "direction", "order"),
        [
            ("member__full_legal_name", "asc", "abc"),
            ("discount_cents", "desc", "bca"),
            ("amount_paid_cents", "desc", "acb"),
            ("discounted_at", "asc", "cab"),
            ("orientation_type__name", "asc", "cba"),
            ("nonsense", "desc", "bac"),
        ],
    )
    def it_sorts_by_a_column_and_ignores_one_it_does_not_know(admin: Client, sort: str, direction: str, order: str):
        guild = GuildFactory()
        pks = {
            _give(_type(guild, "Z"), member="Ada", paid=4000, on=date(2026, 12, 4)).pk: "a",
            _give(_type(guild, "Y"), member="Bo", paid=0, kind="sliding", on=date(2026, 12, 6)).pk: "b",
            _give(_type(guild, "X"), member="Cy", paid=2500, on=date(2026, 12, 2)).pk: "c",
        }
        assert "".join(pks[pk] for pk in _rows(_html(admin, sort=sort, dir=direction))) == order

    def it_never_repeats_or_drops_a_row_across_pages_of_a_tie(admin: Client):
        lathe = _type(GuildFactory())
        given = {_give(lathe, member=f"Member {n}").pk for n in range(30)}
        for sort in ("discount_kind", "discounted_at"):
            pages = [_rows(_html(admin, sort=sort, page=str(number))) for number in (1, 2)]
            assert [len(page) for page in pages] == [25, 5]
            assert set(pages[0] + pages[1]) == given
        assert len(_rows(_html(admin, PRINT))) == len(_csv(admin)) == 30


def describe_the_CSV():
    def it_has_a_row_a_booking_with_the_guild_and_status(admin: Client):
        saw = EquipmentFactory(name="Table Saw", guild=GuildFactory(name="Woodshop"))
        _give(_type(saw, "Safety"), status=OrientationBooking.Status.NO_SHOW)
        _give(_type(EquipmentFactory(name="Old Lathe"), "Basics"), kind="sliding", paid=0, on=date(2026, 12, 6))
        response = admin.get(CSV)
        assert response["Content-Disposition"] == 'attachment; filename="orientation-discounts-2026-12.csv"'
        assert response.content.decode().splitlines() == [
            "Date,Member,Orientation,Guild,Discount type,Regular price,Paid,Discount,Status",
            "2026-12-06,Wren Ashdown,Basics,Old Lathe,Sliding scale time,50.00,0.00,50.00,Confirmed",
            '2026-12-05,Wren Ashdown,"Safety, Table Saw",Woodshop,Percent off time (50%),50.00,25.00,25.00,No-show',
        ]

    def it_opens_typed_names_as_text_never_as_a_formula(admin: Client):
        guild = GuildFactory(name="@Guild")
        _give(_type(guild, "+Lathe"), member='=HYPERLINK("http://x")')
        (row,) = _csv(admin)
        assert (row["Member"], row["Orientation"], row["Guild"]) == ('\'=HYPERLINK("http://x")', "'+Lathe", "'@Guild")


def describe_the_cost():
    @pytest.mark.parametrize("url", ROADS)
    def it_takes_the_same_queries_for_one_booking_as_for_many(admin: Client, url: str):
        query = {"start": "2026-10-01", "end": "2026-12-31"}

        def _count() -> int:
            with CaptureQueriesContext(
                connection,
            ) as queries:
                assert admin.get(url, query).status_code == 200
            return len(queries)

        saw = EquipmentFactory(guild=GuildFactory())
        _give(_type(saw), on=date(2026, 10, 2))
        _count()
        one = _count()
        for month in (10, 11, 12):
            for owner in (GuildFactory(), EquipmentFactory(), EquipmentFactory(guild=GuildFactory())):
                for kind in ("percent", "first", "sliding", "bill"):
                    _give(_type(owner, f"{kind}{month}"), kind=kind, on=date(2026, month, 2))
        assert _count() == one
