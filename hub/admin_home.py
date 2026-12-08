"""The Admin tab on Home (#1360): what is happening across the Member Portal, for a period an admin picks.

One call, :func:`admin_home`, returns everything the tab and its CSV show, so the view stays thin
and the download can never disagree with the page. It is built on the house report standard
(FRONTEND.md, Report Pages) and reuses what already counts these things:

- New Members and Class Signups are ``hub.growth.METRICS``, counted over ``DateRange`` and its
  ``previous`` (the same number of days just before; ``None`` once that reaches before launch,
  when the tile shows no change).
- Members Signed In is the distinct people with a ``SiteActivity`` ``LOGIN`` row in the period.
  ``User.last_login`` keeps only the latest sign in, so it cannot say who signed in last week. A
  remembered session or the app writes no new row, so this counts sign ins, not active people.
- Permission Changes are the ``PERMISSION_GRANTED`` and ``PERMISSION_REMOVED`` rows (#1361),
  worded by their target member (``Member.describe_activity``).
- The New Members card is ``core.new_members.new_member_rows_between``, the Site Activity tab's rows.
- System Health reads the database only, never a network call: the durable task queue, the
  email log, each scheduled job's latest run, the event push switches and retry sets, and the
  Airtable pull's latest run.

Every count is an aggregate and every list a fixed number of queries, whatever the rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from django import forms
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from core.models import SiteActivity
from hub.growth import LAUNCH, METRICS, DateRange, preset_range, totals
from kiln.reports import Delta, delta

if TYPE_CHECKING:
    from django.http import QueryDict

    from core.models import ScheduledTaskRun
    from core.scheduled_jobs import ScheduledJob

PRESETS: tuple[tuple[str, str], ...] = (
    ("7", "Last 7 Days"),
    ("30", "Last 30 Days"),
    ("90", "Last 90 Days"),
    ("custom", "Custom"),
)
DEFAULT_PRESET = "7"

PermissionFilter = Literal["", "granted", "removed"]
PERMISSION_FILTERS: tuple[tuple[PermissionFilter, str], ...] = (
    ("", "All"),
    ("granted", "Granted"),
    ("removed", "Removed"),
)

#: How many lines each card shows on the page; the CSV carries every row of the period.
PERMISSION_LIMIT = 10
NEW_MEMBERS_LIMIT = 8
ACTIVITY_LIMIT = 8
#: The CSV's Latest Activity section stops here, so a busy quarter is still one quick download.
CSV_ACTIVITY_LIMIT = 500

#: Sign ins have their own tile; a line per sign in would bury everything else in Latest Activity.
_QUIET_KINDS = (SiteActivity.Kind.LOGIN, SiteActivity.Kind.LOGOUT)
_PERMISSION_KINDS = (SiteActivity.Kind.PERMISSION_GRANTED, SiteActivity.Kind.PERMISSION_REMOVED)

_DATE_ATTRS = {"type": "date", "@click": "(() => { try { $el.showPicker() } catch (e) {} })()"}


# ---------------------------------------------------------------------------
# The period
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    """What the tab shows: the days, which preset named them, and the Permission Changes chip."""

    rng: DateRange
    preset: str
    permissions: PermissionFilter
    #: Which Home tab the query string names: the Admin tab's, or the Guild Officers tab's (#1514).
    tab: str = "admin"

    @property
    def name(self) -> str:
        """The heading: "Last 7 Days", or "Custom Range"."""
        return "Custom Range" if self.preset == "custom" else dict(PRESETS)[self.preset]

    @property
    def period_query(self) -> dict[str, str]:
        """The query string that names this period (the chip links, the CSV and the Custom form keep it)."""
        if self.preset != "custom":
            return {"tab": self.tab, "range": self.preset}
        return {
            "tab": self.tab,
            "range": "custom",
            "date_from": self.rng.start.isoformat(),
            "date_to": self.rng.end.isoformat(),
        }


def _clamp(day: date, today: date) -> date:
    return min(max(day, LAUNCH), today)


class AdminHomeForm(forms.Form):
    """The tab's GET controls: a preset or a custom From and To, and the Permission Changes chip.

    A preset fills From and To itself, so the Custom inputs always show the days on the page. A
    custom To before From is an error on To; a day before launch moves to launch and a future
    day moves to today. Anything invalid falls back to the last 7 days. ``tab`` names the Home tab
    the field ids and the period's query string belong to: the Guild Officers tab reuses this form (#1514).
    """

    range = forms.ChoiceField(choices=PRESETS, required=False)  # noqa: A003 (the query string's name)
    date_from = forms.DateField(required=False, label="From", widget=forms.DateInput(attrs=_DATE_ATTRS))
    date_to = forms.DateField(required=False, label="To", widget=forms.DateInput(attrs=_DATE_ATTRS))
    perm = forms.ChoiceField(choices=PERMISSION_FILTERS, required=False)

    def __init__(self, data: QueryDict, *, today: date, tab: str = "admin") -> None:
        self.today = today
        self.tab = tab
        bound = data.copy()
        preset = bound.get("range") or ("custom" if bound.get("date_from") or bound.get("date_to") else DEFAULT_PRESET)
        bound["range"] = preset
        if preset in dict(PRESETS) and preset != "custom":
            rng = preset_range(preset, today)
            bound["date_from"], bound["date_to"] = rng.start.isoformat(), rng.end.isoformat()
        self._bound = bound
        super().__init__(bound)
        for name, field_id in (("date_from", f"{tab}-home-from"), ("date_to", f"{tab}-home-to")):
            self.fields[name].widget.attrs.update(
                {"min": LAUNCH.isoformat(), "max": today.isoformat(), "id": field_id, "class": "pl-report-period__date"}
            )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        date_from, date_to = data.get("date_from"), data.get("date_to")
        if date_from and date_to and date_to < date_from:
            self.add_error("date_to", "To is before From. Pick a later day.")
        return data

    def selection(self) -> Selection:
        """The days and chip to show, the defaults standing in for anything invalid. Call after ``is_valid()``."""
        data = self.cleaned_data
        permissions: PermissionFilter = data.get("perm") or ""
        preset = data.get("range") or DEFAULT_PRESET
        if any(name in self.errors for name in ("date_from", "date_to", "range")):
            return Selection(preset_range(DEFAULT_PRESET, self.today), DEFAULT_PRESET, permissions, self.tab)
        if preset != "custom":
            return Selection(preset_range(preset, self.today), preset, permissions, self.tab)
        start = _clamp(data.get("date_from") or LAUNCH, self.today)
        end = _clamp(data.get("date_to") or self.today, self.today)
        self._bound["date_from"], self._bound["date_to"] = start.isoformat(), end.isoformat()
        return Selection(DateRange(start, end), "custom", permissions, self.tab)


def _day(day: date, *, year: bool) -> str:
    return f"{day:%b} {day.day}, {day.year}" if year else f"{day:%b} {day.day}"


def dates_label(rng: DateRange) -> str:
    """The days in words: "Nov 22 to Nov 28, 2026", "Nov 28, 2026" for one day."""
    if rng.start == rng.end:
        return _day(rng.start, year=True)
    return f"{_day(rng.start, year=rng.start.year != rng.end.year)} to {_day(rng.end, year=True)}"


def versus_label(rng: DateRange) -> str:
    """What a tile compares with: "the 7 days before", "the day before"."""
    return "the day before" if rng.days == 1 else f"the {rng.days} days before"


def greeting(name: str, now: datetime) -> str:
    """ "Good morning, Felix" by the hour in Portland."""
    hour = timezone.localtime(now).hour
    part = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
    return f"Good {part}, {name}" if name else f"Good {part}"


# ---------------------------------------------------------------------------
# What the tab shows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tile:
    """A hero tile. ``delta`` is None when the period before reaches before launch."""

    key: str
    slot: int
    icon: str
    label: str
    value: int
    delta: Delta | None
    note: str = ""

    @property
    def value_label(self) -> str:
        return f"{self.value:,}"

    @property
    def delta_text(self) -> str:
        """The change as words, for the CSV: "▲ 3 vs the 7 days before", or why there is none."""
        return self.delta.text if self.delta is not None else "Nothing before launch to compare"


@dataclass(frozen=True)
class PermissionLine:
    """One permission turned on or off: when, which way, what changed and who did it ("" for their own doing)."""

    when: datetime
    change: str  # "granted" or "removed"
    headline: str
    by: str

    @property
    def change_label(self) -> str:
        return "Granted" if self.change == "granted" else "Removed"


@dataclass(frozen=True)
class HealthRow:
    """One System Health row: ``ok`` is green, otherwise ``text`` says how many and of what."""

    key: str
    label: str
    ok: bool
    text: str
    url: str = ""
    #: A switched off sync is neither good nor bad news: it shows grey.
    off: bool = False

    @property
    def state(self) -> str:
        """``ok``, ``off`` or ``problem``: the row's dot and its CSV value."""
        if self.off:
            return "off"
        return "ok" if self.ok else "problem"


