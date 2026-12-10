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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.tasks import task
from django.urls import reverse

from core.tasks import enqueue_on_commit

if TYPE_CHECKING:
    from billing.models import Credit, GiftCertificate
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


def email_context(certificate: GiftCertificate) -> dict[str, object]:
    """What both emails say: the certificate, and where the code is used."""
    return {
        "certificate": certificate,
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
        subject=f"{certificate.from_name} sent you a {certificate.amount_display} Past Lives gift certificate",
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
        subject=f"Your receipt: {certificate.amount_display} gift certificate for {certificate.recipient_name}",
        text_template="billing/email/gift_certificate_receipt.txt",
        html_template="billing/email/gift_certificate_receipt.html",
        template_context=context,
        email_to=certificate.buyer_email,
        period=f"gift_certificate:{certificate.pk}:receipt",
        recipient_user_ids=set(),
        log_activity=False,
    )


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
