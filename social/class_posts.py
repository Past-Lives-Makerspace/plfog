"""A class's Instagram post, built from its own class records (Morlock, 2026-12-05).

The silver step between the class records (bronze: what instructors entered and the portal published)
and the post on the Content Calendar (gold: one rendered picture, a caption, a date and a boost). One post
per class per month, covering every run of it that starts that month, as December's hand-made posts did.

The wording rules are the approved ones from plm/programs/class-catalog (when.py, about.py, caption.py),
read from real sessions instead of the scraped catalog.
"""

from __future__ import annotations

import datetime
import html
import io
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from PIL import Image, ImageOps

from typing import TYPE_CHECKING, Any, cast

from social import schedule
from social.render.newsletter import MEASURE as NEWSLETTER_PHOTO_PX

if TYPE_CHECKING:
    from classes.models import ClassOffering, ClassRecord
    from social.models import Submission

#: A class photo is never kept larger than this on its shorter side, the biggest any picture shows it (the
#: newsletter's). A month's newsletter and catalog hold every class's photo at once, and banners of up to
#: 2400px ran the daily refresh out of its 512 MiB (2026-12-10).
PHOTO_SHORT_SIDE = NEWSLETTER_PHOTO_PX
#: Characters of description that still sit at a readable size on the note; past this, whole sentences are kept.
NOTE_LIMIT = 420
#: Instagram's caption limit (social/instagram_limits.py checks the same number).
CAPTION_LIMIT = 2200
BOOK_LINE = "Sign up at the link in bio. Class sizes are small."

