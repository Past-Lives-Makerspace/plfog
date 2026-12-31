"""Buy a gift certificate: the buy page's Checkout, the paid transition and the two emails (#1490 part 2).

Anyone can buy one, a signed in member from My Tab or anyone at all on the public classes
site. Pay makes a pending :class:`~billing.models.GiftCertificate` and opens a Stripe Checkout
tagged ``kind=gift_certificate``. The webhook and the return page both funnel the paid
session through :func:`mark_issued`, which issues the certificate once under its row lock
(a code, and the code's BOUGHT dollar line in the credit ledger) and enqueues
:func:`send_gift_certificate_emails` on the durable task queue: the recipient's certificate
and the buyer's receipt, each sent once.

Selling waits behind ``BillingSettings.gift_certificates_enabled`` (off by default), so no
code exists before redeeming and spending do (#1490 parts 3 to 5). A Checkout already paid
is issued whatever the switch says: the money is in hand.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.tasks import task
from django.urls import reverse

from core.events.registry import BILLING_GIFT_CERTIFICATE_REVERSED
from core.tasks import enqueue_on_commit

if TYPE_CHECKING:
    from uuid import UUID

    from django.contrib.auth.models import User

    from billing.models import CertificateFreeze, Credit, GiftCertificate, GiftCertificateResend
    from membership.models import Member

logger = logging.getLogger(__name__)

#: The ``metadata["kind"]`` every certificate Checkout carries; the webhook handler self-filters on it.
CHECKOUT_KIND = "gift_certificate"
#: The two pages a certificate is bought from; the return lands back on the one it came from.
Source = Literal["member", "public"]
_TOKEN_SALT = "gift-certificate-checkout"
_TOKEN_MAX_AGE = 30 * 24 * 3600  # outlives any Checkout Session by a wide margin
#: The emails' event keys (core/events/registry.py).
RECIPIENT_EVENT = "billing.gift_certificate"
RECEIPT_EVENT = "billing.gift_certificate_receipt"


def is_selling() -> bool:
    """Whether the buy pages are open: the Billing Settings switch.

    One read, never a write: the public topbar asks on every catalog page, and the singleton
    not existing yet means the switch was never turned on.
    """
    from billing.models import BillingSettings

    return BillingSettings.objects.filter(pk=1, gift_certificates_enabled=True).exists()


def _base_url(source: Source) -> str:
    """The host a source's pages live on: the members host for My Tab, the classes site otherwise."""
    if source == "member":
        return str(settings.MEMBER_BASE_URL).rstrip("/")
    return str(settings.BOOK_BASE_URL).rstrip("/")


def buy_path(source: Source) -> str:
    """The buy page a source's buyer started on."""
    return reverse("hub_gift_certificate" if source == "member" else "classes:gift_certificates")


def make_return_token(certificate: GiftCertificate, source: Source) -> str:
    """Sign the Checkout return and cancel links for one certificate and the page it was bought on."""
    return signing.dumps({"gift": certificate.pk, "from": source}, salt=_TOKEN_SALT)


def read_return_token(token: str) -> tuple[GiftCertificate, Source]:
    """Decode a return token to its certificate and the page it was bought on.

    Raises:
        signing.BadSignature: If the token is invalid or expired.
        GiftCertificate.DoesNotExist: If the certificate no longer exists.
    """
    from billing.models import GiftCertificate

    data = signing.loads(token, salt=_TOKEN_SALT, max_age=_TOKEN_MAX_AGE)
    source: Source = "member" if data["from"] == "member" else "public"
    return GiftCertificate.objects.get(pk=data["gift"]), source


