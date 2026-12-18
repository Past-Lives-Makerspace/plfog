"""Direct browser uploads to the private social bucket (#1457).

The browser sends each file straight to R2 with a signed link (a "presigned PUT"), so a 300 MB
video never passes through gunicorn. The signature carries the declared size and type: R2 itself
refuses a body of any other size or type, whatever the browser claims, and nothing over the file's
Instagram limit is ever signed.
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
    from collections.abc import Iterable
    from typing import IO

    from social.models import Asset

#: How long a signed upload form stays valid. Long enough for a 300 MB video on slow Wi-Fi.
UPLOAD_EXPIRES_SECONDS = 60 * 60

#: How long a signed link to view or download a file stays valid. Short, because the bucket is
#: private: a link copied out of the page stops working soon after. A download goes through
#: ``social:download``, which signs a fresh one on every press.
VIEW_EXPIRES_SECONDS = 15 * 60

#: The largest post Download All zips in the web process; a bigger one (long videos) downloads file by file.
MAX_ZIP_BYTES = 200 * 1000 * 1000

#: How long the signed link handed to Meta for publishing stays valid (#1545). Meta fetches a video
#: while it processes it, which can take minutes, so the 15 minute view link is too short.
PUBLISH_EXPIRES_SECONDS = 60 * 60

#: The narrowest and widest photo Instagram's API accepts, width over height: 4:5 to 1.91:1. A photo
#: outside is centre-cropped into range, as the Instagram app itself crops it.
MIN_ASPECT = 4 / 5
MAX_ASPECT = 1.91

#: The long edge of a photo the portal converts for Instagram, which shows nothing wider than 1440.
INSTAGRAM_LONG_EDGE = 1440

#: The suffix of the Instagram-ready copy of a photo, kept beside the original in the private bucket.
INSTAGRAM_COPY_SUFFIX = ".ig.jpg"


class SocialStorageNotConfigured(RuntimeError):
    """The private social bucket or the R2 keys are not set in this environment."""


class UploadNotFound(ValueError):
    """The bucket has no file where the browser said it uploaded one."""


class UploadMismatch(ValueError):
    """The file in the bucket is not the file that was declared."""


class PhotoUnreadable(ValueError):
    """A photo in the bucket is not an image the portal can open, so it can't be posted."""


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
    """A signed link the browser PUTs the file to, good for exactly the declared size and type.

    The size and the type are signed headers, so R2 refuses a body of any other size or type. Never
    a presigned POST: R2 answers one with 501 NotImplemented and no CORS header, which the browser
    reports as a connection error (#1575).

    Returns:
        ``{"url": ..., "method": "PUT", "headers": {...}}``: send the file as the body, with these headers.

    Raises:
        UploadMismatch: The declared size is over the file's Instagram limit.
    """
    if asset.size_bytes > asset.max_bytes:
        raise UploadMismatch(f"'{asset.original_name}' is larger than Instagram accepts.")
    url: str = client().generate_presigned_url(
        "put_object",
        Params={
            "Bucket": bucket_name(),
            "Key": asset.key,
            "ContentType": asset.content_type,
            "ContentLength": asset.size_bytes,
        },
        ExpiresIn=UPLOAD_EXPIRES_SECONDS,
    )
    return {"url": url, "method": "PUT", "headers": {"Content-Type": asset.content_type}}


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


def view_urls(assets: Iterable[Asset]) -> dict[int, str]:
    """A short-lived signed link to show each file in the page, by asset pk, all signed with one client.

    Never a public URL: the bucket is private (see the module's docstring).

    Raises:
        SocialStorageNotConfigured: The private bucket or an R2 key is blank.
    """
    signer = client()
    bucket = bucket_name()
    return {
        asset.pk: signer.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": asset.key}, ExpiresIn=VIEW_EXPIRES_SECONDS
        )
        for asset in assets
    }


def view_url(asset: Asset, *, download: bool = False) -> str:
    """A short-lived signed link to one file; with ``download``, the bucket sends it as an attachment
    named :attr:`Asset.download_name`, so the browser saves it rather than showing it.

    Raises:
        SocialStorageNotConfigured: The private bucket or an R2 key is blank.
    """
    params = {"Bucket": bucket_name(), "Key": asset.key}
    if download:
        params["ResponseContentDisposition"] = f'attachment; filename="{asset.download_name}"'
    url: str = client().generate_presigned_url("get_object", Params=params, ExpiresIn=VIEW_EXPIRES_SECONDS)
    return url


