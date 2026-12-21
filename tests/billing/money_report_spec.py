"""The monthly money report email (#1830): the month end snapshot, emailed to admins and Billing Administrators."""

from __future__ import annotations

import logging
from datetime import date, datetime
from datetime import timezone as dt_timezone
from io import StringIO
from typing import Any
from unittest.mock import PropertyMock, patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command

from billing.models import ReconciliationSnapshot
from billing.money_report import (
    TRIGGER_KIND,
    MoneyReportNotDeliveredError,
    MoneyReport,
    report_recipients,
    send_money_report,
)
from billing.reconciliation import GiftCreditSummary, reconciliation_csv_text
from core.models import TransactionalEmailLog
from membership.models import AdminCapability, Member
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

AUGUST_START, AUGUST_END = date(2026, 8, 1), date(2026, 8, 31)
FAKE_PDF = b"%PDF-1.7 fake"


def _person(username: str, *, admin: bool = False, billing: bool = False, email: str | None = None) -> User:
    user = User.objects.create_user(username=username, email=email if email is not None else f"{username}@example.com")
    member = user.member  # type: ignore[attr-defined]
    if admin:
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
    if billing:
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return user


def _paid_in_august(*, cents: int) -> None:
    from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, RegistrationFactory

    offering = ClassOfferingFactory(category=CategoryFactory(guild=GuildFactory()), instructor=MemberFactory())
    when = datetime(2026, 8, 15, 18, tzinfo=dt_timezone.utc)
    ClassSessionFactory(class_offering=offering, starts_at=when)
    RegistrationFactory(class_offering=offering, amount_paid_cents=cents, confirmed_at=when)


def _august(*, is_auto: bool = True) -> ReconciliationSnapshot:
    return ReconciliationSnapshot.take(period_start=AUGUST_START, period_end=AUGUST_END, is_auto=is_auto)


def _gift(**fields: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "start_day": AUGUST_START,
        "end_day": AUGUST_END,
        "period_label": "August 2026",
        "previous_label": "July",
        "start_cents": 0,
        "sold_cents": 23000,
        "sold_count": 3,
        "fee_cents": None,
        "returned_cents": 0,
        "returned_count": 0,
        "spent_cents": 13500,
        "spent_count": 2,
        "end_members_cents": 9500,
        "end_codes_cents": 0,
        "previous_sold_cents": 0,
        "previous_spent_cents": 0,
        **fields,
    }
    return GiftCreditSummary(**values).to_dict()


@pytest.fixture
def fake_pdf():
    with patch.object(MoneyReport, "pdf_bytes", return_value=FAKE_PDF) as rendered:
        yield rendered


@pytest.fixture
def leadership() -> list[User]:
    """An admin, a Billing Administrator and someone who is both, plus a member who is neither."""
    _person("plainmember")
    return [
        _person("treasurer", admin=True),
        _person("biller", billing=True),
        _person("both", admin=True, billing=True),
    ]


