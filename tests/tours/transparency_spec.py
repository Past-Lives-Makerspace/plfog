"""The Tours page for every Tour Guide (#1274): the Calendar tab, the bookings table's filters and menus, and notes."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch
from datetime import date, datetime, time, timedelta
import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from membership.models import Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourDayOffFactory, TourHoursFactory, local
from tours import booking as booking_service
from tours import coverage
from tours.models import FacilityTourSettings, TourBooking, TourBookingNote

pytestmark = pytest.mark.django_db

UPCOMING = reverse("tours:upcoming")
PAST = reverse("tours:past")
CALENDAR = reverse("tours:calendar")
HOURS = reverse("tours:hours")
#: Where the Calendar tab's hours and gaps link since #1300 part 5.
MY_HOURS = reverse("hours:my_hours")
HTMX = {"HTTP_HX_REQUEST": "true"}


def _today() -> date:
    """Today's local date, read when the spec runs: a date read at import goes stale across local midnight."""
    return timezone.localdate()


def _day() -> date:
    return _today() + timedelta(days=3)


def _next_week() -> date:
    """Wednesday next week: always in the calendar's next week, and never started."""
    today = _today()
    return today - timedelta(days=today.weekday()) + timedelta(days=9)


def _flashes(response: HttpResponse) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _notes_url(booking: TourBooking) -> str:
    return reverse("tours:booking_notes", args=[booking.pk])


def _note_url(booking: TourBooking) -> str:
    return reverse("tours:booking_note", args=[booking.pk])


def _short_horizon(days: int = 6) -> None:
    house = FacilityTourSettings.load()
    house.booking_horizon_days = days
    house.save()


@pytest.fixture
def other() -> Member:
    return make_guide(full_legal_name="Olive Other")


@pytest.fixture
def booked(guide: Member) -> TourBooking:
    return TourBookingFactory(guide=guide, starts_at=local(_day(), 16), visitor_name="Sam Rivera", party_size=2)


