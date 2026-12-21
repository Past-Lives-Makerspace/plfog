"""BDD specs for moving a class through its life through the API (#1794).

``POST /api/v1/classes/manage/<id>/<step>/`` and ``DELETE /api/v1/classes/manage/<id>/`` run the
code the portal's buttons run. Each spec of a step that can send anything takes the same step
through the portal on a twin class and compares what was sent, the Eventbrite syncs and where the
class ends up. A step the class's state refuses is a 409 with the portal's words. Only an admin
token gets in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from api.permissions import LOCKED_OUT
from billing.models import PaymentRefund
from classes.authoring_api import NO_REFUND_AUTHORITY, NOT_WRITABLE, class_form, composer_post, faq_rows, session_rows
from classes.factories import (
    READY_DESCRIPTION,
    CategoryFactory,
    ClassFaqFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
    daytime,
)
from classes import lifecycle_actions
from classes.lifecycle_actions import ONLY_A_DRAFT_PUBLISHES
from classes.models import (
    ClassApproval,
    ClassOffering,
    LifecycleRefused,
    Registration,
    RegistrationQuestion,
    RegistrationSource,
)
from core.integrations.eventbrite import EventbriteClient, EventbriteError
from core.models import Notification
from hub.view_as import user_has_class_refund_authority, user_has_refund_authority
from membership.models import AdminCapability, Member
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

User = get_user_model()
Status = ClassOffering.Status

LIST = "/api/v1/classes/manage/"
TITLE = "Spoon Carving"
TEACHER = "teacher-1794@example.com"
NOTICE = "class_cancelled_admin_notice"
PAID = "paid-1794@example.com"
FREE = "free-1794@example.com"


_REFUND_IDS = count(1)


def _succeeded(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Stripe's answer to a refund, with an id of its own each time as Stripe's are."""
    return {"id": f"re_1794_{next(_REFUND_IDS)}", "status": "succeeded", "amount": 5000}


STEPS = (
    "submit",
    "approve",
    "publish",
    "cancel",
    "unpublish",
    "archive",
    "restore",
    "duplicate",
    "duplicate-as-new-run",
)


def _at(days: int, hours: int = 0) -> Any:
    """Ten in the morning ``days`` from today, plus ``hours``: never near a cutoff or a clock change."""
    return daytime(timezone.now() + timedelta(days=days)) + timedelta(hours=hours)


def _one(offering: ClassOffering) -> str:
    return f"{LIST}{offering.pk}/"


