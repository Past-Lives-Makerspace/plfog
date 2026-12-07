"""Specs for Plan 3 scheduled tasks: reminder emails + calendar sync."""

from __future__ import annotations

from datetime import timedelta

from django.core import mail
from django.utils import timezone

from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    RegistrationFactory,
)
from classes.models import ClassOffering, ClassSettings, Registration
from classes.tasks import class_reminder_occurrences
from core.events.scheduler import run_daily
from core.events.scheduling import daily_batch


def _due_start():
    """A session start whose 24 hour reminder falls an hour into this morning's batch."""
    return daily_batch(timezone.now())[0] + timedelta(hours=25)


def _send_reminders() -> int:
    """What a daily reminders run now sends of the class reminders."""
    return run_daily([class_reminder_occurrences], now=timezone.now())


def describe_class_reminder_occurrences():
    def it_emails_confirmed_registrants_on_the_morning_before(db, settings):
        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = _due_start()
        session = ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        registration = RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        sent = _send_reminders()
        assert sent == 1
        assert len(mail.outbox) == 1
        assert registration.email in mail.outbox[0].to
        # Dedupe now lives on EventDelivery (§2.5) keyed by the per-(registration,
        # session) period bucket — RegistrationReminder is gone.
        from core.events.registry import Channel
        from core.models import EventDelivery

        assert EventDelivery.objects.filter(
            event_key="class_reminder",
            period=f"reg:{registration.pk}:reminder:{session.pk}",
            channel=Channel.EMAIL.value,
        ).exists()

    def it_skips_pending_or_cancelled_registrations(db, settings):
        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = _due_start()
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(class_offering=offering, status=Registration.Status.PENDING)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CANCELLED)
        sent = _send_reminders()
        assert sent == 0
        assert mail.outbox == []

    def it_skips_a_class_that_is_no_longer_live(db, settings):
        """A class taken back to draft keeps its registrations, but its page is gone until
        it is live again, so a reminder would send people to a dead link."""
        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        start = _due_start()
        live = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        ClassSessionFactory(class_offering=live, starts_at=start, ends_at=start + timedelta(hours=2))
        kept = RegistrationFactory(class_offering=live, status=Registration.Status.CONFIRMED)
        pulled = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, published_at=timezone.now())
        ClassSessionFactory(class_offering=pulled, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(class_offering=pulled, status=Registration.Status.CONFIRMED)
        pulled.unpublish()
        sent = _send_reminders()
        assert sent == 1
        assert len(mail.outbox) == 1
        assert kept.email in mail.outbox[0].to

    def it_does_not_resend_reminders(db, settings):
        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = _due_start()
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        _send_reminders()
        mail.outbox.clear()
        again = _send_reminders()
        assert again == 0
        assert mail.outbox == []

    def it_ignores_sessions_beyond_the_next_morning(db):
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = timezone.now() + timedelta(days=7)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        sent = _send_reminders()
        assert sent == 0

    def it_sends_a_single_email_even_when_the_member_opted_into_reminder_email(db, settings):
        # Regression: the dedicated reminder email plus dispatch's generic email
        # used to double-send to a registrant opted into class_reminder email.
        from django.contrib.auth.models import User

        from core.models import NotificationPreference
        from membership.models import Member, MembershipPlan

        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        # A MembershipPlan must exist for the post_save signal to auto-create a Member.
        MembershipPlan.objects.create(name="Standard", monthly_price="50.00")
        user = User.objects.create_user(username="optedin@example.com", email="optedin@example.com")
        member = Member.objects.get(user=user)
        NotificationPreference.objects.create(user=user, event_key="class_reminder", channel="email", enabled=True)
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = _due_start()
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(
            class_offering=offering, status=Registration.Status.CONFIRMED, member=member, email=user.email
        )
        mail.outbox.clear()
        sent = _send_reminders()
        assert sent == 1
        assert len(mail.outbox) == 1


def describe_sync_local_class_events():
    def it_upserts_published_class_sessions_as_calendar_events(db):
        from hub.calendar_service import sync_local_class_events
        from membership.models import CalendarEvent

        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, title="Port Me")
        start = timezone.now() + timedelta(days=3)
        session = ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        count = sync_local_class_events()
        assert count == 1
        event = CalendarEvent.objects.get(uid=f"local-class-{session.pk}")
        assert event.title == "Port Me"
        assert event.source == "classes"

    def it_skips_draft_and_private_classes(db):
        from hub.calendar_service import sync_local_class_events

        draft = ClassOfferingFactory(status=ClassOffering.Status.DRAFT)
        private = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, is_private=True, slug="priv")
        start = timezone.now() + timedelta(days=3)
        ClassSessionFactory(class_offering=draft, starts_at=start, ends_at=start + timedelta(hours=2))
        ClassSessionFactory(class_offering=private, starts_at=start, ends_at=start + timedelta(hours=2))
        assert sync_local_class_events() == 0

    def it_purges_events_whose_sessions_were_removed(db):
        from hub.calendar_service import sync_local_class_events
        from membership.models import CalendarEvent

        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = timezone.now() + timedelta(days=3)
        session = ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        sync_local_class_events()
        assert CalendarEvent.objects.filter(uid=f"local-class-{session.pk}").exists()
        session.delete()
        sync_local_class_events()
        assert not CalendarEvent.objects.filter(uid=f"local-class-{session.pk}").exists()
