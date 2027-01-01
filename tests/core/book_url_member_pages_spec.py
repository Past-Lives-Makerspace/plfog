"""BDD specs: a link the classes site cannot serve is built on the members host.

The classes host (``BOOK_BASE_URL``) 404s every ``MEMBER_ONLY_PATH_PREFIXES`` path, the
teach and admin pages included. Eleven staff alerts (oversold, duplicate payment, refund
split, review requests, edit links...) built their link with ``book_absolute_url`` and so
sent staff to a "page not found" (follow-up to #1928, which fixed the roster link alone).
The helper now routes those paths to the members host, so no caller can make that link.
"""

from __future__ import annotations

import pytest
from django.conf import settings
from django.core import mail
from django.urls import reverse

from core.urls_util import book_absolute_url


def _members(path: str) -> str:
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{path}"


def _book(path: str) -> str:
    return f"{settings.BOOK_BASE_URL.rstrip('/')}{path}"


def describe_book_absolute_url():
    @pytest.mark.parametrize("prefix", settings.MEMBER_ONLY_PATH_PREFIXES)
    def it_puts_every_members_only_page_on_the_members_host(prefix):
        assert book_absolute_url(f"{prefix}x/") == _members(f"{prefix}x/")

    def it_keeps_teach_and_admin_class_pages_off_the_classes_host():
        teach = reverse("classes:teach_class_edit", kwargs={"pk": 7})
        admin = reverse("classes:admin_registration_detail", kwargs={"pk": 7})
        assert book_absolute_url(teach) == _members(teach)
        assert book_absolute_url(admin) == _members(admin)

    def it_keeps_public_class_pages_on_the_classes_host():
        assert book_absolute_url("/classes/") == _book("/classes/")
        assert book_absolute_url("/classes/pottery/") == _book("/classes/pottery/")

    def it_does_not_mistake_a_lookalike_path_for_a_members_page():
        # "/classes/teacher-spotlight/" starts with "/classes/teach" but not "/classes/teach/".
        assert book_absolute_url("/classes/teacher-spotlight/") == _book("/classes/teacher-spotlight/")


def describe_a_staff_alert():
    @pytest.mark.django_db
    def it_links_the_registration_on_the_members_host(settings):
        from classes.emails import send_eventbrite_oversold_alert
        from classes.factories import ClassOfferingFactory, RegistrationFactory, UserFactory
        from membership.models import Member

        admin = UserFactory(username="admin@example.com", email="admin@example.com").member
        admin.fog_role = Member.FogRole.ADMIN
        admin.save(update_fields=["fog_role"])
        offering = ClassOfferingFactory(title="Pottery Basics", capacity=1)
        registration = RegistrationFactory(class_offering=offering, eventbrite_attendee_id="A1", eventbrite_order_id="O1")

        send_eventbrite_oversold_alert(registration)

        detail = reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk})
        bodies = "\n".join(m.body for m in mail.outbox)
        assert _members(detail) in bodies
        assert _book(detail) not in bodies
