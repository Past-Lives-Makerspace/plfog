"""My Hours' Confirming Bookings card is back (#1408): a guide picks Confirm Automatically or Confirm First.

#1309 took the card away; Mel wants to say yes to each tour before it is hers. The card sits under
Booking Notice, only where Booking Notice shows, saves itself on change, and an admin sets any
guide's through ``?member=``. Confirm First makes a website booking a request; the kiosk books at
once. Who gets a time nobody has booked never reads the mode, and a request counts like a booking.
"""

from __future__ import annotations

import re
from datetime import date, time, timedelta
from typing import Any

import pytest
from django.core import mail
from django.urls import reverse

from membership.models import Member
from tests.membership.factories import GuildFactory, MemberFactory
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourHoursFactory, local
from tours.availability import open_tours, upcoming_tours_by_guide
from tours.booking import (
    Visitor,
    answer_tour_proposal,
    book_tour,
    confirm_tour_request,
    lapse_request,
    propose_tour_time,
    reschedule_tour,
)
from tours.tasks import lapse_tour_request
from membership.models import AdminCapability
from membership.permission_setup import SetupState
from tours import setup as tour_setup
from tours.forms import TourConfirmModeForm
from tours.views import GIVE_TOURS_TUTORIAL
from tours.models import TourBooking, TourGuideSettings

pytestmark = pytest.mark.django_db

# NOW is Sunday 2030-01-06, 55 hours before Tuesday the 8th's tours at 4:00 and 5:00 PM: past the 48 hours a
# Confirm First guide's tour needs on the website (#1592).
NOW = local(date(2030, 1, 6), 9)
TUESDAY = date(2030, 1, 8)
FOUR = local(TUESDAY, 16)
FIVE = local(TUESDAY, 17)
NEXT_TUESDAY = TUESDAY + timedelta(days=7)
AUTOSAVE = {"HTTP_X_AUTOSAVE": "1"}
SAVE = reverse("tours:confirm_mode_save")
MY_HOURS = reverse("hours:my_hours")
AUTOMATIC = TourGuideSettings.ConfirmMode.AUTOMATIC
FIRST = TourGuideSettings.ConfirmMode.FIRST


@pytest.fixture
def amber() -> Member:
    """A guide with Tuesday 4:00 to 6:00 PM every week, posted first."""
    member = make_guide(full_legal_name="Amber Capwell")
    TourHoursFactory(guide=member)
    return member


@pytest.fixture
def dayzie() -> Member:
    """A second guide with the very same Tuesday hours, posted after Amber's."""
    member = make_guide(full_legal_name="Dayzie Dee")
    TourHoursFactory(guide=member)
    return member


def _visitor(email: str = "sam@example.com") -> Visitor:
    return Visitor(name="Sam Rivera", email=email, phone="", party_size=2)


def _mode(member: Member) -> str:
    return TourGuideSettings.confirm_mode_for(member)


def _card(page: str) -> str:
    """The Confirming Bookings card's markup alone."""
    return page.split("data-tour-confirm-mode")[1].split("</form>")[0]


def _checked(card: str) -> list[str]:
    """The values of the card's checked radios."""
    return re.findall(r'<input type="radio" name="confirm_mode" value="(\w+)"[^>]*\bchecked\b', card)


