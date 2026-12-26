"""A tour's life in the Activity feed and the leadership activity log (#1410).

Every tour event writes one ``SiteActivity`` row inside the change's own transaction, and each of
those kinds is in ``ACTIVITY_LOG_KINDS``, so the line posts to the Activity log webhook on commit
through the durable queue, as orientations do.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx
from django.contrib.auth.models import User
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.activity_feed_filters import ActivityFeedFilterForm
from core.activity_log import activity_link, activity_message, activity_name, escape_line_text
from core.models import ACTIVITY_LOG_KINDS, SITE_ACTIVITY_CATEGORIES, SiteActivity, SiteConfiguration
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourHoursFactory, local
from tours.activity import KINDS, log_tour_change
from tours.booking import (
    Visitor,
    answer_tour_proposal,
    book_tour,
    cancel_tour_by_staff,
    cancel_tour_by_visitor,
    confirm_tour_request,
    decline_tour_request,
    lapse_request,
    mark_tour_outcome,
    propose_tour_time,
    reschedule_tour,
)
from tours.models import TourBooking, TourGuideSettings
from tours.notify import notes_url, short_when

pytestmark = pytest.mark.django_db

# NOW is Sunday 2030-01-06, 55 hours before Tuesday the 8th's tours at 4:00 and 5:00 PM: past the 48 hours a
# Confirm First guide's tour needs on the website (#1592).
NOW = local(date(2030, 1, 6), 9)
TUESDAY = date(2030, 1, 8)
FOUR = local(TUESDAY, 16)
FIVE = local(TUESDAY, 17)
AFTER = FOUR + timedelta(hours=2)
WEBHOOK = "https://discord.com/api/webhooks/1410/activity"
TOUR_KINDS = {
    SiteActivity.Kind.TOUR_REQUESTED,
    SiteActivity.Kind.TOUR_CONFIRMED,
    SiteActivity.Kind.TOUR_DECLINED,
    SiteActivity.Kind.TOUR_HANDED_OFF,
    SiteActivity.Kind.TOUR_LAPSED,
    SiteActivity.Kind.TOUR_CANCELLED,
    SiteActivity.Kind.TOUR_MOVED,
    SiteActivity.Kind.TOUR_ATTENDED,
    SiteActivity.Kind.TOUR_NO_SHOW,
}


def _visitor() -> Visitor:
    return Visitor(name="Sam Rivera", email="sam@example.com", phone="", party_size=2)


def _rows() -> list[SiteActivity]:
    return list(SiteActivity.objects.filter(kind__in=TOUR_KINDS).order_by("pk"))


def _kinds() -> list[str]:
    return [row.kind for row in _rows()]


def _user(member: Member) -> User:
    signed_in(member)
    member.refresh_from_db()
    assert member.user is not None
    return member.user


def _turn_on() -> None:
    config = SiteConfiguration.load()
    config.discord_activity_webhook_url = WEBHOOK
    config.save()


def _posted(route: respx.Route) -> list[str]:
    return [json.loads(call.request.content)["content"] for call in route.calls]


@pytest.fixture
def hours(guide: Member) -> Any:
    return TourHoursFactory(guide=guide, seats=4)


@pytest.fixture
def booked(guide: Member, hours: Any) -> TourBooking:
    return TourBookingFactory(guide=guide, starts_at=FOUR, party_size=2, visitor_name="Sam Rivera")


@pytest.fixture
def first(guide: Member, hours: Any) -> Member:
    """The guide confirms first, with a notice short enough for NOW's Tuesday tours (55 hours off)."""
    TourGuideSettings.objects.update_or_create(
        guide=guide, defaults={"confirm_mode": TourGuideSettings.ConfirmMode.FIRST, "min_notice_minutes": 25 * 60}
    )
    _user(guide)
    guide.refresh_from_db()
    return guide


def describe_the_kinds():
    def it_posts_every_tour_kind_to_the_activity_log():
        assert TOUR_KINDS <= ACTIVITY_LOG_KINDS

    def it_files_every_tour_kind_under_tours_in_the_feed():
        label, kinds = SITE_ACTIVITY_CATEGORIES["tours"]
        assert (label, set(kinds)) == ("Tours", TOUR_KINDS)

    def it_maps_a_booking_made_at_once_and_a_confirm_to_confirmed():
        assert KINDS["booked"] == KINDS["confirmed"] == SiteActivity.Kind.TOUR_CONFIRMED

    def it_has_a_handed_off_kind_ready_for_1409_that_words_its_own_line(booked: TourBooking):
        row = SiteActivity.log(SiteActivity.Kind.TOUR_HANDED_OFF, target=booked)
        assert row.line.headline.startswith("Tour handed off: Sam Rivera with ")


