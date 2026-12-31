"""BDD specs for marking a flexible-class student complete from the roster.

A flexible class is booked one student at a time, so it finishes one student at a time. Before
this, Cancel class was the only way an instructor could take one down, and it emailed every
student that the class was cancelled and every admin that refunds were owed, for a class the
students had in fact finished.
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from classes.factories import ClassOfferingFactory, InstructorFactory, RegistrationFactory, UserFactory
from classes.models import ClassOffering, CmsActivity, Registration

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
FLEXIBLE = ClassOffering.SchedulingModel.FLEXIBLE


def _instructor(client, slug: str):
    user = UserFactory(username=f"{slug}@example.com")
    member = InstructorFactory(user=user, instructor_slug=slug)
    client.force_login(user)
    return member


def _flex_class(instructor, **kwargs) -> ClassOffering:
    return ClassOfferingFactory(
        instructor=instructor, scheduling_model=FLEXIBLE, status=ClassOffering.Status.PUBLISHED, **kwargs
    )


def _student(offering, **kwargs) -> Registration:
    kwargs.setdefault("status", Registration.Status.CONFIRMED)
    return RegistrationFactory(class_offering=offering, **kwargs)


def describe_mark_complete():
    def it_marks_one_student_finished_and_leaves_the_others_and_the_class_alone(client, mailoutbox):
        teacher = _instructor(client, "flex-a")
        offering = _flex_class(teacher)
        done, still_going = _student(offering), _student(offering)

        response = client.post(reverse("classes:registration_mark_complete", args=[done.pk]), headers=HTMX)

        assert response.status_code == 200
        done.refresh_from_db()
        still_going.refresh_from_db()
        offering.refresh_from_db()
        assert done.completed_at is not None
        assert done.status == Registration.Status.CONFIRMED
        assert still_going.completed_at is None
        assert offering.status == ClassOffering.Status.PUBLISHED
        assert mailoutbox == []
        assert b'data-roster-flag="completed"' in response.content
        assert b'data-roster-action="undo-complete"' in response.content
        assert CmsActivity.objects.filter(
            registration=done, kind=CmsActivity.Kind.REGISTRATION_COMPLETED, actor=teacher.user
        ).exists()

    def it_undoes_a_mark_made_by_mistake(client):
        teacher = _instructor(client, "flex-b")
        reg = _student(_flex_class(teacher))
        client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)

        response = client.post(reverse("classes:registration_undo_complete", args=[reg.pk]), headers=HTMX)

        reg.refresh_from_db()
        assert reg.completed_at is None
        assert b'data-roster-action="mark-complete"' in response.content
        assert CmsActivity.objects.filter(
            registration=reg, kind=CmsActivity.Kind.REGISTRATION_COMPLETION_UNDONE
        ).exists()

    def it_refuses_a_class_with_fixed_sessions(client):
        teacher = _instructor(client, "flex-c")
        reg = _student(ClassOfferingFactory(instructor=teacher))

        response = client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)

        reg.refresh_from_db()
        assert reg.completed_at is None
        assert "flexible class" in response.headers["HX-Trigger"]

    def it_refuses_a_student_without_a_seat(client):
        teacher = _instructor(client, "flex-d")
        reg = _student(_flex_class(teacher), status=Registration.Status.CANCELLED)

        client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)

        reg.refresh_from_db()
        assert reg.completed_at is None

    def it_refuses_marking_twice_and_undoing_an_unmarked_student(client):
        teacher = _instructor(client, "flex-e")
        reg = _student(_flex_class(teacher))
        client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)
        first = Registration.objects.get(pk=reg.pk).completed_at

        twice = client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)
        assert "already marked complete" in twice.headers["HX-Trigger"]
        assert Registration.objects.get(pk=reg.pk).completed_at == first

        other = _student(reg.class_offering)
        undo = client.post(reverse("classes:registration_undo_complete", args=[other.pk]), headers=HTMX)
        assert "isn't marked complete" in undo.headers["HX-Trigger"]

    def it_is_closed_to_another_instructor(client):
        reg = _student(_flex_class(InstructorFactory(instructor_slug="flex-owner")))
        _instructor(client, "flex-stranger")

        response = client.post(reverse("classes:registration_mark_complete", args=[reg.pk]), headers=HTMX)

        assert response.status_code == 403
        reg.refresh_from_db()
        assert reg.completed_at is None

    def it_only_takes_a_post(client):
        teacher = _instructor(client, "flex-f")
        reg = _student(_flex_class(teacher))

        assert client.get(reverse("classes:registration_mark_complete", args=[reg.pk])).status_code == 405


def describe_roster_menu():
    def it_offers_mark_complete_on_a_flexible_class_roster(client):
        teacher = _instructor(client, "flex-g")
        offering = _flex_class(teacher)
        _student(offering)

        response = client.get(reverse("classes:teach_class_registrations", args=[offering.pk]))

        assert b'data-roster-action="mark-complete"' in response.content

    def it_does_not_offer_it_on_a_class_with_fixed_sessions(client):
        teacher = _instructor(client, "flex-h")
        offering = ClassOfferingFactory(instructor=teacher, status=ClassOffering.Status.PUBLISHED)
        _student(offering)

        response = client.get(reverse("classes:teach_class_registrations", args=[offering.pk]))

        assert response.status_code == 200
        assert b'data-roster-action="mark-complete"' not in response.content


def describe_cancel_modal():
    def it_points_a_flexible_class_to_mark_complete_and_last_day_first(client):
        teacher = _instructor(client, "flex-i")
        offering = _flex_class(teacher)
        _student(offering)

        html = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()

        assert 'modal_id="cancel-class"' in html or "cancel-class" in html
        assert "data-cancel-flexible-hint" in html
        assert "Mark each one complete" in html
        assert "Last day" in html

    def it_says_nothing_extra_for_a_class_with_fixed_sessions(client):
        teacher = _instructor(client, "flex-j")
        offering = ClassOfferingFactory(instructor=teacher, status=ClassOffering.Status.PUBLISHED)

        html = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()

        assert "cancel-class" in html
        assert "data-cancel-flexible-hint" not in html
