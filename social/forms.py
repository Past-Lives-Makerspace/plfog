"""The Submit Content form (#1457, part 2).

The page renders the caption and handles fields; the browser then posts them as JSON, with a
description of each chosen file, to ``social:start``, which binds this same form to that JSON.
The form checks the shape of what arrived; Instagram's limits are :meth:`Submission.start`'s.
"""

from __future__ import annotations

import math
import re
from typing import Any

from django import forms

from social.models import FileSpec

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
        handles: list[str] = []
        for word in _HANDLE_SEPARATORS.split(self.cleaned_data["instagram_handles"]):
            handle = word.lstrip("@")
            if handle and handle.casefold() not in {seen.casefold() for seen in handles}:
                handles.append(handle)
        return handles

    def clean_chosen_files(self) -> list[FileSpec]:
        """Each file as the browser described it: a name, a type, a size and, for a video, a length.

        Raises:
            ValidationError: Anything that is not a list of such descriptions.
        """
        value = self.cleaned_data["chosen_files"]
        if not isinstance(value, list):
            raise forms.ValidationError(BAD_FILES_MESSAGE)
        return [_file_spec(item) for item in value]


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
