"""A started tour stays on Upcoming until it ends, and the Cancelled tab says why a tour is off (#1885)."""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from core.models import SiteActivity
from membership.models import Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory
from tours.booking import (
    cancel_tour_by_staff,
    cancel_tour_by_visitor,
    confirm_tour_request,
    decline_tour_request,
    lapse_request,
)
from tours.models import TourBooking
from tours.notify import notes_url

pytestmark = pytest.mark.django_db

UPCOMING = reverse("tours:upcoming")
PAST = reverse("tours:past")
CANCELLED = reverse("tours:cancelled")
HTMX = {"HTTP_HX_REQUEST": "true"}
Status = TourBooking.Status
Reason = TourBooking.CancelReason


def _tour(guide: Member | None, minutes: int, **kwargs: Any) -> TourBooking:
    """A one hour tour starting ``minutes`` from now (negative: it already started)."""
    starts = timezone.now() + timedelta(minutes=minutes)
    return TourBookingFactory(guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1), **kwargs)


def _request(guide: Member, **kwargs: Any) -> TourBooking:
    kwargs = {"requested_at": timezone.now(), **kwargs}
    return _tour(guide, 5 * 24 * 60, status=Status.PENDING, **kwargs)


def _user(member: Member) -> User:
    """The member's account, which signing in makes."""
    signed_in(member)
    member.refresh_from_db()
    assert member.user is not None
    return member.user


def _page(member: Member, url: str) -> str:
    return signed_in(member).get(url).content.decode()


def _lists(content: str, booking: TourBooking) -> bool:
    return f'data-tour-booking="{booking.pk}"' in content


def describe_a_started_tour():
    @pytest.mark.parametrize(("minutes", "tab"), [(5, UPCOMING), (-1, UPCOMING), (-59, UPCOMING), (-61, PAST)])
    def it_is_on_upcoming_until_it_ends_then_on_past(guide: Member, minutes: int, tab: str):
        booking = _tour(guide, minutes)
        assert {url for url in (UPCOMING, PAST, CANCELLED) if _lists(_page(guide, url), booking)} == {tab}
        assert notes_url(booking).startswith(f"{tab}?")

    def it_offers_the_marks_and_nothing_that_would_change_it(guide: Member):
        booking = _tour(guide, -1, trade_at=timezone.now(), proposed_at=timezone.now())
        content = _page(guide, UPCOMING)
        assert 'data-tour-booking-status="booked">Started<' in content and "data-tour-mark-hint" in content
        assert 'data-tour-mark="attended"' in content and 'data-tour-mark="no_show"' in content
        for control in ("reschedule", "trade-open", "cancel", "reminder", "trade-status", "proposal"):
            assert f'data-tour-{control}="{booking.pk}"' not in content
        assert "data-tour-trade-status" not in content

    def it_offers_no_marks_before_the_start_or_to_another_guide(guide: Member):
        _tour(guide, 5)
        assert "data-tour-mark=" not in _page(guide, UPCOMING)
        TourBooking.objects.all().delete()
        booking = _tour(guide, -1)
        content = _page(make_guide(full_legal_name="Olive Other"), UPCOMING)
        assert _lists(content, booking)
        assert "data-tour-mark" not in content and f'data-tour-take="{booking.pk}"' not in content

    @pytest.mark.parametrize(("outcome", "label"), [("attended", "Attended"), ("no_show", "No show")])
    def it_stays_put_with_its_mark_when_marked(guide: Member, outcome: str, label: str):
        booking = _tour(guide, -1)
        client = signed_in(guide)
        url = reverse("tours:booking_mark", args=[booking.pk])
        row = client.post(url, {"outcome": outcome}, **HTMX).content.decode()
        page = client.get(UPCOMING).content.decode()
        for content in (row, page):
            assert _lists(content, booking) and f'data-tour-booking-status="{outcome}">{label}<' in content
            assert 'data-tour-mark="attended"' in content
        assert client.post(url, {"outcome": outcome})["Location"] == UPCOMING

    def it_lands_on_past_when_marked_after_the_end(guide: Member):
        booking = _tour(guide, -90)
        response = signed_in(guide).post(reverse("tours:booking_mark", args=[booking.pk]), {"outcome": "attended"})
        assert response["Location"] == PAST

    def it_keeps_the_chips_apart(guide: Member):
        started, request = _tour(guide, -1), _request(guide)
        attended = _tour(guide, -2, status=Status.ATTENDED)
        for show, listed in (("requested", {request}), ("confirmed", {started}), ("all", {started, request, attended})):
            content = _page(guide, f"{UPCOMING}?show={show}")
            assert {row for row in (started, request, attended) if _lists(content, row)} == listed

    def it_drops_a_request_nobody_answered_by_its_start(guide: Member):
        booking = _tour(guide, -1, status=Status.PENDING, requested_at=timezone.now())
        assert not any(_lists(_page(guide, url), booking) for url in (UPCOMING, PAST, CANCELLED))

    def it_lets_a_walk_in_under_way_be_marked_or_cancelled(guide: Member):
        booking = _tour(guide, -1, source=TourBooking.Source.WALK_IN)
        content = _page(guide, UPCOMING)
        assert 'data-tour-mark="attended"' in content and f'data-tour-cancel="{booking.pk}"' in content