@dataclass(frozen=True)
class NewMemberLine:
    """One member who joined in the period, and whether they have signed in yet."""

    name: str
    joined: datetime
    signed_in: bool


@dataclass(frozen=True)
class ActivityLine:
    """One Site Activity line: when, what and who."""

    when: datetime
    headline: str
    by: str


@dataclass(frozen=True)
class AdminHome:
    """Everything the Admin tab and its CSV show for one period."""

    selection: Selection
    tiles: list[Tile]
    granted: int
    removed: int
    permission_lines: list[PermissionLine]
    health: list[HealthRow]
    new_members: list[NewMemberLine]
    new_member_total: int
    activity: list[ActivityLine]

    @property
    def rng(self) -> DateRange:
        return self.selection.rng

    @property
    def dates_label(self) -> str:
        return dates_label(self.rng)

    @property
    def compared_with(self) -> str:
        """The heading's second half: "compared with the 7 days before", or "" before launch."""
        return f"compared with {versus_label(self.rng)}" if self.rng.previous is not None else ""

    @property
    def permission_total(self) -> int:
        """How many rows the chip in force matches in the period."""
        return {"": self.granted + self.removed, "granted": self.granted, "removed": self.removed}[
            self.selection.permissions
        ]


def _ranges(rng: DateRange) -> dict[str, DateRange]:
    """The period as ``now`` and, while it reaches launch, the same number of days just before it as ``before``."""
    previous = rng.previous
    return {"now": rng, "before": previous} if previous is not None else {"now": rng}


