"""Email notifications for billing events.

Both senders run on the ``core.events.emit`` spine (Phase 4): one event each, the
preserved email shell handed in as the EMAIL-channel override while the in-app row
renders from the explicit title/body. This eliminates the old double-send (a
dedicated ``core.email.send`` paired with an un-suppressed ``notifications.dispatch``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

if TYPE_CHECKING:
    from datetime import datetime

    from billing.models import Payout, PaymentRefund, TabCharge, TourCredit

logger = logging.getLogger(__name__)


def _member_url(path: str) -> str:
    """Turn a relative hub path into an absolute URL using the member-site base."""
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{path}"


def _receipt_line(charge: TabCharge) -> str:
    """The receipt's bell line: what the card paid and, when credit paid some of it, how much (#1490 part 7)."""
    if not charge.credit_cents:
        return f"${charge.amount} was charged to your tab."
    if not charge.card_cents:
        return f"Your credit paid your ${charge.amount} tab. Nothing was charged to your card."
    return f"{charge.credit_display} of credit came off your ${charge.amount} tab; {charge.card_display} was charged to your card."


def send_receipt(charge: TabCharge) -> None:
    """Send an itemized receipt email to the member after a successful charge.

    Emits the ``tab_charged`` event: the receipt email (preserved shell) goes to the
    member's ``primary_email`` via ``email_to`` — a guest/alias-safe explicit address,
    decoupled from the resolver — while the resolver's in-app row goes to the member's
    linked user. This collapses the old dedicated send + un-suppressed ``dispatch``
    into one event, eliminating the double-send the audit found.
    """
    member = charge.tab.member
    if not member.primary_email:
        logger.warning("Cannot send receipt for charge %s: member has no email.", charge.pk)
        return

    entries = charge.entries.all().order_by("created_at")
    template_context = {
        "member": member,
        "charge": charge,
        "entries": entries,
        "charged_at": charge.charged_at or timezone.now(),
        "billing_history_url": _member_url(reverse("hub_tab_history")),
    }

    from core.events.senders import emit_with_email_shell

    emit_with_email_shell(
        "tab_charged",
        actor=member.user,
        target=charge,
        context={"member": member},
        subject=f"Past Lives Makerspace — Receipt for ${charge.amount}",
        text_template="billing/email/receipt.txt",
        html_template="billing/email/receipt.html",
        template_context=template_context,
        in_app_title="Tab charged",
        in_app_body=_receipt_line(charge),
        url="/tab/",
        email_to=member.primary_email,
        period=f"charge:{charge.pk}",
    )

    charge.receipt_sent_at = timezone.now()
    charge.save(update_fields=["receipt_sent_at"])


def notify_admin_charge_failed(charge: TabCharge) -> None:
    """Notify the member (in-app) and the Billing Administrators (email + in-app) on a failure.

    Two events on the spine:

    * ``tab_charge_failed`` (member-facing) writes the member's bell row — their own
      charge-failed email is opt-in/default-off — and logs the single TAB_CHARGE_FAILED
      SiteActivity.
    * ``billing.charge_failed_admin`` (admin-facing) carries the preserved admin email
      shell to the Billing Administrators via the BILLING_APPROVERS resolver (capability
      holders by default; other admins only if they opt in), replacing the old static
      all-admin ``email_to`` blast. It logs no activity, so exactly one activity row is
      written across the pair.
    """
    from core.events.emit import emit
    from core.events.senders import emit_with_email_shell

    member = charge.tab.member

    emit(
        "tab_charge_failed",
        actor=member.user,
        target=charge,
        context={"member": member},
        title="Tab charge failed",
        body="A charge to your tab failed — please update your payment method.",
        url="/tab/",
        period=f"charge:{charge.pk}",
    )

    template_context = {
        "member": member,
        "charge": charge,
        "dashboard_url": _member_url(reverse("billing_admin_dashboard")),
    }
    emit_with_email_shell(
        "billing.charge_failed_admin",
        actor=member.user,
        target=charge,
        context={},
        subject=f"[Billing] Failed charge for {member.staff_label} — ${charge.amount}",
        text_template="billing/email/charge_failed_admin.txt",
        html_template="billing/email/charge_failed_admin.html",
        template_context=template_context,
        in_app_title="Tab charge failed",
        in_app_body=f"A tab charge for {member.staff_label} failed — follow up in the billing dashboard.",
        url="/tab/",
        email_trigger_kind="tab_charge_failed",
        period=f"charge:{charge.pk}:admin",
    )


