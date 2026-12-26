"""Facility tours (#947): the house rules, each guide's weekly tour hours and days off, and bookings.

Not the in-app guided tours (``core/tours.py``, ``core.models.TourState``): those walk a member
around the portal. These are visits to the building by people curious about Past Lives, booked
on tours.pastlives.space from part 2 on.

Availability is never stored. :mod:`tours.availability` carves each guide's :class:`TourHours`
into tours on demand, so a change to the hours or to :class:`FacilityTourSettings` applies to the
very next read, with no nightly job.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Self
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.formats import date_format

from billing.fields import EncryptedCharField
from core.models import ActivityLine, SiteActivity
from core.threads import ThreadMessage, ThreadPhoto
from hours.follow import FollowsDaysOff, FollowsHours
from membership.models import AdminCapability, Member, OrientationAvailability

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

    from django.contrib.auth.models import User

#: The most seats one tour can hold, on the settings page and on every hours row.
MAX_SEATS = 50
#: The farthest ahead visitors can be allowed to book, in days.
MAX_HORIZON_DAYS = 365
#: The longest minimum notice or cancel cutoff, in hours (two weeks).
MAX_NOTICE_HOURS = 336
#: The same two weeks in minutes: the most a guide's own notice may be (#1312).
MAX_NOTICE_MINUTES = MAX_NOTICE_HOURS * 60


def notice_label(minutes: int) -> str:
    """A minimum notice in words (#1312): ``No notice``, ``15 minutes``, ``1 hour``, ``48 hours``, ``1 week``."""
    if minutes == 0:
        return "No notice"
    if minutes % (7 * 24 * 60) == 0:
        weeks = minutes // (7 * 24 * 60)
        return f"{weeks} week{'s' if weeks != 1 else ''}"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


DEFAULT_CLOSED_MESSAGE = "We are not booking tours right now. Please check back soon."
#: Where tours meet, on the booking pages and in every visitor email.
TOUR_ADDRESS = "Past Lives Makerspace, 2808 SE 9th Ave, Portland, OR 97202"
#: Who the Tour Follow Up email also goes to, on the To line beside the guest (#1345, Morlock): Reply All reaches her.
DEFAULT_FOLLOW_UP_ALSO_TO = "sushuma@pastlives.space"

#: Only a no show whose tour ended at or after this moment gets Sorry we missed you! (#1596): the
#: day it shipped, so the No shows marked before (Nov 22) and any older tour marked later get nothing.
MISSED_YOU_SINCE = datetime(2026, 12, 10, tzinfo=ZoneInfo("America/Los_Angeles"))


#: ``datetime.date`` under a name ``TourHours.date`` (the field) does not shadow in the class body.
Day = date


def day_label(day: date) -> str:
    """``Sat, Nov 15``: how a single day reads on the My Hours tab and in its messages."""
    return f"{day:%a, %b} {day.day}"


def _length_label(minutes: int) -> str:
    """``1 hour``, ``45 minutes``: a tour length in the weekly editor's own words (its select's labels)."""
    from hub.forms import _SLOT_DURATION_CHOICES, _duration_choice_label

    labels = dict(_SLOT_DURATION_CHOICES)
    key = str(minutes)
    return labels[key] if key in labels else _duration_choice_label(minutes)


def _clock_label(value: time) -> str:
    """``11:00 AM``, ``12:30 PM``: the half hour selects' own words."""
    from hub.forms import _meeting_time_label  # hub.forms imports models across the apps

    return _meeting_time_label(value.hour, value.minute)


def guide_filter(prefix: str = "") -> Q:
    """Who is offered to visitors, as a ``Q`` on ``Member`` (or on a relation to it through ``prefix``).

    An active member holding Full Tour Guide (#1451): only they have tour hours visitors book on the
    website and the kiosk, a reschedule or hand off can land on, or a trade can go to. Being an admin
    or a superuser no longer counts. A member who loses Full stops being offered at once, with their
    hours kept should it come back.

    Args:
        prefix: the lookup path to the member, ``"guide__"`` from a row that points at one.

    Returns:
        The condition, to filter with ``.distinct()`` since the permission is a join.
    """
    active = Q(**{f"{prefix}status": Member.Status.ACTIVE})
    full = Q(**{f"{prefix}admin_capabilities__capability": AdminCapability.Capability.FULL_TOUR_GUIDE})
    return active & full


def tour_staff_filter(prefix: str = "") -> Q:
    """Everyone who gives tours of any kind, as a ``Q`` on ``Member``: who :func:`guide_filter` meant before #1451.

    An active Limited or Full Tour Guide (Full always brings Limited), or an admin (the actual role, as
    ``hub.view_as.compute_actual_roles`` has it: an active ``fog_role`` admin, or a superuser account).
    Not who visitors are offered; who still hears about a tour's notes, and the Upcoming table's guides.

    Args:
        prefix: the lookup path to the member.

    Returns:
        The condition, to filter with ``.distinct()`` since the permission is a join.
    """
    active = Q(**{f"{prefix}status": Member.Status.ACTIVE})
    holds = Q(**{f"{prefix}admin_capabilities__capability": AdminCapability.Capability.TOUR_GUIDE})
    admin = Q(**{f"{prefix}fog_role": Member.FogRole.ADMIN})
    return (active & (holds | admin)) | Q(**{f"{prefix}user__is_superuser": True})


def tour_guide_filter(prefix: str = "") -> Q:
    """Every Tour Guide of either tier (#1451), as a ``Q`` on ``Member``: an active holder of Limited.

    Full always brings Limited with it, so this is Limited and Full alike, and never an admin who
    holds neither. Who a walk in may pick at the kiosk, and who may press I'm Giving This Tour.

    Args:
        prefix: the lookup path to the member.

    Returns:
        The condition, to filter with ``.distinct()`` since the permission is a join.
    """
    active = Q(**{f"{prefix}status": Member.Status.ACTIVE})
    return active & Q(**{f"{prefix}admin_capabilities__capability": AdminCapability.Capability.TOUR_GUIDE})


class FacilityTourSettings(models.Model):
    """The house rules for facility tours: a singleton (pk 1), edited on the Tours page's Settings tab.

    Named apart from ``hub.forms.TourSettingsForm``, the guided tours' one toggle. Read through
    :meth:`load`, which makes the row with its defaults the first time.
    """

    accepting_bookings = models.BooleanField(
        default=True,
        help_text="Accepting tour bookings. Off, the tours site shows the closed message instead of times.",
    )
    closed_message = models.CharField(
        max_length=300,
        default=DEFAULT_CLOSED_MESSAGE,
        help_text="What visitors read while tour bookings are closed.",
    )
    booking_horizon_days = models.PositiveSmallIntegerField(
        default=30,
        validators=[
            MinValueValidator(1, "Use 1 to 365 days."),
            MaxValueValidator(MAX_HORIZON_DAYS, "Use 1 to 365 days."),
        ],
        help_text="How many days ahead visitors can book. 30 means up to 30 days from today.",
    )
    min_notice_hours = models.PositiveSmallIntegerField(
        default=24,
        validators=[MaxValueValidator(MAX_NOTICE_HOURS, "Use 0 to 336 hours.")],
        help_text=(
            "The default minimum notice (#1312): how many hours before a tour visitors on the website can still "
            "book it, for a guide who has not set their own on My Hours. Never a floor: a guide may pick less or more."
        ),
    )
    cancel_cutoff_hours = models.PositiveSmallIntegerField(
        default=24,
        validators=[MaxValueValidator(MAX_NOTICE_HOURS, "Use 0 to 336 hours.")],
        help_text="How many hours before a tour visitors can still cancel or reschedule it online.",
    )
    default_tour_minutes = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1)],
        help_text="The tour length a new row of tour hours starts with.",
    )
    default_seats = models.PositiveSmallIntegerField(
        default=6,
        validators=[
            MinValueValidator(1, "Use 1 to 50 seats."),
            MaxValueValidator(MAX_SEATS, "Use 1 to 50 seats."),
        ],
        help_text="The seats a new row of tour hours starts with.",
    )
    kiosk_key = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "The front desk kiosk's secret (#950): the lobby screen opens the kiosk link carrying it "
            "once, which keeps a cookie. Blank until an admin creates the link; rotating it locks out "
            "every screen holding the old one."
        ),
    )
    follow_up_after_hours = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(MAX_NOTICE_HOURS, "Use 0 to 336 hours.")],
        help_text=(
            "How many hours after a tour ends the Tour Follow Up email sends itself (#1345). Blank, the default, "
            "is off: only the Past tab's Send Follow Up sends it."
        ),
    )
    follow_up_also_to = models.EmailField(
        blank=True,
        default=DEFAULT_FOLLOW_UP_ALSO_TO,
        help_text=(
            "Who the Tour Follow Up email also goes to, on the To line beside the guest, so their Reply All "
            "reaches them (#1345). Blank sends it to the guest alone."
        ),
    )
    follow_up_auto_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the Tour Follow Up email last started sending itself (#1345): set when the hours go from blank "
            "to a number, cleared when they are blanked. Only tours that end after it are sent, so turning it on "
            "never reaches tours that finished before."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True, help_text="When the settings were last saved.")

    class Meta:
        verbose_name = "Tour Settings"
        verbose_name_plural = "Tour Settings"

    def __str__(self) -> str:
        return "Tour Settings"

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.pk = 1
        self._mark_follow_up_auto_since()
        if FacilityTourSettings.objects.filter(pk=1).exists():
            kwargs.pop("force_insert", None)
            kwargs["force_update"] = True
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> FacilityTourSettings:
        """The one settings row, made with its defaults on first use."""
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj

    def _mark_follow_up_auto_since(self) -> None:
        """Start the automatic follow up's clock when the hours are first set; stop it when they are blanked."""
        if self.follow_up_after_hours is None:
            self.follow_up_auto_since = None
        elif self.follow_up_auto_since is None:
            self.follow_up_auto_since = timezone.now()

    @property
    def follow_up_delay(self) -> timedelta | None:
        """How long after a tour ends its follow up sends itself (#1345), or None while that is off."""
        if self.follow_up_after_hours is None:
            return None
        return timedelta(hours=self.follow_up_after_hours)

    def rotate_kiosk_key(self) -> str:
        """Make a new kiosk key and save it (#950): every screen holding the old one is locked out.

        Returns:
            The new key, for the kiosk link.
        """
        self.kiosk_key = secrets.token_urlsafe(32)
        self.save(update_fields=["kiosk_key", "updated_at"])
        return self.kiosk_key

    @property
    def kiosk_fingerprint(self) -> str:
        """What the kiosk's cookie carries (signed): a digest of the key, never the key itself.

        Empty while no key is set, which no cookie can match.
        """
        if not self.kiosk_key:
            return ""
        return hashlib.sha256(self.kiosk_key.encode()).hexdigest()


