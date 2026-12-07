"""Forms for Admin Tools > Spotlight (#708): the Spotlight messages (#889) that crawl across the top of Home."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.utils import timezone

from core.html_sanitize import ANNOUNCEMENT_MAX_CHARS, limit_rich_text, rich_html_to_text, sanitize_announcement_html
from core.models import (
    SPOTLIGHT_CRAWL_SPEED_MAX,
    SPOTLIGHT_CRAWL_SPEED_MIN,
    SPOTLIGHT_CRAWL_SPEED_STEP,
    Announcement,
    SiteConfiguration,
)
from core.widgets import InlineRichTextWidget
from hub.forms import _meeting_time_label, _SiteConfigurationSliceForm, half_hour_time_choices

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from collections.abc import Mapping

    from django.http import QueryDict

ANNOUNCEMENT_EMPTY = "Write the Spotlight message first."
ANNOUNCEMENT_ENDS_FIRST = "Show until must be after Show from."
ANNOUNCEMENT_TIME_NEEDS_DATE = "Pick a date for this time."
ANNOUNCEMENT_ORDER_UNREADABLE = "That order could not be read. Reload the page and try again."
CRAWL_SPEED_REFUSED = (
    f"Pick a crawl speed from {SPOTLIGHT_CRAWL_SPEED_MIN} to {SPOTLIGHT_CRAWL_SPEED_MAX} px a second, "
    f"in steps of {SPOTLIGHT_CRAWL_SPEED_STEP}."
)
# A blank time is the start of the day for Show from and its end for Show until.
#: What ``/api/v1/spotlight/`` writes (#1509); anything else in a body is ignored.
SPOTLIGHT_API_FIELDS = ("body", "is_active", "show_from", "show_until", "position")
_FROM_TIME_CHOICES = [("", "Start of day"), *half_hour_time_choices(required=True)]
_UNTIL_TIME_CHOICES = [("", "End of day"), *half_hour_time_choices(required=True)]


def announcement_too_long(count: int) -> str:
    """The refusal for an announcement over the limit, naming its length."""
    return f"Keep it to {ANNOUNCEMENT_MAX_CHARS} characters (this one is {count})."


def _date_input() -> forms.DateInput:
    # The whole box opens the picker (FRONTEND rule 14), and the class inverts its icon on the dark theme.
    return forms.DateInput(
        format="%Y-%m-%d",
        attrs={
            "type": "date",
            "class": "pl-ann-admin__date",
            "@click": "(() => { try { $el.showPicker() } catch (e) {} })()",
        },
    )


def clean_spotlight_body(raw: str) -> str:
    """A Spotlight message's text, sanitized to bold, italic and links and held to :data:`ANNOUNCEMENT_MAX_CHARS`."""
    html = sanitize_announcement_html(limit_rich_text(raw))
    count = len(rich_html_to_text(html))
    if not count:
        raise forms.ValidationError(ANNOUNCEMENT_EMPTY)
    if count > ANNOUNCEMENT_MAX_CHARS:
        raise forms.ValidationError(announcement_too_long(count))
    return html


class QueuedLineForm(forms.Form):
    """Edit the drafted line of a Discord message waiting for review (#943), by the Spotlight message's own rule."""

    body = forms.CharField(
        label="Spotlight message",
        widget=InlineRichTextWidget(),
        help_text=f"Up to {ANNOUNCEMENT_MAX_CHARS} characters. Bold, italic and links.",
    )

    def clean_body(self) -> str:
        return clean_spotlight_body(self.cleaned_data["body"])


