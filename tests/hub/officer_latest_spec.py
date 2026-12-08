"""Latest in the guild and Download CSV on Home's Guild Officers tab (#1514, part 3).

The switcher, the period, the tiles and Shortcuts are ``officer_dashboard_spec.py``; the three cards under the tiles
are ``officer_cards_spec.py``.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory
from classes.models import ClassApproval, ClassOffering
from core.models import SiteActivity
from hub.growth import LAUNCH
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import Guild, Member, OrientationBooking
from membership.permission_grants import GRANTED, GUILD_LEAD, GUILD_STAFF, REMOVED, log_change
from tests.membership.factories import (
    CommunityEventFactory,
    GuildAnnouncementFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")
CSV_URL = reverse("hub_home_officers_csv")
LONG_AGO = timezone.make_aware(datetime.combine(LAUNCH - timedelta(days=30), time(12)))


def _noon(days_ago: int) -> datetime:
    """Noon in Portland ``days_ago`` days before today (negative for days ahead)."""
    return timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=days_ago), time(12)))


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


@pytest.fixture
def wood() -> Guild:
    return GuildFactory(name="Woodworking Guild")


@pytest.fixture
def jordan(client: Client, wood: Guild) -> Member:
    """Leads Woodworking, staffs Ceramics; a Metal Guild they are not in exists too."""
    member = _signed_in(client, _user("jordan", preferred_name="Jordan"))
    wood.guild_lead = member
    wood.save(update_fields=["guild_lead"])
    GuildStaffMembershipFactory(member=member, guild=GuildFactory(name="Ceramics Guild"))
    GuildFactory(name="Metal Guild")
    return member


@pytest.fixture
def admin(client: Client) -> Member:
    return _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN, preferred_name="Felix"))


def _home(client: Client, query: str = "?tab=officers") -> str:
    response = client.get(f"{HOME}{query}")
    assert response.status_code == 200
    return response.content.decode()


def _card(html: str) -> str:
    return html.split('data-officer-card="latest"', 1)[1].split("</section>", 1)[0]


def _lines(html: str) -> list[str]:
    """Each line of the card, its markup from ``<li`` to ``</li>``, in order."""
    card = _card(html)
    return [f"<li{part.split('</li>', 1)[0]}" for part in card.split("<li")[1:]]


def _keys(html: str) -> list[str]:
    return [line.split('data-officer-latest-line="', 1)[1].split('"', 1)[0] for line in _lines(html)]


def _text(line: str) -> str:
    """The line's words after the time, tags stripped."""
    body = line.split("</time>", 1)[1]
    out, inside = [], False
    for char in body:
        if char == "<":
            inside = True
        elif char == ">":
            inside = False
        elif not inside:
            out.append(char)
    return "".join(out).replace("</li>", "").strip()


def _announce(guild: Guild, title: str, when: datetime, author: User | None = None) -> Any:
    row = GuildAnnouncementFactory(guild=guild, title=title, author=author)
    _stamp(row, "published_at", when)
    return row


def _published(guild: Guild, title: str, when: datetime, *instructors: Member, **fields: Any) -> ClassOffering:
    """A class filed under the guild and published at ``when``."""
    category = CategoryFactory(name=f"{guild.name} Classes", slug=f"{guild.slug}-classes", guild=guild)
    offering = ClassOfferingFactory(category=category, title=title, status=ClassOffering.Status.PUBLISHED, **fields)
    if instructors:
        offering.set_instructors(list(instructors))
    _stamp(offering, "published_at", when)
    return offering


def _approved(offering: ClassOffering, when: datetime, by: User | None) -> ClassApproval:
    gate = ClassApproval.objects.create(
        class_offering=offering,
        role=ClassApproval.Role.GUILD_LEAD,
        decision=ClassApproval.Decision.APPROVED,
        decided_by=by,
    )
    _stamp(gate, "decided_at", when)
    return gate


def _completed(guild: Guild, kind: Any, member: Member, when: datetime) -> OrientationBooking:
    slot = OrientationSlotFactory(guild=guild, orientation_type=kind, starts_at=when, ends_at=when + timedelta(hours=1))
    return OrientationBookingFactory(
        slot=slot, member=member, status=OrientationBooking.Status.CONFIRMED, is_completed=True
    )


