"""The class page's facts carry no en or em dash (QC, 2026-12-11: "Open to ages 13+ — Minors…" and "3:30 PM – 6:30 PM").

PLM's outbound copy has no en or em dashes (qc-standards); the slides, the catalog and the flyer already say "to".
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from classes.templatetags.classes_tags import session_date_range

pytestmark = pytest.mark.django_db

DASHES = re.compile("[–—]|&ndash;|&mdash;")


def _page(client: Client, **fields: object) -> str:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, **fields)
    day = (timezone.localtime() + timedelta(days=10)).replace(hour=15, minute=30, second=0, microsecond=0)
    for week in range(2):
        start = day + timedelta(days=7 * week)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=3))
    response = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug}))
    assert response.status_code == 200
    return response.content.decode()


def _facts(html: str) -> list[str]:
    """The text of every fact block on the page: prose, session times, hints."""
    return re.findall(r'class="cp-detail__(?:prose|session-time|waitlist-hint)"[^>]*>(.*?)</(?:div|p)>', html, re.S)


def describe_class_page_facts():
    def it_ends_the_age_line_with_a_full_stop_before_the_guardian_note(client: Client):
        html = _page(client, age_minimum=13, age_guardian_note="Minors 13 or older are welcome with a guardian.")
        assert "Open to ages 13+. Minors 13 or older are welcome with a guardian." in html
        assert "with a guardian.." not in html

    def it_closes_a_guardian_note_typed_without_a_full_stop(client: Client):
        html = _page(client, age_minimum=16, age_guardian_note="Under 18 needs a signed waiver")
        assert "Open to ages 16+. Under 18 needs a signed waiver." in html

    def it_reads_open_to_ages_alone_without_a_note(client: Client):
        assert "Open to ages 18+." in _page(client, age_minimum=18)

    def it_writes_session_times_with_to(client: Client):
        html = _page(client)
        assert "3:30 to 6:30 PM" in html

    def it_has_no_dash_in_any_fact(client: Client):
        html = _page(client, age_minimum=13, age_guardian_note="Minors welcome.")
        assert [fact for fact in _facts(html) if DASHES.search(fact)] == []


def describe_session_date_range():
    def it_spans_dates_with_to():
        start = timezone.now() + timedelta(days=30)
        offering = ClassOfferingFactory()
        sessions = [
            ClassSessionFactory(
                class_offering=offering, starts_at=start + timedelta(days=d), ends_at=start + timedelta(days=d, hours=2)
            )
            for d in (0, 14)
        ]
        span = session_date_range(sessions)
        assert " to " in span and not DASHES.search(span)
