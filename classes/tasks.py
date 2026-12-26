"""Scheduled tasks for the Classes app."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db.models import Max, Q
from django.tasks import task
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timezone import localtime

from classes.emails import (
    THANK_YOU_CATCH_UP,
    _absolute_url,
    build_class_reminder_occurrence,
    build_class_thank_you_occurrence,
)
from classes.models import (
    MINIMUM_SIGNUPS_WARNING_LEAD,
    ClassOffering,
    ClassSession,
    ClassSessionQuerySet,
    ClassSettings,
    Registration,
)
from core.events.registry import CLASS_UNDER_MINIMUM
from core.events.scheduler import ScheduledOccurrence

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)


def class_reminder_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """The class reminders due by ``end`` (a daily reminder source): one per confirmed signup on a
    session from ``start`` on whose reminder falls before ``end``, a missed one included.
    """
    hours_before = ClassSettings.load().reminder_hours_before or 24
    lead = timedelta(hours=hours_before)
    # Live classes only: a class an admin took back to draft (or that was cancelled or
    # archived) keeps its registrations on record, but its page is gone until it is
    # live again, so a reminder would point people at a dead link.
    sessions = ClassSession.objects.filter(
        starts_at__gte=start,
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


def class_thank_you_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """The after class thank yous due by ``end`` (a daily reminder source): one per confirmed seat on a
    class whose last session ended in the days this batch can still send for.

    A class that ran (live, or archived since) with fixed dates only; a cancelled or draft class
    thanks nobody. :func:`core.events.scheduler.run_daily` keeps the exact window: due the morning
    after the last session, still sent the morning after that, never later.
    """
    # Noon the day after the last session is due, and a day of catch up after it: a last session
    # that ended three days before ``start`` is already past both.
    earliest = start - timedelta(days=2) - THANK_YOU_CATCH_UP
    offerings = (
        ClassOffering.objects.filter(
            status__in=[ClassOffering.Status.PUBLISHED, ClassOffering.Status.ARCHIVED],
            scheduling_model=ClassOffering.SchedulingModel.FIXED,
        )
        .annotate(last_ends_at=Max("sessions__ends_at"))
        .filter(last_ends_at__gte=earliest, last_ends_at__lt=end)
    )
    for offering in offerings:
        last_ends_at: datetime = offering.last_ends_at  # type: ignore[attr-defined]  # queryset annotation
        registrations = offering.registrations.filter(status=Registration.Status.CONFIRMED).select_related(
            "member__user__profile"
        )
        for registration in registrations:
            yield build_class_thank_you_occurrence(registration, last_ends_at)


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
    """The under-minimum warnings due by ``end`` (a daily reminder source, #1182): classes still
    short of their minimum whose registration closes from ``start`` on, within a day of ``end``.
    """
    offerings = ClassOffering.objects.under_minimum().filter(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
        minimum_decided_at__gte=start,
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
def refund_cancelled_class_payment(registration_id: int, share_decision: str = "") -> None:
    """Refund one paid signup in full on a cancelled class, with the class's cancellation reason (#1182).

    Queued for every paid site signup when the minimum cancels a class, when whoever cancels it
    ticks Refund all (#1613), and for a payment that lands after any cancel. ``share_decision`` is
    ``TAKE_BACK`` when the class's instructor cancelled, so their sent share comes back with the
    refund; empty otherwise. Skip rules and failure handling: :func:`_refund_what_is_left`.
    """
    registration = Registration.objects.select_related("class_offering").get(pk=registration_id)
    _refund_what_is_left(
        registration, reason=registration.class_offering.cancellation_reason, share_decision=share_decision
    )


@task
def refund_self_cancelled_payment(registration_id: int) -> None:
    """Refund what is left of a registrant's payment after an on time cancel (#1450) or one after new dates (#1740).

    Queued by :meth:`Registration.cancel_by_registrant`. Skips a row that is no longer CANCELLED
    when it runs: staff may have restored it, and a refund landing on a confirmed seat would flip
    it back to REFUNDED. Otherwise the skip rules and failure handling are
    :func:`_refund_what_is_left`'s, the same as a cancelled class's refund.
    """
    registration = Registration.objects.select_related("class_offering").get(pk=registration_id)
    if registration.status != Registration.Status.CANCELLED:
        return
    _refund_what_is_left(registration, reason=SELF_CANCEL_REFUND_REASON)


def _refund_what_is_left(registration: Registration, *, reason: str, share_decision: str = "") -> None:
    """Refund everything left on one signup's payment, card and credit, safely rerunnable.

    A signup with nothing left to refund is skipped, and so is one with a refund still PENDING
    at Stripe, which is money already on its way. A refund Stripe refuses stays as its FAILED
    ledger row, and the Billing Administrators get the existing refund failed alert for the
    newest one, with its Retry link, because nobody is on a page to see it fail.
    """
    from billing.exceptions import AlreadyRefundedError, RefundError, RefundNotPossibleError
    from billing.models import PaymentRefund
    from billing.refunds import alert_refund_failed

    if not registration.took_payment or registration.refundable_here_cents <= 0:
        return
    if registration.refunds.filter(status=PaymentRefund.Status.PENDING).exists():
        return
    try:
        registration.issue_refund(reason=reason, share_decision=share_decision)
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
    from django.contrib.auth.models import User

    from classes.emails import send_new_dates, send_new_dates_lead_notice

    offering = ClassOffering.objects.get(pk=offering_id)
    if offering.status != ClassOffering.Status.PUBLISHED:
        return
    actor = User.objects.filter(pk=actor_id).select_related("member").first() if actor_id is not None else None
    actor_member = getattr(actor, "member", None) if actor is not None else None
    by_instructor = actor_member is not None and offering.teaches(actor_member)
    # Read once per change, not once per registrant: an admin's change, or a class with no one
    # listed, reads as Past Lives (#1740).
    changed_by = (offering.public_instructor_names if by_instructor else "") or "Past Lives"
    registrations = offering.registrations.seat_holding().exclude(email="").select_related("member__user", "gift")
    for registration in registrations:
        send_new_dates(registration, before=before, after=after, token=token, changed_by=changed_by)
    send_new_dates_lead_notice(offering, before=before, after=after, actor_id=actor_id, token=token)


def enforce_class_minimums() -> int:
    """The job: cancel the classes that closed short of their minimum; return how many.

    The warning a day before goes out with the daily reminders (:func:`minimum_warning_occurrences`).
    """
    return cancel_classes_under_minimum(timezone.now())


# --- Eventbrite ------------------------------------------------------------------


@task
def sync_published_class_to_eventbrite(offering_id: int) -> None:
    """Send a class that just went live to Eventbrite, out of the request that published it.

    Queued on commit by :meth:`ClassOffering.publish`. A first listing uploads every gallery
    photo, three Eventbrite calls each, and inside the approval request ten photos passed the
    web worker's 30 second limit, which killed the approval with it. Safe to run twice: the
    second run updates the event the first one made. A failed push is recorded on the class
    (``sync_listing`` never raises), so ``retry_eventbrite_pushes`` picks it up from there. A
    class deleted since has nothing to list.
    """
    offering = ClassOffering.objects.filter(pk=offering_id).first()
    if offering is None:
        return
    offering.sync_eventbrite_listing()


# --- Google Calendar (#1512) ----------------------------------------------------

#: How long a refused delete of a gone date's Google copy waits before the next try, and how many tries it gets.
GOOGLE_REMOVE_RETRY_AFTER = timedelta(minutes=15)
GOOGLE_REMOVE_ATTEMPTS = 4


@task
def sync_class_google_events(offering_id: int) -> None:
    """Bring one class's Google Calendar copies in line with its dates (#1512).

    Queued on commit by every save that changes what the Public calendar shows
    (:meth:`ClassOffering._queue_google_calendar_sync`) and by every save of a published class's
    date (:meth:`ClassSession.queue_google_calendar_sync`). Safe to run twice:
    :func:`reconcile_class_sessions` makes a call only where a copy is missing, stale or no longer
    wanted. A class deleted since has no dates left to read; their copies went with
    :func:`remove_class_google_copies`.
    """
    if not ClassOffering.objects.filter(pk=offering_id).exists():
        return
    reconcile_class_sessions(ClassSession.objects.filter(class_offering_id=offering_id), timezone.now())


@task
def remove_class_google_copies(copies: list[list[str]], attempt: int = 1) -> None:
    """Delete the Google copies of dates whose rows are gone (#1512): ``[[calendar id, event id], ...]``.

    Queued on commit by ``classes.signals.google_copy_follows_deleted_session`` with the ids read
    off the deleted row, since nothing holds them afterwards: a copy left behind would come back
    through the feed read as a general event, double list, and become a Discord scheduled event. A
    copy already gone counts as deleted. When Google refuses, or there is no client to delete with
    (sync off, or the credentials unreadable at that moment), the copies left are queued again
    after :data:`GOOGLE_REMOVE_RETRY_AFTER`, up to :data:`GOOGLE_REMOVE_ATTEMPTS` tries in all, then
    the task fails and the Webmasters are alerted with the ids: these ids are the last thing that
    names the copies, so they are never dropped before Google has confirmed each copy gone.
    """
    from core.integrations.google_calendar import (
        GoogleCalendarClient,
        GoogleCalendarConfig,
        GoogleCalendarError,
        delete_google_copy,
    )
    from core.tasks import enqueue_at_on_commit

    client = GoogleCalendarClient.from_settings()
    left: list[list[str]] = []
    last_error = ""
    if not client.enabled:
        left = [list(copy) for copy in copies]
        last_error = GoogleCalendarConfig.SYNC_OFF
    else:
        for calendar_id, event_id in copies:
            try:
                delete_google_copy(client, calendar_id, event_id)
            except GoogleCalendarError as exc:
                left.append([calendar_id, event_id])
                last_error = str(exc)
    if not left:
        return
    if attempt < GOOGLE_REMOVE_ATTEMPTS:
        enqueue_at_on_commit(remove_class_google_copies, timezone.now() + GOOGLE_REMOVE_RETRY_AFTER, left, attempt + 1)
        return
    raise GoogleCalendarError(
        f"Could not remove {len(left)} class date copies from Google Calendar after {attempt} tries: {left}. "
        f"Last error: {last_error}"
    )


def reconcile_class_google_events(now: datetime) -> tuple[int, int, int]:
    """The daily pass (#1512): every date against Google; return how many were pushed, left as they were, removed."""
    return reconcile_class_sessions(ClassSession.objects.all(), now)


def reconcile_class_sessions(sessions: ClassSessionQuerySet, now: datetime) -> tuple[int, int, int]:
    """Make Google agree with these dates (#1512); return how many were pushed, left as they were, and removed.

    A date in :meth:`ClassSessionQuerySet.on_google_calendar` is pushed unless its copy is current:
    synced, on the Public calendar the settings name, with the fingerprint of the body it would send
    now. A pushed date outside :meth:`ClassSessionQuerySet.keeps_google_copy` (its class unpublished,
    cancelled, archived or private, or its date moved past the horizon) has its copy removed. An
    ended date of a class still listed keeps its copy as history, and that copy is held to the same
    fingerprint: a date corrected into the past (#1524) still updates its copy, while an ended date
    never pushed is not inserted. One client for the whole pass; with sync off every wanted date
    reads pending with the reason and no call is made. Never raises for one date: each records its
    own state.
    """
    from core.integrations.google_calendar import GoogleCalendarClient, build_session_body, google_body_fingerprint
    from core.models import SiteConfiguration

    client = GoogleCalendarClient.from_settings()
    target = SiteConfiguration.load().public_google_calendar_id
    wanted = set(sessions.on_google_calendar(now).values_list("pk", flat=True))
    kept = set(sessions.keeps_google_copy(now).values_list("pk", flat=True))
    pushed = unchanged = removed = 0
    rows = sessions.filter(Q(pk__in=wanted) | ~Q(google_event_id="")).select_related(
        "class_offering__category", "class_offering__class_record"
    )
    for session in rows:
        # A kept date with a copy is held current too: only a copy that exists can go stale.
        if session.pk in wanted or (session.pk in kept and session.google_event_id):
            current = (
                session.sync_state == ClassSession.SyncState.SYNCED
                and session.google_calendar_id == target
                and session.google_payload_hash == google_body_fingerprint(build_session_body(session))
            )
            if current:
                unchanged += 1
                continue
            session.push_to_google(client=client)
            pushed += 1
        elif session.pk not in kept and session.remove_from_google(client=client):
            removed += 1
    return pushed, unchanged, removed


@task
def send_gifted_seat_notices(registration_id: int) -> None:
    """A Gift a Class seat's emails (#1703): the holder's gifted email, the Admins' notice, and the instructors'.

    Queued on commit by :meth:`ClassOffering.gift_seat`. The instructors hear only when someone
    else gave the seat (an admin): an instructor gifting their own class just did it. Every send
    is keyed on the registration, so a second run sends nothing; a seat cancelled before the task
    ran sends nothing.
    """
    from classes.emails import (
        emit_instructor_new_registration,
        send_admin_registration_notification,
        send_gifted_seat_email,
    )

    registration = Registration.objects.select_related("class_offering", "gifted_by").get(pk=registration_id)
    if registration.status != Registration.Status.CONFIRMED:
        return
    send_gifted_seat_email(registration, to=registration.email)
    send_admin_registration_notification(registration)
    giver = registration.gifted_by
    if giver is None or not registration.class_offering.teaches(giver):
        emit_instructor_new_registration(registration)