def _staff_change(
    member: Member, change: str, *, by: User | None, guild: Guild, when: datetime, **kwargs: Any
) -> SiteActivity:
    log_change(member, kwargs.pop("grant", GUILD_STAFF), change, by=by, guild=guild, **kwargs)
    row = SiteActivity.objects.order_by("-pk").first()
    assert row is not None
    _stamp(row, "created_at", when)
    return row


def describe_latest_in_the_guild():
    def it_lists_an_announcement_with_its_author_linked_to_past_announcements(
        client: Client, jordan: Member, wood: Guild
    ):
        _announce(wood, "Dust collector back in service", _noon(1), author=jordan.user)
        (line,) = _lines(_home(client))
        assert 'data-officer-latest-line="announcement"' in line
        assert f'href="{reverse("hub_guild_announcements", args=[wood.slug])}"' in line
        assert _text(line) == "Announcement: Dust collector back in service · Jordan"
        assert "Latest in Woodworking Guild" in _card(_home(client))

    def it_names_no_author_for_an_announcement_with_none(client: Client, jordan: Member, wood: Guild):
        _announce(wood, "Posted by nobody", _noon(1))
        (line,) = _lines(_home(client))
        assert _text(line) == "Announcement: Posted by nobody"

    def it_names_an_author_with_no_member_record_by_their_name_then_their_email(
        client: Client, jordan: Member, wood: Guild
    ):
        named = User.objects.create_user(username="avery", email="avery@example.com", first_name="Avery")
        unnamed = User.objects.create_user(username="plain", email="plain@example.com")
        Member.objects.filter(user__in=[named, unnamed]).delete()
        _announce(wood, "By a name", _noon(1), author=User.objects.get(pk=named.pk))
        _announce(wood, "By an email", _noon(2), author=User.objects.get(pk=unnamed.pk))
        first, second = _lines(_home(client))
        assert _text(first) == "Announcement: By a name · Avery"
        assert _text(second) == "Announcement: By an email · plain@example.com"

    def it_lists_a_class_published_with_its_instructors_linked_to_its_page(client: Client, jordan: Member, wood: Guild):
        alex = MemberFactory(preferred_name="Alex", full_legal_name="")
        offering = _published(wood, "Box Joints 101", _noon(1), alex, slug="box-joints-101")
        (line,) = _lines(_home(client))
        assert 'data-officer-latest-line="class-published"' in line
        assert f'href="{offering.public_path}"' in line and offering.public_path.endswith("/box-joints-101/")
        assert _text(line) == "Class published: Box Joints 101 · Alex"

    def it_lists_a_joint_class_listed_under_the_guild_too(client: Client, jordan: Member, wood: Guild):
        metal = Guild.objects.get(name="Metal Guild")
        offering = _published(metal, "Hardware for Boxes", _noon(1), slug="hardware-for-boxes")
        offering.also_listed_under.add(CategoryFactory(name="Woodworking Joint", slug="woodworking-joint", guild=wood))
        assert _keys(_home(client)) == ["class-published"]

    def it_lists_a_class_approved_at_the_guild_leads_gate_naming_who_decided(
        client: Client, jordan: Member, wood: Guild
    ):
        sam = _user("sam", preferred_name="Sam")
        offering = _published(wood, "Cutting Board Class", _noon(1), slug="cutting-board")
        _approved(offering, _noon(2), by=sam)
        published, approved = _lines(_home(client))
        assert 'data-officer-latest-line="class-published"' in published
        assert 'data-officer-latest-line="class-approved"' in approved
        assert f'href="{offering.public_path}"' in approved
        assert _text(approved) == "Class approved: Cutting Board Class · Sam"

    def it_names_the_lead_the_link_was_sent_to_for_a_signed_out_approval(client: Client, jordan: Member, wood: Guild):
        offering = _published(wood, "Hand Cut Dovetails", LONG_AGO, slug="dovetails")
        _approved(offering, _noon(2), by=None)
        (line,) = _lines(_home(client))
        assert _text(line) == "Class approved: Hand Cut Dovetails · Jordan"

    def it_names_nobody_for_an_approval_with_no_lead_on_record(client: Client, jordan: Member, wood: Guild):
        offering = _published(wood, "Spoon Carving", LONG_AGO, slug="spoons")
        Guild.objects.filter(pk=wood.pk).update(guild_lead=None)
        _approved(offering, _noon(2), by=None)
        Guild.objects.filter(pk=wood.pk).update(guild_lead=jordan)
        (line,) = _lines(_home(client))
        assert _text(line) == "Class approved: Spoon Carving"

    def it_never_lists_a_gate_that_is_pending_or_sent_back_or_an_admins(client: Client, jordan: Member, wood: Guild):
        offering = _published(wood, "Turning", LONG_AGO, slug="turning")
        pending = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.GUILD_LEAD)
        _stamp(pending, "decided_at", _noon(1))
        bounced = _approved(offering, _noon(2), by=jordan.user)
        ClassApproval.objects.filter(pk=bounced.pk).update(decision=ClassApproval.Decision.CHANGES_REQUESTED)
        early = _approved(offering, _noon(3), by=jordan.user)
        ClassApproval.objects.filter(pk=early.pk).update(role=ClassApproval.Role.ADMIN)
        assert "data-officer-latest-empty" in _card(_home(client))

    def it_lists_a_completed_booking_by_its_slots_day_and_a_record_by_its_day_alone(
        client: Client, jordan: Member, wood: Guild
    ):
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        dakota = MemberFactory(preferred_name="Dakota", full_legal_name="")
        _completed(wood, basics, dakota, _noon(1))
        rowan = MemberFactory(preferred_name="Rowan", full_legal_name="")
        OrientationRecordFactory(orientation_type=basics, member=rowan, completed_on=_noon(2).date())
        booked, recorded = _lines(_home(client))
        assert _text(booked) == "Orientation completed: Woodshop Basics · Dakota"
        assert f"{_noon(1):%b} {_noon(1).day}, 12:00 PM</time>" in booked
        assert _text(recorded) == "Orientation completed: Woodshop Basics · Rowan"
        assert f">{_noon(2):%b} {_noon(2).day}</time>" in recorded
        assert "href" not in booked and "href" not in recorded

    def it_leaves_out_a_booking_not_completed_and_one_on_another_guilds_type(
        client: Client, jordan: Member, wood: Guild
    ):
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        slot = OrientationSlotFactory(
            guild=wood, orientation_type=basics, starts_at=_noon(1), ends_at=_noon(1) + timedelta(hours=1)
        )
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED, is_completed=False)
        metal = Guild.objects.get(name="Metal Guild")
        _completed(metal, OrientationTypeFactory(guild=metal, name="Forge Basics"), MemberFactory(), _noon(1))
        assert "data-officer-latest-empty" in _card(_home(client))

    def it_lists_guild_staff_added_and_removed_with_their_title_and_who_did_it(
        client: Client, jordan: Member, wood: Guild
    ):
        sam = MemberFactory(preferred_name="Sam", full_legal_name="")
        _staff_change(sam, GRANTED, by=jordan.user, guild=wood, when=_noon(1), title="Orientor")
        _staff_change(sam, REMOVED, by=jordan.user, guild=wood, when=_noon(2), title="Orientor")
        added, removed = _lines(_home(client))
        assert 'data-officer-latest-line="staff-added"' in added
        assert _text(added) == "Added to guild staff: Sam (Orientor) · by Jordan"
        assert 'data-officer-latest-line="staff-removed"' in removed
        assert _text(removed) == "Removed from guild staff: Sam (Orientor) · by Jordan"
        assert "href" not in added

    def it_words_a_new_lead_with_whom_they_replaced_and_a_lead_removed(client: Client, jordan: Member, wood: Guild):
        jay = MemberFactory(preferred_name="Jay", full_legal_name="")
        kate = MemberFactory(preferred_name="Kate", full_legal_name="")
        _staff_change(jay, GRANTED, by=jordan.user, guild=wood, when=_noon(1), grant=GUILD_LEAD, replaced=kate)
        _staff_change(kate, REMOVED, by=jordan.user, guild=wood, when=_noon(2), grant=GUILD_LEAD)
        _staff_change(jay, GRANTED, by=jordan.user, guild=wood, when=_noon(3), grant=GUILD_LEAD)
        made, removed, first = _lines(_home(client))
        assert _text(made) == "Added to guild staff: Jay (Lead, replacing Kate) · by Jordan"
        assert _text(removed) == "Removed from guild staff: Kate (Lead) · by Jordan"
        assert _text(first) == "Added to guild staff: Jay (Lead) · by Jordan"

    def it_names_nobody_when_the_row_records_no_actor(client: Client, jordan: Member, wood: Guild):
        sam = MemberFactory(preferred_name="Sam", full_legal_name="")
        _staff_change(sam, GRANTED, by=None, guild=wood, when=_noon(1), title="Treasurer")
        (line,) = _lines(_home(client))
        assert _text(line) == "Added to guild staff: Sam (Treasurer)"

    def it_calls_a_member_whose_account_is_gone_unknown(client: Client, jordan: Member, wood: Guild):
        gone = MemberFactory(preferred_name="Gone", full_legal_name="")
        _staff_change(gone, GRANTED, by=jordan.user, guild=wood, when=_noon(1), title="Orientor")
        gone.delete()
        (line,) = _lines(_home(client))
        assert _text(line) == "Added to guild staff: Unknown (Orientor) · by Jordan"

    def it_leaves_out_another_guilds_staff_changes_and_other_permissions(client: Client, jordan: Member, wood: Guild):
        sam = MemberFactory(preferred_name="Sam", full_legal_name="")
        metal = Guild.objects.get(name="Metal Guild")
        _staff_change(sam, GRANTED, by=jordan.user, guild=metal, when=_noon(1), title="Orientor")
        _staff_change(sam, GRANTED, by=jordan.user, guild=wood, when=_noon(1), grant="class_reviewer")
        assert "data-officer-latest-empty" in _card(_home(client))

    def it_merges_every_source_newest_first(client: Client, jordan: Member, wood: Guild):
        sam = MemberFactory(preferred_name="Sam", full_legal_name="")
        _staff_change(sam, GRANTED, by=jordan.user, guild=wood, when=_noon(4), title="Orientor")
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        _completed(wood, basics, MemberFactory(), _noon(3))
        _approved(_published(wood, "Box Joints 101", _noon(1), slug="box-joints"), _noon(2), by=jordan.user)
        _announce(wood, "Dust collector back in service", _noon(1) + timedelta(hours=1))
        assert _keys(_home(client)) == [
            "announcement",
            "class-published",
            "class-approved",
            "orientation",
            "staff-added",
        ]

    def it_shows_the_newest_eight(client: Client, jordan: Member, wood: Guild):
        for n in range(10):
            _announce(wood, f"Post {n}", _noon(1) + timedelta(minutes=n))
        lines = _lines(_home(client))
        assert len(lines) == 8
        assert _text(lines[0]) == "Announcement: Post 9" and _text(lines[-1]) == "Announcement: Post 2"

    def it_keeps_to_the_period(client: Client, jordan: Member, wood: Guild):
        _announce(wood, "Ten days ago", _noon(10))
        assert "data-officer-latest-empty" in _card(_home(client))
        assert _keys(_home(client, "?tab=officers&range=30")) == ["announcement"]

    def it_shows_only_the_chosen_guilds_happenings(client: Client, jordan: Member, wood: Guild):
        metal = Guild.objects.get(name="Metal Guild")
        _announce(metal, "Forge night", _noon(1))
        _published(metal, "Blacksmithing 101", _noon(1), slug="blacksmithing")
        _announce(wood, "Shop night", _noon(1))
        assert _keys(_home(client)) == ["announcement"]
        assert "Shop night" in _card(_home(client))

    def it_says_so_when_nothing_happened(client: Client, jordan: Member, wood: Guild):
        card = _card(_home(client))
        assert "data-officer-latest-empty" in card and "Nothing happened in these days." in card
        assert "data-officer-latest>" not in card

    def it_shows_the_card_for_a_guild_the_viewer_only_belongs_to(client: Client, wood: Guild):
        glass = GuildFactory(name="Glass Guild")
        member = _signed_in(client, _user("pat", preferred_name="Pat"))
        GuildStaffMembershipFactory(member=member, guild=wood)
        _join(glass, member, LONG_AGO)
        _announce(glass, "Kiln day", _noon(1))
        assert _keys(_home(client, "?tab=officers&guild=glass-guild")) == ["announcement"]


