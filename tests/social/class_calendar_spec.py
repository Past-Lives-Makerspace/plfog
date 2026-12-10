"""The Class Calendar (Morlock, 2026-12-09): every public class session on its day, in the Content Calendar's grid."""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, Registration
from membership.models import Member
from social.class_calendar import ClassTile, tiles_between
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in

pytestmark = pytest.mark.django_db

PAGE = reverse("social:class_calendar")
TZ = timezone.get_current_timezone()


def _at(day: datetime.date, hour: int) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ)


def _day(days: int = 12) -> datetime.date:
    return timezone.localdate() + datetime.timedelta(days=days)


def _class(
    day: datetime.date, hour: int = 18, *, status: str = ClassOffering.Status.PUBLISHED, **fields: Any
) -> ClassOffering:
    offering = ClassOfferingFactory(**fields)
    ClassSessionFactory(class_offering=offering, starts_at=_at(day, hour), ends_at=_at(day, hour + 2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=status)
    return ClassOffering.objects.get(pk=offering.pk)


def _member() -> Member:
    return MemberFactory(full_legal_name="Quillon Marbeck")


def _cell(content: str, day: datetime.date) -> str:
    return content.split(f'data-class-day="{day:%Y-%m-%d}"')[1].split("data-class-day=")[0]


def _month(day: datetime.date) -> dict[str, str]:
    return {"month": day.strftime("%Y-%m")}


def describe_tiles_between():
    def it_lists_public_sessions_in_the_window_by_start_with_seats_left():
        day = _day()
        late = _class(day, 18, title="Kilnward Evening", capacity=4)
        early = _class(day, 10, title="Kilnward Morning")
        RegistrationFactory(class_offering=late, status=Registration.Status.CONFIRMED)
        tiles = tiles_between(day, day)
        assert [tile.offering.pk for tile in tiles] == [early.pk, late.pk]
        assert tiles[1].spots_left == 3 and tiles[1].seats == "3 of 4 seats left"
        assert tiles[0].day == day

    def it_leaves_out_drafts_private_classes_and_other_days():
        day = _day()
        _class(day, status=ClassOffering.Status.DRAFT)
        _class(day, is_private=True)
        _class(day + datetime.timedelta(days=1))
        assert tiles_between(day, day) == []


def describe_a_tile():
    def it_is_full_with_no_seat_left_and_says_so():
        offering = _class(_day(), capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        tile = tiles_between(_day(), _day())[0]
        assert tile.is_full and tile.seats == "Full"

    def it_has_no_seat_line_for_a_flexible_class():
        tile = ClassTile(session=_class(_day()).sessions.get(), spots_left=None)
        assert not tile.is_full and tile.seats == ""


def describe_the_page():
    def it_puts_each_class_on_its_day_and_lists_the_month():
        day = _day()
        offering = _class(day, title="Kilnward Wheel Night")
        session = offering.sessions.get()
        content = signed_in(_member()).get(PAGE, _month(day)).content.decode()
        cell = _cell(content, day)
        assert f'data-class-session="{session.pk}"' in cell
        assert f'href="{offering.public_url}"' in cell and 'target="_blank"' in cell
        assert f'data-class-list-session="{session.pk}"' in content
        assert "Kilnward Wheel Night" in content and f"{day:%B}'s Classes" in content

    def it_shows_every_class_on_a_busy_day_with_no_empty_slot():
        day = _day()
        for hour in (9, 12, 15, 18):
            _class(day, hour)
        cell = _cell(signed_in(_member()).get(PAGE, _month(day)).content.decode(), day)
        assert cell.count("data-class-slot") == 4 and "pl-social-month__slot" not in cell

    def it_draws_two_empty_slots_on_a_day_with_no_class():
        day = _day()
        _class(day)
        neighbour = day + datetime.timedelta(days=-1 if day.weekday() > 0 else 1)
        cell = _cell(signed_in(_member()).get(PAGE, _month(day)).content.decode(), neighbour)
        assert cell.count("pl-social-month__slot") == 2 and "data-class-slot" not in cell

    def it_dims_a_full_class_and_says_full_in_its_panel():
        day = _day()
        offering = _class(day, capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        session = offering.sessions.get()
        content = signed_in(_member()).get(PAGE, _month(day)).content.decode()
        assert "pl-social-thumb--full" in content and f'data-class-full="{session.pk}"' in content
        hover = content.split(f'data-class-hover="{session.pk}">')[1].split("</span>\n                </span>")[0]
        assert "Full" in hover

    def it_says_so_for_a_month_with_no_classes_and_links_back_to_this_one():
        content = signed_in(_member()).get(PAGE, {"month": "2099-07"}).content.decode()
        assert "No classes meet in July." in content
        assert ">This Month</a>" in content and "?month=2099-08" in content

    def it_opens_on_its_own_tab_beside_the_content_calendar():
        content = signed_in(_member()).get(PAGE).content.decode()
        assert 'aria-current="page" data-social-tab="classes"' in content
        assert content.index('data-social-tab="calendar"') < content.index('data-social-tab="classes"')

    def it_turns_away_a_signed_out_visitor():
        assert Client().get(PAGE).status_code == 302


def describe_the_page_cost():
    """Review on #1571: each tile's link read its class record with a query of its own."""

    def it_reads_class_records_in_one_query_however_many_classes_there_are():
        day = _day()
        for hour in (9, 10, 12, 14, 16):
            _class(day, hour)
        client = signed_in(_member())
        with CaptureQueriesContext(connection) as seen:
            assert client.get(PAGE, _month(day)).status_code == 200
        reads = [query for query in seen.captured_queries if 'FROM "classes_classrecord"' in query["sql"]]
        assert len(reads) <= 1