def describe_booking():
    def it_logs_one_confirmed_row_for_a_website_booking_confirmed_at_once(guide: Member, hours: Any):
        booking = book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(), now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_CONFIRMED]
        row = _rows()[0]
        assert row.target == booking
        assert row.actor is None

    def it_logs_one_confirmed_row_for_a_kiosk_booking(first: Member):
        book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), source=TourBooking.Source.KIOSK, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_CONFIRMED]

    def it_logs_a_request_for_a_guide_who_confirms_first(first: Member):
        book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_REQUESTED]


def describe_answering_a_request():
    def it_logs_the_guides_confirm_naming_them(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        confirm_tour_request(booking, actor=first.user, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_REQUESTED, SiteActivity.Kind.TOUR_CONFIRMED]
        assert _rows()[1].actor == first.user

    def it_logs_the_guides_decline_naming_them(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        decline_tour_request(booking, actor=first.user, message="Away", now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_REQUESTED, SiteActivity.Kind.TOUR_DECLINED]
        assert _rows()[1].actor == first.user

    def it_logs_a_declines_hand_off_once_naming_the_guide_who_declined(first: Member):
        """#1510: a Decline that finds a free guide is one handed off row, the guide's doing, not the System's."""
        alex = make_guide(full_legal_name="Alex Other")
        TourHoursFactory(guide=alex, seats=4)
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        decline_tour_request(booking, actor=first.user, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_REQUESTED, SiteActivity.Kind.TOUR_HANDED_OFF]
        handed = _rows()[1]
        assert handed.actor == first.user and not handed.is_automatic
        assert handed.line.headline.startswith("Tour handed off: Sam Rivera with Alex Other")

    def it_logs_a_lapse_as_a_jobs_doing_that_names_nobody(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        lapse_request(booking.pk, now=booking.confirm_by)
        assert _kinds() == [SiteActivity.Kind.TOUR_REQUESTED, SiteActivity.Kind.TOUR_LAPSED]
        lapsed = _rows()[1]
        assert lapsed.actor is None
        assert lapsed.is_automatic
        assert lapsed.by == "System"
        assert activity_name(lapsed) == ""


def describe_a_shared_request_lapsing():
    def it_logs_one_lapse_for_the_whole_group_on_the_row_with_the_visitors_link(guide: Member, hours: Any):
        other = make_guide(full_legal_name="Olive Other")
        TourHoursFactory(guide=other, seats=4)
        group = uuid4()
        rows = [
            TourBookingFactory(
                guide=member,
                starts_at=FOUR,
                party_size=2,
                visitor_name="Sam Rivera",
                status=TourBooking.Status.PENDING,
                request_group=group,
            )
            for member in (guide, other)
        ]
        lapse_request(rows[1].pk, now=rows[1].confirm_by)
        assert {row.status for row in TourBooking.objects.filter(request_group=group)} == {TourBooking.Status.CANCELLED}
        assert _kinds() == [SiteActivity.Kind.TOUR_LAPSED]
        assert _rows()[0].target == rows[0]


def describe_cancelling():
    def it_logs_the_visitors_cancel_and_names_the_visitor(booked: TourBooking):
        cancel_tour_by_visitor(booked, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_CANCELLED]
        row = _rows()[0]
        assert row.actor is None
        assert row.by == "Sam Rivera"
        assert activity_name(row) == "Sam Rivera"

    def it_logs_a_staff_cancel_naming_who_cancelled(booked: TourBooking, admin: Member):
        actor = _user(admin)
        cancel_tour_by_staff(booked, actor=actor, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_CANCELLED]
        row = _rows()[0]
        assert row.actor == actor
        assert activity_name(row) == admin.activity_log_name

    def it_logs_nothing_when_the_change_rolls_back(booked: TourBooking, guide: Member):
        with pytest.raises(RuntimeError), transaction.atomic():
            cancel_tour_by_staff(booked, actor=_user(guide), now=NOW)
            raise RuntimeError
        assert _kinds() == []


def describe_moving():
    def it_logs_the_visitors_move_naming_the_old_time_and_the_new(guide: Member, booked: TourBooking):
        reschedule_tour(booked, guide=guide, starts_at=FIVE, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_MOVED]
        headline = _rows()[0].line.headline
        assert headline.endswith(f", from {short_when(FOUR)} to {short_when(FIVE)}")

    def it_logs_a_staff_move_once_the_visitor_accepts_it(guide: Member, booked: TourBooking):
        proposed = propose_tour_time(booked, guide=guide, starts_at=FIVE, actor=_user(guide), now=NOW)
        assert _kinds() == []
        answer_tour_proposal(proposed, accept=True, proposal=proposed.proposal_key, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_MOVED]
        assert f"from {short_when(FOUR)} to {short_when(FIVE)}" in _rows()[0].line.headline


def describe_marking():
    def it_logs_attended_and_no_show_naming_who_marked(booked: TourBooking, guide: Member):
        actor = _user(guide)
        mark_tour_outcome(booked, TourBooking.Status.ATTENDED, actor=actor, now=AFTER)
        mark_tour_outcome(booked, TourBooking.Status.NO_SHOW, actor=actor, now=AFTER)
        assert _kinds() == [SiteActivity.Kind.TOUR_ATTENDED, SiteActivity.Kind.TOUR_NO_SHOW]
        assert {row.actor for row in _rows()} == {actor}

    def it_logs_nothing_more_for_the_mark_a_tour_already_has(booked: TourBooking):
        mark_tour_outcome(booked, TourBooking.Status.ATTENDED, now=AFTER)
        mark_tour_outcome(booked, TourBooking.Status.ATTENDED, now=AFTER)
        assert _kinds() == [SiteActivity.Kind.TOUR_ATTENDED]

    def it_names_who_marked_it_from_the_past_tab(guide: Member):
        client = signed_in(guide)
        guide.refresh_from_db()
        started = TourBookingFactory(guide=guide, starts_at=timezone.now() - timedelta(hours=2))
        response = client.post(reverse("tours:booking_mark", args=[started.pk]), {"outcome": "no_show"})
        assert response.status_code in (200, 302)
        assert _kinds() == [SiteActivity.Kind.TOUR_NO_SHOW]
        assert _rows()[0].actor == guide.user


def describe_the_line():
    def it_names_the_visitor_the_guide_and_when(booked: TourBooking, guide: Member):
        row = log_tour_change(booked, "booked")
        assert row.line.headline == f"Tour confirmed: Sam Rivera with {guide.staff_label}, {short_when(FOUR)}"
        log_line = booked.describe_activity_log(row).headline
        assert log_line == f"Tour confirmed: Sam Rivera with {guide.activity_log_name}, {short_when(FOUR)}"

    def it_says_no_guide_when_nobody_is_assigned():
        unassigned = TourBookingFactory(guide=None, starts_at=FOUR, visitor_name="Sam Rivera")
        assert log_tour_change(unassigned, "cancelled").line.headline.startswith(
            "Tour cancelled: Sam Rivera with no guide, "
        )

    def it_links_every_line_to_the_bookings_notes_on_the_tours_page(booked: TourBooking, settings):
        settings.MEMBER_BASE_URL = "https://members.example"
        row = log_tour_change(booked, "booked")
        expected = f"https://members.example{reverse('tours:upcoming')}?notes={booked.pk}#tour-booking-{booked.pk}"
        assert activity_link(row) == expected
        assert expected in activity_message(row)

    def it_links_the_same_notes_the_bell_opens(booked: TourBooking):
        yesterday = timezone.now() - timedelta(days=1)
        TourBooking.objects.filter(pk=booked.pk).update(starts_at=yesterday, ends_at=yesterday + timedelta(hours=1))
        mark_tour_outcome(booked, TourBooking.Status.ATTENDED)
        booked.refresh_from_db()
        assert booked.activity_url == notes_url(booked)
        assert booked.activity_url.startswith(f"{reverse('tours:past')}?notes={booked.pk}")

    @pytest.mark.parametrize(
        ("status", "days_ago"),
        [
            (TourBooking.Status.CANCELLED, 0),  # a cancel, a decline or a lapse: on Cancelled
            (TourBooking.Status.PENDING, 40),  # a request whose start passed unanswered: on no tab
            (TourBooking.Status.ATTENDED, 400),  # far past the Past tab's first page
        ],
        ids=["cancelled", "unanswered", "old"],
    )
    def it_opens_the_booking_whatever_its_status_or_age(status: str, days_ago: int, guide: Member):
        client = signed_in(guide)
        starts = timezone.now() + timedelta(days=3) if days_ago == 0 else timezone.now() - timedelta(days=days_ago)
        for _ in range(30):  # more than a page of newer tours ahead of it
            TourBookingFactory(guide=guide, starts_at=timezone.now() - timedelta(days=1))
        booking = TourBookingFactory(guide=guide, starts_at=starts, status=status, visitor_name="Quinn Lowe")
        page = client.get(booking.activity_url)
        assert page.status_code == 200
        assert f'hx-get="{reverse("tours:booking_notes", args=[booking.pk])}?' in page.content.decode()
        notes = client.get(reverse("tours:booking_notes", args=[booking.pk]), HTTP_HX_REQUEST="true")
        assert f'data-tour-notes-for="{booking.pk}"' in notes.content.decode()
        assert "Quinn Lowe" in notes.content.decode()

    def it_shows_a_visitors_markdown_and_link_syntax_as_typed(booked: TourBooking):
        booked.visitor_name = "**Sam** [x](https://evil.example)"
        booked.save(update_fields=["visitor_name"])
        message = activity_message(log_tour_change(booked, "cancelled"))
        assert escape_line_text("**Sam** [x](https://evil.example)") in message
        assert "\\*\\*Sam\\*\\*" in message
        assert "\\[x\\]\\(https://evil.example\\)" in message
        assert "[x](" not in message

    def it_shows_in_the_feed_under_the_tours_category(booked: TourBooking):
        log_tour_change(booked, "booked")
        SiteActivity.log(SiteActivity.Kind.LOGIN)
        form = ActivityFeedFilterForm({"category": "tours"})
        assert list(form.filter(SiteActivity.objects.all()).values_list("kind", flat=True)) == ["tour_confirmed"]


def describe_the_post():
    @respx.mock
    def it_queues_one_line_to_the_webhook_for_a_booking_made_at_once(
        guide: Member, hours: Any, django_capture_on_commit_callbacks
    ):
        _turn_on()
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(), now=NOW)
        posted = _posted(route)
        assert len(posted) == 1
        assert posted[0].startswith(f"Tour confirmed: Sam Rivera with {guide.activity_log_name}, ")

    @respx.mock
    @pytest.mark.parametrize(
        "act",
        [
            lambda booking, user: cancel_tour_by_visitor(booking, now=NOW),
            lambda booking, user: cancel_tour_by_staff(booking, actor=user, now=NOW),
            lambda booking, user: reschedule_tour(booking, guide=booking.guide, starts_at=FIVE, now=NOW),
            lambda booking, user: mark_tour_outcome(booking, TourBooking.Status.ATTENDED, actor=user, now=AFTER),
            lambda booking, user: mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, actor=user, now=AFTER),
        ],
        ids=["visitor cancel", "staff cancel", "move", "attended", "no show"],
    )
    def it_queues_a_line_for_each_change(act, booked: TourBooking, guide: Member, django_capture_on_commit_callbacks):
        _turn_on()
        user = _user(guide)
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            act(booked, user)
        assert len(_posted(route)) == 1
        assert _posted(route)[0].startswith(_rows()[0].get_kind_display())

    @respx.mock
    def it_queues_a_line_for_each_answer_to_a_request(first: Member, django_capture_on_commit_callbacks):
        _turn_on()
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            confirmed = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
            confirm_tour_request(confirmed, actor=first.user, now=NOW)
            declined = book_tour(
                guide=first,
                starts_at=FIVE,
                visitor=Visitor(name="Kim Lee", email="kim@example.com", phone="", party_size=1),
                now=NOW,
            )
            decline_tour_request(declined, actor=first.user, now=NOW)
        assert [line.split(":")[0] for line in _posted(route)] == [
            "Tour requested",
            "Tour confirmed",
            "Tour requested",
            "Tour declined",
        ]

    @respx.mock
    def it_queues_a_lapse_line_naming_nobody_after_the_tour(first: Member, django_capture_on_commit_callbacks):
        _turn_on()
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        with django_capture_on_commit_callbacks(execute=True):
            lapse_request(booking.pk, now=booking.confirm_by)
        (line,) = _posted(route)
        assert line.startswith("Tour lapsed: Sam Rivera with ")
        assert line.count("Sam Rivera") == 1  # named in the headline only, never as who acted

    @respx.mock
    def it_posts_nothing_when_the_webhook_is_blank(booked: TourBooking, django_capture_on_commit_callbacks):
        route = respx.route().mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            cancel_tour_by_visitor(booked, now=NOW)
        assert _kinds() == [SiteActivity.Kind.TOUR_CANCELLED]
        assert not route.called


def describe_who_the_line_names():
    def it_names_a_signed_in_guide_by_preferred_name_only(booked: TourBooking):
        guide = make_guide(full_legal_name="Olive Other", preferred_name="Liv")
        row = log_tour_change(booked, "cancelled", actor=_user(guide))
        assert activity_name(row) == "Liv"

    def it_never_names_the_visitor_by_email(booked: TourBooking):
        row = log_tour_change(booked, "cancelled")
        assert "@" not in activity_message(row)

    def it_reads_a_member_visitor_by_the_name_they_booked_under(guide: Member, hours: Any):
        member = MemberFactory(full_legal_name="Robin Vale")
        booking = book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(), user=_user(member), now=NOW)
        assert booking.activity_log_name == "Sam Rivera"