def _token_client(user: Any) -> APIClient:
    token, _ = Token.objects.get_or_create(user=user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


def _with_user(member: Member, suffix: str) -> Member:
    """Link ``member`` to a new user outside the signal path, as ``tests/api/conftest.py`` does."""
    with mute_signals(post_save):
        user = User.objects.create(username=f"{suffix}_{member.pk}", email=f"{suffix}_{member.pk}@test.invalid")
    Member.objects.filter(pk=member.pk).update(user=user)
    member.user = user
    return member


@pytest.fixture(autouse=True)
def _empty_outbox() -> None:
    mail.outbox = []


@pytest.fixture
def admin() -> Member:
    member = Member.objects.get(user=UserFactory(username="admin-1794@example.com", email="admin-1794@example.com"))
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


@pytest.fixture
def api(admin: Member) -> APIClient:
    return _token_client(admin.user)


@pytest.fixture
def portal(admin: Member) -> Client:
    """The same admin, signed in to the portal."""
    client = Client()
    client.force_login(admin.user)
    return client


@pytest.fixture
def teacher() -> Member:
    return InstructorFactory(user=UserFactory(username=TEACHER, email=TEACHER), instructor_slug="teacher-1794")


@pytest.fixture
def make(teacher: Member) -> Callable[..., ClassOffering]:
    """A ready class (photos, description, capacity, a date five days out) titled the same each time."""
    made: list[int] = []

    def build(status: str = Status.DRAFT, *, dated: bool = True, **kwargs: Any) -> ClassOffering:
        made.append(1)
        offering = ClassOfferingFactory(
            title=TITLE,
            slug=f"spoon-carving-{len(made)}",
            instructor=teacher,
            description=READY_DESCRIPTION,
            status=status,
            published_at=timezone.now() if status == Status.PUBLISHED else None,
            **kwargs,
        )
        if dated:
            ClassSessionFactory(class_offering=offering, starts_at=_at(5), ends_at=_at(5, 2))
        return offering

    return build


@pytest.fixture
def sync() -> Iterator[MagicMock]:
    """Every Eventbrite sync a step asks for, recorded with the class it was asked of."""
    with patch.object(ClassOffering, "sync_eventbrite_listing", autospec=True) as recorded:
        yield recorded


@pytest.fixture
def eventbrite() -> Iterator[MagicMock]:
    """Eventbrite's client, for delete's synchronous end; no spec reaches Eventbrite."""
    client = MagicMock(spec=EventbriteClient)
    client.enabled = True
    with patch.object(EventbriteClient, "from_settings", return_value=client):
        yield client


def _step(api: APIClient, offering: ClassOffering, name: str, body: dict[str, Any] | None = None) -> Any:
    return api.post(f"{_one(offering)}{name}/", body or {}, format="json")


def _portal(client: Client, name: str, offering: ClassOffering, data: dict[str, Any] | None = None) -> Any:
    response = client.post(reverse(f"classes:{name}", kwargs={"pk": offering.pk}), data or {})
    assert response.status_code == 302, name
    return response


class Sent:
    """What one step sent: the emails (to, subject), the bell rows by trigger, and whom Eventbrite was synced for."""

    def __init__(self, capture: Any, sync: MagicMock | None, act: Callable[[], Any]) -> None:
        mail.outbox = []
        last = Notification.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        synced_before = sync.call_count if sync is not None else 0
        with capture(execute=True):
            self.answer = act()
        self.mail = sorted((tuple(message.to), message.subject) for message in mail.outbox)
        self.bells = sorted(Notification.objects.filter(pk__gt=last).values_list("trigger", flat=True))
        self.synced = [] if sync is None else [call.args[0].pk for call in sync.call_args_list[synced_before:]]


def _same(portal: Sent, api: Sent, portal_class: ClassOffering, api_class: ClassOffering) -> None:
    """The API path sent and synced exactly what the portal path did, each for its own class."""
    assert api.mail == portal.mail
    assert api.bells == portal.bells
    assert [pk == api_class.pk for pk in api.synced] == [pk == portal_class.pk for pk in portal.synced]
    assert len(api.synced) == len(portal.synced)


def describe_submit():
    def it_sends_a_ready_draft_to_review_as_the_portal_does(
        api: APIClient, make: Any, teacher: Member, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(), make()
        instructor = Client()
        instructor.force_login(teacher.user)

        portal = Sent(
            django_capture_on_commit_callbacks, None, lambda: _portal(instructor, "teach_class_submit", by_portal)
        )
        sent = Sent(django_capture_on_commit_callbacks, None, lambda: _step(api, by_api, "submit"))

        assert sent.answer.status_code == 200
        assert sent.answer.json()["status"] == "pending"
        assert sent.mail == portal.mail
        assert any(TEACHER in to for to, _subject in sent.mail)
        assert sent.bells == portal.bells
        for offering in (by_portal, by_api):
            offering.refresh_from_db()
            assert offering.status == Status.PENDING
            assert list(offering.approvals.values_list("role", "decision")) == [(ClassApproval.Role.ADMIN, "")]

    def it_refuses_an_unready_draft_with_each_item_it_owes(api: APIClient, make: Any):
        offering = make(dated=False)

        response = _step(api, offering, "submit")

        assert response.status_code == 409
        assert response.json() == {
            "detail": "Not ready to submit: Add at least one date.",
            "readiness": [{"label": "Dates", "hint": "Add at least one date."}],
        }
        offering.refresh_from_db()
        assert offering.status == Status.DRAFT
        assert not offering.approvals.exists()
        assert mail.outbox == []

    def it_refuses_a_class_already_in_review(api: APIClient, make: Any):
        offering = make(Status.PENDING)

        response = _step(api, offering, "submit")

        assert response.status_code == 409
        assert response.json() == {"detail": "This class has already been submitted and is waiting for review."}

    def it_refuses_a_live_class_naming_its_status(api: APIClient, make: Any):
        response = _step(api, make(Status.PUBLISHED), "submit")

        assert response.json() == {"detail": "Only a draft can be submitted for review. This class is published."}


def describe_approve():
    @pytest.fixture
    def pending(make: Any, teacher: Member) -> Callable[..., ClassOffering]:
        def build(**kwargs: Any) -> ClassOffering:
            offering = make(**kwargs)
            offering.submit_for_review(teacher.user)
            return offering

        return build

    def it_publishes_and_emails_the_instructor_as_the_approve_button_does(
        api: APIClient, portal: Client, pending: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        # Opted into Eventbrite, so the publish queues the listing that ``sync`` records.
        by_portal, by_api = pending(eventbrite_enabled=True), pending(eventbrite_enabled=True)

        clicked = Sent(
            django_capture_on_commit_callbacks, sync, lambda: _portal(portal, "admin_class_approve", by_portal)
        )
        sent = Sent(django_capture_on_commit_callbacks, sync, lambda: _step(api, by_api, "approve"))

        assert sent.answer.status_code == 200
        assert sent.answer.json()["status"] == "published"
        assert ((TEACHER,), f"Your class '{TITLE}' is live!") in sent.mail
        _same(clicked, sent, by_portal, by_api)
        assert sent.synced == [by_api.pk]
        by_api.refresh_from_db()
        assert by_api.approvals.get().decision == ClassApproval.Decision.APPROVED

    def it_closes_an_open_guild_lead_review(api: APIClient, make: Any, teacher: Member):
        lead = MemberFactory()
        offering = make(category=CategoryFactory(guild=GuildFactory(name="Wood Guild", guild_lead=lead)))
        offering.submit_for_review(teacher.user)
        assert offering.approvals.get().role == ClassApproval.Role.GUILD_LEAD

        response = _step(api, offering, "approve")

        assert response.json()["status"] == "published"
        assert not offering.approvals.filter(decision="").exists()
        assert offering.approvals.get(role=ClassApproval.Role.ADMIN).decision == ClassApproval.Decision.APPROVED

    def it_refuses_a_draft(api: APIClient, make: Any):
        response = _step(api, make(), "approve")

        assert response.status_code == 409
        assert response.json() == {"detail": "Only pending classes can be approved; got draft."}

    def it_refuses_an_unready_class_in_review_with_each_item_it_owes(api: APIClient, make: Any):
        offering = make(Status.PENDING, dated=False)

        response = _step(api, offering, "approve")

        assert response.status_code == 409
        assert response.json() == {
            "detail": "Not ready to publish: Add at least one date.",
            "readiness": [{"label": "Dates", "hint": "Add at least one date."}],
        }
        offering.refresh_from_db()
        assert offering.status == Status.PENDING
        assert mail.outbox == []


def _composer_publish(offering: ClassOffering) -> dict[str, Any]:
    """The admin composer's POST for ``offering`` as saved, with Publish clicked."""
    data = {key: value for key, value in composer_post(class_form(offering, {})).items() if value is not None}
    data["category"] = offering.category_id
    data["also_listed_under"] = []
    data["price_cents"] = f"{offering.price_cents / 100:.2f}"
    rows = session_rows(offering)
    data.update({"sessions-TOTAL_FORMS": len(rows), "sessions-INITIAL_FORMS": len(rows)})
    for index, row in enumerate(rows):
        data[f"sessions-{index}-id"] = row["id"]
        data[f"sessions-{index}-starts_at"] = timezone.localtime(row["starts_at"]).strftime("%Y-%m-%dT%H:%M")
        data[f"sessions-{index}-ends_at"] = timezone.localtime(row["ends_at"]).strftime("%Y-%m-%dT%H:%M")
    assert faq_rows(offering) == []
    data.update({"faq-TOTAL_FORMS": 0, "faq-INITIAL_FORMS": 0, "action": "publish"})
    return data


def describe_publish():
    def it_puts_a_ready_draft_live_as_the_composers_publish_does(
        api: APIClient,
        portal: Client,
        make: Any,
        admin: Member,
        sync: MagicMock,
        django_capture_on_commit_callbacks: Any,
    ):
        # Opted into Eventbrite, so the publish queues the listing that ``sync`` records.
        by_portal, by_api = make(eventbrite_enabled=True), make(eventbrite_enabled=True)

        clicked = Sent(
            django_capture_on_commit_callbacks,
            sync,
            lambda: portal.post(
                reverse("classes:teach_class_edit", kwargs={"pk": by_portal.pk}), _composer_publish(by_portal)
            ),
        )
        sent = Sent(django_capture_on_commit_callbacks, sync, lambda: _step(api, by_api, "publish"))

        assert clicked.answer["Location"] == reverse("classes:teach_class_detail", kwargs={"pk": by_portal.pk})
        assert sent.answer.status_code == 200
        assert sent.answer.json()["status"] == "published"
        _same(clicked, sent, by_portal, by_api)
        assert sent.synced == [by_api.pk]
        for offering in (by_portal, by_api):
            offering.refresh_from_db()
            assert (offering.status, offering.approved_by) == (Status.PUBLISHED, admin.user)
            assert not offering.approvals.exists()

    def it_refuses_a_class_in_review(api: APIClient, make: Any, sync: MagicMock):
        offering = make(Status.PENDING)

        response = _step(api, offering, "publish")

        assert response.status_code == 409
        assert response.json() == {"detail": ONLY_A_DRAFT_PUBLISHES}
        assert sync.call_count == 0

    def it_refuses_an_unready_draft_with_each_item_it_owes(api: APIClient, make: Any):
        offering = make(dated=False, gallery=0)

        response = _step(api, offering, "publish")

        assert response.status_code == 409
        assert response.json() == {
            "detail": "Not ready to publish: Add one gallery photo. Add at least one date.",
            "readiness": [
                {"label": "Gallery photo", "hint": "Add one gallery photo."},
                {"label": "Dates", "hint": "Add at least one date."},
            ],
        }
        offering.refresh_from_db()
        assert offering.status == Status.DRAFT


def describe_cancel():
    def _signups(offering: ClassOffering) -> Registration:
        RegistrationFactory(class_offering=offering, email=FREE, status=Registration.Status.CONFIRMED)
        return RegistrationFactory(
            class_offering=offering,
            email=PAID,
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=5000,
            stripe_payment_id=f"pi_1794_{offering.pk}",
            confirmed_at=timezone.now(),
        )

    def it_tells_and_refunds_everyone_as_the_cancel_box_does(
        api: APIClient, portal: Client, make: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(Status.PUBLISHED), make(Status.PUBLISHED)
        paid_portal, paid_api = _signups(by_portal), _signups(by_api)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            clicked = Sent(
                django_capture_on_commit_callbacks,
                sync,
                lambda: _portal(
                    portal, "teach_class_cancel", by_portal, {"reason": "The kiln broke.", "refund_paid": "on"}
                ),
            )
            assert refund.call_count == 1
            sent = Sent(
                django_capture_on_commit_callbacks,
                sync,
                lambda: _step(api, by_api, "cancel", {"reason": "The kiln broke.", "refund_paid": True}),
            )
            assert refund.call_count == 2

        assert sent.answer.status_code == 200
        assert sent.answer.json()["status"] == "cancelled"
        assert sent.answer.json()["refunds"] == {"refunded": 1, "left_for_refunders": 0}
        assert any(PAID in to for to, _subject in sent.mail)
        assert any(FREE in to for to, _subject in sent.mail)
        _same(clicked, sent, by_portal, by_api)
        assert sent.synced == [by_api.pk]
        for offering, paid in ((by_portal, paid_portal), (by_api, paid_api)):
            offering.refresh_from_db()
            assert (offering.status, offering.cancellation_reason) == (Status.CANCELLED, "The kiln broke.")
            refunded = paid.refunds.get()
            assert refunded.status == PaymentRefund.Status.SUCCEEDED
            assert refunded.share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE

    def it_leaves_refunds_to_the_roster_when_refund_paid_is_false(
        api: APIClient, portal: Client, make: Any, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(Status.PUBLISHED), make(Status.PUBLISHED)
        paid_portal, paid_api = _signups(by_portal), _signups(by_api)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            clicked = Sent(
                django_capture_on_commit_callbacks,
                None,
                lambda: _portal(portal, "teach_class_cancel", by_portal, {"reason": "The kiln broke."}),
            )
            sent = Sent(
                django_capture_on_commit_callbacks,
                None,
                lambda: _step(api, by_api, "cancel", {"reason": "The kiln broke.", "refund_paid": False}),
            )

        assert sent.answer.json()["status"] == "cancelled"
        assert sent.answer.json()["refunds"] == {"refunded": 0, "left_for_refunders": 1}
        assert refund.call_count == 0
        assert not paid_portal.refunds.exists() and not paid_api.refunds.exists()
        # The same notices, plus the refunders' one: the admin who clicked is on the page, nobody is here.
        assert NOTICE not in clicked.bells
        assert [bell for bell in sent.bells if bell != NOTICE] == clicked.bells
        assert NOTICE in sent.bells
        assert all(message in sent.mail for message in clicked.mail)

    def it_refunds_the_site_signups_and_leaves_the_rest_to_the_refunders(
        api: APIClient, make: Any, django_capture_on_commit_callbacks: Any
    ):
        offering = make(Status.PUBLISHED)
        paid = _signups(offering)
        ticket = RegistrationFactory(
            class_offering=offering,
            email="ticket-1794@example.com",
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=5000,
            source=RegistrationSource.EVENTBRITE,
        )

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            sent = Sent(
                django_capture_on_commit_callbacks,
                None,
                lambda: _step(api, offering, "cancel", {"reason": "The kiln broke.", "refund_paid": True}),
            )

        assert sent.answer.json()["refunds"] == {"refunded": 1, "left_for_refunders": 1}
        assert refund.call_count == 1
        assert paid.refunds.get().status == PaymentRefund.Status.SUCCEEDED
        assert not ticket.refunds.exists()
        assert Notification.objects.filter(trigger=NOTICE).count() == 1

    def it_tells_the_refunders_once_when_the_canceller_teaches_the_class(
        api: APIClient, make: Any, admin: Member, teacher: Member, django_capture_on_commit_callbacks: Any
    ):
        offering = make(Status.PUBLISHED)
        offering.set_instructors([teacher, admin])
        _signups(offering)

        sent = Sent(
            django_capture_on_commit_callbacks,
            None,
            lambda: _step(api, offering, "cancel", {"reason": "The kiln broke.", "refund_paid": False}),
        )

        assert sent.answer.json()["refunds"] == {"refunded": 0, "left_for_refunders": 1}
        assert Notification.objects.filter(trigger=NOTICE).count() == 1

    def it_tells_the_refunders_when_a_superuser_with_no_member_cancels(
        admin: Member, make: Any, django_capture_on_commit_callbacks: Any
    ):
        with mute_signals(post_save):
            root = User.objects.create(
                username="root-1794", email="root-1794@example.com", is_superuser=True, first_name="Rae"
            )
        offering = make(Status.PUBLISHED)
        _signups(offering)

        sent = Sent(
            django_capture_on_commit_callbacks,
            None,
            lambda: _step(_token_client(root), offering, "cancel", {"reason": "The kiln broke.", "refund_paid": False}),
        )

        assert sent.answer.status_code == 200
        assert Notification.objects.filter(trigger=NOTICE, user=admin.user).count() == 1

    @pytest.mark.parametrize(
        "body", [{"refund_paid": True}, {"reason": "   ", "refund_paid": True}, {"reason": "", "refund_paid": False}]
    )
    def it_requires_a_reason_in_the_forms_words(api: APIClient, make: Any, body: dict[str, Any]):
        offering = make(Status.PUBLISHED)

        response = _step(api, offering, "cancel", body)

        assert response.status_code == 400
        assert response.json() == {"reason": ["Please tell people why."]}
        offering.refresh_from_db()
        assert offering.status == Status.PUBLISHED
        assert mail.outbox == []

    def it_refuses_a_blank_reason_from_any_caller_as_a_lifecycle_refusal(admin: Member, make: Any):
        offering = make(Status.PUBLISHED)

        with pytest.raises(LifecycleRefused, match="A cancellation reason is required."):
            lifecycle_actions.cancel(
                offering, admin.user, "   ", refund_ticked=False, may_refund=True, full_refunder=True
            )
        offering.refresh_from_db()
        assert offering.status == Status.PUBLISHED

    def it_refuses_a_cancel_that_does_not_say_whether_to_refund(
        api: APIClient, make: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        offering = make(Status.PUBLISHED)
        paid = _signups(offering)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            sent = Sent(
                django_capture_on_commit_callbacks,
                sync,
                lambda: _step(api, offering, "cancel", {"reason": "The kiln broke."}),
            )

        assert sent.answer.status_code == 400
        assert sent.answer.json() == {"refund_paid": ["This field is required."]}
        offering.refresh_from_db()
        assert (offering.status, offering.cancellation_reason) == (Status.PUBLISHED, "")
        assert refund.call_count == 0
        assert not paid.refunds.exists()
        assert (sent.mail, sent.bells, sent.synced) == ([], [], [])

    def it_refuses_a_reason_over_the_forms_limit(api: APIClient, make: Any):
        response = _step(api, make(Status.PUBLISHED), "cancel", {"reason": "x" * 301, "refund_paid": True})

        assert response.status_code == 400
        assert list(response.json()) == ["reason"]

    @pytest.mark.parametrize(
        ("body", "field", "message"),
        [
            ({"reason": "Sick", "refund_paid": "maybe"}, "refund_paid", "Must be a valid boolean."),
            ({"reason": "Sick", "refund_paid": True, "notify": False}, "notify", NOT_WRITABLE),
        ],
    )
    def it_refuses_a_field_it_cannot_take(api: APIClient, make: Any, body: dict[str, Any], field: str, message: str):
        response = _step(api, make(Status.PUBLISHED), "cancel", body)

        assert response.status_code == 400
        assert response.json() == {field: [message]}

    def it_refuses_a_class_that_is_not_live(api: APIClient, make: Any):
        response = _step(api, make(), "cancel", {"reason": "Sick", "refund_paid": True})

        assert response.status_code == 409
        assert response.json() == {"detail": "Only published classes can be cancelled; got draft."}

    def it_refuses_a_class_that_has_already_happened(api: APIClient, make: Any):
        offering = make(Status.PUBLISHED, dated=False)
        ClassSessionFactory(class_offering=offering, starts_at=_at(-5), ends_at=_at(-5, 2))

        response = _step(api, offering, "cancel", {"reason": "Sick", "refund_paid": True})

        assert response.status_code == 409
        assert response.json() == {"detail": "This class has already happened."}


def describe_refund_authority_on_cancel():
    """Refund all through the API follows the portal's rule for who may refund, read from the token's user."""

    def _paid(offering: ClassOffering) -> Registration:
        return RegistrationFactory(
            class_offering=offering,
            email=PAID,
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=5000,
            stripe_payment_id=f"pi_1794_{offering.pk}",
            confirmed_at=timezone.now(),
        )

    def it_refuses_refund_all_from_an_invited_admin_who_is_not_locked_out(api: APIClient, admin: Member, make: Any):
        Member.objects.filter(pk=admin.pk).update(status=Member.Status.INVITED)
        offering = make(Status.PUBLISHED)
        paid = _paid(offering)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            response = _step(api, offering, "cancel", {"reason": "The kiln broke.", "refund_paid": True})

        assert response.status_code == 403
        assert response.json() == {"detail": NO_REFUND_AUTHORITY}
        offering.refresh_from_db()
        assert (offering.status, offering.cancellation_reason) == (Status.PUBLISHED, "")
        assert refund.call_count == 0
        assert not paid.refunds.exists()
        assert mail.outbox == []

    def it_lets_an_invited_admin_cancel_and_leave_the_refunds(api: APIClient, admin: Member, make: Any):
        Member.objects.filter(pk=admin.pk).update(status=Member.Status.INVITED)
        offering = make(Status.PUBLISHED)
        paid = _paid(offering)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            response = _step(api, offering, "cancel", {"reason": "The kiln broke.", "refund_paid": False})

        assert response.status_code == 200
        assert response.json()["refunds"] == {"refunded": 0, "left_for_refunders": 1}
        assert refund.call_count == 0
        assert not paid.refunds.exists()

    def it_refunds_for_an_active_admin(api: APIClient, admin: Member, make: Any):
        assert Member.objects.get(pk=admin.pk).status == Member.Status.ACTIVE
        offering = make(Status.PUBLISHED)
        paid = _paid(offering)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded):
            response = _step(api, offering, "cancel", {"reason": "The kiln broke.", "refund_paid": True})

        assert response.json()["refunds"] == {"refunded": 1, "left_for_refunders": 0}
        assert paid.refunds.get().share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE

    def it_refunds_for_a_superuser_with_no_member(make: Any):
        with mute_signals(post_save):
            root = User.objects.create(username="root-nomember-1794", is_superuser=True)
        offering = make(Status.PUBLISHED)
        paid = _paid(offering)

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded):
            response = _step(
                _token_client(root), offering, "cancel", {"reason": "The kiln broke.", "refund_paid": True}
            )

        assert response.status_code == 200
        assert response.json()["refunds"] == {"refunded": 1, "left_for_refunders": 0}
        assert paid.refunds.get().status == PaymentRefund.Status.SUCCEEDED

    def it_keeps_a_refunds_holder_who_is_not_an_admin_out_of_the_api(make: Any):
        member = _with_user(MemberFactory(), "refunder")
        member.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        offering = make(Status.PUBLISHED)

        response = _step(_token_client(member.user), offering, "cancel", {"reason": "Sick", "refund_paid": True})

        assert response.status_code == 403
        assert response.json() != {"detail": NO_REFUND_AUTHORITY}
        offering.refresh_from_db()
        assert offering.status == Status.PUBLISHED


LOCKED = [Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.GUEST]


def describe_a_locked_out_account():
    """The portal locks a Former, Suspended or Guest member out of every members page; the API refuses their token."""

    @pytest.fixture
    def routes(make: Any) -> list[tuple[str, str, dict[str, Any]]]:
        offering = make(Status.PUBLISHED)
        session = offering.sessions.get()
        faq = ClassFaqFactory(class_offering=offering)
        question = RegistrationQuestion.objects.create(prompt="Anything else?")
        one = _one(offering)
        questions = f"{LIST}questions/"
        manage = [
            ("get", LIST, {}),
            ("post", LIST, {}),
            ("get", one, {}),
            ("patch", one, {}),
            ("delete", one, {}),
            ("post", f"{one}sessions/", {}),
            ("patch", f"{one}sessions/{session.pk}/", {}),
            ("delete", f"{one}sessions/{session.pk}/", {}),
            ("post", f"{one}faqs/", {}),
            ("patch", f"{one}faqs/{faq.pk}/", {}),
            ("delete", f"{one}faqs/{faq.pk}/", {}),
            ("post", f"{one}faqs/reorder/", {}),
            ("get", questions, {}),
            ("post", questions, {}),
            ("get", f"{questions}{question.pk}/", {}),
            ("patch", f"{questions}{question.pk}/", {}),
            ("delete", f"{questions}{question.pk}/", {}),
            ("post", f"{questions}reorder/", {}),
            ("post", f"{one}cancel/", {"reason": "The kiln broke.", "refund_paid": True}),
            ("post", f"{one}cancel/", {"reason": "The kiln broke.", "refund_paid": False}),
        ]
        steps = [("post", f"{one}{name}/", {}) for name in STEPS if name != "cancel"]
        others = [("post", "/api/v1/members/", {}), ("get", "/api/v1/guilds/", {})]
        return [*manage, *steps, *others]

    def _refused(client: APIClient, routes: list[tuple[str, str, dict[str, Any]]], status: str) -> None:
        for method, url, body in routes:
            response = getattr(client, method)(url, body, format="json")
            assert response.status_code == 403, (method, url)
            assert response.json() == {"detail": LOCKED_OUT.format(status=status)}, (method, url)

    @pytest.mark.parametrize("status", LOCKED)
    def it_refuses_an_admins_token_on_every_route_reads_included(
        admin: Member, routes: list[tuple[str, str, dict[str, Any]]], status: str
    ):
        Member.objects.filter(pk=admin.pk).update(status=status)
        _paid_signup = RegistrationFactory(
            class_offering=ClassOffering.objects.get(),
            email=PAID,
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=5000,
            stripe_payment_id="pi_1794_locked",
            confirmed_at=timezone.now(),
        )

        with patch("billing.stripe_utils.create_refund", side_effect=_succeeded) as refund:
            _refused(_token_client(User.objects.get(pk=admin.user.pk)), routes, status)

        assert refund.call_count == 0
        assert ClassOffering.objects.get().status == Status.PUBLISHED
        assert ClassOffering.objects.count() == 1
        assert mail.outbox == []

    @pytest.mark.parametrize("status", LOCKED)
    def it_refuses_a_superuser_whose_member_is_locked_out(routes: list[tuple[str, str, dict[str, Any]]], status: str):
        member = _with_user(MemberFactory(status=status), "root")
        User.objects.filter(pk=member.user.pk).update(is_superuser=True)

        _refused(_token_client(User.objects.get(pk=member.user.pk)), routes, status)

        assert ClassOffering.objects.get().status == Status.PUBLISHED

    def it_refuses_a_locked_out_members_guild_read(make: Any):
        member = _with_user(MemberFactory(status=Member.Status.FORMER), "former")

        response = _token_client(member.user).get("/api/v1/guilds/")

        assert response.status_code == 403
        assert response.json() == {"detail": LOCKED_OUT.format(status=Member.Status.FORMER)}

    def it_lets_a_superuser_with_no_member_in(make: Any):
        with mute_signals(post_save):
            root = User.objects.create(username="root-free-1794", is_superuser=True)

        assert _token_client(root).get(LIST).status_code == 200
        assert _token_client(root).get("/api/v1/guilds/").status_code == 200


def describe_refund_authority_helpers():
    """The API's refund authority gives a locked-out account none, whatever else it holds."""

    @pytest.mark.parametrize("status", LOCKED)
    def it_gives_a_locked_out_superuser_refunds_holder_and_instructor_none(make: Any, teacher: Member, status: str):
        offering = make(Status.PUBLISHED)
        Member.objects.filter(pk=teacher.pk).update(status=status)
        teacher.refresh_from_db()
        teacher.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        User.objects.filter(pk=teacher.user.pk).update(is_superuser=True)
        user = User.objects.get(pk=teacher.user.pk)

        assert offering.teaches(teacher)
        assert user_has_refund_authority(user) is False
        assert user_has_class_refund_authority(user, offering) is False

    def it_gives_an_active_instructor_their_own_class_only(make: Any, teacher: Member):
        offering = make(Status.PUBLISHED)

        assert user_has_refund_authority(teacher.user) is False
        assert user_has_class_refund_authority(teacher.user, offering) is True


def describe_unpublish():
    def it_takes_a_live_class_back_to_draft_quietly_as_the_portal_does(
        api: APIClient, portal: Client, make: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(Status.PUBLISHED), make(Status.PUBLISHED)
        RegistrationFactory(class_offering=by_api, email=FREE, status=Registration.Status.CONFIRMED)
        RegistrationFactory(class_offering=by_portal, email=FREE, status=Registration.Status.CONFIRMED)

        clicked = Sent(
            django_capture_on_commit_callbacks, sync, lambda: _portal(portal, "admin_class_unpublish", by_portal)
        )
        sent = Sent(django_capture_on_commit_callbacks, sync, lambda: _step(api, by_api, "unpublish"))

        assert sent.answer.json()["status"] == "draft"
        assert sent.mail == []
        _same(clicked, sent, by_portal, by_api)
        assert sent.synced == [by_api.pk]
        by_api.refresh_from_db()
        assert (by_api.published_at, by_api.approved_by) == (None, None)
        assert by_api.registrations.get().status == Registration.Status.CONFIRMED

    def it_refuses_a_draft(api: APIClient, make: Any, sync: MagicMock):
        response = _step(api, make(), "unpublish")

        assert response.status_code == 409
        assert response.json() == {"detail": "Only a published class can be taken back to draft; got draft."}
        assert sync.call_count == 0


def describe_archive():
    def it_archives_quietly_as_the_portal_does(
        api: APIClient, portal: Client, make: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(Status.PUBLISHED), make(Status.PUBLISHED)

        clicked = Sent(
            django_capture_on_commit_callbacks, sync, lambda: _portal(portal, "admin_class_archive", by_portal)
        )
        sent = Sent(django_capture_on_commit_callbacks, sync, lambda: _step(api, by_api, "archive"))

        assert sent.answer.json()["status"] == "archived"
        assert sent.mail == []
        _same(clicked, sent, by_portal, by_api)
        assert sent.synced == [by_api.pk]

    def it_refuses_an_upcoming_class_with_people_booked(api: APIClient, make: Any, sync: MagicMock):
        offering = make(Status.PUBLISHED)
        RegistrationFactory(class_offering=offering, email=FREE, status=Registration.Status.CONFIRMED)

        response = _step(api, offering, "archive")

        assert response.status_code == 409
        assert response.json() == {
            "detail": "Cancel this class instead. It has upcoming dates and 1 active registrations."
        }
        offering.refresh_from_db()
        assert offering.status == Status.PUBLISHED
        assert sync.call_count == 0


def describe_restore():
    def it_brings_an_archived_class_back_as_a_draft_as_the_portal_does(
        api: APIClient, portal: Client, make: Any, sync: MagicMock, django_capture_on_commit_callbacks: Any
    ):
        by_portal, by_api = make(Status.ARCHIVED), make(Status.ARCHIVED)

        clicked = Sent(
            django_capture_on_commit_callbacks, sync, lambda: _portal(portal, "admin_class_restore", by_portal)
        )
        sent = Sent(django_capture_on_commit_callbacks, sync, lambda: _step(api, by_api, "restore"))

        assert sent.answer.json()["status"] == "draft"
        _same(clicked, sent, by_portal, by_api)
        by_portal.refresh_from_db()
        assert by_portal.status == Status.DRAFT

    def it_refuses_a_class_that_is_not_archived(api: APIClient, make: Any):
        response = _step(api, make(Status.PUBLISHED), "restore")

        assert response.status_code == 409
        assert response.json() == {"detail": "Only archived classes can be restored; got published."}


def _shape(offering: ClassOffering) -> tuple[Any, ...]:
    """What a copy carries, beside its own id and slug."""
    offering.refresh_from_db()
    return (
        offering.title,
        offering.status,
        offering.grouping_key == "",
        [member.pk for member in offering.instructor_list],
        offering.sessions.count(),
        offering.gallery_images.count(),
        offering.description,
    )


def describe_duplicate():
    def it_copies_the_class_into_a_new_draft_as_the_portal_does(
        api: APIClient, portal: Client, make: Any, teacher: Member
    ):
        source = make(Status.PUBLISHED)
        _portal(portal, "admin_class_duplicate", source)
        by_portal = ClassOffering.objects.exclude(pk=source.pk).get()

        response = _step(api, source, "duplicate")

        assert response.status_code == 201
        copy = ClassOffering.objects.get(pk=response.json()["id"])
        assert copy.pk not in (source.pk, by_portal.pk)
        assert response.json()["title"] == f"{TITLE} (copy)"
        assert _shape(copy) == _shape(by_portal)
        assert _shape(copy)[1:5] == (Status.DRAFT, False, [teacher.pk], 0)
        assert copy.class_record_id != source.class_record_id
        source.refresh_from_db()
        assert source.status == Status.PUBLISHED

    def it_answers_404_for_no_such_class(api: APIClient):
        assert api.post(f"{LIST}987654/duplicate/", {}, format="json").status_code == 404


def describe_duplicate_as_new_run():
    def it_adds_an_undated_draft_run_of_the_same_class_as_the_portal_does(api: APIClient, portal: Client, make: Any):
        source = make(Status.PUBLISHED)
        _portal(portal, "teach_class_duplicate_run", source)
        by_portal = ClassOffering.objects.exclude(pk=source.pk).get()

        response = _step(api, source, "duplicate-as-new-run")

        assert response.status_code == 201
        run = ClassOffering.objects.get(pk=response.json()["id"])
        assert response.json()["title"] == TITLE
        assert response.json()["sessions"] == []
        assert _shape(run) == _shape(by_portal)
        assert run.grouping_key == source.grouping_key
        assert run.status == Status.DRAFT


def describe_delete():
    def _listed(make: Any) -> ClassOffering:
        return make(
            Status.PUBLISHED,
            eventbrite_enabled=True,
            eventbrite_event_id="123",
            eventbrite_ticket_class_id="456",
            eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED,
        )

    def it_ends_the_eventbrite_listing_and_then_deletes_as_the_portal_does(
        api: APIClient, portal: Client, make: Any, eventbrite: MagicMock
    ):
        by_portal = _listed(make)
        _portal(portal, "admin_class_delete", by_portal)
        portal_calls = [call[0] for call in eventbrite.method_calls]
        eventbrite.reset_mock()
        by_api = _listed(make)

        response = api.delete(_one(by_api))

        assert response.status_code == 204
        eventbrite.unpublish.assert_called_once_with("123")
        assert [call[0] for call in eventbrite.method_calls] == portal_calls
        assert not ClassOffering.objects.filter(pk__in=[by_portal.pk, by_api.pk]).exists()

    def it_refuses_a_class_with_any_registration_even_a_cancelled_one(api: APIClient, make: Any, eventbrite: MagicMock):
        offering = _listed(make)
        RegistrationFactory(class_offering=offering, email=FREE, status=Registration.Status.CANCELLED)

        response = api.delete(_one(offering))

        assert response.status_code == 409
        assert response.json() == {"detail": "Can't delete — this class has registrations. Archive it instead."}
        assert ClassOffering.objects.filter(pk=offering.pk).exists()
        assert eventbrite.mock_calls == []

    def it_keeps_the_class_when_eventbrite_will_not_end_the_listing(api: APIClient, make: Any, eventbrite: MagicMock):
        eventbrite.unpublish.side_effect = EventbriteError("POST unpublish: 503 busy", 503)
        offering = _listed(make)

        response = api.delete(_one(offering))

        assert response.status_code == 409
        assert response.json() == {
            "detail": "Can't delete yet: the Eventbrite listing could not be ended (POST unpublish: 503 busy). "
            "Try again, or archive the class."
        }
        assert ClassOffering.objects.filter(pk=offering.pk).exists()

    def it_answers_404_for_no_such_class(api: APIClient):
        assert api.delete(f"{LIST}987654/").status_code == 404


def describe_who_may_take_a_step():
    @pytest.fixture
    def routes(make: Any) -> list[tuple[str, str, ClassOffering]]:
        offering = make(Status.PUBLISHED)
        steps = [("post", f"{_one(offering)}{name}/", offering) for name in STEPS]
        return [*steps, ("delete", _one(offering), offering)]

    def it_asks_a_visitor_with_no_token_to_sign_in(routes: list[tuple[str, str, ClassOffering]]):
        for method, url, _offering in routes:
            assert getattr(APIClient(), method)(url, {"reason": "Sick"}, format="json").status_code == 401, url

    @pytest.mark.parametrize("role", ["member", "instructor", "guild_lead"])
    def it_refuses_every_token_but_an_admins(role: str, routes: list[tuple[str, str, ClassOffering]], teacher: Member):
        member = _with_user(MemberFactory(), role)
        if role == "instructor":
            # The class's own instructor, who may cancel it in the portal: not through the API.
            member = teacher
        if role == "guild_lead":
            guild = GuildFactory(name="Wood Guild", guild_lead=member)
            ClassOffering.objects.filter(pk=routes[0][2].pk).update(category=CategoryFactory(guild=guild))
        client = _token_client(member.user)

        for method, url, _offering in routes:
            assert getattr(client, method)(url, {"reason": "Sick"}, format="json").status_code == 403, (method, url)
        offering = routes[0][2]
        offering.refresh_from_db()
        assert offering.status == Status.PUBLISHED
        assert ClassOffering.objects.count() == 1
        assert mail.outbox == []

    def it_lets_a_superuser_take_a_step(make: Any):
        member = _with_user(MemberFactory(), "root")
        User.objects.filter(pk=member.user.pk).update(is_superuser=True)

        assert _step(_token_client(member.user), make(Status.ARCHIVED), "restore").status_code == 200


def describe_schema():
    def it_documents_every_step_for_an_admin_token(api: APIClient):
        paths = api.get("/api/v1/schema/", {"format": "json"}).json()["paths"]

        for name in STEPS:
            operation = paths[f"{LIST}{{id}}/{name}/"]["post"]
            assert operation["description"].startswith("Auth: an admin token."), name
        assert paths[f"{LIST}{{id}}/"]["delete"]["description"].startswith("Auth: an admin token.")
        assert "409" in paths[f"{LIST}{{id}}/submit/"]["post"]["responses"]