def start_checkout(
    *,
    amount_cents: int,
    recipient_name: str,
    recipient_email: str,
    message: str,
    from_name: str,
    buyer_name: str,
    buyer_email: str,
    buyer: Member | None,
    source: Source,
) -> str:
    """Make a pending certificate, open its Stripe Checkout, and return the hosted page's URL.

    One certificate per Pay press, so the certificate's pk is the idempotency key: a retry of
    the same press reuses the session, and a second press is a second certificate.
    """
    from billing import stripe_utils
    from billing.models import GiftCertificate

    certificate = GiftCertificate.objects.create(
        amount_cents=amount_cents,
        recipient_name=recipient_name,
        recipient_email=recipient_email,
        message=message,
        from_name=from_name,
        buyer_name=buyer_name,
        buyer_email=buyer_email,
        buyer=buyer,
    )
    token = make_return_token(certificate, source)
    base = _base_url(source)
    session = stripe_utils.create_checkout_session(
        amount_cents=amount_cents,
        product_name=f"Past Lives gift certificate for {recipient_name}",
        customer_email=buyer_email,
        success_url=f"{base}{reverse('classes:gift_certificate_paid', args=[token])}",
        cancel_url=f"{base}{reverse('classes:gift_certificate_cancelled', args=[token])}",
        metadata={"kind": CHECKOUT_KIND, "certificate_id": str(certificate.pk)},
        idempotency_key=f"gift-certificate-{certificate.pk}",
    )
    certificate.stripe_session_id = session["id"]
    certificate.save(update_fields=["stripe_session_id"])
    return session["url"]


def mark_issued(
    certificate_pk: int, *, payment_intent: str, session_id: str, amount_total: int | None
) -> Literal["issued", "already", "gone"]:
    """Issue a paid certificate once: THE single "money is in hand" transition for a certificate.

    The webhook and the return page both funnel through here. The row is re-read under
    ``select_for_update`` and only a pending one is issued, so a re-delivered webhook racing
    the return page makes one code, one ledger line and one pair of emails. A difference
    between what Stripe collected and the certificate is logged, never absorbed silently.

    Returns:
        ``"issued"`` when this call issued it; ``"already"`` when it was issued before;
        ``"gone"`` when no such certificate exists.
    """
    from billing.models import GiftCertificate

    with transaction.atomic():
        locked = GiftCertificate.objects.select_for_update().filter(pk=certificate_pk).first()
        if locked is None:
            return "gone"
        if locked.is_issued:
            if locked.stripe_payment_id != payment_intent:
                logger.error(
                    "Gift certificate %s was paid by %s and again by %s. Refund the second from the Stripe dashboard.",
                    locked.pk,
                    locked.stripe_payment_id,
                    payment_intent,
                )
            return "already"
        if amount_total is not None and amount_total != locked.amount_cents:
            logger.warning(
                "Gift certificate %s: Stripe collected %s cents against a %s cent certificate.",
                locked.pk,
                amount_total,
                locked.amount_cents,
            )
        locked.issue(payment_intent=payment_intent, session_id=session_id)
        locked.log_bought()
        enqueue_on_commit(send_gift_certificate_emails, locked.pk)
    return "issued"


def reconcile_landed_checkout(certificate: GiftCertificate) -> str:
    """Ask Stripe and issue the certificate when the buyer lands on the return page.

    The webhook is the primary path, but it can lag; the landing asks Stripe directly so the
    buyer hears "sent" at once.

    Returns:
        :func:`mark_issued`'s outcome when Stripe says paid; ``"pending"`` when it is not paid
        yet or there is no session; ``"unknown"`` when Stripe cannot be asked.
    """
    from billing import stripe_utils

    if certificate.is_issued:
        return "already"
    if not certificate.stripe_session_id:
        return "pending"
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=certificate.stripe_session_id)
    except Exception:
        logger.exception("Landing reconcile: could not read the session for gift certificate %s.", certificate.pk)
        return "unknown"
    if session["payment_status"] != "paid":
        return "pending"
    return mark_issued(
        certificate.pk,
        payment_intent=session["payment_intent"],
        session_id=session["id"],
        amount_total=session["amount_total"],
    )


#: Line breaks and the other characters that do not print. A name may hold one; an email's subject may not.
CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _subject(words: str) -> str:
    """``words`` safe as an email's subject: a name with a line break in it would otherwise stop the whole send."""
    return CONTROL_CHARACTERS.sub(" ", words)


