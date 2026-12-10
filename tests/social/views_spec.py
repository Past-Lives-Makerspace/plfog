"""Submit Content on the Social Media tab (#1457, part 2): the page, the start endpoint and the confirm endpoint.

R2 is stubbed with botocore's Stubber; a signed upload form is computed locally and needs no stub.
Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

from urllib.parse import urlparse

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.models import SiteActivity
from membership.models import Member
from social.forms import BAD_FILES_MESSAGE
from social.models import Asset, Submission
from social.views import CLOSED_MESSAGE, NOT_ARRIVED_MESSAGE
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in
from tests.social.factories import AssetFactory, SubmissionFactory

pytestmark = pytest.mark.django_db

SUBMIT = reverse("social:submit")
START = reverse("social:start")
PHOTO = {"name": "IMG_0001.HEIC", "type": "image/heic", "size": 3_000_000, "duration": None}
VIDEO = {"name": "clip.mov", "type": "video/quicktime", "size": 80_000_000, "duration": 42.5}


def _member(**kwargs: object) -> Member:
    member: Member = MemberFactory(full_legal_name="Zorvath Quillby", **kwargs)
    return member


def _post(client: Client, url: str, body: object) -> object:
    return client.post(url, data=json.dumps(body), content_type="application/json")


def _no_member_client() -> Client:
    user = User.objects.create_user("unlinked_zorvath", "unlinked_zorvath@example.com", "pw")
    Member.objects.filter(user=user).delete()
    client = Client()
    client.force_login(user)
    return client


def _confirm_url(asset: Asset) -> str:
    return reverse("social:confirm", kwargs={"pk": asset.pk})


def _head(stubbed, asset: Asset, size: int | None = None) -> None:
    stubbed.add_response(
        "head_object",
        {"ContentLength": asset.size_bytes if size is None else size},
        {"Bucket": "plfog-social", "Key": asset.key},
    )


def describe_submit_page():
    def it_says_submissions_open_soon_while_the_bucket_is_not_set(dark):
        response = signed_in(_member()).get(SUBMIT)
        content = response.content.decode()
        assert response.status_code == 200
        assert "data-social-soon" in content
        assert '<h2 class="pl-social-soon__title">Submissions Open Soon</h2>' in content
        assert "data-social-submit" not in content
        assert 'id="pl-social-files"' not in content

    def it_shows_the_form_with_instagrams_limits_once_the_bucket_is_set(r2):
        content = signed_in(_member()).get(SUBMIT).content.decode()
        assert "data-social-soon" not in content
        assert "x-data=\"plSocialSubmit('pl-social-submit-config')\"" in content
        assert 'name="caption"' in content and 'name="instagram_handles"' in content
        assert 'accept="image/heic,image/heif,image/jpeg,image/png,image/webp,video/mp4,video/quicktime"' in content
        assert " / 2200 characters" in content and " / 30 hashtags" in content and " / 20 @ tags" in content
        config = json.loads(
            content.split('id="pl-social-submit-config" type="application/json">')[1].split("</script>")[0]
        )
        assert config == {
            "startUrl": START,
            "confirmUrl": "/social-media/files/0/confirm/",
            "maxCharacters": 2200,
            "maxHashtags": 30,
            "maxMentions": 20,
        }

    def it_previews_the_post_as_instagram_shows_it_under_past_lives_name(r2):
        content = signed_in(_member()).get(SUBMIT).content.decode()
        preview = content.split("data-social-preview")[1].split("</aside>")[0]
        assert preview.count('<span class="pl-ig__name">pastlivesmakerspace</span>') == 2
        assert 'x-html="captionHtml"' in preview and 'x-show="captionCut"' in preview
        assert 'x-for="(entry, index) in files"' in preview

    def it_gives_each_file_a_tile_that_drags_or_steps_to_a_new_place(r2):
        content = signed_in(_member()).get(SUBMIT).content.decode()
        tiles = content.split("data-social-files")[1].split("</ul>")[0]
        assert ":draggable=\"phase === 'form'\"" in tiles and '@drop.prevent.stop="dropOn(index)"' in tiles
        assert 'class="pl-social-file__grip"' in tiles and 'class="pl-social-file__thumb"' in tiles
        assert '@click.stop="move(index, index - 1)"' in tiles and '@click.stop="move(index, index + 1)"' in tiles

    def it_shows_no_preview_while_submissions_are_closed(dark):
        assert "data-social-preview" not in signed_in(_member()).get(SUBMIT).content.decode()

    def it_lights_the_social_media_entry(dark):
        content = signed_in(_member()).get(SUBMIT).content.decode()
        assert f'href="{SUBMIT}" class="hub-sidebar__link active" data-nav="social"' in content

    def it_opens_for_an_admin(dark):
        admin = _member(fog_role=Member.FogRole.ADMIN)
        assert signed_in(admin).get(SUBMIT).status_code == 200

    def it_refuses_a_guest_a_lapsed_member_and_an_account_with_no_member(dark):
        # Guests and lapsed members are locked out before the view (MemberLockoutMiddleware); the gate's 403 backs it.
        for status in (Member.Status.GUEST, Member.Status.FORMER):
            assert signed_in(_member(status=status)).get(SUBMIT)["Location"].startswith("/accounts/locked/")
        assert _no_member_client().get(SUBMIT).status_code == 403

    def it_sends_a_signed_out_visitor_to_sign_in():
        assert Client().get(SUBMIT).status_code == 302


def describe_start():
    def it_records_the_submission_and_answers_with_a_signed_form_per_file_in_order(r2):
        member = _member()
        response = _post(
            signed_in(member),
            START,
            {
                "caption": "Wheel night #ceramics",
                "instagram_handles": "@glaze_lab, kiln.crew",
                "chosen_files": [PHOTO, VIDEO],
            },
        )
        assert response.status_code == 201
        submission = Submission.objects.get()
        assert submission.submitted_by == member
        assert submission.caption == "Wheel night #ceramics"
        assert submission.instagram_handles == ["glaze_lab", "kiln.crew"]
        photo, video = submission.assets.all()
        body = response.json()
        assert body["submission"] == submission.pk
        assert [form["asset"] for form in body["uploads"]] == [photo.pk, video.pk]
        assert [urlparse(form["url"]).path for form in body["uploads"]] == [
            f"/plfog-social/{photo.key}",
            f"/plfog-social/{video.key}",
        ]
        assert [form["method"] for form in body["uploads"]] == ["PUT", "PUT"]
        assert [form["headers"]["Content-Type"] for form in body["uploads"]] == [photo.content_type, video.content_type]

    def it_answers_503_and_writes_nothing_while_the_bucket_is_not_set(dark):
        response = _post(signed_in(_member()), START, {"caption": "", "instagram_handles": "", "chosen_files": [PHOTO]})
        assert response.status_code == 503
        assert response.json() == {"error": CLOSED_MESSAGE}
        assert not Submission.all_objects.exists()

    def it_shows_instagrams_refusal_to_the_member_and_writes_nothing(r2):
        response = _post(
            signed_in(_member()), START, {"caption": "x" * 2201, "instagram_handles": "", "chosen_files": [PHOTO]}
        )
        assert response.status_code == 400
        assert response.json() == {"error": "The caption is 2201 characters. Instagram allows 2200."}
        assert not Submission.all_objects.exists()

    def it_refuses_a_handle_instagram_could_not_have(r2):
        response = _post(
            signed_in(_member()), START, {"caption": "", "instagram_handles": "not/a/handle", "chosen_files": [PHOTO]}
        )
        assert response.status_code == 400
        assert "isn't an Instagram handle" in response.json()["error"]

    @pytest.mark.parametrize(
        "body", ["not json", "[1, 2]", json.dumps({"caption": "", "chosen_files": "IMG_0001.HEIC"})]
    )
    def it_refuses_a_body_of_any_other_shape(r2, body: str):
        response = signed_in(_member()).post(START, data=body, content_type="application/json")
        assert response.status_code == 400
        assert response.json() == {"error": BAD_FILES_MESSAGE}
        assert not Submission.all_objects.exists()

    def it_answers_only_a_post(r2):
        assert signed_in(_member()).get(START).status_code == 405

    def it_refuses_an_account_with_no_member(r2):
        assert _post(_no_member_client(), START, {"chosen_files": [PHOTO]}).status_code == 403


def describe_confirm():
    def it_marks_the_file_uploaded_and_logs_the_submission_once_the_last_file_is_in(stubbed):
        member = _member()
        client = signed_in(member)
        submission = SubmissionFactory(submitted_by=member)
        first = AssetFactory(submission=submission, position=0)
        last = AssetFactory(submission=submission, position=1)

        _head(stubbed, first)
        response = _post(client, _confirm_url(first), {})
        assert response.status_code == 200
        assert response.json() == {"complete": False}
        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.SOCIAL_SUBMITTED).exists()

        _head(stubbed, last)
        assert _post(client, _confirm_url(last), {}).json() == {"complete": True}
        activity = SiteActivity.objects.get(kind=SiteActivity.Kind.SOCIAL_SUBMITTED)
        assert activity.actor == member.user
        assert activity.target == submission
        assert activity.payload == {"files": 2}
        first.refresh_from_db()
        assert first.uploaded_at is not None

    def it_does_not_check_or_log_again_on_a_retry(stubbed):
        member = _member()
        client = signed_in(member)
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=member))
        _head(stubbed, asset)
        _post(client, _confirm_url(asset), {})
        # No second head_object is queued: a second check would fail the stubber.
        assert _post(client, _confirm_url(asset), {}).json() == {"complete": True}
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.SOCIAL_SUBMITTED).count() == 1

    def it_says_a_file_did_not_arrive(stubbed):
        member = _member()
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=member))
        stubbed.add_client_error("head_object", service_error_code="404", http_status_code=404)
        response = _post(signed_in(member), _confirm_url(asset), {})
        assert response.status_code == 400
        assert response.json() == {"error": NOT_ARRIVED_MESSAGE}

    def it_says_a_file_of_another_size_did_not_arrive(stubbed):
        member = _member()
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=member))
        _head(stubbed, asset, size=5)
        response = _post(signed_in(member), _confirm_url(asset), {})
        assert response.status_code == 400
        assert response.json() == {"error": NOT_ARRIVED_MESSAGE}

    def it_answers_503_while_the_bucket_is_not_set(dark):
        member = _member()
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=member))
        response = _post(signed_in(member), _confirm_url(asset), {})
        assert response.status_code == 503
        assert response.json() == {"error": CLOSED_MESSAGE}

    def it_hides_another_members_file(r2):
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=_member()))
        stranger = MemberFactory(full_legal_name="Other Quillby")
        assert _post(signed_in(stranger), _confirm_url(asset), {}).status_code == 404
        asset.refresh_from_db()
        assert asset.uploaded_at is None

    def it_hides_a_deleted_submissions_file(r2):
        member = _member()
        submission = SubmissionFactory(submitted_by=member)
        asset = AssetFactory(submission=submission)
        submission.delete_softly()
        assert _post(signed_in(member), _confirm_url(asset), {}).status_code == 404

    def it_answers_only_a_post(r2):
        member = _member()
        asset = AssetFactory(submission=SubmissionFactory(submitted_by=member))
        assert signed_in(member).get(_confirm_url(asset)).status_code == 405
