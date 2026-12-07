"""The Social Media tab's forms: Submit Content (#1457, part 2) and the team's (part 3).

The page renders the caption and handles fields; the browser then posts them as JSON, with a
description of each chosen file, to ``social:start``, which binds this same form to that JSON.
The form checks the shape of what arrived; Instagram's limits are :meth:`Submission.start`'s.
"""

from __future__ import annotations

import datetime
import math
from decimal import Decimal
import re
from typing import Any

from django import forms
from django.utils import timezone

from social import instagram_limits
from social.models import FileSpec, InstagramUrlError, Submission, check_instagram_url

#: Handles are typed into one box, separated by spaces or commas.
_HANDLE_SEPARATORS = re.compile(r"[\s,]+")

#: What a member reads when the file list is malformed: only a broken or tampered page sends one.
BAD_FILES_MESSAGE = "The files didn't come through. Reload the page and try again."


class SubmitContentForm(forms.Form):
    """The caption, the Instagram handles to tag and the files of one submission."""

    caption = forms.CharField(
        required=False,
        strip=False,
        label="Caption",
        help_text="The words for the post, with any #hashtags and @mentions. The social media team may edit it.",
        widget=forms.Textarea(attrs={"rows": 6, "x-model": "caption"}),
    )
    instagram_handles = forms.CharField(
        required=False,
        label="Instagram Handles to Tag",
        help_text="People or shops to tag, separated by spaces or commas. The @ is optional.",
        widget=forms.TextInput(
            attrs={"x-model": "handles", "autocomplete": "off", "class": "pl-social-handles"},
        ),
    )
    #: Never rendered: the browser fills it from the chosen files.
    chosen_files = forms.Field(required=False)

    def clean_instagram_handles(self) -> list[str]:
        """Split the box into handles, without the @, each once, in the order typed."""
        return split_handles(self.cleaned_data["instagram_handles"])

    def clean_chosen_files(self) -> list[FileSpec]:
        """Each file as the browser described it: a name, a type, a size and, for a video, a length.

        Raises:
            ValidationError: Anything that is not a list of such descriptions.
        """
        value = self.cleaned_data["chosen_files"]
        if not isinstance(value, list):
            raise forms.ValidationError(BAD_FILES_MESSAGE)
        return [_file_spec(item) for item in value]


def split_handles(box: str) -> list[str]:
    """The handles typed into one box, without the @, each once, in the order typed."""
    handles: list[str] = []
    for word in _HANDLE_SEPARATORS.split(box):
        handle = word.lstrip("@")
        if handle and handle.casefold() not in {seen.casefold() for seen in handles}:
            handles.append(handle)
    return handles


class PostTimeForm(forms.Form):
    """The time a scheduled post goes out; blank goes back to the day's recommended time."""

    at = forms.TimeField(
        label="Post At",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}),
        error_messages={"invalid": "Pick a time."},
    )


class ScheduleForm(forms.Form):
    """The day a post is meant to go out: Schedule in the Inbox, Reschedule on the post page."""

    day = forms.DateField(
        label="Post On",
        widget=forms.DateInput(attrs={"type": "date"}),
        error_messages={"required": "Pick a day.", "invalid": "Pick a day."},
    )

    def clean_day(self) -> datetime.date:
        """A day from today on: a post cannot be scheduled into the past."""
        day: datetime.date = self.cleaned_data["day"]
        if day < timezone.localdate():
            raise forms.ValidationError("Pick today or a later day.")
        return day


class BoostForm(forms.Form):
    """The team's boost: a budget in dollars and a schedule, each optional. Never on a member's page.

    Posted on its own from the post page, and beside the day when scheduling from the Inbox.
    """

    boost_budget = forms.DecimalField(
        required=False,
        label="Boost Budget ($)",
        min_value=0,
        max_digits=9,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}),
    )
    boost_starts_on = forms.DateField(
        required=False, label="Boost From", widget=forms.DateInput(attrs={"type": "date"})
    )
    boost_ends_on = forms.DateField(required=False, label="Boost Until", widget=forms.DateInput(attrs={"type": "date"}))

    @classmethod
    def for_submission(cls, submission: Submission) -> BoostForm:
        """The form filled with the boost as it stands."""
        cents = submission.boost_budget_cents
        return cls(
            initial={
                "boost_budget": None if cents is None else Decimal(cents) / 100,
                "boost_starts_on": submission.boost_starts_on,
                "boost_ends_on": submission.boost_ends_on,
            }
        )

    def clean(self) -> dict[str, Any]:
        """Both days or neither, the last on or after the first."""
        cleaned: dict[str, Any] = super().clean()  # type: ignore[assignment]
        starts, ends = cleaned.get("boost_starts_on"), cleaned.get("boost_ends_on")
        if (starts is None) != (ends is None):
            raise forms.ValidationError("Give the boost both a first and a last day, or neither.")
        if starts is not None and ends < starts:
            raise forms.ValidationError("The boost's last day can't be before its first.")
        return cleaned

    @property
    def budget_cents(self) -> int | None:
        """The budget in whole cents (call after ``is_valid``), or None when blank."""
        budget: Decimal | None = self.cleaned_data["boost_budget"]
        return None if budget is None else int(budget * 100)


