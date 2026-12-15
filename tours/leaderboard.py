"""The Tours page's Leaderboard tab (#1711): tours given, joins and credits per guide, by date range.

Read only. Tours count by their start (local days), credits by the day their new member joined
(``Member.became_member_at``), so a month's row reads the same whenever it is opened. Every Tour
Guide has a row, with zeros; anyone else has one only when a tour or a credit falls in the dates (a
referral, or a former guide's tours) or a tour of theirs waits to be marked. Each row also counts that
backlog, whatever the dates: the tours the Past tab lists still Booked. Four queries whatever the size:
attended tours and tours to mark, each grouped by guide, credits grouped by earner and kind, and the
members those name.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from django import forms
from django.db.models import Count, Q, Sum

from billing.models import TourCredit
from hub.growth import DateRange
from membership.models import Member
from tours.models import TourBooking, tour_guide_filter

if TYPE_CHECKING:
    from django.http import QueryDict

#: The date chips, in order; Custom is the From and To inputs.
PRESETS: tuple[tuple[str, str], ...] = (
    ("month", "This Month"),
    ("last-month", "Last Month"),
    ("year", "This Year"),
    ("all", "All Time"),
    ("custom", "Custom"),
)
#: This Month, so the board starts over on the 1st.
DEFAULT_PRESET = "month"
ALL_TIME = "all"
CUSTOM = "custom"

_DATE_ATTRS = {"type": "date", "@click": "(() => { try { $el.showPicker() } catch (e) {} })()"}


def _month_end(first: date) -> date:
    """The last day of the month ``first`` opens."""
    following = date(first.year + 1, 1, 1) if first.month == 12 else date(first.year, first.month + 1, 1)
    return date.fromordinal(following.toordinal() - 1)


def preset_range(preset: str, today: date) -> DateRange | None:
    """The days a preset covers, whole months and years; None for All Time.

    Raises:
        KeyError: For Custom or an unknown preset, which name no days of their own.
    """
    this_month = today.replace(day=1)
    if preset == "month":
        return DateRange(this_month, _month_end(this_month))
    if preset == "last-month":
        first = date(today.year - 1, 12, 1) if today.month == 1 else date(today.year, today.month - 1, 1)
        return DateRange(first, _month_end(first))
    if preset == "year":
        return DateRange(date(today.year, 1, 1), date(today.year, 12, 31))
    if preset == ALL_TIME:
        return None
    raise KeyError(preset)


@dataclass(frozen=True)
class Selection:
    """The dates the board counts: the days (None for All Time) and the chip that named them."""

    rng: DateRange | None
    preset: str

    @property
    def label(self) -> str:
        """The dates in words, for the line under the bar."""
        return "Every tour and credit so far" if self.rng is None else self.rng.label


class LeaderboardForm(forms.Form):
    """The tab's GET controls: a date chip, or a custom From and To.

    A chip fills From and To itself (blank for All Time), so the inputs show the days on the page. A
    custom range needs both days and To on or after From; anything invalid shows its error and the
    board falls back to This Month.
    """

    range = forms.ChoiceField(choices=PRESETS, required=False)  # noqa: A003 (the query string's name)
    date_from = forms.DateField(required=False, label="From", widget=forms.DateInput(attrs=_DATE_ATTRS))
    date_to = forms.DateField(required=False, label="To", widget=forms.DateInput(attrs=_DATE_ATTRS))

    def __init__(self, data: QueryDict, *, today: date) -> None:
        self.today = today
        bound = data.copy()
        preset = bound.get("range") or (CUSTOM if bound.get("date_from") or bound.get("date_to") else DEFAULT_PRESET)
        bound["range"] = preset
        if preset in dict(PRESETS) and preset != CUSTOM:
            rng = preset_range(preset, today)
            bound["date_from"] = rng.start.isoformat() if rng else ""
            bound["date_to"] = rng.end.isoformat() if rng else ""
        super().__init__(bound)
        self.fields["date_from"].widget.attrs["id"] = "tours-leaderboard-from"
        self.fields["date_to"].widget.attrs["id"] = "tours-leaderboard-to"

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("range") != CUSTOM:
            return data
        date_from, date_to = data.get("date_from"), data.get("date_to")
        for name in ("date_from", "date_to"):
            if not data.get(name) and name not in self.errors:
                self.add_error(name, "Pick a day.")
        if date_from and date_to and date_to < date_from:
            self.add_error("date_to", "To is before From. Pick a later day.")
        return data

    def selection(self) -> Selection:
        """The dates to count, This Month standing in for anything invalid. Call after ``is_valid()``."""
        if self.errors:
            return Selection(preset_range(DEFAULT_PRESET, self.today), DEFAULT_PRESET)
        data = self.cleaned_data
        preset = data["range"]
        if preset == CUSTOM:
            return Selection(DateRange(data["date_from"], data["date_to"]), CUSTOM)
        return Selection(preset_range(preset, self.today), preset)


@dataclass(frozen=True)
class LeaderRow:
    """One member's line: tours given, members joined from their tours, referrals, dollars earned, and tours to mark."""

    member: Member
    tours: int
    joined: int
    referrals: int
    earned_cents: int
    to_mark: int