def describe_coverage():
    def it_lists_the_hours_no_guide_covers_on_each_day(guide: Member, other: Member):
        _short_horizon(3)
        morning = local(_today(), 7)
        split, full, off = (_today() + timedelta(days=offset) for offset in (1, 2, 3))
        TourHoursFactory(guide=guide, weekday=split.weekday(), date=split, start_time=time(10), end_time=time(12))
        TourHoursFactory(guide=other, weekday=split.weekday(), date=split, start_time=time(11), end_time=time(14))
        TourHoursFactory(guide=other, weekday=split.weekday(), date=split, start_time=time(14), end_time=time(15))
        TourHoursFactory(guide=guide, weekday=full.weekday(), date=full, start_time=time(8), end_time=time(21, 30))
        TourHoursFactory(guide=guide, weekday=off.weekday(), date=off, start_time=time(9), end_time=time(21))
        TourDayOffFactory(guide=guide, starts_on=off, ends_on=off)
        gaps = coverage.open_hours(now=morning)
        assert [gap.day for gap in gaps] == [_today(), split, off]
        assert [[r.label for r in gap.ranges] for gap in gaps] == [
            ["9 AM to 9 PM"],
            ["9 AM to 10 AM", "3 PM to 9 PM"],
            ["9 AM to 9 PM"],
        ]
        assert gaps[1].ranges[1].add_url == f"{MY_HOURS}?add={split.isoformat()}&from=15:00&until=21:00#available-on"

    def it_clips_hours_outside_9_to_9(guide: Member):
        _short_horizon(1)
        tomorrow = _today() + timedelta(days=1)
        TourHoursFactory(guide=guide, weekday=tomorrow.weekday(), date=tomorrow, start_time=time(7), end_time=time(10))
        TourHoursFactory(guide=guide, weekday=tomorrow.weekday(), date=tomorrow, start_time=time(18), end_time=time(23))
        gaps = coverage.open_hours(now=local(_today(), 7))
        assert [r.label for r in gaps[1].ranges] == ["10 AM to 6 PM"]

    def it_starts_today_at_the_next_half_hour(guide: Member):
        _short_horizon(0)
        TourHoursFactory(guide=guide, weekday=_today().weekday(), start_time=time(14), end_time=time(15, 30))
        assert [r.label for r in coverage.open_hours(now=local(_today(), 13, 10))[0].ranges] == [
            "1:30 PM to 2 PM",
            "3:30 PM to 9 PM",
        ]
        assert coverage.open_hours(now=local(_today(), 21)) == []
        assert coverage.open_hours(now=local(_today(), 20, 45)) == []

    def it_leaves_out_the_hours_of_someone_who_no_longer_gives_tours(guide: Member):
        _short_horizon(0)
        TourHoursFactory(guide=guide, weekday=_today().weekday(), start_time=time(9), end_time=time(21))
        assert coverage.open_hours(now=local(_today(), 7)) == []
        guide.admin_capabilities.all().delete()
        assert [gap.day for gap in coverage.open_hours(now=local(_today(), 7))] == [_today()]

    def it_keeps_the_week_grids_day_link(guide: Member):
        assert coverage.GapDay(_today()).add_url == f"{MY_HOURS}?add={_today().isoformat()}#available-on"

    def it_puts_every_guides_hours_and_tours_on_the_calendar(guide: Member, other: Member, admin: Member):
        TourHoursFactory(guide=guide, weekday=_next_week().weekday(), start_time=time(11), end_time=time(13))
        TourHoursFactory(
            guide=other, weekday=_next_week().weekday(), date=_next_week(), start_time=time(14), end_time=time(15)
        )
        booked = TourBookingFactory(
            guide=other, starts_at=local(_next_week(), 14), visitor_name="Sam Rivera", party_size=3
        )
        TourBookingFactory(
            guide=guide, starts_at=local(_next_week(), 11), visitor_name="Rae Quest", status=TourBooking.Status.PENDING
        )
        TourBookingFactory(guide=None, starts_at=local(_next_week(), 12), visitor_name="No One")
        TourBookingFactory(
            guide=guide,
            starts_at=local(_next_week(), 12),
            visitor_name="Gone Gwen",
            status=TourBooking.Status.CANCELLED,
        )
        cal = coverage.calendar_context(viewer=guide, is_admin=False, week_offset=1)
        titles = [event.chip_title for event in cal["week_events"]]
        assert "Gina G. hours" in titles and "Olive O. hours" in titles
        assert "Tour: Sam R. (3)" in titles and "Request: Rae Q. (2)" in titles and "Tour: No O. (2)" in titles
        assert not any("Gwen" in title for title in titles)
        assert [chip["label"] for chip in cal["legend"]] == ["Gina Guide", "Olive Other", "No guide"]
        urls = {event.chip_title: event.url for event in cal["week_events"]}
        assert urls["Gina G. hours"] == MY_HOURS
        assert urls["Olive O. hours"] == ""
        assert urls["Tour: Sam R. (3)"] == f"{UPCOMING}#tour-booking-{booked.pk}"
        admin_urls = {
            event.chip_title: event.url
            for event in coverage.calendar_context(viewer=admin, is_admin=True, week_offset=1)["week_events"]
        }
        assert admin_urls["Olive O. hours"] == f"{MY_HOURS}?member={other.pk}"

    def it_links_a_past_tour_to_the_past_table(guide: Member):
        attended = TourBookingFactory(
            guide=guide,
            starts_at=local(_today(), 0, 30),
            visitor_name="Pat Past",
            status=TourBooking.Status.ATTENDED,
        )
        # At noon, whatever the clock says: just after midnight this tour would still be on.
        with patch("django.utils.timezone.now", return_value=local(_today(), 12)):
            events = coverage.calendar_context(viewer=guide, is_admin=False)["week_events"]
        assert [event.url for event in events] == [f"{PAST}#tour-booking-{attended.pk}"]

    def it_names_a_one_word_guide_as_they_are(guide: Member):
        Member.objects.filter(pk=guide.pk).update(full_legal_name="Cher", preferred_name="")
        guide.refresh_from_db()
        assert coverage._short_name(guide) == guide.staff_label.strip()


def describe_calendar_tab():
    def it_shows_every_guide_the_calendar_and_the_open_hours(guide: Member, other: Member):
        _short_horizon(2)
        TourHoursFactory(guide=other, weekday=_today().weekday(), start_time=time(8), end_time=time(21, 30))
        tomorrow = _today() + timedelta(days=1)
        TourHoursFactory(guide=other, weekday=tomorrow.weekday(), date=tomorrow, start_time=time(9), end_time=time(13))
        content = signed_in(guide).get(CALENDAR).content.decode()
        assert 'aria-current="page" data-tours-tab="calendar"' in content
        assert "Olive Other" in content and "data-tours-calendar" in content
        assert "Open Tour Hours" in content and "Days With No Tour Hours" not in content
        assert f'data-tours-gap="{tomorrow.isoformat()}"' in content
        assert f'data-tours-gap="{_today().isoformat()}"' not in content
        assert 'data-tours-gap-range="1 PM to 9 PM"' in content
        assert f'href="{MY_HOURS}?add={tomorrow.isoformat()}&amp;from=13:00&amp;until=21:00#available-on"' in content

    def it_says_so_when_every_day_is_covered(guide: Member):
        _short_horizon(0)
        TourHoursFactory(guide=guide, weekday=_today().weekday(), start_time=time(8), end_time=time(21, 30))
        content = signed_in(guide).get(CALENDAR).content.decode()
        assert "data-tours-gaps-empty" in content and "Every day in the next 0 days" in content

    def it_says_so_either_side_of_local_midnight(guide: Member, around_midnight: datetime):
        _short_horizon(0)
        TourHoursFactory(
            guide=guide,
            weekday=timezone.localdate(around_midnight).weekday(),
            start_time=time(8),
            end_time=time(21, 30),
        )
        content = signed_in(guide).get(CALENDAR).content.decode()
        assert "data-tours-gaps-empty" in content

    def it_steps_weeks_over_htmx_and_sends_a_plain_get_to_the_tab(guide: Member):
        events = reverse("tours:calendar_events")
        TourHoursFactory(guide=guide, weekday=(_today() + timedelta(days=7)).weekday())
        client = signed_in(guide)
        fragment = client.get(events, {"week_offset": 1}, **HTMX).content.decode()
        assert "<html" not in fragment and "Gina G. hours" in fragment
        assert "data-tours-hour-grid" in fragment and "4:00\u00a0PM" in fragment
        plain = client.get(events)
        assert (plain.status_code, plain["Location"]) == (302, CALENDAR)

    def it_sends_a_plain_member_to_give_tours(plain: Member):
        assert signed_in(plain).get(CALENDAR)["Location"] == reverse("tours:give")


