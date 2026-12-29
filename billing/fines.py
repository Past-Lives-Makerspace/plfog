"""Fines under the Fines & Remediation Charges Policy v1.0.0 (#1676): amounts, notice, contest, decision, invoice, payment.

The one place the policy's numbers live. :func:`split_fine` turns a tier and its inputs into
:class:`Line` rows, in exact cents, whose sum *is* the amount; nothing else adds a fine up, the form's
live amount included. The rest of the module is the moves between states, each under the row's lock with
the state read again after it is held::

    draft --submit--> sent --contest--> contested --decide--> decided (uphold, reduce or void)
    sent --cancel--> cancelled, before the deadline and only while nobody contested it
    draft --submit--> awaiting approval --approve--> approved --send--> sent
    sent past its deadline, or decided and not voided --invoice--> invoiced --mark_paid--> paid
    standing (its 48 hours over, or decided and not voided), invoiced or not, paid or not --decide--> decided (reduce or void)
    sent or standing, not contested and not paid --hold--> held --mark_work--> as it was, less what the work covered

A fine stands only once its notice email went out: :func:`submit` stamps ``sent_at`` in the transaction
that sent it, and a send that fails leaves the row unsent. The 48 hours run from ``sent_at``.

A fine is paid from an emailed invoice through Stripe Checkout, never from the tab or credit. Invoicing is
stamps on the row (``invoiced_at``, ``paid_at``), not statuses, so a paid fine still says how it was decided.
:func:`invoice` locks the row and finds it due at a clock read after the lock, so it can never overlap
:func:`contest` or :func:`cancel`, which end at the deadline it starts from.

A held fine (:func:`hold`) is one whose source of authority let the member work it off, all or part. Holding is a
:class:`~billing.models.FineRecompense` row still unmarked, not a status, so a held fine may still be contested,
cancelled, reduced or voided. It takes the invoice back and closes the open Checkout, so nothing can be paid;
:func:`mark_work` ends it and what is left is invoiced again. An unpaid invoice closes that guild's booking to the
member (:func:`unpaid_fine_for`), and 30 days on admins are told once (:func:`flag_unpaid_fines`).

Who may do what is decided here too (:func:`can_view`, :func:`can_approve`, :func:`can_decide`), beside
:func:`membership.permissions.can_fine`, who may write one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from billing.credit_spend import STRIPE_MIN_CHARGE_CENTS
from billing.exceptions import RefundError
from billing.models import Fine, FineRecompense, FineSplit, PaymentRefund, cents_to_dollars, dollars_to_cents
from core.files import delete_files_after_commit

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from django.contrib.auth.models import User
    from django.db.models import QuerySet
    from django.http import HttpRequest

    from membership.models import Guild, Member

logger = logging.getLogger(__name__)

_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")

#: Tier 1: $5 to $50 in $5 steps.
NUISANCE_AMOUNTS: tuple[Decimal, ...] = tuple(Decimal(dollars) for dollars in range(5, 51, 5))
#: Section 2.4, the default split: the guild's part, the rest is admin's. All admin with no guild space involved.
GUILD_SHARE = Decimal("0.80")
#: Tier 2: what an hour costs, and what of it goes to whoever did the work. Guild and admin halve the rest.
LABOR_RATE = Decimal("50")
LABOR_PAYEE_RATE = Decimal("35")
#: Tier 3: what is added to the parts' cost, on the default split.
PARTS_MARKUP = Decimal("0.20")
#: An incident whose fines come to more than this needs an admin's approval before a notice goes out.
APPROVAL_OVER = Decimal("200")
CONTEST_WINDOW = timedelta(hours=48)
#: The leadership listing title whose holder decides a contested fine.
DECIDER_TITLE = "Guild Executor"
#: The ``metadata["kind"]`` every fine's Checkout carries; the webhook handler self-filters on it.
CHECKOUT_KIND = "fine"

_Recipient = FineSplit.RecipientType
_Reason = FineSplit.Reason


_SETTLED = "The agreed work settled this fine, so nothing is owed on it."


class FineError(ValueError):
    """A fine can't make the move asked of it; the message is a sentence the page shows."""


# --- Amounts and splits ------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """One line of a split, before it is a :class:`FineSplit` row."""

    recipient_type: FineSplit.RecipientType
    reason: FineSplit.Reason
    label: str
    amount: Decimal


@dataclass(frozen=True)
class NamedFine:
    """An Appendix A fine: a flat price, and either its own lines or, with none, the default split."""

    price: Decimal
    lines: tuple[Line, ...] = ()


#: Appendix A, defined once: the prices and splits every named fine uses.
NAMED_FINES: dict[str, NamedFine] = {
    Fine.Named.SAWSTOP: NamedFine(
        price=Decimal("200"),
        lines=(
            Line(_Recipient.MEMBER, _Reason.PARTS, "Cartridge", Decimal("130.00")),
            Line(_Recipient.MEMBER, _Reason.PARTS, "Blade", Decimal("45.00")),
            Line(_Recipient.MEMBER, _Reason.LABOR, "Replacement", Decimal("25.00")),
        ),
    ),
    Fine.Named.DUMPSTER: NamedFine(price=Decimal("100")),
}


def _dollars(cents: int) -> str:
    return f"${cents_to_dollars(cents):,.2f}"


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _default_split(amount: Decimal, *, has_guild: bool, what: str) -> list[Line]:
    """80% guild and 20% admin, admin taking whatever the rounding leaves; all admin with no guild."""
    if not has_guild:
        return [Line(_Recipient.ADMIN, _Reason.SHARE, f"Admin share{what}", _cents(amount))]
    guild_part = _cents(amount * GUILD_SHARE)
    return [
        Line(_Recipient.GUILD, _Reason.SHARE, f"Guild share{what}", guild_part),
        Line(_Recipient.ADMIN, _Reason.SHARE, f"Admin share{what}", _cents(amount) - guild_part),
    ]


def _labor_split(hours: Decimal) -> list[Line]:
    """$50 an hour: $35 to whoever did it, then guild and admin halve the rest, admin taking a lost half cent."""
    worker = _cents(hours * LABOR_PAYEE_RATE)
    rest = _cents(hours * LABOR_RATE) - worker
    guild_part = _cents(rest / 2)
    return [
        Line(_Recipient.MEMBER, _Reason.LABOR, "Labor", worker),
        Line(_Recipient.GUILD, _Reason.SHARE, "Guild share of labor", guild_part),
        Line(_Recipient.ADMIN, _Reason.SHARE, "Admin share of labor", rest - guild_part),
    ]


def _nuisance_split(amount: Decimal | None, *, has_guild: bool) -> list[Line]:
    if amount is None:
        return []
    if amount not in NUISANCE_AMOUNTS:
        raise FineError("A Tier 1 fine is $5 to $50, in $5 steps.")
    return _default_split(amount, has_guild=has_guild, what="")


def _named_split(named_fine: str, *, has_guild: bool) -> list[Line]:
    named = NAMED_FINES[named_fine]
    if not named.lines:
        return _default_split(named.price, has_guild=has_guild, what="")
    _need_guild(has_guild)
    return list(named.lines)


def _parts_split(cost: Decimal | None) -> list[Line]:
    if cost is None:
        return []
    return [
        Line(_Recipient.MEMBER, _Reason.PARTS, "Parts at cost", _cents(cost)),
        *_default_split(cost * PARTS_MARKUP, has_guild=True, what=" of parts"),
    ]


def _need_guild(has_guild: bool) -> None:
    if not has_guild:
        raise FineError("Only a Tier 1 or a dumpster fine can have no guild space involved.")


