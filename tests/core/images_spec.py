"""BDD-style tests for core.images.normalize_image."""

from __future__ import annotations

import io

import pytest

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from core.images import cut_hero_crop, gallery_mat, image_upload_refusal, normalize_field_if_uploaded, normalize_image


def _png_bytes(size: tuple[int, int], mode: str = "RGB", color=(255, 0, 0)) -> bytes:
    """Build a real PNG of the given size in-memory."""
    img = Image.new(mode, size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpg_with_exif_orientation(size: tuple[int, int]) -> bytes:
    """Build a JPEG carrying an orientation EXIF tag (6 = rotate 90 CW)."""
    img = Image.new("RGB", size, (0, 128, 255))
    buf = io.BytesIO()
    exif = img.getexif()
    exif[274] = 6  # Orientation: rotate 90° clockwise
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def describe_normalize_image():
    def it_resizes_when_over_max():
        src = SimpleUploadedFile("big.png", _png_bytes((3000, 1500)), content_type="image/png")

        out = normalize_image(src, max_long_edge=1200)

        img = Image.open(out)
        assert max(img.size) == 1200
        # Aspect preserved.
        assert img.size == (1200, 600)

    def it_passes_through_when_smaller_than_max():
        src = SimpleUploadedFile("small.png", _png_bytes((400, 300)), content_type="image/png")

        out = normalize_image(src, max_long_edge=1200)

        img = Image.open(out)
        # No upscale; original dimensions preserved.
        assert img.size == (400, 300)

    def it_returns_jpeg_extension_for_jpeg_target():
        src = SimpleUploadedFile("photo.png", _png_bytes((100, 100)), content_type="image/png")

        out = normalize_image(src, max_long_edge=1200, format="JPEG")

        assert out.name.endswith(".jpg")
        img = Image.open(out)
        assert img.format == "JPEG"

    def it_flattens_rgba_over_white():
        # A transparent corner becomes white, not black.
        src = SimpleUploadedFile(
            "alpha.png", _png_bytes((10, 10), mode="RGBA", color=(255, 0, 0, 0)), content_type="image/png"
        )

        out = normalize_image(src, max_long_edge=1200)

        img = Image.open(out)
        assert img.mode == "RGB"
        # Transparent pixel becomes white background.
        assert img.getpixel((0, 0)) == (255, 255, 255)

    def it_applies_exif_rotation_and_strips_exif():
        # Source is 200x100 with orientation=6 (rotate 90 CW); output should be 100x200.
        src = SimpleUploadedFile("rot.jpg", _jpg_with_exif_orientation((200, 100)), content_type="image/jpeg")

        out = normalize_image(src, max_long_edge=2000)

        img = Image.open(out)
        assert img.size == (100, 200)
        # EXIF stripped.
        assert not img.getexif()


def describe_normalize_image_non_rgb_mode():
    def it_converts_grayscale_to_rgb():
        # "L" mode is grayscale — not RGBA, not RGB; triggers the convert("RGB") branch (line 54).
        img = Image.new("L", (100, 100), 128)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)

        out = normalize_image(buf, max_long_edge=200)

        result = Image.open(out)
        assert result.mode == "RGB"

    def it_converts_palette_mode_to_rgb():
        # "P" mode (palette) is another non-RGB, non-RGBA mode.
        img = Image.new("P", (100, 100))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)

        out = normalize_image(buf, max_long_edge=200)

        result = Image.open(out)
        assert result.mode == "RGB"


