"""Specs for ErrorAlertFingerprint (#1693): the cross process "once per 6 hours" throttle for error alerts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from core.factories import ErrorAlertFingerprintFactory
from core.models import ErrorAlertFingerprint

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
WINDOW = timedelta(hours=6)
FINGERPRINT = "a" * 64


def describe_claim():
    def it_posts_the_first_occurrence_and_remembers_it():
        assert ErrorAlertFingerprint.objects.claim(FINGERPRINT, "ValueError in classes.models", NOW, WINDOW) == 0

        row = ErrorAlertFingerprint.objects.get(fingerprint=FINGERPRINT)
        assert (row.label, row.last_posted_at, row.seen_since_post) == ("ValueError in classes.models", NOW, 0)

    def it_stays_quiet_inside_the_window_and_counts_the_occurrence():
        ErrorAlertFingerprintFactory(fingerprint=FINGERPRINT, last_posted_at=NOW, seen_since_post=2)

        assert (
            ErrorAlertFingerprint.objects.claim(FINGERPRINT, "x", NOW + timedelta(hours=5, minutes=59), WINDOW) is None
        )

        row = ErrorAlertFingerprint.objects.get(fingerprint=FINGERPRINT)
        assert (row.last_posted_at, row.seen_since_post) == (NOW, 3)

    def it_posts_again_once_the_window_passes_with_the_count_and_starts_a_new_window():
        ErrorAlertFingerprintFactory(fingerprint=FINGERPRINT, last_posted_at=NOW, seen_since_post=4)
        later = NOW + WINDOW

        assert ErrorAlertFingerprint.objects.claim(FINGERPRINT, "x", later, WINDOW) == 4

        row = ErrorAlertFingerprint.objects.get(fingerprint=FINGERPRINT)
        assert (row.last_posted_at, row.seen_since_post) == (later, 0)

    def it_cuts_a_long_label_to_the_column():
        ErrorAlertFingerprint.objects.claim(FINGERPRINT, "L" * 250, NOW, WINDOW)

        assert len(ErrorAlertFingerprint.objects.get(fingerprint=FINGERPRINT).label) == 200


def describe_str():
    def it_names_the_error_and_its_count():
        row = ErrorAlertFingerprintFactory(label="KeyError in core.tasks", last_posted_at=NOW, seen_since_post=3)

        assert str(row) == "KeyError in core.tasks (seen 3 more since 2026-12-13 18:00)"
