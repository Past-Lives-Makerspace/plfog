"""The registration page's "How they found us" panel: the pages a sign-up opened first (Morlock, 2026-12-13)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.urls import reverse

from classes.factories import RegistrationFactory
from classes.models import RegistrationAnswer, RegistrationQuestion
from core.models import ClassVisit

pytestmark = pytest.mark.django_db


def _page(client, registration) -> str:
    return client.get(reverse("classes:admin_registration_detail", args=[registration.pk])).content.decode()


def describe_how_they_found_us():
    def it_lists_the_first_visit_and_every_page_in_pacific_time(admin_user, client):
        registration = RegistrationFactory(came_from_source="instagram", came_from_medium="social")
        ClassVisit.objects.create(
            visitor="v" * 16,
            path="/classes/",
            site="google.com",
            visited_at=datetime(2026, 12, 10, 18, 4, tzinfo=UTC),  # 10:04 AM Pacific
            registration=registration,
        )
        ClassVisit.objects.create(
            visitor="v" * 16,
            path="/classes/wheel-throwing/",
            utm_source="instagram",
            utm_medium="social",
            visited_at=datetime(2026, 12, 11, 3, 30, tzinfo=UTC),  # 7:30 PM Pacific, Dec 10
            registration=registration,
        )
        client.force_login(admin_user)

        html = _page(client, registration)

        assert "data-journey" in html
        assert "data-journey-first>Dec 10, 2026 10:04 AM" in html
        assert "<code>/classes/</code> from google.com" in html
        assert "instagram · social" in html
        assert html.count("data-journey-step") == 2
        assert "Dec 10, 7:30 PM" in html

    def it_times_each_answer_and_says_when_it_was_carried_over(admin_user, client):
        registration = RegistrationFactory()
        kept = RegistrationQuestion.objects.create(prompt="Experience?")
        fresh = RegistrationQuestion.objects.create(prompt="Why this class?", sort_order=2)
        RegistrationAnswer.objects.create(
            registration=registration, question=kept, answer_text="Some", carried_over=True
        )
        RegistrationAnswer.objects.create(registration=registration, question=fresh, answer_text="Gift")
        client.force_login(admin_user)

        html = _page(client, registration)

        assert html.count("data-journey-answer") == 2
        assert html.count("data-carried-over") == 1
        assert "Experience? — Some" in html

    def it_says_so_when_no_pages_were_recorded(admin_user, client):
        registration = RegistrationFactory()
        client.force_login(admin_user)

        html = _page(client, registration)

        assert "data-journey-empty" in html
        assert "data-journey-step" not in html
        assert "not known (no tracked link)" in html

    def it_is_shown_to_admins_only(client):
        from classes.factories import ClassOfferingFactory, InstructorFactory, UserFactory

        user = UserFactory(username="teacher@example.com")
        registration = RegistrationFactory(class_offering=ClassOfferingFactory(instructor=InstructorFactory(user=user)))
        ClassVisit.objects.create(visitor="v" * 16, path="/classes/", registration=registration)
        client.force_login(user)

        html = _page(client, registration)

        assert "data-journey" not in html
