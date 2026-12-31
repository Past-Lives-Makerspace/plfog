"""#1932: staff send a gift certificate's email again, to an address they can correct first.

Also what the certificate's own page says while a checkout not yet paid holds the code: nothing is spent yet.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing import gift_certificates
from billing.exceptions import CertificateNotResendableError
from billing.models import Credit, GiftCertificate, GiftCertificateResend
from billing.reconciliation import code_holdings, unpaid_holds
from classes.factories import RegistrationFactory
from classes.models import Registration
from core.models import SiteActivity, TransactionalEmailLog
from membership.models import AdminCapability, Member
from tests.billing.gift_up_certificates_spec import DATES, NOW, _holder, _imported, _member, _sold
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

_NEW = "tamsin.right@example.com"


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


def _form(certificate: GiftCertificate) -> str:
    return reverse("billing_certificate_resend_form", args=[certificate.pk])


def _send(certificate: GiftCertificate) -> str:
    return reverse("billing_certificate_resend", args=[certificate.pk])


def _press(client: Client, certificate: GiftCertificate) -> str:
    """Open the modal and return its press id."""
    found = re.search(r'name="press" value="([^"]+)"', client.get(_form(certificate)).content.decode())
    assert found is not None
    return found[1]


def _hold(certificate: GiftCertificate, cents: int, member: Member | None = None) -> Registration:
    """A class signup at checkout that holds ``cents`` of the code, or of a member's credit from it."""
    registration: Registration = RegistrationFactory(status=Registration.Status.PENDING, confirmed_at=None)
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS,
        amount=-cents,
        certificate=certificate,
        member=member,
        kind=Credit.Kind.SPENT,
        registration=registration,
    )
    return registration


def _pay(registration: Registration) -> None:
    Registration.objects.filter(pk=registration.pk).update(status=Registration.Status.CONFIRMED, confirmed_at=NOW)


def _page(client: Client, certificate: GiftCertificate, name: str = "billing_transaction") -> str:
    return client.get(reverse(name, args=["certificate", certificate.pk])).content.decode()


def _tab(client: Client) -> str:
    return client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{DATES}").content.decode()


@pytest.fixture
def outbox(django_capture_on_commit_callbacks: Any):
    """Run a request with its commit's tasks, and return the emails it sent."""

    def run(client: Client, url: str, data: dict[str, str]) -> tuple[Any, list[Any]]:
        before = len(mail.outbox)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(url, data)
            assert len(mail.outbox) == before  # nothing goes out before the address is saved for good
        return response, mail.outbox[before:]

    return run


def describe_who_may_resend():
    @pytest.mark.parametrize("role", ["admin", "billing_administrator", "financials"])
    def it_is_in_both_menus_for_whoever_sees_every_certificate(client: Client, role: str):
        certificate = _sold()
        if role == "admin":
            client.force_login(User.objects.create_superuser(username="desk", password="p", email="desk@example.com"))
        elif role == "financials":
            _holder(client)
        else:
            member = _member("biller")
            member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
            client.force_login(member.user)

        for page in (_tab(client), _page(client, certificate)):
            assert f'hx-get="{_form(certificate)}"' in page
            assert 'id="resend-modal-body"' in page
        assert client.get(_form(certificate)).status_code == 200

    @pytest.mark.parametrize("who", ["guild_lead", "member", "refunds"])
    def it_refuses_anyone_else_by_address(client: Client, outbox: Any, who: str):
        certificate = _sold()
        member = _member("outsider")
        if who == "guild_lead":
            GuildFactory(guild_lead=member)
        elif who == "refunds":
            member.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        client.force_login(member.user)

        assert client.get(_form(certificate)).status_code == 403
        response, sent = outbox(client, _send(certificate), {"recipient_email": _NEW, "press": str(uuid4())})

        assert (response.status_code, sent) == (403, [])
        certificate.refresh_from_db()
        assert certificate.recipient_email == "tamsin@example.com"

    def it_asks_someone_signed_out_to_sign_in(client: Client):
        certificate = _sold()
        assert client.get(_form(certificate)).status_code == client.post(_send(certificate)).status_code == 302

    def it_only_sends_on_a_post(client: Client):
        _holder(client)
        assert client.get(_send(_sold())).status_code == 405

    def it_finds_no_certificate_that_was_never_issued(client: Client):
        _holder(client)
        pending = GiftCertificate.objects.create(amount_cents=5000, recipient_name="A", from_name="B", buyer_name="B")
        assert client.get(_form(pending)).status_code == 404
        assert client.post(_send(pending), {"recipient_email": _NEW, "press": str(uuid4())}).status_code == 404