def describe_add_from_a_gap():
    def it_lands_on_my_hours_with_the_day_kept(guide: Member):
        # The old tab's ?add= link (#1274) lands on My Hours since #1300, which opens + Add Dates on it.
        day = _today() + timedelta(days=4)
        response = signed_in(guide).get(HOURS, {"add": day.isoformat()})
        assert response["Location"] == f"{MY_HOURS}?add={day.isoformat()}"


def describe_table():
    def it_filters_by_status_and_counts_the_requests(guide: Member, booked: TourBooking):
        request_ = TourBookingFactory(guide=guide, starts_at=local(_day(), 17), status=TourBooking.Status.PENDING)
        client = signed_in(guide)
        everything = client.get(UPCOMING).content.decode()
        assert (
            'data-tours-chip="requested">Requested<span class="pl-equip-chip__count" data-tours-chip-count>1'
            in everything
        )
        assert 'data-tour-booking-status="booked">Confirmed' in everything
        requested = client.get(UPCOMING, {"show": "requested"}).content.decode()
        assert f'data-tour-booking="{request_.pk}"' in requested and f'data-tour-booking="{booked.pk}"' not in requested
        assert '<input type="hidden" name="show" value="requested">' in requested
        confirmed = client.get(UPCOMING, {"show": "confirmed", "guide": guide.pk}).content.decode()
        assert f'data-tour-booking="{booked.pk}"' in confirmed and f'data-tour-booking="{request_.pk}"' not in confirmed
        assert f'href="{UPCOMING}?guide={guide.pk}&amp;show=requested"' in confirmed
        assert client.get(UPCOMING, {"show": "bogus"}).status_code == 200

    def it_says_when_no_request_matches(guide: Member, booked: TourBooking):
        content = signed_in(guide).get(UPCOMING, {"show": "requested"}).content.decode()
        assert "No requests coming up." in content and "data-tours-clear" in content
        confirmed = signed_in(guide).get(UPCOMING, {"show": "confirmed", "guide": make_guide().pk}).content.decode()
        assert "No confirmed tours coming up for" in confirmed

    def it_offers_notes_and_take_on_another_guides_tour(guide: Member, other: Member, booked: TourBooking):
        content = signed_in(other).get(UPCOMING).content.decode()
        assert f'data-tour-notes="{booked.pk}"' in content
        assert f'data-tour-take="{booked.pk}"' in content  # #1308: ask to take it
        assert f'data-tour-reschedule="{booked.pk}"' not in content
        assert f'data-tour-trade-open="{booked.pk}"' not in content
        assert f'id="tour-cancel-{booked.pk}"' not in content
        own = signed_in(guide).get(UPCOMING).content.decode()
        assert f'data-tour-reschedule="{booked.pk}">Edit Time<' in own
        assert f'data-tour-trade-open="{booked.pk}"' in own and f'data-tour-take="{booked.pk}"' not in own
        assert "data-tour-booking-guide>You<" in own

    def it_offers_marks_only_to_whoever_may_act(guide: Member, other: Member):
        starts = timezone.now() - timedelta(days=1)
        past = TourBookingFactory(guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1))
        assert 'data-tour-mark="attended"' not in signed_in(other).get(PAST).content.decode()
        assert 'data-tour-mark="attended"' in signed_in(guide).get(PAST).content.decode()
        row = signed_in(guide).post(
            reverse("tours:booking_mark", args=[past.pk]),
            {"outcome": "attended"},
            HTTP_HX_CURRENT_URL=f"http://testserver{PAST}?guide={guide.pk}",
            **HTMX,
        )
        assert f"next={PAST}%3Fguide%3D{guide.pk}" in row.content.decode()

    def it_counts_the_notes_on_a_row(guide: Member, booked: TourBooking):
        TourBookingNote.write(author=guide.user, body="Parking is around back.", booking=booked)
        assert "data-tour-note-count>1 note<" in signed_in(guide).get(UPCOMING).content.decode()


