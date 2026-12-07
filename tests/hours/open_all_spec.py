"""Open All Hours To (#1354): one kind opened on every set of a person's hours at once."""

from __future__ import annotations

from datetime import date, time, timedelta
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from hours.edit import TOURS, HoursEdit, OrientationOffer, Owner, TourOffer, held_owners, owner_key
from hours.models import Hours, TimeKey
from hours.open_all import kinds, open_all, when
from membership.models import Member, OrientationAvailability
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    GuildStaffMembershipFactory,
    OrientationTypeFactory,
)
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourHoursFactory
from tours.models import FacilityTourSettings, TourHours

pytestmark = pytest.mark.django_db

OPEN_ALL = "/hours/open-all/"
WEEKLY = OrientationAvailability.Cadence.WEEKLY
FIXED = OrientationAvailability.BookingStyle.FIXED
OPEN = OrientationAvailability.BookingStyle.OPEN


def _ahead(weeks: int, weekday: int = 5) -> date:
    today = timezone.localdate()
    return today + timedelta(days=(weekday - today.weekday()) % 7 + 7 * weeks)


def _key(day: date | None = None, *, start: int = 10, end: int = 14) -> TimeKey:
    return TimeKey(
        date=day,
        weekday=day.weekday() if day is not None else 0,
        cadence=WEEKLY,
        anchor_date=None,
        last_of_month=False,
        start_time=time(start),
        end_time=time(end),
    )


def _guild(person: Member, name: str, *, seats: int = 3) -> Owner:
    guild = GuildFactory(name=name, guild_lead=person)
    GuildOrientationSettingsFactory(guild=guild)
    OrientationTypeFactory(guild=guild, name=f"{name} Intro", default_seats=seats)
    return Owner(owner_key(guild.pk, None), guild, None)


def _hours(person: Member, key: TimeKey, *, tours: bool = True, offers: list[OrientationOffer] | None = None) -> Hours:
    with transaction.atomic():
        return HoursEdit(person, None, key, TourOffer(60, 4) if tours else None, offers or []).save()


def _offer(owner: Owner, **kwargs: Any) -> OrientationOffer:
    values: dict[str, Any] = {"on": True, "orientation_type": owner.types().first()}
    values.update(kwargs)
    return OrientationOffer(owner=owner, **values)


def _kind(person: Member, key: str) -> Any:
    found = {kind.key: kind for kind in kinds(person, gives_tours=True, owners=held_owners(person))}
    return found[key]


def _run(person: Member, key: str) -> Any:
    with transaction.atomic():
        return open_all(person, _kind(person, key), defaults=FacilityTourSettings.load())


def _messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def describe_open_all():
    def it_opens_an_orientation_on_every_set_with_its_usual_settings():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild", seats=3)
        sets = [_hours(person, _key()), _hours(person, _key(_ahead(1))), _hours(person, _key(_ahead(2)))]
        result = _run(person, ceramics.key)
        assert (result.opened, result.skipped) == (3, [])
        rows = OrientationAvailability.objects.filter(guild=ceramics.guild)
        assert sorted(row.hours_id for row in rows) == sorted(hours.pk for hours in sets)
        for row in rows:
            assert (row.booking_style, row.seats, row.slot_minutes, row.buffer_minutes) == (FIXED, 3, None, 0)
            assert row.orientation_type == ceramics.types().first() and row.is_active
        # Tours stay as they were, and every set generated its times.
        assert TourHours.objects.filter(guide=person).count() == 3
        assert all(row.slots.exists() for row in rows)

    def it_counts_and_leaves_alone_a_set_that_offers_it_already():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key(), offers=[_offer(ceramics, seats=6)])
        _hours(person, _key(_ahead(1)))
        kind = _kind(person, ceramics.key)
        assert (kind.label, kind.offered, kind.total, kind.missing) == ("Ceramics Guild orientations", 1, 2, 1)
        assert _run(person, ceramics.key).opened == 1
        assert sorted(OrientationAvailability.objects.values_list("seats", flat=True)) == [3, 6]

    def it_ticks_a_paused_row_back_on_with_its_settings():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        hours = _hours(person, _key(), offers=[_offer(ceramics, seats=7)])
        rule = OrientationAvailability.objects.get()
        with transaction.atomic():
            HoursEdit(person, hours, hours.key, TourOffer(60, 4), [_offer(ceramics, rule=rule, on=False)]).save()
        assert _kind(person, ceramics.key).offered == 0
        assert _run(person, ceramics.key).opened == 1
        rule.refresh_from_db()
        assert (rule.is_active, rule.seats) == (True, 7)
        assert OrientationAvailability.objects.count() == 1

    def it_opens_beside_any_time_in_the_window():
        # #1489: a window no longer keeps its set to itself.
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        printing = _guild(person, "Printmaking Guild")
        day = _ahead(1)
        _hours(person, _key(day), tours=False, offers=[_offer(ceramics, booking_style=OPEN, orientation_type=None)])
        result = _run(person, printing.key)
        assert (result.opened, result.skipped) == (1, [])
        assert OrientationAvailability.objects.get(guild=printing.guild, date=day).is_active

    def it_skips_a_set_the_kind_cannot_go_in_and_names_it():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key())
        day = _ahead(1, weekday=0)
        _hours(person, _key(day, start=12, end=16), tours=False, offers=[_offer(ceramics)])
        result = _run(person, TOURS)
        assert result.opened == 0
        assert result.skipped == [
            (
                f"{day:%a, %b} {day.day}, 12:00 PM to 4:00 PM",
                "These hours overlap your tours on Mondays, 10:00 AM to 2:00 PM. You give one tour at a time.",
            )
        ]
        assert TourHours.objects.filter(guide=person).count() == 1

    def it_opens_tours_with_the_usual_length_and_seats():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key(), tours=False, offers=[_offer(ceramics)])
        settings = FacilityTourSettings.load()
        assert _run(person, TOURS).opened == 1
        row = TourHours.objects.get(guide=person)
        assert (row.tour_minutes, row.seats) == (settings.default_tour_minutes, settings.default_seats)
        assert OrientationAvailability.objects.get().is_active

    def it_leaves_past_dates_out():
        person = make_guide()
        past = timezone.localdate() - timedelta(days=3)
        TourHoursFactory(guide=person, date=past, weekday=past.weekday())
        _hours(person, _key())
        assert _kind(person, TOURS).total == 1

    def it_names_a_repeating_set_by_its_weekday():
        person = make_guide()
        assert when(_hours(person, _key())) == "Mondays, 10:00 AM to 2:00 PM"


