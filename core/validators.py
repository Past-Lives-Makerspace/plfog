"""Reusable model-field validators."""

from __future__ import annotations

import re

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile

import core.images  # noqa: F401  registers the HEIC opener with Pillow


def validate_image_size(image: UploadedFile) -> None:
    """Reject uploaded images larger than ``settings.MAX_UPLOAD_IMAGE_BYTES``."""
    limit = settings.MAX_UPLOAD_IMAGE_BYTES
    size = getattr(image, "size", None)
    if size is None or size <= limit:
        return
    limit_mb = limit / (1024 * 1024)
    size_mb = size / (1024 * 1024)
    raise ValidationError(f"Image must be {limit_mb:.1f} MB or smaller (got {size_mb:.1f} MB).")


def validate_image_content(image: UploadedFile) -> None:
    """Reject an upload whose bytes Pillow cannot open as an image, whatever its name or declared type.

    A model ``ImageField`` never reads the file, so a route that saves an upload without a form
    would store a text file as a photo. Django's form ``ImageField`` does the reading, and also
    sets the file's real ``content_type`` and rewinds it for the save.
    """
    try:
        forms.ImageField().to_python(image)
    except ValidationError:
        raise ValidationError("That file is not a photo we can open. Choose a JPG, PNG, WEBP or HEIC image.") from None


#: The most pixels an uploaded image may hold. A few kilobytes can declare a huge bitmap (a decompression bomb),
#: and every resize decodes all of it, so a larger image is refused before it is decoded.
MAX_IMAGE_PIXELS = 50_000_000


def validate_image_pixels(image: UploadedFile) -> None:
    """Reject an image whose width times height is over :data:`MAX_IMAGE_PIXELS`.

    Call it after Django's form ``ImageField.to_python`` (or :func:`validate_image_content`), which leaves the
    Pillow image it verified on ``image.image``. Only the header has been read by then, so the check is free.
    """
    width, height = image.image.size  # type: ignore[attr-defined]  # set by forms.ImageField.to_python
    if width * height > MAX_IMAGE_PIXELS:
        raise ValidationError(
            f"That image is {width:,} by {height:,} pixels, too large to open. "
            f"Choose one under {MAX_IMAGE_PIXELS // 1_000_000} million pixels."
        )


def validate_hex_color(value: str) -> None:
    """Reject a color that is not a six digit hex code with a leading #."""
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
        raise ValidationError(f"Enter a six digit hex color like #092E4C (got '{value}').")


# Document upload allowlist — extensions accepted for guild meeting-note attachments.
ALLOWED_DOCUMENT_EXTENSIONS = {
    "pdf",
    "doc",
    "docx",
    "odt",
    "ppt",
    "pptx",
    "xls",
    "xlsx",
    "csv",
    "txt",
    "md",
    "rtf",
}


def validate_document(upload: UploadedFile) -> None:
    """Reject documents over the size cap or with a disallowed extension.

    Enforces ``settings.MAX_UPLOAD_DOCUMENT_BYTES`` and the
    ``ALLOWED_DOCUMENT_EXTENSIONS`` allowlist, mirroring ``validate_image_size``.
    """
    name = (getattr(upload, "name", "") or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_DOCUMENT_EXTENSIONS))
        raise ValidationError(f"Unsupported file type '.{ext}'. Allowed: {allowed}.")
    limit = settings.MAX_UPLOAD_DOCUMENT_BYTES
    size = getattr(upload, "size", None)
    if size is not None and size > limit:
        raise ValidationError(f"File must be {limit / (1024 * 1024):.0f} MB or smaller.")


# Wiki attachments accept documents plus photos taken on a phone — a quick-photo
# upload has no image-specific field of its own (WikiAttachment.file is one FileField
# shared by both), so this allowlist is the union rather than a second field.
ALLOWED_WIKI_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "heic"}


def validate_wiki_upload(upload: UploadedFile) -> None:
    """Reject a wiki attachment over its size cap or with a disallowed extension.

    A wiki attachment is a document OR a photo through one field, so this validator
    is the union of :func:`validate_document`'s allowlist and the image extensions —
    each checked against its own size cap (``MAX_UPLOAD_IMAGE_BYTES`` for a photo,
    ``MAX_UPLOAD_DOCUMENT_BYTES`` for everything else). ``validate_document`` alone
    would reject every photo a member takes, since it carries no image extensions.
    """
    name = (getattr(upload, "name", "") or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if ext in ALLOWED_WIKI_IMAGE_EXTENSIONS:
        validate_image_size(upload)
        return
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_DOCUMENT_EXTENSIONS | ALLOWED_WIKI_IMAGE_EXTENSIONS))
        raise ValidationError(f"Unsupported file type '.{ext}'. Allowed: {allowed}.")
    limit = settings.MAX_UPLOAD_DOCUMENT_BYTES
    size = getattr(upload, "size", None)
    if size is not None and size > limit:
        raise ValidationError(f"File must be {limit / (1024 * 1024):.0f} MB or smaller.")


def wiki_upload_accept() -> str:
    """The ``accept`` list for a wiki file input: photos plus every allowed document type.

    ``image/*`` rather than the photo extensions, so a phone's picker still offers the camera;
    a photo type :func:`validate_wiki_upload` refuses is refused on the server with its message.
    """
    return ",".join(["image/*", *(f".{ext}" for ext in sorted(ALLOWED_DOCUMENT_EXTENSIONS))])


def wiki_upload_caps() -> str:
    """The two size caps a wiki upload is held to, as a hint says them."""
    documents = settings.MAX_UPLOAD_DOCUMENT_BYTES / (1024 * 1024)
    photos = settings.MAX_UPLOAD_IMAGE_BYTES / (1024 * 1024)
    return f"Documents up to {documents:.0f} MB, photos up to {photos:.0f} MB."
