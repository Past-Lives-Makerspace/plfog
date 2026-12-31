"""End-to-end: staff correct an address and send a gift certificate's email again from its own page (#1932).

What a Django client cannot prove: the menu item opens its form in the modal, a real double click sends one email, the
modal closes and What Happened redraws with the resend.

Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from django.core import mail
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from billing.models import Credit, GiftCertificate
from tests.e2e.payments_tabs_spec import _holder


def describe_resend_email():
    def it_sends_once_to_the_corrected_address_and_says_so_on_the_page(live_server, page: Page, login_via_code):
        _holder(login_via_code, "resend-holder@example.com")
        certificate = GiftCertificate.objects.create(
            amount_cents=5000,
            recipient_name="Odalys Fernwhistle",
            recipient_email="odalys@exmaple.com",
            from_name="Pim",
            buyer_name="Pimsleur Quaintance",
            buyer_email="pim@example.com",
            code="PL-SAMP-2222",
            issued_at=timezone.now(),
            stripe_payment_id="pi_resend",
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        mail.outbox = []

        page.goto(f"{live_server.url}{reverse('billing_transaction', args=['certificate', certificate.pk])}")
        page.get_by_role("button", name="Actions for").click()
        page.get_by_role("menuitem", name="Resend Email").click()
        form = page.locator("[data-resend-form]")
        address = form.get_by_label("Send It To")
        expect(address).to_have_value("odalys@exmaple.com")

        address.fill("odalys@")
        form.get_by_role("button", name="Send").click()
        expect(form).to_contain_text("Enter a valid email address.")
        address.fill("odalys@example.com")
        form.get_by_role("button", name="Send").dblclick()

        expect(form).to_be_hidden()
        log = page.locator("[data-transaction-log]")
        expect(log).to_contain_text("The email was sent again to odalys@example.com by")
        assert [email.to for email in mail.outbox] == [["odalys@example.com"]]
        assert certificate.resends.count() == 1
