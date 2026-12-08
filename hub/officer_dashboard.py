"""Home's Guild Officers tab as a dashboard for one of your guilds (#1514): the switcher, the period, its tiles, Shortcuts.

The council band stays ``hub.officer_home``'s; this module builds everything under it, on the report standard the Admin
tab uses (FRONTEND.md, Report Pages) and on that tab's own pieces (``hub.admin_home``): ``AdminHomeForm`` and
``Selection`` for the period, ``Tile`` and ``kiln.reports.delta`` for the figures, ``dates_label`` and
``versus_label`` for the heading.

- **The switcher** lists the guilds the viewer leads, then the ones they staff (each in name order, with a Lead or
  Staff tag), then the guilds they have joined, then, for an admin by the effective role, every other guild, hidden
  ones included. ``?guild=<slug>``
  picks one; the first chip is the default, and the fallback for a slug not on the row. Each chip keeps the period.
- **The tiles** count the guild's own rows in the period and in the same number of days before: memberships by
  ``joined_at``, distinct members with a ``SiteActivity`` LOGIN, the portal signups for the classes listed under the
  guild, and orientations completed (completed bookings by their slot's day, recorded orientations by ``completed_on``).
- **The three cards** under the tiles, Upcoming, Needs Attention and New Guild Members, are ``hub.officer_cards``
  (part 2), built here into the same object.
- **Latest in the guild** is ``hub.officer_latest`` (part 3): the period's announcements, classes published and
  approved, orientations completed and guild staff changes, newest first, at most eight.
- **Download CSV** (part 3) is the same object with the period's lists in full (``for_csv``), written by
  ``hub.admin_home_views.home_officers_csv`` as the Admin tab's CSV is: :func:`officer_csv_rows` under the Admin tab's
  ``CSV_HEADERS``, named by :func:`officer_csv_filename` after the guild and the days.
- **Shortcuts** are the guild's page and its tabs, Guild Settings for whoever may edit the guild, then the tiles that
  follow the viewer rather than the guild: the open HQ while one is open, the orientation requests waiting on them
  (``orientation_bookings.needs_reply_count``, the #1359 tile) and the Running a Guild guides. Every card shows for
  every guild on the switcher; Guild Settings is the one gate (Felix, 2026-12-07).

Every count is an aggregate and the dashboard a fixed number of queries, whatever the rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from core.models import SiteActivity
from hq.access import renders_as_admin, viewer_member
from hub.admin_home import (
    CSV_ACTIVITY_LIMIT,
    PRESETS,
    AdminHomeForm,
    Selection,
    Tile,
    _change,
    _plural,
    _ranges,
    _span,
    _when,
    dates_label,
    versus_label,
)
from hub.growth import DateRange, Metric, portal_signups, totals
from hub.officer_cards import GuildCards, guild_cards
from hub.officer_latest import LATEST_LIMIT, LatestLine, completed_bookings, latest_lines, recorded_orientations
from membership.models import Guild, OrientationBooking

if TYPE_CHECKING:
    from datetime import datetime

    from django.http import HttpRequest

    from membership.models import Member

#: The tab's name in every query string this dashboard writes (``hub.views.home_tabs``).
TAB = "officers"

#: The Help Center category the Running a Guild shortcut opens (``membership/help_content.py``).
RUNNING_A_GUILD = "running-a-guild"


@dataclass(frozen=True)
class GuildChoice:
    """One chip of the switcher: the guild and the viewer's standing in it, ``lead``, ``staff`` or ``""``."""

    guild: Guild
    role: str

    @property
    def role_label(self) -> str:
        """The chip's tag: "Lead", "Staff", or nothing for a guild only joined."""
        return {"lead": "Lead", "staff": "Staff", "": ""}[self.role]


@dataclass(frozen=True)
class Shortcut:
    """One Shortcuts tile: what it opens, the line under it and a key for specs."""

    key: str
    label: str
    hint: str
    url: str