def email_context(certificate: GiftCertificate, *, cents: int | None = None) -> dict[str, object]:
    """What both emails say: the certificate, and where the code is used.

    ``cents`` is what the code still holds, on an email sent again (#1932); None is the whole amount.
    """
    return {
        "certificate": certificate,
        "amount": certificate.amount_words(certificate.amount_cents if cents is None else cents),
        "tab_url": f"{_base_url('member')}{reverse('hub_tab_detail')}",
        "classes_url": f"{_base_url('public')}{reverse('classes:public_list')}",
    }


@task
def send_gift_certificate_emails(certificate_id: int) -> None:
    """Email the recipient their certificate and the buyer a receipt, each once.

    Safe to run twice: each email's emit period is the certificate's own, so the spine's
    delivery ledger drops a repeat. Both go by ``email_to`` with no bell, since either person
    may have no account. A certificate not issued sends nothing.
    """
    from billing.models import GiftCertificate
    from core.events.senders import emit_with_email_shell

    certificate = GiftCertificate.objects.get(pk=certificate_id)
    if not certificate.is_issued:
        return
    context = email_context(certificate)
    emit_with_email_shell(
        RECIPIENT_EVENT,
        target=certificate,
        context={"member": None},
        subject=_subject(
            f"{certificate.from_name} sent you a {certificate.amount_display} Past Lives gift certificate"
        ),
        text_template="billing/email/gift_certificate.txt",
        html_template="billing/email/gift_certificate.html",
        template_context=context,
        email_to=certificate.recipient_email,
        period=f"gift_certificate:{certificate.pk}:recipient",
        recipient_user_ids=set(),
    )
    emit_with_email_shell(
        RECEIPT_EVENT,
        target=certificate,
        context={"member": None},
        subject=_subject(
            f"Your receipt: {certificate.amount_display} gift certificate for {certificate.recipient_name}"
        ),
        text_template="billing/email/gift_certificate_receipt.txt",
        html_template="billing/email/gift_certificate_receipt.html",
        template_context=context,
        email_to=certificate.buyer_email,
        period=f"gift_certificate:{certificate.pk}:receipt",
        recipient_user_ids=set(),
        log_activity=False,
    )


# ---------------------------------------------------------------------------
# Resend Email (#1932)
# ---------------------------------------------------------------------------


def left_to_send(certificate: GiftCertificate) -> int:
    """What the code still holds, in cents, for an email sent again: what an unpaid checkout holds is still counted.

    Raises:
        CertificateNotResendableError: If its payment went back, or nothing is left on it.
    """
    from billing.exceptions import CertificateNotResendableError
    from billing.reconciliation import code_holdings

    if certificate.frozen_at is not None:
        raise CertificateNotResendableError(
            "This certificate's payment was refunded or disputed, so its code no longer works. Nothing was sent."
        )
    cents = code_holdings([certificate.pk]).get(certificate.pk, 0)
    if cents <= 0:
        raise CertificateNotResendableError(
            "This certificate has already been redeemed, so there is nothing left on it. Nothing was sent."
        )
    return cents


def resend(certificate_pk: int, *, email: str, by: User, press: UUID) -> GiftCertificateResend:
    """Save a certificate's corrected address and send its email there again.

    The certificate's row is locked, so two presses of one Send at once make one resend: the second finds the first's.
    Only the same address from the same modal (``press``) is a double press. A corrected address is a new resend, and
    so is one whose email is already known not to have gone out.
    The email is queued and goes out only once the address is saved. The buyer's receipt is never sent again.

    Raises:
        CertificateNotResendableError: If its payment went back, or nothing is left on it.
        GiftCertificate.DoesNotExist: If it was never issued.
    """
    from billing.models import GiftCertificate, GiftCertificateResend

    with transaction.atomic():
        certificate = GiftCertificate.objects.select_for_update().get(pk=certificate_pk, issued_at__isnull=False)
        last = certificate.resends.filter(press=press).last()
        if last is not None and last.sent_to == email and not last.went_wrong:
            return last
        left_to_send(certificate)
        certificate.recipient_email = email
        certificate.save(update_fields=["recipient_email"])
        made = GiftCertificateResend.objects.create(certificate=certificate, sent_to=email, sent_by=by, press=press)
        enqueue_on_commit(send_resent_certificate_email, made.pk)
    logger.info("Gift certificate %s: resend %s asked for by user %s", certificate.pk, made.pk, by.pk)
    return made