class _SpotlightMessageForm(forms.ModelForm):
    """The rules every Spotlight message is held to, from the admin page or the FOG API (#1509).

    The text is sanitized to bold, italic and links, then held to :data:`ANNOUNCEMENT_MAX_CHARS`
    visible characters, and Show until must come after Show from. A subclass says how its Show
    from and Show until are read (:meth:`_window`) and which field a bad window is pinned to.
    """

    #: The field that carries :data:`ANNOUNCEMENT_ENDS_FIRST`.
    window_error_field = "show_until"

    class Meta:
        model = Announcement
        fields = ["body", "is_active"]

    def clean_body(self) -> str:
        return clean_spotlight_body(self.cleaned_data["body"])

    def clean(self) -> dict[str, Any]:
        cleaned = cast(dict[str, Any], super().clean())
        show_from, show_until = self._window(cleaned)
        if show_from is not None and show_until is not None and show_until <= show_from:
            self.add_error(self.window_error_field, ANNOUNCEMENT_ENDS_FIRST)
        cleaned["show_from"] = show_from
        cleaned["show_until"] = show_until
        return cleaned

    def _window(self, cleaned: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
        """Show from and Show until as aware datetimes, each None when left empty."""
        # ``get``: a datetime that failed to parse is absent from cleaned_data and already carries its error.
        return cleaned.get("show_from"), cleaned.get("show_until")

    def save_by(self, user: User) -> Announcement:
        """Save, with the dates, naming ``user`` as the author of a new one."""
        announcement: Announcement = self.save(commit=False)
        announcement.show_from = self.cleaned_data["show_from"]
        announcement.show_until = self.cleaned_data["show_until"]
        if announcement.pk is None:
            announcement.created_by = user
        announcement.save()
        return announcement


class AnnouncementForm(_SpotlightMessageForm):
    """Add or edit a Spotlight message in Admin Tools > Spotlight (#889): the text, optional Show from and Show until, and Active.

    Each date is a date box and a half hour select (FRONTEND rule 20). A blank time starts Show
    from at the start of its day and ends Show until at the end of its day.
    """

    window_error_field = "show_until_date"

    show_from_date = forms.DateField(required=False, label="Show from", widget=_date_input())
    show_from_time = forms.ChoiceField(required=False, label="Time", choices=_FROM_TIME_CHOICES)
    show_until_date = forms.DateField(required=False, label="Show until", widget=_date_input())
    show_until_time = forms.ChoiceField(required=False, label="Time", choices=_UNTIL_TIME_CHOICES)

    class Meta(_SpotlightMessageForm.Meta):
        widgets = {"body": InlineRichTextWidget()}
        labels = {"body": "Spotlight message", "is_active": "Active"}
        help_texts = {
            "body": f"Up to {ANNOUNCEMENT_MAX_CHARS} characters. Bold, italic and links.",
            "is_active": "Off hides it from Home whatever its dates say.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._seed("show_from", self.instance.show_from, time.min)
        self._seed("show_until", self.instance.show_until, time.max)

    def _seed(self, name: str, value: datetime | None, blank_time: time) -> None:
        """Open a saved date and time in its two boxes, keeping a time off the half hour grid as its own option."""
        if value is None:
            return
        local = timezone.localtime(value)
        self.initial[f"{name}_date"] = local.date()
        moment = local.time()
        if moment == blank_time:
            return
        key = moment.strftime("%H:%M")
        field = cast(forms.ChoiceField, self.fields[f"{name}_time"])
        choices = cast("list[tuple[str, str]]", field.choices)
        if key not in {value for value, _ in choices}:
            field.choices = [*choices, (key, _meeting_time_label(moment.hour, moment.minute))]
        self.initial[f"{name}_time"] = key

    def _window(self, cleaned: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
        return self._moment(cleaned, "show_from", time.min), self._moment(cleaned, "show_until", time.max)

    def _moment(self, cleaned: dict[str, Any], name: str, blank_time: time) -> datetime | None:
        """One date and time as an aware Portland datetime, None with no date, or an error for a time alone."""
        # ``get``: a box that failed its own check is absent from cleaned_data and already carries its error.
        day: date | None = cleaned.get(f"{name}_date")
        picked: str = cleaned.get(f"{name}_time", "")
        if day is None:
            if picked and f"{name}_date" not in self.errors:
                self.add_error(f"{name}_date", ANNOUNCEMENT_TIME_NEEDS_DATE)
            return None
        moment = time.fromisoformat(picked) if picked else blank_time
        return timezone.make_aware(datetime.combine(day, moment))


class SpotlightApiForm(_SpotlightMessageForm):
    """A ``POST`` or ``PATCH`` body for ``/api/v1/spotlight/`` (#1509), held to the admin page's rules.

    Show from and Show until are ISO 8601 datetimes (a naive one is Portland time), and position
    is its place in the ticker. A ``PATCH`` fills what it leaves out from the saved row, so only
    the fields sent change.
    """

    class Meta(_SpotlightMessageForm.Meta):
        fields = list(SPOTLIGHT_API_FIELDS)

    def __init__(self, data: Mapping[str, Any], *, instance: Announcement | None = None) -> None:
        saved = instance or Announcement()
        defaults = {name: getattr(saved, name) for name in SPOTLIGHT_API_FIELDS}
        super().__init__({name: data.get(name, default) for name, default in defaults.items()}, instance=instance)


class AnnouncementActiveForm(forms.Form):
    """One row's on and off switch, saved as soon as it is flipped. Prefixed by the row, so ids stay unique."""

    is_active = forms.BooleanField(required=False, label="Show on Home")

    @classmethod
    def for_row(cls, announcement: Announcement, data: QueryDict | None = None) -> AnnouncementActiveForm:
        """The switch for ``announcement``, showing its saved state, or bound to ``data``."""
        return cls(data, prefix=f"announcement-{announcement.pk}", initial={"is_active": announcement.is_active})


class AnnouncementOrderForm(forms.Form):
    """The new order of every announcement, as ids in a comma separated list."""

    order = forms.CharField(error_messages={"required": ANNOUNCEMENT_ORDER_UNREADABLE})

    def clean_order(self) -> list[int]:
        try:
            return [int(pk) for pk in self.cleaned_data["order"].split(",")]
        except ValueError as exc:
            raise forms.ValidationError(ANNOUNCEMENT_ORDER_UNREADABLE) from exc


class _RangeInput(forms.NumberInput):
    """A slider. ``NumberInput`` with its own type, so the tag carries one ``type`` attribute."""

    input_type = "range"


class SpotlightCrawlSpeedForm(_SiteConfigurationSliceForm):
    """The Spotlight Messages card's Crawl speed slider (#942), saved as soon as it is let go.

    One column of the singleton, written alone, so it never puts back another page's settings.
    Declared rather than generated so the slider's bounds are the column's (the generated field
    would set ``min="0"``); every refusal (out of range, off the step, not a number, missing)
    reads as one sentence.
    """

    spotlight_crawl_speed = forms.IntegerField(
        label="Crawl speed",
        min_value=SPOTLIGHT_CRAWL_SPEED_MIN,
        max_value=SPOTLIGHT_CRAWL_SPEED_MAX,
        step_size=SPOTLIGHT_CRAWL_SPEED_STEP,
        widget=_RangeInput(attrs={"class": "pl-crawl-speed__range", "data-crawl-speed-input": ""}),
        error_messages={
            code: CRAWL_SPEED_REFUSED for code in ("required", "invalid", "min_value", "max_value", "step_size")
        },
    )

    class Meta:
        model = SiteConfiguration
        fields = ["spotlight_crawl_speed"]

    @property
    def refusal(self) -> str:
        """The sentence the card shows when this form is not valid."""
        return str(self.errors["spotlight_crawl_speed"][0])
