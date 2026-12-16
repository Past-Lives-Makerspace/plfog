"""#780 part 2: the pages whose queries stopped reading ``ClassOffering.instructor`` answer from the roster.

The class here has two instructors and a blank payee column, a state production never holds. A page
still reading the column would drop a name, sort the class as nobody's, or refuse the second teacher.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, InstructorFactory, UserFactory
from classes.models import ClassApproval, ClassOffering
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def second() -> Member:
    """The class's second listed instructor, with teaching access and an account."""
    MembershipPlanFactory()
    return InstructorFactory(user=UserFactory(username="roster-second@example.com"), full_legal_name="Kim Oduya")


@pytest.fixture
def blank_column_class(second: Member) -> ClassOffering:
    """A published class two members teach, upcoming, whose payee column was blanked behind the roster's back."""
    first = InstructorFactory(full_legal_name="Ren Alvarez")
    offering = ClassOfferingFactory(
        title="Raku Firing", status=ClassOffering.Status.PUBLISHED, instructor=first, instructors=[first, second]
    )
    starts = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(instructor=None)
    offering.refresh_from_db()
    return offering


def _ok(client, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, f"{url} answered {response.status_code}"
    return response.content.decode()


def describe_a_class_whose_payee_column_is_blank():
    def it_names_both_instructors_on_the_admin_class_list(admin_user, client, blank_column_class):
        client.force_login(admin_user)
        html = _ok(client, reverse("classes:admin_classes"))
        assert "Ren Alvarez" in html and "Kim Oduya" in html

    def it_renders_the_admin_overview(admin_user, client, blank_column_class):
        client.force_login(admin_user)
        assert "Raku Firing" in _ok(client, reverse("classes:admin_overview"))

    def it_names_both_instructors_on_the_admin_preview(admin_user, client, blank_column_class):
        client.force_login(admin_user)
        html = _ok(client, reverse("classes:class_preview", kwargs={"pk": blank_column_class.pk}))
        assert "Ren Alvarez" in html and "Kim Oduya" in html

    def it_names_both_instructors_on_the_reviewers_preview(client, blank_column_class):
        approval = ClassApproval.objects.create(class_offering=blank_column_class, role=ClassApproval.Role.ADMIN)
        html = _ok(client, reverse("classes:class_review_preview", kwargs={"token": approval.token}))
        assert "Ren Alvarez" in html and "Kim Oduya" in html

    def it_opens_the_class_screen_for_the_second_instructor(client, second, blank_column_class):
        client.force_login(second.user)
        html = _ok(client, reverse("classes:teach_class_detail", kwargs={"pk": blank_column_class.pk}))
        assert "Ren Alvarez" in html and "Kim Oduya" in html

    def it_lists_the_class_on_the_second_instructors_dashboard(client, second, blank_column_class):
        client.force_login(second.user)
        assert "Raku Firing" in _ok(client, reverse("classes:teach_dashboard"))