@dataclass(frozen=True)
class OfficerDashboard:
    """Everything the dashboard draws for one guild and one period."""

    choices: list[GuildChoice]
    chosen: GuildChoice
    selection: Selection
    tiles: list[Tile]
    cards: GuildCards
    latest: list[LatestLine]
    shortcuts: list[Shortcut]

    @property
    def guild(self) -> Guild:
        return self.chosen.guild

    @property
    def rng(self) -> DateRange:
        return self.selection.rng

    @property
    def title(self) -> str:
        """The heading: "Woodworking Guild · Last 7 Days"."""
        return f"{self.guild.name} · {self.selection.name}"

    @property
    def dates_label(self) -> str:
        return dates_label(self.rng)

    @property
    def compared_with(self) -> str:
        """The heading's second half: "compared with the 7 days before", or "" before launch."""
        return f"compared with {versus_label(self.rng)}" if self.rng.previous is not None else ""

    @property
    def chips(self) -> list[tuple[GuildChoice, str]]:
        """Each chip of the switcher with the query string it links to: the tab, the guild and the period in force."""
        period = self.selection.period_query
        return [(choice, urlencode({**period, "guild": choice.guild.slug})) for choice in self.choices]

    @property
    def presets(self) -> list[tuple[str, str, str]]:
        """The period chips for the chosen guild: key, label and query, Custom left to its button."""
        slug = self.guild.slug
        return [(key, label, urlencode({"tab": TAB, "guild": slug, "range": key})) for key, label in PRESETS[:-1]]

    @property
    def csv_query(self) -> str:
        """Download CSV's query string: the guild and the period in force, as the chips carry them."""
        return urlencode({**self.selection.period_query, "guild": self.guild.slug})


# ---------------------------------------------------------------------------
# Which guild
# ---------------------------------------------------------------------------


def guild_choices(member: Member | None, *, is_admin: bool) -> list[GuildChoice]:
    """The switcher's chips in order: led, staffed, joined, then every other guild for an admin. Up to three queries."""
    choices: list[GuildChoice] = []
    seen: set[int] = set()
    if member is not None:
        run = [
            GuildChoice(guild, "lead" if guild.guild_lead_id == member.pk else "staff")
            for guild in member.staffed_guilds.order_by("name")
        ]
        # A stable sort: the led guilds step ahead of the staffed ones and each group keeps its name order.
        for choice in sorted(run, key=lambda choice: choice.role != "lead"):
            choices.append(choice)
            seen.add(choice.guild.pk)
        for guild in member.joined_guilds:
            if guild.pk not in seen:
                choices.append(GuildChoice(guild, ""))
                seen.add(guild.pk)
    if is_admin:
        for guild in Guild.objects.order_by("name"):
            if guild.pk not in seen:
                choices.append(GuildChoice(guild, ""))
                seen.add(guild.pk)
    return choices


def chosen_guild(choices: list[GuildChoice], slug: str) -> GuildChoice | None:
    """The chip ``?guild=<slug>`` names, else the first one; None while the viewer is in no guild."""
    for choice in choices:
        if choice.guild.slug == slug:
            return choice
    return choices[0] if choices else None


# ---------------------------------------------------------------------------
# The tiles
# ---------------------------------------------------------------------------


def _membership_tile(guild: Guild, rng: DateRange) -> tuple[Tile, int]:
    """New guild members by ``joined_at``, and how many the guild has in all. One query."""
    counts = guild.memberships.aggregate(
        total=Count("pk"), **{name: Count("pk", filter=r.q("joined_at")) for name, r in _ranges(rng).items()}
    )
    total: int = counts["total"]
    note = f"{_plural(total, 'member', 'members')} in all"
    return Tile("new_members", 1, "user", "New guild members", counts["now"], _change(counts, rng), note=note), total


def _sign_in_tile(guild: Guild, rng: DateRange, total: int) -> Tile:
    """Distinct members of the guild with a LOGIN row in each range: two sign ins by one member count once. One query."""
    rows = SiteActivity.objects.filter(
        _span(rng), kind=SiteActivity.Kind.LOGIN, actor__member__guild_memberships__guild=guild
    )
    counts = rows.aggregate(
        **{name: Count("actor", distinct=True, filter=r.q("created_at")) for name, r in _ranges(rng).items()}
    )
    note = f"of {_plural(total, 'guild member', 'guild members')}"
    return Tile("signed_in", 2, "login", "Guild members signed in", counts["now"], _change(counts, rng), note=note)