@task
def send_resent_certificate_email(resend_id: int) -> None:
    """Email a certificate again to the address one Send saved: the same code and message, and what the code holds now.

    Records what really happened on the resend, which the certificate's page reads. Safe to run twice, as
    :func:`send_gift_certificate_emails` is. A code used up or frozen since the press sends nothing,
    and neither does a resend still waiting when a newer one corrected its address: the newest always goes.
    """
    from billing.exceptions import CertificateNotResendableError
    from billing.models import GiftCertificate, GiftCertificateResend
    from core.events.senders import emit_with_email_shell

    made = GiftCertificateResend.objects.get(pk=resend_id)
    if made.outcome == GiftCertificateResend.Outcome.SENT:
        return
    # Under the lock every resend is made under, so an address corrected in time is always seen.
    with transaction.atomic():
        certificate = GiftCertificate.objects.select_for_update().get(pk=made.certificate_id)
        newer = certificate.resends.filter(pk__gt=made.pk)
        try:
            if newer.exclude(sent_to=made.sent_to).exists():
                made.outcome = GiftCertificateResend.Outcome.CORRECTED
            else:
                context = email_context(certificate, cents=left_to_send(certificate))
        except CertificateNotResendableError:
            made.outcome = GiftCertificateResend.Outcome.NOTHING_LEFT
        if made.went_wrong:
            made.save(update_fields=["outcome"])
            logger.info("Gift certificate %s: resend %s was not sent: %s", certificate.pk, made.pk, made.outcome)
            return
    gift = f"{context['amount']} Past Lives gift certificate"
    sender = certificate.sender_name
    result = emit_with_email_shell(
        RECIPIENT_EVENT,
        target=certificate,
        context={"member": None},
        subject=_subject(f"{sender} sent you a {gift}" if sender else f"Your {gift}"),
        text_template="billing/email/gift_certificate.txt",
        html_template="billing/email/gift_certificate.html",
        template_context=context,
        email_to=made.sent_to,
        period=f"gift_certificate:{certificate.pk}:resend:{made.pk}",
        recipient_user_ids=set(),
    )
    # Released is the email service's refusal; a duplicate is one that went out before this run was cut off.
    outcomes = GiftCertificateResend.Outcome
    made.outcome = outcomes.REFUSED if result.released else outcomes.SENT
    made.save(update_fields=["outcome"])


# ---------------------------------------------------------------------------
# Redeem a Code (#1490 part 3)
# ---------------------------------------------------------------------------

#: The rate limit scope for codes that match nothing, counted per member.
_MISS_SCOPE = "gift_code_miss"
#: Codes that match nothing a member may type in an hour and in a day before being refused.
MISS_HOURLY_LIMIT = 10
MISS_DAILY_LIMIT = 30
#: What class checkout says for any code that does not pay: no match, or nothing left on it (#1490 part 4c).
CHECKOUT_MISS_MESSAGE = "That code did not work. Check it against the gift email and try again."


def normalize_code(typed: str) -> str:
    """The code as stored, from however it was typed: capitals, spaces and dashes do not matter.

    "pl 7kq4 m2xd", "7KQ4M2XD" and "PL-7KQ4-M2XD" all read "PL-7KQ4-M2XD". Anything that is
    not eight letters and digits after an optional "PL" comes back as typed, upper cased, and
    matches no certificate.
    """
    body = "".join(ch for ch in typed.upper() if ch.isalnum())
    if len(body) == 10 and body.startswith("PL"):
        body = body[2:]
    if len(body) != 8:
        return body
    return f"PL-{body[:4]}-{body[4:]}"


