"""Direct uploads to the private social bucket (#1457). R2 is the external service, stubbed."""

from __future__ import annotations

import base64
import json

import pytest
from botocore.stub import Stubber

from social import uploads
from social.instagram_limits import MAX_VIDEO_BYTES
from social.models import Asset
from tests.social.factories import AssetFactory

pytestmark = pytest.mark.django_db

R2 = {
    "SOCIAL_R2_BUCKET_NAME": "plfog-social",
    "R2_ACCOUNT_ID": "acct",
    "R2_ACCESS_KEY_ID": "key-id",
    "R2_SECRET_ACCESS_KEY": "secret",
}


@pytest.fixture
def r2(settings):
    for name, value in R2.items():
        setattr(settings, name, value)
    return settings


@pytest.fixture
def stubbed(r2, monkeypatch):
    """A real client on the stubbed wire, so no request leaves the test."""
    real = uploads.client()
    monkeypatch.setattr(uploads, "client", lambda: real)
    with Stubber(real) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def describe_bucket_name():
    @pytest.mark.parametrize("blank", sorted(R2))
    def it_stays_dark_until_every_setting_is_there(r2, blank):
        setattr(r2, blank, "")
        with pytest.raises(uploads.SocialStorageNotConfigured):
            uploads.bucket_name()

    def it_names_the_private_bucket(r2):
        assert uploads.bucket_name() == "plfog-social"


def describe_client():
    def it_talks_to_the_r2_account(r2):
        assert uploads.client().meta.endpoint_url == "https://acct.r2.cloudflarestorage.com"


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