@dataclass(frozen=True)
class Leaderboard:
    """Every row, best first, and whether anything happened in the dates at all."""

    rows: list[LeaderRow]

    @property
    def is_empty(self) -> bool:
        """No tour given, no credit earned in the dates and nothing to mark: the tab shows its empty state."""
        return not any(row.tours or row.joined or row.referrals or row.to_mark for row in self.rows)


def _in(rng: DateRange | None, field: str) -> Q:
    return Q() if rng is None else rng.q(field)


def leaderboard(rng: DateRange | None, now: datetime) -> Leaderboard:
    """The board for ``rng`` (None for All Time), sorted by tours given, then earned, then name.

    A tour is a guide and a start time, so two attended parties on one tour count once. Tours to mark
    are the Past tab's rows at ``now`` still Booked, one per party, as that tab lists them.
    """
    tours: dict[int, int] = dict(
        TourBooking.objects.filter(_in(rng, "starts_at"), status=TourBooking.Status.ATTENDED, guide__isnull=False)
        .order_by()
        .values("guide")
        .annotate(given=Count("starts_at", distinct=True))
        .values_list("guide", "given")
    )
    to_mark: dict[int, int] = dict(
        TourBooking.objects.past(now)
        .filter(status=TourBooking.Status.BOOKED, guide__isnull=False)
        .order_by()
        .values("guide")
        .annotate(waiting=Count("pk"))
        .values_list("guide", "waiting")
    )
    joined: dict[int, int] = {}
    referrals: dict[int, int] = {}
    earned: dict[int, int] = {}
    credits = (
        TourCredit.objects.filter(_in(rng, "new_member__became_member_at"))
        .order_by()
        .values("earner", "kind")
        .annotate(count=Count("pk"), cents=Sum("amount_cents"))
    )
    for credit in credits:
        counts = joined if credit["kind"] == TourCredit.Kind.TOUR else referrals
        counts[credit["earner"]] = credit["count"]
        earned[credit["earner"]] = earned.get(credit["earner"], 0) + credit["cents"]
    named = set(tours) | set(joined) | set(referrals) | set(to_mark)
    members = Member.objects.filter(tour_guide_filter() | Q(pk__in=named)).distinct()
    rows = [
        LeaderRow(
            member=member,
            tours=tours.get(member.pk, 0),
            joined=joined.get(member.pk, 0),
            referrals=referrals.get(member.pk, 0),
            earned_cents=earned.get(member.pk, 0),
            to_mark=to_mark.get(member.pk, 0),
        )
        for member in members
    ]
    rows.sort(key=lambda row: (-row.tours, -row.earned_cents, row.member.staff_label.casefold(), row.member.pk))
    return Leaderboard(rows)
