"""Orientations for someone who is not a member (#1893): the booking by email, what it sends and what it never does.

A guest cannot sign in to the portal, so every link an orientation email gives them is opened here
signed out and signed in as that guest. Names are factory strings.
"""

from __future__ import annotations

import re
import threading
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.late_fees import would_charge
from billing.models import LateCancellationFee
from core.models import SiteActivity, SiteConfiguration
from membership import orientations
from membership.models import (
    GuildOrientationSettings,
    Member,
    OrientationBooking,
    OrientationError,
    SuspendedPersonError,
)
from membership.orientation_copy import STANDARD_NONMEMBER_THANKYOU_BODY, STANDARD_THANKYOU_BODY
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

GUEST_EMAIL = "gus.guest@example.com"
_GUILD_HOOK = "https://discord.com/api/webhooks/901/nonmember-guild"
#: Links every email's shell carries: the site itself (its sign in page) and the email preferences page.
_SHELL_PATHS = {"", "/"}


@pytest.fixture(autouse=True)
def _plan() -> None:
    MembershipPlanFactory()


def _staffer(username: str = "nm_staff") -> User:
    return User.objects.create_user(username=username, email=f"{username}@example.com")


def _guild(**kwargs: Any) -> Any:
    lead = _staffer(f"nm_lead_{Member.objects.count()}").member
    guild = GuildFactory(name="Nonmember Woodshop", guild_lead=lead, **kwargs)
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True, late_cancel_fee_cents=2500)
    return guild


def _slot(guild: Any = None, *, hours: float = 3, **kwargs: Any) -> Any:
    starts = timezone.now() + timedelta(hours=hours)
    return OrientationSlotFactory(
        guild=guild or _guild(), starts_at=starts, ends_at=starts + timedelta(hours=1), **kwargs
    )


def _fees_on() -> None:
    config = SiteConfiguration.load()
    config.late_cancel_fees_enabled = True
    config.save()


def _booked(slot: Any = None, *, status: str = Member.Status.GUEST) -> OrientationBooking:
    """A visitor's booking made by email; ``status`` then moves them to another locked out status."""
    added = orientations.request_orientation_by_email(
        slot or _slot(), name="Gus Guestling", email=GUEST_EMAIL, actor=_staffer(f"nm_staff_{User.objects.count()}")
    )
    Member.objects.filter(pk=added.booking.member_id).update(status=status)
    return OrientationBooking.objects.get(pk=added.booking.pk)


def _start(booking: OrientationBooking) -> None:
    """Move the booking's time into the past."""
    starts = timezone.now() - timedelta(hours=2)
    type(booking.slot).objects.filter(pk=booking.slot_id).update(starts_at=starts, ends_at=starts + timedelta(hours=1))
    booking.refresh_from_db()


def _emails() -> list[Any]:
    return [message for message in mail.outbox if message.to == [GUEST_EMAIL]]


def _portal_paths(email: Any) -> set[str]:
    """Every members portal path the email links, from its text and its HTML."""
    html = next(content for content, kind in email.alternatives if kind == "text/html")
    base = settings.MEMBER_BASE_URL.rstrip("/")
    links = set(re.findall(r'href="([^"]+)"', html)) | set(re.findall(r"https?://\S+", email.body))
    return {link.removeprefix(base).replace("&amp;", "&") for link in links if link.startswith(base)} - _SHELL_PATHS


def _check_links(email: Any, booking: OrientationBooking) -> set[str]:
    """Open every link signed out, and every booking link signed in as the person; returns the booking links."""
    paths = _portal_paths(email)
    prefs = {path for path in paths if path.startswith("/settings/")}
    links = paths - prefs
    signed_in = Client()
    signed_in.force_login(booking.member.user)
    for path in prefs:
        assert Client().get(path).status_code == 200, path
    for path in links:
        assert path.startswith("/orientation"), path
        assert Client().get(path).status_code == 200, path
        assert signed_in.get(path).status_code == 200, path
    return links