def _signup_tile(guild: Guild, rng: DateRange) -> Tile:
    """Portal signups by ``registered_at`` for the classes listed under the guild (joint classes included). One query."""
    from classes.models import ClassOffering

    listed = ClassOffering.objects.listed_under(guild=guild).values("pk")
    metric = Metric(
        "guild_signups",
        "Class signups",
        "Classes",
        lambda: portal_signups().filter(class_offering__in=listed),
        "registered_at",
    )
    counts = totals(metric, _ranges(rng))
    note = "for the guild's classes"
    return Tile("class_signups", 3, "cal", "Class signups", counts["now"], _change(counts, rng), note=note)


def _orientation_tile(guild: Guild, rng: DateRange, waiting: int) -> Tile:
    """Orientations completed on the guild's types: completed bookings by their slot's day plus recorded ones. Two queries."""
    ranges = _ranges(rng)
    booked = completed_bookings(guild).aggregate(
        **{name: Count("pk", filter=r.q("slot__starts_at")) for name, r in ranges.items()}
    )
    recorded = recorded_orientations(guild).aggregate(
        **{
            name: Count("pk", filter=Q(completed_on__gte=r.start, completed_on__lte=r.end))
            for name, r in ranges.items()
        }
    )
    counts = {name: booked[name] + recorded[name] for name in ranges}
    return Tile(
        "orientations",
        4,
        "check",
        "Orientations completed",
        counts["now"],
        _change(counts, rng),
        note=_waiting(waiting),
    )


def _waiting(waiting: int) -> str:
    """ "2 requests waiting", "1 request waiting", or "no requests waiting"."""
    return f"{_plural(waiting, 'request', 'requests')} waiting" if waiting else "no requests waiting"


def requests_waiting(guild: Guild, now: datetime) -> int:
    """How many orientation requests wait on the guild's officers: pending, on the guild's own slots. One query."""
    return OrientationBooking.objects.pending(now).for_guild(guild).count()


def guild_tiles(guild: Guild, rng: DateRange, waiting: int) -> tuple[list[Tile], int]:
    """The four tiles, each compared with the same number of days before, and the guild's members in all. Five queries."""
    members, total = _membership_tile(guild, rng)
    tiles = [
        members,
        _sign_in_tile(guild, rng, total),
        _signup_tile(guild, rng),
        _orientation_tile(guild, rng, waiting),
    ]
    return tiles, total


# ---------------------------------------------------------------------------
# Shortcuts
# ---------------------------------------------------------------------------


def guild_shortcuts(request: HttpRequest, guild: Guild, waiting: int) -> list[Shortcut]:
    """The guild's page, Guild Settings for whoever may edit it, its Orientations, Cubbies and Meetings tabs, then the HQ, the requests waiting on the viewer (Needs a Reply) and the guides."""
    from hq.models import EventHub
    from hub.orientation_bookings import needs_reply_count
    from membership import cubby_waitlist
    from membership.cubbies import CubbyTab
    from membership.permissions import can_edit_guild

    page = reverse("hub_guild_detail", args=[guild.slug])
    shortcuts = [Shortcut("guild", guild.name, "guild page", page)]
    if can_edit_guild(request, guild):
        settings_url = reverse("hub_guild_edit", args=[guild.pk])
        shortcuts.append(Shortcut("settings", "Guild Settings", "page, staff, orientations", settings_url))
    shortcuts.append(Shortcut("orientations", "Orientations", _waiting(waiting), f"{page}?tab=orientations"))
    if guild.shelf_units.active().exists():
        # The guild page's own figures: the Cubbies tab's open count and the staff Waitlist chip's.
        open_count, in_line = CubbyTab.load(guild).open_count, cubby_waitlist.waiting_count(guild)
        shortcuts.append(
            Shortcut("cubbies", "Cubbies", f"{open_count} open · {in_line} waiting", f"{page}?tab=cubbies")
        )
    shortcuts.append(Shortcut("notes", "Meeting Notes", "post the last meeting's", f"{page}?tab=meetings"))
    hub = EventHub.objects.open()
    if hub is not None:
        shortcuts.append(Shortcut("hq", hub.title, "the event HQ", reverse("hq:page", args=[hub.slug])))
    # The #1359 tile, kept: every request waiting on the viewer across the guilds and equipment they run.
    mine = needs_reply_count(request)
    reply_url = f"{reverse('hub_orientations')}?view=bookings&show=reply"
    shortcuts.append(
        Shortcut(
            "orientation-requests", "Orientation requests", f"{mine} waiting" if mine else "none waiting", reply_url
        )
    )
    guides = reverse("hub_help_category", args=[RUNNING_A_GUILD])
    shortcuts.append(Shortcut("running-a-guild", "Running a Guild", "help guides", guides))
    return shortcuts