def describe_the_card():
    def it_shows_confirm_automatically_picked_by_default_with_a_line_for_each(amber: Member):
        page = signed_in(amber).get(MY_HOURS).content.decode()
        assert page.index("data-hours-notice") < page.index("data-hours-confirm-mode")
        assert 'data-autosave="change" data-autosave-key="confirm"' in page
        assert 'data-guidance-target="tours.confirm-mode"' in page
        card = _card(page)
        assert _checked(card) == ["automatic"]
        assert re.findall(r'name="confirm_mode" value="(\w+)"', card) == ["automatic", "first"]
        assert "Confirm Automatically" in card and "Confirm First" in card
        assert TourGuideSettings.MODE_SUMMARIES[AUTOMATIC] in card
        assert TourGuideSettings.MODE_SUMMARIES[FIRST] in card
        assert f'name="guide" value="{amber.pk}"' in card
        assert "one of your tours" in card
        assert 'data-tour-save-status="confirm"' in card

    def it_shows_confirm_first_picked_once_chosen(amber: Member):
        TourGuideSettings.objects.create(guide=amber, confirm_mode=FIRST)
        assert _checked(_card(signed_in(amber).get(MY_HOURS).content.decode())) == ["first"]

    def it_shows_an_admin_the_guides_own_choice(amber: Member):
        TourGuideSettings.objects.create(guide=amber, confirm_mode=FIRST)
        admin = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        card = _card(signed_in(admin).get(f"{MY_HOURS}?member={amber.pk}").content.decode())
        assert _checked(card) == ["first"]
        assert f'name="guide" value="{amber.pk}"' in card
        assert f"one of {amber.staff_label}'s tours" in card

    def it_never_shows_for_someone_whose_hours_are_only_for_orientations():
        orientor = MemberFactory()
        GuildFactory(guild_lead=orientor)
        page = signed_in(orientor).get(MY_HOURS).content.decode()
        assert "data-tour-confirm-mode" not in page and "data-hours-notice" not in page

    def it_says_what_each_choice_means():
        assert (
            TourGuideSettings(confirm_mode=AUTOMATIC).summary == "New bookings are confirmed at once, and you are told."
        )
        assert TourGuideSettings(confirm_mode=FIRST).summary == "Each booking waits for you to confirm or decline it."
        assert TourConfirmModeForm().choice_hints == {
            "automatic": TourGuideSettings.MODE_SUMMARIES[AUTOMATIC],
            "first": TourGuideSettings.MODE_SUMMARIES[FIRST],
        }


def describe_saving_it():
    def it_saves_each_choice_on_change(amber: Member):
        client = signed_in(amber)
        response = client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"}, **AUTOSAVE)
        assert response.json() == {"saved": True, "rows": {}}
        assert _mode(amber) == FIRST
        client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "automatic"}, **AUTOSAVE)
        assert _mode(amber) == AUTOMATIC

    def it_leaves_the_booking_notice_as_it_was(amber: Member):
        TourGuideSettings.objects.create(guide=amber, min_notice_minutes=15)
        signed_in(amber).post(SAVE, {"confirm_mode": "first"}, **AUTOSAVE)
        saved = TourGuideSettings.objects.get(guide=amber)
        assert (saved.confirm_mode, saved.min_notice_minutes) == (FIRST, 15)

    def it_refuses_a_choice_that_is_not_one(amber: Member):
        response = signed_in(amber).post(SAVE, {"guide": str(amber.pk), "confirm_mode": "never"}, **AUTOSAVE)
        assert response.status_code == 422 and list(response.json()["errors"]) == ["confirm_mode"]
        assert not TourGuideSettings.objects.filter(guide=amber).exists()

    def it_saves_without_the_script_with_a_flash(amber: Member):
        client = signed_in(amber)
        response = client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"}, follow=True)
        assert response.redirect_chain == [(MY_HOURS, 302)]
        assert "Confirming bookings saved." in response.content.decode()
        assert _mode(amber) == FIRST
        refused = client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "never"}, follow=True)
        assert "Select a valid choice." in refused.content.decode()
        assert _mode(amber) == FIRST

    def it_lets_an_admin_set_any_guides_and_lands_back_on_their_hours(amber: Member):
        admin = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        response = signed_in(admin).post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"})
        assert response.status_code == 302 and response["Location"] == f"{MY_HOURS}?member={amber.pk}"
        assert _mode(amber) == FIRST
        assert not TourGuideSettings.objects.filter(guide=admin).exists()

    def it_refuses_a_guide_posting_another_guides_pk(amber: Member, dayzie: Member):
        response = signed_in(dayzie).post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"}, **AUTOSAVE)
        assert response.status_code == 403
        assert not TourGuideSettings.objects.filter(guide=amber).exists()

    def it_turns_away_a_member_who_gives_no_tours_and_a_get():
        plain = MemberFactory()
        assert signed_in(plain).post(SAVE, {"confirm_mode": "first"}).status_code == 403
        assert signed_in(make_guide()).get(SAVE).status_code == 405


