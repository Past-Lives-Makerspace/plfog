"""A membership that starts when an orientation is marked oriented (#1895): what starts it, and what never does."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.utils import timezone

from airtable_sync import membership_push
from core.models import SiteActivity
from membership import memberships, orientations
from membership.memberships import EditClashError, EditValues, MembershipError, Terms
from membership.models import (
    Member,
    MembershipPlan,
    OrientationBooking,
    OrientationError,
    OrientationRecord,
    OrientationSlot,
    OrientationStart,
)
from membership.orientation_copy import STANDARD_NONMEMBER_THANKYOU_BODY
from membership.services.account_deletion import delete_own_account
from tests.membership.factories import (
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

Kind = SiteActivity.Kind
EMAIL = "morgan@example.com"
_HOOK = "https://discord.com/api/webhooks/1895/upcoming"


def _user(username: str) -> User:
    user = User.objects.create_user(username=username, email=f"{username}@example.com", first_name=username.title())
    Member.objects.filter(user=user).update(full_legal_name=f"{username.title()} Staff")
    return User.objects.get(pk=user.pk)


@pytest.fixture()
def plan() -> MembershipPlan:
    MembershipPlan.objects.no_plan()
    return MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))


@pytest.fixture()
def admin(plan: MembershipPlan) -> User:
    return _user("ada")


@pytest.fixture()
def marker(plan: MembershipPlan) -> User:
    return _user("pat")


def _slot(guild: Any = None, *, days: int = 2, name: str = "Wood Shop Orientation", **kwargs: Any) -> OrientationSlot:
    guild = guild or GuildFactory(name="Wood Shop")
    starts = timezone.now() + timedelta(days=days)
    return OrientationSlotFactory(
        guild=guild,
        orientation_type=OrientationTypeFactory(guild=guild, name=name),
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
        **kwargs,
    )


def _add(admin: User, plan: MembershipPlan, slot: OrientationSlot | None = None, **kwargs: Any) -> Member:
    return memberships.add(
        name="Morgan Upcoming",
        email=EMAIL,
        terms=kwargs.pop("terms", Terms(plan, None)),
        starts_on=None,
        by=admin,
        slot=slot,
        **kwargs,
    )


def _tied(admin: User, plan: MembershipPlan, *, confirmed: bool = True, **slot: Any) -> OrientationBooking:
    """An upcoming member's booking, the one their membership waits on."""
    member = _add(admin, plan, _slot(**slot))
    booking = member.orientation_start.booking
    if confirmed:
        orientations.confirm_orientation(booking)
    return OrientationBooking.objects.get(pk=booking.pk)


def _pass_time(booking: OrientationBooking) -> None:
    """Move the booking's time into the past."""
    starts = timezone.now() - timedelta(hours=3)
    OrientationSlot.objects.filter(pk=booking.slot_id).update(starts_at=starts, ends_at=starts + timedelta(hours=1))
    booking.refresh_from_db()


def _fresh(member: Member) -> Member:
    return Member.objects.get(pk=member.pk)


def _is_waiting(member: Member) -> bool:
    """On the list with nothing booked: No Orientation Yet."""
    [found] = Member.objects.upcoming_members().filter(pk=member.pk)
    return found.waits_for_orientation and found.orientation_start.live_booking is None