def describe_notes():
    def it_shows_any_guide_the_notes_and_a_box(guide: Member, other: Member, booked: TourBooking):
        signed_in(guide)
        guide.refresh_from_db()
        TourBookingNote.write(author=guide.user, body="Bring the big ladder story.", booking=booked)
        content = signed_in(other).get(_notes_url(booked), {"next": UPCOMING}, **HTMX).content.decode()
        assert "Bring the big ladder story." in content and "Add Note" in content
        assert 'name="email_visitor"' not in content
        assert "or an admin can email the visitor." in content
        own = signed_in(guide).get(_notes_url(booked), **HTMX).content.decode()
        assert 'name="email_visitor"' in own

    def it_sends_a_plain_get_to_the_table_with_the_notes_open(guide: Member, booked: TourBooking):
        response = signed_in(guide).get(_notes_url(booked))
        assert (response.status_code, response["Location"]) == (302, f"{UPCOMING}?notes={booked.pk}")
        page = signed_in(guide).get(UPCOMING, {"notes": booked.pk}).content.decode()
        assert "data-tour-notes-autoload" in page
        assert "data-tour-notes-autoload" not in signed_in(guide).get(UPCOMING, {"notes": "999999"}).content.decode()

    def it_tells_the_guide_and_earlier_writers_but_never_the_author(
        guide: Member, other: Member, admin: Member, booked: TourBooking
    ):
        signed_in(guide)
        client = signed_in(other)
        response = client.post(
            _note_url(booked), {"body": "I can cover this one.", "next": f"{UPCOMING}?show=confirmed"}
        )
        assert response["Location"] == f"{UPCOMING}?show=confirmed&notes={booked.pk}"
        assert _flashes(response) == ["Note added. The other guides on this tour were told."]
        bell = Notification.objects.get(user=guide.user, trigger="tour.note_added")
        assert bell.body == "Olive Other: I can cover this one."
        assert bell.url == f"{UPCOMING}?notes={booked.pk}#tour-booking-{booked.pk}"
        assert not Notification.objects.filter(user=other.user, trigger="tour.note_added").exists()
        signed_in(guide).post(_note_url(booked), {"body": "Thanks!"})
        assert Notification.objects.filter(user=other.user, trigger="tour.note_added").count() == 1
        assert Notification.objects.filter(user=guide.user, trigger="tour.note_added").count() == 1
        assert mail.outbox == []
        assert [note.body for note in booked.notes.all()] == ["I can cover this one.", "Thanks!"]

    def it_tells_nobody_of_the_guides_own_first_note(guide: Member, booked: TourBooking):
        response = signed_in(guide).post(_note_url(booked), {"body": "Note to self."})
        assert _flashes(response) == ["Note added."]
        assert not Notification.objects.filter(trigger="tour.note_added").exists()

    def it_tells_the_admins_of_a_note_on_a_tour_with_no_guide(guide: Member, admin: Member, booked: TourBooking):
        signed_in(admin)
        TourBooking.objects.filter(pk=booked.pk).update(guide=None)
        signed_in(guide).post(_note_url(booked), {"body": "Who has this one?"})
        assert Notification.objects.filter(user=admin.user, trigger="tour.note_added").exists()

    def it_emails_the_visitor_for_the_tours_guide(guide: Member, booked: TourBooking):
        response = signed_in(guide).post(_note_url(booked), {"body": "Park on 9th, please.", "email_visitor": "on"})
        assert _flashes(response) == ["Note added. We emailed it to Sam."]
        [email] = mail.outbox
        assert email.to == [booked.visitor_email]
        assert email.subject.startswith("A message about your Past Lives tour on ")
        assert "Park on 9th, please." in email.body and "A note from Gina" in email.body
        assert "/reschedule/" in email.body
        note = booked.notes.get()
        assert note.sent_to_visitor and note.thread_marker == "Emailed to the visitor"
        content = signed_in(guide).get(_notes_url(booked), **HTMX).content.decode()
        assert "data-thread-marker>Emailed to the visitor<" in content
        stamp = timezone.localtime(note.created_at)
        assert f"{stamp:%a, %b} {stamp.day} · {stamp:%-I:%M %p}" in content

    def it_names_no_guide_but_keeps_the_change_links_while_a_confirm_first_booking_waits(
        guide: Member, booked: TourBooking
    ):
        """#1510: to the visitor the booking is booked, and no guide is named until one confirms it."""
        TourBooking.objects.filter(pk=booked.pk).update(status=TourBooking.Status.PENDING)
        signed_in(guide).post(_note_url(booked), {"body": "Park on 9th, please.", "email_visitor": "on"})
        [email] = mail.outbox
        assert "A note from Past Lives" in email.body and "Gina" not in email.body
        assert "/reschedule/" in email.body and "/cancel/" in email.body

    def it_leaves_the_change_links_out_once_the_tour_cannot_change(guide: Member):
        starts = timezone.now() - timedelta(days=1)
        past = TourBookingFactory(guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1))
        signed_in(guide).post(_note_url(past), {"body": "Thanks for coming!", "email_visitor": "on"})
        assert "/reschedule/" not in mail.outbox[0].body

    def it_refuses_to_email_the_visitor_of_a_cancelled_tour(guide: Member, booked: TourBooking):
        TourBooking.objects.filter(pk=booked.pk).update(status=TourBooking.Status.CANCELLED)
        client = signed_in(guide)
        content = client.get(_notes_url(booked), **HTMX).content.decode()
        assert 'name="email_visitor"' not in content and "This tour is cancelled, so notes stay here." in content
        response = client.post(_note_url(booked), {"body": "Sorry we missed you.", "email_visitor": "on"})
        assert response.status_code == 403
        assert mail.outbox == [] and not booked.notes.exists()

    def it_refuses_to_email_the_visitor_for_another_guide(other: Member, booked: TourBooking):
        response = signed_in(other).post(_note_url(booked), {"body": "Hi!", "email_visitor": "on"})
        assert response.status_code == 403
        assert not booked.notes.exists() and mail.outbox == []

    def it_lets_an_admin_email_any_visitor(admin: Member, booked: TourBooking):
        signed_in(admin).post(_note_url(booked), {"body": "See you soon.", "email_visitor": "on"})
        assert len(mail.outbox) == 1

    def it_refuses_an_empty_note(guide: Member, booked: TourBooking):
        response = signed_in(guide).post(_note_url(booked), {"body": ""})
        assert response["Location"] == f"{UPCOMING}?notes={booked.pk}"
        assert _flashes(response)[0].startswith("Not added. ")
        assert not booked.notes.exists()

    def it_lands_on_upcoming_for_a_next_off_the_tables(guide: Member, booked: TourBooking):
        for next_url in ("https://evil.example/", reverse("tours:booking_mark", args=[booked.pk])):
            response = signed_in(guide).post(_note_url(booked), {"body": "x", "next": next_url})
            assert response["Location"] == f"{UPCOMING}?notes={booked.pk}"

    def it_refuses_a_plain_member(plain: Member, booked: TourBooking):
        client = signed_in(plain)
        assert client.get(_notes_url(booked), **HTMX)["HX-Redirect"] == reverse("tours:give")
        assert client.post(_note_url(booked), {"body": "x"}).status_code == 403


