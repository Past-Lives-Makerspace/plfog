"""The three cards under the tiles of Home's Guild Officers tab (#1514, part 2): Upcoming, Needs Attention, New Guild Members.

The switcher, the period, the tiles and Shortcuts are ``officer_dashboard_spec.py``.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassApproval, ClassOffering, Registration
from core.models import EventDelivery
from hub.growth import LAUNCH
from hub.officer_cards import may_review_classes
from membership.models import CalendarEvent, Guild, Member, OrientationBooking
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")
LONG_AGO = timezone.make_aware(datetime.combine(LAUNCH - timedelta(days=30), time(12)))


def _noon(days: int) -> datetime:
    """Noon in Portland ``days`` days from today (negative for days ago)."""
    return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=days), time(12)))


def _stamp(obj: Any, field: str, when: Any) -> None:
    type(obj).objects.filter(pk=obj.pk).update(**{field: when})


def _user(username: str, **member_fields: Any) -> User:
    """A signed in once User with its auto created Member."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    member = user.member
    for name, value in member_fields.items():
        setattr(member, name, value)
    if member_fields:
        member.save(update_fields=list(member_fields))
    member.sync_user_permissions()
    return user


def _signed_in(client: Client, user: User) -> Member:
    client.login(username=user.username, password="pass")
    return user.member


def _join(guild: Guild, member: Member, when: datetime) -> None:
    _stamp(GuildMembershipFactory(guild=guild, member=member), "joined_at", when)


def _slot(guild: Guild | None, days: int, **fields: Any) -> Any:
    """A one hour slot at noon ``days`` days from today."""
    return OrientationSlotFactory(
        guild=guild, starts_at=_noon(days), ends_at=_noon(days) + timedelta(hours=1), **fields
    )


def _class_row(guild: Guild | None, title: str, days: int, *, uid: str) -> CalendarEvent:
    """A class session's row on the calendar as ``sync_local_class_events`` writes it."""
    return CalendarEvent.objects.create(
        source=CalendarEvent.Source.CLASSES,
        guild=guild,
        uid=uid,
        title=title,
        url=f"/classes/{uid}/",
        location="Woodshop",
        start_dt=_noon(days),
        end_dt=_noon(days) + timedelta(hours=2),
        fetched_at=timezone.now(),
    )


def _told(booking: OrientationBooking, *users: User) -> None:
    """The request was sent to these people, on the delivery ledger."""
    for user in users:
        EventDelivery.objects.create(
            event_key="orientation_requested",
            target_ref=f"user:{user.pk}",
            channel="email",
            period=f"booking:{booking.pk}:request",
        )


def _pending_class(guild: Guild, title: str, **fields: Any) -> tuple[ClassOffering, ClassApproval]:
    """A class submitted for the guild lead's review, with its open gate."""
    category = CategoryFactory(name=f"{guild.name} Classes", slug=f"{guild.slug}-classes", guild=guild)
    offering = ClassOfferingFactory(category=category, title=title, status=ClassOffering.Status.PENDING, **fields)
    return offering, ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.GUILD_LEAD)


@pytest.fixture
def wood() -> Guild:
    return GuildFactory(name="Woodworking Guild")


@pytest.fixture
def glass() -> Guild:
    return GuildFactory(name="Glass Guild")


@pytest.fixture
def jordan(client: Client, wood: Guild, glass: Guild) -> Member:
    """Leads Woodworking and has joined Glass."""
    member = _signed_in(client, _user("jordan", preferred_name="Jordan"))
    wood.guild_lead = member
    wood.save(update_fields=["guild_lead"])
    _join(glass, member, LONG_AGO)
    return member


def _home(client: Client, query: str = "?tab=officers") -> str:
    response = client.get(f"{HOME}{query}")
    assert response.status_code == 200
    return response.content.decode()


def _card(html: str, key: str) -> str:
    return html.split(f'data-officer-card="{key}"', 1)[1].split("</section>", 1)[0]


