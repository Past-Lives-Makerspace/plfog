"""The rules a class post on the Content Calendar still answers to, now the portal draws no posts (#1946).

A class post (a :class:`~social.models.Submission` filed for a class) stands for some of its class's runs. What
is left here reads those runs: which a post stands for (:func:`runs_only_in`, kept when its member deletes it),
whether the auto poster may publish it (:func:`no_public_run_ids`, :func:`full_post_ids`), whether its caption
names each instructor's Instagram (:func:`handle_problems`), and the facts the Edit Layout page shows beside its
cropper (:func:`post_for`, :func:`when_line`). The wording rules are the approved ones from
plm/programs/class-catalog (when.py, caption.py), read from real sessions.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Q
from django.utils import timezone

from social import schedule

if TYPE_CHECKING:
    from classes.models import ClassOffering, ClassRecord
    from social.models import Submission


@dataclass(frozen=True)
class Run:
    """One thing a person books: a single session or a set sold together. ``time`` is "" when sessions differ."""

    days: tuple[datetime.date, ...]
    time: str


# -- Times and dates ---------------------------------------------------------------------------------


def _clock(moment: datetime.datetime) -> tuple[str, str]:
    """("3", "PM") or ("7:30", "PM"), in Pacific time."""
    local = timezone.localtime(moment)
    hour = local.hour % 12 or 12
    return (f"{hour}" if local.minute == 0 else f"{hour}:{local.minute:02d}"), ("AM" if local.hour < 12 else "PM")


def time_range(starts_at: datetime.datetime, ends_at: datetime.datetime) -> str:
    """ "3 to 5 PM", "6 to 7:30 PM" or "10 AM to 1 PM": the meridiem once when both ends share it.

    "to", never a dash: PLM's outbound copy has no en or em dashes (QC, 2026-12-11).
    """
    (start, start_m), (end, end_m) = _clock(starts_at), _clock(ends_at)
    return f"{start} to {end} {end_m}" if start_m == end_m else f"{start} {start_m} to {end} {end_m}"


def _or(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


def _gaps(runs: list[Run]) -> set[int]:
    return {(b - a).days for run in runs for a, b in zip(run.days, run.days[1:], strict=False)}


def when_line(runs: list[Run]) -> str:
    """The dates line: "2-day class · Dec 5 to 6 or 19 to 20", "Wed Dec 16 · 6 to 7:30 PM"."""
    first = runs[0].days[0]
    abbr, month = first.strftime("%b"), first.strftime("%B")
    times = {run.time for run in runs}
    time = times.pop() if len(times) == 1 else ""
    n = len(runs[0].days)
    if n == 1:
        if len(runs) == 1:
            dates = f"{first:%a} {abbr} {first.day}"
        else:
            dates = f"{abbr} " + _or([str(run.days[0].day) for run in runs])
        return " · ".join(part for part in (dates, time) if part)
    gaps, many = _gaps(runs), len(runs) > 2
    if gaps == {1}:
        kind = f"{n}-day class"
        ranges = [f"{run.days[0].day} to {run.days[-1].day}" for run in runs]
        dates = f"offered {len(runs)} times in {month}" if many else f"{abbr} " + _or(ranges)
    elif gaps == {7}:
        kind = f"{n}-week series"
        dates = "starts " + _or([f"{run.days[0]:%a} {abbr} {run.days[0].day}" for run in runs])
    else:
        kind = f"{n}-session class"

        def span(days: tuple[datetime.date, ...]) -> str:
            return " & ".join(str(d.day) for d in days) if len(days) == 2 else f"{days[0].day} to {days[-1].day}"

        dates = f"offered {len(runs)} times in {month}" if many else f"{abbr} " + _or([span(run.days) for run in runs])
    return " · ".join(part for part in (kind, dates, time) if part)


# -- Words ---------------------------------------------------------------------------------------------


def person(names: str) -> str:
    """A name typed all lowercase on the class ("dylan") gets capitals; anything else is left as written, its
    spaces closed up ("Jacqueline Sowell " drew "Sowell  · $185", QC 2026-12-11)."""
    names = " ".join(names.split())
    return names.title() if names == names.lower() else names


def taught_by(who: str) -> str:
    """The instructor line under the Edit Layout cropper: "Taught by <name>"."""
    return f"Taught by {who}"


#: One date as instructors type it into a class name: "1-8", "3/4", "6/5/26".
_DATE = r"\d{1,2}[-/]\d{1,2}(?:[-/]\d{2,4})?"
#: Dates at the very end of a name, after a space, dash or colon, joined by commas, "&" or "and".
_TRAILING_DATES = re.compile(
    rf"(?:\s*[-–:,]\s*|\s+)((?:{_DATE})(?:\s*(?:,|&|and)\s*(?:{_DATE}))*)\s*,?\s*$", re.IGNORECASE
)
#: Numbers right after "ages" are an age range, never dates, even on a day the class meets.
_AGES = re.compile(r"\bages?\s*$", re.IGNORECASE)


def post_title(title: str, days: Iterable[datetime.date]) -> str:
    """The class name without the dates an instructor typed into it (#1551): "Blacksmithing 101 with Glen
    1-1, 1-8, 1-15" reads as "Blacksmithing 101 with Glen", since the dates line says the dates already.

    The trailing numbers go only when every one of them, read as month-day, is one of the class's own
    ``days`` (its sessions, in Portland time), and they do not follow "ages". Anything else is part of the
    name and stays: "Kids Wheel Ages 8-12, 13-15", "Youth Clay 6-9 & 10-12".
    """
    match = _TRAILING_DATES.search(title)
    if match is None or _AGES.search(title[: match.start()]):
        return title
    own = {(day.month, day.day) for day in days}
    for token in re.findall(_DATE, match.group(1)):
        month, day = (int(part) for part in re.split(r"[-/]", token)[:2])
        if (month, day) not in own:
            return title
    name = title[: match.start()].rstrip(" -–:,")
    return name if re.search(r"[^\W\d_]", name) else title


def price(cents: int) -> str:
    return f"${cents // 100}" if cents % 100 == 0 else f"${cents / 100:.2f}"


def listed_price(offering: ClassOffering) -> str:
    """The class's price as a post says it: "$95", or "From $100" when its price options differ (#1842)."""
    lowest = price(offering.lowest_price_cents)
    return f"From {lowest}" if offering.has_several_prices else lowest


# -- From class records -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ClassPost:
    """What a class post stands for now, read from its class's records."""

    title: str
    runs: list[Run]
    who: str
    cost: str
    #: The first public run of the post, the one it is filed under. Never a private run: a private run is
    #: someone's booked lesson and does not stand for the class (review on #1486).
    lead: ClassOffering
    #: A repeated single-day class's post day (#1551); None for a series, planned from its first date.
    post_on: datetime.date | None = None


#: One public run as a post reads it: its first day (Portland), the run, and its sessions in order.
RunRow = tuple[datetime.date, "ClassOffering", list[Any]]


def _runs_of(record: ClassRecord) -> list[RunRow]:
    """Every published public run of ``record`` that has a date, past ones too, earliest first."""
    from classes.models import ClassOffering

    runs_qs = (
        ClassOffering.objects.filter(class_record=record, status=ClassOffering.Status.PUBLISHED, is_private=False)
        .prefetch_related("sessions", "instructor_rows", "price_options")
        .order_by("pk")
    )
    rows: list[RunRow] = []
    for offering in runs_qs:
        sessions = sorted(offering.sessions.all(), key=lambda s: s.starts_at)
        if sessions:
            rows.append((timezone.localtime(sessions[0].starts_at).date(), offering, sessions))
    return sorted(rows, key=lambda row: (row[0], row[1].pk))


def _build(rows: list[RunRow], post_on: datetime.date | None = None) -> ClassPost:
    """The post for these runs (non-empty, earliest first)."""
    runs = []
    for _first, _offering, sessions in rows:
        times = {time_range(s.starts_at, s.ends_at) for s in sessions}
        days = tuple(timezone.localtime(s.starts_at).date() for s in sessions)
        runs.append(Run(days=days, time=times.pop() if len(times) == 1 else ""))
    lead = rows[0][1]
    return ClassPost(
        title=post_title(lead.title, (day for run in runs for day in run.days)),
        runs=runs,
        who=person(lead.public_instructor_names).replace(" and ", " & "),
        cost=listed_price(lead),
        lead=lead,
        post_on=post_on,
    )


# -- Cadence: which posts a class has (#1551) --------------------------------------------------------


@dataclass(frozen=True)
class Period:
    """One post a class has: its key, the month it is filed under, its post day (repeats only) and its runs."""

    key: str
    month: datetime.date
    post_on: datetime.date | None
    rows: tuple[RunRow, ...]


def _is_series(row: RunRow) -> bool:
    """A run with sessions on more than one day (a two-day class, a weekly series)."""
    return len({timezone.localtime(s.starts_at).date() for s in row[2]}) > 1


def periods(record: ClassRecord, today: datetime.date | None = None) -> list[Period]:
    """The posts ``record``'s dates call for (#1551 AC2, AC3), by the key a filed class post carries.

    A series run is posted once in each month a run of it starts: ``month:YYYY-MM``, naming that month's runs.
    Single-day runs are posted every ``schedule.REPEAT_EVERY_DAYS`` days (``schedule.repeat_post_days``,
    counted from the class's first single date ever, so the days never drift): ``every14:<post day>``, naming
    the dates after its post day that are still ahead of ``today``. A period with no such date is not one.
    """
    today = today or timezone.localdate()
    rows = _runs_of(record)
    found: list[Period] = []
    series: dict[datetime.date, list[RunRow]] = {}
    for row in (row for row in rows if _is_series(row)):
        series.setdefault(row[0].replace(day=1), []).append(row)
    for month, month_rows in sorted(series.items()):
        found.append(Period(f"month:{month:%Y-%m}", month, None, tuple(month_rows)))
    singles = [row for row in rows if not _is_series(row)]
    if singles:
        for day in schedule.repeat_post_days(singles[0][0], singles[-1][0]):
            ahead = [row for row in singles if row[0] > day and row[0] >= today]
            if ahead:
                found.append(Period(f"every14:{day.isoformat()}", ahead[0][0].replace(day=1), day, tuple(ahead)))
    return found


def _record_of(submission: Submission) -> ClassRecord | None:
    """The class a class post belongs to: its own link, or for one filed before keys (#1551), its run's class."""
    if submission.class_record_id is not None:
        return submission.class_record
    offering = submission.class_offering
    return offering.class_record if offering is not None else None


def post_for(submission: Submission) -> ClassPost | None:
    """What a filed class post stands for now, read from its class by its key; ``None`` when it has none."""
    record = _record_of(submission)
    if record is None:
        return None
    period = next((p for p in periods(record) if p.key == submission.post_key), None)
    return _build(list(period.rows), period.post_on) if period is not None else None


#: Which live post of a key stands for it when two do (filed before keys existed): the furthest along.
_RANK = {"posted": 0, "scheduled": 1, "inbox": 2, "declined": 3}


def _live_posts(record: ClassRecord) -> list[Submission]:
    """Every class post of ``record`` that is not soft-deleted, declined included, furthest along first."""
    from social.models import Submission

    posts = Submission.objects.filter(
        Q(plan_kind=Submission.PlanKind.SINGLE)
        & (Q(class_record=record) | Q(class_record__isnull=True, class_offering__class_record=record))
    )
    return sorted(posts, key=lambda post: (_RANK.get(post.status, 9), post.pk))


def runs_only_in(post: Submission) -> list[int]:
    """The runs a class post stands for, by pk (#1841): the one that leads it, unless another post still waiting
    is led by it too, and any other that no post still waiting names. ``[]`` for any other post. Kept on a post
    its member deletes, so the same runs under new dates are known again.

    A repeated class's posts each name every date ahead, so without the others' runs taken out, deleting one
    would speak for all of them. A post whose period has gone (filed by month before the cadence, or its dates
    just moved) stands for the run it was filed for and its class's runs in its month.
    """
    from social.models import Submission

    record = _record_of(post)
    if record is None or not post.post_key:
        return []
    named = {period.key: [row[1].pk for row in period.rows] for period in periods(record)}
    lead: int | None
    if post.post_key in named:
        lead, mine = named[post.post_key][0], set(named[post.post_key])
    else:
        lead = post.class_offering_id
        mine = {row[1].pk for row in _runs_of(record) if row[0].replace(day=1) == post.plan_month}
    waiting = (Submission.Status.INBOX, Submission.Status.SCHEDULED)
    others = [
        named[other.post_key]
        for other in _live_posts(record)
        if other.pk != post.pk and other.status in waiting and other.post_key in named
    ]
    mine = mine.difference(*others)
    if lead is not None and lead not in {runs[0] for runs in others}:
        mine.add(lead)
    return sorted(mine)


# -- Instructors' Instagram handles ------------------------------------------------------------------


def _handle_of(member: object) -> str | None:
    """The first Instagram handle a member's own contacts clearly give, or None (never guessed)."""
    for contact in member.contacts.all():  # type: ignore[attr-defined]
        handle = contact.instagram_handle
        if handle:
            return str(handle)
    return None


def handle_problems(offering: ClassOffering, caption_text: str) -> list[str]:
    """Why a class post's caption does not yet name each instructor's @handle, one line per instructor; empty
    when every one is there. An instructor with no handle on file is a problem too: the post waits until someone
    adds it to their contacts, never posting without it (Morlock, 2026-12-17: "make sure this doesn't happen
    again")."""
    words = {word.strip(".,;:!?()").lower() for word in caption_text.split()}
    problems = []
    for member in offering.instructor_list:
        handle = _handle_of(member)
        name = person(member.public_name)
        if handle is None:
            problems.append(f"{name} has no Instagram handle on file")
        elif f"@{handle}".lower() not in words:
            problems.append(f"the caption doesn't name {name} as @{handle}")
    return problems


# -- What the auto poster checks before it publishes --------------------------------------------------


def _advertised(submissions: Iterable[Submission]) -> tuple[dict[int, list[int]], dict[int, int | None]]:
    """Each class post's advertised runs (its class's public runs whose first date falls from its first to its
    last planned date), and every such run's open seats, in three queries. Posts that are not class posts, or
    whose class is not known (an import not linked yet), are left out."""
    from classes.models import ClassOffering
    from social.models import Submission

    posts = [
        post
        for post in submissions
        if post.plan_kind == Submission.PlanKind.SINGLE
        and post.plan_first_starts_on is not None
        and (post.class_record_id or post.class_offering_id)
    ]
    if not posts:
        return {}, {}
    offering_records = dict(
        ClassOffering.objects.filter(pk__in={p.class_offering_id for p in posts if p.class_offering_id}).values_list(
            "pk", "class_record_id"
        )
    )
    record_of = {p.pk: p.class_record_id or offering_records[cast(int, p.class_offering_id)] for p in posts}
    runs = ClassOffering.objects.filter(
        class_record_id__in={r for r in record_of.values() if r},
        status=ClassOffering.Status.PUBLISHED,
        is_private=False,
    ).prefetch_related("sessions")
    seats = runs.spots_remaining_map()
    firsts: dict[int, list[tuple[datetime.date, int]]] = {}
    for run in runs:
        starts = [s.starts_at for s in run.sessions.all()]
        if starts:
            firsts.setdefault(run.class_record_id, []).append((timezone.localtime(min(starts)).date(), run.pk))
    advertised = {}
    for post in posts:
        first = cast(datetime.date, post.plan_first_starts_on)  # the filter above keeps only dated posts
        last = post.plan_last_starts_on or first
        advertised[post.pk] = [pk for day, pk in firsts.get(record_of[post.pk], []) if first <= day <= last]
    return advertised, seats


def full_post_ids(submissions: Iterable[Submission]) -> set[int]:
    """The class posts among ``submissions`` whose every advertised run is full (#1551 AC10).

    A run with no seat limit is never full, and a post with no advertised run left is not full: that is
    :func:`no_public_run_ids`. Posts that are not class posts are never in the set.
    """
    advertised, seats = _advertised(submissions)
    return {pk for pk, runs in advertised.items() if runs and all(seats[run] == 0 for run in runs)}


def no_public_run_ids(submissions: Iterable[Submission]) -> set[int]:
    """The class posts among ``submissions`` with no published public run left on their dates (#1570 review):
    cancelled, unpublished, made private or moved. The auto poster never publishes one."""
    advertised, _seats = _advertised(submissions)
    return {pk for pk, runs in advertised.items() if not runs}