class TourHoursQuerySet(models.QuerySet["TourHours"]):
    def offered(self) -> TourHoursQuerySet:
        """Rows whose guide is offered to visitors today (:func:`guide_filter`, Full Tour Guides): the only hours they see.

        The permission join stays in a subquery, so the outer query needs no DISTINCT and can be
        locked with ``select_for_update`` (PostgreSQL refuses FOR UPDATE with DISTINCT).
        """
        return self.filter(guide__in=Member.objects.filter(guide_filter()))

    def weekly(self) -> TourHoursQuerySet:
        """Rows that repeat every week (no ``date``): the Every Week editor's rows."""
        return self.filter(date__isnull=True)

    def dated(self) -> TourHoursQuerySet:
        """Rows for one date each (#1160): the Available On list's rows."""
        return self.filter(date__isnull=False)

    def touching_days(self, first: date, last: date) -> TourHoursQuerySet:
        """Every weekly row, and the dated rows from ``first`` to ``last``: what can yield a tour in that range."""
        return self.filter(Q(date__isnull=True) | Q(date__range=(first, last)))


class TourHours(FollowsHours, models.Model):
    """One window in which a guide gives tours, carved into tours of ``tour_minutes`` each.

    Tuesday 4:00 to 6:00 PM with 60 minute tours is two tours, at 4:00 and 5:00, each with
    ``seats`` places. Two guides' hours may overlap, but one tour runs at a time: the first booking
    claims the time for one guide (#1312, :mod:`tours.availability`). One guide's rows may not
    overlap (My Hours' ``hours.edit.HoursEdit`` refuses it), so a guide and a start time name
    at most one row.

    A row with no ``date`` repeats on ``weekday`` by ``cadence``, counted from ``anchor_date`` the
    way orientation hours count it (#1300: every other week, monthly; weekly by default). A row with
    a ``date`` (#1160) is that one day only; its ``weekday`` is still stored, equal to the date's (a
    check constraint holds the two together), and it is on no cadence.
    """

    class Weekday(models.IntegerChoices):
        MONDAY = 0, "Monday"
        TUESDAY = 1, "Tuesday"
        WEDNESDAY = 2, "Wednesday"
        THURSDAY = 3, "Thursday"
        FRIDAY = 4, "Friday"
        SATURDAY = 5, "Saturday"
        SUNDAY = 6, "Sunday"

    guide = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_hours",
        help_text="The person who gives the tours in this window.",
    )
    hours = models.ForeignKey(
        "hours.Hours",
        null=True,
        blank=True,
        on_delete=models.RESTRICT,
        related_name="tour_hours",
        help_text=(
            "The set of the guide's hours this row offers tours in (#1300). Kept in step by every save; "
            "blank only on a row written before it existed."
        ),
    )
    weekday = models.PositiveSmallIntegerField(
        choices=Weekday.choices,
        help_text="The day of the week these hours recur on (0 is Monday); for dated hours, the date's weekday.",
    )
    date = models.DateField(
        null=True,
        blank=True,
        help_text="The one local day these hours are for (#1160). Blank for hours that repeat.",
    )
    cadence = models.CharField(
        max_length=16,
        choices=OrientationAvailability.Cadence.choices,
        default=OrientationAvailability.Cadence.WEEKLY,
        db_default=OrientationAvailability.Cadence.WEEKLY,
        help_text="How often repeating hours come round (#1300). Every cadence but weekly counts from anchor_date.",
    )
    anchor_date = models.DateField(
        null=True,
        blank=True,
        help_text="The first day repeating hours run, and where every cadence but weekly counts from (#1300).",
    )
    last_of_month = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Month based cadences only: the last of this weekday in the month rather than the start day's place.",
    )
    start_time = models.TimeField(help_text="When the first tour can start, on a half hour mark.")
    end_time = models.TimeField(help_text="When the last tour must be over, on a half hour mark.")
    tour_minutes = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        help_text="How long each tour lasts. The window is cut into back to back tours this long.",
    )
    seats = models.PositiveSmallIntegerField(
        validators=[
            MinValueValidator(1, "Use 1 to 50 seats."),
            MaxValueValidator(MAX_SEATS, "Use 1 to 50 seats."),
        ],
        help_text="How many people fit on each tour in this window.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the row was added.")

    hours_person: ClassVar[str] = "guide"

    objects = TourHoursQuerySet.as_manager()

    class Meta:
        ordering: ClassVar[list[str]] = ["weekday", "start_time"]
        verbose_name = "tour hours"
        verbose_name_plural = "tour hours"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(end_time__gt=models.F("start_time")), name="ck_tourhours_end_after_start"
            ),
            models.CheckConstraint(condition=Q(tour_minutes__gt=0), name="ck_tourhours_minutes_positive"),
            models.CheckConstraint(condition=Q(seats__gt=0), name="ck_tourhours_seats_positive"),
            # Dated hours keep their date's weekday (0 is Monday, ISO counts Monday as 1), so the
            # booking lock's weekday query finds them.
            models.CheckConstraint(
                condition=Q(date__isnull=True) | Q(weekday=models.F("date__iso_week_day") - 1),
                name="ck_tourhours_date_weekday",
            ),
            models.CheckConstraint(
                condition=Q(date__isnull=True) | Q(cadence="weekly", anchor_date__isnull=True, last_of_month=False),
                name="ck_tourhours_dated_no_cadence",
            ),
        ]

    def __str__(self) -> str:
        day = f"{self.date:%a %Y-%m-%d}" if self.date is not None else self.get_weekday_display()
        return f"{self.guide.staff_label}: {day} {self.start_time:%H:%M} to {self.end_time:%H:%M}"

    def clean(self) -> None:
        """Half hour marks and room for at least one tour (the Django admin runs this too)."""
        super().clean()
        errors = OrientationAvailability.repeat_errors(self)
        for field in ("start_time", "end_time"):
            value: time | None = getattr(self, field)
            if value is not None and (value.minute % 30 or value.second or value.microsecond):
                errors[field] = "Tour hours line up on half hour marks, for example 4:00 or 4:30."
        if self.start_time is not None and self.end_time is not None:
            if self.end_time <= self.start_time:
                errors["end_time"] = "End time must be after the start time."
            elif self.tour_minutes and self.window_minutes < self.tour_minutes:
                errors["tour_minutes"] = "These hours are shorter than one tour."
        if errors:
            raise ValidationError(errors)

    @property
    def window_minutes(self) -> int:
        """The window's length in minutes."""
        return (self.end_time.hour * 60 + self.end_time.minute) - (self.start_time.hour * 60 + self.start_time.minute)

    def overlaps(self, other: TourHours) -> bool:
        """Whether ``other`` can fall on the same day and shares any minute with this window.

        Two repeating rows clash on the same weekday, whatever their cadence (the conservative
        reading orientation hours take); a dated row clashes with a repeating row of its weekday
        and with another dated row of the same date; two different dates never do.
        """
        if self.weekday != other.weekday:
            return False
        if self.date is not None and other.date is not None and self.date != other.date:
            return False
        return self.start_time < other.end_time and other.start_time < self.end_time

    @property
    def posted_order(self) -> tuple[datetime, int]:
        """Which of two guides' hours came first (#1309): breaks a tie for a time nobody has booked (#1312)."""
        return (self.created_at, self.pk)

    def applies_on(self, day: Day) -> bool:
        """Whether this row yields tours on ``day``: its date for dated hours, else its weekday on its cadence.

        The orientation hours' own rule (``OrientationAvailability.falls_on``), so a set of hours
        offering both repeats the same way for each (#1300).
        """
        return OrientationAvailability.falls_on(self, day)

    @property
    def times_label(self) -> str:
        """``11:00 AM to 3:00 PM``."""
        return f"{_clock_label(self.start_time)} to {_clock_label(self.end_time)}"

    @property
    def offer_summary(self) -> str:
        """The tours this window offers: ``1 hour each · 6 seats`` (My Hours' Tours chip, #1300)."""
        seats = f"{self.seats} seat{'' if self.seats == 1 else 's'}"
        return f"{_length_label(self.tour_minutes)} each · {seats}"

    def carve_spans(self, day: Day) -> list[tuple[datetime, datetime]]:
        """The aware local ``(start, end)`` of every tour this window yields on ``day``.

        Steps from ``start_time`` by ``tour_minutes`` on the wall clock while a whole tour still fits
        before ``end_time``, so a daylight saving day never shifts the grid (the rule
        ``OrientationAvailability.carve_spans`` follows). On the two change days the wall clock and
        real time part ways, so each tour is checked in real time: a start the clocks skip (2:00 AM
        on the spring day) is dropped, since it would be the same instant as 3:00; every tour lasts
        exactly ``tour_minutes``, its end counted from its start rather than read off the wall
        (1:00 to 2:00 AM on the fall day is two real hours); and a tour whose real end lands past
        ``end_time`` on the wall is dropped. The caller checks the weekday.
        """
        cursor = datetime.combine(day, self.start_time)
        window_end = datetime.combine(day, self.end_time)
        length = timedelta(minutes=self.tour_minutes)
        spans: list[tuple[datetime, datetime]] = []
        while cursor + length <= window_end:
            # Through UTC throughout: within one zone Python does wall clock arithmetic (aware +
            # timedelta), and astimezone to the same zone returns the value unchanged.
            start_utc = timezone.make_aware(cursor).astimezone(UTC)
            start = timezone.localtime(start_utc)
            end = timezone.localtime(start_utc + length)
            exists = start.replace(tzinfo=None) == cursor
            if exists and timezone.localtime(end).replace(tzinfo=None) <= window_end:
                spans.append((start, end))
            cursor += length
        return spans


class TourDayOffQuerySet(models.QuerySet["TourDayOff"]):
    def upcoming(self) -> TourDayOffQuerySet:
        """Days off that have not ended yet, soonest first: the ones that still change what visitors see."""
        return self.filter(ends_on__gte=timezone.localdate()).order_by("starts_on")

    def touching(self, first: date, last: date) -> TourDayOffQuerySet:
        """Days off that cover any day from ``first`` to ``last`` (both included)."""
        return self.filter(starts_on__lte=last, ends_on__gte=first)


class TourDayOff(FollowsDaysOff, models.Model):
    """A day, or a run of days, a guide is away: their hours offer no tours on any of them.

    Tours already booked on those days stay booked; a guide or an admin moves or cancels them
    (part 3). Deleting the row offers the days again.
    """

    guide = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_days_off",
        help_text="The person who is away.",
    )
    starts_on = models.DateField(help_text="The first local day off.")
    ends_on = models.DateField(help_text="The last local day off. The same as the first for a single day.")
    note = models.CharField(
        max_length=200,
        blank=True,
        default="",
        help_text="Optional: a word on why, for the guide and the admins. Visitors never see it.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the day off was saved.")

    days_off_person: ClassVar[str] = "guide"

    objects = TourDayOffQuerySet.as_manager()

    class Meta:
        ordering: ClassVar[list[str]] = ["starts_on"]
        verbose_name = "tour day off"
        verbose_name_plural = "tour days off"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(ends_on__gte=models.F("starts_on")), name="ck_tourdayoff_ends_after_start"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.guide} off {self.label}"

    @property
    def label(self) -> str:
        """``Tue, Dec 23`` for one day, ``Mon, Dec 22 to Fri, Jan 2`` for a run of days."""
        first = f"{self.starts_on:%a, %b} {self.starts_on.day}"
        if self.ends_on == self.starts_on:
            return first
        return f"{first} to {self.ends_on:%a, %b} {self.ends_on.day}"

    def covers(self, day: date) -> bool:
        """Whether ``day`` is one of these days off."""
        return self.starts_on <= day <= self.ends_on


