"""BDD specs for member credit on the portal activity log (#1490 part 3, #1330).

A gift certificate paid for, a manager giving hours credit, and a code redeemed each write one
Activity Feed row that names a person and posts one line to the activity log webhook. The
line never carries the code, and a repeated Checkout webhook writes nothing more.
"""

from __future__ import annotations

import json
from datetime import time, timedelta
from typing import Any

import httpx
import pytest
import respx
from django.contrib.auth.models import User
from django.core.cache import cache
from django.utils import timezone

from billing import gift_certificates
from billing.exceptions import GiftCodeUsedError
from billing.models import Credit, GiftCertificate
from core.models import SiteActivity, SiteConfiguration
from membership import equipment as equipment_service
from membership.models import Equipment, Member
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentStaffMembershipFactory,
    EquipmentReservationFactory,
)

pytestmark = pytest.mark.django_db

_WEBHOOK = "https://discord.com/api/webhooks/1330/activity"
_CODE = "PL-7KQ4-M2XD"


@pytest.fixture(autouse=True)
def _log_on() -> None:
    cache.clear()
    config = SiteConfiguration.load()
    config.discord_activity_webhook_url = _WEBHOOK
    config.save()


def _member(username: str, preferred: str) -> Member:
    user = User.objects.create_user(username=username, email=f"{username}@example.com")
    member: Member = user.member
    member.full_legal_name = f"{preferred} Fernmallow"
    member.preferred_name = preferred
    member.save(update_fields=["full_legal_name", "preferred_name"])
    return member


def _pending(**fields: Any) -> GiftCertificate:
    values: dict[str, Any] = {
        "amount_cents": 5000,
        "recipient_name": "Sam Okafor",
        "recipient_email": "sam@example.com",
        "message": "Go make something loud.",
        "from_name": "Jordan",
        "buyer_name": "Jordan Park",
        "buyer_email": "jordan@example.com",
        **fields,
    }
    return GiftCertificate.objects.create(**values)


def _issue(certificate: GiftCertificate) -> str:
    return gift_certificates.mark_issued(
        certificate.pk, payment_intent="pi_gift_1", session_id="cs_gift_1", amount_total=certificate.amount_cents
    )


def _issued_code() -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Park",
        buyer_email="jordan@example.com",
        code=_CODE,
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