def describe_normalize_field_if_uploaded():
    def it_replaces_fresh_uploads_with_normalized_version():
        class Holder:
            field = None

        # Mimic a fresh ImageFieldFile: an UploadedFile is uncommitted by default.
        upload = SimpleUploadedFile("hero.png", _png_bytes((3000, 1500)), content_type="image/png")
        holder = Holder()
        holder.field = upload

        scale = normalize_field_if_uploaded(holder, "field", max_long_edge=1200)

        img = Image.open(holder.field)
        assert max(img.size) == 1200
        # 3000 wide became 1200 wide: pixel coordinates measured on the original shrink by the same factor.
        assert scale == 0.4

    def it_reports_no_change_for_an_upload_within_the_cap():
        class Holder:
            field = None

        holder = Holder()
        holder.field = SimpleUploadedFile("hero.png", _png_bytes((900, 600)), content_type="image/png")

        scale = normalize_field_if_uploaded(holder, "field", max_long_edge=1200)

        assert Image.open(holder.field).size == (900, 600)
        assert scale == 1.0

    def it_leaves_committed_files_alone():
        class FakeStoredFile:
            _committed = True
            name = "stored.png"

        class Holder:
            field = FakeStoredFile()

        holder = Holder()
        original = holder.field

        scale = normalize_field_if_uploaded(holder, "field", max_long_edge=100)

        assert holder.field is original
        assert scale == 1.0

    def it_no_ops_when_field_is_falsy():
        class Holder:
            field = None

        holder = Holder()

        scale = normalize_field_if_uploaded(holder, "field", max_long_edge=100)

        assert holder.field is None
        assert scale == 1.0

    def it_leaves_an_unreadable_upload_alone():
        class Holder:
            field = None

        holder = Holder()
        holder.field = SimpleUploadedFile("hero.png", b"not an image at all", content_type="image/png")
        original = holder.field

        scale = normalize_field_if_uploaded(holder, "field", max_long_edge=100)

        assert holder.field is original
        assert scale == 1.0


def describe_content_addressed_storage():
    def it_maps_identical_bytes_to_the_same_key():
        from core.images import content_addressed_name

        first = content_addressed_name(b"same bytes", prefix="classes/images/")
        second = content_addressed_name(b"same bytes", prefix="classes/images/")

        assert first == second
        assert first.startswith("classes/images/")
        assert first.endswith(".jpg")

    def it_maps_different_bytes_to_different_keys():
        from core.images import content_addressed_name

        assert content_addressed_name(b"a", prefix="p/") != content_addressed_name(b"b", prefix="p/")

    def it_recognizes_its_own_keys():
        from core.images import content_addressed_name, is_content_addressed

        name = content_addressed_name(b"x", prefix="classes/images/")

        assert is_content_addressed(name, prefix="classes/images/") is True

    def it_rejects_a_key_under_a_different_prefix():
        from core.images import content_addressed_name, is_content_addressed

        name = content_addressed_name(b"x", prefix="classes/images/")

        assert is_content_addressed(name, prefix="other/") is False

    def it_rejects_a_human_named_key():
        from core.images import is_content_addressed

        assert is_content_addressed("classes/images/pattern.jpeg", prefix="classes/images/") is False

    def it_stores_shared_bytes_exactly_once(db):
        from django.core.files.storage import default_storage

        from core.images import store_content_addressed

        first = store_content_addressed(b"one picture", prefix="spec/images/")
        second = store_content_addressed(b"one picture", prefix="spec/images/")

        assert first == second
        assert default_storage.exists(first)

        default_storage.delete(first)  # cleanup


def describe_cut_hero_crop():
    def _decoded(copy) -> Image.Image:
        img = Image.open(io.BytesIO(copy.read()))
        img.load()
        return img

    def it_cuts_the_box_and_keeps_a_png_source_as_png():
        copy = cut_hero_crop(_png_bytes((800, 500)), (100, 50, 400, 225), stem="flyer")
        assert copy is not None
        assert copy.name == "flyer-crop.png"
        img = _decoded(copy)
        assert (img.size, img.format) == ((400, 225), "PNG")

    def it_cuts_any_other_source_as_an_rgb_jpeg():
        gif = Image.new("P", (800, 500))
        buf = io.BytesIO()
        gif.save(buf, format="GIF")
        copy = cut_hero_crop(buf.getvalue(), (0, 0, 300, 200), stem="flyer")
        assert copy is not None
        assert copy.name == "flyer-crop.jpg"
        img = _decoded(copy)
        assert (img.size, img.format, img.mode) == ((300, 200), "JPEG", "RGB")

    def it_clamps_a_box_that_runs_past_the_edge():
        copy = cut_hero_crop(_png_bytes((800, 500)), (700, 400, 400, 400), stem="flyer")
        assert copy is not None
        assert _decoded(copy).size == (100, 100)

    def it_cuts_nothing_for_a_box_off_the_image():
        assert cut_hero_crop(_png_bytes((800, 500)), (900, 0, 100, 100), stem="flyer") is None

    def it_applies_the_exif_orientation_before_cutting():
        # Stored 600 wide by 1000 tall with orientation 6, shown 1000 by 600: a full width box fits.
        copy = cut_hero_crop(_jpg_with_exif_orientation((600, 1000)), (0, 0, 1000, 600), stem="phone")
        assert copy is not None
        assert _decoded(copy).size == (1000, 600)

    def it_raises_when_pillow_cannot_read_the_bytes():
        from PIL import UnidentifiedImageError

        with pytest.raises(UnidentifiedImageError):
            cut_hero_crop(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, (0, 0, 10, 10), stem="stub")