def describe_a_certificate_with_nothing_to_send():
    @pytest.mark.parametrize(
        ("state", "why"), [("redeemed", "has already been redeemed"), ("frozen", "was refunded or disputed")]
    )
    def it_offers_no_resend_and_refuses_one_with_a_message(client: Client, outbox: Any, state: str, why: str):
        _holder(client)
        certificate = _sold()
        press = _press(client, certificate)
        if state == "redeemed":
            gift_certificates.redeem(_member(), certificate.code)
        else:
            certificate.freeze(None)

        assert "data-payments-resend" not in _tab(client) + _page(client, certificate)
        opened = client.get(_form(certificate)).content.decode()
        response, sent = outbox(client, _send(certificate), {"recipient_email": _NEW, "press": press})

        for body in (opened, response.content.decode()):
            assert "data-resend-refused" in body and why in body and "<form" not in body
        assert sent == [] and not GiftCertificateResend.objects.exists()
        certificate.refresh_from_db()
        assert certificate.recipient_email == "tamsin@example.com"

    def it_still_offers_one_partly_refunded_with_what_is_left(client: Client):
        _holder(client)
        certificate = _sold()
        certificate.freeze(2000)
        assert "data-payments-resend" in _tab(client)
        assert gift_certificates.left_to_send(certificate) == 3000


def describe_the_modal():
    def it_fills_in_the_address_on_file_and_never_shows_the_code(client: Client):
        _holder(client)
        certificate = _sold()
        body = client.get(_form(certificate)).content.decode()
        assert 'value="tamsin@example.com"' in body
        assert "Gift certificate for Tamsin Holloway" in body
        refused = client.post(_send(certificate), {"recipient_email": "nowhere"}).content.decode()
        for shown in (body, refused, _tab(client), _page(client, certificate)):
            assert certificate.code not in shown

    def it_is_empty_when_the_import_had_no_address(client: Client):
        _holder(client)
        field = re.search(r'<input type="email"[^>]*>', client.get(_form(_imported())).content.decode())
        assert field is not None and "value=" not in field[0]

    @pytest.mark.parametrize(
        ("typed", "error"),
        [
            ("", "This field is required."),
            ("tamsin@", "Enter a valid email address."),
            (" ", "This field is required."),
        ],
    )
    def it_refuses_a_blank_or_wrong_address_beside_the_field(client: Client, outbox: Any, typed: str, error: str):
        _holder(client)
        certificate = _sold()
        response, sent = outbox(
            client, _send(certificate), {"recipient_email": typed, "press": _press(client, certificate)}
        )
        body = response.content.decode()
        assert response.status_code == 200 and error in body and "data-resend-form" in body
        assert sent == [] and not GiftCertificateResend.objects.exists()
        certificate.refresh_from_db()
        assert certificate.recipient_email == "tamsin@example.com"


