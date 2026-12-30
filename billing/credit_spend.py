"""Dollar credit spent where money is taken: the plan, the hold and its release (#1490 part 4).

Credit pays first and the card pays the rest. The spend is decided under the paying member's row
lock, the dollar counterpart of #787's equipment lock (``membership.equipment._locked_credit_balance``):
the balance is read inside the lock and the negative SPENT line is written before it is let go, so
two tabs spending one balance at once cannot both have it.

A class signup's SPENT lines are a hold while the row is PENDING. Releasing the hold (an abandoned
checkout, a re-mint at a new price) deletes them, as #787's unpaid hold takes its SPENT line with
it, because the spend never happened. Once the row confirms they are its payment.

Every SPENT line names the gift certificate whose money it spends (#1490 part 5): a code's line
its own certificate, and a member's credit is drawn oldest certificate first, one line per
certificate, credit with no certificate behind it last. A payee's share is then sent from each
certificate's own Stripe charge (``Payout.transfer_parts``). A certificate imported from Gift Up has no
charge (#1931), so its credit counts as credit with no certificate behind it and the share is owed by hand.

Three things are paid with credit (#1490 part 7): a class signup, an equipment reservation and a
tab charge. Each line names the one it paid for (``Credit.registration``, ``reservation`` or
``tab_charge``), and the helpers here take any of the three as ``source``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from django.db import transaction
from django.db.models import Min, Sum

from billing.exceptions import CreditChangedError, RefundNotPossibleError, SignupMovedOnError
from billing.models import Credit

if TYPE_CHECKING:
    from billing.models import GiftCertificate, TabCharge
    from classes.models import Registration
    from membership.models import EquipmentReservation, Member
    from sell.models import Sale

    #: Something credit pays for (#1490 part 7).
    Payable: TypeAlias = Registration | EquipmentReservation | TabCharge

#: Stripe refuses a USD charge under $0.50, so a card part is 0 or at least this.
STRIPE_MIN_CHARGE_CENTS = 50


@dataclass(frozen=True)
class CreditSpend:
    """How one price is paid: a gift code's part, then the member's credit, then the card.

    ``credit_cents`` is all the credit (code and member), ``code_cents`` the code's share of it
    from a code holding ``code_balance_cents``, and the member pays the rest of it from ``balance_cents``.
    ``line_ids`` are the ledger lines a hold wrote for it, so the hold can be told from a later one.
    """

    price_cents: int
    balance_cents: int
    credit_cents: int
    code_balance_cents: int = 0
    code_cents: int = 0
    line_ids: tuple[int, ...] = field(default=(), compare=False)

    @property
    def member_cents(self) -> int:
        """What the member's own credit pays."""
        return self.credit_cents - self.code_cents

    @property
    def card_cents(self) -> int:
        """What the card pays."""
        return self.price_cents - self.credit_cents

    @property
    def left_cents(self) -> int:
        """The member's credit still on their balance after this spend."""
        return self.balance_cents - self.member_cents

    @property
    def code_left_cents(self) -> int:
        """What stays on the gift code after this spend."""
        return self.code_balance_cents - self.code_cents

    @property
    def covers(self) -> bool:
        """True when credit pays it all, so no card is needed."""
        return self.credit_cents > 0 and self.card_cents == 0


def plan_spend(price_cents: int, balance_cents: int, code_balance_cents: int = 0) -> CreditSpend:
    """A gift code first, the member's credit next, the card the rest, and never a card part Stripe would refuse.

    A card part between 1 and 49 cents uses that much less credit so the card pays $0.50, taken
    off the member's part before the code's; credit that covers the whole price covers it.
    """
    code_balance = max(0, code_balance_cents)
    credit = max(0, min(max(0, balance_cents) + code_balance, price_cents))
    if 0 < price_cents - credit < STRIPE_MIN_CHARGE_CENTS:
        credit = max(0, price_cents - STRIPE_MIN_CHARGE_CENTS)
    return CreditSpend(
        price_cents=price_cents,
        balance_cents=max(0, balance_cents),
        credit_cents=credit,
        code_balance_cents=code_balance,
        code_cents=min(code_balance, credit),
    )


