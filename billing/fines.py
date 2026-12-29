"""Fines under the Fines & Remediation Charges Policy v1.0.0 (#1676, part 1): amounts, notice, contest, decision.

The one place the policy's numbers live. :func:`split_fine` turns a tier and its inputs into
:class:`Line` rows, in exact cents, whose sum *is* the amount; nothing else adds a fine up, the form's
live amount included. The rest of the module is the moves between states, each under the row's lock with
the state read again after it is held::

    draft --submit--> sent --contest--> contested --decide--> decided (uphold, reduce or void)
    sent --cancel--> cancelled, before the deadline and only while nobody contested it
    draft --submit--> awaiting approval --approve--> approved --send--> sent

A fine stands only once its notice email went out: :func:`submit` stamps ``sent_at`` in the transaction
that sent it, and a send that fails leaves the row unsent. The 48 hours run from ``sent_at``.

Nothing here bills. Billing an uncontested fine starts at ``contest_deadline``; it must lock the row and
find it still SENT, which :func:`contest` can no longer change from that moment on.

Who may do what is decided here too (:func:`can_view`, :func:`can_approve`, :func:`can_decide`), beside
:func:`membership.permissions.can_fine`, who may write one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from billing.models import Fine, FineSplit, cents_to_dollars, dollars_to_cents
from core.files import delete_files_after_commit

if TYPE_CHECKING:
    from collections.abc import Sequence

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

_Recipient = FineSplit.RecipientType
_Reason = FineSplit.Reason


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
    """True when this request may decide ``fine`` now: it is contested and they are one of :func:`deciders`.

    An admin deciding for want of a Guild Executor must be one in effect, so a preview as a member can't.
    """
    from membership.permissions import is_effective_staff

    if fine.status != Fine.Status.CONTESTED or not _is_one_of(request, deciders(fine)):
        return False
    return is_effective_staff(request) or _is_one_of(request, executors())


def recent_fines(member: Member, *, now: datetime | None = None) -> QuerySet[Fine]:
    """The member's fines sent in the last 6 months, newest first, for the officer writing another."""
    from dateutil.relativedelta import relativedelta

    since = (now or timezone.now()) - relativedelta(months=6)
    return Fine.objects.filter(member=member, sent_at__gte=since).select_related("guild").order_by("-sent_at", "-pk")


# --- Drafts ------------------------------------------------------------------------------


def _locked(fine: Fine) -> Fine:
    """``fine`` read again with its row locked, for the check and the write that follow.

    Raises:
        FineError: It was deleted meanwhile.
    """
    locked = Fine.objects.select_for_update().filter(pk=fine.pk).first()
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


def _check_ready(fine: Fine) -> None:
    """Refuse a fine whose notice can't go out as it stands, saying what to change.

    The people on it are read again here, since a draft may wait for weeks.

    Raises:
        FineError: Something is missing, the member can't get the notice, or someone named no longer may be.
    """
    gaps = missing(fine)
    if gaps:
        raise FineError(f"Before it can be sent, add {' and '.join(gaps.values())}.")
    member, user = fine.member, fine.member.user
    if member.deleted_at is not None or user is None or not user.is_active or not user.email.strip():
        raise FineError(f"{member.finance_name} has no working account and email, so the notice can't reach them.")
    authority = fine.source_of_authority
    if not authorities(*_guilds(fine)).filter(pk=authority.pk).exists():
        standing = "an admin" if fine.guild is None else f"an officer of {fine.guild.name} or an admin"
        raise FineError(f"{authority.finance_name} is no longer {standing}. Change the source of authority.")
    for payee, field in ((fine.labor_payee, "who did the work"), (fine.parts_payee, "who paid for the parts")):
        if payee is not None and (payee.deleted_at is not None or payee.status != payee.Status.ACTIVE):
            raise FineError(f"{payee.finance_name} is no longer an active member. Change {field}.")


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


def _send_notice(locked: Fine) -> bool:
    """Email the notice for a locked fine and stamp it sent; False, with nothing written, when it did not go out."""
    from core.events.registry import Channel
    from core.events.senders import emit_with_email_shell

    now = timezone.now()
    locked.sent_at = now
    locked.contest_deadline = now + CONTEST_WINDOW
    locked.original_amount = locked.amount
    result = emit_with_email_shell(
        "billing.fine_notice",
        target=locked,
        context={"user": locked.member.user},
        subject=f"You've been fined {locked.amount_display}",
        text_template="membership/emails/fine_notice.txt",
        html_template="membership/emails/fine_notice.html",
        template_context=notice_context(locked),
        url=reverse("hub_fine", args=[locked.pk]),
        period=f"fine:{locked.pk}:notice",
    )
    if (locked.member.user_id, Channel.EMAIL) not in result.delivered:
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
    return ""


def decide(fine: Fine, *, by: Member, decision: str, note: str, amount: Decimal | None = None) -> Fine:
    """Settle a contested fine: uphold it, reduce it to ``amount``, or void it. The member is emailed.

    A reduction cuts every split line in proportion (:func:`reduced_amounts`). A void keeps the amount and
    lines on record; nothing is owed on it.

    Raises:
        FineError: It is not contested, ``by`` may not decide it, or ``amount`` is no reduction.
    """
    with transaction.atomic():
        locked = _locked(fine)
        if locked.status != Fine.Status.CONTESTED:
            raise FineError("This fine is not waiting for a decision.")
        if not deciders(locked).filter(pk=by.pk).exists():
            raise FineError("You can't decide this fine.")
        if decision == Fine.Decision.REDUCE:
            problem = reduction_problem(locked, amount)
            if problem or amount is None:
                raise FineError(problem)
            _reduce(locked, amount)
        locked.status = Fine.Status.DECIDED
        locked.decision = Fine.Decision(decision)
        locked.decision_note = note
        locked.decided_by = by
        locked.decided_at = timezone.now()
        locked.save(
            update_fields=["status", "amount", "decision", "decision_note", "decided_by", "decided_at", "updated_at"]
        )
    locked.told = _tell("billing.fine_decided", locked, to=None, outcome_line=outcome_line(locked), period="decided")
    return locked


def _reduce(locked: Fine, amount: Decimal) -> None:
    splits = list(locked.splits.all())
    for split, cut in zip(splits, reduced_amounts([split.amount for split in splits], amount), strict=True):
        split.amount = cut
    FineSplit.objects.bulk_update(splits, ["amount"])
    locked.amount = amount


def outcome_line(fine: Fine) -> str:
    """The decision in one sentence to the member."""
    if fine.decision == Fine.Decision.VOID:
        return "Your fine was voided. You owe nothing."
    if fine.decision == Fine.Decision.REDUCE:
        return f"Your fine was reduced from {fine.original_amount_display} to {fine.amount_display}."
    return f"Your fine stands. You owe {fine.amount_display}."


# --- Emails ------------------------------------------------------------------------------


def _tell(event_key: str, fine: Fine, *, to: QuerySet[Member] | None, period: str, **extra: str) -> bool:
    """Emit one of the fine's copy mode events: to the fined member, or to exactly the members in ``to``.

    The move it reports is already committed, so a failure here is logged and never undoes it.

    Returns:
        Whether anybody's email went out.
    """
    from core.events.emit import emit
    from core.events.registry import Channel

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