def write_zip(assets: Iterable[Asset], into: IO[bytes]) -> None:
    """Write every file into one zip, in carousel order, each under its :attr:`Asset.download_name`.

    Stored, not compressed: photos and videos are compressed already.

    Raises:
        SocialStorageNotConfigured: The private bucket or an R2 key is blank.
    """
    import shutil
    import zipfile

    reader = client()
    bucket = bucket_name()
    with zipfile.ZipFile(into, "w", compression=zipfile.ZIP_STORED) as archive:
        for asset in assets:
            body = reader.get_object(Bucket=bucket, Key=asset.key)["Body"]
            with archive.open(asset.download_name, "w", force_zip64=True) as entry:
                shutil.copyfileobj(body, entry)


def instagram_jpeg(body: bytes, content_type: str) -> bytes | None:
    """The photo as Instagram's API takes it: a JPEG between 4:5 and 1.91:1. ``None`` when the
    original already is one, so it goes as it is.

    Any other photo (HEIC, PNG, WebP, or a JPEG too tall or too wide) is turned upright, centre-cropped
    into range, scaled to at most 1440 pixels on its long edge and saved as a JPEG.

    Raises:
        PhotoUnreadable: It is not an image the portal can open.
    """
    import io

    from PIL import Image, ImageOps, UnidentifiedImageError

    import core.images  # noqa: F401  # registers the HEIC opener with Pillow

    try:
        opened = Image.open(io.BytesIO(body))
        opened.load()
    except (UnidentifiedImageError, OSError) as error:
        raise PhotoUnreadable(f"A photo in this post can't be opened ({error}).") from None
    image = ImageOps.exif_transpose(opened) or opened
    width, height = image.size
    aspect = width / height
    if content_type == "image/jpeg" and opened.format == "JPEG" and MIN_ASPECT <= aspect <= MAX_ASPECT:
        return None
    if aspect < MIN_ASPECT:
        keep = round(width / MIN_ASPECT)
        top = (height - keep) // 2
        image = image.crop((0, top, width, top + keep))
    elif aspect > MAX_ASPECT:
        keep = round(height * MAX_ASPECT)
        left = (width - keep) // 2
        image = image.crop((left, 0, left + keep, height))
    image = image.convert("RGB")
    image.thumbnail((INSTAGRAM_LONG_EDGE, INSTAGRAM_LONG_EDGE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


def store(asset: Asset, body: bytes) -> None:
    """Put a file the portal fetched itself at the asset's key and mark it uploaded.

    For a post made outside the portal (#1605): its files come from Instagram, not a browser, so there
    is no signed upload to confirm; the bucket's own answer to the put is the proof it arrived.

    Raises:
        SocialStorageNotConfigured: The private bucket or an R2 key is blank.
    """
    client().put_object(Bucket=bucket_name(), Key=asset.key, Body=body, ContentType=asset.content_type)
    asset.uploaded_at = timezone.now()
    asset.save(update_fields=["uploaded_at"])


def publish_url(asset: Asset) -> str:
    """A signed link Meta fetches the file from to publish it, valid for an hour.

    A photo goes as its Instagram-ready JPEG (:func:`instagram_jpeg`), made once and kept beside the
    original in the private bucket; a video goes as it is.

    Raises:
        SocialStorageNotConfigured: The private bucket or an R2 key is blank.
        PhotoUnreadable: A photo can't be opened.
    """
    from social.models import Asset

    bucket = bucket_name()
    storage = client()
    key = asset.key
    if asset.kind == Asset.Kind.PHOTO:
        body = storage.get_object(Bucket=bucket, Key=asset.key)["Body"].read()
        ready = instagram_jpeg(body, asset.content_type)
        if ready is not None:
            key = f"{asset.key}{INSTAGRAM_COPY_SUFFIX}"
            storage.put_object(Bucket=bucket, Key=key, Body=ready, ContentType="image/jpeg")
    url: str = storage.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=PUBLISH_EXPIRES_SECONDS
    )
    return url