def describe_editing_a_note():
    def _note(author: Member, booking: TourBooking) -> TourBookingNote:
        signed_in(author)
        author.refresh_from_db()
        return TourBookingNote.write(author=author.user, body="First words.", booking=booking)

    def it_lets_its_author_edit_and_delete_it(guide: Member, booked: TourBooking):
        note = _note(guide, booked)
        client = signed_in(guide)
        edited = client.post(note.edit_url, {"body": "Better words."}, **HTMX)
        assert edited.status_code == 200
        note.refresh_from_db()
        assert note.body == "Better words."
        assert client.post(note.delete_url, **HTMX).status_code == 200
        assert not TourBookingNote.objects.filter(pk=note.pk).exists()

    def it_refuses_another_guide_and_hides_it_from_a_plain_member(
        guide: Member, other: Member, plain: Member, booked: TourBooking
    ):
        note = _note(guide, booked)
        assert signed_in(other).post(note.edit_url, {"body": "Mine now."}, **HTMX).status_code == 403
        assert signed_in(plain).post(note.delete_url, **HTMX).status_code == 404


def describe_the_note_model():
    def it_has_no_visitor_side(guide: Member, booked: TourBooking):
        note = TourBookingNote(booking=booked, body="x")
        assert note.member_user_ids == set() and note.member_side_name == "Sam Rivera"
        assert note._tell_staff_side() is False
        assert super(TourBookingNote, note).thread_marker == ""
        assert str(note).startswith("Note None on tour booking")

    def it_names_its_photo(guide: Member, booked: TourBooking):
        from tours.models import TourBookingNotePhoto

        photo = TourBookingNotePhoto(message=TourBookingNote(pk=4, booking=booked, body="x"))
        assert str(photo) == "Photo None on tour note 4"


