"""Direct browser uploads to the private social bucket (#1457).

The browser sends each file straight to R2 with a signed form (a "presigned POST"), so a 300 MB
video never passes through gunicorn. The signature carries the limits: R2 itself refuses a body
larger than the file's Instagram limit or of a different type, whatever the browser claims.
After the browser reports success, :func:`confirm` asks the bucket whether the file is really
there and how big it is before the asset counts as uploaded.

The bucket is the private ``SOCIAL_R2_BUCKET_NAME`` on the media account's keys; while it is
blank every call here raises :class:`SocialStorageNotConfigured`, which keeps the feature dark
on staging and in local development.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils import timezone

if TYPE_CHECKING:
    from social.models import Asset

#: How long a signed upload form stays valid. Long enough for a 300 MB video on slow Wi-Fi.
UPLOAD_EXPIRES_SECONDS = 60 * 60


class SocialStorageNotConfigured(RuntimeError):
    """The private social bucket or the R2 keys are not set in this environment."""


class UploadNotFound(ValueError):
    """The bucket has no file where the browser said it uploaded one."""


class UploadMismatch(ValueError):
    """The file in the bucket is not the file that was declared."""


def bucket_name() -> str:
    """The private social bucket.

    Raises:
        SocialStorageNotConfigured: The bucket or any R2 key is blank.
    """
    required = (
        settings.SOCIAL_R2_BUCKET_NAME,
        settings.R2_ACCOUNT_ID,
        settings.R2_ACCESS_KEY_ID,
        settings.R2_SECRET_ACCESS_KEY,
    )
    if not all(required):
        raise SocialStorageNotConfigured(
            "Social uploads need SOCIAL_R2_BUCKET_NAME and the R2_* keys set in this environment."
        )
    return str(settings.SOCIAL_R2_BUCKET_NAME)


def is_configured() -> bool:
    """True when the private bucket and every R2 key are set, so members can submit."""
    try:
        bucket_name()
    except SocialStorageNotConfigured:
        return False
    return True


def client() -> Any:
    """A boto3 S3 client for the R2 account.

    Raises:
        SocialStorageNotConfigured: The bucket or any R2 key is blank.
    """
    import boto3
    from botocore.config import Config

    bucket_name()
    # A local stand-in (SOCIAL_R2_ENDPOINT_URL) is addressed by path, http://host/bucket/key, since
    # it has no per-bucket hostnames; real R2 keeps boto3's default.
    local = settings.SOCIAL_R2_ENDPOINT_URL
    return boto3.client(
        "s3",
        endpoint_url=local or f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=settings.R2_ACCESS_KEY_ID,
        aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(s3={"addressing_style": "path"}) if local else None,
    )


def presign(asset: Asset) -> dict[str, Any]:
    """A signed form the browser posts the file to, capped at the asset's size and type.

    Returns:
        ``{"url": ..., "fields": {...}}``: post the fields, then the file as ``file``, to the url.
    """
    signed: dict[str, Any] = client().generate_presigned_post(
        Bucket=bucket_name(),
        Key=asset.key,
        Fields={"Content-Type": asset.content_type},
        Conditions=[
            {"Content-Type": asset.content_type},
            ["content-length-range", 1, asset.max_bytes],
        ],
        ExpiresIn=UPLOAD_EXPIRES_SECONDS,
    )
    return signed


def confirm(asset: Asset) -> None:
    """Mark the asset uploaded once the bucket shows the declared file arrived.

    Raises:
        UploadNotFound: Nothing is at the asset's key.
        UploadMismatch: The stored size differs from the declared size.
    """
    from botocore.exceptions import ClientError

    try:
        head = client().head_object(Bucket=bucket_name(), Key=asset.key)
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            raise UploadNotFound(f"No file has arrived for {asset}.") from error
        raise
    if head["ContentLength"] != asset.size_bytes:
        raise UploadMismatch(f"{asset} arrived as {head['ContentLength']} bytes; {asset.size_bytes} were declared.")
    asset.uploaded_at = timezone.now()
    asset.save(update_fields=["uploaded_at"])
