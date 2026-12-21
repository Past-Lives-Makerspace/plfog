"""The class lifecycle buttons' work, shared by the class screens and the authoring API (#1794).

Most lifecycle steps are one ``ClassOffering`` method (archive, restore, unpublish, duplicate,
duplicate as a new run), and both callers call it. The steps here are the ones whose view did more
than call the model: the instructor's review email after an admin approves, the draft check before
the composer's Publish, the refund choice behind Cancel class, and delete's registration guard and
synchronous Eventbrite end. The class screens and ``/api/v1/classes/manage/`` both call these, so a
step taken through the API sends and syncs exactly what the portal's button does.

A refusal is a ``ValueError`` carrying the message the portal shows; an unready class raises the
model's own ``ClassNotReadyError`` (submit, publish) or ``ValidationError`` (approve).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from classes.emails import send_class_review_decision
from classes.models import ClassOffering

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from classes.models import ClassApproval

#: Why the composer's Publish refused a class that is not a draft.
ONLY_A_DRAFT_PUBLISHES = "Only a draft can be published from here."


def already_submitted_message(offering: ClassOffering) -> str:
    """Why a submit did nothing: the class is past draft already (a double click lands here)."""
    if offering.status == ClassOffering.Status.PENDING:
        return "This class has already been submitted and is waiting for review."
    return f"Only a draft can be submitted for review. This class is {offering.get_status_display().lower()}."


def submit(offering: ClassOffering, actor: User) -> None:
    """Submit a draft for review: DRAFT to PENDING, the review gate opened and its reviewer told.

    Raises:
        ValueError: The class is not a draft, with :func:`already_submitted_message`.
        ClassNotReadyError: The readiness checklist has items still owed.
    """
    if offering.status != ClassOffering.Status.DRAFT:
        raise ValueError(already_submitted_message(offering))
    offering.submit_for_review(actor)


def approve(offering: ClassOffering, actor: User) -> ClassApproval:
    """An admin's approval of a pending class: it publishes, and every instructor is emailed the decision.

    Returns:
        The decided admin approval row.

    Raises:
        ValueError: The class is not pending, or another reviewer decided it first.
        ValidationError: The class is not ready to publish.
    """
    row = offering.approve(actor)
    send_class_review_decision(offering, row)
    return row


def publish_draft(offering: ClassOffering, actor: User) -> None:
    """The admin composer's Publish: a draft goes live with no review.

    ``publish`` checks readiness, not status: a publish on a live class would re-stamp
    ``published_at``, and one on a class still in review would strand the open guild lead row.
    So only a draft publishes here.

    Raises:
        ValueError: The class is not a draft (:data:`ONLY_A_DRAFT_PUBLISHES`).
        ClassNotReadyError: The readiness checklist has items still owed.
    """
    if offering.status != ClassOffering.Status.DRAFT:
        raise ValueError(ONLY_A_DRAFT_PUBLISHES)
    offering.publish(actor)


class Cancelled(NamedTuple):
    """What a cancel did about money, for the caller's message."""

    #: Someone had paid for a seat when the class was cancelled.
    had_paid: bool
    #: Their refunds were queued with the cancel.
    refunded: bool


def cancel(
    offering: ClassOffering,
    actor: User,
    reason: str,
    *,
    refund_ticked: bool,
    may_refund: bool,
    full_refunder: bool,
) -> Cancelled:
    """Cancel class with a reason: everyone registered is told, and the paid ones refunded when asked.

    Args:
        offering: A live class.
        actor: Who cancelled.
        reason: The cleaned reason from :class:`~classes.forms.ClassCancelForm`.
        refund_ticked: The form's Refund all paid students box.
        may_refund: Whether ``actor`` may refund this class's registrations
            (``hub.view_as.has_class_refund_authority``); the box does nothing otherwise.
        full_refunder: Whether ``actor`` may refund any registration (``has_refund_authority``).
            Only a full refunder leaves a sent instructor share to the ledger; anyone else's
            refund always takes it back.

    Raises:
        ValueError: The class is not live, has already happened, or the reason is blank.
    """
    from billing.models import PaymentRefund

    had_paid = offering.paid_registration_count > 0
    refund_paid = had_paid and refund_ticked and may_refund
    share_decision = "" if full_refunder else PaymentRefund.ShareDecision.TAKE_BACK
    offering.cancel(actor, reason, refund_paid=refund_paid, share_decision=share_decision)
    return Cancelled(had_paid=had_paid, refunded=refund_paid)


def delete(offering: ClassOffering, *, remedy: str) -> None:
    """Hard-delete a class that has never had a registration, its Eventbrite listing ended first.

    A class with any registration, cancelled ones included, is kept for the record. The listing
    is ended synchronously: a deleted row leaves nothing for the retry command (#652).

    Args:
        offering: The class.
        remedy: What the person refused should do instead, named in the refusal.

    Raises:
        ValueError: The class has registrations, or its Eventbrite listing could not be ended.
    """
    if offering.registrations.exists():
        raise ValueError(f"Can't delete — this class has registrations. {remedy}")
    if not offering.end_eventbrite_listing():
        raise ValueError(
            f"Can't delete yet: the Eventbrite listing could not be ended ({offering.eventbrite_sync_error}). "
            "Try again, or archive the class."
        )
    offering.delete()