class TourPriorityHoursQuerySet(models.QuerySet["TourPriorityHours"]):
    def in_week_order(self) -> TourPriorityHoursQuerySet:
        """Every row in week order, then by guide: the Settings tab's list."""
        return self.order_by("weekday", "start_time", "guide__preferred_name", "guide__full_legal_name", "pk")


class TourPriorityHours(models.Model):
    """A window in which one guide comes first for a time nobody has booked (#1393).

    Set by admins on the Tours page's Settings tab. Inside it, a tour of the guide's that lies
    wholly within the window wins a time nobody has booked over the fewest tours rule, whenever
    the guide can give it (their own hours yield it, not busy, not a day off, their notice allows);
    when they cannot, the others fill in as before (:func:`tours.availability._one_per_time`).
    A time already booked with another guide stays theirs. Priority is not hours: a window here
    offers nothing on its own.
    """

    guide = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_priority_hours",
        help_text="The guide who comes first for an unbooked time inside this window.",
    )
    weekday = models.PositiveSmallIntegerField(
        choices=TourHours.Weekday.choices,
        help_text="The day of the week the window recurs on (0 is Monday).",
    )
    start_time = models.TimeField(help_text="When the window opens, local time.")
    end_time = models.TimeField(help_text="When the window closes, local time; a tour must end by then to count.")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When an admin added the window.")

    objects = TourPriorityHoursQuerySet.as_manager()

    class Meta:
        verbose_name = "tour priority hours"
        verbose_name_plural = "tour priority hours"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(end_time__gt=models.F("start_time")), name="ck_tourprio_end_after_start"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.guide} {self.get_weekday_display()} {self.start_time:%H:%M} to {self.end_time:%H:%M}"

    @staticmethod
    def guide_choices() -> dict[int, Member]:
        """Who a row may name, by pk: everyone who gives tours, and anyone a saved row already names. One query."""
        people = Member.objects.filter(guide_filter() | Q(tour_priority_hours__isnull=False)).distinct()
        return {member.pk: member for member in people}

    def holds(self, starts_at: datetime, ends_at: datetime) -> bool:
        """Whether a tour from ``starts_at`` to ``ends_at`` lies wholly inside this window, on the local wall clock."""
        start, end = timezone.localtime(starts_at), timezone.localtime(ends_at)
        return (
            start.weekday() == self.weekday
            and start.date() == end.date()
            and self.start_time <= start.time()
            and end.time() <= self.end_time
        )


#: A request (#1166) must be confirmed this many hours before its tour, or it is handed off (#1409).
CONFIRM_BEFORE_HOURS = 24
#: ... and within this many hours of being made, whichever comes first (#1409).
CONFIRM_WITHIN_HOURS = 48
#: A request's guide always has at least this many hours to answer it (#1592).
ANSWER_WITHIN_HOURS = 24
#: How far ahead the website offers a Confirm First guide's tour nobody confirmed yet (#1592): time to answer, then the 24 hours.
CONFIRM_FIRST_NOTICE_HOURS = ANSWER_WITHIN_HOURS + CONFIRM_BEFORE_HOURS
#: How long a visitor's bookings skip a guide who let their request lapse (#1409).
LAPSE_SKIP_DAYS = 30


class TourGuideSettings(models.Model):
    """One guide's own tour choices (#1166): whether a visitor's booking waits for their Confirm.

    A guide picks Confirm Automatically or Confirm First on My Hours' Confirming Bookings card
    (#1408, back after #1309 took it away); an admin sets anyone's. Who gets a time nobody has
    booked never reads the mode (``tours.availability``). Every guide's own minimum notice lives
    here (#1312, ``min_notice_minutes``), whatever the mode.
    """

    class ConfirmMode(models.TextChoices):
        AUTOMATIC = "automatic", "Confirm Automatically"
        FIRST = "first", "Confirm First"

    #: What each mode means for the guide's next booking, one sentence each: ``summary`` and the card's hints.
    MODE_SUMMARIES: ClassVar[dict[str, str]] = {
        ConfirmMode.AUTOMATIC: "New bookings are confirmed at once, and you are told.",
        ConfirmMode.FIRST: "Each booking waits for you to confirm or decline it.",
    }

    guide = models.OneToOneField(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_guide_settings",
        help_text="The Tour Guide these choices are for.",
    )
    confirm_mode = models.CharField(
        max_length=12,
        choices=ConfirmMode.choices,
        default=ConfirmMode.AUTOMATIC,
        help_text=(
            "Confirm Automatically books a visitor at once. Confirm First holds their seats as a request "
            "until the guide confirms or declines it. The front desk kiosk always books at once."
        ),
    )
    # Read by nothing since #1312 (``min_notice_minutes`` replaced it); kept one release so the release
    # still serving during the deploy reads it (STANDARDS 10), then dropped with a RemoveField.
    min_notice_hours = models.PositiveSmallIntegerField(
        default=48,
        validators=[
            MinValueValidator(
                CONFIRM_BEFORE_HOURS + 1,
                message="More than 24 hours, so there is time to answer before the confirm by time.",
            ),
            MaxValueValidator(336, message="At most 336 hours (two weeks)."),
        ],
        help_text=(
            "Under Confirm First, how far ahead a visitor must book on the website (#1166). Never below Tour "
            "Settings' minimum notice, and over the 24 hours before a tour by which a request must be confirmed."
        ),
    )
    min_notice_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MaxValueValidator(MAX_NOTICE_MINUTES, message="At most two weeks.")],
        help_text=(
            "How many minutes before a tour visitors on the website can still book this guide (#1312; 0 is no "
            "notice). Blank: Tour Settings' default minimum notice. The kiosk and staff ignore it."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True, help_text="When the guide last changed these choices.")

    class Meta:
        verbose_name = "tour guide settings"
        verbose_name_plural = "tour guide settings"

    def __str__(self) -> str:
        return f"{self.guide} ({self.get_confirm_mode_display()})"

    @property
    def summary(self) -> str:
        """What the choice means for the guide's next booking, in one sentence."""
        return self.MODE_SUMMARIES[self.confirm_mode]

    @classmethod
    def notice_minutes_by_guide(cls, guide_ids: Iterable[int], house: FacilityTourSettings) -> dict[int, int]:
        """Each listed guide's minimum notice in minutes (#1312): their own, else Tour Settings' default.

        The default is never a floor: a guide may pick less (15 minutes, or none) or more. One query.
        """
        return cls.website_rules_by_guide(guide_ids, house)[0]

    @classmethod
    def website_rules_by_guide(
        cls, guide_ids: Iterable[int], house: FacilityTourSettings
    ) -> tuple[dict[int, int], frozenset[int]]:
        """What binds website visitors for each listed guide: their notice in minutes
        (:meth:`notice_minutes_by_guide`), and which of them confirm first (#1409). One query.
        """
        listed = list(guide_ids)
        own: dict[int, int] = {}
        first: set[int] = set()
        rows = cls.objects.filter(guide_id__in=listed).values_list("guide_id", "min_notice_minutes", "confirm_mode")
        for guide_id, minutes, mode in rows:
            if minutes is not None:
                own[guide_id] = minutes
            if mode == cls.ConfirmMode.FIRST:
                first.add(guide_id)
        notices = {guide_id: own.get(guide_id, house.min_notice_hours * 60) for guide_id in listed}
        return notices, frozenset(first)

    @classmethod
    def confirm_mode_for(cls, guide: Member) -> str:
        """The guide's :class:`ConfirmMode`: Confirm Automatically when they never chose."""
        mode = cls.objects.filter(guide=guide).values_list("confirm_mode", flat=True).first()
        return mode or cls.ConfirmMode.AUTOMATIC

    @classmethod
    def confirms_first(cls, guide: Member) -> bool:
        """Whether a visitor's booking of this guide's tour waits as a request for their Confirm."""
        return cls.confirm_mode_for(guide) == cls.ConfirmMode.FIRST


def _new_self_serve_token() -> str:
    """The random token in a booking's reschedule and cancel links."""
    return secrets.token_urlsafe(32)


class TourBookingQuerySet(models.QuerySet["TourBooking"]):
    def holding_seats(self) -> TourBookingQuerySet:
        """Bookings that count against a tour's seats: booked, attended, or a request awaiting its guide (#1166)."""
        return self.filter(status__in=TourBooking.HOLDS_SEATS)

    def seats_taken(self, guide: Member, starts_at: datetime) -> int:
        """How many seats one guide's tour at ``starts_at`` already holds."""
        total = self.holding_seats().filter(guide=guide, starts_at=starts_at).aggregate(total=Sum("party_size"))
        return int(total["total"] or 0)

    def upcoming(self, now: datetime) -> TourBookingQuerySet:
        """The Tours page's Upcoming tab (#949): tours not over yet and requests (#1166) still to come, soonest first.

        A tour stays here until it ends (#1885), marked or not, so a guide whose visitor is late finds
        it where they left it. A request nobody answered by its start never became a tour, so it goes then.
        """
        unanswered = Q(status=TourBooking.Status.PENDING, starts_at__lte=now)
        return (
            self.filter(ends_at__gt=now)
            .exclude(status=TourBooking.Status.CANCELLED)
            .exclude(unanswered)
            .order_by("starts_at", "pk")
        )

    def awaiting_guide(self, guide: Member, now: datetime) -> TourBookingQuerySet:
        """Home's Tour Requests Waiting on You (#1213): ``guide``'s own requests still answerable, soonest first.

        A request whose confirm by time has passed is left out even before its hand off task runs,
        so a row never offers an answer :func:`tours.booking.confirm_tour_request` would refuse.
        The SQL twin of :attr:`TourBooking.confirm_by`.
        """
        recent = Q(requested_at__isnull=True) | Q(requested_at__gt=now - timedelta(hours=CONFIRM_WITHIN_HOURS))
        return self.filter(
            recent,
            guide=guide,
            status=TourBooking.Status.PENDING,
            starts_at__gt=now + timedelta(hours=CONFIRM_BEFORE_HOURS),
        ).order_by("starts_at", "pk")

    def booked_on_day(self, day: date) -> TourBookingQuerySet:
        """The kiosk's list (#950): tours still booked that start on the local ``day``, by time then name.

        Cancelled, attended and no show tours never appear, nor any other day's.
        """
        first = timezone.make_aware(datetime.combine(day, time.min))
        after = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))
        return self.filter(status=TourBooking.Status.BOOKED, starts_at__gte=first, starts_at__lt=after).order_by(
            "starts_at", "visitor_name", "pk"
        )

    def past(self, now: datetime) -> TourBookingQuerySet:
        """The Tours page's Past tab (#949): tours that ended and were not cancelled, newest first.

        One under way is still on Upcoming (:meth:`upcoming`) and a cancelled one is on Cancelled
        (:meth:`cancelled`), so every tour is on exactly one tab. Booked ones are waiting to be marked
        attended or no show. A request its guide never answered (#1166) never became a tour, so it is
        left out.
        """
        return (
            self.filter(ends_at__lte=now)
            .exclude(status__in=[TourBooking.Status.CANCELLED, TourBooking.Status.PENDING])
            .order_by("-starts_at", "-pk")
        )

    def cancelled(self) -> TourBookingQuerySet:
        """The Tours page's Cancelled tab (#1885): cancelled, declined and lapsed tours, latest first.

        A guide's copy of a request another guide took (#1255) is left out: that tour went ahead.
        """
        return (
            self.filter(status=TourBooking.Status.CANCELLED)
            .exclude(cancel_reason=TourBooking.CancelReason.TAKEN)
            .order_by(models.F("cancelled_at").desc(nulls_last=True), "-pk")
        )

    def follow_ups_due(self, now: datetime, after: timedelta, since: datetime) -> TourBookingQuerySet:
        """The tours whose Tour Follow Up email sends itself now (#1345): every one owed, caught up.

        A tour whose automatic send failed (``follow_up_failed_at``) is never tried again; a guide sends it by hand.

        Attended or not marked tours, never sent one, whose end plus ``after`` has passed, so a late
        or missed tick sends them on the next, and none goes before its time. Only tours that ended
        at or after ``since`` (when automatic sending was turned on), so turning it on never
        reaches tours that finished before. A tour with no email (a walk in who gave a phone, #1451) never.
        """
        return self.exclude(visitor_email="").filter(
            status__in=TourBooking.FOLLOW_UP_STATUSES,
            follow_up_sent_at__isnull=True,
            follow_up_failed_at__isnull=True,
            ends_at__lte=now - after,
            ends_at__gte=since,
        )