def _rows(card: str) -> list[str]:
    if "data-officer-upcoming>" not in card:
        return []
    return card.split("data-officer-upcoming>", 1)[1].split("</ul>", 1)[0].split('<li class="pl-upcoming__item"')[1:]


def _titles(card: str) -> list[str]:
    return [row.split('class="pl-upcoming__title">', 1)[1].split("<", 1)[0] for row in _rows(card)]


def _row(card: str, title: str) -> str:
    return next(row for row in _rows(card) if f'class="pl-upcoming__title">{title}<' in row)


def _seats(row: str) -> str:
    return row.split("data-upcoming-seats>", 1)[1].split("<", 1)[0] if "data-upcoming-seats" in row else ""


def describe_upcoming():
    def it_lists_the_guilds_published_events_at_their_next_date(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        CommunityEventFactory(guild=wood, title="Shop Night", starts_at=_noon(5), location="Woodshop")
        CommunityEventFactory(guild=wood, title="Open Shop Hours", studio_hours=True, starts_at=_noon(3))
        CommunityEventFactory(guild=wood, title="Tool Swap", guild_hosted=True, starts_at=_noon(8))
        CommunityEventFactory(guild=wood, title="Proposed Potluck", pending=True, starts_at=_noon(2))
        CommunityEventFactory(guild=glass, title="Glass Night", starts_at=_noon(1))
        CommunityEventFactory(guild=wood, title="Next Season", starts_at=_noon(91))
        card = _card(_home(client), "upcoming")
        assert _titles(card) == ["Open Shop Hours", "Shop Night", "Tool Swap"]
        night = _row(card, "Shop Night")
        assert 'pl-upcoming__kind pl-upcoming__kind--meeting">Meeting<' in night
        assert '<span class="hub-text-muted">Woodshop</span>' in night and _seats(night) == ""
        assert 'pl-upcoming__kind--studio-hours">Studio hours<' in _row(card, "Open Shop Hours")
        # A guild hosted event wears the Meeting pill, as it does on My Home (hub.home._event_kind).
        assert 'pl-upcoming__kind--meeting">Meeting<' in _row(card, "Tool Swap")
        assert "Glass Night" not in card and "Proposed Potluck" not in card

    def it_lists_the_guilds_class_sessions_with_how_many_signed_up(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        offering = ClassOfferingFactory(
            category=CategoryFactory(name="Woodworking", slug="woodworking", guild=wood),
            title="Cutting Board Class",
            capacity=8,
            status=ClassOffering.Status.PUBLISHED,
        )
        session = ClassSessionFactory(class_offering=offering, starts_at=_noon(4))
        for status in (Registration.Status.CONFIRMED, Registration.Status.CONFIRMED, Registration.Status.PENDING):
            RegistrationFactory(class_offering=offering, status=status)
        RegistrationFactory(class_offering=offering, status=Registration.Status.WAITLISTED)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CANCELLED)
        _class_row(wood, "Cutting Board Class", 4, uid=f"local-class-{session.pk}")
        _class_row(wood, "Intro to Welding", 6, uid="local-class-Intro to Welding")
        _class_row(glass, "Fusing Basics", 2, uid="local-class-999999")
        _class_row(None, "Space Wide Class", 3, uid="local-class-999998")
        _class_row(wood, "Far Off Class", 91, uid="local-class-999997")
        card = _card(_home(client), "upcoming")
        assert _titles(card) == ["Cutting Board Class", "Intro to Welding"]
        board = _row(card, "Cutting Board Class")
        assert 'pl-upcoming__kind--class">Class<' in board and _seats(board) == "3 of 8 signed up"
        assert f'href="/classes/local-class-{session.pk}/"' in board
        assert _seats(_row(card, "Intro to Welding")) == ""

    def it_lists_the_guilds_bookable_orientation_slots_with_seats_taken(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        kind = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        slot = _slot(wood, 2, orientation_type=kind, location="Woodshop")
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED)
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CANCELLED)
        _slot(wood, 3, orientation_type=kind, is_cancelled=True)
        _slot(wood, 91, orientation_type=kind)
        _slot(glass, 1)
        card = _card(_home(client), "upcoming")
        assert _titles(card) == ["Woodshop Basics orientation"]
        row = _row(card, "Woodshop Basics orientation")
        assert 'pl-upcoming__kind--orientation">Orientation<' in row
        assert '<span class="hub-text-muted">Woodshop</span>' in row and _seats(row) == "2 of 4 seats taken"
        assert f'href="{reverse("hub_guild_detail", args=[wood.slug])}?tab=orientations"' in row

    def it_adds_the_regular_meeting_from_the_cadence_but_never_an_event_twice(
        client: Client, jordan: Member, wood: Guild
    ):
        wood.meeting_next_override = timezone.localdate() + timedelta(days=12)
        wood.meeting_time = time(19)
        wood.meeting_location = "Classroom"
        wood.save(update_fields=["meeting_next_override", "meeting_time", "meeting_location"])
        card = _card(_home(client), "upcoming")
        assert _titles(card) == ["Woodworking Guild Meeting"]
        row = _row(card, "Woodworking Guild Meeting")
        assert 'pl-upcoming__kind--meeting">Meeting<' in row and "7:00 PM" in row
        assert '<span class="hub-text-muted">Classroom</span>' in row
        assert f'href="{reverse("hub_guild_detail", args=[wood.slug])}?tab=meetings"' in row
        # A guild meeting that is one of the guild's events is the events' row, not a second Meeting row.
        CommunityEventFactory(guild=wood, title="Woodworking Guild Meeting", starts_at=_noon(5))
        assert _titles(_card(_home(client), "upcoming")) == ["Woodworking Guild Meeting"]

    def it_shows_the_soonest_six_in_date_order(client: Client, jordan: Member, wood: Guild):
        kind = OrientationTypeFactory(guild=wood, name="Basics")
        for days in (6, 2, 4, 7, 1, 5, 3):
            _slot(wood, days, orientation_type=kind)
        card = _card(_home(client), "upcoming")
        dates = [row.split('class="pl-upcoming__date">', 1)[1].split("<", 1)[0] for row in _rows(card)]
        assert dates == [f"{_noon(days):%a, %b} {_noon(days).day}" for days in range(1, 7)]

    def it_reads_the_empty_line_and_the_footer(client: Client, jordan: Member, wood: Guild):
        card = _card(_home(client), "upcoming")
        assert "data-officer-upcoming-empty>Nothing on the guild's calendar in the next 90 days.<" in card
        assert "pl-upcoming__item" not in card
        page = reverse("hub_guild_detail", args=[wood.slug])
        assert f'<a href="{page}" data-officer-link="calendar">Guild Calendar →</a>' in card
        assert f'<a href="{reverse("classes:public_list")}" data-officer-link="classes">All Classes →</a>' in card


