"""End-to-end: the member photo's square crop frame on Settings (#1814).

Cropper.js runs only in a browser, so the Python suite cannot see whether picking a photo opens
the frame, whether the box it writes is square, whether a drag moves it, or whether Adjust photo
reopens the frame on the original with the saved box. This drives the real
``static/js/hero_cropper.js`` in its square mode, Cropper.js from its CDN, and the inline script in
``templates/components/image_field.html``. Needs the network for the CDN. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image
from playwright.sync_api import expect

from classes.factories import UserFactory
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

EMAIL = "photo-framer@example.com"
FIELD = "[data-hero-crop-lock='square']"
FRAME = f"{FIELD} .cropper-container"
PREVIEW = "[data-hero-cropper-preview]"
CROP_INPUT = f"{FIELD} [data-hero-crop-input]"
ADJUST = "[data-avatar-crop-adjust]"
SAVE = "#profile-form button[type='submit']"


def _png(path: Path, width: int, height: int) -> Path:
    Image.new("RGB", (width, height), (40, 90, 160)).save(path, "PNG")
    return path


def _seed_member() -> Member:
    MembershipPlanFactory()  # so the user signal can provision the member
    return UserFactory(username=EMAIL).member


def _wait_ready(page) -> None:
    """Block until the cropper on the current preview img has built its frame."""
    page.wait_for_function(
        f"() => {{ const img = document.querySelector('{PREVIEW}'); return !!(img && img.cropper && img.cropper.ready); }}"
    )


def _box(page) -> dict[str, int]:
    return json.loads(page.locator(CROP_INPUT).input_value())


def _drag_frame(page, dx: int) -> None:
    """Drag the round frame sideways by its face, the way a member does."""
    face = page.locator(f"{FIELD} .cropper-face")
    expect(face).to_be_visible()
    face.evaluate("el => el.scrollIntoView({ block: 'center', behavior: 'instant' })")
    box = face.bounding_box()
    assert box is not None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx, y, steps=6)
    page.mouse.up()


def _save(page) -> None:
    """Save the profile and wait for the page the save returns: the frame closed again, Adjust shown.

    The page is already on ?tab=profile, so the URL says nothing; the open frame does.
    """
    with page.expect_response(lambda response: response.request.method == "POST"):
        page.locator(SAVE).click()
    expect(page.locator("[data-avatar-crop]")).to_be_hidden()
    expect(page.locator(ADJUST)).to_be_visible()


def describe_member_photo_crop():
    def it_frames_a_picked_photo_square_and_shows_the_cut_copy(
        live_server, page, login_via_code, serve_media, tmp_path
    ):
        member = _seed_member()
        login_via_code(EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_user_settings')}?tab=profile")
        expect(page.locator(ADJUST)).to_have_count(0)

        page.locator("#id_profile_photo").set_input_files(str(_png(tmp_path / "wide.png", 600, 400)))
        expect(page.locator(FRAME)).to_be_visible()
        _wait_ready(page)
        expect(page.locator(f"{FIELD} [data-hero-crop-avatar] img")).to_have_count(1)
        first = _box(page)
        assert first["w"] == first["h"] == 400

        _drag_frame(page, -40)
        page.wait_for_function(f'() => JSON.parse(document.querySelector("{CROP_INPUT}").value).x < {first["x"]}')
        framed = _box(page)
        assert framed["w"] == framed["h"]

        _save(page)

        member.refresh_from_db()
        assert member.hero_crop_box == (framed["x"], framed["y"], framed["w"], framed["h"])
        with default_storage.open(member.profile_photo_cropped.name, "rb") as handle:
            assert Image.open(handle).size == (framed["w"], framed["h"])
        cut_url = member.profile_photo_cropped.url
        expect(page.locator(f"[data-image-field] img[src='{cut_url}']")).to_have_count(1)
        expect(page.locator(f".pl-profile__avatar img[src='{cut_url}']")).to_have_count(1)

    def it_reopens_adjust_on_the_original_with_the_saved_box(live_server, page, login_via_code, serve_media, tmp_path):
        member = _seed_member()
        photo = _png(tmp_path / "framer.png", 600, 400)
        member.profile_photo = SimpleUploadedFile("framer.png", photo.read_bytes(), content_type="image/png")
        member.set_photo_crop({"x": 50, "y": 20, "w": 300, "h": 300})
        member.save()
        old_cut = member.profile_photo_cropped.name
        login_via_code(EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_user_settings')}?tab=profile")

        page.locator(ADJUST).click()
        expect(page.locator(FRAME)).to_be_visible()
        _wait_ready(page)
        assert page.locator(PREVIEW).get_attribute("src") == member.profile_photo.url
        restored = page.evaluate(f"document.querySelector('{PREVIEW}').cropper.getData(true)")
        assert (restored["x"], restored["y"], restored["width"], restored["height"]) == (50, 20, 300, 300)

        _drag_frame(page, 60)
        page.wait_for_function(f'() => JSON.parse(document.querySelector("{CROP_INPUT}").value).x > 50')
        moved = _box(page)
        _save(page)

        member.refresh_from_db()
        assert member.hero_crop_box == (moved["x"], moved["y"], moved["w"], moved["h"])
        assert member.profile_photo_cropped.name != old_cut
        assert not default_storage.exists(old_cut)