#: How the guide reads each booking question (feedback request #32): ``(label, TourBooking field)``.
GUEST_ANSWER_LABELS = (
    ("Goes by", "visitor_preferred_name"),
    ("Pronouns", "pronouns"),
    ("Found us through", "found_us_through"),
    ("Referred by", "referred_by"),
    ("What brings them here", "guest_notes"),
)


class FoundUs(models.TextChoices):
    """How a visitor learned about Past Lives (feedback request #32), each value its own label.

    Each value is its label, so a booking reads the same in the database, the guide's email and the
    calendar event. SimplyBook's words, except that its friend or family and colleague or coworker
    are one answer, "Someone told me about it!" (Morlock, 2026-11-22): together, the ~1,100 old
    bookings' 90 compare with it.
    """

    GOOGLE_SEARCH = "Google Search", "Google Search"
    GOOGLE_MAPS = "Google Maps", "Google Maps"
    # Morlock, 2026-11-22: friend or family and colleague or coworker are one answer, word of mouth.
    TOLD = "Someone told me about it!", "Someone told me about it!"
    INSTAGRAM = "Instagram", "Instagram"
    FACEBOOK = "Facebook", "Facebook"
    REDDIT = "Reddit", "Reddit"
    ORG = "Another makerspace or community org", "Another makerspace or community org"
    PASSED_BY = "Walked or drove by", "Walked or drove by"
    EVENT = "Attended an event here", "Attended an event here"
    # Morlock, 2026-12-11: RACC's community listings sent 24 visitors Nov 27 to Dec 10; without its own answer
    # their bookings read "Other".
    RACC = "RACC (Regional Arts & Culture Council)", "RACC (Regional Arts & Culture Council)"
    OTHER = "Other", "Other"