def _payout_item(payout: Payout) -> str:
    """What the share was for: the class title, the orientation's owner name, the reserved item (#749), the cubby
    (#979), or the piece sold (#1484). A fine's (#1676) is what the payee did, since the payee reads this too."""
    if payout.registration is not None:
        return payout.registration.class_offering.title
    if payout.reservation is not None:
        return f"{payout.reservation.equipment.name} reservation"
    if payout.cubby_payment is not None:
        cubby = payout.cubby_payment.rental.cubby
        return f"Cubby {cubby.label} rent, {cubby.unit.guild.name}"
    if payout.sale is not None:
        return f"{payout.sale.piece.title} sale"
    if payout.tour_credit is not None:
        return payout.tour_credit.line_text
    if payout.fine is not None:
        from billing.payouts import fine_share_words

        return f"{fine_share_words(payout.fine, payout.payee_id)}, {payout.fine.guild_label}"
    return f"{payout.source.orientation_type.owner_name} orientation"


def _counted_note(payout: Payout) -> str:
    """What happens next for this share, in the words its current state supports.

    "Pay it by hand" only once the row has given up: until then a transfer may still land. A tour or referral
    credit (#1896) is never only a matter of paying it: it goes back to waiting for a choice.
    """
    from billing.models import Payout as PayoutModel

    snapshot = payout.counted_as_stripe_in
    counted = (
        f"The {snapshot.period_start:%B %Y} snapshot counted it as Sent through Stripe, so it was not paid at month end. "
        if snapshot
        else ""
    )
    if payout.status == PayoutModel.Status.OWED_MANUALLY:
        if payout.tour_credit_id is not None:
            return f"{counted}It will not be retried: it waits for you to choose money or credit."
        return f"{counted}It will not be retried: pay it by hand."
    if payout.status == PayoutModel.Status.PENDING:
        return (
            f"{counted}plfog could not confirm with Stripe whether it was sent, so do not pay it yet. "
            "It stays on the Reconciliation tab until Stripe answers."
        )
    if payout.tour_credit_id is not None:
        return "plfog retries it daily. If it still fails at the month end snapshot, it waits for you to choose again."
    return "plfog retries it daily. If it still fails when its month is snapshotted, it is owed by hand."


def _round(began: datetime | None) -> str:
    """What a ``period`` ends with to tell the same thing again (#1896): when this round began, nothing for the first."""
    return "" if began is None else f":{began:%Y%m%d%H%M%S}"


def notify_admins_payout_failed(payout: Payout, *, owed: bool = False) -> None:
    """Tell the Billing Administrators that a payout transfer failed (#662): at most once per share for each kind.

    The ``period`` is per share and not per attempt, so the daily retries stay quiet. The
    give up (``owed``, "pay it by hand") has its own period, so a share already alerted as
    failed or unconfirmed still gets the alert that says to pay it. A credit an admin chose to send (#1896)
    is alerted once per choice, so one chosen again and rejected again is told again.
    """
    from core.events.emit import emit

    emit(
        "billing.payout_failed_admin",
        actor=None,
        target=payout,
        context={
            "payee_name": payout.payee.staff_label,
            "item_title": _payout_item(payout),
            "amount": f"${payout.amount_cents / 100:.2f}",
            "failure_reason": payout.failure_reason,
            "counted_note": _counted_note(payout),
            "admin_url": _member_url(f"{reverse('billing_admin_dashboard')}?tab=reconciliation"),
        },
        url=f"{reverse('billing_admin_dashboard')}?tab=reconciliation",
        period=f"payout:{payout.pk}:{'owed' if owed else 'failed'}{_round(payout.stripe_chosen_at)}",
    )


def tour_credit_owed_url(credit_pk: int) -> str:
    """One credit on Reconciliation's Tour and Referral Credits card (#1311), whichever month that is when it is opened
    (#1896): a digest line is written once and may wait for weeks.

    It names the credit, so each digest line has its own link: the still-open check keeps or drops lines by link.
    """
    return reverse("billing_reconciliation_tour_credit", args=[credit_pk])


def tour_credit_told(payout: Payout) -> bool:
    """True when the Billing Administrators were ever told ``payout``'s credit is waiting (#1896)."""
    from django.db.models import Q

    from core.models import EventDelivery

    period = f"tour_credit_owed:{payout.tour_credit_id}"
    return EventDelivery.objects.filter(
        Q(period=period) | Q(period__startswith=f"{period}:"), event_key="billing.tour_credit_owed_admin"
    ).exists()