def _change(counts: dict[str, int], rng: DateRange) -> Delta | None:
    """A tile's change from ``counts["before"]`` to ``counts["now"]``, or None when the days before reach before launch."""
    if rng.previous is None:
        return None
    return delta(counts["now"], counts["before"], versus_label(rng))


def _metric_tile(key: str, slot: int, icon: str, rng: DateRange) -> Tile:
    metric = METRICS[key]
    counts = totals(metric, _ranges(rng))
    return Tile(key, slot, icon, metric.label, counts["now"], _change(counts, rng))


def _span(rng: DateRange) -> Q:
    """Rows from the first day either range counts to the period's last: an index range, so no count scans every row ever."""
    from hub.growth import _midnight

    first = rng.previous.start if rng.previous is not None else rng.start
    return Q(created_at__gte=_midnight(first), created_at__lt=_midnight(rng.end + timedelta(days=1)))


def _sign_in_tile(rng: DateRange) -> Tile:
    """Distinct people with a LOGIN row in each range: two sign ins by one member count once. One query."""
    rows = SiteActivity.objects.filter(_span(rng), kind=SiteActivity.Kind.LOGIN, actor__isnull=False)
    counts = rows.aggregate(
        **{name: Count("actor", distinct=True, filter=r.q("created_at")) for name, r in _ranges(rng).items()}
    )
    return Tile("signed_in", 2, "login", "Members Signed In", counts["now"], _change(counts, rng))


def _permission_counts(rng: DateRange) -> dict[str, int]:
    """Granted and removed rows in the period, and all of them in the period before. One query."""
    rows = SiteActivity.objects.filter(_span(rng), kind__in=_PERMISSION_KINDS)
    window = rng.q("created_at")
    counts: dict[str, Any] = {
        "granted": Count("pk", filter=window & Q(kind=SiteActivity.Kind.PERMISSION_GRANTED)),
        "removed": Count("pk", filter=window & Q(kind=SiteActivity.Kind.PERMISSION_REMOVED)),
    }
    if rng.previous is not None:
        counts["before"] = Count("pk", filter=rng.previous.q("created_at"))
    return rows.aggregate(**counts)


def _permission_tile(counts: dict[str, int], rng: DateRange) -> Tile:
    total = counts["granted"] + counts["removed"]
    return Tile(
        "permissions",
        4,
        "key",
        "Permission Changes",
        total,
        _change({"now": total, "before": counts.get("before", 0)}, rng),
        note=f"{counts['granted']:,} granted, {counts['removed']:,} removed",
    )