def describe_what_the_choice_does():
    def it_makes_a_website_booking_a_request_and_books_a_kiosk_one_at_once(amber: Member):
        client = signed_in(amber)
        client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"}, **AUTOSAVE)
        website = book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW)
        assert website.status == TourBooking.Status.PENDING
        kiosk = book_tour(
            guide=amber, starts_at=FIVE, visitor=_visitor("lee@example.com"), source=TourBooking.Source.KIOSK, now=NOW
        )
        assert kiosk.status == TourBooking.Status.BOOKED
        upcoming = client.get(reverse("tours:upcoming")).content.decode()
        assert f'data-tour-booking="{website.pk}"' in upcoming and 'data-tour-booking-status="pending"' in upcoming
        assert f'data-tour-confirm="{website.pk}"' in upcoming and f'data-tour-decline="{website.pk}"' in upcoming

    def it_books_the_next_website_visitor_at_once_after_switching_back(amber: Member):
        client = signed_in(amber)
        client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "first"}, **AUTOSAVE)
        assert book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW).status == TourBooking.Status.PENDING
        client.post(SAVE, {"guide": str(amber.pk), "confirm_mode": "automatic"}, **AUTOSAVE)
        later = book_tour(guide=amber, starts_at=FIVE, visitor=_visitor("lee@example.com"), now=NOW)
        assert later.status == TourBooking.Status.BOOKED


MODES = [(AUTOMATIC, AUTOMATIC), (AUTOMATIC, FIRST), (FIRST, AUTOMATIC), (FIRST, FIRST)]


def describe_who_gets_a_time_nobody_has_booked():
    """Felix (#1408): a guide on Confirm First is never skipped or favoured for an unclaimed time."""

    def _choose(amber: Member, dayzie: Member, modes: tuple[str, str]) -> None:
        for member, mode in zip((amber, dayzie), modes, strict=True):
            TourGuideSettings.objects.create(guide=member, confirm_mode=mode)

    @pytest.mark.parametrize("modes", MODES)
    def it_goes_to_the_guide_with_fewer_upcoming_tours_whatever_either_chose(
        amber: Member, dayzie: Member, modes: tuple[str, str]
    ):
        _choose(amber, dayzie, modes)
        TourBookingFactory(guide=amber, starts_at=local(NEXT_TUESDAY, 16))
        assert [tour.guide for tour in open_tours(TUESDAY, TUESDAY, now=NOW)] == [dayzie, dayzie]

    @pytest.mark.parametrize("modes", MODES)
    def it_counts_a_pending_request_as_an_upcoming_tour(amber: Member, dayzie: Member, modes: tuple[str, str]):
        _choose(amber, dayzie, modes)
        TourBookingFactory(guide=amber, starts_at=local(NEXT_TUESDAY, 16))
        for hour in (16, 17):
            TourBookingFactory(guide=dayzie, starts_at=local(NEXT_TUESDAY, hour), status=TourBooking.Status.PENDING)
        assert upcoming_tours_by_guide(NOW) == {amber.pk: 1, dayzie.pk: 2}
        assert [tour.guide for tour in open_tours(TUESDAY, TUESDAY, now=NOW)] == [amber, amber]


def _learn_how(member: Member) -> tuple[str, ...]:
    """The bullets of the guide's Learn How a Tour Day Goes step on their Get Set Up card."""
    state = SetupState.load(member, AdminCapability.Capability.TOUR_GUIDE, celebrate=False)
    assert state is not None
    return next(view.step.how for view in state.steps if view.step.key == tour_setup.LEARN)


def describe_what_guides_are_told_about_confirming():
    """#1408: nothing says "nothing to confirm" any more; a known guide is told their own mode."""

    def it_tells_a_guide_on_confirm_automatically_bookings_are_confirmed_at_once(amber: Member):
        assert _learn_how(amber) == (tour_setup.CONFIRMS_AT_ONCE, *tour_setup.TOUR_DAY_LINES)
        TourGuideSettings.objects.create(guide=amber, confirm_mode=AUTOMATIC)
        assert _learn_how(amber)[0] == tour_setup.CONFIRMS_AT_ONCE

    def it_tells_a_guide_on_confirm_first_to_confirm_each_one_on_upcoming(amber: Member):
        TourGuideSettings.objects.create(guide=amber, confirm_mode=FIRST)
        assert _learn_how(amber) == (tour_setup.CONFIRMS_FIRST, *tour_setup.TOUR_DAY_LINES)
        assert "Confirm or Decline on Upcoming" in tour_setup.CONFIRMS_FIRST
        page = signed_in(amber).get(reverse("tours:upcoming")).content.decode()
        assert "You are on Confirm First: each website booking waits as a request" in page

    def it_tells_everyone_on_give_tours_both_ways():
        page = signed_in(MemberFactory()).get(reverse("tours:give")).content.decode()
        # The whole page also carries the changelog (#1312's entry says "nothing to confirm"): anchor on the list item.
        assert "<li>Give every tour booked in your hours. Bookings are confirmed at once, unless you pick" in page
        assert "<li>Give every tour booked in your hours. There is nothing to confirm.</li>" not in page
        lines = [line for step in GIVE_TOURS_TUTORIAL for line in step.points]
        assert any("unless you pick Confirm First on My Hours" in line for line in lines)
        assert not any("nothing to confirm" in line.lower() for line in lines)