def _lock_members(*member_ids: int | None) -> None:
    """Take the row locks on these members, in pk order so two spends never wait on each other crosswise."""
    from membership.models import Member

    ids = sorted({pk for pk in member_ids if pk is not None})
    list(Member.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))


def _lock_certificates(*certificate_ids: int | None) -> None:
    """Take the row locks on these gift certificates, in pk order; always before any member's (#1490 part 4c)."""
    from billing.models import GiftCertificate

    ids = sorted({pk for pk in certificate_ids if pk is not None})
    list(GiftCertificate.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))


def _lock_unpaid(*registrations: Registration) -> list[Registration]:
    """Lock these signups' rows, in pk order, and read them; always before a certificate or a member, as the webhook does.

    Raises:
        SignupMovedOnError: If any of them is not PENDING any more: only an unpaid signup may hold credit.
    """
    from classes.models import Registration, RegistrationStatus

    ids = [registration.pk for registration in registrations]
    rows = list(Registration.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    if len(rows) != len(ids) or any(row.status != RegistrationStatus.PENDING for row in rows):
        raise SignupMovedOnError
    return rows


def hold_for_registration(
    registration: Registration,
    member: Member | None,
    *,
    price_cents: int,
    shown_cents: int,
    certificate: GiftCertificate | None = None,
    code_shown_cents: int = 0,
) -> CreditSpend:
    """Hold a gift code's and ``member``'s credit against a PENDING class signup, replacing any hold it has.

    The code pays first, then the member's credit. The old hold goes back and both balances are
    read again inside the locks (the certificate's row, then the member's), so a re-mint at a new
    price or a changed choice spends exactly what this submission planned, and two checkouts on one
    code cannot both spend it. ``member`` is None when the signup uses no member credit and
    ``certificate`` None when it uses no code. ``shown_cents`` and ``code_shown_cents`` are what the
    page showed coming off each: when the balances under the locks plan anything else, nothing moves.
    What the signup holds is read off its locked row, never off ``registration``, which another tab may
    have changed since.

    Raises:
        CreditChangedError: If the credit this would spend differs from what the page showed.
        SignupMovedOnError: If the signup is not PENDING any more; what it was paid with stays.
    """
    with transaction.atomic():
        [row] = _lock_unpaid(registration)
        if member is None and certificate is None and not row.credit_cents:
            # Nothing to spend and nothing held: nothing more to lock or write.
            spend = plan_spend(price_cents, 0)
            if spend.credit_cents != shown_cents + code_shown_cents:
                raise CreditChangedError
            registration.credit_cents = 0
            return spend
        held = list(Credit.objects.held_by(registration).values_list("member_id", "certificate_id"))
        _lock_certificates(certificate.pk if certificate is not None else None, *(code for _, code in held))
        _lock_members(member.pk if member is not None else None, *(owner for owner, _ in held))
        Credit.objects.held_by(registration).delete()
        balance = Credit.objects.dollar_balance(member) if member is not None else 0
        code_balance = Credit.objects.code_balance(certificate) if certificate is not None else 0
        spend = plan_spend(price_cents, balance, code_balance)
        if spend.member_cents != shown_cents or spend.code_cents != code_shown_cents:
            raise CreditChangedError
        lines = []
        if spend.code_cents:
            lines.append(
                _dollar_line(registration, -spend.code_cents, Credit.Kind.SPENT, None, cast("Any", certificate).pk)
            )
        if spend.member_cents:
            lines.extend(_member_spend_lines(registration, cast("Any", member).pk, spend.member_cents))
        written = Credit.objects.bulk_create(lines)
        registration.credit_cents = spend.credit_cents
        registration.save(update_fields=["credit_cents"])
    return replace(spend, line_ids=tuple(line.pk for line in written))


def release_request_hold(registration: Registration, spend: CreditSpend) -> None:
    """Give back the hold ``spend`` made, when the unpaid signup still has it: a later hold or a payment is left alone."""
    with transaction.atomic():
        try:
            _lock_unpaid(registration)
        except SignupMovedOnError:
            return
        held = set(Credit.objects.held_by(registration).values_list("pk", flat=True))
        if held and held == set(spend.line_ids):
            release_registration_hold(registration)
            registration.save(update_fields=["credit_cents"])


@dataclass(frozen=True)
class SeatShare:
    """One seat's part of a group order's credit (#1671): the gift code's cents and the member's."""

    registration: Registration
    code_cents: int
    member_cents: int


def split_order_credit(registrations: list[Registration], spend: CreditSpend) -> list[SeatShare]:
    """Spread an order's credit across its seats, evenly to the cent, the gift code's part filling seats first.

    Every seat costs the same, so each seat's credit is the order's credit divided by the seats, the odd
    cents on the first seats, and no seat's credit passes its price. Within that, the code pays first,
    seat by seat, and the member's credit the rest. Each seat then refunds its own share by the rule one
    seat uses (``plan_refund``).
    """
    count = len(registrations)
    base, extra = divmod(spend.credit_cents, count)
    code_left = spend.code_cents
    shares = []
    for index, registration in enumerate(registrations):
        seat_credit = base + (1 if index < extra else 0)
        code = min(code_left, seat_credit)
        code_left -= code
        shares.append(SeatShare(registration=registration, code_cents=code, member_cents=seat_credit - code))
    return shares


def hold_for_order(
    registrations: list[Registration],
    member: Member | None,
    *,
    price_cents: int,
    shown_cents: int,
    certificate: GiftCertificate | None = None,
    code_shown_cents: int = 0,
) -> tuple[CreditSpend, list[SeatShare]]:
    """Hold a gift code's and ``member``'s credit against every PENDING seat of a group order (#1671).

    :func:`hold_for_registration` for an order: the code and the member's credit cover as much of the
    order's total (``price_cents`` a seat) as they hold, and the card pays the rest, exactly as on one seat.
    One plan under one set of locks, split across the seats by :func:`split_order_credit`, one hold per
    seat, so each seat carries its own credit and card share for its webhook settle and its refund.

    Raises:
        CreditChangedError: If the credit this would spend differs from what the page showed.
        SignupMovedOnError: If a seat was let go since the order was written.
    """
    total = price_cents * len(registrations)
    if member is None and certificate is None:
        # Nothing to spend: the seats are new, so nothing is held either. No lock, no write.
        spend = plan_spend(total, 0)
        if spend.credit_cents != shown_cents + code_shown_cents:
            raise CreditChangedError
        return spend, split_order_credit(registrations, spend)
    with transaction.atomic():
        _lock_unpaid(*registrations)
        _lock_certificates(certificate.pk if certificate is not None else None)
        _lock_members(member.pk if member is not None else None)
        balance = Credit.objects.dollar_balance(member) if member is not None else 0
        code_balance = Credit.objects.code_balance(certificate) if certificate is not None else 0
        spend = plan_spend(total, balance, code_balance)
        if spend.member_cents != shown_cents or spend.code_cents != code_shown_cents:
            raise CreditChangedError
        shares = split_order_credit(registrations, spend)
        for share in shares:
            # Written seat by seat: the member's lines draw on what each certificate still holds, so the
            # next seat has to see this one's spend or two seats would draw the same certificate's cents.
            lines = []
            if share.code_cents:
                lines.append(
                    _dollar_line(
                        share.registration, -share.code_cents, Credit.Kind.SPENT, None, cast("Any", certificate).pk
                    )
                )
            if share.member_cents:
                lines.extend(_member_spend_lines(share.registration, cast("Any", member).pk, share.member_cents))
            Credit.objects.bulk_create(lines)
            share.registration.credit_cents = share.code_cents + share.member_cents
            share.registration.save(update_fields=["credit_cents"])
    return spend, shares


def release_registration_hold(registration: Registration) -> int:
    """Give back the credit a PENDING class signup was holding; returns the cents released.

    Called inside the cancel that ends the hold, so the release and the cancel commit together.
    """
    released = registration.credit_cents
    Credit.objects.held_by(registration).delete()
    registration.credit_cents = 0
    return released


def settle_paid_hold(
    registration: Registration,
    *,
    planned_cents: int,
    member_id: int,
    code_cents: int = 0,
    certificate_id: int | None = None,
) -> int:
    """Make a paid signup's credit what its paid session was planned with; returns the cents still owed.

    The row's hold may not be that session's: a resume re-held credit for a newer session, or the
    checkout was abandoned and its hold released, before an older session was paid. A hold the
    session did not plan goes back, and credit it planned is taken again: ``code_cents`` from
    ``certificate_id``'s code first, then ``planned_cents`` of ``member_id``'s. Call inside the
    confirm's transaction.
    """
    # The code part held, by code: a resume may hold the same cents on another code than the session planned.
    held_codes = dict(
        Credit.objects.held_by(registration)
        .filter(member__isnull=True)
        .order_by()
        .values_list("certificate_id")
        .annotate(total=Sum("amount"))
    )
    planned_codes = {certificate_id: -code_cents} if code_cents else {}
    if registration.credit_cents == planned_cents + code_cents and held_codes == planned_codes:
        return 0
    release_registration_hold(registration)
    owed = 0
    if code_cents:
        owed += code_cents - retake_for_paid_registration(registration, certificate_id=certificate_id, cents=code_cents)
    if planned_cents:
        owed += planned_cents - retake_for_paid_registration(registration, member_id=member_id, cents=planned_cents)
    return owed


def retake_for_paid_registration(
    registration: Registration, *, cents: int, member_id: int | None = None, certificate_id: int | None = None
) -> int:
    """Take credit again for a checkout paid after its hold was released; returns the cents taken.

    From ``member_id``'s balance, or ``certificate_id``'s code when that is given. The card already
    paid its part, so this takes what the balance still holds, up to ``cents``, and never refuses:
    whatever it cannot take stays owed on the signup. Adds to the row's ``credit_cents``. Call
    inside the confirm's transaction.
    """
    from billing.models import GiftCertificate
    from membership.models import Member

    if certificate_id is not None:
        _lock_certificates(certificate_id)
        balance = Credit.objects.code_balance(GiftCertificate.objects.get(pk=certificate_id))
        member_id = None
    else:
        _lock_members(member_id)
        balance = Credit.objects.dollar_balance(Member.objects.get(pk=cast("int", member_id)))
    taken = max(0, min(cents, balance))
    if taken and certificate_id is not None:
        _dollar_line(registration, -taken, Credit.Kind.SPENT, None, certificate_id).save()
    elif taken:
        Credit.objects.bulk_create(_member_spend_lines(registration, cast("int", member_id), taken))
    registration.credit_cents += taken
    return taken


def locked_dollar_balance(member_id: int) -> int:
    """Lock ``member_id``'s row and read their dollar credit under it, in cents (#1490 part 7).

    Call inside the transaction that then writes the spend with :func:`spend_member_credit`: two
    spends of one balance (a tab charge and a booking, two tabs) wait on each other, and the second
    reads what the first left.
    """
    from membership.models import Member

    _lock_members(member_id)
    return Credit.objects.dollar_balance(Member.objects.get(pk=member_id))


def spend_member_credit(source: Payable, member_id: int, cents: int) -> None:
    """Write ``cents`` of ``member_id``'s credit as SPENT lines on ``source``, oldest certificate first (#1490 part 7).

    Call under :func:`locked_dollar_balance`'s lock, with no more than the balance it read.
    """
    if cents:
        Credit.objects.bulk_create(_member_spend_lines(source, member_id, cents))


@dataclass(frozen=True)
class RefundSplit:
    """Where one refund goes: ``credit_cents`` back to credit, the rest to the card."""

    amount_cents: int
    credit_cents: int

    @property
    def card_cents(self) -> int:
        """What goes back to the card through Stripe."""
        return self.amount_cents - self.credit_cents


def plan_refund(amount_cents: int, *, card_left: int, credit_left: int, all_as_credit: bool) -> RefundSplit:
    """Split a refund the way the payment was made, or all to credit (#1490 part 4b).

    How it was paid: the card gets its share of what is left, ``amount * card_left / (card_left +
    credit_left)`` rounded half up to the cent, and credit the rest, so the parts always sum to the
    amount and neither passes what that side has left. A card part of 1 to 49 cents, which Stripe would
    refuse as a charge, goes up to 50 cents when the card and the amount have that much, and otherwise
    to 0 with credit taking it. With no credit left this is a plain card refund, as before credit.
    """
    if all_as_credit:
        return RefundSplit(amount_cents=amount_cents, credit_cents=amount_cents)
    total = card_left + credit_left
    card = (2 * amount_cents * card_left + total) // (2 * total)
    card = max(amount_cents - credit_left, min(card, card_left))
    if 0 < card < STRIPE_MIN_CHARGE_CENTS:
        if min(amount_cents, card_left) >= STRIPE_MIN_CHARGE_CENTS:
            card = STRIPE_MIN_CHARGE_CENTS
        elif amount_cents <= credit_left:
            card = 0
    return RefundSplit(amount_cents=amount_cents, credit_cents=amount_cents - card)


def refund_home(source: Payable) -> tuple[int | None, int | None] | None:
    """Who holds money refunded as credit beyond what ``source`` spent: its spender, its payer, or its code.

    The payer is a gift's signed in buyer, never the recipient (#1490 part 6), else the signup's member.
    Returns ``(member_id, certificate_id)`` with one of the two set, or None when there is nobody, a guest who paid with no code, so All as credit is not offered.
    """
    spent = list(Credit.objects.held_by(source).order_by("pk").values_list("member_id", "certificate_id"))
    member_id = next((member for member, _ in spent if member is not None), _payer_id(source))
    if member_id is not None:
        return (member_id, None)
    certificate_id = next((certificate for _, certificate in spent if certificate is not None), None)
    return (None, certificate_id) if certificate_id is not None else None


def _payer_id(source: Payable) -> int | None:
    """The member who paid for ``source``: a signup's payer (None for a guest), a booking's member, a tab's."""
    from billing.models import TabCharge
    from classes.models import Registration

    if isinstance(source, TabCharge):
        return cast("int", source.tab.member_id)
    if isinstance(source, Registration):
        return source.payer_member_id
    return cast("int", source.member_id)


def give_back(source: Payable, cents: int) -> None:
    """Return ``cents`` of a refund as credit: first to whoever spent it, then the rest to :func:`refund_home`.

    The ledger is append only: each owner (a member, or a gift code) gets a RESTORED line for the
    credit they spent and have not had back, and anything beyond that, the card part of an All as
    credit refund, is one REFUNDED line. Call inside the refund's transaction, under its lock on the
    source row, so two refunds never return the same credit.

    Raises:
        RefundNotPossibleError: If credit beyond what was spent has nobody to hold it.
    """
    owners = (
        Credit.objects.dollars()
        .filter(**{source_field(source): source}, kind__in=(Credit.Kind.SPENT, Credit.Kind.RESTORED))
        .order_by()
        .values("member_id", "certificate_id")
        .annotate(net=Sum("amount"), first=Min("pk"))
        .order_by("first")
    )
    lines = []
    left = cents
    for owner in owners:
        part = min(left, -owner["net"])
        if part > 0:
            lines.append(_dollar_line(source, part, Credit.Kind.RESTORED, owner["member_id"], owner["certificate_id"]))
            left -= part
    if left:
        home = refund_home(source)
        if home is None:
            raise RefundNotPossibleError("Nobody holds credit for this signup, so it can only go back to the card.")
        lines.append(_dollar_line(source, left, Credit.Kind.REFUNDED, *home))
    Credit.objects.bulk_create(lines)


def _member_spend_lines(source: Payable, member_id: int, cents: int) -> list[Credit]:
    """``cents`` of a member's credit as unsaved SPENT lines, one per certificate it draws from, oldest first.

    Call under the member's row lock, after reading a balance of at least ``cents``: the sources
    sum to that balance, so they always cover it.
    """
    lines = []
    left = cents
    for certificate_id, held in Credit.objects.member_sources(member_id):
        part = min(left, held)
        if part:
            lines.append(_dollar_line(source, -part, Credit.Kind.SPENT, member_id, certificate_id))
        left -= part
    return lines


@dataclass(frozen=True)
class PaidParts:
    """How a class signup's or a reservation's money still stands (#1490 part 5): the card's part, each certificate's, and by hand.

    ``credit_cents_by_certificate`` maps a certificate pk, or None for credit with no certificate's
    Stripe charge behind it (none at all, or one imported from Gift Up, #1931), to the credit it paid
    that no refund has given back. ``hand_cents`` is what staff
    marked paid by hand: money outside Stripe, so no share of it is sent from any charge.
    """

    card_cents: int
    credit_cents_by_certificate: dict[int | None, int]
    hand_cents: int = 0

    @property
    def has_credit(self) -> bool:
        """True when credit paid any of it."""
        return bool(self.credit_cents_by_certificate)

    @property
    def credit_without_certificate(self) -> bool:
        """True when some of its credit has no certificate's Stripe charge behind it, so no share of it can be sent."""
        return None in self.credit_cents_by_certificate


def paid_parts(source: Registration | EquipmentReservation | Sale) -> PaidParts:
    """How ``source`` was paid, less refunds: the card part Stripe still holds, and the credit by certificate.

    ``source`` is a class signup, an equipment reservation (#1490 part 7) or a piece sale (part 8).
    Reads ``source.credits`` with each line's certificate and, for a signup or a reservation, ``source.refunds``,
    so a list prefetches them (``reconciliation.class_line_prefetches``, ``credits_prefetch``). The card part is what Stripe charged (the price less
    credit and money paid by hand) less the card parts of succeeded refunds. A piece sale is never
    refunded: its card part is what the card paid.
    """
    from billing.models import PaymentRefund
    from sell.models import Sale

    credit: dict[int | None, int] = {}
    for line in source.credits.all():
        if line.unit == Credit.Unit.DOLLARS and line.kind in (Credit.Kind.SPENT, Credit.Kind.RESTORED):
            charged_to = None if line.certificate is None or line.certificate.is_imported else line.certificate_id
            credit[charged_to] = credit.get(charged_to, 0) - line.amount
    credit = {key: cents for key, cents in credit.items() if cents > 0}
    if isinstance(source, Sale):
        card = source.card_cents if source.stripe_payment_intent_id else 0
        return PaidParts(card_cents=card, credit_cents_by_certificate=credit)
    charged = source.card_paid_cents - source.hand_paid_cents if source.stripe_payment_id else 0
    returned = sum(r.card_cents for r in source.refunds.all() if r.status == PaymentRefund.Status.SUCCEEDED)
    return PaidParts(
        card_cents=max(0, charged - returned),
        credit_cents_by_certificate=credit,
        hand_cents=source.hand_paid_cents,
    )


def source_field(source: Payable) -> str:
    """The :class:`~billing.models.Credit` field that points at ``source``: ``registration``, ``reservation`` or ``tab_charge``.

    Raises:
        TypeError: If ``source`` is not something credit pays for.
    """
    from billing.models import TabCharge
    from classes.models import Registration
    from membership.models import EquipmentReservation

    if isinstance(source, Registration):
        return "registration"
    if isinstance(source, EquipmentReservation):
        return "reservation"
    if isinstance(source, TabCharge):
        return "tab_charge"
    raise TypeError(f"Credit does not pay for {type(source).__name__}")


def _dollar_line(source: Payable, cents: int, kind: str, member_id: int | None, certificate_id: int | None) -> Credit:
    """One unsaved dollar line of ``kind`` for ``source``, owned by the member or the code."""
    return Credit(
        unit=Credit.Unit.DOLLARS,
        amount=cents,
        kind=kind,
        member_id=member_id,
        certificate_id=certificate_id,
        **{source_field(source): source},
    )
