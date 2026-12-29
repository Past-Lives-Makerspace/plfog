"""BDD specs for a fine's invoice and payment (#1676, part 2): when it is invoiced, Checkout, changes after it, refunds."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction

from billing import fines, refunds, stripe_fees
from billing.models import Credit, Fine, PaymentRefund, StripeFeeRecord, TabCharge, TabEntry
from billing.stripe_utils import CheckoutSessionNotFound
from billing.webhook_handlers import handle_fine_checkout_completed, handle_fine_checkout_payment_failed
from classes.webhook_handlers import handle_charge_refunded, handle_refund_updated
from core.models import Notification
from core.scheduled_jobs import JOBS_BY_KEY, Cadence
from membership.models import AdminCapability, Member
from membership.services.account_deletion import delete_own_account
from tests.billing.fines_spec import NOW, _draft, _executor, _labor, _person, _rows, _sent

pytestmark = pytest.mark.django_db

D = Decimal
ENDED = NOW + timedelta(hours=48)


class FakeStripe:
    """Stripe's Checkout Sessions and refunds, in memory: what each call would find, and every refund asked for."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.opened: list[dict[str, Any]] = []
        self.refunds: list[tuple[str, int]] = []
        self.refusing = False
        self.down = False

    def _answer(self) -> None:
        if self.down:
            raise stripe.APIConnectionError("Stripe is down.")

    def create(self, **asked: Any) -> dict[str, str]:
        self._answer()
        self.opened.append(asked)
        session_id = f"cs_{len(self.opened)}"
        self.sessions[session_id] = {
            "id": session_id,
            "url": f"https://checkout.stripe.com/{session_id}",
            "status": "open",
            "payment_status": "unpaid",
            "payment_intent": "",
            "amount_total": asked["amount_cents"],
            "metadata": asked["metadata"],
            "customer_email": asked["customer_email"],
        }
        return {"id": session_id, "url": f"https://checkout.stripe.com/{session_id}"}

    def retrieve(self, *, session_id: str) -> dict[str, Any]:
        self._answer()
        if session_id not in self.sessions:
            raise CheckoutSessionNotFound(session_id)
        return self.sessions[session_id]

    def expire(self, *, session_id: str) -> None:
        self._answer()
        if self.sessions[session_id]["status"] != "open":
            raise stripe.InvalidRequestError("Only open sessions can be expired.", None)
        self.sessions[session_id]["status"] = "expired"

    def refund(self, *, payment_intent_id: str, amount_cents: int, idempotency_key: str) -> dict[str, Any]:
        self._answer()
        if self.refusing:
            raise stripe.InvalidRequestError("Insufficient funds.", None)
        self.refunds.append((payment_intent_id, amount_cents))
        return {"id": f"re_{len(self.refunds)}", "status": "succeeded", "amount": amount_cents}

    def pay(self, session_id: str) -> dict[str, Any]:
        """The member pays on Stripe's page; the webhook event Stripe then sends."""
        session = self.sessions[session_id]
        session |= {"status": "complete", "payment_status": "paid", "payment_intent": f"pi_{session_id}"}
        return {"type": "checkout.session.completed", "data": {"object": session}}

    def process(self, session_id: str) -> None:
        """The member pays by something slow: Stripe completes the session with the money still on its way."""
        self.sessions[session_id]["status"] = "complete"

    def patched(self) -> Any:
        return patch.multiple(
            "billing.stripe_utils",
            create_checkout_session=self.create,
            retrieve_checkout_session=self.retrieve,
            expire_checkout_session=self.expire,
            create_refund=self.refund,
        )


@pytest.fixture
def fake() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with fake.patched():
        yield fake


def _at(moment: datetime) -> Any:
    return patch("django.utils.timezone.now", return_value=moment)


def _invoiced(**fields: Any) -> Fine:
    """A fine nobody contested, its 48 hours over and its invoice just sent. The outbox is empty again."""
    fine = _sent(**fields)
    with _at(ENDED):
        assert fines.invoice(fine) == "sent"
    fine.refresh_from_db()
    mail.outbox.clear()
    return fine