def describe_adding_an_upcoming_member():
    def it_leaves_them_a_guest_with_the_terms_chosen(admin, plan):
        member = _fresh(_add(admin, plan, terms=Terms(plan, Decimal(90))))
        assert (member.status, member.is_locked_out) == (Member.Status.GUEST, True)
        assert (member.plan, member.own_monthly_price, member.membership_starts_on) == (plan, Decimal(90), None)
        assert _is_waiting(member)
        row = SiteActivity.objects.get(kind=Kind.MEMBERSHIP_ADDED)
        assert (row.actor, row.line.note) == (admin, "Starts after an orientation.")

    def it_books_and_emails_them_once_it_has_committed(admin, plan, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            member = _add(admin, plan, _slot())
            assert mail.outbox == []
        booking = member.orientation_start.booking
        assert booking.status == OrientationBooking.Status.REQUESTED
        assert booking.starts_membership
        assert [EMAIL] in [message.to for message in mail.outbox]
        assert SiteActivity.objects.get(kind=Kind.ORIENTATION_REQUESTED).actor == admin

    def it_makes_nobody_when_the_time_filled_meanwhile(admin, plan):
        slot = _slot(seats=1)
        OrientationBookingFactory(slot=slot)
        with pytest.raises(OrientationError):
            _add(admin, plan, slot)
        assert not User.objects.filter(email=EMAIL).exists()
        assert not OrientationStart.objects.exists()

    @pytest.mark.parametrize("status", [Member.Status.GUEST, Member.Status.FORMER, Member.Status.INVITED])
    def it_takes_someone_on_file_without_a_second_person(admin, plan, status):
        known = MemberFactory(status=status, _pre_signup_email=EMAIL)
        memberships.start(known, starts_on=None, terms=Terms(plan, None), by=admin)
        kept = Member.Status.GUEST if status == Member.Status.INVITED else status
        assert _fresh(known).status == kept
        assert known in Member.objects.upcoming_members()
        assert known not in Member.objects.memberships()
        assert Member.objects.filter(_pre_signup_email=EMAIL).count() == 1

    def it_ties_the_booking_they_already_hold_there_and_emails_nobody_again(
        admin, plan, django_capture_on_commit_callbacks
    ):
        slot = _slot(seats=1)
        held = orientations.request_orientation_by_email(slot, name="Morgan", email=EMAIL, actor=admin).booking
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            memberships.start(held.member, starts_on=None, by=admin, slot=slot)
        assert OrientationStart.objects.get().booking == held
        assert mail.outbox == []

    def it_does_not_start_them_when_they_sign_in(admin, plan):
        invited = MemberFactory(status=Member.Status.INVITED, _pre_signup_email=EMAIL)
        memberships.start(invited, starts_on=None, terms=Terms(plan, None), by=admin)
        User.objects.create_user(username="morgan", email=EMAIL)  # Their first sign in links them.
        assert (_fresh(invited).status, _is_waiting(invited)) == (Member.Status.GUEST, True)

    def it_names_itself(admin, plan):
        _add(admin, plan)
        assert str(OrientationStart.objects.get()) == "Morgan Upcoming, a member once oriented"


def describe_booking_an_upcoming_member():
    def it_ties_and_refuses_a_second_while_one_is_live(admin, plan):
        member = _add(admin, plan)
        booking = memberships.book_orientation(member, slot=_slot(), by=admin)
        assert OrientationStart.objects.get().booking == booking
        with pytest.raises(MembershipError, match="already has an orientation booked"):
            memberships.book_orientation(member, slot=_slot(name="Lathe"), by=admin)
        assert OrientationBooking.objects.count() == 1

    def it_refuses_someone_who_is_not_waiting(admin, plan):
        guest = MemberFactory(status=Member.Status.GUEST)
        with pytest.raises(MembershipError, match="not waiting for an orientation"):
            memberships.book_orientation(guest, slot=_slot(), by=admin)
        assert not OrientationBooking.objects.exists()

    def it_ties_only_the_first_one_staff_book_from_the_list(admin, plan):
        member = _add(admin, plan)
        first = orientations.request_orientation(_slot(), member, by_staff=True, for_membership=True)
        second = orientations.request_orientation(_slot(name="Lathe"), member, by_staff=True, for_membership=True)
        assert (first.starts_membership, second.starts_membership) == (True, False)
        assert OrientationStart.objects.get().booking == first

    def it_ties_a_new_one_after_the_first_ended(admin, plan):
        first = _tied(admin, plan)
        orientations.cancel_orientation(first, actor_label="the guild")
        again = orientations.request_orientation(_slot(days=4), first.member, by_staff=True, for_membership=True)
        assert OrientationStart.objects.get().booking == again

    def it_never_ties_someone_new_or_a_booking_of_their_own(admin, plan):
        member = _add(admin, plan)
        orientations.request_orientation_by_email(_slot(), name="Morgan", email=EMAIL, actor=admin)
        orientations.request_orientation(_slot(name="Lathe"), member)
        assert _is_waiting(member)

    def it_ties_nobody_who_is_not_upcoming(admin, plan):
        booking = orientations.request_orientation(_slot(), MemberFactory(), by_staff=True, for_membership=True)
        assert not booking.starts_membership


def describe_mark_oriented():
    def it_starts_the_membership_once(admin, marker, plan):
        booking = _tied(admin, plan)
        first = orientations.mark_oriented(booking, by=marker)
        again = orientations.mark_oriented(booking, by=marker)
        member = _fresh(booking.member)
        assert (first.is_new, first.started_membership, first.refusal) == (True, True, "")
        assert (again.is_new, again.started_membership) == (False, False)
        assert (member.status, member.join_date, member.plan) == (Member.Status.ACTIVE, timezone.localdate(), plan)
        assert not member.is_upcoming and member.membership_undo == {}
        booking.refresh_from_db()
        assert booking.is_completed and booking.started_membership_at is not None
        assert SiteActivity.objects.filter(kind=Kind.MEMBERSHIP_STARTED).count() == 1

    def it_names_who_marked_and_who_added(admin, marker, plan):
        orientations.mark_oriented(_tied(admin, plan), by=marker)
        row = SiteActivity.objects.get(kind=Kind.MEMBERSHIP_STARTED)
        assert (row.actor, row.is_automatic) == (marker, False)
        assert row.line.headline == "Morgan Upcoming's membership started"
        assert row.line.note == "Marked oriented by Pat Staff. Added by Ada Staff."

    def it_still_starts_when_the_admin_who_added_them_is_gone(admin, marker, plan):
        booking = _tied(admin, plan)
        OrientationStart.objects.update(added_by=None)
        assert orientations.mark_oriented(booking, by=marker).started_membership
        assert SiteActivity.objects.get(kind=Kind.MEMBERSHIP_STARTED).line.note == "Marked oriented by Pat Staff."

    def it_restarts_a_former_member_and_gives_them_a_login(admin, marker, plan):
        former = MemberFactory(status=Member.Status.FORMER, _pre_signup_email=EMAIL)
        memberships.start(former, starts_on=None, terms=Terms(plan, Decimal(0)), by=admin, slot=_slot())
        booking = OrientationBooking.objects.get()
        orientations.confirm_orientation(booking)
        orientations.mark_oriented(booking, by=marker)
        member = _fresh(former)
        assert (member.status, member.price_label) == (Member.Status.ACTIVE, "Comped")
        assert member.user is not None

    def it_changes_no_status_for_an_ordinary_orientation(admin, marker, plan):
        booking = OrientationBookingFactory(slot=_slot(), member=MemberFactory(status=Member.Status.GUEST))
        booking.confirm()
        assert orientations.mark_oriented(booking, by=marker) == orientations.Marking(is_new=True)
        assert _fresh(booking.member).status == Member.Status.GUEST

    def it_starts_nothing_from_another_orientation_they_take(admin, marker, plan):
        tied = _tied(admin, plan)
        other = OrientationBookingFactory(slot=_slot(name="Lathe"), member=tied.member)
        other.confirm()
        assert not orientations.mark_oriented(other, by=marker).started_membership
        assert _fresh(tied.member).status == Member.Status.GUEST
        assert OrientationStart.objects.get().live_booking == tied

    def it_refuses_a_request_nobody_confirmed(admin, marker, plan):
        booking = _tied(admin, plan, confirmed=False)
        with pytest.raises(OrientationError, match="Only a confirmed orientation"):
            orientations.mark_oriented(booking, by=marker)
        assert _fresh(booking.member).status == Member.Status.GUEST

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            ({"status": Member.Status.ACTIVE}, "already a member"),
            ({"status": Member.Status.SUSPENDED}, "is suspended"),
            ({"deleted_at": timezone.now()}, "deleted their account"),
        ],
    )
    def it_marks_them_oriented_and_says_why_nothing_started(admin, marker, plan, change, why):
        booking = _tied(admin, plan)
        Member.objects.filter(pk=booking.member_id).update(**change)  # Behind Member.save's back.
        marking = orientations.mark_oriented(booking, by=marker)
        assert (marking.is_new, marking.started_membership) == (True, False)
        assert why in marking.refusal
        booking.refresh_from_db()
        assert booking.is_completed
        assert not OrientationStart.objects.exists()

    def it_does_nothing_for_someone_taken_off_the_list_while_it_waited(admin, marker, plan):
        booking = _tied(admin, plan)
        real = memberships._locked

        def removed_first(member: Member) -> Member:
            OrientationStart.objects.all().delete()
            return real(member)

        with patch("membership.memberships._locked", side_effect=removed_first):
            assert not orientations.mark_oriented(booking, by=marker).started_membership
        assert _fresh(booking.member).status == Member.Status.GUEST

    def it_undoes_both_when_starting_fails(admin, marker, plan):
        booking = _tied(admin, plan)
        with patch("membership.memberships._save", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
            orientations.mark_oriented(booking, by=marker)
        booking.refresh_from_db()
        assert not booking.is_completed
        assert _fresh(booking.member).status == Member.Status.GUEST

    def it_sends_a_members_follow_up_and_the_guild_welcome(admin, marker, plan):
        guild = GuildFactory(name="Wood Shop", discord_webhook_url=_HOOK, discord_post_enabled=True)
        booking = _tied(admin, plan, guild=guild)
        mail.outbox.clear()
        with patch("core.events.discord.post_embed", return_value=True) as posted:
            orientations.mark_oriented(booking, by=marker)
        assert len([call for call in posted.call_args_list if call.args[0] == _HOOK]) == 1
        [email] = [message for message in mail.outbox if message.to == [EMAIL]]
        assert STANDARD_NONMEMBER_THANKYOU_BODY[:40] not in " ".join(email.body.split())
        assert "/guilds/" in email.body

    def it_keeps_the_membership_when_undone_and_starts_nothing_twice(admin, marker, plan):
        booking = _tied(admin, plan)
        orientations.mark_oriented(booking, by=marker)
        booking.refresh_from_db()
        booking.uncomplete()
        assert _fresh(booking.member).status == Member.Status.ACTIVE
        assert not orientations.mark_oriented(booking, by=marker).started_membership

    def it_reaches_airtable_only_then(admin, marker, plan, settings):
        settings.AIRTABLE_SYNC_ENABLED = True
        with patch("membership.memberships.enqueue_on_commit") as queued:
            booking = _tied(admin, plan)
            assert not membership_push.owed(_fresh(booking.member))
            assert membership_push.enqueue_unsent() == 0
            queued.assert_not_called()
            orientations.mark_oriented(booking, by=marker)
            queued.assert_called_once_with(membership_push.push_membership, booking.member_id)
        assert {"status", "join_date", "membership_plan"} <= set(membership_push.owed(_fresh(booking.member)))


def describe_the_nightly_job():
    def it_leaves_a_tied_booking_for_a_person(admin, marker, plan):
        booking = _tied(admin, plan)
        _pass_time(booking)
        ordinary = OrientationBookingFactory(slot=_slot(name="Lathe"))
        ordinary.confirm()
        _pass_time(ordinary)
        assert orientations.auto_complete() == 1
        booking.refresh_from_db()
        assert (booking.is_completed, booking.needs_mark_oriented) == (False, True)
        assert _fresh(booking.member).status == Member.Status.GUEST
        assert orientations.mark_oriented(booking, by=marker).started_membership

    def it_completes_it_once_no_membership_waits(admin, plan):
        booking = _tied(admin, plan)
        _pass_time(booking)
        memberships.remove_start(booking.member, by=admin)
        assert orientations.auto_complete() == 1
        assert _fresh(booking.member).status == Member.Status.GUEST

    def it_completes_a_deleted_accounts_booking(admin, plan):
        booking = _tied(admin, plan)
        _pass_time(booking)
        delete_own_account(_fresh(booking.member))
        assert not Member.objects.upcoming_members().exists()
        assert orientations.auto_complete() == 1


def _no_show(booking: OrientationBooking, by: User) -> None:
    _pass_time(booking)
    orientations.mark_no_show(booking, actor=by)


def _own_link(booking: OrientationBooking, by: User) -> None:
    assert orientations.apply_token_action(booking, "cancel", recipient=booking.member) == "cancelled"


ENDINGS: dict[str, Callable[[OrientationBooking, User], Any]] = {
    "no_show": _no_show,
    "their_own_link": _own_link,
    "staff_cancel": lambda b, by: orientations.cancel_orientation(b, actor_label="the guild", actor=by),
    "time_cancelled": lambda b, by: orientations.cancel_slot(b.slot, actor=by),
    "booking_deleted": lambda b, by: b.delete(),
    "time_deleted": lambda b, by: b.slot.delete(),
    "type_deleted": lambda b, by: b.orientation_type.delete(),
}


def describe_how_a_booking_ends():
    @pytest.mark.parametrize("ending", ENDINGS)
    def it_returns_them_to_no_orientation_yet(admin, marker, plan, ending):
        booking = _tied(admin, plan)
        member = booking.member
        ENDINGS[ending](booking, marker)
        assert _is_waiting(member)
        assert _fresh(member).status == Member.Status.GUEST

    def it_returns_them_when_the_request_is_declined(admin, plan):
        booking = _tied(admin, plan, confirmed=False)
        orientations.decline_orientation(booking)
        assert _is_waiting(booking.member)

    def it_returns_them_when_nobody_answers_in_time(admin, plan):
        booking = _tied(admin, plan, confirmed=False)
        orientations.release_unconfirmed_holds(now=timezone.now() + timedelta(days=5))
        assert _is_waiting(booking.member)

    def it_waits_on_it_again_when_the_no_show_is_undone(admin, marker, plan):
        booking = _tied(admin, plan)
        _no_show(booking, marker)
        orientations.undo_no_show(booking, actor=marker)
        assert OrientationBooking.objects.get().needs_mark_oriented

    def it_keeps_the_tie_when_it_moves(admin, marker, plan):
        booking = _tied(admin, plan)
        orientations.move_orientation(booking, timezone.now() + timedelta(days=9), actor=marker.member)
        moved = OrientationBooking.objects.get()
        assert moved.slot_id != booking.slot_id
        assert orientations.mark_oriented(moved, by=marker).started_membership

    def it_keeps_it_when_the_type_is_retired(admin, marker, plan):
        booking = _tied(admin, plan)
        type(booking.orientation_type).objects.update(is_active=False)
        assert orientations.mark_oriented(booking, by=marker).started_membership


def describe_an_orientation_with_no_booking():
    def it_starts_nothing(admin, plan):
        member = _add(admin, plan)
        OrientationRecord.record_many(
            [member], OrientationTypeFactory(), completed_on=timezone.localdate(), note="", recorded_by=admin
        )
        assert _is_waiting(member)


def describe_leaving_the_list_another_way():
    def it_drops_someone_made_active_and_keeps_their_new_terms(admin, marker, plan):
        booking = _tied(admin, plan)
        member = _fresh(booking.member)
        member.status = Member.Status.ACTIVE
        member.save(update_fields=["status"])
        member = _fresh(member)
        assert (member.is_upcoming, member.membership_undo, member.plan) == (False, {}, plan)
        assert member in Member.objects.memberships()
        assert not orientations.mark_oriented(booking, by=marker).started_membership

    def it_puts_a_suspended_persons_terms_back(admin, plan):
        former = MemberFactory(status=Member.Status.FORMER, membership_plan=plan, own_monthly_price=Decimal(70))
        memberships.start(former, starts_on=None, terms=Terms(plan, Decimal(0)), by=admin)
        former = _fresh(former)
        former.status = Member.Status.SUSPENDED
        former.save(update_fields=["status"])
        former = _fresh(former)
        assert (former.is_upcoming, former.own_monthly_price) == (False, Decimal(70))

    def it_goes_with_a_cancellation_of_someone_suspended_while_waiting(admin, plan):
        member = _add(admin, plan)
        Member.objects.filter(pk=member.pk).update(status=Member.Status.SUSPENDED)  # Behind Member.save's back.
        ended = memberships.cancel(member, last_day=timezone.localdate(), reason="", by=admin)
        assert (ended.status, ended.plan, ended.is_upcoming) == (Member.Status.FORMER, None, False)
        assert not OrientationStart.objects.exists()

    def it_is_removed_with_the_booking_left_an_ordinary_one(admin, marker, plan):
        booking = _tied(admin, plan)
        removed = memberships.remove_start(booking.member, by=admin)
        assert (removed.plan, removed.is_upcoming) == (None, False)
        assert SiteActivity.objects.get(kind=Kind.MEMBERSHIP_START_REMOVED).actor == admin
        assert not orientations.mark_oriented(booking, by=marker).started_membership
        with pytest.raises(MembershipError, match="not waiting to start"):
            memberships.remove_start(booking.member, by=admin)


def describe_edit():
    def _edit(member: Member, admin: User, plan: MembershipPlan, **values: Any) -> Member:
        chosen = {"terms": Terms(plan, None), "starts_on": None, "note": "", **values}
        return memberships.edit(member, by=admin, **chosen)

    def it_changes_a_date_to_an_orientation_and_back(admin, plan):
        later = timezone.localdate() + timedelta(days=10)
        member = memberships.add(name="Morgan", email=EMAIL, terms=Terms(plan, None), starts_on=later, by=admin)
        _edit(member, admin, plan, after_orientation=True, slot=_slot())
        waiting = _fresh(member)
        assert (waiting.membership_starts_on, waiting.orientation_start.booking.starts_membership) == (None, True)
        assert waiting.orientation_start.added_by == admin
        _edit(member, admin, plan, starts_on=later)
        dated = _fresh(member)
        assert (dated.membership_starts_on, dated.waits_for_orientation) == (later, False)
        assert not OrientationBooking.objects.get().starts_membership
        notes = [row.line.note for row in SiteActivity.objects.filter(kind=Kind.MEMBERSHIP_EDITED)]
        assert notes == ["Changed: when it starts."] * 2
        assert memberships.remove_start(dated, by=admin).plan is None

    def it_starts_them_now_when_changed_to_today(admin, plan):
        member = _add(admin, plan)
        _edit(member, admin, plan, starts_on=timezone.localdate())
        assert _fresh(member).status == Member.Status.ACTIVE

    def it_changes_terms_and_keeps_the_tie(admin, marker, plan):
        booking = _tied(admin, plan)
        _edit(booking.member, admin, plan, terms=Terms(plan, Decimal(0)), after_orientation=True)
        orientations.mark_oriented(booking, by=marker)
        assert _fresh(booking.member).price_label == "Comped"

    def it_books_with_nothing_else_changed(admin, plan):
        member = _add(admin, plan)
        _edit(member, admin, plan, after_orientation=True, slot=_slot())
        assert OrientationStart.objects.get().live_booking is not None
        assert not SiteActivity.objects.filter(kind=Kind.MEMBERSHIP_EDITED).exists()

    def it_refuses_neither_a_date_nor_an_orientation(admin, plan):
        with pytest.raises(MembershipError, match="Pick the day"):
            _edit(_add(admin, plan), admin, plan)

    def it_refuses_to_make_a_member_wait(admin, plan):
        with pytest.raises(MembershipError, match="already started"):
            _edit(MemberFactory(membership_plan=plan), admin, plan, after_orientation=True)

    def it_refuses_a_booking_once_another_admin_picked_a_date(admin, plan):
        member = _add(admin, plan)
        opened = EditValues.of(_fresh(member))
        later = timezone.localdate() + timedelta(days=10)
        _edit(member, admin, plan, starts_on=later)
        with pytest.raises(MembershipError, match="starts on a date now"):
            _edit(member, admin, plan, after_orientation=True, slot=_slot(), opened=opened)
        with pytest.raises(EditClashError):
            _edit(member, admin, plan, starts_on=later + timedelta(days=1), opened=opened)
        assert not OrientationBooking.objects.exists()


@pytest.mark.postgres_only
@pytest.mark.django_db(transaction=True)
def describe_two_at_once():
    def _race(*acts: Callable[[], Any]) -> list[Any]:
        """Run ``acts`` together, each in its own thread and connection; returns each one's result or refusal."""
        gate = threading.Barrier(len(acts))
        results: list[Any] = [None] * len(acts)
        broken: list[BaseException] = []

        def run(index: int, act: Callable[[], Any]) -> None:
            try:
                gate.wait(timeout=20)
                results[index] = act()
            except (OrientationError, MembershipError) as refusal:
                results[index] = refusal
            except BaseException as error:  # surfaced below; a thread's exception is otherwise lost
                broken.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(index, act)) for index, act in enumerate(acts)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40)
        assert broken == []
        return results

    @pytest.fixture()
    def people() -> tuple[User, User, MembershipPlan]:
        MembershipPlan.objects.no_plan()
        return _user("ada"), _user("pat"), MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))

    @pytest.mark.parametrize("_time", range(3))
    def it_starts_one_membership_when_two_people_mark_them(people, _time):
        admin, marker, plan = people
        booking = _tied(admin, plan)
        marks = _race(
            lambda: orientations.mark_oriented(booking, by=admin),
            lambda: orientations.mark_oriented(OrientationBooking.objects.get(pk=booking.pk), by=marker),
        )
        assert sorted(mark.started_membership for mark in marks) == [False, True]
        assert _fresh(booking.member).status == Member.Status.ACTIVE
        assert SiteActivity.objects.filter(kind=Kind.MEMBERSHIP_STARTED).count() == 1

    @pytest.mark.parametrize("_time", range(3))
    def it_starts_them_only_when_the_mark_beat_the_cancel(people, _time):
        admin, marker, plan = people
        booking = _tied(admin, plan)
        mark, _cancel = _race(
            lambda: orientations.mark_oriented(booking, by=marker),
            lambda: orientations.cancel_orientation(
                OrientationBooking.objects.select_related("member", "slot").get(pk=booking.pk), actor_label="the guild"
            ),
        )
        started = not isinstance(mark, OrientationError)
        booking.refresh_from_db()
        assert booking.is_completed is started
        assert _fresh(booking.member).status == (Member.Status.ACTIVE if started else Member.Status.GUEST)
        assert started or _is_waiting(booking.member)

    @pytest.mark.parametrize("_time", range(3))
    def it_ties_one_of_two_bookings(people, _time):
        admin, marker, plan = people
        member = _add(admin, plan)
        wood, lathe = _slot(), _slot(name="Lathe")
        booked = _race(
            lambda: memberships.book_orientation(member, slot=wood, by=admin),
            lambda: orientations.request_orientation(lathe, member, by_staff=True, actor=marker, for_membership=True),
        )
        tied = OrientationStart.objects.get().live_booking
        assert tied in booked
        assert OrientationBooking.objects.count() == sum(not isinstance(one, MembershipError) for one in booked)

    @pytest.mark.parametrize("_time", range(3))
    def it_starts_nobody_an_admin_removed_first(people, _time):
        admin, marker, plan = people
        booking = _tied(admin, plan)
        mark, removed = _race(
            lambda: orientations.mark_oriented(booking, by=marker),
            lambda: memberships.remove_start(booking.member, by=admin),
        )
        assert mark.started_membership is isinstance(removed, MembershipError)
        expected = Member.Status.ACTIVE if mark.started_membership else Member.Status.GUEST
        assert _fresh(booking.member).status == expected

    @pytest.mark.parametrize("_time", range(3))
    def it_starts_them_whether_or_not_it_moved_first(people, _time):
        admin, marker, plan = people
        booking = _tied(admin, plan)
        later = timezone.now() + timedelta(days=9)
        mark, _moved = _race(
            lambda: orientations.mark_oriented(booking, by=marker),
            lambda: orientations.move_orientation(
                OrientationBooking.objects.get(pk=booking.pk), later, actor=marker.member
            ),
        )
        assert mark.started_membership
        assert _fresh(booking.member).status == Member.Status.ACTIVE