# ---------------------------------------------------------------------------
# The whole dashboard
# ---------------------------------------------------------------------------


def officer_dashboard(
    request: HttpRequest,
    choices: list[GuildChoice],
    chosen: GuildChoice,
    selection: Selection,
    now: datetime,
    *,
    for_csv: bool = False,
) -> OfficerDashboard:
    """Build the dashboard for one guild and one period. ``for_csv`` lifts the lists' caps (the CSV carries every row)."""
    guild = chosen.guild
    waiting = requests_waiting(guild, now)
    tiles, member_total = guild_tiles(guild, selection.rng, waiting)
    return OfficerDashboard(
        choices=choices,
        chosen=chosen,
        selection=selection,
        tiles=tiles,
        cards=guild_cards(
            request,
            guild,
            selection.rng,
            now,
            joined_total=tiles[0].value,
            member_total=member_total,
            for_csv=for_csv,
        ),
        latest=latest_lines(guild, selection.rng, CSV_ACTIVITY_LIMIT if for_csv else LATEST_LIMIT),
        shortcuts=guild_shortcuts(request, guild, waiting),
    )


def viewer_dashboard(
    request: HttpRequest, now: datetime, *, for_csv: bool = False
) -> tuple[OfficerDashboard, AdminHomeForm] | None:
    """The dashboard for the guild and period the query string names, with its period form; None for a viewer in no guild.

    The tab and its CSV build theirs here, so ``?guild=`` off the switcher falls back to the first chip and a Custom
    range the tab accepts is the range the CSV returns.
    """
    choices = guild_choices(viewer_member(request), is_admin=renders_as_admin(request))
    chosen = chosen_guild(choices, request.GET.get("guild", ""))
    if chosen is None:
        return None
    form = AdminHomeForm(request.GET, today=timezone.localdate(now), tab=TAB)
    form.is_valid()
    return officer_dashboard(request, choices, chosen, form.selection(), now, for_csv=for_csv), form


def officer_dashboard_context(request: HttpRequest, now: datetime) -> dict[str, Any]:
    """What the dashboard half of ``_home_officers.html`` draws; ``officer_dash`` is None for a viewer in no guild."""
    found = viewer_dashboard(request, now)
    if found is None:
        return {"officer_dash": None, "officer_form": None}
    dash, form = found
    return {"officer_dash": dash, "officer_form": form}


# ---------------------------------------------------------------------------
# Download CSV
# ---------------------------------------------------------------------------


def _latest_when(line: LatestLine) -> str:
    """A line's moment for the CSV: the day alone for a recorded orientation, else the Admin tab's stamp."""
    return line.when.date().isoformat() if line.day_only else _when(line.when)


def officer_csv_rows(dash: OfficerDashboard) -> list[list[str]]:
    """The dashboard as CSV rows under the Admin tab's ``CSV_HEADERS``: the guild and period, the tiles, then every list.

    Each tile's Detail is its change and its note (every tile here has one); an Upcoming row's Value is its kind and
    its Detail the place and the seat line; a Latest row's Detail is who.
    """
    rows: list[list[str]] = [["Period", "", dash.title, dash.dates_label, dash.compared_with]]
    for tile in dash.tiles:
        rows.append(["Tiles", "", tile.label, str(tile.value), f"{tile.delta_text}; {tile.note}"])
    for member in dash.cards.new_members:
        signed_in = "Signed in" if member.signed_in else "Not yet"
        rows.append(["New Guild Members", _when(member.joined), member.name, signed_in, ""])
    for item in dash.cards.upcoming:
        where = " · ".join(part for part in (item.location, item.seats) if part)
        rows.append(["Upcoming", _when(item.start), item.title, item.kind, where])
    for line in dash.latest:
        rows.append(["Latest", _latest_when(line), line.headline, "", line.who])
    return rows


def officer_csv_filename(guild: Guild, rng: DateRange) -> str:
    """ "woodworking-guild-2026-11-08-to-2026-12-07.csv": the guild's name slugged as a class title is, then the days."""
    return f"{slugify(guild.name) or guild.slug}-{rng.start.isoformat()}-to-{rng.end.isoformat()}.csv"