class TourBooking(models.Model):
    """One party booked on one guide's tour.

    A tour is a guide and a start time; its seats come from the hours that yield it, and the
    seats taken are the sum of ``party_size`` over its bookings that are booked or attended
    (:meth:`TourBookingQuerySet.seats_taken`). No screen makes one before part 2, which books
    through :func:`tours.availability.open_tour_at` with ``lock=True`` so two visitors racing for
    the last seat cannot both get it.
    """

    class Status(models.TextChoices):
        BOOKED = "booked", "Booked"
        CANCELLED = "cancelled", "Cancelled"
        ATTENDED = "attended", "Attended"
        NO_SHOW = "no_show", "No show"
        PENDING = "pending", "Requested"

    class CancelReason(models.TextChoices):
        """How a cancelled tour came to be cancelled (#1885)."""

        VISITOR = "visitor", "Cancelled by the visitor"
        STAFF = "staff", "Cancelled by a guide or an admin"
        DECLINED = "declined", "Declined by its guide"
        LAPSED = "lapsed", "Lapsed: nobody confirmed it in time"
        TAKEN = "taken", "Taken by another guide"

    class Source(models.TextChoices):
        WEBSITE = "website", "Website"
        KIOSK = "kiosk", "Kiosk"
        WALK_IN = "walk_in", "Walk In"
        ADDED = "added", "Added by a guide"

    #: The line under the guide on a Tours table row (#1451): where the tour came from; nothing for the website.
    SOURCE_NOTES: ClassVar[dict[str, str]] = {
        Source.WEBSITE: "",
        Source.KIOSK: "Booked at the kiosk",
        Source.WALK_IN: "Walked in at the kiosk",
        Source.ADDED: "Added by a guide",
    }

    class TradeKind(models.TextChoices):
        """Which way an open trade between guides runs (#1308)."""

        #: The tour's guide (or an admin) offered it to ``trade_to``, who accepts or declines.
        TRADE = "trade", "Trade"
        #: ``trade_to`` asked to take it; the tour's guide approves or declines.
        TAKE = "take", "Take"

    #: The statuses that take seats on the tour.
    HOLDS_SEATS: ClassVar[tuple[str, ...]] = (Status.BOOKED, Status.ATTENDED, Status.PENDING)
    #: A party its guide already confirmed (#1592): a new visitor on that tour is booked at once, never a request.
    CONFIRMED_PARTY: ClassVar[tuple[str, ...]] = (Status.BOOKED, Status.ATTENDED)
    #: The statuses the Upcoming tab lists and a visitor may still cancel (#1166).
    UPCOMING: ClassVar[tuple[str, ...]] = (Status.BOOKED, Status.PENDING)
    #: The tours that get the Tour Follow Up email (#1345): attended, or started and not marked. Never a no show or a cancel.
    FOLLOW_UP_STATUSES: ClassVar[tuple[str, ...]] = (Status.BOOKED, Status.ATTENDED)
    #: How long after a no show's tour ends the Sorry we missed you! email goes (#1596).
    MISSED_YOU_AFTER: ClassVar[timedelta] = timedelta(hours=24)
    #: A valid tour booking for the Mailchimp series tags (#1396): booked, attended or no show, never pending or cancelled.
    COUNTS_AS_TOUR: ClassVar[tuple[str, ...]] = (Status.BOOKED, Status.ATTENDED, Status.NO_SHOW)

    guide = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_bookings",
        help_text="The guide giving this tour. Empty when nobody is assigned.",
    )
    starts_at = models.DateTimeField(help_text="When the tour starts.")
    ends_at = models.DateTimeField(help_text="When the tour ends.")
    party_size = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(MAX_SEATS)],
        help_text="How many people are coming: the seats this booking takes.",
    )
    visitor_name = models.CharField(max_length=200, help_text="The name the visitor booked under.")
    visitor_email = models.EmailField(
        blank=True,
        help_text=(
            "Where the confirmation, reminder and change emails go. Blank for a walk in who gave a phone "
            "instead (#1451); nothing is emailed then."
        ),
    )
    # A database default as well (STANDARDS 10): the release still serving during the deploy inserts without it.
    visitor_preferred_name = models.CharField(
        max_length=200,
        blank=True,
        default="",
        db_default="",
        help_text="The name the visitor goes by, when they gave one (#1451).",
    )
    visitor_phone = models.CharField(
        max_length=40, blank=True, default="", help_text="Phone number; the booking form requires it since #32."
    )
    # The booking questions SimplyBook asked (feedback request #32), each as the visitor typed or
    # picked it and blank when skipped. The guide sees them through guest_answers, in their email,
    # on the Upcoming row and in the calendar event (#33).
    pronouns = models.CharField(max_length=60, blank=True, default="", help_text="The visitor's pronouns.")
    found_us_through = models.CharField(
        max_length=60,
        blank=True,
        default="",
        choices=FoundUs.choices,
        help_text="How they found Past Lives, in SimplyBook's words so the old bookings compare.",
    )
    referred_by = models.CharField(
        max_length=200, blank=True, default="", help_text="Who here referred them, as they typed it."
    )
    # One open question (Morlock, 2026-11-22: it replaced "most interested in" and "anything else"):
    # what they make and what they hope to find here. Named guest_notes because the calendar event
    # (#33) already showed it by that name.
    guest_notes = models.TextField(
        blank=True,
        default="",
        help_text="What brings them to Past Lives: what they make, and what they hope to find here.",
    )
    # Two boxes on the booking form, both unticked to start (Morlock, reviewing #32): a studio
    # lead for the guide, and a newsletter opt-in (feedback request #35) that subscribes the
    # visitor in Mailchimp (tours.tasks.subscribe_tour_visitor). The opt-in is kept as the record
    # of their consent.
    wants_studio = models.BooleanField(default=False, help_text="They ticked interest in a dedicated studio space.")
    studio_description = models.TextField(
        blank=True, default="", help_text="Their ideal studio and what they'd do with it, asked once they tick the box."
    )
    wants_newsletter = models.BooleanField(default=False, help_text="They asked to join the Past Lives newsletter.")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_bookings",
        help_text="The visitor's account, when they have one.",
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.BOOKED,
        help_text=(
            "Booked, attended and requested (awaiting the guide's Confirm, #1166) take seats; "
            "cancelled and no show do not."
        ),
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who cancelled it. Empty for a visitor cancelling from the email link, or while not cancelled.",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True, help_text="When it was cancelled.")
    cancel_reason = models.CharField(
        max_length=12,
        choices=CancelReason.choices,
        blank=True,
        default="",
        db_default="",
        help_text="How it came to be cancelled (#1885). Empty while not cancelled, or when an old cancel left no record.",
    )
    self_serve_token = models.CharField(
        max_length=64,
        unique=True,
        default=_new_self_serve_token,
        help_text="The random token in the visitor's reschedule and cancel links.",
    )
    sequence = models.PositiveIntegerField(
        default=0,
        help_text=(
            "The calendar invite's SEQUENCE: raised on every move and cancel, so the visitor's "
            "calendar replaces the copy it holds (the UID never changes)."
        ),
    )
    source = models.CharField(
        max_length=12,
        choices=Source.choices,
        default=Source.WEBSITE,
        help_text=(
            "How it was booked: on the tours website, at the front desk kiosk (#950), walking in at the kiosk "
            "without a booking, or added by a guide (#1451)."
        ),
    )
    checked_in_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the visitor checked in at the front desk kiosk (#950). Apart from attended: only "
            "the guide marks that."
        ),
    )
    request_group = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "Set on the rows of one No preference request (#1255): one pending row per guide offering that "
            "time, the first guide to confirm gets it. Cleared on the row a guide confirms."
        ),
    )
    # --- Ask the visitor first (#1283) ---------------------------------------------------------
    proposed_guide = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_times_offered",
        help_text=(
            "Whose tour a guide or admin asked to move this booking to (#1283), awaiting the visitor's "
            "answer. Empty when no proposal is open."
        ),
    )
    proposed_starts_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The new start a guide or admin asked the visitor to accept (#1283). Empty when none is open.",
    )
    proposed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the open proposal was made. Its Accept and Keep links carry it, so a replaced "
            "proposal's links say it is no longer open."
        ),
    )
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_times_proposed",
        help_text="The guide or admin who proposed the open new time; they hear the visitor's answer.",
    )
    # --- A trade between guides (#1308) --------------------------------------------------------
    trade_to = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_trades_offered",
        help_text=(
            "The guide this tour would go to under the open trade (#1308): the one offered it, or the one who "
            "asked to take it. Empty when no trade is open."
        ),
    )
    trade_kind = models.CharField(
        max_length=8,
        choices=TradeKind.choices,
        blank=True,
        help_text="Whether the open trade was offered by the tour's guide or asked for by another guide (#1308).",
    )
    trade_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_trades_made",
        help_text="Who made the open trade offer or ask (#1308); they hear the answer.",
    )
    trade_note = models.TextField(
        blank=True,
        help_text="The optional note sent with the open trade (#1308), shown to the guide who answers it.",
    )
    trade_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the open trade was made (#1308). Its Accept, Decline and Withdraw buttons carry it, so a "
            "replaced or withdrawn trade cannot be answered."
        ),
    )
    notes_moved_to = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=(
            "Set on a No preference request's row (#1255) whose notes moved to another row of it when the "
            "request resolved (#1274): its Notes open, and new notes land on, that row."
        ),
    )
    # --- The Tour Follow Up email (#1345) ------------------------------------------------------
    follow_up_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the Tour Follow Up email last went to the visitor (#1345). Empty until it is sent.",
    )
    follow_up_sent_by = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="tour_follow_ups_sent",
        help_text=(
            "The guide or admin who last sent the Tour Follow Up email from the Past tab (#1345). Empty when it "
            "sent itself."
        ),
    )
    follow_up_automatic = models.BooleanField(
        default=False,
        help_text="Whether the last Tour Follow Up email sent itself, the hours after the tour Tour Settings set (#1345).",
    )
    follow_up_failed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the automatic Tour Follow Up send failed (#1345). The job tries once and never again; the Past "
            "row asks a guide to send it by hand, and a send that lands clears this."
        ),
    )
    missed_you_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the Sorry we missed you! email went to this visitor, marked No show (#1596). Empty until it is "
            "sent; it goes once."
        ),
    )
    requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the visitor's request was made (#1409): its guide has 48 hours from then, and at most until 24 "
            "hours before the tour, to answer. Empty for a booking that was never a request."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When it was booked.")

    objects = TourBookingQuerySet.as_manager()

    #: The columns one proposal lives in (#1283), saved together.
    PROPOSAL_FIELDS: ClassVar[tuple[str, ...]] = ("proposed_guide", "proposed_starts_at", "proposed_at", "proposed_by")
    #: The columns one trade between guides lives in (#1308), saved together.
    TRADE_FIELDS: ClassVar[tuple[str, ...]] = ("trade_to", "trade_kind", "trade_by", "trade_note", "trade_at")

    #: The first names of the other guides a shared request (#1255) also went to, for the Upcoming row;
    #: filled by :meth:`attach_shared_with`, never stored.
    shared_with: tuple[str, ...] = ()

    class Meta:
        ordering: ClassVar[list[str]] = ["starts_at"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["guide", "starts_at"],
                condition=Q(status__in=["booked", "attended", "pending"]),
                name="ix_tourbooking_seats",
            ),
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=Q(ends_at__gt=models.F("starts_at")), name="ck_tourbooking_end_after_start"
            ),
            models.CheckConstraint(condition=Q(party_size__gt=0), name="ck_tourbooking_party_positive"),
        ]

    def __str__(self) -> str:
        return f"{self.visitor_name} ({self.party_size}) {timezone.localtime(self.starts_at):%Y-%m-%d %H:%M}"

    #: Whether the booking counted as a tour when loaded, and its start if so (``_tour_state``); None
    #: when either field was deferred, so the next save queues the tags sync to be safe.
    _loaded_tour_state: tuple[bool, datetime | None] | None = None

    @classmethod
    def from_db(cls, db: str | None, field_names: Collection[str], values: Collection[Any], **kwargs: Any) -> Self:
        """Remember whether the loaded booking counted as a tour, and when, so ``save`` sees it change (#1396)."""
        booking = super().from_db(db, field_names, values, **kwargs)
        if {"status", "starts_at"} <= booking.__dict__.keys():
            booking._loaded_tour_state = booking._tour_state()
        return booking

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save, then queue the visitor's Mailchimp series tags sync on commit when the booking starts
        or stops counting as a tour, or a counted tour moves (#1396).

        A cancel takes ``has-booked-tour`` and ``start-tour-series`` away when no other tour counts; a
        move changes the day after which the daily job starts the Tour Takers series.
        """
        before = (False, None) if self._state.adding else self._loaded_tour_state
        super().save(*args, **kwargs)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and not {"status", "starts_at"} & set(update_fields):
            return
        after = self._tour_state()
        self._loaded_tour_state = after
        if after != before:
            from core.mailchimp_tags import queue_tag_sync

            queue_tag_sync(self.visitor_email)

    def _tour_state(self) -> tuple[bool, datetime | None]:
        """Whether this booking counts as a tour for the Mailchimp series tags, and its start if it does."""
        counts = self.status in self.COUNTS_AS_TOUR
        return counts, (self.starts_at if counts else None)

    @property
    def confirm_by(self) -> datetime:
        """A request's hand off moment (#1409), in UTC: its guide answers before it, or it goes to another guide.

        The earlier of 48 hours after the request was made and 24 hours before the tour, never before
        the request was made: one made less than 24 hours ahead is handled at once. A row with no
        ``requested_at`` (made before #1409) keeps the 24 hours before the tour alone.
        """
        before_tour = self.starts_at.astimezone(UTC) - timedelta(hours=CONFIRM_BEFORE_HOURS)
        if self.requested_at is None:
            return before_tour
        requested = self.requested_at.astimezone(UTC)
        return max(requested, min(requested + timedelta(hours=CONFIRM_WITHIN_HOURS), before_tour))

    @property
    def is_request(self) -> bool:
        """Whether this is a request still waiting for its guide to confirm or decline it (#1166)."""
        return self.status == self.Status.PENDING

    @property
    def ics_uid(self) -> str:
        """The calendar invite's UID: the same for the booking's whole life, through every move."""
        return f"tour-{self.pk}@pastlives"

    @property
    def visitor_first_name(self) -> str:
        """The first word of the name the visitor booked under, for a greeting."""
        return self.visitor_name.split()[0] if self.visitor_name.strip() else self.visitor_name

    @property
    def visitor_greeting_name(self) -> str:
        """The name the visitor goes by (#1451) when they gave one, else their first name: the kiosk's welcome."""
        return self.visitor_preferred_name.strip() or self.visitor_first_name

    @property
    def offers_follow_up(self) -> bool:
        """Whether a tour's menu offers Send Follow Up (#1345): one that has started, attended or not marked.

        Never one with no email (#1451: a walk in who gave a phone): there is nobody to send it to.
        """
        return bool(self.visitor_email) and self.status in self.FOLLOW_UP_STATUSES and self.starts_at <= timezone.now()

    @property
    def offers_reminder(self) -> bool:
        """Whether the Upcoming tab offers Send Reminder (#1722): a booked tour not yet started, with an email."""
        return bool(self.visitor_email) and self.status == self.Status.BOOKED and self.starts_at > timezone.now()

    @property
    def source_note(self) -> str:
        """Where the tour came from, for its row (:attr:`SOURCE_NOTES`); blank for the website."""
        return self.SOURCE_NOTES[self.source]

    def is_still_to_come(self, now: datetime) -> bool:
        """Not started, or a walk in not yet over (#1451): while so, staff may still move, trade or cancel it."""
        return self.starts_at > now or (self.source == self.Source.WALK_IN and self.ends_at > now)

    def can_be_given_by_anyone(self, now: datetime) -> bool:
        """Whether I'm Giving This Tour may claim it (#1451): booked, with no guide, and not yet over."""
        return self.status == self.Status.BOOKED and self.guide_id is None and self.ends_at > now

    @property
    def follow_up_day(self) -> str:
        """The day the follow up last went (#1345), "Nov 24"; blank until it is sent."""
        if self.follow_up_sent_at is None:
            return ""
        return date_format(timezone.localtime(self.follow_up_sent_at), "M j")

    @property
    def follow_up_label(self) -> str:
        """The Past row's line once a follow up went (#1345): "Follow up sent Nov 24 by Dayzie", or "automatically"."""
        if self.follow_up_sent_at is None:
            return ""
        day = self.follow_up_day
        if self.follow_up_automatic:
            return f"Follow up sent automatically {day}"
        if self.follow_up_sent_by is None:
            return f"Follow up sent {day}"
        return f"Follow up sent {day} by {self.follow_up_sent_by.staff_label}"

    @property
    def follow_up_failed_label(self) -> str:
        """The Past row's line after the automatic send failed (#1345): "Follow up failed Nov 24, send it by hand"."""
        if self.follow_up_failed_at is None:
            return ""
        return f"Follow up failed {date_format(timezone.localtime(self.follow_up_failed_at), 'M j')}, send it by hand"

    def record_follow_up(self, sender: Member, at: datetime) -> None:
        """Stamp the follow up ``sender`` just sent from the Past tab (#1345); a send that landed clears a failure."""
        self.follow_up_sent_at = at
        self.follow_up_sent_by = sender
        self.follow_up_automatic = False
        self.follow_up_failed_at = None
        self.save(
            update_fields=["follow_up_sent_at", "follow_up_sent_by", "follow_up_automatic", "follow_up_failed_at"]
        )

    def clear_follow_up_failure(self) -> None:
        """Forget a failed automatic send once a send by hand lands (#1345)."""
        if self.follow_up_failed_at is None:
            return
        self.follow_up_failed_at = None
        self.save(update_fields=["follow_up_failed_at"])

    def fail_follow_up(self, at: datetime) -> None:
        """Hand back the automatic claim made ``at`` and mark it failed (#1345), so the job never retries it.

        Conditional on the claim's own moment, like :meth:`release_follow_up`.
        """
        TourBooking.objects.filter(pk=self.pk, follow_up_sent_at=at).update(
            follow_up_sent_at=None, follow_up_sent_by=None, follow_up_automatic=False, follow_up_failed_at=at
        )
        self.follow_up_sent_at, self.follow_up_sent_by, self.follow_up_automatic = None, None, False
        self.follow_up_failed_at = at

    def claim_follow_up(self, at: datetime, sender: Member | None) -> bool:
        """Take this tour's first follow up (#1345), once: False when one was already sent or claimed.

        One conditional UPDATE on ``follow_up_sent_at IS NULL``, so a double click, a stale page or a
        click racing the tick sends it once. ``sender`` None is the automatic send.
        """
        claimed = TourBooking.objects.filter(pk=self.pk, follow_up_sent_at__isnull=True).update(
            follow_up_sent_at=at, follow_up_sent_by=sender, follow_up_automatic=sender is None
        )
        if claimed:
            self.follow_up_sent_at, self.follow_up_sent_by, self.follow_up_automatic = at, sender, sender is None
        return bool(claimed)

    def release_follow_up(self, at: datetime) -> None:
        """Hand back the claim made ``at`` when its send did not land (#1345), so the row stays unsent.

        Conditional on the claim's own moment, so it never undoes a later send.
        """
        TourBooking.objects.filter(pk=self.pk, follow_up_sent_at=at).update(
            follow_up_sent_at=None, follow_up_sent_by=None, follow_up_automatic=False
        )
        self.follow_up_sent_at, self.follow_up_sent_by, self.follow_up_automatic = None, None, False

    @property
    def missed_you_at(self) -> datetime:
        """When a no show's Sorry we missed you! email is due (#1596): the tour's end plus :attr:`MISSED_YOU_AFTER`."""
        return self.ends_at + self.MISSED_YOU_AFTER

    @property
    def owes_missed_you(self) -> bool:
        """Whether Sorry we missed you! is still owed (#1596): a no show with an email, not yet sent, and new enough.

        Only tours that ended at or after :data:`MISSED_YOU_SINCE`; a walk in with no email gets nothing.
        """
        return (
            self.status == self.Status.NO_SHOW
            and bool(self.visitor_email)
            and self.missed_you_sent_at is None
            and self.ends_at >= MISSED_YOU_SINCE
        )

    def claim_missed_you(self, at: datetime) -> bool:
        """Take this no show's one Sorry we missed you! email (#1596): False when it is not owed any more.

        One conditional UPDATE on :attr:`owes_missed_you`'s terms read from the row, so a second queued
        run, a re-mark or a booking switched back to Attended before the send sends nothing.
        """
        claimed = (
            TourBooking.objects.filter(
                pk=self.pk,
                status=self.Status.NO_SHOW,
                missed_you_sent_at__isnull=True,
                ends_at__gte=MISSED_YOU_SINCE,
            )
            .exclude(visitor_email="")
            .update(missed_you_sent_at=at)
        )
        if claimed:
            self.missed_you_sent_at = at
        return bool(claimed)

    def release_missed_you(self, at: datetime) -> None:
        """Hand back the claim made ``at`` when its send did not land (#1596); never undoes a later send."""
        TourBooking.objects.filter(pk=self.pk, missed_you_sent_at=at).update(missed_you_sent_at=None)
        self.missed_you_sent_at = None

    @property
    def kiosk_name(self) -> str:
        """The name the kiosk lists (#950): first name and last initial, ``Sam R.``, or the one word given."""
        words = self.visitor_name.split()
        if len(words) < 2:
            return self.visitor_name.strip()
        return f"{words[0]} {words[-1][0].upper()}."

    @property
    def guide_first_name(self) -> str:
        """The guide's first name as visitors see it (#1273, the kiosk's pick list and Is This You), or ""."""
        from tours.notify import guide_first_name  # notify imports this module

        return guide_first_name(self.guide)

    @property
    def party_label(self) -> str:
        """``1 person`` or ``3 people``."""
        return "1 person" if self.party_size == 1 else f"{self.party_size} people"

    @property
    def activity_url(self) -> str:
        """The booking's Notes on the Tours page, for the activity log (#1410): the bell's link (:func:`tours.notify.notes_url`).

        ``?notes=<pk>`` opens the Notes modal, which shows the booking's visitor, time, guide and
        status, for any booking whatever its status, age or page, so one past the first page still opens.
        """
        from tours.notify import notes_url  # notify imports this module

        return notes_url(self)

    @property
    def activity_log_name(self) -> str:
        """Who a row with no actor names (#1410): the visitor, by the name they booked under."""
        return self.visitor_name

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line for a row about this tour (#1410): the visitor, the guide, and when.

        "Tour confirmed: Sam Rivera with Gina Guide, Tue, Jan 8 at 4:00 PM"; a move names the old
        time and the new. A row with no actor is the visitor's own doing (booked, cancelled or moved
        from their link), so the feed names them beside it; a job's doing (a lapse) names nobody.
        """
        return self._activity_line(activity, lambda guide: guide.staff_label)

    def describe_activity_log(self, activity: SiteActivity) -> ActivityLine:
        """:meth:`describe_activity` for the Discord activity log: the guide by preferred name only (#1410)."""
        return self._activity_line(activity, lambda guide: guide.activity_log_name)

    def _activity_line(self, activity: SiteActivity, name_of: Callable[[Member], str]) -> ActivityLine:
        """The line for a row about this tour, naming its guide with ``name_of``."""
        from tours.notify import short_when  # notify imports this module

        guide = name_of(self.guide) if self.guide is not None else "no guide"
        when = short_when(self.starts_at)
        if previous := activity.payload.get("previous_starts_at"):
            when = f"from {short_when(datetime.fromisoformat(previous))} to {when}"
        visitor_acted = activity.actor_id is None and not activity.is_automatic
        return ActivityLine(
            headline=f"{activity.get_kind_display()}: {self.visitor_name} with {guide}, {when}",
            actor_name=self.visitor_name if visitor_acted else "",
        )

    @property
    def guest_answers(self) -> list[tuple[str, str]]:
        """The booking questions answered (feedback request #32), as ``(label, answer)`` in order,
        for the guide's email and the Upcoming row; a skipped question is left out, and a ticked
        studio box reads "Interested in a studio: Yes"."""
        answers = [(label, str(getattr(self, name)).strip()) for label, name in GUEST_ANSWER_LABELS]
        if self.wants_studio:
            answers.append(("Interested in a studio", "Yes"))
            answers.append(("Ideal studio", self.studio_description.strip()))
        return [(label, answer) for label, answer in answers if answer]

    @property
    def visitor_phone_href(self) -> str:
        """The phone number as a ``tel:`` link wants it: digits, and a leading plus when typed."""
        digits = "".join(char for char in self.visitor_phone if char.isdigit())
        return f"+{digits}" if self.visitor_phone.strip().startswith("+") else digits

    def cancel(self, reason: str, *, at: datetime, by: User | None = None, raises_sequence: bool = True) -> None:
        """Cancel and save this row, already locked by the caller, recording why (#1885), when and who.

        ``raises_sequence`` is False only for a row whose visitor holds no invite to retract.
        """
        self.status = self.Status.CANCELLED
        self.cancel_reason = reason
        self.cancelled_at = at
        self.cancelled_by = by
        fields = ["status", "cancel_reason", "cancelled_at", "cancelled_by"]
        if raises_sequence:
            self.sequence += 1
            fields.append("sequence")
        self.save(update_fields=fields)

    @property
    def cancelled_pill(self) -> str:
        """The Cancelled tab's status (#1885): Declined, Lapsed or Cancelled."""
        if self.cancel_reason == self.CancelReason.DECLINED:
            return "Declined"
        return "Lapsed" if self.cancel_reason == self.CancelReason.LAPSED else "Cancelled"

    @property
    def cancelled_label(self) -> str:
        """The Cancelled tab's line (#1885): "By the visitor, Dec 10, 3:12 PM"; the time alone when nothing says who."""
        parts = []
        if self.cancel_reason == self.CancelReason.VISITOR:
            parts.append("By the visitor")
        elif self.cancel_reason == self.CancelReason.LAPSED:
            parts.append("Nobody confirmed it in time")
        elif self.cancelled_by is not None:
            member = getattr(self.cancelled_by, "member", None)
            parts.append(f"By {member.staff_label if member is not None else 'an admin'}")
        if self.cancelled_at is not None:
            parts.append(date_format(timezone.localtime(self.cancelled_at), "M j, g:i A"))
        return ", ".join(parts)

    def staff_refusal(self, now: datetime) -> str:
        """Why a Tour Guide or an admin may not move or cancel this tour (#949), or "" when they may.

        ``"cancelled"``, or ``"past"`` once it is no longer still to come (:meth:`is_still_to_come`: a
        walk in, #1451, until it ends) or has been marked. No cancel cutoff binds staff.
        """
        if self.status == self.Status.CANCELLED:
            return "cancelled"
        if self.status != self.Status.BOOKED or not self.is_still_to_come(now):
            return "past"
        return ""

    @property
    def is_shared_request(self) -> bool:
        """Whether this row belongs to a No preference request (#1255); the row a guide confirms leaves it."""
        return self.request_group is not None

    def was_taken_by_another_guide(self) -> bool:
        """Whether another guide confirmed this shared request first (#1255): their Confirm cancelled this row."""
        return (
            self.is_shared_request
            and self.status == self.Status.CANCELLED
            and self.cancelled_by_id is not None
            and (self.guide is None or self.cancelled_by_id != self.guide.user_id)
        )

    def take_visitor_link_from(self, other: TourBooking) -> None:
        """Move ``other``'s self serve token (the link in the visitor's emails) onto this row (#1255).

        ``other`` gets a fresh token nobody holds. Both rows are saved; call it under the group's lock.
        """
        token = other.self_serve_token
        other.self_serve_token = _new_self_serve_token()
        other.save(update_fields=["self_serve_token"])
        self.self_serve_token = token
        self.save(update_fields=["self_serve_token"])

    @classmethod
    def attach_shared_with(cls, bookings: list[TourBooking]) -> None:
        """Fill each shared request's :attr:`shared_with` with the other pending guides' first names, in one query."""
        from tours.notify import guide_first_name

        groups = {booking.request_group for booking in bookings if booking.is_shared_request}
        if not groups:
            return
        rows = cls.objects.filter(request_group__in=groups, status=cls.Status.PENDING).select_related("guide")
        by_group: dict[Any, list[TourBooking]] = {}
        for row in rows.order_by("pk"):
            by_group.setdefault(row.request_group, []).append(row)
        for booking in bookings:
            if booking.is_shared_request:
                booking.shared_with = tuple(
                    guide_first_name(row.guide)
                    for row in by_group.get(booking.request_group, [])
                    if row.pk != booking.pk
                )

    @property
    def has_open_proposal(self) -> bool:
        """Whether a new time a guide or admin proposed (#1283) waits on the visitor's answer."""
        return self.proposed_at is not None

    @property
    def proposal_key(self) -> str:
        """The open proposal's identity in its Accept and Keep links (#1283), or "" when none is open.

        Microseconds since the epoch of ``proposed_at``, so a link drawn for one proposal never
        matches the one that replaced it.
        """
        if self.proposed_at is None:
            return ""
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        return str((self.proposed_at - epoch) // timedelta(microseconds=1))

    def propose_time(self, guide: Member, starts_at: datetime, *, proposed_by: User, now: datetime) -> None:
        """Record ``guide``'s tour at ``starts_at`` as the new time to ask the visitor about, replacing any open one."""
        self.proposed_guide = guide
        self.proposed_starts_at = starts_at
        self.proposed_at = now
        self.proposed_by = proposed_by
        self.save(update_fields=list(self.PROPOSAL_FIELDS))

    def drop_proposal(self) -> None:
        """Forget the open proposal in memory; the caller saves :attr:`PROPOSAL_FIELDS`."""
        self.proposed_guide = None
        self.proposed_starts_at = None
        self.proposed_at = None
        self.proposed_by = None

    def clear_proposal(self) -> None:
        """The visitor kept their time, or the proposed time can no longer be had: drop the proposal."""
        self.drop_proposal()
        self.save(update_fields=list(self.PROPOSAL_FIELDS))

    def proposal_refusal(self, proposal: str, now: datetime) -> str:
        """Why an Accept or Keep drawn for ``proposal`` may not act on this booking (#1283), or "" when it may.

        ``"already"`` when the booking is no longer booked or has started, ``"stale"`` when that
        proposal was answered or replaced (or none was named, or its guide is gone), ``"passed"`` when the proposed time
        has come and gone. No cancel cutoff: the guide asked, so the visitor may answer up to the tour.
        """
        if self.status != self.Status.BOOKED or self.starts_at <= now:
            return "already"
        if not proposal or proposal != self.proposal_key or self.proposed_guide_id is None:
            # No proposed guide left (their member record was deleted) is a proposal nobody can give.
            return "stale"
        if self.proposed_starts_at is None or self.proposed_starts_at <= now:
            return "passed"
        return ""

    @property
    def has_open_trade(self) -> bool:
        """Whether a trade between guides (#1308) waits on an answer."""
        return self.trade_at is not None

    @property
    def is_take(self) -> bool:
        """Whether the open trade is another guide asking to take this tour (#1308), not an offer."""
        return self.trade_kind == self.TradeKind.TAKE

    @property
    def trade_key(self) -> str:
        """The open trade's identity on its buttons (#1308), or "" when none is open; like :attr:`proposal_key`."""
        if self.trade_at is None:
            return ""
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        return str((self.trade_at - epoch) // timedelta(microseconds=1))

    @property
    def trade_answerer_id(self) -> int | None:
        """The member who accepts or declines the open trade (#1308): the guide offered it, or for a take the tour's guide."""
        return self.guide_id if self.is_take else self.trade_to_id

    @property
    def trade_asker_id(self) -> int | None:
        """The member who may withdraw the open trade (#1308): the tour's guide, or for a take the guide who asked."""
        return self.trade_to_id if self.is_take else self.guide_id

    def open_trade(self, to: Member, kind: str, *, by: User, note: str, now: datetime) -> None:
        """Record a trade of this tour to ``to`` (#1308), replacing any open one; the guide does not change yet."""
        self.trade_to = to
        self.trade_kind = kind
        self.trade_by = by
        self.trade_note = note
        self.trade_at = now
        self.save(update_fields=list(self.TRADE_FIELDS))

    def drop_trade(self) -> None:
        """Forget the open trade in memory; the caller saves :attr:`TRADE_FIELDS`."""
        self.trade_to = None
        self.trade_kind = ""
        self.trade_by = None
        self.trade_note = ""
        self.trade_at = None

    def trade_refusal(self, key: str, now: datetime) -> str:
        """Why an answer or a withdraw drawn for the trade ``key`` may not act (#1308), or "" when it may.

        ``"cancelled"`` or ``"past"`` (:meth:`staff_refusal`: the tour was cancelled, or started, which
        lapses any open trade), else ``"withdrawn"`` when that trade is no longer the open one: answered,
        withdrawn, replaced, or dropped when the tour moved to another time.
        """
        reason = self.staff_refusal(now)
        if reason:
            return reason
        if not key or key != self.trade_key or self.trade_to_id is None:
            return "withdrawn"
        return ""

    def table_url_name(self, now: datetime) -> str:
        """Which Tours table lists this booking (#1274): Cancelled, else Upcoming until it ends and Past after (#1885)."""
        if self.status == self.Status.CANCELLED:
            return "tours:cancelled"
        return "tours:upcoming" if self.ends_at > now else "tours:past"

    @property
    def note_target(self) -> TourBooking:
        """The booking whose Notes this row shows and takes (#1274): itself, or where its notes moved.

        :func:`tours.booking.gather_notes` points every other row of a resolved No preference
        request straight at the surviving row, so this is never more than one step.
        """
        return self.notes_moved_to if self.notes_moved_to is not None else self

    def note_thread(self) -> models.QuerySet[TourBookingNote]:
        """This booking's notes (#1274), oldest first; a No preference request's (#1255) are every row's.

        While a request is shared each guide's row is one copy of one visitor's request, so its
        Notes are one conversation; :func:`tours.booking.gather_notes` moves them onto the row
        that survives when the request resolves, and a row whose notes moved reads that row's.
        """
        target = self.note_target
        if target.request_group is not None:
            return TourBookingNote.objects.filter(booking__request_group=target.request_group)
        return TourBookingNote.objects.filter(booking=target)

    @property
    def may_email_visitor(self) -> bool:
        """Whether a note on this row may be emailed to the visitor (#1274).

        Not on a cancelled booking, and not while a No preference request is shared: its rows
        hide the guide's name from the visitor, and only one of them holds the visitor's link.
        """
        return self.status != self.Status.CANCELLED and not self.is_shared_request

    def self_serve_refusal(self, now: datetime) -> str:
        """Why the visitor may not reschedule or cancel this tour from the email links, or "" when they may.

        ``"cancelled"`` for a cancelled tour and ``"past"`` for one that has started or been marked
        attended or no show. No cutoff (#1739): a tour is free, so a change up to its start only
        frees the guide. Checked on the GET that shows a page and again on the POST that acts, so a
        forged POST is refused the same way. A request (#1166) may be cancelled like a booking; only
        Reschedule waits for a No preference request's guide to confirm it
        (:func:`tours.booking.reschedule_tour`).
        """
        if self.status == self.Status.CANCELLED:
            return "cancelled"
        if self.status not in self.UPCOMING or self.starts_at <= now:
            return "past"
        return ""


# --- Google Calendar per guide (#951) -----------------------------------------------------------


class TourLapseQuerySet(models.QuerySet["TourLapse"]):
    def guides_to_skip(self, email: str, now: datetime) -> frozenset[int]:
        """The guides who let a request by ``email`` lapse in the last 30 days (#1409); empty for a blank email."""
        address = normalize_visitor_email(email)
        if not address:
            return frozenset()
        since = now - timedelta(days=LAPSE_SKIP_DAYS)
        return frozenset(self.filter(visitor_email=address, lapsed_at__gt=since).values_list("guide_id", flat=True))


def normalize_visitor_email(email: str) -> str:
    """A visitor's email as :class:`TourLapse` keys it: trimmed and lower case."""
    return email.strip().lower()


class TourLapse(models.Model):
    """A guide let a visitor's request pass its hand off moment unanswered (#1409).

    For 30 days from ``lapsed_at`` a booking by that email, on the website or at the kiosk, never
    lands with that guide (:meth:`TourLapseQuerySet.guides_to_skip`, read by
    :func:`tours.booking.book_tour` and a visitor's reschedule): a time only they hold is not
    offered, and a time another guide can give goes to the other guide. Nobody else's bookings
    are touched. One row per email and guide; a later lapse moves ``lapsed_at`` on.
    """

    visitor_email = models.EmailField(
        max_length=254, help_text="The visitor's email, trimmed and lower case, as their request carried it."
    )
    guide = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_lapses",
        help_text="The guide who did not answer the request in time.",
    )
    lapsed_at = models.DateTimeField(help_text="The request's hand off moment; the skip lasts 30 days from it.")

    objects = TourLapseQuerySet.as_manager()

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["visitor_email", "guide"], name="uq_tourlapse_email_guide"),
        ]

    def __str__(self) -> str:
        return f"{self.visitor_email} skips {self.guide} from {timezone.localtime(self.lapsed_at):%Y-%m-%d}"

    @classmethod
    def record(cls, booking: TourBooking, at: datetime) -> None:
        """Remember that ``booking``'s guide let its request lapse at ``at``; nothing for a request with no guide.

        Rows past their 30 days skip nobody, so each write deletes them: no job of their own. Lapses
        come a handful a month, so the table stays small without one.
        """
        if booking.guide_id is None:
            return
        cls.objects.filter(lapsed_at__lte=at - timedelta(days=LAPSE_SKIP_DAYS)).delete()
        cls.objects.update_or_create(
            visitor_email=normalize_visitor_email(booking.visitor_email),
            guide_id=booking.guide_id,
            defaults={"lapsed_at": at},
        )


class TourCalendarConnectionQuerySet(models.QuerySet["TourCalendarConnection"]):
    def healthy(self) -> TourCalendarConnectionQuerySet:
        """Connections Google still answers for: the only ones whose busy times hide tours."""
        return self.filter(status=TourCalendarConnection.Status.CONNECTED)


class TourCalendarConnection(models.Model):
    """A Tour Guide's Google Calendar (#951): tours they give are written to it, and the times it shows
    them busy are not offered to visitors.

    One per guide, made by the Connect Google Calendar flow on the My Hours tab (per user OAuth with
    offline access). The tokens are encrypted at rest with the same Fernet key as the Stripe secrets
    (``billing.fields.EncryptedCharField``, ``STRIPE_FIELD_ENCRYPTION_KEY``). Disconnect revokes the
    token at Google and deletes the row. When Google stops accepting the token (revoked, expired) the
    row turns ``broken``: its tokens are cleared, the guide is emailed once, and their hours offer as
    if unconnected until they reconnect.
    """

    class Status(models.TextChoices):
        CONNECTED = "connected", "Connected"
        BROKEN = "broken", "Needs reconnecting"

    guide = models.OneToOneField(
        Member,
        on_delete=models.CASCADE,
        related_name="tour_calendar",
        help_text="The Tour Guide whose Google Calendar this is.",
    )
    google_email = models.CharField(
        max_length=254, blank=True, default="", help_text="The Google account connected (its main calendar's id)."
    )
    refresh_token = EncryptedCharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Google's long lived token, encrypted at rest. Cleared when the connection breaks.",
    )
    access_token = EncryptedCharField(
        max_length=4096,
        blank=True,
        default="",
        help_text="Google's short lived token (about an hour), encrypted at rest, reused until it expires.",
    )
    access_token_expires_at = models.DateTimeField(
        null=True, blank=True, help_text="When the access token stops working."
    )
    calendar_id = models.CharField(
        max_length=255,
        default="primary",
        help_text="The calendar tours are written to: the guide's main calendar unless they picked another.",
    )
    calendars = models.JSONField(
        default=list,
        blank=True,
        help_text='The calendars the guide owns, for the picker: [{"id", "name", "primary"}]. Refreshed by the sync job.',
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.CONNECTED,
        help_text="Connected, or needs reconnecting once Google stopped accepting the token.",
    )
    broken_at = models.DateTimeField(null=True, blank=True, help_text="When Google stopped accepting the token.")
    broken_reason = models.CharField(
        max_length=300, blank=True, default="", help_text="What Google said when it stopped accepting the token."
    )
    busy_spans = models.JSONField(
        default=list,
        blank=True,
        help_text='The busy times read from Google over the booking horizon, as UTC ISO pairs [["start", "end"], ...].',
    )
    busy_checked_at = models.DateTimeField(
        null=True, blank=True, help_text="When the busy times were last read from Google."
    )
    connected_at = models.DateTimeField(default=timezone.now, help_text="When the guide last connected or reconnected.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When the row last changed.")

    objects = TourCalendarConnectionQuerySet.as_manager()

    class Meta:
        verbose_name = "tour guide Google Calendar"
        verbose_name_plural = "tour guide Google Calendars"

    def __str__(self) -> str:
        return f"{self.guide}: {self.google_email or 'Google Calendar'} ({self.get_status_display()})"

    @property
    def is_broken(self) -> bool:
        """Whether the guide has to reconnect before tours are written or busy times read again."""
        return self.status == self.Status.BROKEN

    def calendar_choices(self) -> list[tuple[str, str]]:
        """The picker's options, main calendar first: its value is ``primary``, the others' their Google id."""
        return [
            ("primary" if calendar.get("primary") else str(calendar["id"]), str(calendar.get("name") or calendar["id"]))
            for calendar in self.calendars
        ]

    @property
    def calendar_label(self) -> str:
        """The chosen calendar's name as the picker shows it, or "the main calendar" before the list is read."""
        names = dict(self.calendar_choices())
        if self.calendar_id in names:
            return names[self.calendar_id]
        return "the main calendar" if self.calendar_id == "primary" else self.calendar_id

    def busy_intervals(self) -> list[tuple[datetime, datetime]]:
        """The cached busy spans as aware UTC pairs, in order."""
        return [(datetime.fromisoformat(start), datetime.fromisoformat(end)) for start, end in self.busy_spans]


class CalendarBusySpan(models.Model):
    """One time a person's Google Calendar shows them busy (#1300): the ``busy_spans`` cache as rows.

    Written beside the JSON cache by every busy read (:func:`tours.calendar_sync.read_busy`), which
    replaces the connection's rows, so a slot query can test busy time in SQL
    (:func:`hours.busy.busy_q`). Read only while the connection is connected and its busy times
    were read since it was connected or a calendar was picked.
    """

    connection = models.ForeignKey(
        TourCalendarConnection,
        on_delete=models.CASCADE,
        related_name="busy_rows",
        help_text="The Google Calendar connection that shows this busy time.",
    )
    starts_at = models.DateTimeField(help_text="When the busy time starts.")
    ends_at = models.DateTimeField(help_text="When the busy time ends.")

    class Meta:
        ordering: ClassVar[list[str]] = ["starts_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=Q(ends_at__gt=models.F("starts_at")), name="ck_busyspan_ends_after_start"),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["connection", "starts_at"], name="ix_busyspan_conn_start"),
        ]

    def __str__(self) -> str:
        return f"{self.connection.guide} busy {self.starts_at:%Y-%m-%d %H:%M} to {self.ends_at:%H:%M}"


class TourCalendarSync(models.Model):
    """Where one booking's event lives on a guide's Google Calendar, and whether it needs writing (#951).

    Made when a booking whose guide has connected a calendar is booked, moved or cancelled
    (``tours.signals.tour_booking_changed``) and when a guide connects or picks another calendar. The
    ``sync_tour_calendars`` job brings every ``due`` row to what the booking says now: an event on the
    current guide's chosen calendar with the current times, or none for a cancelled tour; an event left
    on another guide's calendar (a reassignment) or another calendar is deleted first. A failure
    leaves the row due and waits ``next_attempt_at``; the booking itself never waits on Google.
    """

    booking = models.OneToOneField(
        TourBooking,
        on_delete=models.CASCADE,
        related_name="calendar_sync",
        help_text="The booking whose Google event this tracks.",
    )
    connection = models.ForeignKey(
        TourCalendarConnection,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="synced_events",
        help_text="Whose Google Calendar holds the event now. Empty when none does, or the guide disconnected.",
    )
    calendar_id = models.CharField(max_length=255, blank=True, default="", help_text="The calendar holding the event.")
    event_id = models.CharField(
        max_length=255, blank=True, default="", help_text="The Google event's id, for updates and deletes."
    )
    due = models.BooleanField(default=True, help_text="Google has to be brought up to date with the booking.")
    attempts = models.PositiveSmallIntegerField(default=0, help_text="Failed tries since the last success.")
    next_attempt_at = models.DateTimeField(
        null=True, blank=True, help_text="After a failure: the earliest the job tries again."
    )
    last_error = models.CharField(max_length=300, blank=True, default="", help_text="Why the last try failed.")
    synced_at = models.DateTimeField(null=True, blank=True, help_text="When Google last matched the booking.")
    generation = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Raised every time the booking changes and the row is queued again. The job clears due only "
            "while it still holds the generation it read, so a change made while it was writing is not lost."
        ),
    )
    claimed_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="A run is writing this row until then; another run (Run now during a tick) leaves it alone.",
    )

    class Meta:
        verbose_name = "tour Google Calendar event"
        verbose_name_plural = "tour Google Calendar events"
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["next_attempt_at"], condition=Q(due=True), name="ix_tourcalsync_due"),
        ]

    def __str__(self) -> str:
        return f"{self.booking}: {self.event_id or 'no event'}{' (due)' if self.due else ''}"