def _permission_lines(rng: DateRange, permissions: PermissionFilter, limit: int | None) -> list[PermissionLine]:
    """The period's permission rows, newest first, worded as the Activity Feed words them."""
    from core.activity_feed_filters import feed_queryset
    from membership.permission_grants import prime_replaced

    kinds = {
        "": _PERMISSION_KINDS,
        "granted": (SiteActivity.Kind.PERMISSION_GRANTED,),
        "removed": (SiteActivity.Kind.PERMISSION_REMOVED,),
    }[permissions]
    rows = feed_queryset().filter(rng.q("created_at"), kind__in=kinds).order_by("-created_at", "-pk")
    page = list(rows[:limit] if limit is not None else rows)
    prime_replaced(page)
    lines = []
    for row in page:
        change = str(row.payload["change"])
        lines.append(
            PermissionLine(
                when=row.created_at,
                change=change,
                headline=trim_verb(row.line.headline, change),
                by="" if row.payload.get("self_serve") else row.by,
            )
        )
    return lines


def trim_verb(headline: str, change: str) -> str:
    """The headline without the verb its Granted or Removed tag already says (Felix): "Tour Guide to Robin".

    Only a headline that opens with that very word loses it; "Made Jay lead of Ceramics", "Added Sam to
    Jewelry staff" and "Mel made themselves a Tour Guide" keep their wording.
    """
    verb = {"granted": "Granted", "removed": "Removed"}.get(change, "")
    return headline.removeprefix(f"{verb} ") if verb else headline


def _activity_lines(rng: DateRange, limit: int) -> list[ActivityLine]:
    """The period's newest Site Activity lines, sign ins and outs left out (they have their own tile)."""
    from core.activity_feed_filters import feed_queryset
    from membership.permission_grants import prime_replaced

    rows = feed_queryset().filter(rng.q("created_at")).exclude(kind__in=_QUIET_KINDS).order_by("-created_at", "-pk")
    page = list(rows[:limit])
    prime_replaced(page)
    return [ActivityLine(when=row.created_at, headline=row.line.headline, by=row.by) for row in page]


def _new_members(rng: DateRange, now: datetime, limit: int | None) -> tuple[list[NewMemberLine], int]:
    from core.new_members import new_member_rows_between
    from hub.growth import _midnight

    from membership.models import Member

    since, until = _midnight(rng.start), _midnight(rng.end + timedelta(days=1))
    # The same rows the tile counts (growth's new_members, every Member by created_at), so the two agree.
    total = Member.objects.filter(created_at__gte=since, created_at__lt=until).count()
    rows = new_member_rows_between(since, until, never_only=False, now=now, airtable_only=False, limit=limit)
    return [
        NewMemberLine(name=row.member.staff_label, joined=row.member.created_at, signed_in=row.last_login is not None)
        for row in rows
    ], total


# ---------------------------------------------------------------------------
# System Health
# ---------------------------------------------------------------------------

#: How long a job may go without a run before it is late: twice its cadence (Felix's rule, #1360).
_LATE_AFTER: dict[str, timedelta] = {
    "always": timedelta(minutes=30),
    "hourly": timedelta(hours=2),
    "daily": timedelta(hours=48),
    "weekly": timedelta(days=14),
    # Twice the longest month.
    "monthly": timedelta(days=62),
    # The Airtable pull is its own nightly cron.
    "external": timedelta(hours=48),
}
_LATE_NAMES_SHOWN = 3


def is_late(run: ScheduledTaskRun | None, cadence: str, now: datetime) -> bool:
    """An enabled job is late when it never ran, its latest run failed or is stuck running, or that run is older than twice its cadence."""
    if run is None or run.failed or run.is_stale_running:
        return True
    if run.status == run.Status.RUNNING:
        return False
    return (run.finished_at or run.started_at) < now - _LATE_AFTER[cadence]