def notify_admins_tour_credit_owed(payout: Payout, *, again: datetime | None = None) -> None:
    """Put a tour or referral credit waiting for an admin's choice in the Billing Administrators' 8 AM digest (#1311).

    Once per credit (``period``); the line goes out every morning until the credit is settled or sent
    (``core.events.resolvers``), and is then dropped. A credit that comes back to Owed now (Stripe gave up on it, or
    its mark was undone, #1896) passes ``again``, when that began, so it is told anew.
    """
    from core.events.emit import emit

    credit = cast("TourCredit", payout.tour_credit)  # both callers check ``tour_credit_id``
    url = tour_credit_owed_url(credit.pk)
    emit(
        "billing.tour_credit_owed_admin",
        actor=None,
        target=payout,
        context={
            "earner_name": payout.payee.staff_label,
            "line_text": credit.line_text,
            "admin_url": _member_url(url),
        },
        url=url,
        period=f"tour_credit_owed:{credit.pk}{_round(again)}",
    )


def send_payouts_invite(payout: Payout) -> None:
    """Invite a payee who has not set up payouts to do it, once ever: the first share they earn (#662).

    ``period`` is per member, so a second owed share sends nothing. A payee with no login
    account has nowhere to receive it and is skipped.
    """
    from core.events.emit import emit

    member = payout.payee
    if member.user is None:
        return
    settings_url = f"{reverse('hub_user_settings')}?tab=payouts"
    emit(
        "billing.payouts_invite",
        actor=None,
        target=member,
        context={
            "user": member.user,
            "member_name": member.display_name,
            "item_title": _payout_item(payout),
            "amount": f"${payout.amount_cents / 100:.2f}",
            "setup_url": _member_url(settings_url),
            "this_share": (
                "It is paid at the end of the month, as usual."
                if payout.tour_credit_id is None
                else "Past Lives pays it as money or as credit on your membership."
            ),
            **_invite_timing(payout),
        },
        url=settings_url,
        period=f"payouts:invite:{member.pk}",
    )


def send_tour_credit_earned(credit: TourCredit) -> None:
    """Tell the earner of a tour or referral credit (#1311): bell, email and push, once per credit.

    The new member is named by first name and last initial ("Olivia V."). An earner with no login
    account has nowhere to receive it and is skipped, as :func:`send_payouts_invite` does.
    """
    from core.events.emit import emit

    earner = credit.earner
    if earner.user is None:
        return
    payouts_url = f"{reverse('hub_user_settings')}?tab=payouts"
    emit(
        "billing.tour_credit_earned",
        actor=None,
        target=earner,
        context={
            "user": earner.user,
            "member_name": earner.greeting_name,
            "credit_label": credit.get_kind_display().lower(),
            "new_member_name": credit.new_member.short_name,
            "amount": f"${credit.amount_cents // 100}",
            "payouts_url": _member_url(payouts_url),
        },
        url=payouts_url,
        period=f"tour_credit:{credit.pk}",
    )


def _invite_timing(payout: Payout) -> dict[str, str]:
    """When the invite says a share is paid: after a piece sells for an artist (#1484), after a repair is paid for on a
    fine (#1676, which is not named), else after the teaching."""
    if payout.sale_id is not None:
        return {
            "earned_when": "a piece sells",
            "each_share": "your share of each piece you sell reaches your bank 48 hours after it sells",
        }
    if payout.fine_id is not None:
        return {
            "earned_when": "your work or parts are paid for",
            "each_share": "what you are owed for work or parts reaches your bank 48 hours after it is paid for",
        }
    return {
        "earned_when": "you teach",
        "each_share": "your share of each paid class or orientation reaches your bank 48 hours after it starts",
    }


def notify_admins_reversal_failed(refund: PaymentRefund, reason: str, payout: Payout) -> None:
    """Tell the Billing Administrators, once per refund, that taking a sent share back did not happen (#662, part 3).

    Stripe refused it (Past Lives covers the refund and Reconciliation flags the line), or
    could not be reached for three days (plfog keeps trying). ``payout`` is the share it stopped
    on: one of a class's instructors' (#780), or the one share.
    """
    from core.events.emit import emit

    emit(
        "billing.payout_reversal_failed_admin",
        actor=None,
        target=refund,
        context={
            "payee_name": payout.payee.staff_label,
            "item_title": _payout_item(payout),
            "amount": f"${refund.amount_cents / 100:.2f}",
            "failure_reason": reason,
            "admin_url": _member_url(f"{reverse('billing_admin_dashboard')}?tab=reconciliation"),
        },
        url=f"{reverse('billing_admin_dashboard')}?tab=reconciliation",
        period=f"refund:{refund.pk}:take-back-failed",
    )