def find_code(member: Member, typed: str) -> GiftCertificate:
    """The issued certificate a member's typed code names, counting a miss against their cap.

    Every miss raises the same error, whatever was typed, so it reveals nothing about codes
    near it; only misses count, so a member redeeming real codes is never slowed.

    Raises:
        GiftCodeTriesExceededError: If the member typed too many codes that matched nothing.
        GiftCodeNotFoundError: If no issued certificate holds the code.
    """
    return lookup_code(str(member.pk), typed)


def lookup_code(rate_key: str, typed: str) -> GiftCertificate:
    """The issued certificate a typed code names, counting a miss against ``rate_key``'s cap.

    ``rate_key`` is whoever is typing: a member's pk, or ``"ip:"`` and the address
    :func:`core.abuse_limits.client_rate_key` picks for a guest at class checkout (#1490 part 4c).

    Raises:
        GiftCodeTriesExceededError: If this typist typed too many codes that matched nothing.
        GiftCodeNotFoundError: If no issued certificate holds the code.
    """
    from billing.exceptions import GiftCodeNotFoundError, GiftCodeTriesExceededError
    from billing.models import GiftCertificate
    from core.abuse_limits import keyed_within_limits, record_keyed_attempt

    limits = {"hourly_limit": MISS_HOURLY_LIMIT, "daily_limit": MISS_DAILY_LIMIT}
    if not keyed_within_limits(_MISS_SCOPE, rate_key, **limits):
        raise GiftCodeTriesExceededError
    certificate = GiftCertificate.objects.filter(code=normalize_code(typed), issued_at__isnull=False).first()
    if certificate is None:
        record_keyed_attempt(_MISS_SCOPE, rate_key, **limits)
        logger.info("Gift code miss for %s", rate_key)
        raise GiftCodeNotFoundError
    return certificate


@dataclass(frozen=True)
class RedeemPreview:
    """What a typed code holds, shown before the member adds it: the code, who it is from and the amount."""

    code: str
    from_name: str
    cents: int

    @property
    def amount(self) -> str:
        """The amount as the modal's button reads it: "$50.00"."""
        from billing.models import dollars_label

        return dollars_label(self.cents)


def preview_code(member: Member, typed: str) -> RedeemPreview:
    """What a typed code would add, without moving anything: the modal's first press.

    Raises:
        GiftCodeTriesExceededError: If the member typed too many codes that matched nothing.
        GiftCodeNotFoundError: If no issued certificate holds the code.
        GiftCodeUsedError: If the code was already redeemed.
    """
    from billing.exceptions import GiftCodeUsedError
    from billing.models import Credit

    certificate = find_code(member, typed)
    cents = Credit.objects.code_balance(certificate)
    if cents <= 0:
        raise GiftCodeUsedError
    return RedeemPreview(code=certificate.code, from_name=certificate.from_name, cents=cents)


def redeem(member: Member, typed: str) -> Credit:
    """Move a typed code's whole balance into ``member``'s dollar credit, exactly once.

    The certificate row is locked before its balance is read, so two redeems of one code at
    once, by one member or two, cannot both move it: the second finds nothing and is refused.

    Raises:
        GiftCodeTriesExceededError: If the member typed too many codes that matched nothing.
        GiftCodeNotFoundError: If no issued certificate holds the code.
        GiftCodeUsedError: If the code was already redeemed.
    """
    from billing.models import GiftCertificate

    certificate = find_code(member, typed)
    with transaction.atomic():
        from core.models import SiteActivity

        locked = GiftCertificate.objects.select_for_update().get(pk=certificate.pk)
        line = locked.redeem_to(member)
        SiteActivity.log(SiteActivity.Kind.GIFT_CERTIFICATE_REDEEMED, actor=member.user, target=line)
    logger.info("Gift certificate %s redeemed by member %s for %s cents", locked.pk, member.pk, line.amount)
    return line


# ---------------------------------------------------------------------------
# A certificate's payment goes back: a dispute or a refund
# ---------------------------------------------------------------------------

#: The Billing Administrators' alert when a certificate's payment is disputed or refunded (core/events/registry.py).
REVERSED_EVENT = BILLING_GIFT_CERTIFICATE_REVERSED
#: Why a certificate's payment went back.
Reversal = Literal["dispute", "refund"]