def _plural(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _task_queue_row(now: datetime) -> HealthRow:
    from django_tasks_db.models import DBTaskResult

    from core.scheduled_jobs import failed_tasks_path

    from core.tasks import stuck_task_counts

    failed = DBTaskResult.objects.failed().filter(finished_at__gte=now - timedelta(hours=24)).count()
    waiting = DBTaskResult.objects.ready().count()
    # check_task_queue's own rule, so this row and the job that alerts never disagree.
    stuck_waiting, stuck_running = stuck_task_counts(now)
    problems = []
    if failed:
        problems.append(f"{failed:,} failed in 24 hours")
    if stuck_waiting:
        problems.append(f"{stuck_waiting:,} due over an hour ago")
    if stuck_running:
        problems.append(f"{stuck_running:,} running over an hour")
    waiting_text = f"{waiting:,} waiting"
    if problems:
        return HealthRow("tasks", "Task queue", False, " · ".join([*problems, waiting_text]), failed_tasks_path())
    return HealthRow("tasks", "Task queue", True, f"OK · {waiting_text}", failed_tasks_path())


def _email_row(now: datetime) -> HealthRow:
    from core.models import TransactionalEmailLog

    failed = TransactionalEmailLog.objects.filter(
        status=TransactionalEmailLog.Status.FAILED, created_at__gte=now - timedelta(hours=24)
    ).count()
    url = f"{reverse('manage_activity')}?tab=emails&status=failed"
    if failed:
        return HealthRow(
            "emails", "Emails", False, f"{_plural(failed, 'failed send', 'failed sends')} in 24 hours", url
        )
    return HealthRow("emails", "Emails", True, "OK · no failed sends in 24 hours", url)


def _enabled_jobs() -> list[tuple[ScheduledJob, str]]:
    """Every registry job that may run, with the cadence it runs at. Two queries, not one per job."""
    from core.models import ScheduledJobState
    from core.scheduled_jobs import SCHEDULED_JOBS

    states = dict(ScheduledJobState.objects.values_list("task_key", "enabled"))
    cadences = ScheduledJobState.objects.cadences()
    return [(job, job.cadence_from(cadences)) for job in SCHEDULED_JOBS if states.get(job.key, job.default_enabled)]


def _jobs_row(jobs: list[tuple[ScheduledJob, str]], runs: dict[str, ScheduledTaskRun], now: datetime) -> HealthRow:
    from core.scheduled_jobs import automations_path

    late = [job.name for job, cadence in jobs if is_late(runs.get(job.key), cadence, now)]
    if not late:
        return HealthRow("jobs", "Scheduled jobs", True, "OK · all ran on time", automations_path())
    names = ", ".join(late[:_LATE_NAMES_SHOWN])
    more = f" and {len(late) - _LATE_NAMES_SHOWN} more" if len(late) > _LATE_NAMES_SHOWN else ""
    return HealthRow("jobs", "Scheduled jobs", False, f"{len(late)} late: {names}{more}", automations_path())


#: A push waits this long before its row turns red: a save pushes on commit, so a fresh PENDING is a push in flight.
PUSH_STALE_AFTER = timedelta(minutes=15)


def _sync_row(key: str, label: str, on: bool, pending: Any, now: datetime) -> HealthRow:
    """A push switch and its retry set: events with a sync error, and events left waiting to push."""
    from membership.models import CommunityEvent

    url = reverse("hub_admin_events")
    if not on:
        return HealthRow(key, label, True, "Off", url, off=True)
    state = "sync_state" if key == "google" else "discord_sync_state"
    error = "sync_error" if key == "google" else "discord_sync_error"
    failed = Q(**{state: CommunityEvent.SyncState.FAILED}) | ~Q(**{error: ""})
    stale = Q(updated_at__lt=now - PUSH_STALE_AFTER)
    counts = pending.aggregate(
        failed=Count("pk", filter=failed),
        stale=Count("pk", filter=~failed & stale),
        fresh=Count("pk", filter=~failed & ~stale),
    )
    parts = []
    if counts["failed"]:
        parts.append(_plural(counts["failed"], "event with a sync error", "events with a sync error"))
    if counts["stale"]:
        parts.append(_plural(counts["stale"], "event waiting over 15 minutes", "events waiting over 15 minutes"))
    if parts:
        return HealthRow(key, label, False, " · ".join(parts), url)
    if counts["fresh"]:
        return HealthRow(key, label, True, f"OK · on, {counts['fresh']:,} pushing now", url)
    return HealthRow(key, label, True, "OK · on, nothing waiting", url)


def _airtable_row(runs: dict[str, ScheduledTaskRun], now: datetime, *, enabled: bool) -> HealthRow:
    from core.new_members import AIRTABLE_PULL_JOB, local_when
    from core.scheduled_jobs import automations_path

    run = runs.get(AIRTABLE_PULL_JOB)
    url = automations_path()
    if not enabled:
        return HealthRow("airtable", "Airtable pull", True, "Paused", url, off=True)
    if run is None:
        return HealthRow("airtable", "Airtable pull", False, "Never ran", url)
    when = local_when(run.started_at)
    if run.failed:
        return HealthRow("airtable", "Airtable pull", False, f"Last run failed, {when}", url)
    if run.is_stale_running:
        return HealthRow("airtable", "Airtable pull", False, f"Stuck running since {when}", url)
    if is_late(run, "external", now):
        return HealthRow("airtable", "Airtable pull", False, f"Late: last ran {when}", url)
    return HealthRow("airtable", "Airtable pull", True, f"OK · ran {when}", url)


def system_health(now: datetime) -> list[HealthRow]:
    """The plumbing right now, one row per source, all read from the database. A fixed number of queries."""
    from core.models import ScheduledTaskRun, SiteConfiguration
    from membership.models import CommunityEvent

    from core.new_members import AIRTABLE_PULL_JOB
    from hub.views import _google_sync_enabled

    runs = ScheduledTaskRun.objects.latest_per_task()
    config = SiteConfiguration.load()
    jobs = _enabled_jobs()
    return [
        _task_queue_row(now),
        _email_row(now),
        _jobs_row(jobs, runs, now),
        # On only when it really pushes: the server's switch and Site Settings' both (the badges' own rule).
        _sync_row("google", "Google Calendar sync", _google_sync_enabled(), CommunityEvent.objects.needs_push(), now),
        _sync_row(
            "discord",
            "Discord event sync",
            config.discord_events_sync_enabled,
            CommunityEvent.objects.needs_discord_push(),
            now,
        ),
        _airtable_row(runs, now, enabled=any(job.key == AIRTABLE_PULL_JOB for job, _cadence in jobs)),
    ]


# ---------------------------------------------------------------------------
# The whole tab
# ---------------------------------------------------------------------------


def admin_home(selection: Selection, now: datetime, *, for_csv: bool = False) -> AdminHome:
    """Build the Admin tab for one period. ``for_csv`` lifts the cards' line limits (the CSV carries every row)."""
    rng = selection.rng
    permission_counts = _permission_counts(rng)
    new_members, new_member_total = _new_members(rng, now, None if for_csv else NEW_MEMBERS_LIMIT)
    return AdminHome(
        selection=selection,
        tiles=[
            _metric_tile("new_members", 1, "user", rng),
            _sign_in_tile(rng),
            _permission_tile(permission_counts, rng),
            _metric_tile("class_signups", 3, "cal", rng),
        ],
        granted=permission_counts["granted"],
        removed=permission_counts["removed"],
        permission_lines=_permission_lines(rng, selection.permissions, None if for_csv else PERMISSION_LIMIT),
        health=system_health(now),
        new_members=new_members,
        new_member_total=new_member_total,
        activity=_activity_lines(rng, CSV_ACTIVITY_LIMIT if for_csv else ACTIVITY_LIMIT),
    )


CSV_HEADERS = ("Section", "When", "Name", "Value", "Detail")


def _when(moment: datetime) -> str:
    return date_format(timezone.localtime(moment), r"Y-m-d H:i")


def csv_rows(home: AdminHome) -> list[list[str]]:
    """The tab as CSV rows under :data:`CSV_HEADERS`: the period, the tiles, then every list."""
    rows: list[list[str]] = [["Period", "", home.selection.name, home.dates_label, home.compared_with]]
    for tile in home.tiles:
        detail = f"{tile.delta_text}; {tile.note}" if tile.note else tile.delta_text
        rows.append(["Tiles", "", tile.label, str(tile.value), detail])
    for line in home.permission_lines:
        rows.append(["Permission Changes", _when(line.when), line.headline, line.change_label, line.by])
    for row in home.health:
        rows.append(["System Health", "", row.label, row.state, row.text])
    for member in home.new_members:
        rows.append(
            ["New Members", _when(member.joined), member.name, "Signed in" if member.signed_in else "Not yet", ""]
        )
    for activity in home.activity:
        rows.append(["Latest Activity", _when(activity.when), activity.headline, "", activity.by])
    return rows


def csv_filename(rng: DateRange) -> str:
    return f"admin-home-{rng.start.isoformat()}-to-{rng.end.isoformat()}.csv"