SIX = local(TUESDAY, 18)
SEVEN = local(TUESDAY, 19)


def _with_user(member: Member) -> Member:
    """The member with a linked account, so their emails have an address."""
    signed_in(member)
    member.refresh_from_db()
    return member


@pytest.fixture
def mel() -> Member:
    """A guide giving Tuesday 6:00 to 8:00 PM, after Amber's hours."""
    member = make_guide(full_legal_name="Mel Threlkel")
    TourHoursFactory(guide=member, start_time=time(18), end_time=time(20))
    return _with_user(member)


@pytest.fixture
def dummy_tasks(settings: Any) -> Any:
    """Tasks land in the dummy backend, so a spec can read what was queued and when."""
    settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
    lapse_tour_request.get_backend().clear()
    return lapse_tour_request.get_backend()


def _lapses(backend: Any) -> list[Any]:
    return [result for result in backend.results if result.task.func is lapse_tour_request.func]


def _set(member: Member, mode: str) -> None:
    TourGuideSettings.objects.update_or_create(guide=member, defaults={"confirm_mode": mode})


def describe_a_visitor_moving_onto_a_confirm_first_guide():
    """Review of #1408: a visitor's website move onto a Confirm First guide's tour waits as a request."""

    def it_becomes_a_request_with_its_lapse_queued_and_the_request_emails(
        amber: Member, mel: Member, dummy_tasks: Any, django_capture_on_commit_callbacks: Any
    ):
        amber = _with_user(amber)
        _set(mel, FIRST)
        booked = book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW)
        assert booked.status == TourBooking.Status.BOOKED
        mail.outbox = []
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booked, guide=mel, starts_at=SIX, now=NOW)
        moved.refresh_from_db()
        assert (moved.guide, moved.starts_at, moved.status) == (mel, SIX, TourBooking.Status.PENDING)
        (lapse,) = _lapses(dummy_tasks)
        assert (lapse.task.run_after, lapse.args) == (moved.confirm_by, [moved.pk])
        # To the visitor it is a move like any other (#1510), naming no guide while Mel decides.
        (visitor,) = [m for m in mail.outbox if m.to == ["sam@example.com"]]
        assert visitor.subject.startswith("Your Past Lives tour moved to")
        assert "Mel" not in visitor.body
        (to_mel,) = [m for m in mail.outbox if m.to == [mel.user.email]]
        assert to_mel.subject.startswith("Tour request to confirm:")
        (to_amber,) = [m for m in mail.outbox if m.to == [amber.user.email]]
        assert to_amber.subject.startswith("Tour moved:")

    def it_becomes_a_request_when_the_same_confirm_first_guide_changes_the_time(
        mel: Member, dummy_tasks: Any, django_capture_on_commit_callbacks: Any
    ):
        booked = book_tour(guide=mel, starts_at=SIX, visitor=_visitor(), now=NOW)
        assert booked.status == TourBooking.Status.BOOKED  # booked before Mel picked Confirm First
        _set(mel, FIRST)
        mail.outbox = []
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booked, guide=mel, starts_at=SEVEN, now=NOW)
        moved.refresh_from_db()
        assert (moved.starts_at, moved.status) == (SEVEN, TourBooking.Status.PENDING)
        assert len(_lapses(dummy_tasks)) == 1
        (to_mel,) = [m for m in mail.outbox if m.to == [mel.user.email]]
        assert to_mel.subject.startswith("Tour request to confirm:")

    def it_stays_booked_onto_a_guide_who_confirms_automatically(
        amber: Member, mel: Member, dummy_tasks: Any, django_capture_on_commit_callbacks: Any
    ):
        _set(mel, AUTOMATIC)
        booked = book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW)
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booked, guide=mel, starts_at=SIX, now=NOW)
        moved.refresh_from_db()
        assert (moved.guide, moved.status) == (mel, TourBooking.Status.BOOKED)
        assert _lapses(dummy_tasks) == []

    def it_keeps_a_staff_move_booked(amber: Member, mel: Member, dummy_tasks: Any):
        amber = _with_user(amber)
        _set(mel, FIRST)
        booked = book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW)
        proposed = propose_tour_time(booked, guide=mel, starts_at=SIX, actor=amber.user, now=NOW)
        assert answer_tour_proposal(proposed, accept=True, proposal=proposed.proposal_key, now=NOW) == "accepted"
        booked.refresh_from_db()
        assert (booked.guide, booked.status) == (mel, TourBooking.Status.BOOKED)
        assert _lapses(dummy_tasks) == []

    def it_moves_a_request_like_a_booking_and_asks_the_guide_anew(
        mel: Member, dummy_tasks: Any, django_capture_on_commit_callbacks: Any
    ):
        """#1510: a Confirm First booking is booked to the visitor, so they may move it."""
        _set(mel, FIRST)
        request_ = book_tour(guide=mel, starts_at=SIX, visitor=_visitor(), now=NOW)
        later = NOW + timedelta(hours=1)
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(request_, guide=mel, starts_at=SEVEN, now=later)
        moved.refresh_from_db()
        assert (moved.starts_at, moved.status, moved.requested_at) == (SEVEN, TourBooking.Status.PENDING, later)
        assert [lapse.args for lapse in _lapses(dummy_tasks)] == [[moved.pk]]