def describe_needs_attention():
    def it_lists_the_guilds_waiting_requests_on_its_types_and_its_equipments_soonest_first_with_who_was_told(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        sam = _user("sam", preferred_name="Sam", full_legal_name="Sam Ortiz")
        jay = _user("jay", preferred_name="Jay", full_legal_name="Jay Lin")
        lathe = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=wood, name="Lathe"), name="Lathe")
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        on_lathe = OrientationBookingFactory(
            slot=_slot(None, 2, orientation_type=lathe),
            member=MemberFactory(preferred_name="Dakota", full_legal_name="Dakota Mills"),
            status=OrientationBooking.Status.REQUESTED,
        )
        on_basics = OrientationBookingFactory(
            slot=_slot(wood, 1, orientation_type=basics),
            member=MemberFactory(preferred_name="Avery", full_legal_name="Avery Reed"),
            status=OrientationBooking.Status.REQUESTED,
        )
        _stamp(on_basics, "requested_at", _noon(-2))
        _told(on_basics, sam, jay)
        OrientationBookingFactory(
            slot=_slot(wood, 3, orientation_type=basics), status=OrientationBooking.Status.CONFIRMED
        )
        OrientationBookingFactory(
            slot=_slot(wood, -1, orientation_type=basics), status=OrientationBooking.Status.REQUESTED
        )
        OrientationBookingFactory(slot=_slot(glass, 1), status=OrientationBooking.Status.REQUESTED)
        card = _card(_home(client), "attention")
        rows = card.split('<li class="pl-teaching__row"')[1:]
        assert [row.split('data-officer-request="', 1)[1].split('"', 1)[0] for row in rows] == [
            str(on_basics.pk),
            str(on_lathe.pk),
        ]
        avery, dakota = rows
        assert "Avery Reed · Woodshop Basics" in avery
        tip = avery.split("data-officer-request-tip>", 1)[1].split("<", 1)[0]
        assert tip.startswith("Jay Lin and Sam Ortiz were notified and should respond. This is here so you can see it;")
        when = _noon(1)
        assert f"Orientation request · {when:%a, %b} {when.day} · 12:00 PM · requested 2 days ago" in avery
        assert f'href="{reverse("hub_orientation_respond", args=[on_basics.pk])}"' in avery
        assert 'data-officer-request-view="' in avery and ">View</a>" in avery
        assert "Dakota Mills · Lathe" in dakota
        assert "Nobody could be notified yet." in dakota and "requested today" in dakota
        assert "Glass Guild" not in card

    def it_lists_classes_awaiting_the_guild_leads_review_with_review_only_for_a_reviewer_or_an_admin(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        dovetails, gate = _pending_class(wood, "Hand Cut Dovetails")
        _stamp(gate, "created_at", _noon(-2))
        decided, done = _pending_class(wood, "Already Approved Class", slug="already-approved")
        done.decision = ClassApproval.Decision.APPROVED
        done.save(update_fields=["decision"])
        drafted, _ = _pending_class(wood, "Back to Draft Class", slug="back-to-draft")
        drafted.status = ClassOffering.Status.DRAFT
        drafted.save(update_fields=["status"])
        fusing, glass_gate = _pending_class(glass, "Fusing Basics")
        html = _home(client)
        card = _card(html, "attention")
        assert f'data-officer-review="{dovetails.pk}"' in card
        assert "Hand Cut Dovetails" in card and "Already Approved Class" not in card
        assert "Back to Draft Class" not in card and "Fusing Basics" not in card
        submitted = _noon(-2)
        assert f"Class awaiting guild lead review · submitted {submitted:%b} {submitted.day}" in card
        assert (
            f'<a href="{gate.review_path}" class="pl-btn pl-btn--secondary pl-btn--sm" data-officer-review-open="{dovetails.pk}">Review</a>'
            in card
        )
        # Jordan only belongs to Glass: the line shows, the button does not.
        glass_card = _card(_home(client, "?tab=officers&guild=glass-guild"), "attention")
        assert f'data-officer-review="{fusing.pk}"' in glass_card and "data-officer-review-open" not in glass_card
        client.logout()
        _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN))
        admin_card = _card(_home(client, "?tab=officers&guild=glass-guild"), "attention")
        assert f'data-officer-review-open="{fusing.pk}">Review</a>' in admin_card
        assert glass_gate.review_path in admin_card

    def it_gives_review_to_a_staff_class_reviewer(client: Client, jordan: Member, wood: Guild, glass: Guild):
        reviewer, plain = _user("reviewer").member, _user("plain").member
        GuildStaffMembershipFactory(member=reviewer, guild=glass, can_review_classes=True)
        GuildStaffMembershipFactory(member=plain, guild=glass)
        for member, expected in ((reviewer, True), (plain, False), (jordan, False)):
            client.logout()
            _signed_in(client, member.user)
            response = client.get(f"{HOME}?tab=officers&guild=glass-guild")
            assert may_review_classes(response.wsgi_request, glass) is expected

    def it_reads_the_empty_line(client: Client, jordan: Member):
        card = _card(_home(client), "attention")
        assert "data-officer-attention-empty>Nothing waits on the guild's officers.<" in card
        assert "pl-teaching__row" not in card