def describe_cancel_reasons():
    def it_records_a_visitors_cancel(guide: Member):
        booking = cancel_tour_by_visitor(_tour(guide, 600))
        booking.refresh_from_db()
        assert (booking.cancel_reason, booking.cancelled_pill) == (Reason.VISITOR, "Cancelled")
        assert booking.cancelled_label.startswith("By the visitor, ") and booking.sequence == 1

    def it_records_a_staff_cancel(guide: Member):
        booking = cancel_tour_by_staff(_tour(guide, 600), actor=_user(guide))
        booking.refresh_from_db()
        assert (booking.cancel_reason, booking.cancelled_pill) == (Reason.STAFF, "Cancelled")
        assert booking.cancelled_label.startswith(f"By {guide.staff_label}, ")

    def it_records_a_decline(guide: Member):
        booking = decline_tour_request(_request(guide), actor=_user(guide))
        booking.refresh_from_db()
        assert (booking.cancel_reason, booking.cancelled_pill) == (Reason.DECLINED, "Declined")

    def it_records_a_lapse(guide: Member):
        booking = _request(guide)
        lapse_request(booking.pk, now=booking.confirm_by)
        booking.refresh_from_db()
        assert (booking.cancel_reason, booking.cancelled_pill) == (Reason.LAPSED, "Lapsed")
        assert booking.cancelled_label.startswith("Nobody confirmed it in time, ")

    def it_records_a_shared_request_another_guide_took_and_leaves_it_off_the_tab(guide: Member):
        group = "7b0d6b0e-52a6-4d0e-8f1c-3f4a3c0f7f10"
        mine, theirs = (_request(who, request_group=group) for who in (guide, make_guide()))
        confirm_tour_request(mine, actor=_user(guide))
        theirs.refresh_from_db()
        assert (theirs.cancel_reason, theirs.sequence) == (Reason.TAKEN, 0)
        assert not _lists(_page(guide, CANCELLED), theirs)

    def it_claims_nothing_it_does_not_know(guide: Member, django_user_model: Any):
        when = timezone.make_aware(datetime(2026, 12, 10, 15, 12))
        booking = _tour(guide, 600, status=Status.CANCELLED, cancelled_at=when)
        assert (booking.cancelled_pill, booking.cancelled_label) == ("Cancelled", "Dec 10, 3:12 PM")
        booking.cancelled_at = None
        assert booking.cancelled_label == ""
        user = django_user_model.objects.create_user(username="no-member")
        Member.objects.filter(user=user).delete()
        booking.cancelled_by = django_user_model.objects.get(pk=user.pk)
        assert booking.cancelled_label == "By an admin"