def _paid(fake: FakeStripe, **fields: Any) -> Fine:
    fine = _invoiced(**fields)
    fines.start_checkout(fine)
    handle_fine_checkout_completed(fake.pay("cs_1"))
    fine.refresh_from_db()
    mail.outbox.clear()
    return fine


def _hundred(fake: FakeStripe) -> Fine:
    """A paid $100 fine for two hours of labor."""
    return _paid(fake, tier=2, labor_hours=D(2), labor_payee=_person("Pat Fixer"))


def _subjects() -> list[str]:
    return [message.subject for message in mail.outbox]


def _billing_admin() -> Member:
    member = _person("Bill Ing")
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def describe_the_invoice():
    @pytest.mark.parametrize(("early", "outcome"), [(timedelta(microseconds=1), "not due"), (timedelta(0), "sent")])
    def it_goes_out_from_the_moment_the_48_hours_end(early, outcome):
        fine = _sent()
        mail.outbox.clear()
        with _at(ENDED - early):
            assert fines.invoice(fine) == outcome
        assert len(mail.outbox) == (outcome == "sent")

    def it_says_what_is_owed_and_links_to_the_page_that_takes_it():
        fine = _sent(description="Cut a nail.\nWith the good blade.")
        mail.outbox.clear()
        with _at(ENDED):
            fines.invoice(fine)
        fine.refresh_from_db()
        assert (fine.status, fine.invoiced_at, fine.is_payable, fine.payment_label) == ("sent", ENDED, True, "Unpaid")
        [email] = mail.outbox
        assert (email.to, email.subject) == ([fine.member.user.email], "Invoice for your $20.00 fine")
        for body in (email.body, email.alternatives[0][0]):
            assert "Pay $20.00" in body and fines.fine_url(fine) in body and "With the good blade." in body
            assert "It was not contested in the 48 hours after its notice." in body
            assert "tab" not in body.lower().split() and "stripe.com" not in body
        assert not Notification.objects.exists()

    def it_goes_out_once_and_also_after_a_missed_run():
        _sent()
        mail.outbox.clear()
        with _at(ENDED + timedelta(days=9)):
            assert fines.send_due_invoices() == fines.InvoiceRun(sent=1, failed=0, unreachable=0)
            assert fines.send_due_invoices() == fines.InvoiceRun(sent=0, failed=0, unreachable=0)
        assert len(mail.outbox) == 1

    def it_reads_the_clock_after_the_lock():
        fine = _sent()
        clock = [ENDED - timedelta(seconds=1)]

        def _slow_lock(row: Fine) -> Fine:
            clock[0] = ENDED
            return Fine.objects.get(pk=row.pk)

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock[0]),
            patch("billing.fines._locked", side_effect=_slow_lock),
        ):
            assert fines.invoice(fine) == "sent"

    @pytest.mark.parametrize(
        ("decision", "amount", "line"),
        [
            ("uphold", None, "The fine you contested was upheld."),
            ("reduce", D(10), "The fine you contested was reduced from $20.00 to $10.00."),
        ],
    )
    def it_goes_out_with_a_decision_that_leaves_something_owed(decision, amount, line):
        executor, fine = _executor(), fines.contest(fines.submit(_draft()), text="Not me.")
        mail.outbox.clear()
        done = fines.decide(fine, by=executor, decision=decision, note="Why.", amount=amount)
        assert done.is_payable
        assert _subjects() == ["Your contested fine was decided", f"Invoice for your {done.amount_display} fine"]
        assert line in mail.outbox[1].body

    def it_is_never_sent_for_a_draft_a_contested_a_voided_or_a_cancelled_fine():
        executor, cancelled = _executor(), fines.submit(_draft())
        fines.cancel(cancelled, by=cancelled.issued_by)
        voided = fines.contest(fines.submit(_draft()), text="Not me.")
        fines.decide(voided, by=executor, decision="void", note="Right.")
        fines.contest(fines.submit(_draft()), text="Not me.")
        _draft()
        mail.outbox.clear()
        with _at(ENDED + timedelta(days=400)):
            assert fines.send_due_invoices() == fines.InvoiceRun(sent=0, failed=0, unreachable=0)
            for fine in Fine.objects.all():
                assert fines.invoice(fine) == "not due"
                with pytest.raises(fines.FineError, match="nothing to pay"):
                    fines.start_checkout(fine)
        assert not mail.outbox

    def it_stays_due_when_the_email_fails_and_never_stops_the_rest():
        broken, fine = _sent(), _sent()
        send = fines._email_member

        def _breaks(locked: Fine, *args: Any, **kwargs: Any) -> bool:
            if locked.pk == broken.pk:
                raise RuntimeError("boom")
            return send(locked, *args, **kwargs)

        with _at(ENDED), patch("billing.fines._email_member", side_effect=_breaks):
            assert fines.send_due_invoices() == fines.InvoiceRun(sent=1, failed=1, unreachable=0)
        assert Fine.objects.get(invoiced_at__isnull=False) == fine
        with (
            _at(ENDED),
            patch("core.email.send_mail", side_effect=OSError("down")),
            patch("core.email.EmailMultiAlternatives.send", side_effect=OSError("down")),
        ):
            assert fines.invoice(broken) == "failed"
        broken.refresh_from_db()
        assert broken.invoiced_at is None
        with _at(ENDED):
            assert fines.invoice(broken) == "sent"

    def it_skips_a_deleted_member_and_an_inactive_account():
        gone, locked_out = _sent(), _sent()
        delete_own_account(gone.member)
        User.objects.filter(pk=locked_out.member.user_id).update(is_active=False)
        mail.outbox.clear()
        with _at(ENDED):
            assert fines.send_due_invoices() == fines.InvoiceRun(sent=0, failed=0, unreachable=2)
        assert not mail.outbox and not Fine.objects.filter(invoiced_at__isnull=False).exists()

    def it_leaves_a_decision_standing_when_it_fails():
        executor, fine = _executor(), fines.contest(fines.submit(_draft()), text="Not me.")
        with patch("billing.fines._email_member", return_value=False):
            done = fines.decide(fine, by=executor, decision="uphold", note="Yes.")
        assert (done.status, done.invoiced_at, done.awaits_invoice()) == ("decided", None, True)
        assert fines.send_due_invoices().sent == 1

    def it_runs_hourly_and_fails_the_run_when_one_fails():
        assert (JOBS_BY_KEY["send_fine_invoices"].cadence, JOBS_BY_KEY["send_fine_invoices"].money_job) == (
            Cadence.HOURLY,
            False,
        )
        _sent()
        with _at(ENDED):
            with (
                patch("billing.fines._email_member", return_value=False),
                pytest.raises(CommandError, match="1 fine invoice"),
            ):
                call_command("send_fine_invoices", stdout=StringIO())
            out = StringIO()
            call_command("send_fine_invoices", stdout=out)
        assert "Sent 1 fine invoice(s)" in out.getvalue()


