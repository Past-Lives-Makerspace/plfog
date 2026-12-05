"""The team's server-drawn preview cards, the Content Calendar's month grid and signed links to view,
download and zip files from the private bucket (#1457, part 3). R2 is stubbed; signing is local.
"""

from __future__ import annotations

import datetime
import io
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.response import StreamingBody

from social import uploads
from social.cards import PostCard, cards_for, linked_caption
from social.content_calendar import WEEKDAY_HEADERS, Month
from social.models import Asset, Submission
from tests.social.factories import AssetFactory, SubmissionFactory, make_post

pytestmark = pytest.mark.django_db


def describe_linked_caption():
    def it_colours_hashtags_and_at_tags_and_escapes_the_rest():
        html = linked_caption("It's <b>#wheel</b> night with @maker.one & co")
        assert html == (
            'It&#x27;s &lt;b&gt;<span class="pl-ig__link">#wheel</span>&lt;/b&gt; night with '
            '<span class="pl-ig__link">@maker.one</span> &amp; co'
        )

    def it_never_reads_an_escaped_apostrophe_as_a_hashtag():
        assert "pl-ig__link" not in linked_caption("Morlock's shop")


def describe_cards_for():
    def it_signs_every_file_for_its_card_in_carousel_order(r2):
        post = make_post(files=2, caption="#kiln")
        [card] = cards_for(Submission.objects.filter(pk=post.pk).for_cards())
        assert [slide.asset.position for slide in card.slides] == [0, 1]
        first = urlsplit(card.slides[0].url)
        assert first.path == f"/plfog-social/{card.slides[0].asset.key}"
        assert "X-Amz-Signature" in parse_qs(first.query)
        assert card.cover is card.slides[0] and not card.slides[0].is_video
        assert 'class="pl-ig__link">#kiln<' in card.caption_html

    def it_draws_without_pictures_while_the_bucket_is_dark(dark):
        [card] = cards_for([make_post()])
        assert card.slides[0].url == ""

    def it_knows_a_video_and_a_card_with_no_files():
        video = AssetFactory(kind=Asset.Kind.VIDEO, content_type="video/mp4")
        assert PostCard(submission=video.submission, slides=()).cover is None
        [card] = cards_for([video.submission])
        assert card.slides[0].is_video


def describe_Month():
    TODAY = datetime.date(2031, 3, 14)

    def it_reads_the_month_or_falls_back_to_this_one():
        assert Month.parse("2031-02", TODAY).first == datetime.date(2031, 2, 1)
        for bad in (None, "", "2031", "2031-13", "march"):
            assert Month.parse(bad, TODAY).first == datetime.date(2031, 3, 1)

    def it_steps_across_years_and_keys_itself():
        december = Month.parse("2030-12", TODAY)
        assert (december.next.key, december.previous.key) == ("2031-01", "2030-11")
        assert Month.parse("2031-01", TODAY).previous.key == "2030-12"

    def it_draws_whole_weeks_monday_first_with_each_post_on_its_day():
        march = Month.parse("2031-03", TODAY)
        on_day = PostCard(submission=SubmissionFactory.build(scheduled_for=TODAY), slides=())
        days = march.days([on_day], TODAY)
        assert WEEKDAY_HEADERS[0] == "Mon"
        assert (days[0].date, days[-1].date) == (datetime.date(2031, 2, 24), datetime.date(2031, 4, 6))
        assert len(days) % 7 == 0 and not days[0].in_month and days[5].in_month
        [today] = [day for day in days if day.is_today]
        assert today.date == TODAY and today.cards == [on_day]


def describe_view_urls_and_view_url():
    def it_signs_a_short_lived_get_and_a_download_named_for_its_place(r2):
        asset = AssetFactory(position=2, original_name="kiln shot.jpg")
        shown = parse_qs(urlsplit(uploads.view_urls([asset])[asset.pk]).query)
        assert shown["X-Amz-Expires"] == [str(uploads.VIEW_EXPIRES_SECONDS)]
        assert "response-content-disposition" not in shown
        saved = parse_qs(urlsplit(uploads.view_url(asset, download=True)).query)
        assert saved["response-content-disposition"] == ['attachment; filename="03-kiln-shot.jpg"']
        assert "response-content-disposition" not in parse_qs(urlsplit(uploads.view_url(asset)).query)

    def it_refuses_while_dark(dark):
        with pytest.raises(uploads.SocialStorageNotConfigured):
            uploads.view_url(AssetFactory())


def describe_write_zip():
    def it_zips_every_file_in_carousel_order_under_its_download_name(stubbed):
        post = make_post(files=2)
        assets = list(post.assets.all())
        for asset, body in zip(assets, (b"first", b"second"), strict=True):
            stubbed.add_response(
                "get_object",
                {"Body": StreamingBody(io.BytesIO(body), len(body))},
                {"Bucket": "plfog-social", "Key": asset.key},
            )
        out = io.BytesIO()
        uploads.write_zip(assets, out)
        archive = zipfile.ZipFile(io.BytesIO(out.getvalue()))
        assert archive.namelist() == ["01-IMG_0001.jpg", "02-IMG_0002.jpg"]
        assert archive.read("02-IMG_0002.jpg") == b"second"