def describe_image_upload_refusal():
    def it_accepts_an_image_under_the_cap():
        src = SimpleUploadedFile("ok.png", _png_bytes((4, 4)), content_type="image/png")
        assert image_upload_refusal(src) is None

    def it_refuses_a_file_over_the_byte_cap(settings):
        settings.MAX_UPLOAD_IMAGE_BYTES = 10
        src = SimpleUploadedFile("big.png", _png_bytes((40, 40)), content_type="image/png")
        assert image_upload_refusal(src) == "Image must be 0 MB or smaller."

    def it_refuses_bytes_that_are_not_an_image():
        src = SimpleUploadedFile("notes.txt", b"not a picture", content_type="text/plain")
        refusal = image_upload_refusal(src)
        assert refusal is not None
        assert "not a photo" in refusal


def _field(image: Image.Image, name: str):
    """A stand-in for a stored ImageFieldFile: a name and an open() that hands back the bytes."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")

    class _Stored:
        def __init__(self) -> None:
            self.name = name

        def open(self, mode: str = "rb"):
            return io.BytesIO(buffer.getvalue())

    return _Stored()


def describe_gallery_mat():
    """The flat mat behind a photo in the class page gallery's square frame (QC 2026-12-19 on #1770: a blurred,
    dimmed copy read as a box; the mat is the photo's own edge colour, flat)."""

    @pytest.fixture(autouse=True)
    def _fresh_cache():
        from django.core.cache import cache

        cache.clear()

    def it_continues_a_wide_photos_top_and_bottom_edges_flat():
        photo = Image.new("RGB", (1600, 900), (200, 200, 195))
        Image.Image.paste(photo, (20, 120, 40), (0, 880, 1600, 900))  # a darker bottom edge
        mat = gallery_mat(_field(photo, "wide.png"))
        assert mat == "linear-gradient(to bottom, #c8c8c3 50%, #147828 50%)"

    def it_continues_a_tall_photos_left_and_right_edges_flat():
        photo = Image.new("RGB", (500, 900), (10, 60, 90))
        Image.Image.paste(photo, (240, 240, 240), (490, 0, 500, 900))  # a light right edge
        assert gallery_mat(_field(photo, "tall.png")) == "linear-gradient(to right, #0a3c5a 50%, #f0f0f0 50%)"

    def it_needs_no_mat_for_a_square_photo():
        assert gallery_mat(_field(Image.new("RGB", (800, 800), "white"), "square.png")) == ""

    def it_reads_each_file_once_and_remembers_it():
        reads = []
        field = _field(Image.new("RGB", (1600, 900), (1, 2, 3)), "remembered.png")
        opened = field.open
        field.open = lambda mode="rb": reads.append(1) or opened(mode)
        assert gallery_mat(field) == gallery_mat(field)
        assert len(reads) == 1

    def it_leaves_a_photo_it_cannot_read_without_a_mat():
        class _Missing:
            name = "gone.png"

            def open(self, mode: str = "rb"):
                raise FileNotFoundError

        assert gallery_mat(_Missing()) == ""
        assert gallery_mat(None) == ""