def describe_a_shared_request():
    """A No preference request (#1255): one row per guide, one visitor, so one Notes thread."""

    @pytest.fixture
    def rows(guide: Member, other: Member) -> list[TourBooking]:
        group = uuid.uuid4()
        starts = local(_today() + timedelta(days=4), 16)
        return [
            TourBookingFactory(
                guide=who,
                starts_at=starts,
                request_group=group,
                status=TourBooking.Status.PENDING,
                visitor_name="Sam Rivera",
            )
            for who in (guide, other)
        ]

    def _note(member: Member, booking: TourBooking, body: str) -> TourBookingNote:
        signed_in(member)
        member.refresh_from_db()
        return TourBookingNote.write(author=member.user, body=body, booking=booking)

    def it_shows_every_rows_notes_on_each_row(guide: Member, other: Member, rows: list[TourBooking]):
        _note(guide, rows[0], "Gina's note.")
        _note(other, rows[1], "Olive's note.")
        for row in rows:
            content = signed_in(guide).get(_notes_url(row), **HTMX).content.decode()
            assert "Gina&#x27;s note." in content and "Olive&#x27;s note." in content
        table = signed_in(guide).get(UPCOMING).content.decode()
        assert table.count("data-tour-note-count>2 notes<") == 2

    def it_never_emails_the_visitor_while_shared(guide: Member, other: Member, admin: Member, rows: list[TourBooking]):
        for member, row in ((other, rows[1]), (guide, rows[0]), (admin, rows[1])):
            client = signed_in(member)
            content = client.get(_notes_url(row), **HTMX).content.decode()
            assert 'name="email_visitor"' not in content
            assert client.post(_note_url(row), {"body": "Hi!", "email_visitor": "on"}).status_code == 403
        assert mail.outbox == []
        assert not TourBookingNote.objects.exists()

    def it_moves_the_notes_onto_the_row_a_guide_confirms(guide: Member, other: Member, rows: list[TourBooking]):
        _note(guide, rows[0], "Gina's note.")
        _note(other, rows[1], "Olive's note.")
        booking_service.confirm_tour_request(rows[1], actor=other.user)
        assert sorted(rows[1].notes.values_list("body", flat=True)) == ["Gina's note.", "Olive's note."]
        assert not rows[0].notes.exists()

    def it_moves_the_notes_to_the_row_taking_the_link_on_a_decline(
        guide: Member, other: Member, rows: list[TourBooking]
    ):
        _note(guide, rows[0], "Gina's note.")
        booking_service.decline_tour_request(rows[0], actor=guide.user)
        assert list(rows[1].notes.values_list("body", flat=True)) == ["Gina's note."]
        booking_service.decline_tour_request(rows[1], actor=other.user)
        assert list(rows[1].notes.values_list("body", flat=True)) == ["Gina's note."]

    def it_moves_the_notes_to_the_row_with_the_link_on_a_lapse(guide: Member, other: Member, rows: list[TourBooking]):
        _note(other, rows[1], "Olive's note.")
        booking_service.lapse_request(rows[1].pk, now=rows[1].confirm_by)
        assert list(rows[0].notes.values_list("body", flat=True)) == ["Olive's note."]

    def it_moves_the_notes_to_the_row_the_visitor_cancels(guide: Member, other: Member, rows: list[TourBooking]):
        _note(other, rows[1], "Olive's note.")
        booking_service.cancel_tour_by_visitor(rows[0])
        assert list(rows[0].notes.values_list("body", flat=True)) == ["Olive's note."]

    def it_opens_the_winners_notes_from_a_taken_row(guide: Member, other: Member, rows: list[TourBooking]):
        signed_in(other)
        early = signed_in(guide).post(_note_url(rows[1]), {"body": "Gina's note."})
        assert early["Location"] == f"{UPCOMING}?notes={rows[1].pk}"
        booking_service.confirm_tour_request(rows[0], actor=guide.user)
        rows[1].refresh_from_db()
        assert rows[1].note_target == rows[0]
        # The bell Olive got while it was shared links her own row; it opens Gina's thread now.
        bell = Notification.objects.get(user=other.user, trigger="tour.note_added")
        assert bell.url.startswith(f"{UPCOMING}?notes={rows[1].pk}")
        content = signed_in(other).get(_notes_url(rows[1]), **HTMX).content.decode()
        assert f'data-tour-notes-for="{rows[0].pk}"' in content and "Gina&#x27;s note." in content

    def it_posts_a_note_on_a_taken_row_to_the_winner(guide: Member, other: Member, rows: list[TourBooking]):
        signed_in(guide)
        booking_service.confirm_tour_request(rows[0], actor=guide.user)
        response = signed_in(other).post(_note_url(rows[1]), {"body": "Late note."})
        assert response["Location"] == f"{UPCOMING}?notes={rows[0].pk}"
        assert list(rows[0].notes.values_list("body", flat=True)) == ["Late note."]
        assert not rows[1].notes.exists()
        bell = Notification.objects.get(user=guide.user, trigger="tour.note_added")
        assert bell.url == f"{UPCOMING}?notes={rows[0].pk}#tour-booking-{rows[0].pk}"

    def it_keeps_pending_rows_on_their_own_after_a_decline_handoff(
        guide: Member, other: Member, rows: list[TourBooking]
    ):
        tess = make_guide(full_legal_name="Tess Third")
        signed_in(tess)
        tess.refresh_from_db()
        third = TourBookingFactory(
            guide=tess,
            starts_at=rows[0].starts_at,
            request_group=rows[0].request_group,
            status=TourBooking.Status.PENDING,
        )
        signed_in(guide)
        booking_service.decline_tour_request(rows[0], actor=guide.user)
        for row in (*rows, third):
            row.refresh_from_db()
        assert (rows[0].notes_moved_to_id, rows[1].notes_moved_to_id, third.notes_moved_to_id) == (
            rows[1].pk,
            None,
            None,
        )
        header = signed_in(tess).get(_notes_url(third), **HTMX).content.decode()
        assert f'data-tour-notes-for="{third.pk}"' in header and "Tess Third" in header
        signed_in(tess).post(_note_url(third), {"body": "Tess here."})
        assert list(third.notes.values_list("body", flat=True)) == ["Tess here."]
        assert "Tess here." in signed_in(other).get(_notes_url(rows[1]), **HTMX).content.decode()
        booking_service.confirm_tour_request(third, actor=tess.user)
        for row in rows:
            row.refresh_from_db()
            assert row.notes_moved_to_id == third.pk
        third.refresh_from_db()
        assert third.notes_moved_to_id is None
        assert list(third.notes.values_list("body", flat=True)) == ["Tess here."]

    def it_sends_a_note_on_a_declined_row_to_the_lowest_pending_row(
        guide: Member, other: Member, rows: list[TourBooking]
    ):
        tess = make_guide(full_legal_name="Tess Third")
        signed_in(tess)
        tess.refresh_from_db()
        third = TourBookingFactory(
            guide=tess,
            starts_at=rows[0].starts_at,
            request_group=rows[0].request_group,
            status=TourBooking.Status.PENDING,
        )
        booking_service.decline_tour_request(third, actor=tess.user)
        for row in (*rows, third):
            row.refresh_from_db()
        assert (rows[0].notes_moved_to_id, rows[1].notes_moved_to_id, third.notes_moved_to_id) == (
            None,
            None,
            rows[0].pk,
        )
        signed_in(tess).post(_note_url(third), {"body": "Tess, after declining."})
        assert list(rows[0].notes.values_list("body", flat=True)) == ["Tess, after declining."]
        assert "Tess, after declining." in signed_in(other).get(_notes_url(rows[1]), **HTMX).content.decode()

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_never_deadlocks_a_note_on_a_declined_row_against_a_confirm():
        import threading
        import time as clock
        from unittest.mock import patch

        from django.db import connection

        gina, olive, tess = (make_guide(full_legal_name=name) for name in ("Gina Guide", "Olive Other", "Tess Third"))
        group = uuid.uuid4()
        starts = local(_today() + timedelta(days=4), 16)
        rows = [
            TourBookingFactory(guide=who, starts_at=starts, request_group=group, status=TourBooking.Status.PENDING)
            for who in (gina, olive, tess)
        ]
        for member in (gina, olive):
            signed_in(member)
            member.refresh_from_db()
        tess_client = signed_in(tess)
        tess.refresh_from_db()
        booking_service.decline_tour_request(rows[2], actor=tess.user)
        real_lock = booking_service._lock_group
        locking = threading.Event()
        errors: list[BaseException] = []

        def slow_lock(booking: TourBooking) -> list[TourBooking]:
            group_rows = real_lock(booking)
            locking.set()
            clock.sleep(0.5)
            return group_rows

        def take() -> None:
            try:
                booking_service.confirm_tour_request(rows[1], actor=olive.user)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        def post() -> None:
            try:
                locking.wait(5)
                response = tess_client.post(_note_url(rows[2]), {"body": "Posted mid confirm."})
                assert response.status_code == 302
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        with patch.object(booking_service, "_lock_group", slow_lock):
            threads = [threading.Thread(target=take), threading.Thread(target=post)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        assert errors == []
        assert list(TourBookingNote.objects.values_list("booking_id", "body")) == [(rows[1].pk, "Posted mid confirm.")]

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lands_a_note_posted_during_the_take_on_the_winner():
        import threading
        import time as clock
        from unittest.mock import patch

        from django.db import connection

        gina, olive = make_guide(full_legal_name="Gina Guide"), make_guide(full_legal_name="Olive Other")
        group = uuid.uuid4()
        starts = local(_today() + timedelta(days=4), 16)
        rows = [
            TourBookingFactory(guide=who, starts_at=starts, request_group=group, status=TourBooking.Status.PENDING)
            for who in (gina, olive)
        ]
        signed_in(gina)
        olive_client = signed_in(olive)
        gina.refresh_from_db()
        real_gather = booking_service.gather_notes
        gathering = threading.Event()

        def slow_gather(group_rows: list[TourBooking], onto: TourBooking) -> None:
            gathering.set()
            clock.sleep(0.5)
            real_gather(group_rows, onto)

        def take() -> None:
            try:
                booking_service.confirm_tour_request(rows[0], actor=gina.user)
            finally:
                connection.close()

        def post() -> None:
            try:
                gathering.wait(5)
                olive_client.post(_note_url(rows[1]), {"body": "Posted mid take."})
            finally:
                connection.close()

        with patch.object(booking_service, "gather_notes", slow_gather):
            threads = [threading.Thread(target=take), threading.Thread(target=post)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        assert list(TourBookingNote.objects.values_list("booking_id", "body")) == [(rows[0].pk, "Posted mid take.")]


def describe_review_fixes():
    def it_stops_belling_a_writer_who_no_longer_gives_tours(guide: Member, other: Member, booked: TourBooking):
        signed_in(guide)
        signed_in(other).post(_note_url(booked), {"body": "Olive here."})
        other.admin_capabilities.all().delete()
        signed_in(guide).post(_note_url(booked), {"body": "Thanks, Olive."})
        assert not Notification.objects.filter(user=other.user, trigger="tour.note_added").exists()

    def it_marks_an_emailed_note_edited_after_sending(guide: Member, booked: TourBooking):
        signed_in(guide).post(_note_url(booked), {"body": "Park on 9th.", "email_visitor": "on"})
        note = booked.notes.get()
        note.edit(body="Park on 9th, by the ramp.")
        assert note.thread_marker == "Emailed to the visitor, edited after sending"

    def it_sends_a_started_tour_to_the_past_table(guide: Member):
        starts = timezone.now() - timedelta(hours=1)
        started = TourBookingFactory(guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1))
        from tours.notify import notes_url

        assert notes_url(started).startswith(f"{PAST}?notes=")
        assert started.table_url_name(timezone.now()) == "tours:past"


def describe_visitor_contact():
    """Felix (#1274): a visitor's email and phone reach only their own guide and the admins."""

    @pytest.fixture
    def contact(guide: Member) -> TourBooking:
        return TourBookingFactory(
            guide=guide,
            starts_at=local(_day(), 16),
            visitor_name="Sam Rivera",
            visitor_email="sam.private@example.com",
            visitor_phone="503 555 0142",
        )

    def _shows(member: Member, url: str, **extra: Any) -> bool:
        content = signed_in(member).get(url, **extra).content.decode()
        return "sam.private@example.com" in content or "555 0142" in content

    def it_shows_the_contact_on_upcoming_only_to_the_guide_and_admins(
        guide: Member, other: Member, admin: Member, contact: TourBooking
    ):
        assert _shows(guide, UPCOMING) and _shows(admin, UPCOMING)
        assert not _shows(other, UPCOMING)
        assert f'data-tour-booking="{contact.pk}"' in signed_in(other).get(UPCOMING).content.decode()

    def it_shows_the_contact_on_past_only_to_the_guide_and_admins(guide: Member, other: Member, admin: Member):
        starts = timezone.now() - timedelta(days=1)
        TourBookingFactory(
            guide=guide,
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
            visitor_email="sam.private@example.com",
            visitor_phone="503 555 0142",
        )
        assert _shows(guide, PAST) and _shows(admin, PAST)
        assert not _shows(other, PAST)

    def it_keeps_the_contact_in_a_marked_row_for_whoever_marks_it(guide: Member, admin: Member):
        starts = timezone.now() - timedelta(days=1)
        past = TourBookingFactory(
            guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1), visitor_email="sam.private@example.com"
        )
        for member in (guide, admin):
            row = signed_in(member).post(reverse("tours:booking_mark", args=[past.pk]), {"outcome": "attended"}, **HTMX)
            assert "sam.private@example.com" in row.content.decode()

    def it_never_puts_the_contact_in_notes_or_the_calendar(
        guide: Member, other: Member, admin: Member, contact: TourBooking
    ):
        for member in (guide, other, admin):
            assert not _shows(member, _notes_url(contact), **HTMX)
            assert not _shows(member, CALENDAR)
            assert not _shows(member, reverse("tours:calendar_events") + "?week_offset=1", **HTMX)