def describe_sending():
    def it_saves_the_address_and_emails_the_recipient_only(client: Client, outbox: Any):
        _holder(client)
        certificate = _sold(message="For the mugs you keep promising me.")

        response, sent = outbox(
            client, _send(certificate), {"recipient_email": _NEW, "press": _press(client, certificate)}
        )

        assert response.status_code == 204
        assert "certificate-resent" in response["HX-Trigger"]
        assert f"The email to {_NEW} is queued." in response["HX-Trigger"]  # it has not gone out yet
        certificate.refresh_from_db()
        assert certificate.recipient_email == _NEW
        [email] = sent
        assert email.to == [_NEW]  # not the old address, and no receipt to the buyer
        assert email.subject == "Jordan sent you a $50 Past Lives gift certificate"
        for body in (email.body, email.alternatives[0][0]):
            assert certificate.code in body and "For the mugs you keep promising me." in body and "$50" in body

    @pytest.mark.parametrize(("spent", "held", "left"), [(1250, 0, "$37.50"), (0, 5000, "$50"), (1000, 1500, "$40")])
    def it_shows_what_the_code_still_holds_an_unpaid_checkout_aside(
        client: Client, outbox: Any, spent: int, held: int, left: str
    ):
        _holder(client)
        certificate = _sold()
        if spent:
            _pay(_hold(certificate, spent))
        if held:
            _hold(certificate, held)

        _response, [email] = outbox(
            client, _send(certificate), {"recipient_email": _NEW, "press": _press(client, certificate)}
        )

        assert email.subject == f"Jordan sent you a {left} Past Lives gift certificate"
        assert f">{left}</p>" in email.alternatives[0][0]
        assert f"sent you a {left} Past Lives" in email.body

    def it_sends_once_for_a_double_press_and_again_when_opened_again(client: Client, outbox: Any):
        _holder(client)
        certificate = _sold()
        data = {"recipient_email": _NEW, "press": _press(client, certificate)}

        _first, sent = outbox(client, _send(certificate), data)
        again, doubled = outbox(client, _send(certificate), data)
        _later, resent = outbox(client, _send(certificate), {**data, "press": _press(client, certificate)})

        assert (len(sent), doubled, len(resent)) == (1, [], 1)
        assert again.status_code == 204
        assert certificate.resends.count() == 2

    def it_sends_to_a_corrected_address_from_the_same_modal(client: Client, outbox: Any):
        _holder(client)
        certificate = _sold()
        press = _press(client, certificate)
        sent = []
        for typed in ("wrong@example.com", _NEW, _NEW, "wrong@example.com"):
            _response, emails = outbox(client, _send(certificate), {"recipient_email": typed, "press": press})
            sent.append([email.to[0] for email in emails])
            certificate.refresh_from_db()
            assert certificate.recipient_email == typed

        assert sent == [["wrong@example.com"], [_NEW], [], ["wrong@example.com"]]

    def it_keeps_one_press_to_its_own_certificate():
        by, press = _member().user, uuid4()
        made = [gift_certificates.resend(c.pk, email=_NEW, by=by, press=press) for c in (_sold(), _imported())]
        assert made[0].certificate_id != made[1].certificate_id

    def it_emails_once_when_its_task_runs_twice():
        made = gift_certificates.resend(_sold().pk, email=_NEW, by=_member().user, press=uuid4())
        for _ in range(2):
            gift_certificates.send_resent_certificate_email.func(made.pk)
        assert [email.to for email in mail.outbox] == [[_NEW]]

    def it_sends_nothing_when_the_code_was_used_before_the_task_ran():
        certificate = _sold()
        made = gift_certificates.resend(certificate.pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.redeem(_member("quick"), certificate.code)
        gift_certificates.send_resent_certificate_email.func(made.pk)
        assert mail.outbox == []
        made.refresh_from_db()
        assert made.outcome == "nothing_left"

    def it_sends_only_the_corrected_address_when_the_first_still_waits(client: Client):
        _holder(client)
        certificate, by, press = _sold(), _member().user, uuid4()
        wrong, right = (
            gift_certificates.resend(certificate.pk, email=email, by=by, press=press)
            for email in ("wrong@example.com", _NEW)
        )
        for made in (right, wrong):  # whichever the worker takes first
            gift_certificates.send_resent_certificate_email.func(made.pk)
            made.refresh_from_db()

        assert [email.to for email in mail.outbox] == [[_NEW]]
        assert (wrong.outcome, right.outcome) == ("corrected", "sent")
        page = _page(client, certificate)
        assert "for wrong@example.com. The email was not sent: the address was corrected first" in page
        assert f"The email was sent again to {_NEW}" in page

    def it_sends_both_of_two_waiting_for_the_same_address():
        certificate, by = _sold(), _member().user
        waiting = [gift_certificates.resend(certificate.pk, email=_NEW, by=by, press=uuid4()) for _ in range(2)]
        for made in waiting:
            gift_certificates.send_resent_certificate_email.func(made.pk)
        assert [email.to for email in mail.outbox] == [[_NEW], [_NEW]]
        assert set(certificate.resends.values_list("outcome", flat=True)) == {"sent"}

    def it_leaves_one_already_sent_as_sent_when_the_address_is_corrected_later():
        certificate, by = _sold(), _member().user
        first = gift_certificates.resend(certificate.pk, email="wrong@example.com", by=by, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(first.pk)
        gift_certificates.resend(certificate.pk, email=_NEW, by=by, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(first.pk)
        first.refresh_from_db()
        assert (first.outcome, len(mail.outbox)) == ("sent", 1)

    def it_reads_as_sent_when_the_first_run_was_cut_off_after_sending():
        made = gift_certificates.resend(_sold().pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(made.pk)
        GiftCertificateResend.objects.update(outcome="waiting")
        gift_certificates.send_resent_certificate_email.func(made.pk)
        made.refresh_from_db()
        assert (made.outcome, len(mail.outbox)) == ("sent", 1)

    def it_sends_even_when_a_name_holds_a_line_break():
        certificate = _sold(message="")
        GiftCertificate.objects.filter(pk=certificate.pk).update(
            from_name="Jor\r\ndan", recipient_name="Tamsin\nHolloway"
        )
        made = gift_certificates.resend(certificate.pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(made.pk)
        gift_certificates.send_gift_certificate_emails.func(certificate.pk)
        assert [email.subject for email in mail.outbox] == [
            "Jor dan sent you a $50 Past Lives gift certificate",
            "Jor dan sent you a $50 Past Lives gift certificate",
            "Your receipt: $50 gift certificate for Tamsin Holloway",
        ]

    def it_writes_names_plainly_in_the_text_and_escaped_in_the_html():
        name, message = "Niamh O'Brien & Co", "It's <yours>"
        certificate = _sold(message=message)
        GiftCertificate.objects.filter(pk=certificate.pk).update(from_name=name, recipient_name=name, buyer_name=name)
        made = gift_certificates.resend(certificate.pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(made.pk)
        gift_certificates.send_gift_certificate_emails.func(certificate.pk)

        resent, gift, receipt = mail.outbox
        for email in (resent, gift, receipt):
            html = email.alternatives[0][0]
            assert name in email.body and "&#x27;" not in email.body and "&amp;" not in email.body
            assert "O&#x27;Brien &amp; Co" in html and "O'Brien" not in html
        for email in (resent, gift):
            assert f'"{message}"' in email.body
            assert "It&#x27;s &lt;yours&gt;" in email.alternatives[0][0]

    @pytest.mark.parametrize(
        ("fields", "subject", "opening"),
        [
            (
                {},
                "Pimsleur Quaintance sent you a $50 Past Lives gift certificate",
                "Pimsleur Quaintance sent you a $50 Past Lives gift certificate.",
            ),
            (
                {"from_name": ""},
                "Your $50 Past Lives gift certificate",
                "Here is your $50 Past Lives gift certificate.",
            ),
            (
                {"from_name": "Odalys Fernwhistle"},
                "Your $50 Past Lives gift certificate",
                "Here is your $50 Past Lives gift certificate.",
            ),
        ],
    )
    def it_reads_well_for_an_import_with_no_message_or_sender(fields: dict[str, str], subject: str, opening: str):
        made = gift_certificates.resend(_imported(**fields).pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(made.pk)

        [email] = mail.outbox
        html = email.alternatives[0][0]
        assert email.subject == subject and opening in email.body
        assert '""' not in email.body and "\n\n\n" not in email.body.split("How to use it")[0]
        assert "&ldquo;" not in html
        assert "For Odalys, from" in html if not fields else "For Odalys</p>" in html

    def it_leaves_the_first_send_and_the_receipt_as_they_were():
        certificate = _sold(message="Enjoy.")
        gift_certificates.send_gift_certificate_emails.func(certificate.pk)
        gift, receipt = mail.outbox
        assert (gift.to, gift.subject) == (
            ["tamsin@example.com"],
            "Jordan sent you a $50 Past Lives gift certificate",
        )
        assert "Jordan sent you a $50 Past Lives gift certificate." in gift.body
        assert "For Tamsin, from Jordan</p>" in gift.alternatives[0][0]
        assert (receipt.to, receipt.subject) == (
            ["jordan@example.com"],
            "Your receipt: $50 gift certificate for Tamsin Holloway",
        )


def describe_the_record_of_a_resend():
    def it_is_in_the_email_log_and_on_the_certificates_page(client: Client, outbox: Any):
        _holder(client)
        certificate = _sold()
        assert "The email was sent again" not in _page(client, certificate)
        outbox(client, _send(certificate), {"recipient_email": _NEW, "press": _press(client, certificate)})

        log = TransactionalEmailLog.objects.get(to_email=_NEW)
        assert (log.trigger_kind, log.status) == ("billing.gift_certificate", "sent")
        for name in ("billing_transaction", "billing_transaction_pane", "billing_transaction_print"):
            assert re.search(rf"The email was sent again to {_NEW} by \w+", _page(client, certificate, name))
        assert str(GiftCertificateResend.objects.get()) == f"Gift certificate {certificate.pk} to {_NEW} (Sent)"

    def it_says_an_email_the_service_refused_was_not_sent_and_lets_it_be_sent_again(client: Client, outbox: Any):
        _holder(client)
        certificate = _sold()
        data = {"recipient_email": _NEW, "press": _press(client, certificate)}
        with patch("core.email._deliver", side_effect=OSError("address rejected")):
            response, sent = outbox(client, _send(certificate), data)

        assert (response.status_code, sent) == (204, [])
        assert TransactionalEmailLog.objects.get(to_email=_NEW).status == "failed"
        page = _page(client, certificate)
        assert f"for {_NEW}. The email was not sent: the email service refused it" in page
        assert "The email was sent again" not in page

        _response, sent = outbox(client, _send(certificate), data)  # the same modal, once it is known to have failed
        assert [email.to for email in sent] == [[_NEW]]
        assert f"The email was sent again to {_NEW}" in _page(client, certificate)

    def it_says_so_while_the_email_waits_and_when_the_code_was_used_first(client: Client):
        _holder(client)
        certificate = _sold()
        made = gift_certificates.resend(certificate.pk, email=_NEW, by=_member().user, press=uuid4())
        assert f"for {_NEW}. The email has not gone out yet" in _page(client, certificate)

        gift_certificates.redeem(_member("quick"), certificate.code)
        gift_certificates.send_resent_certificate_email.func(made.pk)

        page = _page(client, certificate)
        assert "The email was not sent: the code was used or stopped working first" in page
        assert "The email was sent again" not in page

    def it_reads_any_number_of_resends_in_as_many_queries(client: Client):
        _holder(client)
        certificate = _sold()

        def queries() -> int:
            with CaptureQueriesContext(connection) as found:
                _page(client, certificate)
            return len(found)

        gift_certificates.resend(certificate.pk, email=_NEW, by=_member("first").user, press=uuid4())
        queries()  # what a process reads once and keeps
        one = queries()
        for number in range(4):
            by = _member(f"sender{number}").user
            gift_certificates.resend(certificate.pk, email=_NEW, by=by, press=uuid4())
        assert queries() == one

    def it_shows_an_admin_without_financials_too(client: Client):
        certificate = _sold()
        made = gift_certificates.resend(certificate.pk, email=_NEW, by=_member().user, press=uuid4())
        gift_certificates.send_resent_certificate_email.func(made.pk)
        client.force_login(User.objects.create_superuser(username="desk", password="p", email="desk@example.com"))
        assert f"The email was sent again to {_NEW}" in _page(client, certificate)

    def it_puts_the_code_in_no_log_line_activity_or_page(client: Client, outbox: Any, caplog: Any):
        _holder(client)
        certificate = _sold()
        activity = SiteActivity.objects.count()
        with caplog.at_level(logging.DEBUG):
            outbox(client, _send(certificate), {"recipient_email": _NEW, "press": _press(client, certificate)})
        assert certificate.code not in caplog.text
        assert certificate.code not in _page(client, certificate)
        assert SiteActivity.objects.count() == activity  # so nothing for the feed or Discord


def describe_the_certificates_page_while_a_checkout_is_unpaid():
    @pytest.mark.parametrize("redeemed", [False, True])
    def it_counts_nothing_as_spent_until_the_checkout_is_paid(client: Client, redeemed: bool):
        _holder(client)
        certificate, member = _sold(), None
        if redeemed:  # the hold is then on the member's credit, drawn from this certificate
            member = _member()
            gift_certificates.redeem(member, certificate.code)
        registration = _hold(certificate, 5000, member)

        page = _page(client, certificate)
        assert re.search(r"Still to spend.*?\$50\.00", page, re.S)
        assert f"$50.00 held for class #{registration.pk}, whose checkout is not paid yet" in page
        assert "Nothing yet" in page and f"spent on class #{registration.pk}" not in page

        _pay(registration)

        page = _page(client, certificate)
        assert re.search(r"Still to spend.*?\$0\.00", page, re.S)
        assert f"$50.00 spent on class #{registration.pk}" in page
        assert "held for" not in page and "Nothing yet" not in page

    def it_agrees_with_the_badge(client: Client):
        _holder(client)
        certificate = _sold()
        _hold(certificate, 5000)
        assert ">Unredeemed</span>" in _page(client, certificate)

    def it_counts_only_what_a_partial_refund_leaves_once_the_hold_lets_go():
        certificate = _sold()
        _hold(certificate, 5000)
        certificate.freeze(3000)  # nothing was free to freeze, so the refund is owed out of the held money
        held = unpaid_holds([certificate.pk])
        assert code_holdings([certificate.pk]) == {certificate.pk: 2000}
        assert Credit.objects.certificate_balance(certificate, held=held) == 2000

    def it_holds_nothing_once_frozen():
        certificate = _sold()
        _hold(certificate, 5000)
        certificate.freeze(None)
        held = unpaid_holds([certificate.pk])
        assert Credit.objects.certificate_balance(certificate, held=held) == 0
        with pytest.raises(CertificateNotResendableError):
            gift_certificates.left_to_send(certificate)

    def it_reads_no_certificates_with_no_query(django_assert_num_queries: Any):
        with django_assert_num_queries(0):
            assert code_holdings([]) == {}


@pytest.mark.postgres_only
@pytest.mark.django_db(transaction=True)
def describe_two_presses_at_once():
    def it_makes_one_resend():
        certificate, user, press = _sold(), User.objects.create_user(username="two_hands"), uuid4()
        together = threading.Barrier(2)
        made: list[int] = []

        def send() -> None:
            try:
                together.wait(timeout=10)
                made.append(gift_certificates.resend(certificate.pk, email=_NEW, by=user, press=press).pk)
            finally:
                connection.close()

        with patch("billing.gift_certificates.enqueue_on_commit") as queued:
            threads = [threading.Thread(target=send) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        assert len(made) == 2 and made[0] == made[1]
        assert queued.call_count == 1

    def it_waits_for_a_correction_being_saved_and_then_does_not_send():
        certificate, user = _sold(), User.objects.create_user(username="two_hands")
        with patch("billing.gift_certificates.enqueue_on_commit"):
            wrong = gift_certificates.resend(certificate.pk, email="wrong@example.com", by=user, press=uuid4())

            def send() -> None:
                try:
                    gift_certificates.send_resent_certificate_email.func(wrong.pk)
                finally:
                    connection.close()

            worker = threading.Thread(target=send)
            with transaction.atomic():
                gift_certificates.resend(certificate.pk, email=_NEW, by=user, press=uuid4())
                worker.start()
                worker.join(timeout=2)
                assert worker.is_alive()  # held by the certificate's row lock until the correction commits
            worker.join(timeout=30)

        wrong.refresh_from_db()
        assert (wrong.outcome, mail.outbox) == ("corrected", [])