def reverse_payment(
    payment_intent: str, *, reason: Reversal, cents: int | None, period: str
) -> CertificateFreeze | None:
    """Freeze what a certificate whose payment went back still holds, and tell the Billing Administrators.

    A stolen card buys a certificate, or a buyer spends it and then disputes the charge: either
    way Past Lives no longer has the money, so the code and its redeemers' credit drawn from it
    stop being spendable (:meth:`~billing.models.GiftCertificate.freeze`). ``cents`` None freezes
    all of it (a dispute, a full refund); a partial refund passes what Stripe has refunded so far.
    Locks the certificate's row, then its redeemers', as every spend does, so a checkout racing
    the freeze either spends first (and counts as spent) or finds nothing.

    The alert's ``period`` is the Stripe event's own (a dispute, a refunded total), so a
    re-delivered event writes nothing more and emails nobody twice.

    Returns:
        What the freeze took, or None when the payment is no issued certificate's.
    """
    from billing.credit_spend import _lock_certificates, _lock_members
    from billing.models import Credit, GiftCertificate

    certificate = GiftCertificate.objects.filter(stripe_payment_id=payment_intent, issued_at__isnull=False).first()
    if certificate is None:
        return None
    with transaction.atomic():
        _lock_certificates(certificate.pk)
        redeemers = Credit.objects.dollars().filter(certificate=certificate, member__isnull=False)
        _lock_members(*redeemers.values_list("member_id", flat=True))
        locked = GiftCertificate.objects.get(pk=certificate.pk)
        result = locked.freeze(cents)
    logger.warning(
        "Gift certificate %s: payment %s %s; froze %s cents, %s spent before.",
        locked.pk,
        payment_intent,
        "disputed" if reason == "dispute" else "refunded",
        result.frozen_cents,
        result.spent_cents,
    )
    _send_reversed_alert(locked, reason=reason, cents=cents, result=result, period=period)
    return result


def reversed_alert_text(
    certificate: GiftCertificate, *, reason: Reversal, cents: int | None, result: CertificateFreeze
) -> tuple[str, str]:
    """The Billing Administrators' alert for a certificate whose payment went back, as ``(subject, body)``."""
    from billing.models import dollars_label

    if reason == "dispute":
        what = "disputed"
    elif cents is None:
        what = "refunded in full"
    else:
        what = f"partly refunded ({dollars_label(cents)} of {dollars_label(certificate.amount_cents)})"
    left = (
        "Nothing left on it, or on credit redeemed from it, can be spent."
        if cents is None
        else "The rest of it can still be spent."
    )
    body = (
        f"A gift certificate's payment was {what} in Stripe, so the app froze what it still held.\n\n"
        f"Certificate: {certificate.amount_display} for {certificate.recipient_name}, code {certificate.code}, "
        f"bought by {certificate.buyer_name} ({certificate.buyer_email}).\n"
        f"Spent before this, or held by a checkout: {dollars_label(result.spent_cents)}.\n"
        f"Frozen now: {dollars_label(result.frozen_cents)}. Frozen in all: {dollars_label(result.frozen_total_cents)}.\n"
        f"{left}\n\n"
        f"Credit already spent cannot be taken back. Answer a dispute from the Stripe dashboard.\n\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{certificate.stripe_payment_id}"
    )
    subject = f"Gift certificate {certificate.code} payment {what.split(' (')[0]}"
    return subject, body


def _send_reversed_alert(
    certificate: GiftCertificate, *, reason: Reversal, cents: int | None, result: CertificateFreeze, period: str
) -> None:
    """Email the Billing Administrators :func:`reversed_alert_text`, forced: money going back is never silent."""
    from billing.webhook_handlers import _flat_html
    from core.events.senders import emit_flat_email

    subject, body = reversed_alert_text(certificate, reason=reason, cents=cents, result=result)
    emit_flat_email(
        REVERSED_EVENT,
        subject=subject,
        text_body=body,
        html_body=_flat_html(body),
        period=f"gift_certificate:{certificate.pk}:{period}",
    )
