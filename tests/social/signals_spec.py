"""social.signals and social.tasks: the guards that keep a refresh from running when it has nothing to do."""

from __future__ import annotations

import pytest

from classes.models import ClassSession
from social import signals
from social.tasks import refresh_class_posts


@pytest.mark.django_db
def describe_refreshing_class_posts():
    def it_ignores_a_session_whose_run_is_already_gone(monkeypatch):
        queued: list[int | None] = []
        monkeypatch.setattr(signals, "_queue", queued.append)
        signals.class_session_changed(sender=ClassSession, instance=ClassSession(class_offering_id=999_999))
        assert queued == []

    def it_does_nothing_while_the_social_bucket_is_not_set_up(monkeypatch):
        from social import class_posts

        monkeypatch.setattr(class_posts, "months_for", lambda record_id: pytest.fail("should not look"))
        refresh_class_posts.call(1)


@pytest.mark.django_db
def describe_a_month_whose_classes_change():
    """A catalog left unschedulable by a class's name (render_error) is redrawn by the refresh that follows
    that class being deleted or moved to another month, even when no post of its own names the month (#1551)."""

    import datetime
    from typing import Any

    from django.utils import timezone

    from classes.factories import ClassOfferingFactory, ClassSessionFactory
    from classes.models import ClassOffering
    from social import class_posts, uploads
    from social.models import Submission

    ABSURD = "Glimmerwick " * 30

    class _Bucket:
        def put_object(self, **kwargs: Any) -> None:
            pass

    @pytest.fixture
    def bucket(settings, monkeypatch) -> None:
        settings.SOCIAL_R2_BUCKET_NAME = "plfog-social"
        settings.R2_ACCOUNT_ID = settings.R2_ACCESS_KEY_ID = settings.R2_SECRET_ACCESS_KEY = "x"
        monkeypatch.setattr(uploads, "client", lambda: _Bucket())

    def _month(ahead: int = 70) -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=ahead)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        start = datetime.datetime.combine(day, datetime.time(18), tzinfo=timezone.get_current_timezone())
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def _stuck_catalog(month: datetime.date) -> tuple[ClassOffering, ClassOffering]:
        fine = _publish(month.replace(day=5), "Pebblecrest Glazing")
        absurd = _publish(month.replace(day=9), ABSURD)
        class_posts.file_catalog(month.year, month.month)
        assert Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG).render_error
        return fine, absurd

    def it_queues_a_refresh_when_a_run_is_deleted(monkeypatch):
        queued: list[int | None] = []
        monkeypatch.setattr(signals, "_queue", queued.append)
        offering = ClassOfferingFactory()
        record_id = offering.class_record_id
        queued.clear()
        offering.delete()
        assert queued == [record_id]

    def it_redraws_the_month_a_deleted_class_left(bucket):
        month = _month()
        fine, absurd = _stuck_catalog(month)
        record_id = absurd.class_record_id
        ClassOffering.objects.filter(pk=absurd.pk).delete()
        refresh_class_posts.call(record_id)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG, plan_month=month)
        assert catalog.render_error == ""

    def it_redraws_both_months_when_a_class_moves(bucket):
        month, later = _month(), _month(110)
        fine, absurd = _stuck_catalog(month)
        _publish(later.replace(day=3), "Lanternfold Kiln Glass")
        class_posts.file_catalog(later.year, later.month)
        session = absurd.sessions.get()
        moved = datetime.datetime.combine(
            later.replace(day=12), datetime.time(18), tzinfo=timezone.get_current_timezone()
        )
        type(session).objects.filter(pk=session.pk).update(starts_at=moved, ends_at=moved + datetime.timedelta(hours=2))
        refresh_class_posts.call(absurd.class_record_id)
        catalogs = Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG)
        assert catalogs.get(plan_month=month).render_error == ""
        assert "too long for its line" in catalogs.get(plan_month=later).render_error
