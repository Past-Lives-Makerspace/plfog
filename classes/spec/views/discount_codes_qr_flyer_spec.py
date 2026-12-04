"""BDD specs for QR & Flyer on the Discount Codes pages (#1452, part 2).

Each live code aimed at a class or an instructor opens that class's Share & Print with the code
picked: straight from a class's tab, through a menu of published classes from the instructor's
list. New Code lands on the list with "Make a QR or flyer with it".
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from classes.composer import STEP_COUNT
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    DiscountCodeFactory,
)
from classes.models import ClassOffering, DiscountCode

pytestmark = pytest.mark.django_db

Status = ClassOffering.Status


def _run(teacher, slug: str, *, status: str = Status.PUBLISHED, days: int = 7) -> ClassOffering:
    offering = ClassOfferingFactory(
        title=slug.replace("-", " ").title(),
        slug=slug,
        category=CategoryFactory(),
        instructor=teacher,
        status=status,
        price_cents=10000,
        capacity=4,
    )
    starts = timezone.now() + timedelta(days=days)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


@pytest.fixture
def teacher(member_user):
    return member_user.member


@pytest.fixture
def lathe(teacher):
    return _run(teacher, "lathe-night")


@pytest.fixture
def signed_in(client, member_user):
    client.force_login(member_user)
    return client


def _share_print(offering: ClassOffering, code: str) -> str:
    return f"{reverse('classes:teach_class_edit', args=[offering.pk])}?step={STEP_COUNT}&amp;qr_code={code}#share-print"


def describe_share_print_path():
    def it_opens_the_last_composer_step_with_the_code(lathe):
        code = DiscountCodeFactory(code="LATHE10", class_offering=lathe)
        path = lathe.share_print_path(code)
        assert (
            path
            == f"{reverse('classes:teach_class_edit', args=[lathe.pk])}?step={STEP_COUNT}&qr_code=LATHE10#share-print"
        )


def describe_landing_on_share_print():
    def it_opens_the_card_with_the_code_picked(signed_in, lathe):
        DiscountCodeFactory(code="LATHE10", class_offering=lathe)
        body = signed_in.get(
            reverse("classes:teach_class_edit", args=[lathe.pk]), {"qr_code": "lathe10"}
        ).content.decode()
        assert 'id="share-print"' in body
        assert 'data-qr-code="LATHE10"' in body
        assert f'value="{lathe.qr_url}?discount_code=LATHE10"' in body

    def it_opens_the_plain_card_for_a_code_that_no_longer_works(signed_in, lathe):
        DiscountCodeFactory(code="LATHE10", class_offering=lathe, is_active=False)
        body = signed_in.get(
            reverse("classes:teach_class_edit", args=[lathe.pk]), {"qr_code": "LATHE10"}
        ).content.decode()
        assert "data-qr-code=" not in body
        assert f'value="{lathe.qr_url}"' in body

    def it_opens_a_draft_in_the_composer_with_the_code_picked(client, admin_user, teacher):
        draft = _run(teacher, "draft-forge", status=Status.DRAFT)
        DiscountCodeFactory(code="FORGE5", class_offering=draft)
        client.force_login(admin_user)
        body = client.get(
            reverse("classes:teach_class_edit", args=[draft.pk]), {"qr_code": "FORGE5", "step": STEP_COUNT}
        ).content.decode()
        assert 'data-qr-code="FORGE5"' in body


def describe_a_class_discount_codes_tab():
    def it_offers_qr_and_flyer_on_each_code_share_print_can_print(signed_in, lathe, teacher):
        DiscountCode.objects.filter(instructor=teacher).update(is_active=False)  # the personal code
        DiscountCodeFactory(code="LATHE10", class_offering=lathe)
        DiscountCodeFactory(code="TEACH15", instructor=teacher)
        DiscountCodeFactory(code="EVERYONE")
        body = signed_in.get(reverse("classes:teach_class_discount_codes", args=[lathe.pk])).content.decode()
        assert f'href="{_share_print(lathe, "LATHE10")}" data-qr-flyer' in body
        assert f'href="{_share_print(lathe, "TEACH15")}" data-qr-flyer' in body
        assert body.count("data-qr-flyer ") == 2  # never on the site wide code

    def it_shows_the_action_disabled_with_the_lock_before_publication(signed_in, teacher):
        pending = _run(teacher, "pending-forge", status=Status.PENDING)
        DiscountCodeFactory(code="FORGE5", class_offering=pending)
        body = signed_in.get(reverse("classes:teach_class_discount_codes", args=[pending.pk])).content.decode()
        assert "data-qr-flyer-locked" in body
        assert f'title="{pending.marketing_locked_reason}"' in body
        assert "share-print" not in body

    def it_offers_no_action_on_a_code_that_does_not_work(signed_in, lathe, teacher):
        DiscountCode.objects.filter(instructor=teacher).update(is_active=False)  # the personal code
        DiscountCodeFactory(code="OFFLINE", class_offering=lathe, is_active=False)
        body = signed_in.get(reverse("classes:teach_class_discount_codes", args=[lathe.pk])).content.decode()
        assert "data-qr-flyer" not in body


def describe_the_instructor_discount_codes_page():
    def it_lists_the_published_classes_a_code_works_on(signed_in, teacher, lathe):
        forge = _run(teacher, "forge-day", days=14)
        _run(teacher, "draft-weld", status=Status.DRAFT)
        DiscountCodeFactory(code="TEACH15", instructor=teacher)
        body = signed_in.get(reverse("classes:teach_discount_codes")).content.decode()
        for offering in (lathe, forge):
            assert f'href="{_share_print(offering, "TEACH15")}" data-qr-flyer-class="{offering.pk}"' in body
        assert "Draft Weld" not in body

    def it_offers_the_personal_code_on_every_published_class(signed_in, teacher, lathe):
        personal = DiscountCode.objects.ensure_personal_for(teacher)
        body = signed_in.get(reverse("classes:teach_discount_codes")).content.decode()
        card = body[body.index("data-personal-code") : body.index("</section>", body.index("data-personal-code"))]
        assert f'href="{_share_print(lathe, personal.code)}"' in card

    def it_offers_a_class_code_only_its_class(signed_in, teacher, lathe):
        _run(teacher, "forge-day", days=14)
        DiscountCodeFactory(code="LATHE10", class_offering=lathe)
        body = signed_in.get(reverse("classes:teach_discount_codes")).content.decode()
        assert body.count("?step=") == body.count("qr_code=")
        assert f'href="{_share_print(lathe, "LATHE10")}"' in body
        assert "qr_code=LATHE10" in body and body.count("qr_code=LATHE10") == 1

    def it_shows_the_action_disabled_when_the_code_works_on_no_published_class(signed_in, teacher):
        _run(teacher, "draft-weld", status=Status.DRAFT)
        DiscountCodeFactory(code="TEACH15", instructor=teacher)
        body = signed_in.get(reverse("classes:teach_discount_codes")).content.decode()
        assert "data-qr-flyer-none" in body
        assert "Works on no published class yet." in body

    def it_offers_nothing_on_a_site_wide_code(signed_in, teacher, lathe):
        DiscountCode.objects.filter(instructor=teacher).update(is_active=False)
        DiscountCodeFactory(code="EVERYONE")
        body = signed_in.get(reverse("classes:teach_discount_codes")).content.decode()
        assert "EVERYONE" in body
        assert "data-qr-flyer" not in body


def describe_after_new_code():
    def it_offers_a_qr_or_flyer_on_the_list(signed_in, lathe):
        resp = signed_in.post(
            reverse("classes:teach_discount_code_create"),
            {"code": "FRESH10", "discount_pct": "10", "applies_to": str(lathe.pk)},
        )
        made = DiscountCode.objects.get(code="FRESH10")
        assert resp.status_code == 302
        assert resp["Location"] == f"{reverse('classes:teach_discount_codes')}?made={made.pk}"
        body = signed_in.get(resp["Location"]).content.decode()
        note = body[body.index("data-code-made") : body.index("</div>", body.index("data-code-made"))]
        assert "Make a QR or flyer with it" in note
        assert "qr_code=FRESH10" in body

    def it_links_straight_to_the_class_from_its_tab(signed_in, lathe):
        resp = signed_in.post(
            f"{reverse('classes:teach_discount_code_create')}?class={lathe.pk}",
            {"code": "FRESH10", "discount_pct": "10", "applies_to": str(lathe.pk)},
        )
        made = DiscountCode.objects.get(code="FRESH10")
        assert resp["Location"] == f"{reverse('classes:teach_class_discount_codes', args=[lathe.pk])}?made={made.pk}"
        body = signed_in.get(resp["Location"]).content.decode()
        assert f'href="{_share_print(lathe, "FRESH10")}" data-code-made-link>Make a QR or flyer with it</a>' in body

    def it_offers_nothing_for_a_made_code_that_is_not_theirs(signed_in, lathe):
        other = DiscountCodeFactory(code="NOTMINE", class_offering=lathe)
        body = signed_in.get(reverse("classes:teach_discount_codes"), {"made": other.pk}).content.decode()
        assert "data-code-made" not in body

    def it_offers_the_admin_the_same_link_from_a_class(client, admin_user, lathe):
        client.force_login(admin_user)
        resp = client.post(
            f"{reverse('classes:admin_discount_code_create')}?class={lathe.pk}",
            {"code": "ADMIN20", "discount_pct": "20", "is_active": "on"},
        )
        made = DiscountCode.objects.get(code="ADMIN20")
        assert resp["Location"] == f"{reverse('classes:teach_class_discount_codes', args=[lathe.pk])}?made={made.pk}"
