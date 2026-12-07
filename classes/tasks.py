"""Scheduled tasks for the Classes app."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.tasks import task
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timezone import localtime

from classes.emails import _absolute_url, build_class_reminder_occurrence
from classes.models import (
    MINIMUM_SIGNUPS_WARNING_LEAD,
    ClassOffering,
    ClassSession,
    ClassSettings,
    Registration,
)
from core.events.registry import CLASS_UNDER_MINIMUM
from core.events.scheduler import ScheduledOccurrence

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)


def class_reminder_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """The class reminders due in ``[start, end)``: one per confirmed signup on a session starting
    ``reminder_hours_before`` after a moment in it (a daily reminder source).
    """
    hours_before = ClassSettings.load().reminder_hours_before or 24
    lead = timedelta(hours=hours_before)
    # Live classes only: a class an admin took back to draft (or that was cancelled or
    # archived) keeps its registrations on record, but its page is gone until it is
    # live again, so a reminder would point people at a dead link.
    sessions = ClassSession.objects.filter(
        starts_at__gte=start + lead,
        starts_at__lt=end + lead,
        class_offering__status=ClassOffering.Status.PUBLISHED,
    ).select_related("class_offering")
    for session in sessions:
        registrations = Registration.objects.filter(
            class_offering=session.class_offering,
            status=Registration.Status.CONFIRMED,
        )
        for registration in registrations:
            yield build_class_reminder_occurrence(registration, session, hours_before=hours_before)


# --- Minimum signups (#1182) ----------------------------------------------------


def build_minimum_warning_occurrence(offering: ClassOffering) -> ScheduledOccurrence:
    """The warning to a class's instructors that it is under its minimum, a day before the decision.

    ``offering`` carries the :meth:`ClassOfferingQuerySet.with_minimum_signups` annotations.
    The period is the class's own, so each instructor hears once however many ticks see it.
    """
    decided_at: datetime = offering.minimum_decided_at  # type: ignore[attr-defined]  # queryset annotation
    confirmed: int = offering.confirmed_signups  # type: ignore[attr-defined]  # queryset annotation
    minimum = offering.minimum_signups
    if minimum is None:
        raise ValueError(f"Class {offering.pk} has no minimum to warn about.")
    needed = minimum - confirmed
    manage_path = reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
    return ScheduledOccurrence(
        event_key=CLASS_UNDER_MINIMUM,
        anchor=decided_at,
        offset=-MINIMUM_SIGNUPS_WARNING_LEAD,
        context={
            "offering": offering,
            "class_title": offering.title,
            "confirmed_count": str(confirmed),
            "minimum_signups": str(minimum),
            "needed_count": str(needed),
            "cancel_at": date_format(localtime(decided_at), r"l, F j \a\t g:i A"),
            "manage_url": _absolute_url(manage_path),
        },
        period=f"offering:{offering.pk}:under-minimum",
        target=offering,
        url=manage_path,
    )


def minimum_warning_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """The under-minimum warnings due in ``[start, end)`` (a daily reminder source, #1182): classes
    still short of their minimum whose registration closes one lead (24 hours) after a moment in it.
    """
    offerings = ClassOffering.objects.under_minimum().filter(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
        minimum_decided_at__gte=start + MINIMUM_SIGNUPS_WARNING_LEAD,
        minimum_decided_at__lt=end + MINIMUM_SIGNUPS_WARNING_LEAD,
    )
    for offering in offerings:
        yield build_minimum_warning_occurrence(offering)


def cancel_classes_under_minimum(now: datetime) -> int:
    """Cancel every class the minimum decides against at ``now``; return how many were cancelled.

    A catch-up sweep (:meth:`ClassOfferingQuerySet.due_minimum_cancel`), so a missed run is
    made up on the next one. Each class is cancelled in its own transaction: one that fails is
    logged and the rest still run, then the failure is raised so the job's run record and the
    Webmaster alert show it.

    Raises:
        RuntimeError: One or more classes could not be cancelled.
    """
    cancelled = 0
    failed: list[int] = []
    for offering in ClassOffering.objects.due_minimum_cancel(now):
        try:
            if offering.cancel_for_minimum(now):
                cancelled += 1
        except Exception:
            logger.exception("Cancelling class %s for its minimum signups failed", offering.pk)
            failed.append(offering.pk)
    if failed:
        raise RuntimeError(f"Could not cancel classes under their minimum: {failed}")
    return cancelled


SELF_CANCEL_REFUND_REASON = "Cancelled by the registrant 48 or more hours before class"
"""The refund reason on a registrant's own on-time cancel (#1450), shown on its receipt and ledger row."""


@task
def refund_cancelled_class_payment(registration_id: int) -> None:
    """Refund one paid signup in full on a cancelled class, with the class's cancellation reason (#1182).

    Queued for every paid site signup when the minimum cancels a class, and for a payment that
    lands after any cancel. Skip rules and failure handling: :func:`_refund_what_is_left`.
    """
    registration = Registration.objects.select_related("class_offering").get(pk=registration_id)
    _refund_what_is_left(registration, reason=registration.class_offering.cancellation_reason)


@task
def refund_self_cancelled_payment(registration_id: int) -> None:
    """Refund what is left of a registrant's payment after they cancelled 48 or more hours ahead (#1450).

    Queued by :meth:`Registration.cancel_by_registrant`. Skips a row that is no longer CANCELLED
    when it runs: staff may have restored it, and a refund landing on a confirmed seat would flip
    it back to REFUNDED. Otherwise the skip rules and failure handling are
    :func:`_refund_what_is_left`'s, the same as a cancelled class's refund.
    """
    registration = Registration.objects.select_related("class_offering").get(pk=registration_id)
    if registration.status != Registration.Status.CANCELLED:
        return
    _refund_what_is_left(registration, reason=SELF_CANCEL_REFUND_REASON)


def _refund_what_is_left(registration: Registration, *, reason: str) -> None:
    """Refund everything left on one signup's Stripe payment, safely rerunnable.

    A signup with nothing left to refund is skipped, and so is one with a refund still PENDING
    at Stripe, which is money already on its way. A refund Stripe refuses stays as its FAILED
    ledger row, and the Billing Administrators get the existing refund failed alert for the
    newest one, with its Retry link, because nobody is on a page to see it fail.
    """
    from billing.exceptions import AlreadyRefundedError, RefundError, RefundNotPossibleError
    from billing.models import PaymentRefund
    from billing.refunds import alert_refund_failed

    if not registration.refund_payment_intent_id or registration.refundable_cents <= 0:
        return
    if registration.refunds.filter(status=PaymentRefund.Status.PENDING).exists():
        return
    try:
        registration.issue_refund(reason=reason)
    except (AlreadyRefundedError, RefundNotPossibleError):
        return
    except RefundError:
        failed = registration.refunds.filter(status=PaymentRefund.Status.FAILED).order_by("-created_at", "-pk").first()
        if failed is None:
            raise
        alert_refund_failed(failed)


@task
def send_new_dates_notices(
    offering_id: int, before: list[str], after: list[str], actor_id: int | None, token: str
) -> None:
    """Email each seat holder the class's new dates and tell its guild lead, once per change (#1186).

    Queued by :meth:`ClassOffering.announce_new_dates` when an instructor's save moved, added or
    removed a date. Safe to run twice: every send's period carries ``token``, so a registrant or
    lead already told about this change is skipped. A class cancelled or taken down before the
    task ran sends nothing; its own notice, if any, has already gone out.
    """
    from classes.emails import send_new_dates, send_new_dates_lead_notice

    offering = ClassOffering.objects.get(pk=offering_id)
    if offering.status != ClassOffering.Status.PUBLISHED:
        return
    for registration in offering.registrations.seat_holding().exclude(email="").select_related("member__user"):
        send_new_dates(registration, before=before, after=after, token=token)
    send_new_dates_lead_notice(offering, before=before, after=after, actor_id=actor_id, token=token)


def enforce_class_minimums() -> int:
    """The job: cancel the classes that closed short of their minimum; return how many.

    The warning a day before goes out with the daily reminders (:func:`minimum_warning_occurrences`).
    """
    return cancel_classes_under_minimum(timezone.now())
