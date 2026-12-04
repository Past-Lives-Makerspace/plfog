"""BDD specs for Share & Print's Discount QR (#1452).

Picking a code switches the class's QR, link, downloads, flyer and Instagram pictures to versions
that carry it; the link lands on the class page, whose Register links hand the code to Register.
"""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO
import pytest
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    DiscountCodeFactory,
    InstructorFactory,
)
from classes.instagram import LAYOUTS, InstagramFormat, instagram_copy, render_png
from classes.models import ClassOffering
from membership.qr import qr_svg

pytestmark = pytest.mark.django_db

Status = ClassOffering.Status

# Every download that carries a picked code, and the flyer.
CODE_ARTIFACTS = [
    pytest.param(lambda pk: reverse("classes:class_flyer", args=[pk]), id="flyer"),
    pytest.param(lambda pk: reverse("classes:class_qr", args=[pk, "svg"]), id="qr-svg"),
    pytest.param(lambda pk: reverse("classes:class_qr", args=[pk, "png"]), id="qr-png"),
    pytest.param(lambda pk: reverse("classes:class_instagram", args=[pk, "story"]), id="instagram-story"),
    pytest.param(lambda pk: reverse("classes:class_instagram", args=[pk, "post"]), id="instagram-post"),
    pytest.param(lambda pk: reverse("classes:class_qr_discount", args=[pk]), id="picker-swap"),
]


@pytest.fixture
def paid_offering(db):
    instructor = InstructorFactory()
    offering = ClassOfferingFactory(
        title="Lathe Night",
        slug="lathe-night",
        category=CategoryFactory(),
        instructor=instructor,
        status=Status.PUBLISHED,
        price_cents=10000,
        capacity=4,
    )
    starts = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


@pytest.fixture
def class_code(paid_offering):
    return DiscountCodeFactory(code="LATHE10", discount_pct=10, class_offering=paid_offering)


@pytest.fixture
def instructor_code(paid_offering):
    teacher = paid_offering.instructor_rows.get().member
    return DiscountCodeFactory(code="TEACH15", discount_pct=None, discount_fixed_cents=1500, instructor=teacher)


@pytest.fixture
def editor(client, admin_user):
    client.force_login(admin_user)
    return client


def _card(client, offering, code: str = "") -> str:
    return client.get(reverse("classes:class_qr_discount", args=[offering.pk]), {"code": code}).content.decode()


def describe_share_discount_codes():
    def it_lists_the_class_and_instructor_codes_that_are_live(paid_offering, class_code, instructor_code):
        DiscountCodeFactory(code="EVERYONE")  # site wide
        DiscountCodeFactory(code="OFFLINE", class_offering=paid_offering, is_active=False)
        DiscountCodeFactory(code="PENDING", class_offering=paid_offering, is_approved=False)
        DiscountCodeFactory(code="ELSEWHERE", class_offering=ClassOfferingFactory())
        assert [code.code for code in paid_offering.share_discount_codes()] == ["LATHE10", "TEACH15"]

    def it_builds_the_permalink_with_the_code(paid_offering, class_code):
        assert paid_offering.share_link(class_code) == f"{paid_offering.qr_url}?discount_code=LATHE10"
        assert paid_offering.share_link() == paid_offering.qr_url


def describe_the_picker():
    def it_lists_the_live_scoped_codes_and_no_discount(editor, paid_offering, class_code, instructor_code):
        DiscountCodeFactory(code="EVERYONE")
        body = editor.get(reverse("classes:teach_class_edit", args=[paid_offering.pk])).content.decode()
        picker = body[
            body.index("data-qr-discount-picker") : body.index("</select>", body.index("data-qr-discount-picker"))
        ]
        assert '<option value="">No discount</option>' in picker
        assert '<option value="LATHE10">LATHE10 (10% off)</option>' in picker
        assert '<option value="TEACH15">TEACH15 ($15.00 off)</option>' in picker
        assert "EVERYONE" not in picker

    def it_shows_a_note_to_the_discount_codes_tab_without_a_code(editor, paid_offering):
        body = editor.get(reverse("classes:teach_class_edit", args=[paid_offering.pk])).content.decode()
        assert "data-qr-discount-picker" not in body
        assert "data-qr-discount-empty" in body
        assert reverse("classes:teach_class_discount_codes", args=[paid_offering.pk]) in body

    def it_is_absent_while_the_downloads_are_locked(client, member_user, paid_offering, class_code):
        paid_offering.status = Status.DRAFT
        paid_offering.save(update_fields=["status"])
        paid_offering.set_instructors([member_user.member])
        client.force_login(member_user)
        body = client.get(reverse("classes:teach_class_edit", args=[paid_offering.pk])).content.decode()
        assert "pl-qr-share-block" in body  # the card renders, locked
        assert paid_offering.marketing_locked_reason in body
        assert "data-qr-discount" not in body