def describe_request_orientation_by_email():
    def it_books_a_new_guest_for_free_and_emails_them():
        slot = _slot(orientation_type=OrientationTypeFactory(guild=(guild := _guild()), price_cents=4000), guild=guild)
        actor = _staffer()

        added = orientations.request_orientation_by_email(slot, name="Gus Guestling", email=GUEST_EMAIL, actor=actor)

        member = added.booking.member
        assert added.is_new_person is True
        assert (member.status, member.staff_label) == (Member.Status.GUEST, "Gus Guestling")
        assert added.booking.status == OrientationBooking.Status.REQUESTED
        assert (added.booking.amount_paid_cents, added.booking.authorized_cents) == (0, 0)
        [email] = _emails()
        assert email.subject == "Orientation request received — Nonmember Woodshop"
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.ORIENTATION_REQUESTED)
        assert row.actor == actor

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.INVITED, Member.Status.ACTIVE])
    def it_books_and_emails_a_person_on_file_with_no_account(status: str):
        known = MemberFactory(_pre_signup_email=GUEST_EMAIL, status=Member.Status.FORMER)
        Member.objects.filter(pk=known.pk).update(status=status)

        added = orientations.request_orientation_by_email(
            _slot(), name="Someone Else", email=GUEST_EMAIL.upper(), actor=_staffer()
        )

        known.refresh_from_db()
        assert (added.booking.member, added.is_new_person) == (known, False)
        assert (known.status, known.user) == (status, None)
        assert len(_emails()) == 1
        orientations.confirm_orientation(added.booking)
        assert _emails()[-1].subject == "Orientation confirmed — Nonmember Woodshop"

    def it_refuses_someone_suspended_and_books_nothing():
        MemberFactory(full_legal_name="Sy Suspendo", _pre_signup_email=GUEST_EMAIL, status=Member.Status.SUSPENDED)
        with pytest.raises(SuspendedPersonError, match="Sy Suspendo is suspended, so they can't be booked."):
            orientations.request_orientation_by_email(_slot(), name="Sy", email=GUEST_EMAIL, actor=_staffer())
        assert not OrientationBooking.objects.exists()
        assert mail.outbox == []

    def it_leaves_no_account_behind_when_the_time_cannot_be_booked():
        slot = _slot()
        slot.mark_cancelled()
        with pytest.raises(OrientationError):
            orientations.request_orientation_by_email(slot, name="Gus", email=GUEST_EMAIL, actor=_staffer())
        assert not User.objects.filter(email=GUEST_EMAIL).exists()
        assert not Member.objects.filter(status=Member.Status.GUEST).exists()

    def it_says_so_when_no_account_can_be_made():
        User.objects.create_user(username=GUEST_EMAIL, email="elsewhere@example.com")
        with pytest.raises(OrientationError, match="We couldn't make an account for that email"):
            orientations.request_orientation_by_email(_slot(), name="Gus", email=GUEST_EMAIL, actor=_staffer())


def describe_two_staff_adding_one_new_email_at_once():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_makes_one_account_and_one_booking():
        MembershipPlanFactory()
        slot = _slot()
        actors = [_staffer("nm_race_a"), _staffer("nm_race_b")]
        barrier = threading.Barrier(2)
        results: list[str] = []
        errors: list[BaseException] = []
        real = User.objects.create_user

        def create_together(*args: Any, **kwargs: Any) -> User:
            # Both have looked the email up and found nobody before either makes the account.
            barrier.wait(timeout=20)
            return real(*args, **kwargs)

        def add(actor: User) -> None:
            try:
                orientations.request_orientation_by_email(slot, name="Gus", email=GUEST_EMAIL, actor=actor)
                results.append("booked")
            except OrientationError as refusal:
                results.append(str(refusal))
            except BaseException as error:  # surfaced below; a thread's exception is otherwise lost
                errors.append(error)
            finally:
                connection.close()

        with patch("django.contrib.auth.models.UserManager.create_user", side_effect=create_together):
            threads = [threading.Thread(target=add, args=(actor,)) for actor in actors]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=40)

        assert errors == []
        assert sorted(results) == ["You already have a pending booking for this orientation.", "booked"]
        assert Member.objects.filter(user__email=GUEST_EMAIL).count() == 1
        assert OrientationBooking.objects.count() == 1


LOCKED_OUT = [Member.Status.GUEST, Member.Status.FORMER]