def describe_the_automatic_snapshot():
    def it_emails_every_admin_and_billing_administrator_once(leadership, fake_pdf, django_capture_on_commit_callbacks):
        _paid_in_august(cents=10000)
        with django_capture_on_commit_callbacks(execute=True):
            _august()
        assert sorted(message.to[0] for message in mail.outbox) == sorted(user.email for user in leadership)

    def it_is_sent_by_the_month_end_job(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        snapshot = ReconciliationSnapshot.objects.get()
        assert snapshot.is_auto
        assert snapshot.report_emailed_at is not None
        assert len(mail.outbox) == 3

    def it_sends_nothing_more_when_the_job_runs_again(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        assert len(mail.outbox) == 3

    def it_sends_nothing_more_when_the_task_runs_again(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            snapshot = _august()
        send_money_report.call(snapshot.pk)
        assert len(mail.outbox) == 3

    def it_logs_each_copy_in_the_email_log(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            _august()
        logs = TransactionalEmailLog.objects.filter(trigger_kind=TRIGGER_KIND)
        assert sorted(logs.values_list("to_email", flat=True)) == sorted(user.email for user in leadership)
        assert {log.status for log in logs} == {TransactionalEmailLog.Status.SENT}


def describe_a_snapshot_taken_by_hand():
    def it_sends_nothing(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            snapshot = _august(is_auto=False)
        assert mail.outbox == []
        snapshot.refresh_from_db()
        assert snapshot.report_emailed_at is None

    def it_sends_nothing_from_the_command_given_a_month(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", "--month", "2026-08", stdout=StringIO())
        assert mail.outbox == []

    def it_sends_nothing_on_a_retake(leadership, fake_pdf, django_capture_on_commit_callbacks):
        snapshot = _august(is_auto=False)
        with django_capture_on_commit_callbacks(execute=True):
            snapshot.retake()
        assert mail.outbox == []


def describe_the_email():
    @pytest.fixture
    def sent(leadership, fake_pdf, django_capture_on_commit_callbacks):
        _paid_in_august(cents=10000)
        with django_capture_on_commit_callbacks(execute=True):
            snapshot = _august()
        return snapshot, mail.outbox[0]

    def it_names_the_month_in_the_subject(sent):
        _snapshot, message = sent
        assert message.subject == "Past Lives money report: August 2026"

    def it_shows_the_headline_numbers(sent):
        snapshot, message = sent
        report = MoneyReport.for_snapshot(snapshot)
        html = message.alternatives[0][0]
        assert "data-money-report-collected>$100.00<" in html
        assert "data-money-report-refunded>$0.00<" in html
        assert "data-money-report-net>$100.00<" in html
        assert f"data-money-report-owed>${report.owed_to_payees_cents / 100:,.2f}<" in html
        assert "August 2026 is closed" in message.body
        assert "data-money-report-fee-taken" not in html

    def it_links_the_button_to_the_snapshot_page(sent):
        snapshot, message = sent
        html = message.alternatives[0][0]
        assert f"/billing/admin/reconciliation/snapshots/{snapshot.pk}/" in html
        assert "Open the August report" in html

    def it_attaches_the_pdf_and_the_snapshots_csv(sent):
        snapshot, message = sent
        assert [(name, mimetype) for name, _content, mimetype in message.attachments] == [
            ("money-report-2026-08.pdf", "application/pdf"),
            ("money-report-2026-08.csv", "text/csv"),
        ]
        assert message.attachments[0][1] == FAKE_PDF
        assert message.attachments[1][1] == reconciliation_csv_text(MoneyReport.for_snapshot(snapshot).result)
        assert "The report is attached as a PDF, with the full CSV." in message.alternatives[0][0]

    def it_uses_no_dashes_in_its_copy(sent):
        _snapshot, message = sent
        for dash in ("\u2014", "\u2013", " - "):
            assert dash not in message.body

    def it_leaves_out_gift_credit_before_any_certificate(sent):
        _snapshot, message = sent
        assert "data-money-report-gift" not in message.alternatives[0][0]


def describe_the_figures():
    def it_counts_guild_and_unsent_producer_shares_as_owed_to_payees():
        _paid_in_august(cents=10000)
        report = MoneyReport.for_snapshot(_august(is_auto=False))
        result = report.result
        # The split's whole less Past Lives' cut and what already reached a producer.
        assert report.owed_to_payees_cents == (
            result.grand_total_cents
            - result.pl_total_cents
            - result.stripe_total_cents
            - result.paid_by_hand_total_cents
        )
        assert report.owed_to_payees_cents > 0

    def it_shows_card_fees_taken_out_of_piece_sales_only_when_there_are_some(leadership, fake_pdf):
        snapshot = _august(is_auto=False)
        with patch.object(MoneyReport, "fee_taken_cents", new_callable=PropertyMock, return_value=150):
            send_money_report.call(snapshot.pk)
        assert "data-money-report-fee-taken>$1.50<" in mail.outbox[0].alternatives[0][0]
        assert "Card fees taken out of piece sales: $1.50" in mail.outbox[0].body

    def it_shows_gift_credit_sold_and_spent(leadership, fake_pdf):
        snapshot = _august(is_auto=False)
        snapshot.results["gift_credit"] = _gift()
        snapshot.save(update_fields=["results"])
        send_money_report.call(snapshot.pk)
        html = mail.outbox[0].alternatives[0][0]
        assert "data-money-report-gift-sold>$230.00<" in html
        assert "3 certificates" in html
        assert "data-money-report-gift-spent>$135.00<" in html
        assert "On classes and reservations, not counted again in Collected" in html
        assert "Spent: $135.00 (on classes and reservations, not counted again in Collected)" in mail.outbox[0].body

    def it_says_one_certificate(leadership, fake_pdf):
        snapshot = _august(is_auto=False)
        snapshot.results["gift_credit"] = _gift(sold_count=1)
        snapshot.save(update_fields=["results"])
        send_money_report.call(snapshot.pk)
        assert "1 certificate<" in mail.outbox[0].alternatives[0][0]


def describe_a_pdf_that_does_not_render():
    @pytest.fixture
    def sent(leadership, caplog):
        snapshot = _august(is_auto=False)
        with (
            patch.object(MoneyReport, "pdf_bytes", side_effect=OSError("cannot load library 'libpango-1.0-0'")),
            caplog.at_level(logging.ERROR, logger="billing.money_report"),
        ):
            send_money_report.call(snapshot.pk)
        return mail.outbox, caplog.text  # caplog empties between a fixture and its spec

    def it_still_sends_every_copy_with_the_csv(sent):
        outbox, _log = sent
        assert len(outbox) == 3
        assert [name for name, _content, _mimetype in outbox[0].attachments] == ["money-report-2026-08.csv"]

    def it_says_the_pdf_is_on_the_snapshot_page(sent):
        outbox, _log = sent
        html = outbox[0].alternatives[0][0]
        assert "data-money-report-no-pdf" in html
        assert "Export PDF on the" in html
        assert "The PDF could not be made this time" in outbox[0].body

    def it_logs_the_error(sent):
        _outbox, log = sent
        assert "did not render" in log
        assert "libpango" in log


def describe_a_copy_that_fails_to_send():
    def it_sends_the_rest_and_then_fails_the_task(leadership, fake_pdf):
        snapshot = _august(is_auto=False)
        from core import email

        real_deliver = email._deliver

        def deliver(**kwargs: Any) -> None:
            if kwargs["recipients"] == ["biller@example.com"]:
                raise ConnectionError("smtp down")
            real_deliver(**kwargs)

        with (
            patch("core.email._deliver", side_effect=deliver),
            pytest.raises(MoneyReportNotDeliveredError, match="1 of 3"),
        ):
            send_money_report.call(snapshot.pk)
        assert len(mail.outbox) == 2
        failed = TransactionalEmailLog.objects.get(status=TransactionalEmailLog.Status.FAILED)
        assert failed.to_email == "biller@example.com"


def describe_report_recipients():
    def it_counts_someone_both_admin_and_billing_administrator_once():
        _person("both", admin=True, billing=True)
        assert report_recipients() == ["both@example.com"]

    def it_skips_accounts_with_no_address_or_switched_off():
        _person("noaddress", admin=True, email="")
        gone = _person("gone", billing=True)
        gone.is_active = False
        gone.save(update_fields=["is_active"])
        MemberFactory(fog_role=Member.FogRole.ADMIN)  # no account at all
        assert report_recipients() == []

    def it_leaves_out_members_and_other_capabilities():
        _person("plain")
        _person("cms", billing=False).member.admin_capabilities.create(  # type: ignore[attr-defined]
            capability=AdminCapability.Capability.CLASS_APPROVER
        )
        assert report_recipients() == []


def describe_claim_report_send():
    def it_is_won_once():
        snapshot = _august(is_auto=False)
        assert snapshot.claim_report_send() is True
        assert snapshot.claim_report_send() is False


def describe_the_pdf():
    def it_renders_the_print_page_as_a_pdf():
        weasyprint = pytest.importorskip("weasyprint")
        _paid_in_august(cents=10000)
        report = MoneyReport.for_snapshot(_august(is_auto=False))
        try:
            pdf = report.pdf_bytes()
        except OSError as exc:  # pragma: no cover - only where Pango is missing
            pytest.skip(f"WeasyPrint {weasyprint.__version__} has no Pango here: {exc}")
        assert pdf.startswith(b"%PDF")