def describe_the_card_with_a_code_picked():
    def it_switches_the_qr_link_downloads_flyer_and_pictures(editor, paid_offering, class_code):
        body = _card(editor, paid_offering, "lathe10")
        link = f"{paid_offering.qr_url}?discount_code=LATHE10"
        assert f'value="{link}"' in body
        assert qr_svg(link) in body
        for name, args in (
            ("classes:class_qr", ["svg"]),
            ("classes:class_qr", ["png"]),
            ("classes:class_flyer", []),
            ("classes:class_instagram", ["story"]),
            ("classes:class_instagram", ["post"]),
        ):
            assert reverse(name, args=[paid_offering.pk, *args]) + "?code=LATHE10" in body
        assert '<option value="LATHE10" selected>' in body

    def it_puts_everything_back_on_no_discount(editor, paid_offering, class_code):
        body = _card(editor, paid_offering, "")
        assert f'value="{paid_offering.qr_url}"' in body
        assert "?code=" not in body
        assert "data-qr-discount-picked" not in body


def describe_code_downloads():
    def it_names_the_qr_for_the_code_and_encodes_the_code_link(editor, paid_offering, class_code):
        resp = editor.get(reverse("classes:class_qr", args=[paid_offering.pk, "svg"]), {"code": "LATHE10"})
        assert resp["Content-Disposition"] == 'attachment; filename="lathe-night-LATHE10-qr.svg"'
        assert resp.content.decode() == qr_svg(paid_offering.share_link(class_code))
        png = editor.get(reverse("classes:class_qr", args=[paid_offering.pk, "png"]), {"code": "LATHE10"})
        assert png["Content-Disposition"] == 'attachment; filename="lathe-night-LATHE10-qr.png"'
        assert png.content.startswith(b"\x89PNG")

    def it_names_the_instagram_picture_for_the_code(editor, paid_offering, instructor_code):
        resp = editor.get(reverse("classes:class_instagram", args=[paid_offering.pk, "post"]), {"code": "TEACH15"})
        assert resp.status_code == 200
        assert resp["Content-Disposition"] == 'attachment; filename="lathe-night-TEACH15-instagram-post.png"'

    def it_prints_the_code_and_its_discount_on_the_flyer(editor, paid_offering, class_code):
        body = editor.get(reverse("classes:class_flyer", args=[paid_offering.pk]), {"code": "LATHE10"}).content.decode()
        assert 'Use code <strong>LATHE10</strong> for <span class="pl-flyer__promo-amount">10% off</span>' in body
        assert qr_svg(paid_offering.share_link(class_code)) in body
        assert paid_offering.share_link(class_code) in body

    def it_leaves_the_plain_flyer_without_a_code_line(editor, paid_offering, class_code):
        body = editor.get(reverse("classes:class_flyer", args=[paid_offering.pk])).content.decode()
        assert "data-flyer-code" not in body
        assert qr_svg(paid_offering.qr_url) in body

    @pytest.mark.parametrize("url", CODE_ARTIFACTS)
    @pytest.mark.parametrize("refused", ["EVERYONE", "OFFLINE", "PENDING", "ELSEWHERE", "NOSUCH"])
    def it_refuses_a_code_that_is_not_live_on_this_class(editor, paid_offering, url, refused):
        DiscountCodeFactory(code="EVERYONE")
        DiscountCodeFactory(code="OFFLINE", class_offering=paid_offering, is_active=False)
        DiscountCodeFactory(code="PENDING", class_offering=paid_offering, is_approved=False)
        DiscountCodeFactory(code="ELSEWHERE", class_offering=ClassOfferingFactory())
        resp = editor.get(url(paid_offering.pk), {"code": refused})
        assert resp.status_code == 403
        assert resp.content.decode() == "That code does not work on this class."

    @pytest.mark.parametrize("url", CODE_ARTIFACTS)
    def it_keeps_the_edit_permission(client, member_user, paid_offering, class_code, url):
        client.force_login(member_user)
        assert client.get(url(paid_offering.pk), {"code": "LATHE10"}).status_code == 403

    @pytest.mark.parametrize("url", CODE_ARTIFACTS)
    def it_keeps_the_publish_lock(client, member_user, paid_offering, class_code, url):
        paid_offering.status = Status.PENDING
        paid_offering.save(update_fields=["status"])
        paid_offering.set_instructors([member_user.member])
        client.force_login(member_user)
        resp = client.get(url(paid_offering.pk), {"code": "LATHE10"})
        assert resp.status_code == 403
        assert resp.content.decode() == paid_offering.marketing_locked_reason


def describe_instagram_copy():
    def it_names_the_code_and_the_link_its_qr_encodes(paid_offering, instructor_code):
        copy = instagram_copy(paid_offering, instructor_code)
        assert copy.promo == "Use code TEACH15 for $15.00 off"
        assert copy.qr_link == paid_offering.share_link(instructor_code)

    def it_carries_no_promo_without_a_code(paid_offering):
        copy = instagram_copy(paid_offering)
        assert copy.promo == ""
        assert copy.qr_link == ""

    @pytest.mark.parametrize("fmt", list(InstagramFormat))
    def it_draws_a_different_picture_for_a_code(paid_offering, class_code, fmt):
        plain = render_png(paid_offering, fmt)
        coded = render_png(paid_offering, fmt, code=class_code)
        assert coded != plain
        with Image.open(BytesIO(coded)) as image:
            assert image.size == LAYOUTS[fmt].size