def describe_the_emails_someone_who_cannot_sign_in_gets():
    """Every link works signed out and signed in as them, and they can always cancel a live booking."""

    @pytest.fixture(params=LOCKED_OUT)
    def booking(request: pytest.FixtureRequest) -> OrientationBooking:
        _fees_on()
        booked = _booked(status=request.param)
        if request.param == Member.Status.GUEST:
            return booked  # its own request email stays in the outbox
        mail.outbox.clear()
        orientations._fan_out_request(booked)
        return booked

    def _last(booking: OrientationBooking) -> tuple[Any, set[str]]:
        email = _emails()[-1]
        assert "/guilds/" not in email.body
        return email, _check_links(email, booking)

    def _cancels(links: set[str]) -> bool:
        actions = [orientations.read_action_token(path.rstrip("/").rsplit("/", 1)[-1])[1] for path in links]
        return "cancel" in actions

    def _no_change_words(email: Any) -> None:
        assert "To cancel, use the link in this email." in " ".join(email.body.split())
        assert "Change time" not in email.body

    def it_keeps_request_to_the_cancel_link(booking: OrientationBooking):
        if booking.member.status == Member.Status.GUEST:
            email, links = _last(booking)
            assert len(links) == 1 and _cancels(links)
            _no_change_words(email)

    def it_keeps_confirmed_to_the_cancel_link_and_names_no_fee(booking: OrientationBooking):
        orientations.confirm_orientation(booking)
        email, links = _last(booking)
        assert email.subject.startswith("Orientation confirmed")
        assert len(links) == 1 and _cancels(links)
        _no_change_words(email)
        assert "$25.00" not in email.body

    def it_keeps_moved_to_the_cancel_link(booking: OrientationBooking):
        orientations.move_orientation(booking, timezone.now() + timedelta(days=4), actor=None, message="Bring boots.")
        email, links = _last(booking)
        assert email.subject.endswith("has a new time")
        assert len(links) == 1 and _cancels(links)
        assert "Bring boots." in email.body and "Reply in the app" not in email.body
        _no_change_words(email)

    def it_gives_a_proposed_time_accept_keep_and_cancel(booking: OrientationBooking):
        orientations.propose_orientation_time(booking, timezone.now() + timedelta(days=4), actor=None, message="Ok?")
        email, links = _last(booking)
        assert email.subject.startswith("A new time for your")
        assert len(links) == 3 and _cancels(links)
        assert "You can also answer from" not in email.body

    def it_sends_no_link_when_declined(booking: OrientationBooking):
        orientations.decline_orientation(booking, note="Full that day.", actor=_staffer("nm_decliner"))
        email, links = _last(booking)
        assert email.subject.startswith("About your orientation request")
        assert links == set()
        assert "Ask whoever set this up for another time." in email.body and "Full that day." in email.body

    def it_sends_no_link_when_cancelled(booking: OrientationBooking):
        orientations.cancel_orientation(booking, actor_label="the guild")
        email, links = _last(booking)
        assert email.subject.startswith("Orientation cancelled")
        assert links == set()
        assert "Ask whoever set this up for another time." in email.body

    def it_sends_no_link_or_fee_for_a_no_show(booking: OrientationBooking):
        orientations.confirm_orientation(booking)
        _start(booking)
        assert orientations.mark_no_show(booking, actor=_staffer("nm_marker")) is None
        email, links = _last(booking)
        assert email.subject.startswith("You missed your orientation")
        assert links == set()
        assert "late cancellation fee" not in email.body
        assert "tell whoever set up your orientation" in email.body
        assert not LateCancellationFee.objects.exists()

    def it_keeps_a_change_not_made_to_the_cancel_link(booking: OrientationBooking):
        orientations._emit_change_not_made(booking, timezone.now() + timedelta(days=2), reason="full")
        email, links = _last(booking)
        assert len(links) == 1 and _cancels(links)
        assert "Pick another one" not in email.body

    def it_sends_the_follow_up_with_no_link_and_no_welcome_to_the_guild(booking: OrientationBooking):
        orientations.confirm_orientation(booking)
        _start(booking)
        orientations.complete_orientation(booking)
        email, links = _last(booking)
        assert links == set()
        assert STANDARD_NONMEMBER_THANKYOU_BODY.split(".")[0] in email.body
        assert "Welcome to the guild" not in email.body

    def it_sends_the_guilds_own_follow_up_words_as_written(booking: OrientationBooking):
        GuildOrientationSettings.objects.filter(guild=booking.guild).update(thankyou_email_body="Mind the sawdust.")
        orientations.confirm_orientation(booking)
        _start(booking)
        orientations.complete_orientation(booking)
        assert "Mind the sawdust." in _last(booking)[0].body

    def it_emails_a_message_with_its_words_and_the_cancel_link(booking: OrientationBooking):
        booking.post_message(author=_staffer("nm_writer"), body="Wear closed toe shoes.")
        email, links = _last(booking)
        assert email.subject == "A message about your Nonmember Woodshop orientation"
        assert len(links) == 1 and _cancels(links)
        assert "Wear closed toe shoes." in email.body and "Reply in the app" not in email.body

    def it_leaves_the_cancel_link_off_a_message_about_a_past_time(booking: OrientationBooking):
        _start(booking)
        booking.post_message(author=_staffer("nm_late_writer"), body="You left your gloves.")
        assert _last(booking)[1] == set()

    def it_puts_no_link_in_the_calendar_file(booking: OrientationBooking):
        assert b"http" not in orientations.build_ics(booking, method="REQUEST", status="CONFIRMED")