def split_fine(
    *,
    tier: int,
    has_guild: bool,
    named_fine: str = "",
    nuisance_amount: Decimal | None = None,
    labor_hours: Decimal | None = None,
    parts_cost: Decimal | None = None,
) -> list[Line]:
    """The lines a fine's money splits into, under the policy; their sum is the amount.

    An input not known yet is left out of the sum, so a draft adds up what it has. Tier 3 with no hours
    has no labor on it.

    Raises:
        FineError: An input is outside the policy's bounds, or the tier needs a guild and has none.
    """
    if labor_hours is not None and labor_hours <= 0:
        raise FineError("Hours of labor must be more than zero.")
    if parts_cost is not None and parts_cost <= 0:
        raise FineError("Parts cost must be more than zero.")
    if tier == Fine.Tier.NUISANCE:
        return _nuisance_split(nuisance_amount, has_guild=has_guild)
    if tier == Fine.Tier.NAMED:
        return _named_split(named_fine, has_guild=has_guild)
    if tier not in (Fine.Tier.LABOR, Fine.Tier.DAMAGE):
        raise ValueError(f"Unknown fine tier {tier!r}.")
    _need_guild(has_guild)
    parts = _parts_split(parts_cost) if tier == Fine.Tier.DAMAGE else []
    return parts + ([] if labor_hours is None else _labor_split(labor_hours))


def total(lines: Sequence[Line]) -> Decimal:
    return sum((line.amount for line in lines), _ZERO)


