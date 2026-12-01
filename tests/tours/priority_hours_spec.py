"""Priority Hours (#1393): inside a guide's window, a time nobody has booked goes to that guide first.

Felix (2026-11-30): Morlock, the founder, wants first pick of tours Monday and Tuesday 10 to 4. Built
as an admin setting on the Tours Settings tab, not code naming him. Inside a window, an unbooked
time goes to the priority guide whenever they can give it (their own hours, not busy, not a day
off, their notice allows); when they cannot, the others fill in as before (#1312). A time already
booked with another guide stays theirs. Two priority guides who can both give a time: fewest tours.
"""

from __future__ import annotations

import threading
import time as clock
from datetime import UTC, date, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import (
    TourBookingFactory,
    TourCalendarConnectionFactory,
    TourDayOffFactory,
    TourHoursFactory,
    local,
)
from tours import booking as booking_service
from tours.availability import open_tour_at, open_tours, tour_at
from tours.booking import TourUnavailableError, Visitor, book_tour
from tours.models import FacilityTourSettings, TourBooking, TourGuideSettings, TourPriorityHours
from tours.picker import build_picker

pytestmark = pytest.mark.django_db

# 2030-01-07 is a Monday; tours run Tuesday the 8th, 4:00 and 5:00 PM.
NOW = local(date(2030, 1, 7), 9)
TUESDAY = date(2030, 1, 8)
NEXT_TUESDAY = TUESDAY + timedelta(days=7)
FOUR = local(TUESDAY, 16)
FIVE = local(TUESDAY, 17)
SETTINGS = reverse("tours:settings")
SAVE = reverse("tours:priority_hours_save")
AUTOSAVE = {"HTTP_X_AUTOSAVE": "1"}


@pytest.fixture
def amber() -> Member:
    """Morlock's part: Tuesday 4:00 to 6:00 PM, posted first, with a tour booked next week."""
    member = make_guide(full_legal_name="Amber Capwell")
    TourHoursFactory(guide=member)
    TourBookingFactory(guide=member, starts_at=local(NEXT_TUESDAY, 16))
    return member


@pytest.fixture
def dayzie() -> Member:
    """The very same Tuesday hours and no tours booked, so the fewest tours rule picks her."""
    member = make_guide(full_legal_name="Dayzie Dee")
    TourHoursFactory(guide=member)
    return member


def _priority(guide: Member, start: int = 16, end: int = 18, weekday: int = 1) -> TourPriorityHours:
    return TourPriorityHours.objects.create(guide=guide, weekday=weekday, start_time=time(start), end_time=time(end))


def _guides_on_tuesday(now: Any = NOW) -> list[str]:
    return [tour.guide.greeting_name.split()[0] for tour in open_tours(TUESDAY, TUESDAY, now=now)]


def describe_who_gets_a_time_nobody_has_booked():
    def it_goes_to_the_fewest_tours_without_priority(amber: Member, dayzie: Member):
        assert _guides_on_tuesday() == ["Dayzie", "Dayzie"]

    def it_goes_to_the_priority_guide_inside_the_window(amber: Member, dayzie: Member):
        _priority(amber)
        assert _guides_on_tuesday() == ["Amber", "Amber"]

    def it_counts_only_tours_wholly_inside_the_window(amber: Member, dayzie: Member):
        _priority(amber, start=16, end=17)
        assert _guides_on_tuesday() == ["Amber", "Dayzie"]

    def it_ignores_a_window_on_another_day(amber: Member, dayzie: Member):
        _priority(amber, weekday=0)
        assert _guides_on_tuesday() == ["Dayzie", "Dayzie"]

    def it_falls_back_when_the_priority_guide_is_off(amber: Member, dayzie: Member):
        _priority(amber)
        TourDayOffFactory(guide=amber, starts_on=TUESDAY, ends_on=TUESDAY)
        assert _guides_on_tuesday() == ["Dayzie", "Dayzie"]

    @pytest.mark.usefixtures("google_on")
    def it_falls_back_when_the_priority_guide_is_busy(amber: Member, dayzie: Member):
        _priority(amber)
        start = local(TUESDAY, 16, 30).astimezone(UTC)
        TourCalendarConnectionFactory(
            guide=amber,
            busy_spans=[[start.isoformat(), (start + timedelta(minutes=15)).isoformat()]],
            busy_checked_at=timezone.now(),
        )
        assert _guides_on_tuesday() == ["Dayzie", "Amber"]

    def it_falls_back_inside_the_priority_guides_notice(amber: Member, dayzie: Member):
        _priority(amber)
        TourGuideSettings.objects.create(guide=amber, min_notice_minutes=48 * 60)
        assert _guides_on_tuesday() == ["Dayzie", "Dayzie"]

    def it_never_moves_a_time_already_booked_with_another_guide(amber: Member, dayzie: Member):
        TourBookingFactory(guide=dayzie, starts_at=FOUR)
        _priority(amber)
        assert _guides_on_tuesday() == ["Dayzie", "Amber"]

    def it_gives_two_priority_guides_time_by_fewest_tours(amber: Member, dayzie: Member):
        _priority(amber)
        _priority(dayzie)
        assert _guides_on_tuesday() == ["Dayzie", "Dayzie"]

    def it_leaves_staff_every_guides_tour(amber: Member, dayzie: Member):
        _priority(amber)
        assert len(open_tours(TUESDAY, TUESDAY, now=NOW, staff=True)) == 4

    def it_refuses_the_other_guides_tour_to_a_visitor(amber: Member, dayzie: Member):
        _priority(amber)
        assert open_tour_at(dayzie, FOUR, now=NOW) is None
        assert open_tour_at(amber, FOUR, now=NOW) is not None
        tour = tour_at(FOUR, now=NOW)
        assert tour is not None and tour.guide == amber

    def it_is_who_the_kiosk_names(amber: Member, dayzie: Member):
        _priority(amber)
        times = build_picker(open_tours(TUESDAY, TUESDAY, now=NOW, guide_notice=False), "", name_guides=True).times
        assert [choice.guide_name for choice in times] == ["Amber", "Amber"]

    def it_books_the_priority_guide(amber: Member, dayzie: Member):
        _priority(amber)
        visitor = Visitor(name="Sam Rivera", email="sam@example.com", phone="", party_size=2)
        assert book_tour(guide=dayzie, starts_at=FOUR, visitor=visitor, now=NOW).guide == amber

    def it_skips_the_tours_count_when_one_priority_guide_decides(
        amber: Member, dayzie: Member, django_assert_num_queries: Any
    ):
        _priority(amber)
        FacilityTourSettings.load()
        # Settings, hours, bookings, busy time (three), the guides' notice, then the Priority Hours.
        with django_assert_num_queries(8):
            open_tours(TUESDAY, TUESDAY, now=NOW)


