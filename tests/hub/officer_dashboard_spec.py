"""Home's Guild Officers tab as a guild dashboard (#1514, part 1): the switcher, the period, the four tiles and Shortcuts."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, RegistrationFactory
from core.models import SiteActivity
from hub.growth import LAUNCH
from hub.officer_dashboard import GuildChoice, chosen_guild, guild_choices
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import CubbyWaitlistEntry, Guild, Member, OrientationBooking
from tests.hq.factories import EventHubFactory
from tests.membership.factories import (
    CubbyFactory,
    CubbyRentalFactory,
    GuildFactory,
    GuildMeetingNoteFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
    ShelfUnitFactory,
)

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")
LONG_AGO = timezone.make_aware(datetime.combine(LAUNCH - timedelta(days=30), time(12)))


def _noon(days_ago: int) -> datetime:
    """Noon in Portland ``days_ago`` days before today."""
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
    """``member`` joined ``guild`` at ``when``."""
    _stamp(GuildMembershipFactory(guild=guild, member=member), "joined_at", when)


def _login(member: Member, when: datetime) -> None:
    _stamp(SiteActivity.log(SiteActivity.Kind.LOGIN, actor=member.user), "created_at", when)


@pytest.fixture
def wood() -> Guild:
    return GuildFactory(name="Woodworking Guild")


@pytest.fixture
def jordan(client: Client, wood: Guild) -> Member:
    """Leads Woodworking, staffs Ceramics, joined Glass; a Metal Guild they are not in exists too."""
    member = _signed_in(client, _user("jordan", preferred_name="Jordan"))
    wood.guild_lead = member
    wood.save(update_fields=["guild_lead"])
    GuildStaffMembershipFactory(member=member, guild=GuildFactory(name="Ceramics Guild"))
    _join(GuildFactory(name="Glass Guild"), member, LONG_AGO)
    GuildFactory(name="Metal Guild")
    return member


@pytest.fixture
def admin(client: Client) -> Member:
    return _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN, preferred_name="Felix"))


def _home(client: Client, query: str = "?tab=officers") -> str:
    response = client.get(f"{HOME}{query}")
    assert response.status_code == 200
    return response.content.decode()


def _chips(html: str) -> list[str]:
    row = html.split("data-officer-guilds", 1)[1].split("</div>", 1)[0]
    return [part.split('"', 1)[0] for part in row.split('data-officer-guild="')[1:]]


def _chip(html: str, slug: str) -> str:
    return html.split(f'data-officer-guild="{slug}"', 1)[0].rsplit("<a ", 1)[1]


def _dash_guild(html: str) -> str:
    return html.split('data-officer-dash="', 1)[1].split('"', 1)[0]


def _heading(html: str) -> str:
    return html.split("data-officer-period-name>", 1)[1].split("<", 1)[0]


def _dates(html: str) -> str:
    return html.split("data-officer-period-dates>", 1)[1].split("<", 1)[0]


def _tile(html: str, key: str) -> str:
    return html.split(f'data-tile="{key}"', 1)[1].split("</div>", 1)[0]


def _value(html: str, key: str) -> str:
    return _tile(html, key).split(f'data-total="{key}">', 1)[1].split("<", 1)[0]


def _note(html: str, key: str) -> str:
    return _tile(html, key).split(f'data-tile-note="{key}">', 1)[1].split("<", 1)[0]


def _shortcuts(html: str) -> list[str]:
    card = html.split("data-officer-shortcuts", 1)[1].split("</section>", 1)[0]
    return [part.split('"', 1)[0] for part in card.split('data-officer-shortcut="')[1:]]


def _shortcut(html: str, key: str) -> str:
    return html.split(f'data-officer-shortcut="{key}"', 1)[0].rsplit("<a ", 1)[1]


def describe_the_guild_switcher():
    def it_lists_led_then_staffed_then_joined_guilds_with_tags_and_opens_the_first(client: Client, jordan: Member):
        html = _home(client)
        assert _chips(html) == ["woodworking-guild", "ceramics-guild", "glass-guild"]
        assert 'data-officer-guild-role="lead">Lead<' in html.split('data-officer-guild="ceramics-guild"', 1)[0]
        ceramics = html.split('data-officer-guild="ceramics-guild"', 1)[1].split("</a>", 1)[0]
        assert 'data-officer-guild-role="staff">Staff<' in ceramics
        glass = html.split('data-officer-guild="glass-guild"', 1)[1].split("</a>", 1)[0]
        assert "data-officer-guild-role" not in glass
        assert _dash_guild(html) == "woodworking-guild"
        assert 'aria-current="true"' in _chip(html, "woodworking-guild")
        assert "pl-guild-pick--active" not in _chip(html, "glass-guild")

    def it_opens_the_guild_the_query_names(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&guild=glass-guild")
        assert _dash_guild(html) == "glass-guild"
        assert 'aria-current="true"' in _chip(html, "glass-guild")
        assert _heading(html) == "Glass Guild · Last 7 Days"

    @pytest.mark.parametrize("slug", ["metal-guild", "no-such-guild", ""])
    def it_falls_back_to_the_first_chip_for_a_guild_not_yours_or_unknown(client: Client, jordan: Member, slug: str):
        assert _dash_guild(_home(client, f"?tab=officers&guild={slug}")) == "woodworking-guild"

    def it_keeps_the_period_on_every_chip(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&guild=glass-guild&range=30")
        for slug in ("woodworking-guild", "ceramics-guild", "glass-guild"):
            assert f'href="{HOME}?tab=officers&amp;range=30&amp;guild={slug}"' in _chip(html, slug)
        html = _home(client, "?tab=officers&range=custom&date_from=2026-11-01&date_to=2026-11-10")
        chip = _chip(html, "ceramics-guild")
        assert "range=custom&amp;date_from=2026-11-01&amp;date_to=2026-11-10&amp;guild=ceramics-guild" in chip

    def it_shows_one_chip_for_one_guild(client: Client):
        member = _signed_in(client, _user("staffer"))
        GuildStaffMembershipFactory(member=member, guild=GuildFactory(name="Metal Guild"))
        html = _home(client)
        assert _chips(html) == ["metal-guild"] and _dash_guild(html) == "metal-guild"

    def it_gives_an_admin_every_guild_their_own_first_then_the_rest_by_name_hidden_included(
        client: Client, admin: Member
    ):
        for name in ("Tech Guild", "Ceramics Guild"):
            GuildFactory(name=name)
        GuildFactory(name="Hidden Guild", is_active=False)
        _join(GuildFactory(name="Music Guild"), admin, LONG_AGO)
        assert _chips(_home(client)) == ["music-guild", "ceramics-guild", "hidden-guild", "tech-guild"]

    def it_lists_only_that_members_guilds_for_an_admin_viewing_as_a_member(client: Client, admin: Member):
        GuildStaffMembershipFactory(member=admin, guild=GuildFactory(name="Metal Guild"))
        GuildFactory(name="Tech Guild")
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        assert _chips(_home(client)) == ["metal-guild"]

    def it_tells_a_viewer_in_no_guild_to_join_one_from_my_home(client: Client, admin: Member):
        html = _home(client)
        assert "data-officer-dash" not in html and "data-officer-home" in html
        empty = html.split("data-officer-no-guild", 1)[1].split("</section>", 1)[0]
        assert "You have not joined a guild yet. Join one from" in empty
        assert f'<a href="{HOME}?tab=mine">Your Guilds on My Home</a>.' in empty

    def it_orders_and_tags_the_choices_without_a_request():
        member = MemberFactory()
        led = GuildFactory(name="B Led", guild_lead=member)
        staffed = GuildFactory(name="A Staffed")
        GuildStaffMembershipFactory(member=member, guild=staffed)
        joined = GuildFactory(name="C Joined")
        GuildMembershipFactory(guild=joined, member=member)
        GuildMembershipFactory(guild=led, member=member)  # a lead who also joined lists once, as lead
        other = GuildFactory(name="D Other")
        assert guild_choices(member, is_admin=False) == [
            GuildChoice(led, "lead"),
            GuildChoice(staffed, "staff"),
            GuildChoice(joined, ""),
        ]
        assert guild_choices(member, is_admin=True)[-1] == GuildChoice(other, "")
        assert guild_choices(None, is_admin=True) == [GuildChoice(g, "") for g in Guild.objects.order_by("name")]
        assert guild_choices(None, is_admin=False) == []
        assert chosen_guild([], "anything") is None


def describe_the_period():
    def it_defaults_to_the_last_7_days_and_names_the_guild(client: Client, jordan: Member):
        # A day whose last 7 days stay in one year: across New Year the first date carries its year too (#1949).
        with patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(2026, 11, 18, 12))):
            html = _home(client)
        assert _heading(html) == "Woodworking Guild · Last 7 Days"
        assert _dates(html) == "Nov 12 to Nov 18, 2026 · compared with the 7 days before"
        assert 'aria-current="true"' in html.split('data-officer-period-chip="7"', 1)[0].rsplit("<a ", 1)[1]
        assert 'aria-current="true"' not in html.split('data-officer-period-chip="30"', 1)[0].rsplit("<a ", 1)[1]

    def it_takes_the_admin_tabs_presets_and_a_custom_range(client: Client, jordan: Member):
        assert _heading(_home(client, "?tab=officers&range=90")) == "Woodworking Guild · Last 90 Days"
        html = _home(client, "?tab=officers&range=custom&date_from=2026-11-01&date_to=2026-11-10")
        assert _heading(html) == "Woodworking Guild · Custom Range"
        assert _dates(html) == "Nov 1 to Nov 10, 2026 · compared with the 10 days before"
        assert 'id="officers-home-from"' in html and 'value="2026-11-01"' in html

    def it_falls_back_to_7_days_when_to_is_before_from(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&range=custom&date_from=2026-11-10&date_to=2026-11-01")
        assert _heading(html) == "Woodworking Guild · Last 7 Days"

    def it_keeps_the_guild_on_the_preset_chips_and_in_the_custom_form(client: Client, jordan: Member):
        html = _home(client, "?tab=officers&guild=glass-guild")
        for key in ("7", "30", "90"):
            assert f'href="{HOME}?tab=officers&amp;guild=glass-guild&amp;range={key}"' in html
        form = html.split("data-officer-period-form", 1)[1].split("</form>", 1)[0]
        assert '<input type="hidden" name="tab" value="officers">' in form
        assert '<input type="hidden" name="guild" value="glass-guild">' in form
        assert '<input type="hidden" name="range" value="custom">' in form
        assert 'id="officers-home-to"' in form and "data-officer-period-show" in form


def describe_the_tiles():
    def it_counts_new_guild_members_by_joined_at_with_the_delta_and_the_total(
        client: Client, jordan: Member, wood: Guild
    ):
        for days_ago in (1, 3):
            _join(wood, MemberFactory(), _noon(days_ago))
        _join(wood, MemberFactory(), _noon(9))
        _join(wood, jordan, LONG_AGO)
        _join(Guild.objects.get(name="Glass Guild"), MemberFactory(), _noon(1))
        html = _home(client)
        assert _value(html, "new_members") == "2"
        assert "<strong>▲ 1</strong> vs the 7 days before" in _tile(html, "new_members")
        assert _note(html, "new_members") == "4 members in all"

    def it_counts_a_guild_member_who_signed_in_twice_once_and_nobody_outside_the_guild(
        client: Client, jordan: Member, wood: Guild
    ):
        twice, once, outsider = _user("twice").member, _user("once").member, _user("outsider").member
        _join(wood, twice, LONG_AGO)
        _join(wood, once, LONG_AGO)
        _join(Guild.objects.get(name="Glass Guild"), outsider, LONG_AGO)
        _login(twice, _noon(1))
        _login(twice, _noon(2))
        _login(once, _noon(9))
        _login(outsider, _noon(1))
        html = _home(client)
        assert _value(html, "signed_in") == "1"
        assert "Same as the 7 days before" in _tile(html, "signed_in")
        assert _note(html, "signed_in") == "of 2 guild members"

    def it_counts_portal_signups_for_the_classes_listed_under_the_guild(client: Client, jordan: Member, wood: Guild):
        own = ClassOfferingFactory(category=CategoryFactory(name="Woodworking", slug="woodworking", guild=wood))
        other = ClassOfferingFactory(
            category=CategoryFactory(name="Glass", slug="glass", guild=Guild.objects.get(name="Glass Guild"))
        )
        joint = ClassOfferingFactory(
            category=CategoryFactory(name="Metal", slug="metal", guild=Guild.objects.get(name="Metal Guild"))
        )
        joint.also_listed_under.add(own.category)
        for offering, days_ago in ((own, 1), (own, 2), (joint, 3), (own, 9), (other, 1)):
            _stamp(RegistrationFactory(class_offering=offering), "registered_at", _noon(days_ago))
        html = _home(client)
        assert _value(html, "class_signups") == "3"
        assert "<strong>▲ 2</strong> vs the 7 days before" in _tile(html, "class_signups")
        assert _note(html, "class_signups") == "for the guild&#x27;s classes"

    def it_counts_completed_orientations_by_slot_day_and_records_by_completed_on(
        client: Client, jordan: Member, wood: Guild
    ):
        kind = OrientationTypeFactory(guild=wood, name="Shop Basics")
        for days_ago in (1, 9):
            slot = OrientationSlotFactory(
                guild=wood,
                orientation_type=kind,
                starts_at=_noon(days_ago),
                ends_at=_noon(days_ago) + timedelta(hours=1),
            )
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED, is_completed=True)
        not_done = OrientationSlotFactory(
            guild=wood, orientation_type=kind, starts_at=_noon(2), ends_at=_noon(2) + timedelta(hours=1)
        )
        OrientationBookingFactory(slot=not_done, status=OrientationBooking.Status.CONFIRMED, is_completed=False)
        OrientationRecordFactory(orientation_type=kind, completed_on=timezone.localdate() - timedelta(days=2))
        OrientationRecordFactory(orientation_type=kind, completed_on=timezone.localdate() - timedelta(days=20))
        OrientationRecordFactory(orientation_type=OrientationTypeFactory(guild=Guild.objects.get(name="Glass Guild")))
        html = _home(client)
        assert _value(html, "orientations") == "2"
        assert "<strong>▲ 1</strong> vs the 7 days before" in _tile(html, "orientations")
        assert _note(html, "orientations") == "no requests waiting"

    def it_notes_the_guilds_requests_waiting(client: Client, jordan: Member, wood: Guild):
        starts = timezone.now() + timedelta(days=2)
        for guild in (wood, wood, Guild.objects.get(name="Glass Guild")):
            slot = OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1))
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
        # A request whose time has passed waits on nobody (feedback request 16).
        gone = OrientationSlotFactory(guild=wood, starts_at=_noon(1), ends_at=_noon(1) + timedelta(hours=1))
        OrientationBookingFactory(slot=gone, status=OrientationBooking.Status.REQUESTED)
        html = _home(client)
        assert _note(html, "orientations") == "2 requests waiting"
        assert _shortcut(html, "orientations") and "Orientations<small>2 requests waiting</small>" in html
        one = _home(client, "?tab=officers&guild=glass-guild")
        assert _note(one, "orientations") == "1 request waiting"

    def it_shows_no_change_when_the_days_before_reach_before_launch(client: Client, jordan: Member, wood: Guild):
        end = LAUNCH + timedelta(days=6)
        html = _home(client, f"?tab=officers&range=custom&date_from={LAUNCH.isoformat()}&date_to={end.isoformat()}")
        assert "compared with" not in _dates(html)
        for key in ("new_members", "signed_in", "class_signups", "orientations"):
            assert "Nothing before launch to compare" in _tile(html, key)

    def it_says_so_when_the_days_before_held_nothing(client: Client, jordan: Member, wood: Guild):
        _join(wood, MemberFactory(), _noon(1))
        assert "Nothing in the 7 days before to compare" in _tile(_home(client), "new_members")

    def it_colours_more_as_good(client: Client, jordan: Member):
        assert 'class="pl-report-tiles pl-report-tiles--up-good" data-officer-tiles' in _home(client)


def describe_shortcuts():
    def it_opens_the_guilds_page_settings_orientations_notes_and_the_guides_in_order(
        client: Client, jordan: Member, wood: Guild
    ):
        html = _home(client)
        assert _shortcuts(html) == [
            "guild",
            "settings",
            "orientations",
            "notes",
            "orientation-requests",
            "running-a-guild",
        ]
        page = reverse("hub_guild_detail", args=[wood.slug])
        assert (
            f'href="{page}" class="pl-officer-shortcuts__tile" data-officer-shortcut="guild">Woodworking Guild<small>guild page</small>'
            in html
        )
        assert (
            f'href="{reverse("hub_guild_edit", args=[wood.pk])}" class="pl-officer-shortcuts__tile" data-officer-shortcut="settings">Guild Settings<small>page, staff, orientations</small>'
            in html
        )
        assert (
            f'href="{page}?tab=orientations" class="pl-officer-shortcuts__tile" data-officer-shortcut="orientations">Orientations<small>no requests waiting</small>'
            in html
        )
        assert (
            f'href="{page}?tab=meetings" class="pl-officer-shortcuts__tile" data-officer-shortcut="notes">Meeting Notes<small>post the last meeting&#x27;s</small>'
            in html
        )
        assert (
            f'href="{reverse("hub_help_category", args=["running-a-guild"])}" class="pl-officer-shortcuts__tile" data-officer-shortcut="running-a-guild">Running a Guild<small>help guides</small>'
            in html
        )

    def it_shows_guild_settings_to_the_lead_staff_and_admins_only(client: Client, jordan: Member):
        assert "settings" in _shortcuts(_home(client, "?tab=officers&guild=ceramics-guild"))
        assert "settings" not in _shortcuts(_home(client, "?tab=officers&guild=glass-guild"))
        client.logout()
        _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN))
        assert "settings" in _shortcuts(_home(client, "?tab=officers&guild=glass-guild"))

    def it_shows_cubbies_only_while_the_guild_has_a_shelf_unit_with_its_open_and_waiting_counts(
        client: Client, jordan: Member, wood: Guild
    ):
        assert "cubbies" not in _shortcuts(_home(client))
        unit = ShelfUnitFactory(guild=wood)
        taken, _open = CubbyFactory(unit=unit, row=1, column=1), CubbyFactory(unit=unit, row=1, column=2)
        CubbyFactory(unit=unit, row=2, column=1)
        CubbyRentalFactory(cubby=taken)
        # The waitlist's live line counts members who can still hear: a signed up account, not one that left.
        CubbyWaitlistEntry.objects.create(guild=wood, member=_user("waiter").member)
        CubbyWaitlistEntry.objects.create(guild=wood, member=_user("gone").member, left_at=timezone.now())
        html = _home(client)
        assert _shortcuts(html) == [
            "guild",
            "settings",
            "orientations",
            "cubbies",
            "notes",
            "orientation-requests",
            "running-a-guild",
        ]
        page = reverse("hub_guild_detail", args=[wood.slug])
        assert (
            f'href="{page}?tab=cubbies" class="pl-officer-shortcuts__tile" data-officer-shortcut="cubbies">Cubbies<small>2 open · 1 waiting</small>'
            in html
        )
        unit.archived_at = timezone.now()
        unit.save(update_fields=["archived_at"])
        assert "cubbies" not in _shortcuts(_home(client))

    def it_keeps_the_orientation_requests_tile_to_every_request_waiting_on_the_viewer(
        client: Client, jordan: Member, wood: Guild
    ):
        tile = 'data-officer-shortcut="orientation-requests">Orientation requests<small>'
        html = _home(client)
        assert (
            f'href="{reverse("hub_orientations")}?view=bookings&amp;show=reply" class="pl-officer-shortcuts__tile" {tile}none waiting</small>'
            in html
        )
        starts = timezone.now() + timedelta(days=2)
        ceramics, glass = Guild.objects.get(name="Ceramics Guild"), Guild.objects.get(name="Glass Guild")
        for guild in (wood, wood, ceramics, glass):
            slot = OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1))
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
        # Jordan runs Woodworking and Ceramics, so three wait on them; Glass's waits on its own officers.
        html = _home(client)
        assert f"{tile}3 waiting</small>" in html and _note(html, "orientations") == "2 requests waiting"
        html = _home(client, "?tab=officers&guild=glass-guild")
        assert f"{tile}3 waiting</small>" in html and _note(html, "orientations") == "1 request waiting"

    def it_links_the_hq_only_while_one_is_open(client: Client, jordan: Member):
        EventHubFactory(title="Closed HQ zq")
        assert "hq" not in _shortcuts(_home(client))
        hub = EventHubFactory(title="Holiday Bizarre HQ", is_open=True)
        html = _home(client)
        assert _shortcuts(html) == [
            "guild",
            "settings",
            "orientations",
            "notes",
            "hq",
            "orientation-requests",
            "running-a-guild",
        ]
        assert (
            f'href="{reverse("hq:page", args=[hub.slug])}" class="pl-officer-shortcuts__tile" data-officer-shortcut="hq">Holiday Bizarre HQ<small>the event HQ</small>'
            in html
        )


def describe_the_council_notes_summary():
    def it_is_closed_on_load_and_says_how_many_notes_and_the_newest_meeting(client: Client, jordan: Member):
        GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 10, 6))
        GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 11, 19))
        GuildMeetingNoteFactory(guild=Guild.objects.get(name="Glass Guild"), meeting_date=date(2026, 12, 1))
        html = _home(client)
        details = html.split('<details class="pl-disclosure pl-officer-notes"', 1)[1].split("</summary>", 1)[0]
        assert details.startswith(' id="council-notes" data-council-notes>')
        summary = details.split("data-council-notes-summary>", 1)[1]
        assert summary.startswith("2 notes · newest from the Nov 19 meeting · ")
        assert "Guild officers and admins only" in summary and 'class="pl-disclosure__chevron"' in details

    def it_counts_zero_notes_without_a_newest_meeting(client: Client, jordan: Member):
        summary = _home(client).split("data-council-notes-summary>", 1)[1].split("</span></span>", 1)[0]
        assert summary.startswith("0 notes · <span")
        assert "newest" not in summary


def describe_queries():
    def _seed(wood: Guild, count: int) -> None:
        kind = OrientationTypeFactory(guild=wood, name="Shop Basics")
        offering = ClassOfferingFactory(category=CategoryFactory(name="Woodworking", slug="woodworking", guild=wood))
        for _ in range(count):
            member = MemberFactory()
            _join(wood, member, _noon(1))
            _stamp(RegistrationFactory(class_offering=offering), "registered_at", _noon(1))
            slot = OrientationSlotFactory(
                guild=wood, orientation_type=kind, starts_at=_noon(1), ends_at=_noon(1) + timedelta(hours=1)
            )
            OrientationBookingFactory(
                slot=slot, member=member, status=OrientationBooking.Status.CONFIRMED, is_completed=True
            )
            OrientationRecordFactory(orientation_type=kind, member=MemberFactory())

    def it_reads_the_dashboard_in_the_same_number_of_queries_however_many_rows(
        client: Client, jordan: Member, wood: Guild
    ):
        _seed(wood, 1)
        _home(client)  # warm the session and the site settings
        with CaptureQueriesContext(connection) as one:
            _home(client)
        _seed(wood, 4)
        with CaptureQueriesContext(connection) as five:
            _home(client)
        assert len(five) == len(one)
