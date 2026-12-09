"""Email notifications for billing events.

Both senders run on the ``core.events.emit`` spine (Phase 4): one event each, the
preserved email shell handed in as the EMAIL-channel override while the in-app row
renders from the explicit title/body. This eliminates the old double-send (a
dedicated ``core.email.send`` paired with an un-suppressed ``notifications.dispatch``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.conf import settings
from django.tasks import task
from django.urls import reverse
from django.utils import timezone

if TYPE_CHECKING:
    from billing.models import Payout, PaymentRefund, TabCharge

logger = logging.getLogger(__name__)


def _member_url(path: str) -> str:
    """Turn a relative hub path into an absolute URL using the member-site base."""
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{path}"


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
        in_app_body=f"${charge.amount} was charged to your tab.",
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
    (#979), or the piece sold (#1484)."""
    if payout.registration is not None:
        return payout.registration.class_offering.title
    if payout.reservation is not None:
        return f"{payout.reservation.equipment.name} reservation"
    if payout.cubby_payment is not None:
        cubby = payout.cubby_payment.rental.cubby
        return f"Cubby {cubby.label} rent, {cubby.unit.guild.name}"
    if payout.sale is not None:
        return f"{payout.sale.piece.title} sale"
    return f"{payout.source.orientation_type.owner_name} orientation"


def _counted_note(payout: Payout) -> str:
    """What happens next for this share, in the words its current state supports.

    "Pay it by hand" only once the row has given up: until then a transfer may still land.
    """
    from billing.models import Payout as PayoutModel

    snapshot = payout.counted_as_stripe_in
    counted = (
        f"The {snapshot.period_start:%B %Y} snapshot counted it as Sent through Stripe, so it was not paid at month end. "
        if snapshot
        else ""
    )
    if payout.status == PayoutModel.Status.OWED_MANUALLY:
        return f"{counted}It will not be retried: pay it by hand."
    if payout.status == PayoutModel.Status.PENDING:
        return (
            f"{counted}plfog could not confirm with Stripe whether it was sent, so do not pay it yet. "
            "It stays on the Reconciliation tab until Stripe answers."
        )
    return "plfog retries it daily. If it still fails when its month is snapshotted, it is owed by hand."


def notify_admins_payout_failed(payout: Payout, *, owed: bool = False) -> None:
    """Tell the Billing Administrators that a payout transfer failed (#662): at most once per share for each kind.

    The ``period`` is per share and not per attempt, so the daily retries stay quiet. The
    give up (``owed``, "pay it by hand") has its own period, so a share already alerted as
    failed or unconfirmed still gets the alert that says to pay it.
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
        period=f"payout:{payout.pk}:{'owed' if owed else 'failed'}",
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
            **_invite_timing(payout),
        },
        url=settings_url,
        period=f"payouts:invite:{member.pk}",
    )


def _invite_timing(payout: Payout) -> dict[str, str]:
    """When the invite says a share is paid: after a piece sells for an artist (#1484), else after the teaching."""
    if payout.sale_id is not None:
        return {
            "earned_when": "a piece sells",
            "each_share": "your share of each piece you sell reaches your bank 48 hours after it sells",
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


@task
def alert_piece_fee_waiting(sale_id: int) -> None:
    """Tell the Webmasters that a piece sale's Stripe fee is still unread a week after payment (#1484, part 6).

    Its artists are paid only once the fee is read, so until then their money waits. Rides
    ``automation.failed``, the Webmasters' alert, bell and push first and then the email, as the
    Eventbrite listing alert does. ``billing.payouts.alert_fee_waits`` queues it once per sale;
    the period is the sale's own, so a second run sends nothing, and a fee read meanwhile sends
    nothing at all.
    """
    from core.events.channels import Message
    from core.events.emit import emit
    from core.events.registry import AUTOMATION_FAILED, Channel
    from sell.models import Sale

    sale = Sale.objects.fee_pending().select_related("piece").filter(pk=sale_id).first()
    if sale is None:
        return  # its fee was read since the alert was queued: the artists are paid as usual
    path = reverse("hub_admin_automations")
    link = _member_url(path)
    sold = timezone.localtime(sale.sold_at)
    title = f"Stripe's fee for a {sale.piece.title} sale is still unread"
    body = (
        f"The ${sale.price} {sale.piece.title} sale on {sold:%b} {sold.day} has waited a week for its Stripe fee, "
        f"so its artists have not been paid. Check the Stripe fee sync's runs on Automations and the payment "
        f"{sale.stripe_payment_intent_id} in Stripe. The artists are paid on the first payouts run after the fee "
        "is read."
    )
    email = Message(title=title, body=f"{body}\n\n{link}", url=link, trigger_kind=AUTOMATION_FAILED)
    for suppress_email, suppress_push in ((True, False), (False, True)):
        emit(
            AUTOMATION_FAILED,
            context={},
            target=sale,
            title=title,
            body=body,
            url=path,
            period=f"{AUTOMATION_FAILED}:piece-fee-waiting:{sale.pk}",
            messages={Channel.EMAIL: email},
            suppress_email=suppress_email,
            suppress_push=suppress_push,
        )