WORDS = {2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight"}
PLURAL = {
    "Mon": "Mondays",
    "Tue": "Tuesdays",
    "Wed": "Wednesdays",
    "Thu": "Thursdays",
    "Fri": "Fridays",
    "Sat": "Saturdays",
    "Sun": "Sundays",
}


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


def _amp(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " & " + parts[-1]


def _gaps(runs: list[Run]) -> set[int]:
    return {(b - a).days for run in runs for a, b in zip(run.days, run.days[1:], strict=False)}


def when_line(runs: list[Run]) -> str:
    """The front's dates line: "2-day class · Dec 5 to 6 or 19 to 20", "Wed Dec 16 · 6 to 7:30 PM"."""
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


def cover_title(title: str) -> str:
    """The class name on the cover, short (QC 2026-12-19): the part before a colon ("Quickie Kitty: Sculpt a
    Scrap Metal Cat" is "Quickie Kitty"), without a trailing "with <teacher>" (the next line names them) or a
    trailing "Class" (the label above it says CLASS)."""
    short = title.split(":", 1)[0].strip() or title
    short = re.sub(r"\s+(?:with|w/)\s+.+$", "", short, flags=re.IGNORECASE).strip() or short
    return re.sub(r"\s+class$", "", short, flags=re.IGNORECASE).strip() or short


def cover_dates(runs: list[Run]) -> str:
    """The cover's dates (class-post-standard.md §3): every run, "or" between them; a run of several sessions by
    its dates ("Jan 23 & 24"); the weekday only when the whole line is one date ("Wed Jan 13")."""

    def run_text(run: Run) -> str:
        parts = [
            f"{d:%b} {d.day}" if i == 0 or d.month != run.days[i - 1].month else str(d.day)
            for i, d in enumerate(run.days)
        ]
        return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " & " + parts[-1]

    if len(runs) == 1 and len(runs[0].days) == 1:
        day = runs[0].days[0]
        return f"{day:%a} {day:%b} {day.day}"
    texts = [run_text(run) for run in runs]
    return texts[0] if len(texts) == 1 else ", ".join(texts[:-1]) + " or " + texts[-1]


def cover_line(runs: list[Run], cost: str) -> str:
    """ "<dates> · <price>"; when that will not fit, "Starts <each run's first day> · <price>", then the first day."""
    from social.render.class_cover import line_fits

    line = f"{cover_dates(runs)} · {cost}"
    if line_fits(line):
        return line
    # Every run by its first day ("Starts Jan 6, 7, 27 or 28", the live 12-28 post), then the first day alone.
    firsts = [run.days[0] for run in runs]
    parts = [
        f"{d:%b} {d.day}" if i == 0 or d.month != firsts[i - 1].month else str(d.day) for i, d in enumerate(firsts)
    ]
    starts = f"Starts {parts[0] if len(parts) == 1 else ', '.join(parts[:-1]) + ' or ' + parts[-1]} · {cost}"
    if line_fits(starts):
        return starts
    first = firsts[0]
    return f"Starts {first:%a} {first:%b} {first.day} · {cost}"


def taught_by(who: str) -> str:
    """The caption's instructor line: "Taught by <name>"."""
    return f"Taught by {who}"


# -- Words ---------------------------------------------------------------------------------------------


def plain_text(description: str) -> str:
    """The description as plain sentences: the editor's HTML and markdown marks dropped, whitespace joined."""
    text = re.sub(r"<(br|/p|/li|/h\d)\s*/?>", " ", description, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[*_#`>]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


#: How a list item reads in a caption: its own line, after a bullet (no dash: house style).
BULLET = "\u2022 "


def listed_text(description: str) -> str:
    """The description as plain text that keeps its lists (QC, 2026-12-11): each list item on its own line
    after a bullet, and the text after a list on a new line. Everything else reads as :func:`plain_text`.

    An editor's ``<ul><li>`` list and a typed markdown one ("- item", "* item") read the same.
    """
    text = re.sub(r"<li[^>]*>", f"\n{BULLET}", description, flags=re.I)
    text = re.sub(r"</(ul|ol)\s*>", "\n", text, flags=re.I)
    text = re.sub(r"(?m)^\s*[-*]\s+", f"\n{BULLET}", text)
    lines = [plain_text(line) for line in text.split("\n")]
    return "\n".join(
        line if not line.startswith(BULLET.strip()) else BULLET + line.removeprefix(BULLET.strip()).strip()
        for line in lines
        if line and line != BULLET.strip()
    )


def prose(text: str) -> str:
    """``text`` (:func:`listed_text`) without its lists, for the slide's note and the newsletter: a list read
    aloud as one run-on sentence is the bug QC caught, and the note has no room for one. The line that
    introduces a list ("You'll learn:") goes with it, so the note never ends on a colon."""
    kept: list[str] = []
    for line in text.split("\n"):
        if line.startswith(BULLET):
            if kept and kept[-1].endswith(":"):
                last = sentences(kept.pop())
                if len(last) > 1:
                    kept.append(" ".join(last[:-1]))
            continue
        kept.append(line)
    return " ".join(line for line in kept if line)


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9“\"'(])", text) if s.strip()]


_WELCOME = re.compile(r"\bno (prior|previous)?\s*\w*\s*experience\b|\bno experience\b", re.I)


def note_text(text: str, limit: int = NOTE_LIMIT) -> str:
    """The class's own words without their lists (:func:`prose`); past ``limit``, whole sentences from the start
    plus its 'no experience' line."""
    text = prose(text)
    if len(text) <= limit:
        return text
    parts = sentences(text)
    welcome = next((s for s in parts if _WELCOME.search(s)), None)
    budget = limit - (len(welcome) + 1 if welcome else 0)
    kept: list[str] = []
    for sentence in parts:
        if sentence is welcome:
            continue
        if kept and len(" ".join([*kept, sentence])) > budget:
            break
        kept.append(sentence)
    return " ".join([*kept, welcome] if welcome else kept)


def person(names: str) -> str:
    """A name typed all lowercase on the class ("dylan") gets capitals; anything else is left as written, its
    spaces closed up ("Jacqueline Sowell " drew "Sowell  · $185", QC 2026-12-11)."""
    names = " ".join(names.split())
    return names.title() if names == names.lower() else names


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
    1-1, 1-8, 1-15" posts as "Blacksmithing 101 with Glen", since the slide and caption say the dates already.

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


def caption(title: str, about: str, when: str, who: str, cost: str) -> str:
    """Title, the class's full description, when, who and price, then how to book; cut at a sentence to fit."""
    facts = f"{when}\n{taught_by(who)}" + (f" · {cost}" if cost else "")
    tail = f"{facts}\n\n{BOOK_LINE}"
    if not about:
        return f"{title}\n\n{tail}"
    about = _cut(about, CAPTION_LIMIT - len(title) - len(tail) - 4)
    return f"{title}\n\n{about}\n\n{tail}"


def _cut(about: str, room: int) -> str:
    """``about`` whole when it fits ``room``, else whole sentences line by line up to the first that doesn't,
    so a list keeps its line breaks as far as the cut."""
    kept: list[str] = []
    for line in about.split("\n"):
        fitted = ""
        for sentence in sentences(line):
            candidate = f"{fitted} {sentence}".strip()
            if len("\n".join([*kept, candidate])) > room:
                return "\n".join([*kept, fitted] if fitted else kept)
            fitted = candidate
        kept.append(fitted)
    return "\n".join(kept)


# -- From class records -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ClassPost:
    """Everything a class's post for one month needs, read from its records."""

    title: str
    runs: list[Run]
    photo_field: object
    focus: tuple[float, float]
    who: str
    cost: str
    about: str
    open_seats: int | None
    registration_closes_at: datetime.datetime | None
    #: The class's best square, (left, top, side) in the photo's own pixels; None crops by ``focus``.
    square: tuple[int, int, int] | None = None
    #: The month's first public run, the one the post is filed under. Never a private run: a private run is
    #: someone's booked lesson and does not stand for the class (review on #1486).
    lead: ClassOffering | None = None
    #: A repeated single-day class's post day (#1551); None for a series, planned from its first date.
    post_on: datetime.date | None = None
    #: The class, so the cover can read every run people can still book (:meth:`bookable`). Read only when the
    #: post is drawn, so the catalog, which builds a post per class and never draws one, pays nothing for it.
    record: ClassRecord | None = None

    @property
    def first_starts_on(self) -> datetime.date:
        return self.runs[0].days[0]

    @property
    def last_starts_on(self) -> datetime.date:
        return self.runs[-1].days[0]

    def photo(self) -> Image.Image:
        """The photo as it displays, cut to the class's best square when one is set and still fits, its
        shorter side no longer than ``PHOTO_SHORT_SIDE``."""
        with self.photo_field.open("rb") as handle:  # type: ignore[attr-defined]
            photo = Image.open(io.BytesIO(handle.read()))
            full_width, full_height = photo.size
            # A JPEG decodes straight to a fraction of its size, never so small that the part shown (the
            # square, else the whole photo) falls under the bound.
            shown_side = self.square[2] if self.square is not None else min(photo.size)
            keep = min(1.0, PHOTO_SHORT_SIDE / shown_side)
            photo.draft("RGB", (math.ceil(photo.width * keep), math.ceil(photo.height * keep)))
            photo.load()
        # The tighter ratio, floored: a square that fit the full photo still fits the reduced one.
        decoded = min(photo.width / full_width, photo.height / full_height)
        shown: Image.Image = ImageOps.exif_transpose(photo)
        if self.square is not None:
            # The square is in the photo's own pixels; a reduced decode scales it down with the photo.
            x, y, side = (math.floor(n * decoded) for n in self.square)
            if x + side <= shown.width and y + side <= shown.height:
                shown = shown.crop((x, y, x + side, y + side))
        return _bounded(shown)

    def bookable(self) -> list[Run]:
        """Every run of the class people can still book, from today on, earliest first: the cover's dates
        (class-post-standard.md §3). Empty when none is."""
        return _bookable(self.record) if self.record is not None else []

    def cover(self) -> Image.Image:
        """The post's picture in the house layout (:mod:`social.render.class_cover`): the photo whole on its own
        backdrop (the class's best square when one is set and still fits), the name, teacher, and the dates
        people can still book with the price."""
        from social.render import class_cover

        with self.photo_field.open("rb") as handle:  # type: ignore[attr-defined]
            photo = Image.open(io.BytesIO(handle.read()))
            photo.load()
        shown: Image.Image = ImageOps.exif_transpose(photo)
        canvas = None
        if self.square is not None:
            x, y, side = self.square
            if x + side <= shown.width and y + side <= shown.height:
                canvas = class_cover.compose(shown.crop((x, y, x + side, y + side)), (0.5, 0.5))
        if canvas is None:
            canvas = class_cover.compose(shown, (self.focus[0] / 100, self.focus[1] / 100))
        line = cover_line(self.bookable() or self.runs, self.cost)
        return class_cover.build(canvas, cover_title(self.title), self.who, line)

    def caption(self) -> str:
        # The caption names each instructor with their @handle (Morlock, 2026-12-17); the cover keeps ``who``.
        credit = credit_line(self.lead) if self.lead is not None else self.who
        return caption(self.title, self.about, when_line(self.runs), credit, self.cost)

    def plan(self) -> schedule.PostPlan:
        if self.post_on is not None:
            return schedule.repeat_plan(self.post_on, self.last_starts_on, self.registration_closes_at)
        return schedule.single_class_plan(self.first_starts_on, self.last_starts_on, self.registration_closes_at)


def _bounded(photo: Image.Image) -> Image.Image:
    """``photo`` scaled down so its shorter side is ``PHOTO_SHORT_SIDE``; a smaller one as it is."""
    scale = PHOTO_SHORT_SIDE / min(photo.width, photo.height)
    if scale >= 1:
        return photo
    size = (max(1, round(photo.width * scale)), max(1, round(photo.height * scale)))
    return photo.resize(size, Image.Resampling.LANCZOS)


def _focus(position: str) -> tuple[float, float]:
    numbers = re.findall(r"(\d+(?:\.\d+)?)%", position or "")
    return (float(numbers[0]), float(numbers[1])) if len(numbers) == 2 else (50.0, 50.0)


def _square_source(record: ClassRecord, lead: object) -> tuple[object, tuple[int, int, int] | None]:
    """The photo the post uses and the square cut from it: the class's best square photo when one is
    chosen (a gallery photo, or the banner of its newest run), else this month's lead run's banner."""
    box = record.square_box  # type: ignore[attr-defined]
    if box is None:
        return lead.image, None  # type: ignore[attr-defined]
    chosen = record.square_photo  # type: ignore[attr-defined]
    if chosen is not None:
        return chosen.image, box
    banner_run = record.square_banner_run()  # type: ignore[attr-defined]
    return (banner_run.image, box) if banner_run is not None else (lead.image, None)  # type: ignore[attr-defined]


#: One public run as a post reads it: its first day (Portland), the run, and its sessions in order.
RunRow = tuple[datetime.date, "ClassOffering", list[Any]]


def _runs_of(record: ClassRecord) -> list[RunRow]:
    """Every published public run of ``record`` that has a date, past ones too, earliest first."""
    from classes.models import ClassOffering

    runs_qs = (
        ClassOffering.objects.filter(class_record=record, status=ClassOffering.Status.PUBLISHED, is_private=False)
        # Everything the post and the catalog read from a run, fetched with it rather than once per class.
        .select_related("category__guild")
        .prefetch_related("sessions", "instructor_rows", "also_listed_under__guild", "price_options")
        .order_by("pk")
    )
    rows: list[RunRow] = []
    for offering in runs_qs:
        sessions = sorted(offering.sessions.all(), key=lambda s: s.starts_at)
        if sessions:
            rows.append((timezone.localtime(sessions[0].starts_at).date(), offering, sessions))
    return sorted(rows, key=lambda row: (row[0], row[1].pk))


def _run(sessions: list[Any]) -> Run:
    times = {time_range(s.starts_at, s.ends_at) for s in sessions}
    days = tuple(timezone.localtime(s.starts_at).date() for s in sessions)
    return Run(days=days, time=times.pop() if len(times) == 1 else "")


def _bookable(record: ClassRecord) -> list[Run]:
    """Every run of ``record`` from today on that still takes sign-ups: a seat left and registration open."""
    now, today = timezone.now(), timezone.localdate()
    return [
        _run(sessions)
        for first, offering, sessions in _runs_of(record)
        if first >= today
        and (offering.spots_remaining is None or offering.spots_remaining > 0)
        and (offering.registration_closes_at is None or offering.registration_closes_at > now)
    ]


def _build(record: ClassRecord, rows: list[RunRow], post_on: datetime.date | None = None) -> ClassPost:
    """The post for these runs of ``record`` (non-empty, earliest first)."""
    runs = [_run(sessions) for _first, _offering, sessions in rows]
    lead = rows[0][1]
    seats = [offering.spots_remaining for _first, offering, _sessions in rows]
    open_seats = None if any(s is None for s in seats) else sum(s or 0 for s in seats)
    closes = [offering.registration_closes_at for _first, offering, _sessions in rows]
    photo_field, square = _square_source(record, lead)
    return ClassPost(
        title=post_title(lead.title, (day for run in runs for day in run.days)),
        runs=runs,
        photo_field=photo_field,
        focus=_focus(lead.card_object_position),
        square=square,
        who=person(lead.public_instructor_names).replace(" and ", " & "),
        cost=listed_price(lead),
        about=listed_text(lead.description),
        open_seats=open_seats,
        registration_closes_at=None if any(c is None for c in closes) else max(closes),  # type: ignore[type-var]
        lead=lead,
        post_on=post_on,
        record=record,
    )


def class_post(record: ClassRecord, year: int, month: int) -> ClassPost | None:
    """Every public run of ``record`` that starts in ``year``/``month``, as one post (the catalog's view of a
    class in its month); ``None`` when it has none."""
    rows = [row for row in _runs_of(record) if (row[0].year, row[0].month) == (year, month)]
    return _build(record, rows) if rows else None


# -- Cadence: which posts a class gets (#1551) -------------------------------------------------------


@dataclass(frozen=True)
class Period:
    """One post a class gets: its key, the month it is filed under, its post day (repeats only) and its runs."""

    key: str
    month: datetime.date
    post_on: datetime.date | None
    rows: tuple[RunRow, ...]


def _is_series(row: RunRow) -> bool:
    """A run with sessions on more than one day (a two-day class, a weekly series)."""
    return len({timezone.localtime(s.starts_at).date() for s in row[2]}) > 1


def periods(record: ClassRecord, today: datetime.date | None = None) -> list[Period]:
    """The posts ``record`` gets (#1551 AC2, AC3), whether or not they are filed yet.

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


def _current(period: Period, today: datetime.date) -> bool:
    """A period still worth filing: a series month from this one on, or a repeat whose 14 days are not over."""
    if period.post_on is None:
        return period.month >= today.replace(day=1)
    return period.post_on + datetime.timedelta(days=schedule.REPEAT_EVERY_DAYS - 1) >= today


def post_for(submission: Submission) -> ClassPost | None:
    """The post a filed class post stands for now, read from its class by its key; ``None`` when it has none."""
    record = _record_of(submission)
    if record is None:
        return None
    period = next((p for p in periods(record) if p.key == submission.post_key), None)  # type: ignore[attr-defined]
    return _build(record, list(period.rows), period.post_on) if period is not None else None


# -- Filing: the post on the Content Calendar --------------------------------------------------------


def _png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _write_assets(submission: Submission, names: list[str], images: list[bytes]) -> None:
    """Make the post's files exactly these PNGs, in order: overwrite each existing slide's bytes in place,
    add slides past the old count, and remove slides the new render no longer has."""
    from social import uploads
    from social.models import Asset, FileSpec

    client, bucket = uploads.client(), uploads.bucket_name()
    current = list(submission.assets.order_by("position"))  # type: ignore[attr-defined]
    for position, (name, body) in enumerate(zip(names, images, strict=True)):
        if position < len(current):
            asset = current[position]
            asset.original_name, asset.size_bytes = name, len(body)
            asset.save(update_fields=["original_name", "size_bytes"])
        else:
            asset = Asset.for_spec(submission, position, FileSpec(name, "image/png", len(body)), Asset.Kind.PHOTO)
            asset.save()
        client.put_object(Bucket=bucket, Key=asset.key, Body=body, ContentType="image/png")
        if asset.uploaded_at is None:
            asset.uploaded_at = timezone.now()
            asset.save(update_fields=["uploaded_at"])
    for extra in current[len(names) :]:
        extra.delete()


#: Which live post of a key stands for it when two do (filed before keys existed): the furthest along.
_RANK = {"posted": 0, "scheduled": 1, "inbox": 2, "declined": 3}


def _record_of(submission: Submission) -> ClassRecord | None:
    """The class a class post belongs to: its own link, or for one filed before keys (#1551), its run's class."""
    if submission.class_record_id is not None:  # type: ignore[attr-defined]
        return submission.class_record  # type: ignore[attr-defined,no-any-return]
    offering = submission.class_offering  # type: ignore[attr-defined]
    return offering.class_record if offering is not None else None


def _posts_of(record: ClassRecord) -> Q:
    """The filter for ``record``'s class posts, one filed before keys (no class link of its own) included."""
    from social.models import Submission

    return Q(plan_kind=Submission.PlanKind.SINGLE) & (
        Q(class_record=record) | Q(class_record__isnull=True, class_offering__class_record=record)
    )


def _live_posts(record: ClassRecord) -> list[Submission]:
    """Every class post of ``record`` that is not soft-deleted, declined included, furthest along first."""
    from social.models import Submission

    posts = Submission.objects.filter(_posts_of(record))
    return sorted(posts, key=lambda post: (_RANK.get(post.status, 9), post.pk))


def runs_only_in(post: Submission) -> list[int]:
    """The runs a class post stands for, by pk (#1841): the one that leads it, unless another post still waiting
    is led by it too, and any other that no post still waiting names. ``[]`` for any other post. Kept on a post its member deletes, so the same runs under new dates are known again.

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


def _deleted_by_instructor(record: ClassRecord, period: Period) -> bool:
    """True when the member a post was filed under deleted the post ``period`` would file again, or asked to and
    is waiting for the team (#1841).

    A key is made from the class's dates, so a class that changes can give the same post a new key. Besides its
    key, a deleted post still stands for a period led by one of its own runs (:func:`runs_only_in`), wherever
    that run has moved, and, for repeats, for one whose post day is less than one repeat away from its own.
    """
    from social.models import Submission, SubmissionChange

    asked = SubmissionChange.objects.filter(status=SubmissionChange.Status.PENDING, asks_delete=True)
    posts = Submission.all_objects.filter(_posts_of(record)).filter(
        Q(deleted_at__isnull=False, deleted_by_submitter=True)
        # Even once the portal takes it down for its dates: the ask still stands.
        | Q(pk__in=asked.values("submission"))
    )
    lead = period.rows[0][1]
    for post in posts:
        if post.post_key == period.key or lead.pk in post.deleted_run_ids:
            return True
        if period.post_on is not None and post.plan_post_on is not None:
            if abs((period.post_on - post.plan_post_on).days) < schedule.REPEAT_EVERY_DAYS:
                return True
    return False


def _covering(live: list[Submission], period: Period) -> Submission | None:
    """A post filed before the cadence (#1551) that already stands for this repeat's month: on the calendar,
    posted or declined. Its month gets no second post on top of it; the next month's repeats are filed."""
    from social.models import Submission

    month_key = f"month:{period.month:%Y-%m}"
    held = (Submission.Status.SCHEDULED, Submission.Status.POSTED, Submission.Status.DECLINED)
    return next((post for post in live if post.post_key == month_key and post.status in held), None)


def cadence_live() -> bool:
    """Whether refreshes may file and take down class posts by the cadence (#1551): only once the one-off
    ``refile_class_posts --apply`` has keyed the posts filed before it and linked the imports."""
    from social.models import SocialSettings

    return SocialSettings.cadence_is_live()


def file_post(record_id: int, key: str) -> str:
    """Create, update or take down one of ``record``'s posts, the one ``key`` names; returns what it did.

    Any live post of the key stops a second copy, declined ones included (#1551 AC4): a declined post is left
    declined, a posted one is already on Instagram, an imported one (no run, made by hand) keeps its slides.
    A post being published, or published or moved while its slides rendered, is left for the next refresh
    (``Submission.redraw_refusal``), and a redraw writes only the fields it owns. A post whose period has
    gone (its runs cancelled, unpublished or moved) comes off the calendar, softly, so it can be restored.
    One its instructor deleted is never filed again (:func:`_deleted_by_instructor`).
    """
    from classes.models import ClassRecord

    record = ClassRecord.objects.get(pk=record_id)
    found = periods(record)
    period = next((p for p in found if p.key == key), None)
    live = _live_posts(record)
    existing = next((post for post in live if post.post_key == key), None)
    left_alone = _left_alone(existing) if existing is not None else ""
    if left_alone:
        return left_alone
    if period is None:
        if existing is None:
            return "nothing to do"
        if cadence_live() or _month_has_no_public_run(record, existing):
            # Before the refile the flag holds back only the cadence: a class with no public run left in the
            # post's month (cancelled, unpublished, made private) comes off the calendar as it always did.
            return _take_down(existing, found)
        return "cadence not live yet, left alone"
    if existing is None and not cadence_live():
        # Before the refile, a new post could land beside an import it has not linked yet.
        return "cadence not live yet, not filed"
    if existing is None and _deleted_by_instructor(record, period):
        return "deleted by its instructor, left alone"
    if existing is None and not _guild_wants_posts(period):
        return "its guild has class posts switched off, not filed"
    if existing is None and period.post_on is not None:
        cover = _covering(live, period)
        if cover is not None:
            return f"covered by post {cover.pk}"
    return _draw(record, period, existing)


def _guild_wants_posts(period: Period) -> bool:
    """Whether the guild of the class's own Class Type has its class posts on (#1868), read from the run that leads
    the post. A class under no guild has them; a guild it is only also listed under has no say."""
    guild = period.rows[0][1].category.guild
    return guild is None or guild.makes_class_posts


def _month_has_no_public_run(record: ClassRecord, post: Submission) -> bool:
    """True when ``record`` has no public run starting in the month ``post`` is filed under."""
    month = post.plan_month
    return month is not None and class_post(record, month.year, month.month) is None


def _left_alone(existing: Submission) -> str:
    """Why a refresh never touches this post (#1551 AC4), or ``""``: posted, declined, or imported by hand."""
    from social.models import Submission

    if existing.status == Submission.Status.POSTED:
        return "posted already"
    if existing.status == Submission.Status.DECLINED:
        return "declined, left alone"
    if existing.class_offering_id is None:
        return "imported, left as made"
    return ""


def _take_down(existing: Submission, found: list[Period]) -> str:
    """Take down a post whose period has gone, softly. A scheduled post filed by month before the cadence
    stays while its month still has repeat dates: it covers them (:func:`_covering`)."""
    from social.models import Submission

    repeat_months = {p.month for p in found if p.post_on is not None}
    if existing.status == Submission.Status.SCHEDULED and existing.plan_month in repeat_months:
        return "covers its month, left alone"
    with transaction.atomic():
        refusal = existing.redraw_refusal(existing.status, existing.publish_status)
        if refusal:
            return refusal
        existing.delete_softly()
    return "taken down"


def _handle_of(member: object) -> str | None:
    """The first Instagram handle a member's own contacts clearly give, or None (never guessed)."""
    for contact in member.contacts.all():  # type: ignore[attr-defined]
        handle = contact.instagram_handle
        if handle:
            return str(handle)
    return None


def credit_line(offering: ClassOffering) -> str:
    """The caption's instructors, each named with their @handle when one is on file: "Anjali (@anjali.makes) &
    Glen (@glenforges)" (Morlock, 2026-12-17: "in the copy of each post, always include the ig handle of
    instructors"). One with no handle is named bare, and :func:`handle_problems` keeps that post off the calendar.
    """
    parts = []
    for member in offering.instructor_list:  # type: ignore[attr-defined]
        handle = _handle_of(member)
        name = person(member.public_name)
        parts.append(f"{name} (@{handle})" if handle else name)
    return ", ".join(parts[:-1]) + f" & {parts[-1]}" if len(parts) > 1 else "".join(parts)


def handle_problems(offering: ClassOffering, caption_text: str) -> list[str]:
    """Why a class post's caption does not yet name each instructor's @handle, one line per instructor; empty
    when every one is there. An instructor with no handle on file is a problem too: the post waits until someone
    adds it to their contacts, never posting without it (Morlock, 2026-12-17: "make sure this doesn't happen
    again")."""
    words = {word.strip(".,;:!?()").lower() for word in caption_text.split()}
    problems = []
    for member in offering.instructor_list:  # type: ignore[attr-defined]
        handle = _handle_of(member)
        name = person(member.public_name)
        if handle is None:
            problems.append(f"{name} has no Instagram handle on file")
        elif f"@{handle}".lower() not in words:
            problems.append(f"the caption doesn't name {name} as @{handle}")
    return problems


def instructor_handles(offering: ClassOffering | None) -> list[str]:
    """The Instagram handles of a class's instructors, in listed order, each once (Morlock, 2026-12-16: "make
    sure to tag the person if you have them"). Only a contact that clearly is Instagram counts; an
    instructor without one is left untagged, never guessed (``MemberContact.instagram_handle``)."""
    handles: list[str] = []
    for member in offering.instructor_list if offering is not None else []:  # type: ignore[attr-defined]
        for contact in member.contacts.all():
            handle = contact.instagram_handle
            if handle and handle.lower() not in (h.lower() for h in handles):
                handles.append(handle)
    return handles


def _draw(record: ClassRecord, period: Period, existing: Submission | None) -> str:
    """Render ``period``'s post and file it new, or write it over ``existing``."""
    from social.models import FileSpec, Submission

    post = _build(record, list(period.rows), period.post_on)
    # One picture in the house layout (qc-standards §3.12, class-post-standard.md). There is no framed print
    # to fall back to (Morlock, 2026-12-19: "I no longer want the thing to automatically frame stuff").
    image = post.cover()
    images = [_png(image)]
    slug = re.sub(r"[^a-z0-9]+", "-", post.title.lower()).strip("-") or "class"
    names = [f"{slug}.png"]
    lead = post.lead

    if existing is None:
        member = next(iter(lead.instructor_list), None)  # type: ignore[union-attr]  # the first listed (#780)
        if member is None:
            return "no instructor to file it under"
        try:
            with transaction.atomic():
                submission = Submission.start(
                    member=member,
                    caption=post.caption(),
                    instagram_handles=instructor_handles(lead),
                    files=[FileSpec(name, "image/png", len(body)) for name, body in zip(names, images, strict=True)],
                )
                _write_assets(submission, names, images)
                submission.class_offering = lead
                submission.class_record = record
                submission.plan_kind = Submission.PlanKind.SINGLE
                submission.plan_key = period.key
                submission.plan_month = period.month
                submission.plan_post_on = period.post_on
                submission.plan_first_starts_on, submission.plan_last_starts_on = (
                    post.first_starts_on,
                    post.last_starts_on,
                )
                submission.plan_registration_closes_at = post.registration_closes_at
                submission.save()
        except IntegrityError:
            # Another refresh filed this key a moment ago (the unique class and key): it stands.
            return "filed by another refresh"
        # It waits in the Inbox for the team to look it over (Edit Layout) and press Schedule (Morlock,
        # 2026-12-05); its suggested day and planned boost are already filled in there.
        plan = schedule.replan(submission.suggested_day, post.plan())  # type: ignore[arg-type]
        if schedule.worth_boosting(post.open_seats):
            submission.set_boost(plan.boost_budget_cents, plan.boost_starts_on, plan.boost_ends_on)
        return "filed"

    submission = existing
    try:
        with transaction.atomic():
            refusal = _redraw_in_place(submission, record, period, post, names, images)
    except IntegrityError:
        # A post filed before keys whose key another live post of its class already holds (#1570 review).
        return "another post holds this key"
    if refusal:
        return refusal
    if not schedule.worth_boosting(post.open_seats) and submission.boost_budget_cents:
        submission.set_boost(None, None, None)
        return "updated, boost cleared (full)"
    return "updated"


def _redraw_in_place(
    submission: Submission,
    record: ClassRecord,
    period: Period,
    post: ClassPost,
    names: list[str],
    images: list[bytes],
) -> str:
    """Under the row lock, save the fields a redraw owns, then write the redrawn files; a refusal or ``""``.

    The row goes first, so a key another post holds (IntegrityError) stops the redraw before any file changes.
    A caption someone edited by hand is kept (#1866).
    """
    refusal = submission.redraw_refusal(submission.status, submission.publish_status)
    if refusal:
        return refusal
    # The copy as it stands now, not as it was read before the slides drew: someone may have edited it since.
    submission.refresh_from_db(fields=["caption", "caption_edited", "instagram_handles"])
    if not submission.caption_edited:
        submission.caption = post.caption()
    # The instructors' handles join whatever the team tagged by hand; a redraw never takes a tag away.
    tagged = {h.lower() for h in submission.instagram_handles}
    submission.instagram_handles = [
        *submission.instagram_handles,
        *(h for h in instructor_handles(post.lead) if h.lower() not in tagged),
    ]
    submission.class_record = record  # a post filed before keys gets its class and key on its next redraw
    submission.plan_key = period.key
    submission.plan_month = period.month
    submission.plan_post_on = period.post_on
    submission.plan_first_starts_on, submission.plan_last_starts_on = post.first_starts_on, post.last_starts_on
    submission.plan_registration_closes_at = post.registration_closes_at
    # Only what the redraw owns: a full save would write the status it read back over a post published since.
    submission.save(
        update_fields=[
            "caption",
            "instagram_handles",
            "class_record",
            "plan_key",
            "plan_month",
            "plan_post_on",
            "plan_first_starts_on",
            "plan_last_starts_on",
            "plan_registration_closes_at",
        ]
    )
    _write_assets(submission, names, images)
    if submission.caption_edited and submission.status == submission.Status.SCHEDULED:
        if submission.instructor_handle_problems():
            # Its class has a new instructor since someone wrote the caption: a refresh keeps their words, so the
            # post waits in the Inbox for the @handle, as every class post does (#1866).
            submission.unschedule()
    return ""


def _key_months(record: ClassRecord, today: datetime.date) -> dict[str, datetime.date]:
    """Every key worth filing for ``record`` now, with the month it is filed under: its current periods, and
    the posts of its that are in the Inbox or on the calendar from this month on (one may be due to come down)."""
    from social.models import Submission

    keys = {p.key: p.month for p in periods(record, today) if _current(p, today)}
    first = today.replace(day=1)
    for post in _live_posts(record):
        open_ = post.status in (Submission.Status.INBOX, Submission.Status.SCHEDULED)
        if open_ and post.class_offering_id and post.plan_month is not None and post.plan_month >= first:
            keys.setdefault(post.post_key, post.plan_month)
    return keys


def keys_for(record_id: int) -> list[str]:
    """Every key a refresh of ``record`` files, redraws or takes down, in order."""
    from classes.models import ClassRecord

    record = ClassRecord.objects.filter(pk=record_id).first()
    return sorted(_key_months(record, timezone.localdate())) if record is not None else []


def file_class_post(record_id: int, year: int, month: int) -> str:
    """File, redraw or take down every post of ``record`` filed under ``year``/``month`` (:func:`file_post`);
    one outcome, or each key's outcome joined, or "nothing to do"."""
    from classes.models import ClassRecord

    record = ClassRecord.objects.get(pk=record_id)
    wanted = datetime.date(year, month, 1)
    keys = sorted(key for key, filed in _key_months(record, timezone.localdate()).items() if filed == wanted)
    if not keys:
        return "nothing to do"
    return "; ".join(file_post(record_id, key) for key in keys)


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


# -- The monthly catalog ----------------------------------------------------------------------------


def open_catalog_months() -> set[tuple[int, int]]:
    """Every month from this one on whose catalog is filed and not yet posted or declined.

    ``social.tasks.redraw_every_month`` redraws them all (#1551), because which classes a month holds can change
    without any post of the class naming that month: a run deleted, or moved to another month. Redrawing is also
    what clears a catalog's ``render_error`` once the name that caused it is gone. There are only a few of them.
    """
    from social.models import Submission

    first = timezone.localdate().replace(day=1)
    months = (
        Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG, plan_month__gte=first)
        .exclude(status__in=(Submission.Status.POSTED, Submission.Status.DECLINED))
        .values_list("plan_month", flat=True)
    )
    return {(month.year, month.month) for month in months if month is not None}


def guild_label(offering: object) -> str:
    """The guild as the catalog prints it: "Glass Guild", or "Woodworkers & Art Framers Guilds" for two."""
    categories = [offering.category, *offering.also_listed_under.all()]  # type: ignore[attr-defined]
    names: list[str] = []
    for category in categories:
        guild = getattr(category, "guild", None)
        if guild is not None and guild.name not in names:
            names.append(guild.name)
    if len(names) < 2:
        return names[0] if names else ""
    stems = [re.sub(r"\s+Guild$", "", name) for name in names]
    return " & ".join(stems) + " Guilds"


def catalog_entries(year: int, month: int) -> list[tuple[ClassPost, str, object]]:
    """Every class with a public run starting in the month, each with its guild, in order of first date."""
    from classes.models import ClassOffering, ClassRecord

    record_ids = (
        ClassOffering.objects.filter(
            status=ClassOffering.Status.PUBLISHED,
            is_private=False,
            sessions__starts_at__date__gte=datetime.date(year, month, 1) - datetime.timedelta(days=1),
        )
        .values_list("class_record_id", flat=True)
        .distinct()
    )
    entries = []
    for record in ClassRecord.objects.filter(pk__in=record_ids).select_related("square_photo"):
        post = class_post(record, year, month)
        if post is None:
            continue
        entries.append((post, guild_label(post.lead), post.lead))
    return sorted(entries, key=lambda entry: (entry[0].first_starts_on, entry[0].title))


_MONTHS = ("january", "february", "march", "april", "may", "june",
           "july", "august", "september", "october", "november", "december")  # fmt: skip


# "may" and "march" are ordinary words too ("you may keep your pot"), so they date a title only when written
# capitalised and placed the way a date is: after a dash, or last, or before a day number or "Time(s)".
_DATED_MAY_OR_MARCH = re.compile(r"-\s*(May|March)\b|\b(May|March)(?=\s*$|\s+\d|\s+[Tt]imes?\b)")


def _names_month(title: str, name: str) -> bool:
    if name in ("may", "march"):
        return any(name == (m.group(1) or m.group(2)).lower() for m in _DATED_MAY_OR_MARCH.finditer(title))
    return name in set(re.findall(r"[a-z]+", title.lower()))


def names_past_month(title: str, month: datetime.date) -> bool:
    """True when ``title`` names one of the six months before ``month`` ("Pick Your November Time" in January).

    A flexible class has no dates, so a month in its title is the only thing that dates it, and the catalog
    must not offer one whose month is over. A title naming ``month`` itself, or none, is fine.
    """
    for number, name in enumerate(_MONTHS, start=1):
        if 1 <= (month.month - number) % 12 <= 6 and _names_month(title, name):
            return True
    return False


@dataclass(frozen=True)
class FlexibleEntry:
    """A schedule-with-the-instructor class as the catalog email lists it: one line and its Sign up link."""

    title: str
    who: str
    cost: str
    offering: ClassOffering


def flexible_entries(year: int, month: int) -> tuple[list[FlexibleEntry], list[str]]:
    """Public flexible classes bookable some time in the month, by title; and the titles left out for naming a
    month that has passed (they need renaming or retiring by their owner first, Morlock 2026-12-11)."""
    from classes.models import ClassOffering

    first = datetime.date(year, month, 1)
    last = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    offerings = (
        ClassOffering.objects.public()
        .filter(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        .exclude(flexible_ends_on__lt=first)
        .exclude(flexible_starts_on__gt=last)
        .select_related("class_record", "category")
        .prefetch_related("instructor_rows", "price_options")
        .order_by("title", "pk")
    )
    kept, skipped = [], []
    for offering in offerings:
        if names_past_month(offering.title, first):
            skipped.append(offering.title)
            continue
        kept.append(
            FlexibleEntry(
                title=offering.title,
                who=person(offering.public_instructor_names.strip()).replace(" and ", " & "),
                cost=listed_price(offering),
                offering=offering,
            )
        )
    return kept, skipped


def catalog_caption(month_name: str) -> str:
    return f"{month_name} classes at Past Lives Makerspace. Swipe through them all, then sign up at the link in bio. {BOOK_LINE.split('. ')[1]}"


def file_catalog(year: int, month: int, member: object | None = None) -> str:
    """Build or rebuild the month's catalog carousel; a posted one is left alone, an empty month takes it down.

    A cover whose list cannot fit (``CoverDoesNotFit``) is never drawn: an existing post keeps its last good
    slides, a new one is filed with its inside pages only, and either carries the reason in ``render_error``.
    """
    from social.models import FileSpec, Submission
    from social.render.catalog import CatalogClass, CoverDoesNotFit, cover, pages

    month_start = datetime.date(year, month, 1)
    month_name = month_start.strftime("%B")
    existing = (
        Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG, plan_month=month_start)
        .exclude(status=Submission.Status.DECLINED)
        .first()
    )
    if existing is not None and existing.status == Submission.Status.POSTED:
        return "posted already"
    entries = catalog_entries(year, month)
    if not entries:
        if existing is None:
            return "nothing to do"
        with transaction.atomic():
            refusal = existing.redraw_refusal(existing.status, existing.publish_status)
            if refusal:
                return refusal
            existing.delete_softly()
        return "taken down"

    items = []
    for post, guild, _lead in entries:
        photo = post.photo()
        items.append(
            CatalogClass(
                title=post.title,
                guild=guild,
                first_date=f"{post.first_starts_on:%b} {post.first_starts_on.day}",
                photo=photo,
                focus=post.focus,
                when=when_line(post.runs),
                who=post.who,
                price=f"({post.cost})",
            )
        )
    inside = [_png(image) for image in pages(items)]
    try:
        images, render_error = [_png(cover(month_name, items)), *inside], ""
    except CoverDoesNotFit as problem:
        # Never a cover with text printed over text (#1551): the post says why, and Schedule waits for a fix.
        images, render_error = inside, str(problem)
    names = ([] if render_error else ["book.png"]) + [f"page-{n}.png" for n in range(1, len(inside) + 1)]
    boosted = [post.registration_closes_at for post, _g, _l in entries if schedule.worth_boosting(post.open_seats)]
    last_close = max((c for c in boosted if c is not None), default=None)
    ideal = schedule.catalog_plan(year, month, last_close)

    if existing is not None:
        return _redraw_catalog(existing, names, images, render_error, catalog_caption(month_name), last_close)

    # The first listed instructor of the first class that has one (#780).
    filer = member or next((first for _p, _g, lead in entries for first in lead.instructor_list[:1]), None)  # type: ignore[attr-defined]
    if filer is None:
        return "no member to file it under"
    submission = Submission.start(
        member=filer,  # type: ignore[arg-type]
        caption=catalog_caption(month_name),
        instagram_handles=[],
        files=[FileSpec(name, "image/png", len(body)) for name, body in zip(names, images, strict=True)],
    )
    _write_assets(submission, names, images)
    submission.plan_kind = Submission.PlanKind.CATALOG
    submission.plan_month = month_start
    submission.plan_registration_closes_at = last_close
    submission.render_error = render_error
    submission.save()
    # Like a class post, it waits in the Inbox with its suggested day and planned boost filled in.
    plan = schedule.replan(submission.suggested_day, ideal)  # type: ignore[arg-type]
    submission.set_boost(plan.boost_budget_cents, plan.boost_starts_on, plan.boost_ends_on)
    return "filed"


def _redraw_catalog(
    existing: Submission,
    names: list[str],
    images: list[bytes],
    render_error: str,
    caption_text: str,
    last_close: datetime.datetime | None,
) -> str:
    """Write a filed catalog's new slides in place, unless it was published, is being published or moved
    since it was read (``Submission.redraw_refusal``, #1553). Saves only the fields a redraw owns.

    A cover that did not draw keeps the last good slides and only records why, so the team sees what to fix.
    """
    with transaction.atomic():
        refusal = existing.redraw_refusal(existing.status, existing.publish_status)
        if refusal:
            return refusal
        if render_error:
            existing.render_error = render_error
            existing.save(update_fields=["render_error"])
            return "cover does not fit"
        _write_assets(existing, names, images)
        existing.refresh_from_db(fields=["caption", "caption_edited"])
        if not existing.caption_edited:
            existing.caption = caption_text
        existing.plan_registration_closes_at = last_close
        existing.render_error = ""
        existing.save(update_fields=["caption", "plan_registration_closes_at", "render_error"])
    return "updated"


# -- After the team edits a class's best square photo ------------------------------------------------


def redraw_for_square(record_id: int, key: str) -> str:
    """Redraw the class's post ``key`` now, so the team sees it, and queue its other posts
    (``social.tasks.refresh_class_posts``, safe to run twice). Its catalogs take the new square when next built."""
    from core.tasks import enqueue_on_commit
    from social.tasks import refresh_class_posts

    outcome = file_post(record_id, key)
    enqueue_on_commit(refresh_class_posts, record_id)
    return outcome
