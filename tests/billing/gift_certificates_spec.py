"""BDD specs for buying a gift certificate (#1490 part 2).

The buy pages (signed in from My Tab, and the public classes site with no account) open a
Stripe Checkout tagged ``kind=gift_certificate``; the paid session issues the certificate
once (a unique code and the code's BOUGHT dollar line) and emails the recipient and the buyer
once each, however often the webhook or the return page arrives. The Billing Settings switch
keeps both pages and their POST at 404 until it is on.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.template import Context, Template
from django.test import Client
from django.utils import timezone

from billing import gift_certificate_views, gift_certificates, views as billing_views, webhook_handlers
from billing.forms import BillingSettingsForm, GiftCertificateForm
from billing.models import BillingSettings, Credit, GiftCertificate
from membership.models import Member

pytestmark = pytest.mark.django_db

_SESSION = {"id": "cs_gift_1", "url": "https://checkout.stripe.test/cs_gift_1"}


def _selling(on: bool = True) -> None:
    settings_obj = BillingSettings.load()
    settings_obj.gift_certificates_enabled = on
    settings_obj.save(update_fields=["gift_certificates_enabled"])


def _certificate(**fields: Any) -> GiftCertificate:
    values: dict[str, Any] = {
        "amount_cents": 5000,
        "recipient_name": "Sam Okafor",
        "recipient_email": "sam@example.com",
        "message": "Go make something loud.",
        "from_name": "Tamsin",
        "buyer_name": "Tamsin Lee",
        "buyer_email": "tamsin@example.com",
        "stripe_session_id": "cs_gift_1",
        **fields,
    }
    return GiftCertificate.objects.create(**values)


def _issue(certificate: GiftCertificate, payment_intent: str = "pi_gift_1") -> str:
    return gift_certificates.mark_issued(
        certificate.pk, payment_intent=payment_intent, session_id="cs_gift_1", amount_total=certificate.amount_cents
    )


def _event(
    *, kind: str = "gift_certificate", certificate_id: Any = None, payment_status: str = "paid"
) -> dict[str, Any]:
    session: dict[str, Any] = {
        "id": "cs_gift_1",
        "metadata": {"kind": kind},
        "payment_status": payment_status,
        "payment_intent": "pi_gift_1",
        "amount_total": 5000,
    }
    if certificate_id is not None:
        session["metadata"]["certificate_id"] = str(certificate_id)
    return {"data": {"object": session}}


def _member_client(client: Client, username: str = "gift_buyer") -> Member:
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    client.login(username=username, password="pass")
    member: Member = user.member
    return member


def _post_data(**overrides: str) -> dict[str, str]:
    return {
        "amount": "50",
        "other_amount": "",
        "recipient_name": "Sam Okafor",
        "recipient_email": "sam@example.com",
        "message": "Happy birthday!",
        "from_name": "Tamsin",
        "buyer_name": "Tamsin Lee",
        "buyer_email": "tamsin@example.com",
        **overrides,
    }


def _toasts(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def describe_the_gift_certificate_model():
    def it_writes_whole_dollars_without_cents_and_cents_when_there_are_some():
        assert _certificate(amount_cents=5000).amount_display == "$50"
        assert _certificate(amount_cents=2550).amount_display == "$25.50"

    def it_addresses_the_recipient_by_first_name():
        assert _certificate(recipient_name="  Sam  Okafor ").recipient_first_name == "Sam"
        assert GiftCertificate(recipient_name="").recipient_first_name == ""

    def it_names_its_amount_recipient_and_state():
        certificate = _certificate()
        assert str(certificate) == "$50 gift certificate for Sam Okafor (pending)"
        _issue(certificate)
        certificate.refresh_from_db()
        assert str(certificate) == f"$50 gift certificate for Sam Okafor ({certificate.code})"

    def it_makes_codes_in_the_pl_shape_from_unambiguous_letters():
        code = GiftCertificate.new_code()
        assert code.startswith("PL-") and len(code) == 12 and code[7] == "-"
        assert set(code[3:7] + code[8:]) <= set(GiftCertificate.CODE_ALPHABET)

    def it_draws_again_when_a_code_is_taken():
        taken = _certificate()
        _issue(taken)
        taken.refresh_from_db()
        letters = iter(list(taken.code[3:7] + taken.code[8:]) + list("ABCDEFGH"))
        with patch("secrets.choice", side_effect=lambda _alphabet: next(letters)):
            assert GiftCertificate.new_code() == "PL-ABCD-EFGH"

    def it_refuses_an_amount_outside_ten_to_five_hundred_dollars():
        with pytest.raises(IntegrityError), transaction.atomic():
            _certificate(amount_cents=999)
        with pytest.raises(IntegrityError), transaction.atomic():
            _certificate(amount_cents=50001)

    def it_refuses_a_code_on_a_pending_certificate():
        with pytest.raises(IntegrityError), transaction.atomic():
            _certificate(code="PL-AAAA-AAAA")

    def it_refuses_an_issued_certificate_with_no_code():
        with pytest.raises(IntegrityError), transaction.atomic():
            _certificate(issued_at=timezone.now())


def describe_the_codes_ledger_line():
    def it_holds_the_amount_on_the_certificate_not_a_member():
        certificate = _certificate()
        _issue(certificate)
        line = Credit.objects.get(certificate=certificate)
        assert (line.unit, line.amount, line.kind, line.member) == ("dollars", 5000, "bought", None)
        assert str(line) == f"Dollars: code of certificate {certificate.pk} +$50.00 (Gift certificate bought)"

    def it_refuses_a_line_with_no_owner():
        with pytest.raises(IntegrityError), transaction.atomic():
            Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=100, kind=Credit.Kind.BOUGHT)


def describe_the_buy_form():
    def it_takes_a_preset_in_whole_dollars():
        form = GiftCertificateForm(_post_data(amount="100"), public=True)
        assert form.is_valid(), form.errors
        assert form.cleaned_data["amount_cents"] == 10000

    def it_offers_twenty_five_fifty_a_hundred_and_a_hundred_fifty_then_other():
        form = GiftCertificateForm(public=True)
        assert [value for value, _label in form.fields["amount"].choices] == ["25", "50", "100", "150", "other"]

    @pytest.mark.parametrize("dollars", ["10", "500", "275"])
    def it_takes_an_other_amount_from_ten_to_five_hundred(dollars: str):
        form = GiftCertificateForm(_post_data(amount="other", other_amount=dollars), public=True)
        assert form.is_valid(), form.errors
        assert form.cleaned_data["amount_cents"] == int(dollars) * 100

    @pytest.mark.parametrize("dollars", ["", "9", "501"])
    def it_refuses_an_other_amount_outside_the_range(dollars: str):
        form = GiftCertificateForm(_post_data(amount="other", other_amount=dollars), public=True)
        assert not form.is_valid()
        assert form.errors["other_amount"] == ["Pick an amount from $10 to $500."]

    def it_asks_the_public_buyer_who_they_are():
        form = GiftCertificateForm(_post_data(buyer_name="", buyer_email=""), public=True)
        assert not form.is_valid()
        assert {"buyer_name", "buyer_email"} <= set(form.errors)

    def it_asks_a_member_only_who_it_is_for():
        form = GiftCertificateForm(_post_data(buyer_name="", buyer_email=""), public=False)
        assert form.is_valid(), form.errors
        assert "buyer_name" not in form.fields

    def it_refuses_a_missing_amount():
        form = GiftCertificateForm(_post_data(amount=""), public=True)
        assert not form.is_valid()
        assert "amount_cents" not in form.cleaned_data


def describe_start_checkout():
    def _start(source: gift_certificates.Source, buyer: Member | None = None) -> tuple[str, dict[str, Any]]:
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION) as create:
            url = gift_certificates.start_checkout(
                amount_cents=7500,
                recipient_name="Sam Okafor",
                recipient_email="sam@example.com",
                message="",
                from_name="Tamsin",
                buyer_name="Tamsin Lee",
                buyer_email="tamsin@example.com",
                buyer=buyer,
                source=source,
            )
        return url, create.call_args.kwargs

    def it_opens_a_checkout_tagged_with_its_own_kind_keyed_on_a_new_pending_certificate(settings: Any):
        settings.BOOK_BASE_URL = "https://classes.example"
        url, kwargs = _start("public")
        certificate = GiftCertificate.objects.get()
        assert url == _SESSION["url"]
        assert kwargs["metadata"] == {"kind": "gift_certificate", "certificate_id": str(certificate.pk)}
        assert kwargs["idempotency_key"] == f"gift-certificate-{certificate.pk}"
        assert kwargs["amount_cents"] == 7500
        assert kwargs["customer_email"] == "tamsin@example.com"
        assert kwargs["success_url"].startswith("https://classes.example/classes/gift-certificates/paid/")
        assert kwargs["cancel_url"].startswith("https://classes.example/classes/gift-certificates/cancelled/")
        assert certificate.stripe_session_id == "cs_gift_1"
        assert not certificate.is_issued and certificate.code == ""

    def it_returns_a_members_purchase_to_the_members_host(settings: Any):
        settings.MEMBER_BASE_URL = "https://members.example"
        buyer = User.objects.create_user(username="host_buyer").member
        _url, kwargs = _start("member", buyer)
        assert kwargs["success_url"].startswith("https://members.example/classes/gift-certificates/paid/")
        assert GiftCertificate.objects.get().buyer == buyer

    def it_reads_its_return_token_back_to_the_certificate_and_page():
        certificate = _certificate()
        token = gift_certificates.make_return_token(certificate, "member")
        assert gift_certificates.read_return_token(token) == (certificate, "member")
        public = gift_certificates.make_return_token(certificate, "public")
        assert gift_certificates.read_return_token(public)[1] == "public"


def describe_mark_issued():
    def it_makes_one_code_one_ledger_line_and_one_pair_of_emails_however_often_it_lands(
        django_capture_on_commit_callbacks: Any,
    ):
        certificate = _certificate()
        with django_capture_on_commit_callbacks(execute=True):
            assert _issue(certificate) == "issued"
        with django_capture_on_commit_callbacks(execute=True):
            assert _issue(certificate) == "already"
        certificate.refresh_from_db()
        assert certificate.is_issued and certificate.code.startswith("PL-")
        assert certificate.stripe_payment_id == "pi_gift_1"
        assert Credit.objects.filter(certificate=certificate).count() == 1
        assert sorted(m.to[0] for m in mail.outbox) == ["sam@example.com", "tamsin@example.com"]

    def it_says_gone_for_a_certificate_that_does_not_exist():
        assert (
            gift_certificates.mark_issued(999999, payment_intent="pi_x", session_id="cs_x", amount_total=None) == "gone"
        )

    def it_logs_a_different_amount_than_the_certificate(caplog: Any):
        certificate = _certificate()
        with caplog.at_level(logging.WARNING, logger="billing.gift_certificates"):
            gift_certificates.mark_issued(certificate.pk, payment_intent="pi_1", session_id="", amount_total=100)
        assert "collected 100 cents against a 5000 cent certificate" in caplog.text
        certificate.refresh_from_db()
        assert certificate.stripe_session_id == "cs_gift_1"  # a blank session id never wipes the one recorded

    def it_logs_a_second_payment_for_a_refund(caplog: Any):
        certificate = _certificate()
        _issue(certificate, "pi_first")
        with caplog.at_level(logging.ERROR, logger="billing.gift_certificates"):
            assert _issue(certificate, "pi_second") == "already"
        assert "paid by pi_first and again by pi_second" in caplog.text


def describe_the_emails():
    def it_sends_the_recipient_the_amount_message_and_code_and_the_buyer_a_receipt_with_the_code(
        django_capture_on_commit_callbacks: Any,
    ):
        certificate = _certificate()
        with django_capture_on_commit_callbacks(execute=True):
            _issue(certificate)
        certificate.refresh_from_db()
        to_sam = next(m for m in mail.outbox if m.to == ["sam@example.com"])
        receipt = next(m for m in mail.outbox if m.to == ["tamsin@example.com"])
        assert to_sam.subject == "Tamsin sent you a $50 Past Lives gift certificate"
        assert certificate.code in to_sam.body and "Go make something loud." in to_sam.body
        assert "never expires" in to_sam.body
        assert receipt.subject == "Your receipt: $50 gift certificate for Sam Okafor"
        assert certificate.code in receipt.body and "sam@example.com" in receipt.body

    def it_sends_nothing_again_when_the_task_runs_twice(django_capture_on_commit_callbacks: Any):
        certificate = _certificate()
        with django_capture_on_commit_callbacks(execute=True):
            _issue(certificate)
        gift_certificates.send_gift_certificate_emails.call(certificate.pk)
        assert len(mail.outbox) == 2

    def it_sends_nothing_for_a_certificate_not_issued():
        certificate = _certificate()
        gift_certificates.send_gift_certificate_emails.call(certificate.pk)
        assert mail.outbox == []


def describe_reconcile_landed_checkout():
    def _paid_session(**extra: Any) -> dict[str, Any]:
        return {"id": "cs_gift_1", "payment_status": "paid", "payment_intent": "pi_land", "amount_total": 5000, **extra}

    def it_issues_a_paid_session_at_once():
        certificate = _certificate()
        with patch("billing.stripe_utils.retrieve_checkout_session", return_value=_paid_session()):
            assert gift_certificates.reconcile_landed_checkout(certificate) == "issued"
        certificate.refresh_from_db()
        assert certificate.stripe_payment_id == "pi_land"

    def it_asks_stripe_nothing_once_issued():
        certificate = _certificate()
        _issue(certificate)
        certificate.refresh_from_db()
        with patch("billing.stripe_utils.retrieve_checkout_session") as retrieve:
            assert gift_certificates.reconcile_landed_checkout(certificate) == "already"
        retrieve.assert_not_called()

    def it_waits_on_an_unpaid_session_or_none_at_all():
        certificate = _certificate()
        with patch(
            "billing.stripe_utils.retrieve_checkout_session", return_value=_paid_session(payment_status="unpaid")
        ):
            assert gift_certificates.reconcile_landed_checkout(certificate) == "pending"
        assert gift_certificates.reconcile_landed_checkout(_certificate(stripe_session_id="")) == "pending"

    def it_says_unknown_when_stripe_cannot_be_asked():
        certificate = _certificate()
        with patch("billing.stripe_utils.retrieve_checkout_session", side_effect=RuntimeError("down")):
            assert gift_certificates.reconcile_landed_checkout(certificate) == "unknown"


def describe_the_checkout_webhook():
    def it_is_in_the_checkout_fan_in():
        assert webhook_handlers.handle_gift_certificate_checkout_completed in billing_views._CHECKOUT_COMPLETED_HANDLERS

    def it_issues_a_paid_session_once_however_often_it_arrives(django_capture_on_commit_callbacks: Any):
        certificate = _certificate()
        with django_capture_on_commit_callbacks(execute=True):
            webhook_handlers.handle_gift_certificate_checkout_completed(_event(certificate_id=certificate.pk))
            webhook_handlers.handle_gift_certificate_checkout_completed(_event(certificate_id=certificate.pk))
        certificate.refresh_from_db()
        assert certificate.is_issued
        assert Credit.objects.filter(certificate=certificate).count() == 1
        assert len(mail.outbox) == 2

    def it_ignores_other_kinds_bad_ids_and_unpaid_sessions(caplog: Any):
        certificate = _certificate()
        with caplog.at_level(logging.INFO, logger="billing.webhook_handlers"):
            webhook_handlers.handle_gift_certificate_checkout_completed(
                _event(kind="orientation_bill", certificate_id=certificate.pk)
            )
            webhook_handlers.handle_gift_certificate_checkout_completed(_event(certificate_id="abc"))
            webhook_handlers.handle_gift_certificate_checkout_completed(_event())
            webhook_handlers.handle_gift_certificate_checkout_completed(
                _event(certificate_id=certificate.pk, payment_status="unpaid")
            )
        certificate.refresh_from_db()
        assert not certificate.is_issued
        assert "non-numeric certificate_id 'abc'" in caplog.text
        assert "payment_status=unpaid" in caplog.text

    def it_logs_a_paid_session_with_no_certificate_for_a_refund(caplog: Any):
        with caplog.at_level(logging.ERROR, logger="billing.webhook_handlers"):
            webhook_handlers.handle_gift_certificate_checkout_completed(_event(certificate_id=999999))
        assert "has no certificate 999999" in caplog.text

    def it_still_issues_a_paid_session_after_selling_is_turned_off():
        _selling(False)
        certificate = _certificate()
        webhook_handlers.handle_gift_certificate_checkout_completed(_event(certificate_id=certificate.pk))
        certificate.refresh_from_db()
        assert certificate.is_issued


def describe_the_selling_switch():
    def it_is_off_by_default():
        assert BillingSettings.load().gift_certificates_enabled is False

    @pytest.mark.parametrize("path", ["/classes/gift-certificates/", "/tab/gift-certificate/"])
    def it_refuses_both_buy_pages_and_a_crafted_post_while_off(client: Client, path: str):
        _member_client(client)
        with patch("billing.stripe_utils.create_checkout_session") as create:
            assert client.get(path).status_code == 404
            assert client.post(path, _post_data()).status_code == 404
        create.assert_not_called()
        assert not GiftCertificate.objects.exists()

    def it_is_saved_from_the_billing_settings_form():
        data = {
            "charge_frequency": "weekly",
            "charge_time": "22:00",
            "charge_day_of_week": "1",
            "charge_day_of_month": "",
            "default_tab_limit": "150.00",
            "default_admin_percent": "20.00",
            "max_retry_attempts": "5",
            "retry_interval_hours": "12",
            "gift_certificates_enabled": "on",
        }
        form = BillingSettingsForm(data, instance=BillingSettings.load())
        assert form.is_valid(), form.errors
        form.save()
        assert BillingSettings.load().gift_certificates_enabled is True

    def it_shows_on_the_billing_settings_tab(client: Client):
        User.objects.create_superuser(username="gift_admin", password="pass", email="gift_admin@example.com")
        client.login(username="gift_admin", password="pass")
        response = client.get("/billing/admin/dashboard/?tab=settings")
        assert b'name="gift_certificates_enabled"' in response.content
        assert b"Sell gift certificates" in response.content


def describe_the_public_page():
    def it_asks_who_it_is_for_and_who_is_buying_with_no_account(client: Client):
        _selling()
        response = client.get("/classes/gift-certificates/")
        assert response.status_code == 200
        body = response.content.decode()
        assert "Buy a Gift Certificate" in body
        assert 'name="buyer_email"' in body and 'name="recipient_email"' in body
        assert "No account needed." in body
        assert 'class="cp-topbar__link cp-topbar__link--current" aria-current="page">Gift Certificates' in body

    def it_says_the_code_works_at_class_checkout_or_on_my_tab(client: Client):
        # #1589: a gift code pays first at class checkout, so the page names both ways (QC 12-21).
        _selling()
        body = client.get("/classes/gift-certificates/").content.decode()
        assert "the code when they book a class, or add it to My Tab after a free sign up." in body

    def it_prefills_a_signed_in_members_details(client: Client):
        _selling()
        member = _member_client(client, "prefill_buyer")
        body = client.get("/classes/gift-certificates/").content.decode()
        assert f'value="{member.primary_email}"' in body

    def it_opens_checkout_for_a_valid_form(client: Client):
        _selling()
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
            response = client.post("/classes/gift-certificates/", _post_data(amount="other", other_amount="150"))
        assert response.status_code == 302 and response.url == _SESSION["url"]
        certificate = GiftCertificate.objects.get()
        assert (certificate.amount_cents, certificate.buyer, certificate.buyer_email) == (
            15000,
            None,
            "tamsin@example.com",
        )

    def it_shows_the_errors_of_an_invalid_form_and_opens_nothing(client: Client):
        _selling()
        with patch("billing.stripe_utils.create_checkout_session") as create:
            response = client.post("/classes/gift-certificates/", _post_data(amount="other", other_amount="5"))
        assert response.status_code == 200
        assert b"Pick an amount from $10 to $500." in response.content
        create.assert_not_called()

    def it_says_so_when_stripe_cannot_open_the_page(client: Client):
        _selling()
        with patch("billing.stripe_utils.create_checkout_session", side_effect=RuntimeError("stripe down")):
            response = client.post("/classes/gift-certificates/", _post_data())
        assert response.status_code == 200
        assert "We couldn't open the payment page just now. Try again in a minute." in _toasts(response)

    def describe_its_rate_limit():
        @pytest.fixture(autouse=True)
        def _fresh_counts() -> Any:
            cache.clear()
            yield
            cache.clear()

        def it_refuses_a_pay_over_the_hourly_cap_and_makes_no_certificate(client: Client):
            _selling()
            limit = gift_certificate_views.PUBLIC_BUY_HOURLY_LIMIT
            with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION) as create:
                for _ in range(limit):
                    assert client.post("/classes/gift-certificates/", _post_data()).status_code == 302
                response = client.post("/classes/gift-certificates/", _post_data())
            assert response.status_code == 200
            assert gift_certificate_views.RATE_LIMITED in _toasts(response)
            assert GiftCertificate.objects.count() == limit
            assert create.call_count == limit

        def it_counts_by_connection_so_another_address_can_still_buy(client: Client):
            _selling()
            limit = gift_certificate_views.PUBLIC_BUY_HOURLY_LIMIT
            with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
                for _ in range(limit):
                    client.post("/classes/gift-certificates/", _post_data(), HTTP_CF_CONNECTING_IP="203.0.113.5")
                response = client.post("/classes/gift-certificates/", _post_data(), HTTP_CF_CONNECTING_IP="203.0.113.6")
            assert response.status_code == 302

        def it_spends_nothing_on_an_invalid_form(client: Client):
            _selling()
            limit = gift_certificate_views.PUBLIC_BUY_HOURLY_LIMIT
            for _ in range(limit + 2):
                client.post("/classes/gift-certificates/", _post_data(amount="other", other_amount="5"))
            with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
                response = client.post("/classes/gift-certificates/", _post_data())
            assert response.status_code == 302

        def it_leaves_the_members_page_to_its_login(client: Client):
            _selling()
            _member_client(client, "limit_member")
            limit = gift_certificate_views.PUBLIC_BUY_HOURLY_LIMIT
            with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
                for _ in range(limit + 1):
                    response = client.post("/tab/gift-certificate/", _post_data())
                    assert response.status_code == 302


def describe_the_member_page():
    def it_requires_sign_in(client: Client):
        _selling()
        response = client.get("/tab/gift-certificate/")
        assert response.status_code == 302 and "/accounts/login/" in response.url

    def it_asks_only_who_it_is_for_and_prefills_from(client: Client):
        _selling()
        member = _member_client(client, "page_member")
        Member.objects.filter(pk=member.pk).update(preferred_name="Tamsin Lee")
        response = client.get("/tab/gift-certificate/")
        assert response.status_code == 200
        body = response.content.decode()
        assert 'name="recipient_email"' in body and 'name="buyer_email"' not in body
        assert "Your receipt comes to you." in body
        assert 'value="Tamsin"' in body

    def it_buys_as_the_signed_in_member(client: Client):
        _selling()
        member = _member_client(client, "paying_member")
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
            response = client.post("/tab/gift-certificate/", _post_data(buyer_name="", buyer_email=""))
        assert response.status_code == 302
        certificate = GiftCertificate.objects.get()
        assert (certificate.buyer, certificate.buyer_email) == (member, member.primary_email)
        assert certificate.buyer_name == member.display_name

    def it_refuses_a_signed_in_user_with_no_membership(client: Client):
        _selling()
        _member_client(client, "no_member")
        Member.objects.filter(user__username="no_member").delete()
        assert client.get("/tab/gift-certificate/").status_code == 404


def describe_the_checkout_landings():
    def it_issues_and_says_the_code_was_sent_back_on_the_page_bought_from(client: Client):
        _selling()
        certificate = _certificate()
        token = gift_certificates.make_return_token(certificate, "public")
        paid = {"id": "cs_gift_1", "payment_status": "paid", "payment_intent": "pi_r", "amount_total": 5000}
        with patch("billing.stripe_utils.retrieve_checkout_session", return_value=paid):
            response = client.get(f"/classes/gift-certificates/paid/{token}/")
        assert response.status_code == 302 and response.url == "/classes/gift-certificates/"
        assert _toasts(response) == ["Paid. We emailed Sam the code, and your receipt is on its way."]

    def it_says_the_payment_is_going_through_while_stripe_has_not_confirmed(client: Client):
        _selling()
        certificate = _certificate()
        token = gift_certificates.make_return_token(certificate, "member")
        with patch("billing.stripe_utils.retrieve_checkout_session", side_effect=RuntimeError("down")):
            response = client.get(f"/classes/gift-certificates/paid/{token}/")
        assert response.url == "/tab/gift-certificate/"
        assert _toasts(response) == ["Your payment is going through. We'll email Sam the code as soon as it lands."]

    def it_lands_on_my_tab_or_the_classes_once_selling_is_off(client: Client):
        certificate = _certificate()
        _issue(certificate)
        member_token = gift_certificates.make_return_token(certificate, "member")
        public_token = gift_certificates.make_return_token(certificate, "public")
        assert client.get(f"/classes/gift-certificates/paid/{member_token}/").url == "/tab/"
        assert client.get(f"/classes/gift-certificates/cancelled/{public_token}/").url == "/classes/"

    def it_says_nothing_was_charged_on_cancel(client: Client):
        _selling()
        token = gift_certificates.make_return_token(_certificate(), "public")
        response = client.get(f"/classes/gift-certificates/cancelled/{token}/")
        assert response.url == "/classes/gift-certificates/"
        assert _toasts(response) == ["Payment cancelled. Nothing was charged."]

    def it_answers_404_to_a_bad_token(client: Client):
        assert client.get("/classes/gift-certificates/paid/not-a-token/").status_code == 404


def describe_the_public_topbar():
    def it_shows_gift_certificates_only_while_selling(client: Client):
        assert b"Gift Certificates</a>" not in client.get("/classes/").content
        _selling()
        body = client.get("/classes/").content.decode()
        assert "Gift Certificates</a>" in body
        assert 'cp-topbar__link--current" aria-current="page">Classes' in body

    def it_reads_the_switch_in_a_template():
        _selling()
        rendered = Template("{% load gift_certificates %}{% gift_certificates_on as on %}{{ on }}").render(Context())
        assert rendered == "True"