def describe_switching_back_to_confirm_automatically():
    def it_leaves_waiting_requests_answerable_and_lapsing(mel: Member):
        _set(mel, FIRST)
        first = book_tour(guide=mel, starts_at=SIX, visitor=_visitor(), now=NOW)
        second = book_tour(guide=mel, starts_at=SEVEN, visitor=_visitor("lee@example.com"), now=NOW)
        assert {first.status, second.status} == {TourBooking.Status.PENDING}
        signed_in(mel).post(SAVE, {"confirm_mode": "automatic"}, **AUTOSAVE)
        assert _mode(mel) == AUTOMATIC
        assert TourBooking.objects.get(pk=first.pk).status == TourBooking.Status.PENDING
        assert confirm_tour_request(first, actor=mel.user, now=NOW).status == TourBooking.Status.BOOKED
        lapsed = lapse_request(second.pk, now=second.confirm_by)
        assert lapsed is not None and lapsed.status == TourBooking.Status.CANCELLED


def _ics(message: Any) -> str:
    (attachment,) = message.attachments
    content = attachment[1] if isinstance(attachment, tuple) else attachment.get_payload(decode=True)
    return content.decode() if isinstance(content, bytes) else str(content)


def _sequence(ics: str) -> int:
    (value,) = re.findall(r"^SEQUENCE:(\d+)", ics, flags=re.MULTILINE)
    return int(value)


def describe_the_visitors_calendar_after_a_move_onto_a_confirm_first_guide():
    """#1510: the visitor holds the moved tour as booked, so their calendar gets the moved invite."""

    def it_sends_the_moved_invite_at_a_higher_sequence_and_the_confirm_sends_nothing(
        amber: Member, mel: Member, django_capture_on_commit_callbacks: Any
    ):
        _set(mel, FIRST)
        booked = book_tour(guide=amber, starts_at=FOUR, visitor=_visitor(), now=NOW)
        mail.outbox = []
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booked, guide=mel, starts_at=SIX, now=NOW)
        moved.refresh_from_db()
        (to_visitor,) = [m for m in mail.outbox if m.to == ["sam@example.com"]]
        invite = _ics(to_visitor)
        assert "METHOD:REQUEST" in invite and "STATUS:CONFIRMED" in invite
        assert f"UID:{moved.ics_uid}" in invite
        assert _sequence(invite) == moved.sequence == booked.sequence + 1

        mail.outbox = []
        with django_capture_on_commit_callbacks(execute=True):
            confirm_tour_request(moved, actor=mel.user, now=NOW)
        assert [m for m in mail.outbox if m.to == ["sam@example.com"]] == []

    def it_sends_the_booked_invite_with_a_new_confirm_first_booking(
        mel: Member, django_capture_on_commit_callbacks: Any
    ):
        _set(mel, FIRST)
        with django_capture_on_commit_callbacks(execute=True):
            booking = book_tour(guide=mel, starts_at=SIX, visitor=_visitor(), now=NOW)
        (booked,) = [m for m in mail.outbox if m.to == ["sam@example.com"]]
        invite = _ics(booked)
        assert "METHOD:REQUEST" in invite and _sequence(invite) == booking.sequence == 0
