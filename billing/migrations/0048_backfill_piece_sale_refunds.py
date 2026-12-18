"""Record piece sale refunds the fee sync already read, and restock the sales they refunded in full (#1744).

Before #1744 a ``charge.refunded`` on a piece sale's payment was skipped, so the refund ledger never
heard of it. The Stripe fee sync did read each settled refund (``StripeFeeRefund``), so this writes
one ``PaymentRefund`` for each succeeded one whose payment is a sale's and whose refund the ledger
does not have yet. A sale whose card part is then refunded in full is stamped refunded, and its copy
goes back to the piece, which returns to Draft. Generic, never an id; running it again writes nothing. The reverse takes it all back out.
"""

from django.db import migrations
from django.db.models import Sum
from django.utils import timezone

_SENT = ("sent", "taken_back")


def backfill(apps, schema_editor):
    Sale = apps.get_model("sell", "Sale")
    Piece = apps.get_model("sell", "Piece")
    Payout = apps.get_model("billing", "Payout")
    PaymentRefund = apps.get_model("billing", "PaymentRefund")
    StripeFeeRefund = apps.get_model("billing", "StripeFeeRefund")

    sales = {sale.stripe_payment_intent_id: sale for sale in Sale.objects.exclude(stripe_payment_intent_id="")}
    if not sales:
        return
    known = set(PaymentRefund.objects.exclude(stripe_refund_id="").values_list("stripe_refund_id", flat=True))
    settled = StripeFeeRefund.objects.filter(
        status="succeeded", record__stripe_payment_intent_id__in=list(sales)
    ).select_related("record")
    for row in settled:
        if row.stripe_refund_id in known:
            continue
        sale = sales[row.record.stripe_payment_intent_id]
        sent = Payout.objects.filter(sale=sale, status__in=_SENT).exists()
        PaymentRefund.objects.create(
            sale=sale,
            stripe_refund_id=row.stripe_refund_id,
            payment_intent_id=sale.stripe_payment_intent_id,
            amount_cents=-row.amount_cents,
            status="succeeded",
            source="stripe_dashboard",
            settled_at=row.created_at,
            # A share already sent stays with its artist: nobody was asked, so Past Lives covers it.
            share_decision="not_asked" if sent else "",
        )
        known.add(row.stripe_refund_id)

    refunded = (
        Sale.objects.filter(refunded_at__isnull=True, refunds__status="succeeded")
        .annotate(refunded_sum=Sum("refunds__amount_cents"))
        .select_related("piece")
    )
    for sale in refunded:
        card_cents = int(sale.price * 100) - sale.credit_cents
        if card_cents <= 0 or sale.refunded_sum < card_cents:
            continue
        sale.refunded_at = timezone.now()
        sale.save(update_fields=["refunded_at"])
        piece = Piece.objects.get(pk=sale.piece_id)
        piece.quantity += 1
        piece.is_draft = True
        piece.is_hidden = True
        piece.save(update_fields=["quantity", "is_draft", "is_hidden", "updated_at"])


def unbackfill(apps, schema_editor):
    """Undo the backfill: drop the ledger's piece sale refunds and take each restocked copy back off the shelf.

    0047's reverse removes ``PaymentRefund.sale``, so no sale refund can stay on the ledger. A sale stamped
    refunded goes back to Sold: its copy comes off again and its piece leaves Draft.
    """
    Sale = apps.get_model("sell", "Sale")
    Piece = apps.get_model("sell", "Piece")
    PaymentRefund = apps.get_model("billing", "PaymentRefund")

    PaymentRefund.objects.filter(sale__isnull=False).delete()
    for sale in Sale.objects.filter(refunded_at__isnull=False):
        piece = Piece.objects.get(pk=sale.piece_id)
        piece.quantity = max(piece.quantity - 1, 0)
        piece.is_draft = False
        piece.is_hidden = False
        piece.save(update_fields=["quantity", "is_draft", "is_hidden", "updated_at"])
        sale.refunded_at = None
        sale.save(update_fields=["refunded_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0047_paymentrefund_sale"),
    ]

    operations = [
        migrations.RunPython(backfill, unbackfill),
    ]
