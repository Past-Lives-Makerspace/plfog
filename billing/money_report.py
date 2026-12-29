"""The monthly money report email (#1830): the month end Reconciliation snapshot, sent to the holders of Financials.

When ``take_reconciliation_snapshot`` takes a month's automatic snapshot, :meth:`ReconciliationSnapshot.take`
enqueues :func:`send_money_report` on commit. The task runs in the ``db_worker`` process (the Docker
background worker on Render, so WeasyPrint's Pango and HarfBuzz are there; the 15 minute cron is a native
Python service without them). It claims the month (``MoneyReportSend``) and then emails every holder of
Financials (#1892) once: the headline numbers, a button to the snapshot page, the print page as a PDF and
the snapshot's CSV. A PDF that fails to render is logged and the email still goes, with the CSV and a line
that the PDF is on the snapshot page. A snapshot taken by hand sends nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from django.conf import settings
from django.tasks import task
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

if TYPE_CHECKING:
    from billing.models import ReconciliationSnapshot
    from billing.reconciliation import AuditReport, GiftCreditSummary, ReconciliationResult
    from core.email import Attachment

logger = logging.getLogger(__name__)


class MoneyReportNotDeliveredError(Exception):
    """Some recipients' copies failed to send; each failure is in the Email Log. Raised so the task alerts."""


class MoneyReportNoRecipientsError(Exception):
    """Nobody holds Financials, so the month's report has nobody to go to (#1892). Raised so the task alerts."""


def report_recipients() -> list[str]:
    """The email address of every holder of Financials (#1892), each person once, in one query.

    A holder is :func:`membership.financials.holders`' own: Active, with an account that can sign in. The
    Admin role alone gets none. An account without an address has nowhere to deliver to.
    """
    from membership import financials

    holders = financials.holders().exclude(user__email="").order_by("user_id")
    return list(holders.values_list("user__email", flat=True))


@dataclass(frozen=True)
class MoneyReport:
    """One snapshot's money report: the email's figures, its PDF and its CSV, all read from what it froze."""

    snapshot: ReconciliationSnapshot
    result: ReconciliationResult

    @classmethod
    def for_snapshot(cls, snapshot: ReconciliationSnapshot) -> MoneyReport:
        """The report of ``snapshot``, read as its print page reads it (``snapshot_audit_result``)."""
        from billing.reconciliation import snapshot_audit_result

        return cls(snapshot=snapshot, result=snapshot_audit_result(snapshot))

    @cached_property
    def audit(self) -> AuditReport:
        return self.result.audit_report()

    @property
    def month_label(self) -> str:
        """ "November 2026"."""
        return f"{self.snapshot.period_start:%B %Y}"

    @property
    def month_name(self) -> str:
        """ "November"."""
        return f"{self.snapshot.period_start:%B}"

    @property
    def subject(self) -> str:
        return f"Past Lives money report: {self.month_label}"

    @property
    def file_stem(self) -> str:
        """ "money-report-2026-11", the attachments' name before the extension."""
        return f"money-report-{self.snapshot.period_start:%Y-%m}"

    @property
    def taken_on(self) -> str:
        """The Pacific day the snapshot was taken, "December 1"."""
        day = timezone.localtime(self.snapshot.taken_at).date()
        return f"{day:%B} {day.day}"

    @property
    def collected_cents(self) -> int:
        """Gross charged on the month's payments, as the print page's Money In reads it."""
        return self.audit.gross_cents

    @property
    def refunded_cents(self) -> int:
        return self.audit.refunded_cents

    @property
    def fee_taken_cents(self) -> int:
        """Card fees taken out of piece sales before the split, so Collected less Refunded less these is Net."""
        return self.audit.fee_taken_cents

    @property
    def net_cents(self) -> int:
        """Net collected: the snapshot's frozen total."""
        return self.result.grand_total_cents

    @property
    def owed_to_payees_cents(self) -> int:
        """What the month's split gives guilds and producers that has not reached them: every guild's share and
        voting funds, and the producer shares owed now, not yet due or still being retried by Stripe."""
        result = self.result
        return (
            result.guild_total_cents
            + result.voting_total_cents
            + result.owed_now_total_cents
            + result.not_due_total_cents
            + result.retrying_total_cents
        )

    @property
    def gift(self) -> GiftCreditSummary | None:
        """The month's Gift Credit figures, None until the first certificate was ever issued."""
        return self.result.gift_credit

    @property
    def snapshot_url(self) -> str:
        return f"{settings.MEMBER_BASE_URL}{reverse('billing_reconciliation_snapshot_detail', args=[self.snapshot.pk])}"

    @property
    def reconciliation_url(self) -> str:
        return f"{settings.MEMBER_BASE_URL}{reverse('billing_admin_dashboard')}?tab=reconciliation"

    def csv_text(self) -> str:
        """The snapshot's CSV, in the Reconciliation export's format."""
        from billing.reconciliation import reconciliation_csv_text

        return reconciliation_csv_text(self.result)

    def pdf_bytes(self) -> bytes:
        """The print page of the snapshot (``?snapshot=<pk>``) rendered to a PDF by WeasyPrint.

        Raises:
            ImportError: WeasyPrint is not installed.
            OSError: Pango or HarfBuzz is missing from the OS.
        """
        from weasyprint import HTML

        html = render_to_string(
            "billing/reconciliation_print.html",
            {
                "reconciliation": self.result,
                "audit": self.audit,
                "snapshot": self.snapshot,
                "generated_at": timezone.now(),
                "reconciliation_scoped": False,
            },
        )
        return HTML(string=html, base_url=settings.MEMBER_BASE_URL).write_pdf()

    def email_context(self, *, pdf_attached: bool) -> dict[str, object]:
        return {"report": self, "pdf_attached": pdf_attached}

    def attachments(self) -> tuple[list[Attachment], bool]:
        """The PDF and the CSV, and whether the PDF is among them. A render failure is logged, never raised."""
        files: list[Attachment] = []
        try:
            files.append((f"{self.file_stem}.pdf", self.pdf_bytes(), "application/pdf"))
        except Exception:  # noqa: BLE001 — the email still goes with the CSV and says where the PDF is
            logger.exception(
                "Money report PDF for snapshot %s did not render; sending the CSV alone.", self.snapshot.pk
            )
        pdf_attached = bool(files)
        files.append((f"{self.file_stem}.csv", self.csv_text(), "text/csv"))
        return files, pdf_attached