def describe_new_guild_members():
    def it_lists_the_periods_joins_newest_first_with_whether_they_signed_in(
        client: Client, jordan: Member, wood: Guild, glass: Guild
    ):
        _join(wood, _user("rowan", preferred_name="Rowan", full_legal_name="Rowan Park").member, _noon(-3))
        _join(wood, MemberFactory(full_legal_name="Dakota Mills"), _noon(-1))
        _join(wood, _user("old-timer").member, _noon(-9))
        _join(glass, _user("glassy").member, _noon(-1))
        card = _card(_home(client), "new-members")
        assert "2 joined in these days, newest first." in card
        rows = card.split("<tr data-new-guild-member-signed-in=")[1:]
        assert [row.split('"', 2)[1] for row in rows] == ["no", "yes"]
        dakota, rowan = rows
        assert f"<td>Dakota Mills</td><td>{_noon(-1):%b} {_noon(-1).day}</td><td>Not yet</td>" in dakota
        assert f"<td>Rowan Park</td><td>{_noon(-3):%b} {_noon(-3).day}</td><td>Yes</td>" in rowan
        page = reverse("hub_guild_detail", args=[wood.slug])
        assert f'<a href="{page}" data-officer-link="members">All 3 Members on the Guild Page →</a>' in card

    def it_shows_the_newest_eight_and_counts_them_all(client: Client, jordan: Member, wood: Guild):
        for hours in range(9):
            _join(wood, MemberFactory(), _noon(-1) + timedelta(hours=hours))
        card = _card(_home(client), "new-members")
        assert "9 joined in these days, newest first." in card
        assert card.count("<tr data-new-guild-member-signed-in=") == 8
        assert "All 9 Members on the Guild Page →" in card

    def it_reads_the_empty_line_for_a_guild_only_joined(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&guild=glass-guild")
        for key in ("upcoming", "attention", "new-members"):
            assert f'data-officer-card="{key}"' in html
        card = _card(html, "new-members")
        assert "data-officer-new-members-empty>No one joined in these days.<" in card
        assert "<table" not in card and "All 1 Member on the Guild Page →" in card


def describe_queries():
    def _seed(wood: Guild, count: int) -> None:
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        offering = ClassOfferingFactory(
            category=CategoryFactory(name="Woodworking", slug="woodworking", guild=wood),
            status=ClassOffering.Status.PUBLISHED,
        )
        for n in range(count):
            _join(wood, MemberFactory(), _noon(-1))
            slot = _slot(wood, 1 + n, orientation_type=basics)
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED)
            request = OrientationBookingFactory(
                slot=_slot(wood, 2, orientation_type=basics), status=OrientationBooking.Status.REQUESTED
            )
            _told(request, _user(f"told-{count}-{n}"))
            session = ClassSessionFactory(class_offering=offering, starts_at=_noon(3 + n))
            RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
            _class_row(wood, offering.title, 3 + n, uid=f"local-class-{session.pk}")
            CommunityEventFactory(guild=wood, starts_at=_noon(4 + n))
            _pending_class(wood, f"Pending Class {count} {n}", slug=f"pending-{count}-{n}")

    def it_reads_the_cards_in_the_same_number_of_queries_however_many_rows(client: Client, jordan: Member, wood: Guild):
        _seed(wood, 1)
        _home(client)  # warm the session and the site settings
        with CaptureQueriesContext(connection) as one:
            _home(client)
        _seed(wood, 4)
        with CaptureQueriesContext(connection) as five:
            _home(client)
        assert len(five) == len(one)
