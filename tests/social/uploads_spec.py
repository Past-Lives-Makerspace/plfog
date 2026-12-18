"""Direct uploads to the private social bucket (#1457). R2 is the external service, stubbed."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlparse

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
    def _query(url: str) -> dict[str, str]:
        return dict(parse_qsl(urlparse(url).query))

    def it_signs_a_put_of_exactly_the_declared_file(r2):
        asset = AssetFactory(kind=Asset.Kind.VIDEO, content_type="video/mp4", key="inbox/abc.mp4", size_bytes=9_475_450)
        signed = uploads.presign(asset)
        assert signed["method"] == "PUT"
        assert signed["headers"] == {"Content-Type": "video/mp4"}
        assert urlparse(signed["url"]).path == "/plfog-social/inbox/abc.mp4"
        # The size and the type are in the signature, so R2 refuses a body of any other size or type.
        assert _query(signed["url"])["X-Amz-SignedHeaders"] == "content-length;content-type;host"

    def it_never_hands_the_browser_a_presigned_post(r2):
        # R2 answers a presigned POST with 501 NotImplemented and no CORS header, so the browser
        # reports a connection error and nothing uploads (#1575). A local S3 stand-in accepts it.
        signed = uploads.presign(AssetFactory())
        assert "fields" not in signed
        assert "X-Amz-Signature" in _query(signed["url"])

    def it_refuses_to_sign_a_file_over_instagrams_limit(r2):
        asset = AssetFactory(kind=Asset.Kind.VIDEO, content_type="video/mp4", size_bytes=MAX_VIDEO_BYTES + 1)
        with pytest.raises(uploads.UploadMismatch, match="larger than"):
            uploads.presign(asset)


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


def _image(size: tuple[int, int], fmt: str) -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, (200, 90, 40)).save(out, fmt)
    return out.getvalue()


def _opened(body: bytes):
    import io

    from PIL import Image

    return Image.open(io.BytesIO(body))


def describe_instagram_jpeg():
    def it_leaves_a_jpeg_already_in_instagrams_range_as_it_is():
        assert uploads.instagram_jpeg(_image((800, 1000), "JPEG"), "image/jpeg") is None
        assert uploads.instagram_jpeg(_image((1910, 1000), "JPEG"), "image/jpeg") is None

    def it_turns_a_png_into_a_jpeg():
        made = _opened(uploads.instagram_jpeg(_image((1000, 1000), "PNG"), "image/png"))
        assert (made.format, made.size) == ("JPEG", (1000, 1000))

    def it_converts_a_file_named_jpeg_that_is_not_one():
        made = _opened(uploads.instagram_jpeg(_image((100, 100), "PNG"), "image/jpeg"))
        assert made.format == "JPEG"

    def it_centre_crops_a_phone_portrait_to_four_by_five():
        made = _opened(uploads.instagram_jpeg(_image((750, 1000), "JPEG"), "image/jpeg"))
        assert made.size == (750, 938)

    def it_centre_crops_a_panorama_to_one_point_nine_one():
        made = _opened(uploads.instagram_jpeg(_image((3000, 1000), "PNG"), "image/png"))
        assert made.size == (1440, 754)

    def it_caps_the_long_edge_at_1440():
        made = _opened(uploads.instagram_jpeg(_image((2000, 2000), "PNG"), "image/png"))
        assert made.size == (1440, 1440)

    def it_refuses_a_file_that_is_not_an_image():
        with pytest.raises(uploads.PhotoUnreadable):
            uploads.instagram_jpeg(b"not a picture", "image/png")


def describe_publish_url():
    def _body(data: bytes):
        import io

        from botocore.response import StreamingBody

        return StreamingBody(io.BytesIO(data), len(data))

    def it_signs_a_ready_jpeg_for_an_hour_as_it_is(stubbed):
        asset = AssetFactory(key="inbox/ok.jpg")
        body = _image((800, 1000), "JPEG")
        stubbed.add_response("get_object", {"Body": _body(body)}, {"Bucket": "plfog-social", "Key": "inbox/ok.jpg"})
        url = uploads.publish_url(asset)
        assert "/inbox/ok.jpg?" in url and "X-Amz-Expires=3600" in url

    def it_stores_and_signs_an_instagram_ready_copy_of_any_other_photo(stubbed):
        from botocore.stub import ANY

        asset = AssetFactory(key="inbox/p.png", content_type="image/png")
        body = _image((1000, 1000), "PNG")
        stubbed.add_response("get_object", {"Body": _body(body)}, {"Bucket": "plfog-social", "Key": "inbox/p.png"})
        stubbed.add_response(
            "put_object",
            {},
            {"Bucket": "plfog-social", "Key": "inbox/p.png.ig.jpg", "Body": ANY, "ContentType": "image/jpeg"},
        )
        assert "/inbox/p.png.ig.jpg?" in uploads.publish_url(asset)

    def it_signs_a_video_without_reading_it(stubbed):
        asset = AssetFactory(key="inbox/v.mp4", kind=Asset.Kind.VIDEO, content_type="video/mp4")
        assert "/inbox/v.mp4?" in uploads.publish_url(asset)


def describe_store():
    def it_puts_a_fetched_file_at_the_assets_key_and_marks_it_uploaded(stubbed):
        asset = AssetFactory(content_type="video/mp4", key="inbox/fetched.mp4", uploaded_at=None)
        stubbed.add_response(
            "put_object",
            {},
            {"Bucket": "plfog-social", "Key": "inbox/fetched.mp4", "Body": b"reel", "ContentType": "video/mp4"},
        )
        uploads.store(asset, b"reel")
        asset.refresh_from_db()
        assert asset.uploaded_at is not None