def reduced_amounts(amounts: Sequence[Decimal], new_total: Decimal) -> list[Decimal]:
    """``amounts`` cut in proportion to sum to ``new_total``, to the cent.

    Every line keeps its share of the whole. The cents rounding leaves over go one each to the lines that
    lost the largest fraction, earlier lines first on a tie.
    """
    old = [dollars_to_cents(amount) for amount in amounts]
    old_total, target = sum(old), dollars_to_cents(new_total)
    cut = [cents * target // old_total for cents in old]
    by_loss = sorted(range(len(old)), key=lambda i: (-(old[i] * target % old_total), i))
    for i in by_loss[: target - sum(cut)]:
        cut[i] += 1
    return [cents_to_dollars(cents) for cents in cut]


def _hours_text(hours: Decimal) -> str:
    return f"{hours.normalize():f} hour{'' if hours == 1 else 's'} of labor at $50 an hour"


def basis(fine: Fine) -> str:
    """How the original amount was reached, as the notice and the page say it; "" for Tier 1, which is a set amount."""
    parts = []
    if fine.tier == Fine.Tier.DAMAGE:
        cost = "Parts (cost not known yet)" if fine.parts_cost is None else f"${fine.parts_cost:,.2f} in parts"
        parts.append(f"{cost} plus 20%")
    if fine.labor_hours is not None:
        parts.append(_hours_text(fine.labor_hours))
    if fine.named_fine:
        parts.append("A set price for this fine")
    return ", and ".join(parts)


# --- Who ---------------------------------------------------------------------------------


def executors() -> QuerySet[Member]:
    """Active members with an account whom the leadership listing shows as :data:`DECIDER_TITLE`."""
    from membership.models import LeadershipRole, Member

    listed = LeadershipRole.objects.filter(title__iexact=DECIDER_TITLE, listing__is_listed=True)
    return Member.objects.active().filter(user__isnull=False, pk__in=listed.values("listing__member"))


def deciders(fine: Fine) -> QuerySet[Member]:
    """Who decides ``fine`` once contested: the Guild Executor, or the admins when nobody holds the title.

    The fined member never decides their own, so a fined Guild Executor's fine goes to the admins too.
    """
    holders = executors().exclude(pk=fine.member_id)
    return holders if holders.exists() else _admins().exclude(pk=fine.member_id)


def _admins() -> QuerySet[Member]:
    from membership.models import Member

    return Member.objects.active().filter(user__isnull=False, fog_role=Member.FogRole.ADMIN)


def judges(fine: Fine) -> QuerySet[Member]:
    """Who approves work instead of paying ``fine`` and marks it: its source of authority.

    The admins stand in when that person no longer may be one for its guild (:func:`authorities`, the rule a notice is
    sent by) or has no working account, so a held fine is never stuck, and when they are the member it fines.
    """
    authority = fine.source_of_authority
    standing = authorities(*_guilds(fine)).filter(pk=authority.pk)
    if authority.pk != fine.member_id and has_working_email(authority) and standing.exists():
        return standing
    return _admins().exclude(pk=fine.member_id)


def approvers(fine: Fine) -> QuerySet[Member]:
    """The admins who may approve ``fine``: never who wrote it, whom it pays for labor, or whom it fines."""
    barred = [pk for pk in (fine.issued_by_id, fine.labor_payee_id, fine.member_id) if pk is not None]
    return _admins().exclude(pk__in=barred)


def authorities(*guilds: Guild) -> QuerySet[Member]:
    """Who may be named the source of authority for any of ``guilds``: their officers, or an admin.

    With none, for a fine with no guild space involved, only an admin.
    """
    from membership.models import Member
    from membership.permissions import fining_officers

    return Member.objects.active().filter(
        Q(pk__in=fining_officers(*guilds).values("pk")) | Q(pk__in=_admins().values("pk"))
    )


def _own_member(request: HttpRequest) -> Member | None:
    return getattr(request.user, "member", None)


def can_view(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may see ``fine`` at all; its page and photo are a 404 to anyone else.

    The fined member sees it once its notice went out and never before, whatever else they are. Otherwise:
    admins, the guild's officers, the source of authority, and whoever decides contested fines.
    """
    from membership.permissions import _editing_member, can_fine

    own = _own_member(request)
    if own is not None and own.pk == fine.member_id:
        return not fine.is_unsent
    if can_fine(request, fine.guild):
        return True
    member = _editing_member(request)
    if member is None:
        return False
    return member.pk == fine.source_of_authority_id or executors().filter(pk=member.pk).exists()


def can_edit(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may edit or send ``fine``: whoever wrote it, while they may still fine for that guild.

    Only the writer, so "an officer billing for their own labor" is always the person who sends it.
    """
    from membership.permissions import can_fine

    own = _own_member(request)
    return fine.is_unsent and own is not None and own.pk == fine.issued_by_id and can_fine(request, fine.guild)


def can_send(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may send ``fine``: whoever may edit it, unless it waits for approval.

    An approved fine whose notice failed may also be sent again by an admin who could have approved it.
    """
    if fine.status == Fine.Status.AWAITING_APPROVAL:
        return False
    if can_edit(request, fine):
        return True
    return fine.status == Fine.Status.APPROVED and _is_effective_approver(request, fine)


def can_delete(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may delete ``fine`` before it is sent: whoever may edit it, or an admin not fined by it."""
    from membership.permissions import is_effective_staff

    own = _own_member(request)
    fined = own is not None and own.pk == fine.member_id
    return can_edit(request, fine) or (fine.is_unsent and is_effective_staff(request) and not fined)


def may_cancel(request: HttpRequest, fine: Fine) -> bool:
    """True when this request has the standing to cancel ``fine``, whatever its state.

    Whoever wrote it, while they may still fine for that guild, or an admin; never the member it fines.
    """
    from membership.permissions import can_fine, is_effective_staff

    own = _own_member(request)
    if own is None or own.pk == fine.member_id:
        return False
    return is_effective_staff(request) or (own.pk == fine.issued_by_id and can_fine(request, fine.guild))


def _is_one_of(request: HttpRequest, people: QuerySet[Member]) -> bool:
    from membership.permissions import _editing_member

    member = _editing_member(request)
    return member is not None and people.filter(pk=member.pk).exists()


def can_approve(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may approve ``fine`` now: an effective admin among :func:`approvers`."""
    return fine.status == Fine.Status.AWAITING_APPROVAL and _is_effective_approver(request, fine)


def _is_effective_approver(request: HttpRequest, fine: Fine) -> bool:
    from membership.permissions import is_effective_staff

    return is_effective_staff(request) and _is_one_of(request, approvers(fine))


def can_decide(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may decide ``fine`` now: it is contested or stands, and they are one of :func:`deciders`.

    An admin deciding for want of a Guild Executor must be one in effect, so a preview as a member can't.
    """
    from membership.permissions import is_effective_staff

    open_to_a_decision = fine.status == Fine.Status.CONTESTED or fine.can_change
    if not open_to_a_decision or not _is_one_of(request, deciders(fine)):
        return False
    return is_effective_staff(request) or _is_one_of(request, executors())


def is_judge(request: HttpRequest, fine: Fine) -> bool:
    """True when this request may approve and mark work on ``fine``, whatever its state: one of :func:`judges`.

    An admin standing in must be one in effect, so a preview as a member can't.
    """
    from membership.permissions import is_effective_staff

    if not _is_one_of(request, judges(fine)):
        return False
    own = cast("Member", _own_member(request))
    return own.pk == fine.source_of_authority_id or is_effective_staff(request)


def six_months_ago(now: datetime | None = None) -> datetime:
    """Where the policy's rolling 6 months start: a fine sent at or after it counts."""
    from dateutil.relativedelta import relativedelta

    return (now or timezone.now()) - relativedelta(months=6)


def recent_fines(member: Member, *, now: datetime | None = None) -> QuerySet[Fine]:
    """The member's fines sent in the last 6 months, newest first, for the officer writing another."""
    sent = Fine.objects.filter(member=member, sent_at__gte=six_months_ago(now))
    return sent.select_related("guild").prefetch_related("recompenses").order_by("-sent_at", "-pk")


# --- The violation register --------------------------------------------------------------


def can_see_register(request: HttpRequest) -> bool:
    """True when this request may open the violation register: an admin in effect, or the Guild Executor."""
    from membership.permissions import is_effective_staff

    return is_effective_staff(request) or _is_one_of(request, executors())


def register(*, last_six_months: bool = False) -> QuerySet[Fine]:
    """Every fine whose notice went out, newest first, whatever became of it.

    One still a draft or waiting for an approval is not listed: it stands against nobody, and its member has not
    been told of it.
    """
    sent = Fine.objects.filter(sent_at__isnull=False)
    if last_six_months:
        sent = sent.filter(sent_at__gte=six_months_ago())
    return (
        sent.select_related("member", "guild", "issued_by", "source_of_authority")
        .prefetch_related("refunds", "recompenses")
        .order_by("-sent_at", "-pk")
    )


# --- Drafts ------------------------------------------------------------------------------


def _locked(fine: Fine) -> Fine:
    """``fine`` read again with its row locked, for the check and the write that follow.

    ``no_key`` for the reason :func:`billing.refunds._locked` gives: a payout of its labor or parts may be on its way.

    Raises:
        FineError: It was deleted meanwhile.
    """
    locked = Fine.objects.select_for_update(no_key=True).filter(pk=fine.pk).first()
    if locked is None:
        raise FineError("This fine was deleted.")
    return locked


def save_draft(fine: Fine, *, nuisance_amount: Decimal | None = None) -> Fine:
    """Save ``fine`` as a draft with its amount and split worked out again from what is on it.

    An edit takes back any approval: an admin approved what it said before.

    Raises:
        FineError: Its notice already went out, or an input is outside the policy's bounds.
        IntegrityError: Another post of the same new form saved it first (``form_key``).
    """
    lines = split_fine(
        tier=fine.tier,
        has_guild=fine.guild_id is not None,
        named_fine=fine.named_fine,
        nuisance_amount=nuisance_amount,
        labor_hours=fine.labor_hours,
        parts_cost=fine.parts_cost,
    )
    with transaction.atomic():
        if fine.pk is not None and not _locked(fine).is_unsent:
            raise FineError("This fine was already sent, so it can't be changed.")
        fine.status = Fine.Status.DRAFT
        fine.approved_by = None
        fine.approved_at = None
        fine.amount = total(lines)
        fine.save()
        fine.splits.all().delete()
        FineSplit.objects.bulk_create(
            FineSplit(
                fine=fine,
                recipient_type=line.recipient_type,
                reason=line.reason,
                label=line.label,
                amount=line.amount,
                position=position,
                guild=fine.guild if line.recipient_type == _Recipient.GUILD else None,
                member=_payee(fine, line),
            )
            for position, line in enumerate(lines)
        )
    return fine


def _payee(fine: Fine, line: Line) -> Member | None:
    if line.recipient_type != _Recipient.MEMBER:
        return None
    return fine.labor_payee if line.reason == _Reason.LABOR else fine.parts_payee


def delete_unsent(fine: Fine) -> None:
    """Delete a fine that was never sent, with its photo.

    Raises:
        FineError: Its notice already went out; a fine that stands is kept.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if not locked.is_unsent:
            raise FineError("This fine was already sent, so it can't be deleted.")
        delete_files_after_commit([locked.photo])
        locked.delete()


def missing(fine: Fine) -> dict[str, str]:
    """What a draft still needs before its notice can go out: the input's name, and the words for it."""
    tier, sawstop = fine.tier, fine.named_fine == Fine.Named.SAWSTOP
    has_labor = tier == Fine.Tier.LABOR or sawstop or fine.labor_hours is not None
    has_parts = tier == Fine.Tier.DAMAGE or sawstop
    needs = (
        ("nuisance_amount", tier == Fine.Tier.NUISANCE and not fine.amount, "the amount"),
        ("labor_hours", tier == Fine.Tier.LABOR and fine.labor_hours is None, "the hours of labor"),
        ("labor_payee", has_labor and fine.labor_payee_id is None, "who did the work"),
        ("parts_cost", tier == Fine.Tier.DAMAGE and fine.parts_cost is None, "what the parts cost"),
        ("parts_payee", has_parts and fine.parts_payee_id is None, "who paid for the parts"),
    )
    return {name: words for name, needed, words in needs if needed}


# --- Approval and sending ----------------------------------------------------------------


def incident_total(fine: Fine) -> Decimal:
    """What every fine for ``fine``'s incident comes to together, itself at its amount on this instance."""
    others = Fine.objects.for_incident(fine).exclude(pk=fine.pk).aggregate(total=Sum("amount"))["total"]
    return fine.amount + (others or _ZERO)


def approval_reasons(fine: Fine) -> list[str]:
    """Why ``fine`` needs an admin's approval before its notice goes out, a sentence each; none when it doesn't."""
    reasons = []
    incident = incident_total(fine)
    if incident > APPROVAL_OVER:
        reasons.append(
            "It is over $200."
            if fine.amount > APPROVAL_OVER
            else f"This member's fines for this incident come to ${incident:,.2f} together, and an incident over "
            "$200 needs an admin's approval even when it is split into several fines."
        )
    if fine.labor_payee_id is not None and fine.labor_payee_id == fine.issued_by_id:
        reasons.append("It pays the officer who wrote it for their own labor.")
    return reasons


def _guilds(fine: Fine) -> list[Guild]:
    return [] if fine.guild is None else [fine.guild]


def writer_may_edit(fine: Fine) -> bool:
    """Whether whoever wrote ``fine`` may still fine for its guild, and so still edit it (:func:`can_edit`)."""
    return authorities(*_guilds(fine)).filter(pk=fine.issued_by_id).exists()


def has_working_email(member: Member) -> bool:
    """Whether an email reaches ``member``: not a deleted or an inactive account."""
    user = member.user
    return member.deleted_at is None and user is not None and user.is_active and bool(user.email.strip())


def is_reachable(member: Member) -> bool:
    """Whether ``member`` gets an email and can open the fine's page from it to contest or pay.

    Someone suspended or no longer a member is sent to the lockout page instead (:func:`core.member_lockout.lockout_reason`).
    """
    from core.member_lockout import lockout_reason

    return has_working_email(member) and lockout_reason(cast("User", member.user)) is None


def _check_ready(fine: Fine) -> None:
    """Refuse a fine whose notice can't go out as it stands, saying what to change.

    The people on it are read again here, since a draft may wait for weeks.

    Raises:
        FineError: Something is missing, the member can't get the notice, or someone named no longer may be.
    """
    gaps = missing(fine)
    if gaps:
        raise FineError(f"Before it can be sent, add {' and '.join(gaps.values())}.")
    if fine.owed_cents < STRIPE_MIN_CHARGE_CENTS:
        raise FineError("A fine must come to at least $0.50, the least a card can be charged.")
    if not is_reachable(fine.member):
        raise FineError(
            f"{fine.member.finance_name} can't use the portal or has no email, so the notice can't reach them."
        )
    # Only its writer can edit it, so once they no longer may, nobody can change who is on it.
    editable = writer_may_edit(fine)

    def _fix(change: str) -> str:
        return (
            f"Change {change}." if editable else "Its writer can no longer edit it, so delete it and write a new one."
        )

    authority = fine.source_of_authority
    if not authorities(*_guilds(fine)).filter(pk=authority.pk).exists():
        standing = "an admin" if fine.guild is None else f"an officer of {fine.guild.name} or an admin"
        raise FineError(f"{authority.finance_name} is no longer {standing}. {_fix('the source of authority')}")
    for payee, field in ((fine.labor_payee, "who did the work"), (fine.parts_payee, "who paid for the parts")):
        if payee is not None and (payee.deleted_at is not None or payee.status != payee.Status.ACTIVE):
            raise FineError(f"{payee.finance_name} is no longer an active member. {_fix(field)}")


def submit(fine: Fine) -> Fine:
    """Send ``fine``'s notice, or ask an admin to approve it first when it needs that.

    The caller has checked :func:`can_send` or :func:`can_approve` on ``fine`` as they hold it, so a row
    saved since then is refused: nobody sends words they have not read. The row stays locked while the email
    goes out, so a second submit waits and then finds it sent. ``sent_at`` is written only when the email
    was accepted, with the 48 hours counted from it.

    Returns:
        The fine as it now stands: SENT, or AWAITING_APPROVAL.

    Raises:
        FineError: It is not ready (:func:`_check_ready`), it changed, was already sent or is waiting, or the
            notice could not be emailed. Nothing about the fine changed.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if not locked.is_unsent:
            raise FineError("This fine was already sent.")
        if locked.status == Fine.Status.AWAITING_APPROVAL:
            raise FineError("This fine is waiting for an admin's approval.")
        if version(locked) != version(fine):
            raise FineError("This fine changed before it could be sent, so nothing was sent. Read it again.")
        _check_ready(locked)
        if locked.status == Fine.Status.DRAFT and approval_reasons(locked):
            locked.status = Fine.Status.AWAITING_APPROVAL
            locked.save(update_fields=["status", "updated_at"])
            delivered = True
        else:
            delivered = _send_notice(locked)
    # Outside the transaction, so the email log keeps its row for the send that failed.
    if not delivered:
        raise FineError("The notice email could not be sent, so this fine does not stand yet. Try again in a minute.")
    if locked.status == Fine.Status.AWAITING_APPROVAL:
        locked.told = _ask_for_approval(locked)
    return locked


def version(fine: Fine) -> str:
    """What names the fine as it reads now: an approval carries it, so nobody approves an edit they never saw."""
    return fine.updated_at.isoformat()


def approve(fine: Fine, *, by: Member, seen: str) -> Fine:
    """An admin approves ``fine`` as they saw it (``seen``, its :func:`version`), which sends its notice.

    The approval is kept when the email fails: the fine is then APPROVED, not sent, and its writer or an
    admin sends it again.

    Raises:
        FineError: It is not waiting or not ready, ``by`` may not approve it, it changed since they read it
            (before the approval or right after it), or the notice could not be sent.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if locked.status != Fine.Status.AWAITING_APPROVAL:
            raise FineError("This fine is not waiting for approval.")
        if not approvers(locked).filter(pk=by.pk).exists():
            raise FineError("Another admin has to approve this fine.")
        if version(locked) != seen:
            raise FineError("This fine changed since you opened it. Read it again, then approve it.")
        _check_ready(locked)
        locked.status = Fine.Status.APPROVED
        locked.approved_by = by
        locked.approved_at = timezone.now()
        locked.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
    return submit(locked)


def when_text(moment: datetime) -> str:
    """A moment on the makerspace's clock: "Wednesday, December 30 at 3:15 PM"."""
    local = timezone.localtime(moment)
    return f"{local:%A, %B} {local.day} at {local:%I:%M %p}".replace(" at 0", " at ")


def fine_url(fine: Fine) -> str:
    """The absolute URL of the fine's page, for emails."""
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{reverse('hub_fine', args=[fine.pk])}"


def notice_context(fine: Fine) -> dict[str, Any]:
    """What the notice email says, from a fine already carrying its send time."""
    assert fine.contest_deadline is not None
    guild = fine.guild
    return {
        "fine": fine,
        "first_name": fine.member.greeting_name.split(" ")[0],
        "basis": basis(fine),
        "deadline": when_text(fine.contest_deadline),
        "incident_day": f"{fine.incident_date:%A, %B} {fine.incident_date.day}",
        "fine_url": fine_url(fine),
        "guild_url": ""
        if guild is None
        else f"{settings.MEMBER_BASE_URL.rstrip('/')}{reverse('hub_guild_detail', args=[guild.slug])}",
    }


def _email_member(locked: Fine, event_key: str, *, what: str, subject: str) -> bool:
    """Send the fined member the notice or the invoice (``what``), an email in its own template; whether it went out."""
    from core.events.registry import Channel
    from core.events.senders import emit_with_email_shell

    work = locked.recompense
    # A fine held for repair is invoiced again once the work is marked: another email, not a repeat of the first.
    again = f":{work.pk}" if what == "invoice" and work is not None else ""
    result = emit_with_email_shell(
        event_key,
        target=locked,
        context={"user": locked.member.user},
        subject=subject,
        text_template=f"membership/emails/fine_{what}.txt",
        html_template=f"membership/emails/fine_{what}.html",
        template_context=notice_context(locked) if what == "notice" else invoice_context(locked),
        url=reverse("hub_fine", args=[locked.pk]),
        period=f"fine:{locked.pk}:{what}{again}",
    )
    return (locked.member.user_id, Channel.EMAIL) in result.delivered


def _send_notice(locked: Fine) -> bool:
    """Email the notice for a locked fine and stamp it sent; False, with nothing written, when it did not go out."""
    now = timezone.now()
    locked.sent_at = now
    locked.contest_deadline = now + CONTEST_WINDOW
    locked.original_amount = locked.amount
    if not _email_member(
        locked, "billing.fine_notice", what="notice", subject=f"You've been fined {locked.amount_display}"
    ):
        logger.error("Fine %s: the notice email did not go out, so it stays unsent.", locked.pk)
        return False
    locked.status = Fine.Status.SENT
    locked.save(update_fields=["status", "sent_at", "contest_deadline", "original_amount", "updated_at"])
    return True


# --- Contest and decision ----------------------------------------------------------------


def contest(fine: Fine, *, text: str) -> Fine:
    """The member contests ``fine``: it is held until it is decided, and whoever decides is emailed.

    The clock is read after the row's lock is held, so a contest that waited past the deadline is refused.

    Raises:
        FineError: The 48 hours are over, or it is not a sent fine nobody has contested.
    """
    with transaction.atomic():
        locked = _locked(fine)
        now = timezone.now()
        if locked.status == Fine.Status.CONTESTED:
            raise FineError("You already contested this fine.")
        if locked.status == Fine.Status.CANCELLED:
            raise FineError("This fine was cancelled. You owe nothing.")
        if locked.is_worked_off:
            raise FineError(_SETTLED)
        if not locked.contest_open(now):
            raise FineError("The 48 hours to contest this fine are over.")
        locked.status = Fine.Status.CONTESTED
        locked.contest_text = text
        locked.contested_at = now
        locked.save(update_fields=["status", "contest_text", "contested_at", "updated_at"])
    _tell(
        "billing.fine_contested",
        locked,
        to=deciders(locked),
        contest_text=locked.contest_text,
        period="contested",
    )
    return locked


def cancel(fine: Fine, *, by: Member) -> Fine:
    """Take back a sent fine inside its 48 hours: nothing is owed on it, and the member is emailed.

    The caller has checked :func:`may_cancel`. The clock is read after the row's lock is held, as
    :func:`contest` does. A contested fine is its decider's, and from the deadline on a fine stands.

    Raises:
        FineError: It was cancelled or contested, or the 48 hours are over.
    """
    with transaction.atomic():
        locked = _locked(fine)
        now = timezone.now()
        if locked.status == Fine.Status.CANCELLED:
            raise FineError("This fine was already cancelled.")
        if locked.status == Fine.Status.CONTESTED:
            raise FineError("The member contested this fine, so it can't be cancelled. It waits for a decision.")
        if locked.is_worked_off:
            raise FineError(_SETTLED)
        if not locked.contest_open(now):
            raise FineError("A fine can only be cancelled in the 48 hours after it is sent.")
        locked.status = Fine.Status.CANCELLED
        locked.cancelled_by = by
        locked.cancelled_at = now
        locked.save(update_fields=["status", "cancelled_by", "cancelled_at", "updated_at"])
    locked.told = _tell("billing.fine_cancelled", locked, to=None, period="cancelled")
    return locked


def reduction_problem(fine: Fine, amount: Decimal | None) -> str:
    """Why ``fine`` can't be reduced to ``amount``, or "" when it can."""
    if amount is None or amount <= 0:
        return "Say what the fine is reduced to."
    if amount != _cents(amount):
        return "Use whole cents."
    if amount >= fine.amount:
        return f"A reduced fine must be less than {fine.amount_display}."
    if fine.tier == Fine.Tier.NUISANCE and amount not in NUISANCE_AMOUNTS:
        return "A Tier 1 fine is $5 to $50, in $5 steps."
    if not fine.is_paid and dollars_to_cents(amount) < STRIPE_MIN_CHARGE_CENTS:
        return "A card can't be charged less than $0.50. Void it instead."
    return ""


def decide(
    fine: Fine,
    *,
    by: Member,
    decision: str,
    note: str,
    amount: Decimal | None = None,
) -> Fine:
    """Settle a contested fine: uphold it, reduce it to ``amount``, or void it. The member is emailed.

    A reduction cuts every split line in proportion (:func:`reduced_amounts`). A void keeps the amount and
    lines on record; nothing is owed on it. One that stands is invoiced right after; an invoice that fails
    to go out is the hourly job's to send (:func:`send_due_invoices`), never a reason to undo the decision.

    A fine that stands can still be reduced or voided, invoiced or not, paid or not. Its open Checkout is closed first, so the
    old amount can't be paid, and whatever was paid past the new amount is refunded in the same transaction:
    a crash after Stripe sent the refund leaves the old decision standing, and deciding again finds the
    refund already on the ledger from Stripe's webhook.

    The payouts of its labor and parts stay locked until the change is in, so the send job never sends a share at
    the old amount meanwhile. Whoever was already paid keeps it, and Past Lives covers the difference.

    Raises:
        FineError: It is not contested and does not stand, ``by`` may not decide it, or ``amount`` is no reduction.
    """
    paid_just_now = False
    with transaction.atomic():
        locked = _locked(fine)
        changing = locked.can_change
        if locked.status != Fine.Status.CONTESTED and not changing:
            raise FineError("This fine is not waiting for a decision.")
        if not deciders(locked).filter(pk=by.pk).exists():
            raise FineError("You can't decide this fine.")
        if changing and decision == Fine.Decision.UPHOLD:
            raise FineError("This fine already stands. You can reduce it or void it.")
        problem = reduction_problem(locked, amount) if decision == Fine.Decision.REDUCE else ""
        if problem:
            raise FineError(problem)
        if locked.is_payable:
            paid_just_now = _close_checkout(locked)
        list(locked.payouts.select_for_update(of=("self",)).order_by("pk"))
        # Read before the change: a refused refund whose money went back another way is owed nothing more.
        still_failing = sum(owed.cents for owed in locked.failed_refunds)
        if decision == Fine.Decision.REDUCE:
            assert amount is not None  # reduction_problem refuses a missing one
            _reduce(locked, amount)
        locked.status = Fine.Status.DECIDED
        locked.decision = Fine.Decision(decision)
        locked.decision_note = note
        locked.decided_by = by
        locked.decided_at = timezone.now()
        locked.save(
            update_fields=["status", "amount", "decision", "decision_note", "decided_by", "decided_at", "updated_at"]
        )
        _refund_excess(locked, covered=still_failing, by=by, reason=note)
    if paid_just_now:
        _send_receipt(locked)
    if changing:
        locked.told = _tell(
            "billing.fine_changed",
            locked,
            to=None,
            outcome_line=outcome_line(locked),
            money_line=_money_line(locked),
            period=f"changed:{locked.decided_at:%Y%m%dT%H%M%S%f}",
        )
    else:
        locked.told = _tell(
            "billing.fine_decided", locked, to=None, outcome_line=outcome_line(locked), period="decided"
        )
    if locked.awaits_invoice():
        invoice(locked)
        locked.refresh_from_db()
    return locked


def _reduce(locked: Fine, amount: Decimal) -> None:
    splits = list(locked.splits.all())
    for split, cut in zip(splits, reduced_amounts([split.amount for split in splits], amount), strict=True):
        split.amount = cut
    FineSplit.objects.bulk_update(splits, ["amount"])
    locked.amount = amount


_STILL_HELD = "It stays on hold while you do the work you agreed on."


def outcome_line(fine: Fine) -> str:
    """The decision in one sentence to the member."""
    if fine.decision == Fine.Decision.VOID:
        return "Your fine was voided. You owe nothing."
    held = f" {_STILL_HELD}" if fine.is_held else ""
    if fine.decision == Fine.Decision.REDUCE:
        return f"Your fine was reduced from {fine.original_amount_display} to {fine.amount_display}.{held}"
    if fine.is_paid or fine.is_worked_off:
        return "Your fine stands."
    return f"Your fine stands.{held or f' You owe {fine.amount_display}.'}"


def _money_line(fine: Fine) -> str:
    """What a change to a fine that stood means for the member's money, right after it was made."""
    if fine.is_paid:
        back = _back_line(fine)
        return f"You already paid it, so {back}" if back else "There is nothing more to pay."
    invoiced = fine.invoiced_at is not None
    if fine.is_void:
        return "The invoice we sent you no longer applies." if invoiced else "We won't send you an invoice."
    if fine.is_held:
        return "You don't have to pay anything while it is on hold."
    return f"You now owe {fine.amount_display}{'' if invoiced else ', and we will email you an invoice'}."


def _back_line(fine: Fine) -> str:
    """The end of a sentence on what goes back to the member: what this move sent, and what Stripe has refused.

    Empty when nothing does.
    """
    owed = sum(owed.cents for owed in fine.failed_refunds)
    late = "The refund didn't go through yet, and we'll send it again."
    if fine.sent_back:
        sent = f"{_dollars(fine.sent_back)} goes back to your card."
        return f"{sent} We still owe you {_dollars(owed)} more. {late}" if owed else sent
    return f"we owe you {_dollars(owed)} back. {late}" if owed else ""


# --- Invoice -----------------------------------------------------------------------------

InvoiceOutcome = Literal["sent", "failed", "unreachable", "not due"]


@dataclass(frozen=True)
class InvoiceRun:
    """What one run of the job did: invoices sent, failed (tried again next run) and with nobody to send them to."""

    sent: int
    failed: int
    unreachable: int


def invoice_context(fine: Fine) -> dict[str, Any]:
    """What the invoice email says: the notice's facts, and why this much is owed."""
    work = fine.recompense
    if work is not None and work.is_done:
        standing = f"The work you agreed on is done, so {work.covers_display} came off it."
    elif work is not None:
        standing = "The work you agreed on was not good enough, so it stands."
    elif fine.is_reduced:
        which = "The fine you contested" if fine.contested_at is not None else "Your fine"
        standing = f"{which} was reduced from {fine.original_amount_display} to {fine.amount_display}."
    elif fine.decision:
        standing = "The fine you contested was upheld."
    else:
        standing = "It was not contested in the 48 hours after its notice."
    return {**notice_context(fine), "standing": standing}


def invoice(fine: Fine) -> InvoiceOutcome:
    """Email the member ``fine``'s invoice when it is due and has not gone out, and stamp ``invoiced_at``.

    The clock is read after the row's lock is held, so a contest or a cancel that got there first is seen.
    The stamp is written in the transaction that sent the email, so a send that fails leaves the invoice due.
    """
    try:
        with transaction.atomic():
            locked = _locked(fine)
            now = timezone.now()
            if not locked.awaits_invoice(now):
                return "not due"
            if not is_reachable(locked.member):
                logger.warning(
                    "Fine %s: its member has no working account and email, so it can't be invoiced.", fine.pk
                )
                return "unreachable"
            delivered = _email_member(
                locked,
                "billing.fine_invoice",
                what="invoice",
                subject=f"Invoice for your {locked.amount_display} fine",
            )
            if delivered:
                locked.invoiced_at = now
                locked.save(update_fields=["invoiced_at", "updated_at"])
    except Exception:
        logger.exception("Fine %s: could not send its invoice; the next run tries again.", fine.pk)
        return "failed"
    if not delivered:
        logger.error("Fine %s: the invoice email did not go out; the next run tries again.", fine.pk)
        return "failed"
    return "sent"


def send_due_invoices() -> InvoiceRun:
    """Invoice every fine whose 48 hours ended uncontested, and any decided one whose invoice failed: the hourly job."""
    outcomes = [invoice(fine) for fine in Fine.objects.awaiting_invoice(timezone.now()).order_by("pk")]
    return InvoiceRun(
        sent=outcomes.count("sent"), failed=outcomes.count("failed"), unreachable=outcomes.count("unreachable")
    )


# --- Work instead of paying --------------------------------------------------------------


def hold_problem(fine: Fine) -> str:
    """Why no work can be agreed on for ``fine`` now, or "" when it can: from its notice until it is paid."""
    if fine.is_unsent:
        return "Its notice has not gone out yet."
    if fine.status == Fine.Status.CONTESTED:
        return "The member contested this fine, so it waits for a decision first."
    if fine.is_void or fine.is_cancelled:
        return "Nothing is owed on this fine."
    if fine.is_paid:
        return "This fine is already paid."
    if fine.is_held:
        return "This fine is already on hold for work."
    return _SETTLED if fine.is_worked_off else ""


def covers_problem(fine: Fine, covers: Decimal) -> str:
    """Why work can't take ``covers`` off ``fine``, or "" when it can. All of it is not an amount."""
    if covers <= 0:
        return "Say how much comes off when the work is done."
    if covers != _cents(covers):
        return "Use whole cents."
    if covers >= fine.amount:
        return f"That is all of it. Pick all of the fine, or an amount under {fine.amount_display}."
    if _is_too_little(fine.amount - covers):
        return "A card can't be charged less than $0.50. Cover all of it, or leave more to pay."
    return ""


def _is_too_little(left: Decimal) -> bool:
    return dollars_to_cents(left) < STRIPE_MIN_CHARGE_CENTS


def hold(fine: Fine, *, by: Member, kind: str, covers: Decimal | None, due_on: date, note: str) -> Fine:
    """The source of authority lets the member work ``fine`` off, all of it or (``covers``) part: it goes on hold.

    The invoice is taken back and its open Checkout closed for certain first, so a held fine can't be paid. The
    member is emailed. Contesting stays open for its 48 hours.

    Raises:
        FineError: ``by`` may not, it can't be held (:func:`hold_problem`), what is agreed is out of bounds, or its
            Checkout can't be closed: a payment is on its way or just went through, or Stripe did not answer.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if not judges(locked).filter(pk=by.pk).exists():
            raise FineError("Only the source of authority can approve work on this fine.")
        problem = hold_problem(locked) or ("" if covers is None else covers_problem(locked, covers))
        if problem:
            raise FineError(problem)
        if due_on < timezone.localdate():
            raise FineError("Pick today or a later day to finish by.")
        if locked.is_payable:
            _close_for_hold(locked)
        if not locked.is_paid:
            work = FineRecompense.objects.create(
                fine=locked,
                kind=kind,
                covers=covers,
                due_on=due_on,
                note=note,
                approved_by=by,
                approved_at=timezone.now(),
            )
            locked.invoiced_at = locked.unpaid_flagged_at = None  # the 30 days start again with its next invoice
            locked.save(update_fields=["invoiced_at", "unpaid_flagged_at", "updated_at"])
    if locked.is_paid:
        _send_receipt(locked)
        raise FineError("This fine was just paid, so there is nothing to work off.")
    locked.told = _tell(
        "billing.fine_work_approved",
        locked,
        to=None,
        work_note=work.note,
        due_day=day_text(work.due_on),
        work_line=work_line(locked, work),
        period=f"work:{work.pk}",
    )
    return locked


def _close_for_hold(locked: Fine) -> None:
    """Close the locked fine's open Checkout, or refuse the hold: unlike a decision, nothing may be paid after it.

    A payment Stripe says went through is settled here instead (:func:`_last_checkout`).
    """
    from billing import stripe_utils

    try:
        session = _last_checkout(locked)
        if session is None:
            return
        if session["status"] == "complete":
            raise FineError("A payment for this fine is on its way, so it can't go on hold.")
        stripe_utils.expire_checkout_session(session_id=session["id"])
    except stripe.StripeError as error:
        logger.warning("Fine %s: could not close its open Checkout.", locked.pk, exc_info=True)
        raise FineError(
            "We couldn't reach Stripe to close the payment page, so nothing changed. Try again in a minute."
        ) from error


def settles_all(fine: Fine, work: FineRecompense) -> bool:
    """Whether doing ``work`` leaves nothing to pay: it covers all of ``fine`` as it stands now, or all but what a card can take."""
    return work.covers is None or _is_too_little(fine.amount - work.covers)


def mark_work(fine: Fine, *, by: Member, work_pk: int, done: bool) -> Fine:
    """The source of authority marks the work on a held fine done, or not good enough. The hold ends either way.

    Done takes what it covered off the fine, every split line in proportion, or settles it when that is all of it.
    Not good enough leaves it standing in full. The member is emailed, and what is left is invoiced once it is due:
    now, or when its 48 hours end. ``work_pk`` is the work they were looking at, so a page left open never marks
    something agreed on since.

    Raises:
        FineError: ``by`` may not, nothing on it waits to be marked, that is not ``work_pk``, or it is contested and
            waits for its decision.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if not judges(locked).filter(pk=by.pk).exists():
            raise FineError("Only the source of authority can mark the work on this fine.")
        work = locked.recompense
        if work is None or not locked.is_held:
            raise FineError("No work on this fine is waiting to be marked.")
        if work.pk != work_pk:
            raise FineError("Other work was agreed on since you opened this fine. Read it again, then mark it.")
        if locked.status == Fine.Status.CONTESTED:
            raise FineError("The member contested this fine, so it waits for a decision first.")
        work.outcome = work.Outcome.DONE if done else work.Outcome.NOT_ACCEPTED
        work.marked_by = by
        work.marked_at = timezone.now()
        if done and settles_all(locked, work):
            work.covers = None  # a reduction since it was agreed may have left no more than it covers
        elif done:
            _reduce(locked, locked.amount - cast(Decimal, work.covers))
            locked.save(update_fields=["amount", "updated_at"])
        work.save(update_fields=["covers", "outcome", "marked_by", "marked_at"])
    locked.told = _tell(
        "billing.fine_work_marked", locked, to=None, work_line=work_line(locked, work), period=f"work:{work.pk}:marked"
    )
    if locked.awaits_invoice():
        invoice(locked)
        locked.refresh_from_db()
    return locked


def day_text(day: date) -> str:
    """A day as an email says it: "Friday, January 15"."""
    return f"{day:%A, %B} {day.day}"


def work_line(fine: Fine, work: FineRecompense) -> str:
    """What ``work`` means for the member's money, to them: while it is under way, or as it was marked."""
    if work.is_open:
        if settles_all(fine, work):
            return "When it's done, you owe nothing."
        return f"When it's done, {work.covers_display} comes off your fine and you owe the rest."
    if fine.is_worked_off:
        return "The work you agreed on is done. You owe nothing."
    if work.is_done:
        said = f"The work you agreed on is done, so {work.covers_display} came off your fine."
    else:
        said = "The work you agreed on was not good enough."
    # What was decided on the fine since says itself what is owed, if anything.
    over = fine.is_void or fine.is_cancelled or fine.status == Fine.Status.CONTESTED
    return said if over or fine.is_paid else f"{said} You owe {fine.amount_display}."


# --- Left unpaid -------------------------------------------------------------------------


def unpaid_fine_for(member: Member, guild_id: int | None) -> Fine | None:
    """The member's oldest unpaid fine from this guild, which closes its orientations and equipment to them.

    From when its invoice went out until it is paid, held for repair or voided. A fine with no guild closes nothing.
    """
    if guild_id is None:
        return None
    return _unpaid_with_guild(member).filter(guild_id=guild_id).first()


def unpaid_fines_of(member: Member) -> list[Fine]:
    """The oldest unpaid fine from each guild whose booking is closed to ``member``, for a page that shows many guilds."""
    oldest: dict[int | None, Fine] = {}
    for fine in _unpaid_with_guild(member):
        oldest.setdefault(fine.guild_id, fine)
    return list(oldest.values())


def _unpaid_with_guild(member: Member) -> QuerySet[Fine]:
    unpaid = Fine.objects.unpaid().filter(member=member, guild__isnull=False)
    return unpaid.select_related("guild").order_by("invoiced_at", "pk")


def block_line(fine: Fine) -> str:
    """Why booking with the guild is closed, to the member who owes ``fine`` and nobody else."""
    return (
        f"Pay your {fine.amount_display} fine from {fine.guild_label} to book its orientations or reserve "
        "its equipment again."
    )


@dataclass(frozen=True)
class ReminderRun:
    """What one run told people about: ``sent``, and ``failed``, tried again next run."""

    sent: int
    failed: int


def _any_working_email(fine: Fine, people: QuerySet[Member]) -> bool:
    """Whether any of ``people`` can be emailed about ``fine``. When none can, trying each hour would only fail the job."""
    if any(has_working_email(person) for person in people.select_related("user")):
        return True
    logger.error("Fine %s: nobody who should hear about it has a working account and email.", fine.pk)
    return False


def tell_overdue_work() -> ReminderRun:
    """Tell whoever marks it, once, that agreed work is past its due date and not marked. Nothing else changes."""
    late = FineRecompense.objects.filter(
        outcome="", due_on__lt=timezone.localdate(), overdue_told_at__isnull=True
    ).select_related("fine")
    return _tell_each([work.fine for work in late.order_by("pk")], _tell_work_is_overdue)


def flag_unpaid_fines() -> ReminderRun:
    """Email the admins, once per invoice, about each fine still unpaid 30 days after its invoice. Nobody is suspended."""
    overdue = Fine.objects.unpaid().filter(
        invoiced_at__lte=timezone.now() - Fine.UNPAID_FLAG_AFTER, unpaid_flagged_at__isnull=True
    )
    return _tell_each(list(overdue.order_by("pk")), _flag_unpaid)


def _tell_each(waiting: Sequence[Fine], tell: Callable[[Fine], bool | None]) -> ReminderRun:
    """Run ``tell`` on each fine with its row locked, the stamp it writes committing with the email it sent."""
    said: list[bool | None] = []
    for fine in waiting:
        try:
            with transaction.atomic():
                said.append(tell(_locked(fine)))
        except Exception:
            logger.exception("Fine %s: could not tell anyone about it; the next run tries again.", fine.pk)
            said.append(False)
    return ReminderRun(sent=said.count(True), failed=said.count(False))


def _tell_work_is_overdue(locked: Fine) -> bool | None:
    """Whether the email went out; None when there is nothing to say any more, or a contest has to be decided first."""
    work = locked.recompense
    if work is None or not locked.is_held or work.overdue_told_at or locked.status == Fine.Status.CONTESTED:
        return None
    people = judges(locked)
    if not _any_working_email(locked, people):
        return None
    told = _tell(
        "billing.fine_work_overdue",
        locked,
        to=people,
        work_note=work.note,
        due_day=day_text(work.due_on),
        period=f"work:{work.pk}:overdue",
    )
    if told:
        work.overdue_told_at = timezone.now()
        work.save(update_fields=["overdue_told_at"])
    return told


def _flag_unpaid(locked: Fine) -> bool | None:
    """Whether the email went out; None when it was paid, held, voided or flagged meanwhile, or no admin has an email."""
    admins = _admins().exclude(pk=locked.member_id)
    if not locked.is_overdue or locked.unpaid_flagged_at or not _any_working_email(locked, admins):
        return None
    told = _tell(
        "billing.fine_unpaid",
        locked,
        to=admins,
        invoiced_day=day_text(timezone.localtime(locked.invoiced_at).date()),
        period=f"unpaid:{locked.invoiced_at:%Y%m%dT%H%M%S%f}",
    )
    if told:
        locked.unpaid_flagged_at = timezone.now()
        locked.save(update_fields=["unpaid_flagged_at", "updated_at"])
    return told


# --- Paying ------------------------------------------------------------------------------


def start_checkout(fine: Fine) -> str:
    """The Stripe Checkout page that takes what ``fine`` comes to now.

    The row stays locked across the Stripe calls, so two windows pressing Pay take turns: the second finds
    the first's session still open and gets the same page, which Stripe lets be paid once. A new session is
    made only when Stripe says the last one is over, or after closing one for an older amount. A session that is
    complete but not paid is a payment still on its way, so nothing new is opened for that either.

    Raises:
        FineError: It can't be paid: not invoiced, voided, still processing, or already paid, which Stripe may only
            now have said.
        stripe.StripeError: Stripe could not answer. Nothing was charged.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if locked.is_paid:
            raise FineError("This fine is already paid.")
        if locked.is_held:
            raise FineError("This fine is on hold, so there is nothing to pay now.")
        if not locked.is_payable:
            raise FineError("There is nothing to pay on this fine.")
        session = _last_checkout(locked)
        if session is not None and session["status"] == "complete":
            raise FineError("Your payment is still processing. We'll email you a receipt when it goes through.")
        url = "" if locked.is_paid else _payment_page(locked, session)
    if locked.is_paid:
        _send_receipt(locked)
        raise FineError("This fine is already paid.")
    return url


def _payment_page(locked: Fine, session: dict[str, Any] | None) -> str:
    """The open ``session``'s page when it is for what the locked fine comes to; else a new session's, the old one closed."""
    from billing import stripe_utils

    if session is not None:
        if session["amount_total"] == locked.owed_cents:
            return str(session["url"])
        stripe_utils.expire_checkout_session(session_id=session["id"])
    base = settings.MEMBER_BASE_URL.rstrip("/")
    created = stripe_utils.create_checkout_session(
        amount_cents=locked.owed_cents,
        product_name=locked.item_label,
        customer_email=locked.member.primary_email,
        success_url=f"{base}{reverse('hub_fine_return', args=[locked.pk])}",
        cancel_url=fine_url(locked),
        metadata={"kind": CHECKOUT_KIND, "fine_id": str(locked.pk)},
        # Fresh every time: a session whose answer was lost reached nobody, and Stripe would replay the
        # failure, or refuse the key for a new amount, if it were used again.
        idempotency_key=f"fine-{locked.pk}-{uuid4().hex}",
        cards_only=True,  # nothing that settles days later: a second payment could land beside it
    )
    locked.stripe_session_id = created["id"]
    locked.save(update_fields=["stripe_session_id", "updated_at"])
    return created["url"]


def _last_checkout(locked: Fine) -> dict[str, Any] | None:
    """The locked fine's last Checkout while it still matters: "open", or "complete" with its payment on the way.

    None when it expired or Stripe has none. One Stripe says was paid is settled here, and is None too.
    """
    from billing import stripe_utils

    if not locked.stripe_session_id:
        return None
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=locked.stripe_session_id)
    except stripe_utils.CheckoutSessionNotFound:
        return None
    if session["payment_status"] == "paid":
        _settle(locked, session["payment_intent"], session["id"], session["amount_total"])
        return None
    return None if session["status"] == "expired" else session


def _close_checkout(locked: Fine) -> bool:
    """Close the locked fine's open Checkout before its amount changes; whether it turned out to be paid already.

    Stripe being down never holds up a decision, nor does a payment still processing, which can't be closed: one
    that lands at the old amount is recorded and the difference refunded (:func:`mark_paid`).
    """
    from billing import stripe_utils

    try:
        session = _last_checkout(locked)
        if session is not None and session["status"] == "open":
            stripe_utils.expire_checkout_session(session_id=session["id"])
    except stripe.StripeError:
        logger.warning("Fine %s: could not close its open Checkout.", locked.pk, exc_info=True)
    return locked.is_paid


def _settle(locked: Fine, payment_intent: str, session_id: str, cents: int) -> None:
    """Stamp a locked, unpaid fine paid with what Stripe took, and send back anything past what it now comes to.

    What the receipt says is worked out here, as things stood when the payment landed. One that lands though the fine
    was held, or worked off, still counts: the hold ends as paid, or all of it goes back.
    """
    locked.paid_at = timezone.now()
    locked.invoiced_at = locked.invoiced_at or locked.paid_at  # holding it took the invoice back
    locked.paid_cents = cents
    locked.stripe_payment_id = payment_intent
    locked.stripe_session_id = session_id
    locked.save(
        update_fields=[
            "paid_at",
            "invoiced_at",
            "paid_cents",
            "stripe_payment_id",
            "stripe_session_id",
            "updated_at",
        ]
    )
    _refund_excess(locked, covered=0, by=None, reason="Paid after the fine was reduced, voided or worked off.")
    when = when_text(locked.paid_at)
    back = _back_line(locked)
    if locked.is_void or locked.is_worked_off:
        ended = "voided" if locked.is_void else "worked off"
        locked.paid_line = (
            f"Your {locked.paid_display} payment came in on {when}, after this fine was {ended}, so {back}"
        )
    elif back:
        locked.paid_line = f"You paid {locked.paid_display} on {when}, after this fine was reduced to {locked.amount_display}, so {back}"
    else:
        locked.paid_line = f"You paid {locked.paid_display} for your fine on {when}. Thank you."


def mark_paid(
    fine: Fine, *, payment_intent: str, session_id: str, amount_total: int
) -> Literal["paid", "already", "another"]:
    """Record a payment Stripe confirmed, once, and send the receipt: where the webhook and the return page both land.

    A payment that lands after the fine was reduced or voided is recorded at what Stripe took, and the
    difference is refunded at once. One that lands on a held or worked off fine should not have been possible, so the
    Billing Administrators hear.

    Returns:
        "paid" when this call recorded it, "already" when this payment was recorded before, and "another"
        when a different payment paid it first, so this one has no home.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if locked.is_paid:
            return "already" if locked.stripe_payment_id == payment_intent else "another"
        surprising = locked.is_held or locked.is_worked_off
        _settle(locked, payment_intent, session_id, amount_total)
    _send_receipt(locked)
    if surprising:
        _alert_paid_though_closed(locked)
    return "paid"


def _alert_paid_though_closed(fine: Fine) -> None:
    """Tell the Billing Administrators a payment landed on a fine whose payment page was closed. It is recorded already."""
    from billing.webhook_handlers import _flat_html
    from core.events.senders import emit_flat_email

    if fine.is_worked_off:
        what = "after the work agreed on had settled it. " + (
            "Stripe refused the refund, so it waits on Payments."
            if fine.refund_refused
            else "All of it is going back to their card."
        )
    else:
        what = "while it was on hold for work. The fine is recorded as paid and the hold is over."
    body = (
        f"{fine.member.finance_name} paid {fine.paid_display} for a fine {what}\n\n"
        f"The fine: {fine_url(fine)}\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{fine.stripe_payment_id}"
    )
    logger.error("Fine %s: payment %s landed on it held or worked off.", fine.pk, fine.stripe_payment_id)
    try:
        emit_flat_email(
            "membership.orientation_orphan_payment",
            subject="A fine was paid while it could not be",
            text_body=body,
            html_body=_flat_html(body),
            period=f"fine:{fine.pk}:paid-closed",
        )
    except Exception:
        logger.exception("Fine %s: could not tell the Billing Administrators.", fine.pk)


def reconcile(fine: Fine) -> bool:
    """Ask Stripe about the fine's last Checkout when the member lands back from it; whether the fine is now paid.

    The webhook is the usual path, but it can lag. Stripe being down reads as not paid yet.
    """
    from billing import stripe_utils

    if fine.is_paid:
        return True
    if not fine.stripe_session_id:
        return False
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=fine.stripe_session_id)
    except Exception:
        logger.exception("Fine %s: could not ask Stripe about its Checkout.", fine.pk)
        return False
    if session["payment_status"] != "paid":
        return False
    mark_paid(
        fine,
        payment_intent=session["payment_intent"],
        session_id=session["id"],
        amount_total=session["amount_total"],
    )
    return True


def _refund_excess(locked: Fine, *, covered: int, by: Member | None, reason: str) -> None:
    """Refund what the locked fine now owes back, through the shared refund service.

    ``covered`` is what earlier refused refunds still owe, which their own Retry sends. The fine's ``sent_back`` is
    then what went, or is on its way; or its ``refund_refused`` is True. A refund Stripe refuses stays on the ledger
    as FAILED, with Retry, and the Billing Administrators are told: whoever decided the fine may not be able to refund.
    """
    from billing import refunds

    cents = max(0, locked.due_back_cents - covered)
    if not cents:
        return
    try:
        refunds.issue_refund(
            locked,
            amount_cents=cents,
            reason=reason,
            actor=None if by is None else by.user,
        )
    except RefundError:
        logger.exception("Fine %s: Stripe refused its %s refund.", locked.pk, _dollars(cents))
        failed = PaymentRefund.objects.filter(fine=locked, status=PaymentRefund.Status.FAILED).latest("pk")
        locked.refund_refused = True
        transaction.on_commit(lambda: refunds.alert_refund_failed(failed))
    else:
        locked.sent_back = cents


def _send_receipt(fine: Fine) -> None:
    """The member's receipt for what they paid, once."""
    _tell("billing.fine_paid", fine, to=None, paid_amount=fine.paid_display, paid_line=fine.paid_line, period="paid")


def send_refund_receipt(refund: PaymentRefund) -> None:
    """Tell the member a refund of their fine went, once per refund; the refund service calls it."""
    _tell(
        "billing.fine_refunded",
        cast(Fine, refund.fine),
        to=None,
        refund_amount=_dollars(refund.amount_cents),
        period=f"refund:{refund.pk}",
    )


# --- Emails ------------------------------------------------------------------------------


def _tell(event_key: str, fine: Fine, *, to: QuerySet[Member] | None, period: str, **extra: str) -> bool:
    """Emit one of the fine's copy mode events: to the fined member, or to exactly the members in ``to``.

    The move it reports is already committed, so a failure here is logged and never undoes it. A member
    whose account is deleted or inactive is sent nothing: their old address reaches nobody. One locked out of the
    portal still is, since what happened to their fine or their money is theirs to know.

    Returns:
        Whether anybody's email went out.
    """
    from core.events.emit import emit
    from core.events.registry import Channel

    if to is None and not has_working_email(fine.member):
        return False
    context = {
        "user": fine.member.user,
        "member_name": fine.member.display_name,
        "guild_name": fine.guild_label,
        "fine_tier": fine.tier_label,
        "fine_amount": fine.amount_display,
        "fine_url": fine_url(fine),
        "decision_note": fine.decision_note,
        **extra,
    }
    try:
        result = emit(
            event_key,
            target=fine,
            context=context,
            url=reverse("hub_fine", args=[fine.pk]),
            period=f"fine:{fine.pk}:{period}",
            recipient_user_ids=None if to is None else {pk for pk in to.values_list("user_id", flat=True) if pk},
        )
    except Exception:
        logger.exception("Fine %s: could not send %s.", fine.pk, event_key)
        return False
    return any(channel == Channel.EMAIL for _user, channel in result.delivered)


def _ask_for_approval(fine: Fine) -> bool:
    """Email the admins who may approve ``fine``, again after an edit; whether any of them was emailed."""
    return _tell(
        "billing.fine_needs_approval",
        fine,
        to=approvers(fine),
        issuer_name=fine.issued_by.display_name,
        reason_line=" ".join(approval_reasons(fine)),
        period=f"approval:{fine.updated_at:%Y%m%dT%H%M%S%f}",
    )