def describe_paying():
    def it_opens_checkout_for_the_amount_and_touches_no_tab_or_credit(fake):
        fine = _invoiced()
        assert fines.start_checkout(fine) == "https://checkout.stripe.com/cs_1"
        [asked] = fake.opened
        assert (asked["amount_cents"], asked["product_name"]) == (
            2000,
            f"Fine, Tier 1: Nuisance, {fine.guild.name}",
        )
        assert asked["metadata"] == {"kind": "fine", "fine_id": str(fine.pk)}
        assert asked["customer_email"] == fine.member.user.email
        assert asked["success_url"].endswith(f"/fines/{fine.pk}/return/")
        assert asked["cards_only"] is True
        assert not (TabEntry.objects.exists() or TabCharge.objects.exists() or Credit.objects.exists())

    def it_gives_a_second_window_the_same_checkout(fake):
        fine = _invoiced()
        assert fines.start_checkout(fine) == fines.start_checkout(fine)
        assert len(fake.opened) == 1

    @pytest.mark.parametrize("lost", ["expired", "gone"])
    def it_opens_a_new_checkout_once_the_last_one_is_over(fake, lost):
        fine = _invoiced()
        fines.start_checkout(fine)
        if lost == "gone":
            del fake.sessions["cs_1"]
        else:
            fake.sessions["cs_1"]["status"] = "expired"
        assert fines.start_checkout(fine) == "https://checkout.stripe.com/cs_2"
        assert fake.opened[0]["idempotency_key"] != fake.opened[1]["idempotency_key"]

    def it_never_opens_a_second_one_after_a_payment_stripe_already_took(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.pay("cs_1")  # its webhook is still on the way
        with pytest.raises(fines.FineError, match="already paid"):
            fines.start_checkout(fine)
        assert Fine.objects.get().is_paid and len(fake.opened) == 1
        assert _subjects() == ["Receipt for your fine"]
        with pytest.raises(fines.FineError, match="already paid"):
            fines.start_checkout(fine)

    def it_opens_nothing_new_while_a_payment_is_processing(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.process("cs_1")
        for _ in range(2):
            with pytest.raises(fines.FineError, match="still processing"):
                fines.start_checkout(fine)
        fine.refresh_from_db()
        assert (len(fake.opened), fine.stripe_session_id, fine.is_paid) == (1, "cs_1", False)
        handle_fine_checkout_completed(fake.pay("cs_1"))
        assert Fine.objects.get().is_paid

    def it_forgets_only_its_own_payment_that_failed(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        handle_fine_checkout_payment_failed({"data": {"object": {"id": "cs_1", "metadata": {"kind": "other"}}}})
        assert Fine.objects.get().stripe_session_id == "cs_1"
        handle_fine_checkout_payment_failed({"data": {"object": fake.sessions["cs_1"]}})
        assert Fine.objects.get().stripe_session_id == ""

    def it_records_the_payment_and_sends_one_receipt(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        event = fake.pay("cs_1")
        handle_fine_checkout_completed(event)
        handle_fine_checkout_completed(event)
        fine.refresh_from_db()
        assert (fine.paid_cents, fine.stripe_payment_id, fine.payment_label) == (2000, "pi_cs_1", "Paid")
        assert (fine.is_payable, fine.refund_state, fines.outcome_line(fine)) == (False, "none", "Your fine stands.")
        [email] = mail.outbox
        assert (email.to, email.subject) == ([fine.member.user.email], "Receipt for your fine")
        assert "You paid $20.00 for your fine on" in email.body
        assert fines.reconcile(fine) is True  # the return page, landing after the webhook
        assert not PaymentRefund.objects.exists()

    def it_alerts_billing_about_a_second_payment_and_one_with_no_fine(fake, caplog):
        _billing_admin()
        fine = _invoiced()
        fines.start_checkout(fine)
        handle_fine_checkout_completed(fake.pay("cs_1"))
        fake.create(amount_cents=2000, metadata={"kind": "fine", "fine_id": str(fine.pk)}, customer_email="a@b.c")
        mail.outbox.clear()
        handle_fine_checkout_completed(fake.pay("cs_2"))
        fine.refresh_from_db()
        assert (fine.stripe_payment_id, fine.paid_cents) == ("pi_cs_1", 2000)
        assert _subjects() == ["Orphaned fine payment needs a manual refund"]
        assert "already paid by another payment" in mail.outbox[0].body and "no fine to credit" in mail.outbox[0].body
        fake.sessions["cs_1"]["metadata"] = {"kind": "fine", "fine_id": "987654"}
        handle_fine_checkout_completed(fake.pay("cs_1"))
        assert "Fine 987654 no longer exists." in caplog.text

    def it_ignores_other_kinds_and_a_payment_not_made_yet(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        handle_fine_checkout_completed({"data": {"object": fake.sessions["cs_1"]}})
        handle_fine_checkout_completed({"data": {"object": {"metadata": {"kind": "late_cancel_fee"}}}})
        handle_fine_checkout_completed({"data": {"object": {}}})
        assert not Fine.objects.get().is_paid

    def it_asks_stripe_on_the_way_back_and_waits_when_it_does_not_know(fake):
        fine = _invoiced()
        assert fines.reconcile(fine) is False
        fines.start_checkout(fine)
        fine.refresh_from_db()
        assert fines.reconcile(fine) is False
        fake.down = True
        assert fines.reconcile(fine) is False
        fake.down = False
        fake.pay("cs_1")
        assert fines.reconcile(fine) is True
        assert Fine.objects.get().is_paid

    def it_refuses_to_send_what_a_card_cannot_be_charged():
        payee = _person("Pat Payee")
        fine = _draft(tier=3, parts_cost=D("0.40"), parts_payee=payee)
        with pytest.raises(fines.FineError, match=r"at least \$0.50"):
            fines.submit(fine)

    def it_gets_a_stripe_fee_record(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        handle_fine_checkout_completed(fake.pay("cs_1"))
        stripe_fees.add_missing_records()
        assert StripeFeeRecord.objects.filter(stripe_payment_intent_id="pi_cs_1").exists()
        assert list(stripe_fees.paid_sources()["fine"][0]) == [fine]


def describe_a_change_after_the_invoice():
    def it_is_the_deciders_with_reduce_or_void_only():
        executor, admin, fine = _executor(), _person("Ad Min", admin=True), _invoiced()
        with pytest.raises(fines.FineError, match="can't decide"):
            fines.decide(fine, by=admin, decision="void", note="Mine.")
        with pytest.raises(fines.FineError, match="already stands"):
            fines.decide(fine, by=executor, decision="uphold", note="Yes.")

    def it_closes_the_old_checkout_and_charges_the_new_amount(fake):
        executor, fine = _executor(), _invoiced()
        fines.start_checkout(fine)
        done = fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D(10))
        assert (done.status, done.decision, done.amount, done.decided_by) == ("decided", "reduce", 10, executor)
        assert _rows(done) == [("guild", "share", D(8)), ("admin", "share", D(2))]
        assert fake.sessions["cs_1"]["status"] == "expired"
        assert fines.start_checkout(fine) == "https://checkout.stripe.com/cs_2"
        assert fake.opened[1]["amount_cents"] == 1000
        [email] = mail.outbox
        assert email.subject == "Your fine was changed"
        assert "reduced from $20.00 to $10.00. You now owe $10.00." in email.body and "Why: Less." in email.body

    def it_can_be_reduced_again_then_voided(fake):
        executor, fine = _executor(), _invoiced()
        fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D(15))
        fines.decide(fine, by=executor, decision="reduce", note="Less still.", amount=D(5))
        done = fines.decide(fine, by=executor, decision="void", note="None.")
        assert (done.is_payable, done.payment_label, done.owed_cents) == (False, "", 0)
        assert _subjects() == ["Your fine was changed"] * 3
        assert "The invoice we sent you no longer applies." in mail.outbox[-1].body
        with pytest.raises(fines.FineError, match="nothing to pay"):
            fines.start_checkout(fine)
        with pytest.raises(fines.FineError, match="not waiting for a decision"):
            fines.decide(fine, by=executor, decision="void", note="Again.")

    def it_replaces_a_checkout_left_open_at_another_amount(fake):
        executor, fine = _executor(), _invoiced()
        fines.start_checkout(fine)
        fake.down = True
        fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D(10))
        fake.down = False
        assert fake.sessions["cs_1"]["status"] == "open"
        assert fines.start_checkout(fine) == "https://checkout.stripe.com/cs_2"
        assert fake.sessions["cs_1"]["status"] == "expired"

    def it_refuses_what_a_card_cannot_be_charged_unless_it_is_paid(fake):
        fine = _invoiced(tier=2, labor_hours=D(1), labor_payee=_person("Pat Fixer"))
        assert "Void it instead" in fines.reduction_problem(fine, D("0.49"))
        assert fines.reduction_problem(fine, D("0.50")) == ""
        fines.start_checkout(fine)
        handle_fine_checkout_completed(fake.pay("cs_1"))
        fine.refresh_from_db()
        assert fines.reduction_problem(fine, D("0.49")) == ""

    @pytest.mark.parametrize(
        ("decision", "amount", "back", "state"), [("reduce", D(60), 4000, "partial"), ("void", None, 10000, "full")]
    )
    def it_refunds_the_difference_when_it_was_paid(
        fake, django_capture_on_commit_callbacks, decision, amount, back, state
    ):
        executor, fine = _executor(), _hundred(fake)
        with django_capture_on_commit_callbacks(execute=True):
            done = fines.decide(fine, by=executor, decision=decision, note="The jig was shared.", amount=amount)
        assert fake.refunds == [("pi_cs_1", back)]
        refund = PaymentRefund.objects.get()
        assert (refund.fine, refund.source_object, refund.source_kind) == (fine, fine, "fine")
        assert (refund.status, refund.amount_cents, refund.initiated_by) == ("succeeded", back, executor.user)
        assert (done.refund_state, done.paid_cents, done.excess_cents) == (state, 10000, 0)
        assert list(PaymentRefund.objects.all().for_source(fine)) == [refund]
        assert "refund for" in str(refund)
        assert sorted(_subjects()) == sorted(["Your fine was changed", mail.outbox[1].subject])
        changed = next(m for m in mail.outbox if m.subject == "Your fine was changed")
        assert f"You already paid it, so ${back / 100:.2f} goes back to your card." in changed.body
        receipt = next(m for m in mail.outbox if m is not changed)
        assert f"${back / 100:.2f}" in receipt.body and "Fine, Tier 2: Labor" in receipt.body

    def it_refunds_a_payment_stripe_took_before_the_decision_landed(fake):
        executor, fine = _executor(), _invoiced()
        fines.start_checkout(fine)
        event = fake.pay("cs_1")
        done = fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D(5))
        assert (done.paid_cents, fake.refunds) == (2000, [("pi_cs_1", 1500)])
        assert _subjects() == ["Receipt for your fine", "Your fine was changed"]
        handle_fine_checkout_completed(event)
        assert len(fake.refunds) == 1

    @pytest.mark.parametrize(("decision", "back"), [("reduce", 1500), ("void", 2000)])
    def it_refunds_an_old_checkout_paid_after_the_change(fake, decision, back):
        executor, fine = _executor(), _invoiced()
        fines.start_checkout(fine)
        fake.down = True  # so the open page could not be closed
        fines.decide(fine, by=executor, decision=decision, note="Less.", amount=D(5) if decision == "reduce" else None)
        fake.down = False
        handle_fine_checkout_completed(fake.pay("cs_1"))
        fine.refresh_from_db()
        assert (fine.paid_cents, fine.excess_cents, fake.refunds) == (2000, 0, [("pi_cs_1", back)])

    @pytest.mark.parametrize(("decision", "back"), [("reduce", 1500), ("void", 2000)])
    def it_can_change_while_a_payment_is_processing_and_refunds_the_rest_when_it_lands(fake, decision, back):
        executor, fine = _executor(), _invoiced()
        fines.start_checkout(fine)
        fake.process("cs_1")
        done = fines.decide(
            fine, by=executor, decision=decision, note="Less.", amount=D(5) if decision == "reduce" else None
        )
        assert (done.decision, done.is_paid, done.stripe_session_id, fake.refunds) == (decision, False, "cs_1", [])
        with pytest.raises(fines.FineError):
            fines.start_checkout(fine)
        assert len(fake.opened) == 1
        handle_fine_checkout_completed(fake.pay("cs_1"))
        fine.refresh_from_db()
        assert (fine.paid_cents, fine.excess_cents, fake.refunds) == (2000, 0, [("pi_cs_1", back)])

    def it_keeps_a_refused_refund_for_retry_and_tells_billing(fake, django_capture_on_commit_callbacks):
        billing, executor, fine = _billing_admin(), _executor(), _hundred(fake)
        fake.refusing = True
        with django_capture_on_commit_callbacks(execute=True):
            done = fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D(60))
        assert (done.amount, done.refund_state, [r.amount_cents for r in done.failed_refunds]) == (60, "failed", [4000])
        alert = next(m for m in mail.outbox if m.to == [billing.user.email])
        assert "tab=payments&source=fine&status=failed&start=" in alert.body.replace("&amp;", "&")
        fake.refusing = False
        # A void now sends back only the rest: the refused $40 is still Retry's to send.
        done = fines.decide(fine, by=executor, decision="void", note="None.")
        assert (fake.refunds, done.refund_state) == ([("pi_cs_1", 6000)], "failed")
        refunds.retry_refund(done.failed_refunds[0])
        fine.refresh_from_db()
        assert (sum(cents for _pi, cents in fake.refunds), fine.refund_state) == (10000, "full")

    def it_does_not_send_back_what_a_dashboard_refund_already_did(fake):
        executor, fine = _executor(), _hundred(fake)
        handle_charge_refunded(
            {
                "data": {
                    "object": {
                        "payment_intent": "pi_cs_1",
                        "amount_refunded": 10000,
                        "refunds": {"data": [{"id": "re_dash", "amount": 10000, "status": "succeeded"}]},
                    }
                }
            }
        )
        fine.refresh_from_db()
        assert (fine.payment_label, fine.refund_state) == ("Refunded", "full")
        mail.outbox.clear()
        fines.decide(fine, by=executor, decision="void", note="None.")
        assert not fake.refunds
        assert "There is nothing more to pay." in mail.outbox[0].body

    def it_reads_failed_when_stripe_takes_a_refund_back_later(fake):
        executor, fine = _executor(), _hundred(fake)
        fines.decide(fine, by=executor, decision="void", note="None.")
        handle_refund_updated({"data": {"object": {"id": "re_1", "status": "failed", "failure_reason": "closed"}}})
        assert Fine.objects.get().refund_state == "failed"


def describe_the_database():
    @pytest.mark.parametrize(
        "stamps",
        [
            {"status": "contested", "invoiced_at": NOW},
            {"paid_at": NOW, "paid_cents": 2000, "stripe_payment_id": "pi_1"},
            {"invoiced_at": NOW, "paid_at": NOW, "paid_cents": 2000},
        ],
    )
    def it_refuses_an_invoice_on_a_contested_fine_and_a_payment_half_recorded(stamps):
        fine = _sent()
        with pytest.raises(IntegrityError), transaction.atomic():
            Fine.objects.filter(pk=fine.pk).update(**stamps)


def describe_what_part_1_left():
    def it_says_to_start_over_when_the_writer_can_no_longer_change_who_is_on_it():
        fine = _labor("1")
        Member.objects.filter(pk=fine.labor_payee_id).update(status=Member.Status.FORMER)
        with pytest.raises(fines.FineError, match="Change who did the work"):
            fines.submit(Fine.objects.get(pk=fine.pk))
        fine.issued_by.guild_staff_roles.all().delete()
        fine.source_of_authority = _person("Ad Min", admin=True)
        fine.save()
        with pytest.raises(fines.FineError, match="can no longer edit it, so delete it and write a new one"):
            fines.submit(Fine.objects.get(pk=fine.pk))

    def it_never_says_it_emailed_a_deleted_member():
        fine = fines.submit(_draft())
        delete_own_account(fine.member)
        mail.outbox.clear()
        assert fines.cancel(fine, by=fine.issued_by).told is False
        assert not mail.outbox