@task
def send_money_report(snapshot_id: int) -> None:
    """Email ``snapshot_id``'s money report to every holder of Financials, once per month.

    The month is claimed (:meth:`MoneyReportSend.claim`) before the first copy goes, so a second enqueue, a rerun,
    or the month's automatic snapshot deleted and taken again sends nothing. Each copy sends on its own: one
    address failing still sends the rest, and then the task fails so the Webmasters are alerted, the failed
    copies standing in the Email Log.

    With nobody to send to (#1892) the month is left unclaimed and the task fails the same way. The 15 minute
    ``take_reconciliation_snapshot`` job enqueues it again while the just ended month is unclaimed, so it goes
    out by itself once someone holds Financials.

    Raises:
        MoneyReportNoRecipientsError: Nobody holds Financials, or no holder has an email address.
        MoneyReportNotDeliveredError: Some copies did not send.
    """
    from billing.models import MoneyReportSend, ReconciliationSnapshot
    from core.email import send

    snapshot = ReconciliationSnapshot.objects.get(pk=snapshot_id)
    if MoneyReportSend.objects.filter(period_start=snapshot.period_start).exists():
        return
    recipients = report_recipients()
    if not recipients:
        raise MoneyReportNoRecipientsError(
            f"Nobody holds Financials, so the {snapshot.period_start:%B %Y} money report has not gone out. Give someone "
            "Financials on their Permissions tab and it sends within 15 minutes, until the next month ends."
        )
    if not MoneyReportSend.claim(snapshot.period_start):
        return
    report = MoneyReport.for_snapshot(snapshot)
    attachments, pdf_attached = report.attachments()
    context = report.email_context(pdf_attached=pdf_attached)
    text_body = render_to_string("billing/email/monthly_money_report.txt", context)
    html_body = render_to_string("billing/email/monthly_money_report.html", context)
    failed = 0
    for address in recipients:
        log = send(
            to=address,
            subject=report.subject,
            trigger_kind="billing.money_report",
            text_body=text_body,
            html_body=html_body,
            attachments=attachments,
            best_effort=True,
        )
        failed += log.status != log.Status.SENT
    if failed:
        raise MoneyReportNotDeliveredError(
            f"{failed} of {len(recipients)} copies of the {report.month_label} money report did not send; "
            "each is in the Email Log."
        )