def describe_the_member_side():
    def it_keeps_the_code_through_the_permalink(client, paid_offering, class_code):
        resp = client.get(reverse("classes:class_permalink", args=[paid_offering.pk]), {"discount_code": "LATHE10"})
        assert resp.status_code == 301
        assert resp["Location"] == f"{paid_offering.public_path}?discount_code=LATHE10"

    def it_carries_the_code_on_register(client, paid_offering, class_code):
        body = client.get(paid_offering.public_path, {"discount_code": "LATHE10"}).content.decode()
        assert f'href="{paid_offering.register_path}?discount_code=LATHE10"' in body

    def it_carries_the_code_on_join_the_waitlist(client, paid_offering, class_code):
        paid_offering.capacity = 0
        paid_offering.save(update_fields=["capacity"])
        body = client.get(paid_offering.public_path, {"discount_code": "LATHE10"}).content.decode()
        assert f'href="{paid_offering.register_path}?waitlist=1&amp;discount_code=LATHE10"' in body

    def it_carries_the_code_on_every_upcoming_date(client, paid_offering, class_code):
        full = ClassOfferingFactory(
            title="Lathe Night",
            slug="lathe-night-2",
            category=paid_offering.category,
            status=Status.PUBLISHED,
            price_cents=10000,
            capacity=0,
        )
        starts = timezone.now() + timedelta(days=14)
        ClassSessionFactory(class_offering=full, starts_at=starts, ends_at=starts + timedelta(hours=2))
        body = client.get(paid_offering.public_path, {"discount_code": "LATHE10"}).content.decode()
        assert 'id="upcoming-dates"' in body
        assert f'href="{paid_offering.register_path}?discount_code=LATHE10"' in body
        assert f'href="{full.register_path}?waitlist=1&amp;discount_code=LATHE10"' in body

    def it_url_encodes_whatever_code_a_link_carries(client, paid_offering):
        body = client.get(paid_offering.public_path, {"discount_code": 'X"&<'}).content.decode()
        assert f'href="{paid_offering.register_path}?discount_code=X%22%26%3C"' in body

    def it_leaves_the_register_link_bare_without_a_code(client, paid_offering):
        body = client.get(paid_offering.public_path).content.decode()
        assert f'href="{paid_offering.register_path}"' in body
        assert "discount_code=" not in body

    def it_opens_register_with_the_code_filled_in_and_quoted(client, paid_offering, class_code):
        body = client.get(paid_offering.register_path, {"discount_code": "LATHE10"}).content.decode()
        assert 'value="LATHE10"' in body
        summary = body[body.index('id="reg-price-summary"') : body.index('id="reg-form"')]
        assert '<div class="total">$90</div>' in summary

    def it_refuses_a_used_up_code_at_register_as_when_typed(client, paid_offering, class_code):
        class_code.max_uses = 1
        class_code.use_count = 1
        class_code.save(update_fields=["max_uses", "use_count"])
        body = client.get(paid_offering.register_path, {"discount_code": "LATHE10"}).content.decode()
        summary = body[body.index('id="reg-price-summary"') : body.index('id="reg-form"')]
        assert '<div class="total">$90</div>' not in summary
        assert '<div class="total">$100</div>' in summary


def describe_the_register_date_picker():
    def it_keeps_the_code_when_switching_dates(client, paid_offering, class_code):
        later = ClassOfferingFactory(
            title="Lathe Night",
            slug="lathe-night-later",
            category=paid_offering.category,
            status=Status.PUBLISHED,
            price_cents=10000,
            capacity=4,
        )
        starts = timezone.now() + timedelta(days=21)
        ClassSessionFactory(class_offering=later, starts_at=starts, ends_at=starts + timedelta(hours=2))
        body = client.get(paid_offering.register_path, {"discount_code": "LATHE10"}).content.decode()
        assert 'id="reg-run-select"' in body
        for run in (paid_offering, later):
            assert f'<option value="{run.register_path}?discount_code=LATHE10"' in body

    def it_leaves_the_dates_bare_without_a_code(client, paid_offering):
        later = ClassOfferingFactory(
            title="Lathe Night",
            slug="lathe-night-later",
            category=paid_offering.category,
            status=Status.PUBLISHED,
            price_cents=10000,
            capacity=4,
        )
        starts = timezone.now() + timedelta(days=21)
        ClassSessionFactory(class_offering=later, starts_at=starts, ends_at=starts + timedelta(hours=2))
        body = client.get(paid_offering.register_path).content.decode()
        assert f'<option value="{later.register_path}"' in body
