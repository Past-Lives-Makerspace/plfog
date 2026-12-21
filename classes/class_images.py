"""A class's photos, the hero and the gallery: one set of rules for the composer's routes and the API (#1795).

A Class Type's hero (#1796, ``/api/v1/classes/manage/categories/<id>/hero/``) is uploaded, boxed and
removed by the same hero functions, which take either owner.

The composer's photo routes (``classes.views``: ``_hero_upload``, ``_gallery_upload`` and the
per-image alt text, focus and delete routes) and ``/api/v1/classes/manage/<id>/hero/`` and
``.../images/`` both call these, so an upload is refused, stored, normalised and cleaned up the
same way whichever one it came through. Checking the file is :func:`core.images.image_upload_refusal`;
the downsize, EXIF turn and old file's removal happen in ``ClassOffering.save`` and
``ClassImage.save``; a gallery photo's file goes only when no other row still shows it
(:func:`core.files.delete_if_unreferenced`).

The crop box and card focus checks are the composer form's (``_HeroCropMixin``, ``_CardFocusMixin``
in :mod:`classes.forms`), which read their hidden fields' JSON through :func:`hero_crop_box` and
:func:`card_focus_point`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError

from classes.models import MAX_GALLERY_IMAGES, Category, ClassImage, ClassOffering
from core.files import delete_if_unreferenced
from core.images import image_upload_refusal
from core.models import HERO_CROP_FIELDS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.core.files.uploadedfile import UploadedFile

NO_FILE = "No file provided."
GALLERY_FULL = f"A class can have at most {MAX_GALLERY_IMAGES} images."
CROP_MALFORMED = "Crop box is malformed; clear it and try again."
CROP_NOT_POSITIVE = "Crop box must be a positive rectangle."
CROP_NO_PHOTO = "Upload a photo before setting its crop box."
CROP_UNREADABLE_PHOTO = "The photo could not be read. Upload it again, then set the crop box."
CROP_PAST_PHOTO = "The crop box must fit inside the photo, which is {width} by {height} pixels."
FOCUS_MALFORMED = "Focal point is malformed; clear it and try again."
FOCUS_OUT_OF_RANGE = "Focal point must be between 0 and 100."
#: The largest value a crop box column holds (``PositiveIntegerField``); a bigger one would fail the row's write.
CROP_MAX = 2**31 - 1
#: The longest alt text a gallery photo keeps; the composer cuts a longer one to this.
ALT_TEXT_MAX = 255

#: What has a hero photo with a crop box: a class, or a Class Type.
HeroOwner = ClassOffering | Category


class PhotoRefused(Exception):
    """An upload the composer refuses, with the words it answers."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _checked(file: UploadedFile | None) -> UploadedFile:
    """``file`` when it may be stored as a photo.

    Raises:
        PhotoRefused: No file, or one :func:`core.images.image_upload_refusal` refuses.
    """
    if not file:
        raise PhotoRefused(NO_FILE)
    refusal = image_upload_refusal(file)
    if refusal is not None:
        raise PhotoRefused(refusal)
    return file


def _clear_box(owner: HeroOwner) -> None:
    for name in HERO_CROP_FIELDS:
        setattr(owner, name, None)


def replace_hero(owner: HeroOwner, file: UploadedFile | None) -> None:
    """Store ``file`` as the hero of a class or a Class Type, with no crop box yet.

    The owner's ``save`` downsizes and turns the upload and removes the photo it replaced; a
    class's also drops the cropped copy that went with the old box.

    Raises:
        PhotoRefused: No file, too big, or not an image.
    """
    setattr(owner, owner.get_hero_image_field_name(), _checked(file))
    _clear_box(owner)
    owner.save()


def remove_hero(owner: HeroOwner) -> None:
    """Clear the hero of a class or a Class Type, as a form's clear does: the file and its box go, and a class's cropped copy."""
    setattr(owner, owner.get_hero_image_field_name(), "")  # what the form's clear stores
    _clear_box(owner)
    owner.save()


def hero_crop_box(data: Any) -> dict[str, int]:
    """The crop box ``{"x", "y", "w", "h"}`` in the photo's pixels, checked.

    Raises:
        ValidationError: A value missing or not a whole number, a box that is not a positive rectangle,
            or a value past :data:`CROP_MAX`, which the row could not hold.
    """
    try:
        x = int(data["x"])
        y = int(data["y"])
        w = int(data["w"])
        h = int(data["h"])
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ValidationError(CROP_MALFORMED) from None
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        raise ValidationError(CROP_NOT_POSITIVE)
    if max(x, y, w, h) > CROP_MAX:
        raise ValidationError(CROP_MALFORMED)
    return {"x": x, "y": y, "w": w, "h": h}


def card_focus_point(data: Any) -> dict[str, int]:
    """The catalog card's focal point ``{"x", "y"}`` in percent, checked.

    Raises:
        ValidationError: A value missing or not a whole number, or one outside 0 to 100.
    """
    try:
        x = int(data["x"])
        y = int(data["y"])
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ValidationError(FOCUS_MALFORMED) from None
    if not (0 <= x <= 100 and 0 <= y <= 100):
        raise ValidationError(FOCUS_OUT_OF_RANGE)
    return {"x": x, "y": y}