def describe_the_emails_a_member_gets():
    def it_keeps_every_link_for_someone_who_can_sign_in():
        booking = _booked(status=Member.Status.ACTIVE)
        mail.outbox.clear()
        orientations.confirm_orientation(booking)
        paths = _portal_paths(_emails()[-1])
        assert booking.orientation_type.owner_page_path() in paths
        assert booking.member_change_path.partition("#")[0] in {path.partition("#")[0] for path in paths}
        booking.post_message(author=_staffer("nm_member_writer"), body="Hello there.")
        assert booking.member_messages_url in _portal_paths(_emails()[-1])
        _start(booking)
        orientations.complete_orientation(booking)
        assert STANDARD_THANKYOU_BODY.split(".")[0] in _emails()[-1].body


def describe_the_no_login_page():
    def it_lets_a_guest_cancel_late_for_free_signed_out_or_in():
        _fees_on()
        for signed_in in (False, True):
            booking = _booked(_slot())
            orientations.confirm_orientation(booking)
            client = Client()
            if signed_in:
                client.force_login(booking.member.user)
            url = reverse("hub_orientation_action", args=[orientations.make_action_token(booking, "cancel")])
            assert "data-late-cancel-warning" not in client.get(url).content.decode()
            page = client.post(url).content.decode()
            assert "Orientation Cancelled" in page and "Pay the late fee" not in page
            booking.refresh_from_db()
            assert booking.status == OrientationBooking.Status.CANCELLED
        assert not LateCancellationFee.objects.exists()

    @pytest.mark.parametrize(("status", "told"), [(Member.Status.GUEST, False), (Member.Status.ACTIVE, True)])
    def it_asks_only_someone_who_can_to_sign_in(status: str, told: bool):
        booking = _booked(status=status)
        orientations.propose_orientation_time(booking, timezone.now() + timedelta(days=4), actor=None)
        token = orientations.make_action_token(booking, "accept_time", proposal="an-older-proposal")
        page = Client().get(reverse("hub_orientation_action", args=[token])).content.decode()
        assert "This New Time Is No Longer Open" in page
        assert ("Sign in to the member hub" in page) is told


def describe_the_late_fee():
    def it_still_applies_to_a_member():
        _fees_on()
        booking = _booked(status=Member.Status.ACTIVE)
        assert would_charge(booking) is True
        Member.objects.filter(pk=booking.member_id).update(status=Member.Status.GUEST)
        assert would_charge(OrientationBooking.objects.get(pk=booking.pk)) is False


def describe_the_new_member_welcome():
    @pytest.mark.parametrize(
        ("status", "posts"), [(Member.Status.GUEST, 0), (Member.Status.FORMER, 0), (Member.Status.ACTIVE, 1)]
    )
    def it_goes_out_for_a_member_alone(status: str, posts: int):
        booking = _booked(_slot(_guild(discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)), status=status)
        with patch("core.events.discord.post_embed", return_value=True) as posted:
            orientations.complete_orientation(booking)
        assert len([call for call in posted.call_args_list if call.args[0] == _GUILD_HOOK]) == posts
        booking.refresh_from_db()
        assert booking.is_completed is True
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_COMPLETED).count() == 1
