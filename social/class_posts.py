"""A class's Instagram post, built from its own class records (Morlock, 2026-12-05).

The silver step between the class records (bronze: what instructors entered and the portal published)
and the post on the Content Calendar (gold: two rendered slides, a caption, a date and a boost). One post
per class per month, covering every run of it that starts that month, as December's hand-made posts did.

The wording rules are the approved ones from plm/programs/class-catalog (when.py, about.py, caption.py),
read from real sessions instead of the scraped catalog.
"""

from __future__ import annotations

import datetime
import html
import io
import re
from collections.abc import Iterable
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from PIL import Image, ImageOps

from typing import TYPE_CHECKING

from social import schedule
from social.render.slides import ClassSlides

if TYPE_CHECKING:
    from classes.models import ClassOffering, ClassRecord
    from social.models import Submission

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
    """ "3 – 5 PM", "6 – 7:30 PM" or "10 AM – 1 PM": the meridiem once when both ends share it."""
    (start, start_m), (end, end_m) = _clock(starts_at), _clock(ends_at)
    return f"{start} – {end} {end_m}" if start_m == end_m else f"{start} {start_m} – {end} {end_m}"


def _or(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


def _amp(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " & " + parts[-1]


def _gaps(runs: list[Run]) -> set[int]:
    return {(b - a).days for run in runs for a, b in zip(run.days, run.days[1:], strict=False)}


def when_line(runs: list[Run]) -> str:
    """The front's dates line: "2-day class · Dec 5–6 or 19–20", "Wed Dec 16 · 6 – 7:30 PM"."""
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
        ranges = [f"{run.days[0].day}–{run.days[-1].day}" for run in runs]
        dates = f"offered {len(runs)} times in {month}" if many else f"{abbr} " + _or(ranges)
    elif gaps == {7}:
        kind = f"{n}-week series"
        dates = "starts " + _or([f"{run.days[0]:%a} {abbr} {run.days[0].day}" for run in runs])
    else:
        kind = f"{n}-session class"

        def span(days: tuple[datetime.date, ...]) -> str:
            return " & ".join(str(d.day) for d in days) if len(days) == 2 else f"{days[0].day}–{days[-1].day}"

        dates = f"offered {len(runs)} times in {month}" if many else f"{abbr} " + _or([span(run.days) for run in runs])
    return " · ".join(part for part in (kind, dates, time) if part)


def note_dates(runs: list[Run]) -> tuple[str, list[str]]:
    """The back's dates: (label, one line per run), every day spelled out with its weekday."""
    abbr = runs[0].days[0].strftime("%b")

    def line(dates: str, time: str) -> str:
        return f"{dates} · {time}" if time else dates

    n = len(runs[0].days)
    choose = " · choose one" if len(runs) > 1 else ""
    if n == 1:
        lines = [line(f"{run.days[0]:%a} {abbr} {run.days[0].day}", run.time) for run in runs]
        return ("Choose one" if len(runs) > 1 else ""), lines
    word = WORDS.get(n, str(n))
    if _gaps(runs) == {7}:
        lines = [
            line(f"{PLURAL[run.days[0].strftime('%a')]} {abbr} {_amp([str(d.day) for d in run.days])}", run.time)
            for run in runs
        ]
        return f"{word}-week series{choose}", lines
    kind = f"{word}-day class" if _gaps(runs) == {1} else f"{word}-session class"
    return kind + choose, [line(_amp([f"{d:%a} {abbr} {d.day}" for d in run.days]), run.time) for run in runs]


# -- Words ---------------------------------------------------------------------------------------------


def plain_text(description: str) -> str:
    """The description as plain sentences: the editor's HTML and markdown marks dropped, whitespace joined."""
    text = re.sub(r"<(br|/p|/li|/h\d)\s*/?>", " ", description, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[*_#`>]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9“\"'(])", text) if s.strip()]


_WELCOME = re.compile(r"\bno (prior|previous)?\s*\w*\s*experience\b|\bno experience\b", re.I)


def note_text(text: str, limit: int = NOTE_LIMIT) -> str:
    """The class's own words; past ``limit``, whole sentences from the start plus its 'no experience' line."""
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
    """A name typed all lowercase on the class ("dylan") gets capitals; anything else is left as written."""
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


def caption(title: str, about: str, when: str, who: str, cost: str) -> str:
    """Title, the class's full description, when, who and price, then how to book; cut at a sentence to fit."""
    facts = f"{when}\nClass with {who}" + (f" · {cost}" if cost else "")
    tail = f"{facts}\n\n{BOOK_LINE}"
    if not about:
        return f"{title}\n\n{tail}"
    room = CAPTION_LIMIT - len(title) - len(tail) - 4
    if len(about) > room:
        kept = ""
        for sentence in sentences(about):
            if len(f"{kept} {sentence}".strip()) > room:
                break
            kept = f"{kept} {sentence}".strip()
        about = kept
    return f"{title}\n\n{about}\n\n{tail}"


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

    @property
    def first_starts_on(self) -> datetime.date:
        return self.runs[0].days[0]

    @property
    def last_starts_on(self) -> datetime.date:
        return self.runs[-1].days[0]

    def photo(self) -> Image.Image:
        """The photo as it displays, cut to the class's best square when one is set and still fits."""
        with self.photo_field.open("rb") as handle:  # type: ignore[attr-defined]
            photo = Image.open(io.BytesIO(handle.read()))
            photo.load()
        shown: Image.Image = ImageOps.exif_transpose(photo)
        if self.square is not None:
            x, y, side = self.square
            if x + side <= shown.width and y + side <= shown.height:
                return shown.crop((x, y, x + side, y + side))
        return shown

    def slides(self) -> ClassSlides:
        photo = self.photo()
        label, lines = note_dates(self.runs)
        return ClassSlides(
            title=self.title,
            photo=photo,
            focus=self.focus,
            when=when_line(self.runs),
            who=self.who,
            price=self.cost,
            about=note_text(self.about),
            date_label=label,
            date_lines=lines,
        )

    def caption(self) -> str:
        return caption(self.title, self.about, when_line(self.runs), self.who, self.cost)

    def plan(self) -> schedule.PostPlan:
        return schedule.single_class_plan(self.first_starts_on, self.last_starts_on, self.registration_closes_at)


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


def class_post(record: ClassRecord, year: int, month: int) -> ClassPost | None:
    """The post for ``record``'s public runs that start in ``year``/``month``; ``None`` when it has none."""
    from classes.models import ClassOffering

    runs_qs = (
        ClassOffering.objects.filter(class_record=record, status=ClassOffering.Status.PUBLISHED, is_private=False)
        # Everything the post and the catalog read from a run, fetched with it rather than once per class.
        .select_related("category__guild")
        .prefetch_related("sessions", "instructor_rows", "also_listed_under__guild")
        .order_by("pk")
    )
    offerings = []
    for offering in runs_qs:
        sessions = sorted(offering.sessions.all(), key=lambda s: s.starts_at)
        if not sessions:
            continue
        first = timezone.localtime(sessions[0].starts_at).date()
        if (first.year, first.month) == (year, month):
            offerings.append((first, offering, sessions))
    if not offerings:
        return None
    offerings.sort(key=lambda row: row[0])
    runs = []
    for _first, _offering, sessions in offerings:
        times = {time_range(s.starts_at, s.ends_at) for s in sessions}
        days = tuple(timezone.localtime(s.starts_at).date() for s in sessions)
        runs.append(Run(days=days, time=times.pop() if len(times) == 1 else ""))
    lead = offerings[0][1]
    seats = [offering.spots_remaining for _first, offering, _sessions in offerings]
    open_seats = None if any(s is None for s in seats) else sum(s or 0 for s in seats)
    closes = [offering.registration_closes_at for _first, offering, _sessions in offerings]
    photo_field, square = _square_source(record, lead)
    return ClassPost(
        title=post_title(lead.title, (day for run in runs for day in run.days)),
        runs=runs,
        photo_field=photo_field,
        focus=_focus(lead.card_object_position),
        square=square,
        who=person(lead.public_instructor_names).replace(" and ", " & "),
        cost=price(lead.price_cents),
        about=plain_text(lead.description),
        open_seats=open_seats,
        registration_closes_at=None if any(c is None for c in closes) else max(closes),  # type: ignore[type-var]
        lead=lead,
    )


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


def _existing(record: ClassRecord, month_start: datetime.date) -> Submission | None:
    from social.models import Submission

    return (
        Submission.objects.filter(
            plan_kind=Submission.PlanKind.SINGLE, plan_month=month_start, class_offering__class_record=record
        )
        .exclude(status=Submission.Status.DECLINED)
        .first()
    )


def file_class_post(record_id: int, year: int, month: int) -> str:
    """Create, update or take down ``record``'s post for one month; returns what it did, for logs and specs.

    A posted post is left alone: it is already on Instagram, and so is one the auto poster is publishing
    (``Submission.redraw_refusal``); the next refresh redraws it. A redraw writes only the fields it owns. A post with no public runs left that month
    (cancelled, unpublished, moved to another month) comes off the calendar, softly, so it can be restored.
    """
    from classes.models import ClassRecord
    from social.models import FileSpec, Submission
    from social.render.slides import back, front

    record = ClassRecord.objects.get(pk=record_id)
    month_start = datetime.date(year, month, 1)
    post, existing = class_post(record, year, month), _existing(record, month_start)
    if existing is not None and existing.status == Submission.Status.POSTED:  # type: ignore[attr-defined]
        return "posted already"
    if post is None:
        if existing is None:
            return "nothing to do"
        with transaction.atomic():
            refusal = existing.redraw_refusal(existing.status, existing.publish_status)  # type: ignore[attr-defined]
            if refusal:
                return refusal
            existing.delete_softly()  # type: ignore[attr-defined]
        return "taken down"

    slides = post.slides()
    images = [_png(front(slides)), _png(back(slides))]
    slug = re.sub(r"[^a-z0-9]+", "-", post.title.lower()).strip("-") or "class"
    names = [f"{slug}.png", f"{slug}-2.png"]
    ideal = post.plan()
    lead = post.lead

    if existing is None:
        member = lead.instructor or next(iter(lead.instructor_list), None)  # type: ignore[union-attr]
        if member is None:
            return "no instructor to file it under"
        submission = Submission.start(
            member=member,
            caption=post.caption(),
            instagram_handles=[],
            files=[FileSpec(name, "image/png", len(body)) for name, body in zip(names, images, strict=True)],
        )
        _write_assets(submission, names, images)
        submission.class_offering = lead
        submission.plan_kind = Submission.PlanKind.SINGLE
        submission.plan_month = month_start
        submission.plan_first_starts_on, submission.plan_last_starts_on = post.first_starts_on, post.last_starts_on
        submission.plan_registration_closes_at = post.registration_closes_at
        submission.save()
        # It waits in the Inbox for the team to look it over (Edit Layout) and press Schedule (Morlock,
        # 2026-12-05); its suggested day and planned boost are already filled in there.
        day = submission.suggested_day
        plan = schedule.replan(day, ideal)  # type: ignore[arg-type]
        if schedule.worth_boosting(post.open_seats):
            submission.set_boost(plan.boost_budget_cents, plan.boost_starts_on, plan.boost_ends_on)
        return "filed"

    submission = existing
    with transaction.atomic():
        refusal = submission.redraw_refusal(submission.status, submission.publish_status)  # type: ignore[attr-defined]
        if refusal:
            return refusal
        _write_assets(submission, names, images)
        submission.caption = post.caption()  # type: ignore[attr-defined]
        submission.plan_first_starts_on, submission.plan_last_starts_on = post.first_starts_on, post.last_starts_on  # type: ignore[attr-defined]
        submission.plan_registration_closes_at = post.registration_closes_at  # type: ignore[attr-defined]
        # Only what the redraw owns: a full save would write the status it read back over a post published since.
        submission.save(  # type: ignore[attr-defined]
            update_fields=["caption", "plan_first_starts_on", "plan_last_starts_on", "plan_registration_closes_at"]
        )
    if not schedule.worth_boosting(post.open_seats) and submission.boost_budget_cents:  # type: ignore[attr-defined]
        submission.set_boost(None, None, None)  # type: ignore[attr-defined]
        return "updated, boost cleared (full)"
    return "updated"


def months_for(record_id: int) -> set[tuple[int, int]]:
    """Every month the record has a run starting in, plus every month it already has an automatic post for."""
    from classes.models import ClassSession
    from social.models import Submission

    months = {
        (local.year, local.month)
        for local in (
            timezone.localtime(s.starts_at)
            for s in ClassSession.objects.filter(class_offering__class_record_id=record_id)
        )
    }
    months |= {
        (d.year, d.month)
        for d in Submission.objects.filter(
            plan_kind=Submission.PlanKind.SINGLE, class_offering__class_record_id=record_id, plan_month__isnull=False
        ).values_list("plan_month", flat=True)
        if d is not None  # the filter already excludes them; this tells the type checker
    }
    today = timezone.localdate()
    return {(y, m) for y, m in months if (y, m) >= (today.year, today.month)}


# -- The monthly catalog ----------------------------------------------------------------------------


def open_catalog_months() -> set[tuple[int, int]]:
    """Every month from this one on whose catalog is filed and not yet posted or declined.

    A refresh redraws them all (#1551), because which classes a month holds can change without any post of
    the class naming that month: a run deleted, or moved to another month. Redrawing is also what clears a
    catalog's ``render_error`` once the name that caused it is gone. There are only a few of them.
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
        slides = post.slides()
        items.append(
            CatalogClass(
                title=post.title,
                guild=guild,
                first_date=f"{post.first_starts_on:%b} {post.first_starts_on.day}",
                photo=slides.photo,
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

    filer = member or next((lead.instructor for _p, _g, lead in entries if lead.instructor), None)  # type: ignore[attr-defined]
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
        existing.caption = caption_text
        existing.plan_registration_closes_at = last_close
        existing.render_error = ""
        existing.save(update_fields=["caption", "plan_registration_closes_at", "render_error"])
    return "updated"


# -- After the team edits a class's best square photo ------------------------------------------------


def redraw_for_square(record_id: int, month: datetime.date) -> str:
    """Redraw the class's post for ``month`` now, so the team sees it, and queue the rest: its other
    months and every catalog it appears in (``social.tasks.refresh_class_posts``, safe to run twice)."""
    from core.tasks import enqueue_on_commit
    from social.tasks import refresh_class_posts

    outcome = file_class_post(record_id, month.year, month.month)
    enqueue_on_commit(refresh_class_posts, record_id)
    return outcome