@pytest.fixture
def queued_posts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The row ids SiteActivity.log queued for the activity log, recorded and still queued."""
    from core import tasks
    from core.activity_log import post_activity

    queued: list[int] = []
    real = tasks.enqueue_on_commit

    def record(task: Any, *args: Any, **kwargs: Any) -> None:
        if task is post_activity:
            queued.append(args[0])
        real(task, *args, **kwargs)

    monkeypatch.setattr(tasks, "enqueue_on_commit", record)
    return queued


def _lines(route: respx.Route) -> list[str]:
    return [json.loads(call.request.content)["content"] for call in route.calls]


def _hourly(name: str) -> Equipment:
    equipment = EquipmentFactory(
        name=name, slug=name.lower().replace(" ", "-"), pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=2500
    )
    EquipmentHoursFactory(equipment=equipment, weekday=0, start_time=time(8, 0), end_time=time(17, 0))
    return equipment


def describe_a_gift_certificate_bought():
    @respx.mock
    def it_posts_who_bought_it_how_much_and_for_whom(django_capture_on_commit_callbacks):
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        buyer = _member("tamsin", "Tamsin")
        certificate = _pending(buyer=buyer)
        with django_capture_on_commit_callbacks(execute=True):
            _issue(certificate)

        row = SiteActivity.objects.get(kind=SiteActivity.Kind.GIFT_CERTIFICATE_BOUGHT)
        assert (row.actor, row.target, row.who) == (buyer.user, certificate, "Tamsin Fernmallow")
        assert row.line.headline == "Gift certificate bought: $50 for Sam Okafor"
        assert _lines(route) == [
            "Gift certificate bought: $50 for Sam · Tamsin · [Link](<https://members.pastlives.space/billing/admin/dashboard/>)"
        ]
        certificate.refresh_from_db()
        assert certificate.code not in _lines(route)[0]

    @respx.mock
    def it_names_a_buyer_with_no_account_by_the_name_they_typed(django_capture_on_commit_callbacks):
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            _issue(_pending())

        row = SiteActivity.objects.get(kind=SiteActivity.Kind.GIFT_CERTIFICATE_BOUGHT)
        assert (row.actor, row.by) == (None, "Jordan Park")
        assert " · Jordan · " in _lines(route)[0]

    def it_writes_one_row_and_queues_one_line_however_often_the_webhook_repeats(queued_posts: list[int]):
        certificate = _pending()
        assert [_issue(certificate) for _ in range(3)] == ["issued", "already", "already"]
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.GIFT_CERTIFICATE_BOUGHT)
        assert queued_posts == [row.pk]


def describe_credit_given():
    @respx.mock
    def it_posts_who_gave_how_much_on_what_and_to_whom(django_capture_on_commit_callbacks):
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        cnc = _hourly("ShopBot CNC")
        manager = _member("sprocketta", "Sprocket")
        EquipmentStaffMembershipFactory(equipment=cnc, member=manager)
        member = _member("robin", "Robin")
        with django_capture_on_commit_callbacks(execute=True):
            credit = equipment_service.grant_credit(cnc, member, manager, 120, note="open house")

        row = SiteActivity.objects.get(kind=SiteActivity.Kind.CREDIT_GIVEN)
        assert (row.actor, row.target, row.who) == (manager.user, credit, "Sprocket Fernmallow")
        assert (row.line.headline, row.line.note) == (
            "Credit given: 2 hrs on the ShopBot CNC to Robin Fernmallow",
            "open house",
        )
        assert _lines(route) == [
            "Credit given: 2 hrs on the ShopBot CNC to Robin · Sprocket · "
            "[Link](<https://members.pastlives.space/equipment/shopbot-cnc/manage/?tab=reservations>)"
        ]

    def it_logs_credit_for_unused_time_once(queued_posts: list[int]):
        cnc = _hourly("ShopBot CNC")
        manager = _member("sprocketta", "Sprocket")
        EquipmentStaffMembershipFactory(equipment=cnc, member=manager)
        member = _member("robin", "Robin")
        starts = timezone.now() - timedelta(hours=1)
        booking = EquipmentReservationFactory(
            equipment=cnc, member=member, starts_at=starts, ends_at=starts + timedelta(hours=4)
        )
        equipment_service.grant_credit(cnc, member, manager, 60, reservation=booking)
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.CREDIT_GIVEN)
        assert row.line.headline == "Credit given: 1 hr on the ShopBot CNC to Robin Fernmallow"
        assert queued_posts == [row.pk]


def describe_a_code_redeemed():
    @respx.mock
    def it_posts_who_redeemed_it_and_what_was_added_never_the_code(django_capture_on_commit_callbacks):
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        _issued_code()
        member = _member("robin", "Robin")
        with django_capture_on_commit_callbacks(execute=True):
            line = gift_certificates.redeem(member, _CODE)

        row = SiteActivity.objects.get(kind=SiteActivity.Kind.GIFT_CERTIFICATE_REDEEMED)
        assert (row.actor, row.target, row.who) == (member.user, line, "Robin Fernmallow")
        assert row.line.headline == "Gift certificate redeemed: $50.00 added to Robin Fernmallow's credit"
        assert _lines(route) == [
            f"Gift certificate redeemed: $50.00 added to Robin's credit · Robin · "
            f"[Link](<https://members.pastlives.space/manage/members/{member.pk}/edit/>)"
        ]
        assert _CODE not in _lines(route)[0]

    def it_queues_one_line_and_writes_nothing_for_a_refused_redeem(queued_posts: list[int]):
        _issued_code()
        gift_certificates.redeem(_member("first", "First"), _CODE)
        with pytest.raises(GiftCodeUsedError):
            gift_certificates.redeem(_member("second", "Second"), _CODE)
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.GIFT_CERTIFICATE_REDEEMED)
        assert queued_posts == [row.pk]
