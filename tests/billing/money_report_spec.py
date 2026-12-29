"""The monthly money report email (#1830): the month end snapshot, emailed to the holders of Financials once per month."""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from billing.models import MoneyReportSend, ReconciliationSnapshot
from billing.money_report import (
    MoneyReportNoRecipientsError,
    MoneyReportNotDeliveredError,
    MoneyReport,
    report_recipients,
    send_money_report,
)
from billing.reconciliation import GiftCreditSummary, reconciliation_csv_text
from billing.spec.financials import give_financials
from core.models import TransactionalEmailLog
from membership.models import AdminCapability, Member
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

AUGUST_START, AUGUST_END = date(2026, 8, 1), date(2026, 8, 31)
FAKE_PDF = b"%PDF-1.7 fake"


def _person(
    username: str,
    *,
    admin: bool = False,
    billing: bool = False,
    financials: bool = False,
    email: str | None = None,
) -> User:
    user = User.objects.create_user(username=username, email=email if email is not None else f"{username}@example.com")
    member = user.member  # type: ignore[attr-defined]
    if admin:
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
    if billing:
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    if financials:
        give_financials(user)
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
    """The two holders of Financials (#1892), one also a Billing Administrator; a plain admin, a Billing
    Administrator and a member get nothing."""
    _person("plainmember")
    _person("plainadmin", admin=True)
    _person("biller", billing=True)
    return [
        _person("treasurer", admin=True, financials=True),
        _person("both", admin=True, billing=True, financials=True),
    ]