def describe_the_window():
    def it_holds_a_tour_inside_it_on_its_weekday():
        window = TourPriorityHours(weekday=1, start_time=time(10), end_time=time(16))
        assert window.holds(local(TUESDAY, 10), local(TUESDAY, 11))
        assert window.holds(local(TUESDAY, 15), local(TUESDAY, 16))
        assert not window.holds(local(TUESDAY, 15, 30), local(TUESDAY, 16, 30))
        assert not window.holds(local(TUESDAY, 9, 30), local(TUESDAY, 10, 30))
        assert not window.holds(local(TUESDAY + timedelta(days=1), 10), local(TUESDAY + timedelta(days=1), 11))

    def it_names_itself(amber: Member):
        assert str(_priority(amber)) == f"{amber} Tuesday 16:00 to 18:00"


@pytest.mark.postgres_only
@pytest.mark.django_db(transaction=True)
def it_ends_two_racing_visitors_on_the_priority_guide():
    """Dayzie posted second and has a tour booked; her priority still wins both racing bookings (one lock)."""
    amber = make_guide(full_legal_name="Amber Capwell")
    dayzie = make_guide(full_legal_name="Dayzie Dee")
    for member in (amber, dayzie):
        TourHoursFactory(guide=member)
    TourBookingFactory(guide=dayzie, starts_at=local(NEXT_TUESDAY, 16))
    _priority(dayzie)
    FacilityTourSettings.load()
    real_tour_at = booking_service.tour_at
    gate = threading.Barrier(2)
    outcomes: list[str] = []

    def slow_tour_at(*args: Any, **kwargs: Any) -> Any:
        tour = real_tour_at(*args, **kwargs)
        clock.sleep(0.3)
        return tour

    def visitor(member: Member, email: str) -> None:
        try:
            gate.wait()
            visitor = Visitor(name="Sam Rivera", email=email, phone="", party_size=1)
            outcomes.append(book_tour(guide=member, starts_at=FOUR, visitor=visitor, now=NOW).guide.greeting_name)
        except TourUnavailableError:
            outcomes.append("gone")
        finally:
            connection.close()

    with patch.object(booking_service, "tour_at", slow_tour_at):
        threads = [
            threading.Thread(target=visitor, args=(amber, "a@example.com")),
            threading.Thread(target=visitor, args=(dayzie, "d@example.com")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert outcomes == ["Dayzie Dee", "Dayzie Dee"]
    assert set(TourBooking.objects.filter(starts_at=FOUR).values_list("guide_id", flat=True)) == {dayzie.pk}


def _rows(*rows: dict[str, str], initial: int = 0) -> dict[str, str]:
    """A Priority Hours post: the management form, then each row's fields."""
    data = {
        "priority-TOTAL_FORMS": str(len(rows)),
        "priority-INITIAL_FORMS": str(initial),
        "priority-MIN_NUM_FORMS": "0",
        "priority-MAX_NUM_FORMS": "1000",
    }
    for index, row in enumerate(rows):
        data.update({f"priority-{index}-{name}": value for name, value in row.items()})
    return data


def _row(guide: Member, weekday: str = "1", start: str = "10:00", end: str = "16:00", **extra: str) -> dict[str, str]:
    return {"guide": str(guide.pk), "weekday": weekday, "start_time": start, "end_time": end, **extra}


def describe_the_settings_card():
    def it_shows_the_empty_card_and_add_to_an_admin(admin: Member):
        content = signed_in(admin).get(SETTINGS).content.decode()
        assert "data-tour-settings-priority " in content
        assert "No Priority Hours yet." in content
        assert "+ Add Priority Hours" in content
        assert 'data-guidance-target="tours.priority-hours"' in content

    def it_lists_a_saved_row_with_delete(admin: Member, amber: Member):
        _priority(amber, start=10, end=16)
        content = signed_in(admin).get(SETTINGS).content.decode()
        assert "data-tour-priority-delete" in content
        assert '<option value="10:00" selected>' in content
        assert f'<option value="{amber.pk}" selected>' in content

    def it_offers_only_people_who_give_tours(admin: Member, amber: Member):
        plain = MemberFactory(full_legal_name="Pat Plain")
        content = signed_in(admin).get(SETTINGS).content.decode()
        assert f'<option value="{amber.pk}">{amber.staff_label}</option>' in content
        assert plain.staff_label not in content

    def it_saves_a_new_row_and_answers_its_pk(admin: Member, amber: Member):
        response = signed_in(admin).post(SAVE, _rows(_row(amber)), **AUTOSAVE)
        assert response.status_code == 200
        saved = TourPriorityHours.objects.get()
        assert response.json() == {"saved": True, "rows": {"priority": [saved.pk]}}
        assert (saved.guide, saved.weekday, saved.start_time, saved.end_time) == (amber, 1, time(10), time(16))

    def it_saves_several_rows_for_one_guide(admin: Member, amber: Member):
        signed_in(admin).post(SAVE, _rows(_row(amber, weekday="0"), _row(amber, weekday="1")), **AUTOSAVE)
        assert sorted(TourPriorityHours.objects.values_list("weekday", flat=True)) == [0, 1]

    def it_refuses_until_before_from(admin: Member, amber: Member):
        response = signed_in(admin).post(SAVE, _rows(_row(amber, start="16:00", end="10:00")), **AUTOSAVE)
        assert response.status_code == 422
        assert response.json()["errors"] == {"priority-0-end_time": ["Until must be after From."]}
        assert not TourPriorityHours.objects.exists()

    def it_refuses_someone_who_gives_no_tours(admin: Member):
        plain = MemberFactory(full_legal_name="Pat Plain")
        response = signed_in(admin).post(SAVE, _rows(_row(plain)), **AUTOSAVE)
        assert response.status_code == 422
        assert response.json()["errors"]["priority-0-guide"] == ["Pick a guide from the list."]

    def it_keeps_a_row_whose_guide_stopped_giving_tours(admin: Member, amber: Member):
        row = _priority(amber, start=10, end=16)
        amber.admin_capabilities.all().delete()
        posted = _rows(_row(amber, id=str(row.pk), start="11:00"), initial=1)
        assert signed_in(admin).post(SAVE, posted, **AUTOSAVE).status_code == 200
        row.refresh_from_db()
        assert row.start_time == time(11)

    def it_deletes_a_row(admin: Member, amber: Member):
        row = _priority(amber)
        posted = _rows(_row(amber, id=str(row.pk), start="16:00", end="18:00", DELETE="on"), initial=1)
        response = signed_in(admin).post(SAVE, posted, **AUTOSAVE)
        assert response.json() == {"saved": True, "rows": {"priority": [None]}}
        assert not TourPriorityHours.objects.exists()

    def it_skips_a_half_typed_new_row(admin: Member):
        response = signed_in(admin).post(
            SAVE, _rows({"guide": "", "weekday": "", "start_time": "", "end_time": ""}), **AUTOSAVE
        )
        assert response.status_code == 200
        assert not TourPriorityHours.objects.exists()

    def it_redirects_without_the_script(admin: Member, amber: Member):
        response = signed_in(admin).post(SAVE, _rows(_row(amber)))
        assert response.status_code == 302 and response["Location"] == SETTINGS
        assert TourPriorityHours.objects.count() == 1

    def it_shows_the_tab_again_with_the_error_without_the_script(admin: Member, amber: Member):
        response = signed_in(admin).post(SAVE, _rows(_row(amber, start="16:00", end="10:00")))
        assert response.status_code == 200
        assert "Until must be after From." in response.content.decode()

    def it_keeps_the_save_to_admins(amber: Member):
        client: Client = signed_in(amber)
        assert client.post(SAVE, _rows(_row(amber)), **AUTOSAVE).status_code == 403
        assert client.get(SAVE).status_code == 405
        assert not TourPriorityHours.objects.exists()


def describe_the_local_wall_clock():
    def it_compares_on_the_local_day(amber: Member):
        window = _priority(amber, start=16, end=18)
        late = timezone.localtime(FOUR).replace(hour=17)
        assert window.holds(late, late + timedelta(hours=1))