def describe_latest_queries():
    def _seed(wood: Guild, lead: Member, count: int) -> None:
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        for n in range(count):
            _announce(wood, f"Post {count} {n}", _noon(1), author=lead.user)
            offering = _published(wood, f"Class {count} {n}", _noon(1), MemberFactory(), slug=f"class-{count}-{n}")
            _approved(offering, _noon(1), by=None)
            _completed(wood, basics, MemberFactory(), _noon(1))
            OrientationRecordFactory(orientation_type=basics, member=MemberFactory(), completed_on=_noon(1).date())
            member = MemberFactory()
            _staff_change(member, GRANTED, by=lead.user, guild=wood, when=_noon(1), grant=GUILD_LEAD, replaced=member)
            _staff_change(member, REMOVED, by=None, guild=wood, when=_noon(1), title="Orientor")

    def it_reads_the_card_in_the_same_number_of_queries_however_many_rows(client: Client, jordan: Member, wood: Guild):
        _seed(wood, jordan, 1)
        _home(client)  # warm the session and the site settings
        with CaptureQueriesContext(connection) as one:
            _home(client)
        _seed(wood, jordan, 3)
        with CaptureQueriesContext(connection) as four:
            _home(client)
        assert len(four) == len(one)


def describe_download_csv():
    def _rows(response: Any) -> list[list[str]]:
        return list(csv.reader(io.StringIO(response.content.decode())))

    def it_links_the_csv_for_the_guild_and_period_on_the_page(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&guild=ceramics-guild&range=90")
        assert (
            f'href="{CSV_URL}?tab=officers&amp;range=90&amp;guild=ceramics-guild" class="pl-btn pl-btn--secondary" '
            'hx-boost="false" data-pl-download data-officer-csv' in html
        )
        assert "Download CSV" in html

    def it_downloads_the_tiles_the_joins_the_upcoming_rows_and_every_latest_line(
        client: Client, jordan: Member, wood: Guild
    ):
        for n in range(10):
            _join(wood, MemberFactory(preferred_name=f"Joiner {n}", full_legal_name=""), _noon(1))
            _announce(wood, f"Post {n}", _noon(1) + timedelta(minutes=n))
        CommunityEventFactory(guild=wood, title="Guild Meeting", starts_at=_noon(-2), location="Woodshop")
        response = client.get(f"{CSV_URL}?tab=officers&guild=woodworking-guild&range=30")
        assert response.status_code == 200
        today = timezone.localdate()
        assert response["Content-Disposition"] == (
            f'attachment; filename="woodworking-guild-{today - timedelta(days=29)}-to-{today}.csv"'
        )
        assert "no-store" in response["Cache-Control"]
        rows = _rows(response)
        assert rows[0] == ["Section", "When", "Name", "Value", "Detail"]
        assert rows[1][:3] == ["Period", "", "Woodworking Guild · Last 30 Days"]
        tiles = {row[2]: row for row in rows if row[0] == "Tiles"}
        assert list(tiles) == [
            "New guild members",
            "Guild members signed in",
            "Class signups",
            "Orientations completed",
        ]
        assert tiles["New guild members"][3] == "10" and tiles["New guild members"][4].endswith("; 10 members in all")
        sections = [row[0] for row in rows]
        assert sections.count("New Guild Members") == 10  # every join, not the card's eight
        assert sections.count("Latest") == 10  # every line, not the card's eight
        (joined,) = [row for row in rows if row[0] == "New Guild Members" and row[2] == "Joiner 3"]
        assert joined[3] == "Not yet"
        (event,) = [row for row in rows if row[0] == "Upcoming"]
        assert event[2:] == ["Guild Meeting", "Meeting", "Woodshop"]
        assert [row[2] for row in rows if row[0] == "Latest"][:2] == ["Announcement: Post 9", "Announcement: Post 8"]

    def it_carries_a_recorded_orientation_by_its_day_and_a_seat_line(client: Client, jordan: Member, wood: Guild):
        basics = OrientationTypeFactory(guild=wood, name="Woodshop Basics")
        rowan = MemberFactory(preferred_name="Rowan", full_legal_name="")
        OrientationRecordFactory(orientation_type=basics, member=rowan, completed_on=_noon(2).date())
        OrientationSlotFactory(
            guild=wood, orientation_type=basics, starts_at=_noon(-3), ends_at=_noon(-3) + timedelta(hours=1), seats=4
        )
        rows = _rows(client.get(f"{CSV_URL}?guild=woodworking-guild"))
        (latest,) = [row for row in rows if row[0] == "Latest"]
        assert latest[1:] == [_noon(2).date().isoformat(), "Orientation completed: Woodshop Basics", "", "Rowan"]
        (slot,) = [row for row in rows if row[0] == "Upcoming"]
        assert slot[2:] == ["Woodshop Basics orientation", "Orientation", "0 of 4 seats taken"]

    def it_names_the_file_after_the_custom_days_the_tab_accepts(client: Client, jordan: Member):
        response = client.get(f"{CSV_URL}?guild=woodworking-guild&range=custom&date_from={LAUNCH}&date_to={LAUNCH}")
        assert response["Content-Disposition"] == f'attachment; filename="woodworking-guild-{LAUNCH}-to-{LAUNCH}.csv"'
        rows = _rows(response)
        assert rows[1][2] == "Woodworking Guild · Custom Range"
        assert all(row[4].startswith("Nothing before launch to compare") for row in rows if row[0] == "Tiles")

    def it_falls_back_to_the_guilds_slug_when_its_name_slugs_to_nothing(client: Client):
        logs = GuildFactory(name="🪵", slug="logs")
        _signed_in(client, _user("lead-of-logs"))
        logs.guild_lead = Member.objects.get(user__username="lead-of-logs")
        logs.save(update_fields=["guild_lead"])
        response = client.get(f"{CSV_URL}?guild=logs")
        assert response["Content-Disposition"].startswith('attachment; filename="logs-')

    def it_opens_a_formula_in_a_name_as_text(client: Client, jordan: Member, wood: Guild):
        sneaky = MemberFactory(preferred_name="", full_legal_name='=HYPERLINK("http://evil.example","x")')
        _join(wood, sneaky, _noon(1))
        rows = _rows(client.get(f"{CSV_URL}?guild=woodworking-guild"))
        names = [row[2] for row in rows if row[0] == "New Guild Members"]
        assert names == ['\'=HYPERLINK("http://evil.example","x")']
        assert not any(cell.startswith(("=", "+", "-", "@")) for row in rows for cell in row)

    def it_falls_back_to_the_first_chip_for_a_guild_off_the_switcher(client: Client, jordan: Member):
        for query in ("?guild=metal-guild", "?guild=no-such-guild", ""):
            response = client.get(f"{CSV_URL}{query}")
            assert response["Content-Disposition"].startswith('attachment; filename="woodworking-guild-')

    def it_returns_a_guild_the_viewer_staffs_or_belongs_to(client: Client, jordan: Member):
        _join(GuildFactory(name="Glass Guild"), jordan, LONG_AGO)
        for slug in ("ceramics-guild", "glass-guild"):
            response = client.get(f"{CSV_URL}?guild={slug}")
            assert response["Content-Disposition"].startswith(f'attachment; filename="{slug}-')

    def it_is_a_404_for_a_plain_member(client: Client):
        _signed_in(client, _user("plain"))
        assert client.get(CSV_URL).status_code == 404

    def it_is_a_404_for_an_admin_viewing_as_a_member_who_staffs_no_guild(client: Client, admin: Member):
        GuildFactory(name="Tech Guild")
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        assert client.get(CSV_URL).status_code == 404

    def it_is_a_404_for_a_viewer_in_no_guild(client: Client, admin: Member):
        assert client.get(CSV_URL).status_code == 404

    def it_sends_a_signed_out_visitor_to_sign_in(client: Client):
        response = client.get(CSV_URL)
        assert response.status_code == 302 and "/accounts/login/" in response["Location"]