def describe_the_automatic_snapshot():
    def it_emails_every_holder_once(leadership, fake_pdf, django_capture_on_commit_callbacks):
        _paid_in_august(cents=10000)
        with django_capture_on_commit_callbacks(execute=True):
            _august()
        assert sorted(message.to[0] for message in mail.outbox) == sorted(user.email for user in leadership)

    def it_is_sent_by_the_month_end_job(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        snapshot = ReconciliationSnapshot.objects.get()
        assert snapshot.is_auto
        assert MoneyReportSend.objects.filter(period_start=snapshot.period_start).exists()
        assert len(mail.outbox) == 2

    def it_sends_nothing_more_when_the_job_runs_again(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        assert len(mail.outbox) == 2

    def it_sends_nothing_more_when_the_task_runs_again(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            snapshot = _august()
        send_money_report.call(snapshot.pk)
        assert len(mail.outbox) == 2

    def it_sends_nothing_when_the_snapshot_is_deleted_and_taken_again(
        leadership, fake_pdf, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            first = _august()
        first.delete()
        with django_capture_on_commit_callbacks(execute=True):
            _august()
        assert ReconciliationSnapshot.objects.filter(is_auto=True).count() == 1
        assert len(mail.outbox) == 2

    def it_logs_each_copy_in_the_email_log(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            _august()
        logs = TransactionalEmailLog.objects.filter(trigger_kind="billing.money_report")
        assert sorted(logs.values_list("to_email", flat=True)) == sorted(user.email for user in leadership)
        assert {log.status for log in logs} == {TransactionalEmailLog.Status.SENT}


def describe_a_snapshot_taken_by_hand():
    def it_sends_nothing(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            snapshot = _august(is_auto=False)
        assert mail.outbox == []
        assert not MoneyReportSend.objects.filter(period_start=snapshot.period_start).exists()

    def it_sends_nothing_from_the_command_given_a_month(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", "--month", "2026-08", stdout=StringIO())
        assert mail.outbox == []

    def it_is_emailed_once_by_the_next_tick_when_it_is_the_just_ended_month(
        leadership, fake_pdf, django_capture_on_commit_callbacks
    ):
        just_ended = timezone.localdate().replace(day=1) - timedelta(days=1)
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", "--month", f"{just_ended:%Y-%m}", stdout=StringIO())
        assert mail.outbox == []
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        assert len(mail.outbox) == 2
        assert ReconciliationSnapshot.objects.get().is_auto is False

    def it_is_never_emailed_for_an_older_month(leadership, fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            _august(is_auto=False)
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        # The tick takes and sends the just-ended month on its own; August, snapshotted by hand, stays silent.
        assert "Past Lives money report: August 2026" not in {message.subject for message in mail.outbox}
        assert not MoneyReportSend.objects.filter(period_start=AUGUST_START).exists()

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
        assert "3 certificates, not in Collected until spent" in html
        assert "On classes, reservations, tabs and piece sales, already in Collected" in html
        body = mail.outbox[0].body
        assert "Sold: $230.00 (3 certificates, not in Collected until spent)" in body
        assert "Spent: $135.00 (on classes, reservations, tabs and piece sales, already in Collected)" in body

    def it_says_one_certificate(leadership, fake_pdf):
        snapshot = _august(is_auto=False)
        snapshot.results["gift_credit"] = _gift(sold_count=1)
        snapshot.save(update_fields=["results"])
        send_money_report.call(snapshot.pk)
        assert "1 certificate, not in" in mail.outbox[0].alternatives[0][0]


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
        assert len(outbox) == 2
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
            if kwargs["recipients"] == ["both@example.com"]:
                raise ConnectionError("smtp down")
            real_deliver(**kwargs)

        with (
            patch("core.email._deliver", side_effect=deliver),
            pytest.raises(MoneyReportNotDeliveredError, match="1 of 2"),
        ):
            send_money_report.call(snapshot.pk)
        assert len(mail.outbox) == 1
        failed = TransactionalEmailLog.objects.get(status=TransactionalEmailLog.Status.FAILED)
        assert failed.to_email == "both@example.com"


def describe_report_recipients():
    def it_counts_a_holder_who_is_also_an_admin_and_a_billing_administrator_once():
        _person("both", admin=True, billing=True, financials=True)
        assert report_recipients() == ["both@example.com"]

    def it_includes_a_holder_who_is_not_an_admin():
        _person("bookkeeper", financials=True)
        assert report_recipients() == ["bookkeeper@example.com"]

    def it_leaves_out_an_admin_and_a_billing_administrator_without_financials():
        _person("plainadmin", admin=True)
        _person("biller", billing=True)
        assert report_recipients() == []

    def it_leaves_out_a_holder_whose_membership_is_not_active():
        lapsed = _person("lapsed", admin=True, financials=True).member  # type: ignore[attr-defined]
        lapsed.status = Member.Status.FORMER
        lapsed.save(update_fields=["status"])
        assert report_recipients() == []

    def it_skips_accounts_with_no_address_or_switched_off():
        _person("noaddress", admin=True, financials=True, email="")
        gone = _person("gone", admin=True, financials=True)
        gone.is_active = False
        gone.save(update_fields=["is_active"])
        nobody = MemberFactory(fog_role=Member.FogRole.ADMIN)  # no account at all
        nobody.admin_capabilities.create(capability=AdminCapability.Capability.FINANCIALS)
        assert report_recipients() == []

    def it_leaves_out_members_and_other_capabilities():
        _person("plain")
        _person("cms", billing=False).member.admin_capabilities.create(  # type: ignore[attr-defined]
            capability=AdminCapability.Capability.CLASS_APPROVER
        )
        assert report_recipients() == []


def describe_a_month_with_nobody_to_send_it_to():
    def it_fails_so_the_webmasters_hear_and_leaves_the_month_unclaimed(fake_pdf):
        _person("plainadmin", admin=True)
        snapshot = _august(is_auto=False)
        with pytest.raises(MoneyReportNoRecipientsError, match="Give someone Financials on their Permissions tab"):
            send_money_report.call(snapshot.pk)
        assert not MoneyReportSend.objects.exists()
        assert mail.outbox == []

    def it_sends_once_someone_holds_financials(fake_pdf):
        snapshot = _august(is_auto=False)
        with pytest.raises(MoneyReportNoRecipientsError):
            send_money_report.call(snapshot.pk)
        _person("treasurer", financials=True)
        send_money_report.call(snapshot.pk)
        send_money_report.call(snapshot.pk)
        assert [message.to for message in mail.outbox] == [["treasurer@example.com"]]

    def it_is_enqueued_again_by_the_15_minute_job(fake_pdf, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        assert not MoneyReportSend.objects.exists()
        _person("treasurer", financials=True)
        with django_capture_on_commit_callbacks(execute=True):
            call_command("take_reconciliation_snapshot", stdout=StringIO())
        reports = [message for message in mail.outbox if message.to == ["treasurer@example.com"]]
        assert len(reports) == 1

    def it_leaves_the_month_to_the_run_that_claimed_it(fake_pdf):
        _person("treasurer", financials=True)
        snapshot = _august(is_auto=False)
        with patch.object(MoneyReportSend, "claim", return_value=False):  # another run claimed it a moment before
            send_money_report.call(snapshot.pk)
        assert mail.outbox == []


def describe_money_report_send_claim():
    def it_is_won_once_per_month():
        assert MoneyReportSend.claim(AUGUST_START) is True
        assert MoneyReportSend.claim(AUGUST_START) is False
        assert MoneyReportSend.claim(date(2026, 9, 1)) is True
        assert str(MoneyReportSend.objects.get(period_start=AUGUST_START)) == "Money report August 2026"


def describe_the_pdf():
    def it_hands_the_snapshots_print_page_to_weasyprint():
        """Runs without Pango: WeasyPrint is stubbed, so CI covers the render path wherever it runs."""
        _paid_in_august(cents=10000)
        snapshot = _august(is_auto=False)
        html_class = MagicMock()
        html_class.return_value.write_pdf.return_value = FAKE_PDF
        with patch.dict(sys.modules, {"weasyprint": SimpleNamespace(HTML=html_class)}):
            pdf = MoneyReport.for_snapshot(snapshot).pdf_bytes()
        assert pdf == FAKE_PDF
        html = html_class.call_args.kwargs["string"]
        assert "data-audit-snapshot" in html
        assert "data-audit-summary" in html