class CaptionForm(forms.Form):
    """The team's edit of a submission's copy. Instagram's limits are :meth:`Submission.edit_caption`'s."""

    caption = forms.CharField(
        required=False,
        strip=False,
        label="Caption",
        widget=forms.Textarea(attrs={"rows": 6}),
    )
    instagram_handles = forms.CharField(
        required=False,
        label="Instagram Handles to Tag",
        help_text="Separated by spaces or commas. The @ is optional.",
        widget=forms.TextInput(attrs={"autocomplete": "off", "class": "pl-social-handles"}),
    )

    @classmethod
    def for_submission(cls, submission: Submission, prefix: str) -> CaptionForm:
        """The form filled with the submission's copy as it stands."""
        return cls(
            prefix=prefix,
            initial={"caption": submission.caption, "instagram_handles": " ".join(submission.instagram_handles)},
        )

    def clean_instagram_handles(self) -> list[str]:
        """The handles box split as Submit splits it (:func:`split_handles`)."""
        return split_handles(self.cleaned_data["instagram_handles"])

    def clean(self) -> dict[str, Any]:
        """Hold the copy to Instagram's limits, with the message saying what to change."""
        cleaned: dict[str, Any] = super().clean()  # type: ignore[assignment]
        try:
            instagram_limits.check_caption(cleaned["caption"], cleaned["instagram_handles"])
        except instagram_limits.InstagramLimitError as error:
            raise forms.ValidationError(str(error)) from error
        return cleaned


class MemberEditForm(CaptionForm):
    """A submitter's edit of their own submission: the copy, plus the carousel order as asset ids.

    ``order`` is filled by the page as the member moves and removes files; a file it leaves out is
    removed. Whether the ids are this submission's is :meth:`Submission.edit_by_submitter`'s check.
    """

    order = forms.CharField(widget=forms.HiddenInput, error_messages={"required": "Keep at least one photo or video."})

    def clean_order(self) -> list[int]:
        """The ids, in order.

        Raises:
            ValidationError: Anything but comma separated numbers.
        """
        try:
            return [int(part) for part in self.cleaned_data["order"].split(",")]
        except ValueError as error:
            raise forms.ValidationError(BAD_FILES_MESSAGE) from error


class DeclineChangeForm(forms.Form):
    """A manager's optional note when declining a submitter's change."""

    note = forms.CharField(
        required=False,
        max_length=500,
        label="Note for the Submitter (optional)",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )


class MarkPostedForm(forms.Form):
    """Mark as Posted: a tick, with the link to the live post optional (Morlock, 2026-12-05)."""

    instagram_url = forms.CharField(
        label="Instagram Post Link",
        required=False,
        max_length=200,
        widget=forms.URLInput(attrs={"placeholder": "https://www.instagram.com/p/…", "autocomplete": "off"}),
        error_messages={"required": "Paste the link to the post on Instagram."},
    )

    def clean_instagram_url(self) -> str:
        """The link, held to a post on instagram.com (:func:`social.models.check_instagram_url`); blank is fine."""
        if not self.cleaned_data["instagram_url"].strip():
            return ""
        try:
            return check_instagram_url(self.cleaned_data["instagram_url"])
        except InstagramUrlError as error:
            raise forms.ValidationError(str(error)) from error


def _file_spec(item: Any) -> FileSpec:
    """One file description, checked for shape only.

    Raises:
        ValidationError: A missing or wrongly typed key.
    """
    if not isinstance(item, dict):
        raise forms.ValidationError(BAD_FILES_MESSAGE)
    name, content_type, size, duration = (item.get(key) for key in ("name", "type", "size", "duration"))
    if not isinstance(name, str) or not name or not isinstance(content_type, str):
        raise forms.ValidationError(BAD_FILES_MESSAGE)
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise forms.ValidationError(BAD_FILES_MESSAGE)
    if duration is not None and (
        isinstance(duration, bool) or not isinstance(duration, int | float) or not math.isfinite(duration)
    ):
        raise forms.ValidationError(BAD_FILES_MESSAGE)
    return FileSpec(
        name=name,
        content_type=content_type,
        size_bytes=size,
        duration_seconds=float(duration) if duration is not None else None,
    )


class MonthlyBudgetForm(forms.Form):
    """The Settings tab's monthly boost budget, in dollars: what every kind of boost together may spend."""

    monthly_budget = forms.DecimalField(
        label="Monthly Boost Budget ($)",
        min_value=0,
        max_digits=9,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "1", "min": "0", "inputmode": "decimal"}),
    )

    @property
    def cents(self) -> int:
        """The budget in cents; call after ``is_valid()``."""
        return int(self.cleaned_data["monthly_budget"] * 100)


class SquarePhotoForm(forms.Form):
    """A class's best square photo (Morlock, 2026-12-05): which photo, and the square the cropper drew on it.

    ``photo`` is ``"banner"`` or a gallery photo's id; the square is in that photo's own pixels, as
    ``static/js/square_cropper.js`` writes it. Whether it fits is :meth:`ClassRecord.set_square_photo`'s call.
    """

    BANNER = "banner"

    photo = forms.CharField()
    x = forms.IntegerField(min_value=0)
    y = forms.IntegerField(min_value=0)
    size = forms.IntegerField(min_value=1)

    def __init__(self, *args: Any, choices: list[int], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.allowed = {self.BANNER, *(str(pk) for pk in choices)}

    def clean_photo(self) -> int | None:
        """The chosen gallery photo's id, or None for the banner."""
        value = self.cleaned_data["photo"]
        if value not in self.allowed:
            raise forms.ValidationError("Pick one of this class's photos.")
        return None if value == self.BANNER else int(value)