def apply_hero_crop(owner: HeroOwner, crop: dict[str, int] | None) -> None:
    """Put a checked box on ``owner``; None keeps the box it has, as the composer's empty field does."""
    if crop is None:
        return
    owner.hero_crop_x = crop["x"]
    owner.hero_crop_y = crop["y"]
    owner.hero_crop_w = crop["w"]
    owner.hero_crop_h = crop["h"]


def apply_card_focus(offering: ClassOffering, focus: dict[str, int] | None) -> None:
    """Put a checked card focal point on ``offering``; None clears it, so the card follows the banner."""
    if focus is None:
        offering.card_focus_x = None
        offering.card_focus_y = None
        return
    offering.card_focus_x = focus["x"]
    offering.card_focus_y = focus["y"]


def frame_hero(offering: ClassOffering, changes: dict[str, Any]) -> None:
    """Save a new crop box (``hero_crop``) and card focal point (``card_focus``) from checked values.

    Each key left out keeps its saved value. Only these columns are written; ``ClassOffering.save``
    cuts the cropped copy for a box that moved and removes the copy it replaced.
    """
    fields: list[str] = []
    if "hero_crop" in changes:
        apply_hero_crop(offering, changes["hero_crop"])
        fields += HERO_CROP_FIELDS
    if "card_focus" in changes:
        apply_card_focus(offering, changes["card_focus"])
        fields += ["card_focus_x", "card_focus_y"]
    if fields:
        offering.save(update_fields=fields)


def category_crop_refusal(category: Category, crop: dict[str, int]) -> str | None:
    """Why ``crop`` cannot go on this Class Type's photo, or None when it fits inside it.

    A Class Type has no cropped copy to clamp a box to the photo's edges, as a class's has
    (:func:`core.images.cut_hero_crop`): its pages centre the photo on the box itself
    (``hero_object_position``), so a box past the photo would push the photo off its frame.
    """
    if not category.hero_image:
        return CROP_NO_PHOTO
    try:
        width, height = category.hero_image.width, category.hero_image.height
    except (OSError, ValueError):
        return CROP_UNREADABLE_PHOTO
    if crop["x"] + crop["w"] > width or crop["y"] + crop["h"] > height:
        return CROP_PAST_PHOTO.format(width=width, height=height)
    return None


def frame_category_hero(category: Category, crop: dict[str, int]) -> None:
    """Save a crop box :func:`category_crop_refusal` passed on a Class Type's hero.

    Its pages centre the photo on the box (``hero_object_position``).
    """
    apply_hero_crop(category, crop)
    category.save(update_fields=list(HERO_CROP_FIELDS))


def add_gallery_image(offering: ClassOffering, file: UploadedFile | None) -> ClassImage:
    """Store ``file`` as the class's last gallery photo; its Eventbrite listing re-syncs.

    Raises:
        PhotoRefused: The gallery is full, no file, too big, or not an image.
    """
    if offering.gallery_images.count() >= MAX_GALLERY_IMAGES:
        raise PhotoRefused(GALLERY_FULL)
    checked = _checked(file)
    next_order = (offering.gallery_images.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0) + 1
    img = ClassImage(class_offering=offering, image=checked, sort_order=next_order)
    img.full_clean()
    img.save()
    ClassOffering.objects.filter(pk=offering.pk).mark_eventbrite_gallery_changed()
    return img


def reorder_gallery(offering: ClassOffering, order: Iterable[object]) -> None:
    """Number the class's gallery photos in ``order`` from 0, so the first is the cover.

    An id that is not a whole number, or not this class's photo, is skipped. Its Eventbrite listing re-syncs.
    """
    images = {img.pk: img for img in offering.gallery_images.all()}
    for idx, image_id in enumerate(order):
        if isinstance(image_id, int) and not isinstance(image_id, bool) and image_id in images:
            images[image_id].sort_order = idx
            images[image_id].save(update_fields=["sort_order"])
    ClassOffering.objects.filter(pk=offering.pk).mark_eventbrite_gallery_changed()


def set_alt_text(img: ClassImage, alt_text: str) -> None:
    """Save a gallery photo's alt text, cut to :data:`ALT_TEXT_MAX` characters."""
    img.alt_text = alt_text[:ALT_TEXT_MAX]
    img.save(update_fields=["alt_text"])


def delete_gallery_image(img: ClassImage) -> None:
    """Drop the row, then the file only if no other gallery row still shows it.

    A copied class (Run it again, Duplicate) carries the same storage keys as its source
    (``ClassOffering._copy_photos_and_faqs_from``), and legacy imports are content-addressed,
    so a bare ``FieldFile.delete`` here blanked the picture on every class sharing it.
    """
    name = img.image.name or ""
    offering_pk = img.class_offering_id
    img.delete()
    delete_if_unreferenced(ClassImage, "image", name)
    ClassOffering.objects.filter(pk=offering_pk).mark_eventbrite_gallery_changed()
