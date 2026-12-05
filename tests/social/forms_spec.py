"""The Submit Content form (#1457, part 2): the shape of what the page posts. Instagram's limits are the model's."""

from __future__ import annotations

import pytest

from social.forms import BAD_FILES_MESSAGE, SubmitContentForm
from social.models import FileSpec

PHOTO = {"name": "IMG_0001.HEIC", "type": "image/heic", "size": 3_000_000, "duration": None}


def _form(**data: object) -> SubmitContentForm:
    return SubmitContentForm({"caption": "", "instagram_handles": "", "chosen_files": [PHOTO], **data})


def describe_SubmitContentForm():
    def it_reads_each_file_as_the_browser_described_it():
        video = {"name": "clip.mov", "type": "video/quicktime", "size": 80_000_000, "duration": 42}
        form = _form(chosen_files=[PHOTO, video])
        assert form.is_valid(), form.errors
        assert form.cleaned_data["chosen_files"] == [
            FileSpec("IMG_0001.HEIC", "image/heic", 3_000_000),
            FileSpec("clip.mov", "video/quicktime", 80_000_000, duration_seconds=42.0),
        ]

    def it_keeps_the_caption_as_typed():
        form = _form(caption="  Wheel night #ceramics\n")
        assert form.is_valid()
        assert form.cleaned_data["caption"] == "  Wheel night #ceramics\n"

    def it_splits_handles_on_spaces_and_commas_and_drops_the_at():
        form = _form(instagram_handles=" @maker.one, glaze_lab  @@shop\n@Maker.One ,")
        assert form.is_valid()
        assert form.cleaned_data["instagram_handles"] == ["maker.one", "glaze_lab", "shop"]

    def it_takes_no_handles():
        form = _form()
        assert form.is_valid()
        assert form.cleaned_data["instagram_handles"] == []

    @pytest.mark.parametrize(
        "files",
        [
            None,
            "IMG_0001.HEIC",
            ["IMG_0001.HEIC"],
            [{**PHOTO, "name": ""}],
            [{**PHOTO, "name": 7}],
            [{**PHOTO, "type": None}],
            [{**PHOTO, "size": 0}],
            [{**PHOTO, "size": "3000000"}],
            [{**PHOTO, "size": True}],
            [{**PHOTO, "duration": "42"}],
            [{**PHOTO, "duration": False}],
            [{**PHOTO, "duration": float("nan")}],
        ],
    )
    def it_refuses_a_file_list_of_any_other_shape(files: object):
        form = _form(chosen_files=files)
        assert not form.is_valid()
        assert form.errors["chosen_files"] == [BAD_FILES_MESSAGE]