class TourCalendarCleanup(models.Model):
    """A tour event to delete from a guide's Google Calendar that no booking points at any more (#951).

    Made when a booking is deleted (the Django admin or a shell; normal flows cancel instead), when a
    write lands after its booking was deleted, and when a tour is reassigned away from a guide whose
    calendar is broken. The ``sync_tour_calendars`` job deletes the event once the connection works
    (at once, or after the guide reconnects) and then the row. Disconnecting drops the row with the
    connection: the token that could reach the event is gone.
    """

    connection = models.ForeignKey(
        TourCalendarConnection,
        on_delete=models.CASCADE,
        related_name="pending_cleanups",
        help_text="Whose Google Calendar holds the event.",
    )
    calendar_id = models.CharField(max_length=255, help_text="The calendar holding the event.")
    event_id = models.CharField(max_length=255, help_text="The Google event to delete.")
    attempts = models.PositiveSmallIntegerField(default=0, help_text="Failed tries since it was queued.")
    next_attempt_at = models.DateTimeField(
        null=True, blank=True, help_text="After a failure: the earliest the job tries again."
    )
    last_error = models.CharField(max_length=300, blank=True, default="", help_text="Why the last try failed.")
    claimed_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="A run is deleting this event until then; another run leaves it alone.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the delete was queued.")

    class Meta:
        verbose_name = "tour Google Calendar event to delete"
        verbose_name_plural = "tour Google Calendar events to delete"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["connection", "calendar_id", "event_id"], name="uq_tourcalcleanup_event"),
        ]

    def __str__(self) -> str:
        return f"Delete {self.event_id} from {self.calendar_id}"


