"""Direct uploads to the private social bucket (#1457). R2 is the external service, stubbed."""

from __future__ import annotations

import base64
import json

import pytest

from social import uploads
from social.instagram_limits import MAX_VIDEO_BYTES
from social.models import Asset
from tests.social.conftest import R2
from tests.social.factories import AssetFactory

pytestmark = pytest.mark.django_db


def describe_bucket_name():
    @pytest.mark.parametrize("blank", sorted(R2))
    def it_stays_dark_until_every_setting_is_there(r2, blank):
        setattr(r2, blank, "")
        with pytest.raises(uploads.SocialStorageNotConfigured):
            uploads.bucket_name()

    def it_names_the_private_bucket(r2):
        assert uploads.bucket_name() == "plfog-social"


def describe_is_configured():
    def it_is_true_once_every_setting_is_there(r2):
        assert uploads.is_configured() is True

    def it_is_false_while_any_is_blank(dark):
        assert uploads.is_configured() is False


def describe_client():
    def it_talks_to_the_r2_account(r2):
        assert uploads.client().meta.endpoint_url == "https://acct.r2.cloudflarestorage.com"

    def it_talks_to_a_local_stand_in_by_path_when_one_is_set(r2):
        r2.SOCIAL_R2_ENDPOINT_URL = "http://127.0.0.1:9000"
        made = uploads.client()
        assert made.meta.endpoint_url == "http://127.0.0.1:9000"
        assert made.meta.config.s3 == {"addressing_style": "path"}


def describe_presign():
    def it_signs_an_upload_capped_at_the_assets_limit_and_type(r2):
        asset = AssetFactory(kind=Asset.Kind.VIDEO, content_type="video/mp4", key="inbox/abc.mp4")
        signed = uploads.presign(asset)
        assert signed["url"].startswith("https://")
        assert signed["fields"]["key"] == "inbox/abc.mp4"
        assert signed["fields"]["Content-Type"] == "video/mp4"
        policy = json.loads(base64.b64decode(signed["fields"]["policy"]))
        assert ["content-length-range", 1, MAX_VIDEO_BYTES] in policy["conditions"]
        assert {"Content-Type": "video/mp4"} in policy["conditions"]


def describe_confirm():
    def it_marks_the_asset_uploaded_when_the_declared_file_is_there(stubbed):
        asset = AssetFactory(size_bytes=2_000_000)
        stubbed.add_response("head_object", {"ContentLength": 2_000_000}, {"Bucket": "plfog-social", "Key": asset.key})
        uploads.confirm(asset)
        asset.refresh_from_db()
        assert asset.uploaded_at is not None

    def it_refuses_a_file_that_never_arrived(stubbed):
        asset = AssetFactory()
        stubbed.add_client_error("head_object", service_error_code="404", http_status_code=404)
        with pytest.raises(uploads.UploadNotFound):
            uploads.confirm(asset)
        asset.refresh_from_db()
        assert asset.uploaded_at is None

    def it_refuses_a_file_of_another_size(stubbed):
        asset = AssetFactory(size_bytes=2_000_000)
        stubbed.add_response("head_object", {"ContentLength": 5}, {"Bucket": "plfog-social", "Key": asset.key})
        with pytest.raises(uploads.UploadMismatch, match="arrived as 5 bytes"):
            uploads.confirm(asset)

    def it_lets_any_other_storage_error_through(stubbed):
        from botocore.exceptions import ClientError

        stubbed.add_client_error("head_object", service_error_code="AccessDenied", http_status_code=403)
        with pytest.raises(ClientError):
            uploads.confirm(AssetFactory())
