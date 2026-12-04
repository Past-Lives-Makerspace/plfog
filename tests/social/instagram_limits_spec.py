"""Instagram's limits as the Social Media tab enforces them (#1457)."""

from __future__ import annotations

import pytest

from social import instagram_limits as limits
from social.instagram_limits import InstagramLimitError


def describe_count_caption():
    def it_counts_characters_hashtags_and_mentions():
        counts = limits.count_caption("Wheel night! #ceramics #pdx with @pastlives", ["maker.one"])
        assert counts.characters == 43
        assert counts.hashtags == 2
        assert counts.mentions == 2

    def it_ignores_an_email_address_and_a_mid_word_hash():
        counts = limits.count_caption("write to hi@pastlives.space about C#", [])
        assert counts.mentions == 0
        assert counts.hashtags == 0


def describe_check_caption():
    def it_accepts_a_caption_at_every_limit():
        caption = " ".join([f"#t{i}" for i in range(30)] + [f"@a{i}" for i in range(19)])
        limits.check_caption(caption, ["one_more"])

    def it_refuses_a_handle_instagram_cannot_have():
        with pytest.raises(InstagramLimitError, match="isn't an Instagram handle"):
            limits.check_caption("", ["@with-at"])

    def it_refuses_more_than_2200_characters():
        with pytest.raises(InstagramLimitError, match="2201 characters"):
            limits.check_caption("x" * 2201, [])

    def it_refuses_more_than_30_hashtags():
        with pytest.raises(InstagramLimitError, match="31 hashtags"):
            limits.check_caption(" ".join(f"#t{i}" for i in range(31)), [])

    def it_counts_handles_with_caption_mentions():
        with pytest.raises(InstagramLimitError, match="tags 21 accounts"):
            limits.check_caption(" ".join(f"@a{i}" for i in range(20)), ["one_more"])


def describe_check_file_count():
    def it_accepts_one_to_twenty():
        limits.check_file_count(1)
        limits.check_file_count(20)

    def it_refuses_none():
        with pytest.raises(InstagramLimitError, match="text-only"):
            limits.check_file_count(0)

    def it_refuses_twenty_one():
        with pytest.raises(InstagramLimitError, match="That's 21 files"):
            limits.check_file_count(21)


def describe_check_photo():
    def it_accepts_an_iphone_heic():
        limits.check_photo("image/heic", 4_000_000)

    def it_refuses_a_type_it_cannot_convert():
        with pytest.raises(InstagramLimitError, match="JPEG, HEIC, PNG or WebP"):
            limits.check_photo("image/gif", 1000)

    def it_refuses_a_photo_over_the_raw_cap():
        with pytest.raises(InstagramLimitError, match="50 MB"):
            limits.check_photo("image/png", limits.MAX_RAW_PHOTO_BYTES + 1)


def describe_check_video():
    def it_accepts_a_reel_at_the_limits():
        limits.check_video("video/quicktime", limits.MAX_VIDEO_BYTES, 3)
        limits.check_video("video/mp4", 1000, 15 * 60)

    def it_refuses_a_type_instagram_does_not_take():
        with pytest.raises(InstagramLimitError, match="MP4 or MOV"):
            limits.check_video("video/webm", 1000, 10)

    def it_refuses_over_300_mb_and_says_how_to_fix_it():
        with pytest.raises(InstagramLimitError, match="share it again at 1080p"):
            limits.check_video("video/mp4", limits.MAX_VIDEO_BYTES + 1, 10)

    def it_refuses_under_three_seconds():
        with pytest.raises(InstagramLimitError, match="at least 3 seconds"):
            limits.check_video("video/mp4", 1000, 2.9)

    def it_refuses_over_fifteen_minutes():
        with pytest.raises(InstagramLimitError, match="at most 15 minutes"):
            limits.check_video("video/mp4", 1000, 15 * 60 + 1)