def describe_the_cancelled_tab():
    def it_lists_the_latest_cancel_first_with_notes_alone(guide: Member):
        now = timezone.now()
        rows = [
            _tour(guide, 600, status=Status.CANCELLED, cancelled_at=now - timedelta(days=days), cancel_reason=reason)
            for days, reason in ((3, Reason.VISITOR), (1, Reason.LAPSED), (2, Reason.DECLINED))
        ]
        kept = _tour(guide, 600)
        content = _page(guide, CANCELLED)
        order = [content.index(f'data-tour-booking="{rows[index].pk}"') for index in (1, 2, 0)]
        assert order == sorted(order) and not _lists(content, kept)
        assert all(f'data-tour-notes="{row.pk}"' in content for row in rows)
        assert ">Lapsed<" in content and ">Declined<" in content and ">Cancelled<" in content
        for control in ("data-tour-mark", "data-tour-reschedule", "data-tour-cancel=", "data-tour-take"):
            assert control not in content
        assert notes_url(rows[0]).startswith(f"{CANCELLED}?")

    def it_filters_by_guide_and_hides_the_visitors_contact_from_other_guides(guide: Member, admin: Member):
        other = make_guide(full_legal_name="Olive Other")
        booking = _tour(guide, 600, status=Status.CANCELLED, visitor_email="sam@example.com")
        assert not _lists(_page(guide, f"{CANCELLED}?guide={other.pk}"), booking)
        seen = _page(other, CANCELLED)
        assert _lists(seen, booking) and "sam@example.com" not in seen
        assert all("sam@example.com" in _page(who, CANCELLED) for who in (guide, admin))

    def it_says_so_when_empty(guide: Member):
        assert 'data-tours-empty="cancelled"' in _page(guide, CANCELLED)
        assert "No cancelled tours for" in _page(guide, f"{CANCELLED}?guide={guide.pk}")

    def it_sends_a_plain_member_to_give_tours(plain: Member):
        assert signed_in(plain).get(CANCELLED)["Location"] == reverse("tours:give")

    def it_comes_back_to_the_tab_after_a_note(guide: Member):
        booking = _tour(guide, 600, status=Status.CANCELLED)
        url = reverse("tours:booking_note", args=[booking.pk])
        response = signed_in(guide).post(url, {"body": "They may rebook.", "next": CANCELLED})
        assert response["Location"].startswith(CANCELLED)


def describe_the_backfill():
    def it_reads_the_log_then_the_canceller_and_undoes_itself(guide: Member):
        migration = importlib.import_module("tours.migrations.0023_cancel_reason")
        Kind = SiteActivity.Kind
        user = _user(guide)

        def old(kind: Any = None, actor: Any = None, **kwargs: Any) -> TourBooking:
            booking = _tour(guide, 600, status=Status.CANCELLED, **kwargs)
            if kind is not None:
                SiteActivity.objects.create(kind=kind, target=booking, actor=actor)
            return booking

        expected = {
            old(Kind.TOUR_LAPSED): Reason.LAPSED,
            old(Kind.TOUR_DECLINED, user, cancelled_by=user): Reason.DECLINED,
            old(Kind.TOUR_CANCELLED): Reason.VISITOR,
            old(Kind.TOUR_CANCELLED, user, cancelled_by=user): Reason.STAFF,
            old(cancelled_by=user): Reason.STAFF,
            old(cancelled_by=user, request_group="7b0d6b0e-52a6-4d0e-8f1c-3f4a3c0f7f10"): Reason.TAKEN,
            old(): "",
            _tour(guide, 600): "",
        }
        migration.read_reasons(apps, None)
        for booking, reason in expected.items():
            booking.refresh_from_db()
            assert booking.cancel_reason == reason
        migration.forget_reasons(apps, None)
        assert not TourBooking.objects.exclude(cancel_reason="").exists()