# --- Notes on a booking (#1274) ------------------------------------------------------------------


class TourBookingNote(ThreadMessage):
    """One note on a :class:`TourBooking`'s thread, by a Tour Guide or an admin (#1274).

    Every note is from the staff side: the visitor never posts here (no member side, so
    :attr:`member_user_ids` is empty). Any Tour Guide or admin reads and adds notes on any
    booking. Posting tells the booking's guide (or the admins when it has none) and everyone else
    who wrote a note on it, minus the author, by bell (:meth:`staff_user_ids`). A note posted with
    ``sent_to_visitor`` also emails the visitor (:func:`tours.notify.send_visitor_note`); only
    whoever may act on the booking may ask for that (``tours.views._staff_booking``).
    """

    THREAD_KIND: ClassVar[str] = "tour"
    NOTICE_PERIOD: ClassVar[str] = "tour-note-{pk}"
    STAFF_SIGNATURE: ClassVar[str] = "Tour Guide"

    # Set by posting: whether a guide or an admin got a bell. Not a column.
    told_staff: bool = False
    #: The thread's timestamp in the house style ("Sat, Nov 21 · 1:22 PM"); other threads keep their own.
    time_format: ClassVar[str] = "D, M j · g:i A"

    booking = models.ForeignKey(
        TourBooking,
        on_delete=models.CASCADE,
        related_name="notes",
        help_text="The booking this note is on.",
    )
    sent_to_visitor = models.BooleanField(
        default=False,
        help_text="Whether this note was also emailed to the visitor when it was posted.",
    )

    class Meta(ThreadMessage.Meta):
        pass

    def __str__(self) -> str:
        return f"Note {self.pk} on tour booking {self.booking_id}"

    @property
    def member_user_ids(self) -> set[int]:
        """Nobody: the visitor has no side on this thread, so every note is a staff note."""
        return set()

    @property
    def member_side_name(self) -> str:
        return self.booking.visitor_name

    @property
    def thread_marker(self) -> str:
        """``Emailed to the visitor``, and once changed since, that the visitor has the words as first sent."""
        if not self.sent_to_visitor:
            return ""
        return "Emailed to the visitor, edited after sending" if self.edited_at else "Emailed to the visitor"

    def staff_user_ids(self) -> set[int]:
        """Who a note reaches: the tour's guide (or the admins with none) and every earlier writer still giving tours, minus the author."""
        from core.events.resolvers import tour_guides

        booking = self.booking
        audience = {user.pk for user, _reason in tour_guides({"guide": booking.guide})}
        writer_ids = set(
            booking.note_thread().exclude(pk=self.pk).exclude(author=None).values_list("author_id", flat=True)
        )
        # An earlier writer hears only while they still give tours (either tier of Tour Guide, an admin, a superuser).
        writers = set(
            Member.objects.filter(tour_staff_filter(), user_id__in=writer_ids - audience).values_list(
                "user_id", flat=True
            )
        )
        return (audience | {writer for writer in writers if writer is not None}) - {self.author_id}

    def _tell_member_side(self) -> bool:
        """Every note is staff side: email the visitor when asked, and bell the other staff on the booking."""
        from tours import notify

        told = False
        if self.sent_to_visitor:
            notify.send_visitor_note(self)
            told = True
        recipient_ids = self.staff_user_ids()
        if recipient_ids:
            notify.tell_staff_note(self, recipient_ids)
            self.told_staff = True
            told = True
        return told

    def _tell_staff_side(self) -> bool:
        """Never called: nobody writes as the visitor."""
        return False

    def told_sentence(self) -> str:
        """``We emailed it to Sam.`` and ``The other guides on this tour were told.``, as they happened."""
        sentence = f" We emailed it to {self.booking.visitor_first_name}." if self.sent_to_visitor else ""
        if self.told_staff:
            sentence += " The other guides on this tour were told."
        return sentence


class TourBookingNotePhoto(ThreadPhoto):
    """One photo posted with a :class:`TourBookingNote`; it stays on the thread, never in the visitor's email."""

    message = models.ForeignKey(
        TourBookingNote,
        on_delete=models.CASCADE,
        related_name="photos",
        help_text="The note this photo was posted with.",
    )
    image = models.ImageField(upload_to="tour-notes/%Y/%m/", help_text="The uploaded photo, on the default storage.")

    class Meta(ThreadPhoto.Meta):
        pass

    def __str__(self) -> str:
        return f"Photo {self.pk} on tour note {self.message_id}"