def describe_the_page():
    def it_offers_the_button_and_each_kind_with_its_count():
        person = make_guide()
        _guild(person, "Ceramics Guild")
        _hours(person, _key())
        html = signed_in(person).get(reverse("hours:my_hours")).content.decode()
        assert html.count(">Open All Hours To</button>") == 2
        assert html.count('data-guidance-target="hours.open-all"') == 1
        assert 'data-hours-open-all-kind="tours"' in html
        assert "On 1 of 1 set<" in html and "On every set" in html
        assert "On 0 of 1 set<" in html and "Open on 1 More" in html

    def it_has_no_button_before_the_first_set():
        person = make_guide()
        html = signed_in(person).get(reverse("hours:my_hours")).content.decode()
        assert "data-hours-open-all" not in html


def describe_saving():
    def it_opens_the_kind_and_says_on_how_many_sets():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key())
        _hours(person, _key(_ahead(1)))
        response = signed_in(person).post(OPEN_ALL, {"member": person.pk, "kind": ceramics.key})
        assert response.status_code == 302 and response["Location"] == reverse("hours:my_hours")
        assert _messages(response) == ["Ceramics Guild orientations opened on 2 sets of hours."]
        assert OrientationAvailability.objects.filter(is_active=True).count() == 2

    def it_names_every_set_it_skipped_in_one_message():
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key())
        first, second = (_ahead(weeks, weekday=0) for weeks in (1, 2))
        for day in (first, second):
            _hours(person, _key(day, start=12, end=16), tours=False, offers=[_offer(ceramics)])
        response = signed_in(person).post(OPEN_ALL, {"member": person.pk, "kind": TOURS})
        [message] = _messages(response)
        assert message == (
            f"Tours not opened on 2 sets. {first:%a, %b} {first.day}, 12:00 PM to 4:00 PM"
            f" and {second:%a, %b} {second.day}, 12:00 PM to 4:00 PM: These hours overlap your tours"
            " on Mondays, 10:00 AM to 2:00 PM. You give one tour at a time."
        )
        assert TourHours.objects.filter(guide=person).count() == 1

    def it_says_when_every_set_offers_it_already():
        person = make_guide()
        _hours(person, _key())
        response = signed_in(person).post(OPEN_ALL, {"member": person.pk, "kind": TOURS})
        assert _messages(response) == ["Every set of hours already offers Tours."]

    def it_says_one_set_in_the_singular_and_lands_an_admin_back_on_their_pick(admin: Member) -> None:
        person = make_guide()
        ceramics = _guild(person, "Ceramics Guild")
        _hours(person, _key())
        response = signed_in(admin).post(OPEN_ALL, {"member": person.pk, "kind": ceramics.key})
        assert response["Location"] == f"{reverse('hours:my_hours')}?member={person.pk}"
        assert _messages(response) == ["Ceramics Guild orientations opened on 1 set of hours."]

    def it_refuses_a_kind_the_person_does_not_give():
        person = make_guide()
        other = _guild(make_guide(), "Wood Guild")
        _hours(person, _key())
        response = signed_in(person).post(OPEN_ALL, {"member": person.pk, "kind": other.key})
        assert response.status_code == 403
        assert not OrientationAvailability.objects.exists()

    def it_refuses_a_lead_opening_a_staffers_hours():
        lead = make_guide()
        ceramics = _guild(lead, "Ceramics Guild")
        staffer = make_guide()
        GuildStaffMembershipFactory(guild=ceramics.guild, member=staffer)
        _hours(staffer, _key())
        response = signed_in(lead).post(OPEN_ALL, {"member": staffer.pk, "kind": ceramics.key})
        assert response.status_code == 403
        assert not OrientationAvailability.objects.exists()

    def it_refuses_a_get(guide: Member) -> None:
        assert signed_in(guide).get(OPEN_ALL).status_code == 405
