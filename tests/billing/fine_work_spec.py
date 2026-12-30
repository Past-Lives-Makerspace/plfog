"""BDD specs for work instead of paying a fine, and fines left unpaid (#1676, part 4): the hold, how it ends, the reminders."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.core import mail
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction

from billing import fines
from billing.models import Fine, FineRecompense
from billing.webhook_handlers import handle_fine_checkout_completed
from core.models import TransactionalEmailLog
from membership.models import Member
from tests.billing.fine_payments_spec import ENDED, FakeStripe, _at, _billing_admin, _invoiced, _subjects, fake  # noqa: F401
from tests.billing.fines_spec import NOW, _executor, _labor, _person, _rows, _sent

pytestmark = pytest.mark.django_db

D = Decimal
DUE = date(2027, 1, 15)
LATER = ENDED + timedelta(days=1)


def _hold(fine: Fine, *, at: Any = LATER, **agreed: Any) -> Fine:
    """The source of authority lets the member work it off; the fine as it reads after. The outbox is empty again."""
    values = {"kind": "repair", "covers": None, "due_on": DUE, "note": "Resurface the bench.", **agreed}
    by = values.pop("by", None) or fine.source_of_authority
    with _at(at):
        fines.hold(fine, by=by, **values)
    return Fine.objects.get(pk=fine.pk)


def _work_pk(fine: Fine) -> int:
    """The newest work on the fine, as its page names it; 0 for none."""
    work = Fine.objects.get(pk=fine.pk).recompense
    return 0 if work is None else work.pk


def _mark(fine: Fine, *, done: bool, at: Any = LATER, by: Member | None = None) -> Fine:
    mail.outbox.clear()
    with _at(at):
        fines.mark_work(fine, by=by or fine.source_of_authority, work_pk=_work_pk(fine), done=done)
    return Fine.objects.get(pk=fine.pk)


def _pay(fine: Fine, fake: FakeStripe) -> None:  # noqa: F811
    fines.start_checkout(fine)
    handle_fine_checkout_completed(fake.pay("cs_1"))


def _hundred(**fields: Any) -> Fine:
    """An invoiced $100 fine for two hours of labor."""
    return _invoiced(tier=2, labor_hours=D(2), labor_payee=_person("Pat Fixer"), **fields)


def describe_approving_work():
    def it_holds_an_invoiced_fine_and_tells_the_member():
        fine = _hold(_invoiced())
        assert (fine.is_held, fine.is_payable, fine.invoiced_at, fine.status) == (True, False, None, "sent")
        assert (fine.outcome_label, fine.payment_label) == ("On hold for repair", "")
        [email] = mail.outbox
        assert (email.to, email.subject) == ([fine.member.user.email], "Your fine is on hold")
        for body in (email.body, email.alternatives[0][0]):
            assert "Friday, January 15" in body and "Resurface the bench." in body
            assert "When it" in body and "you owe nothing." in body

    def it_sends_no_invoice_for_a_held_fine_whatever_the_clock_says():
        fine = _hold(_sent(), at=NOW)
        with _at(ENDED + timedelta(days=60)):
            assert fines.invoice(fine) == "not due"
            assert fines.send_due_invoices().sent == 0
            assert not Fine.objects.awaiting_invoice(ENDED + timedelta(days=60)).exists()
        assert _subjects()[-1] == "Your fine is on hold"

    def it_closes_the_open_checkout_so_a_held_fine_cannot_be_paid(fake: FakeStripe):  # noqa: F811
        fine = _invoiced()
        fines.start_checkout(fine)
        held = _hold(fine)
        assert fake.sessions["cs_1"]["status"] == "expired"
        with pytest.raises(fines.FineError, match="on hold"):
            fines.start_checkout(held)
        assert len(fake.opened) == 1

    def it_changes_nothing_when_stripe_cannot_close_the_checkout(fake: FakeStripe):  # noqa: F811
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.down = True
        with pytest.raises(fines.FineError, match="couldn't reach Stripe"):
            _hold(fine)
        fine.refresh_from_db()
        assert (fine.is_payable, fine.recompenses.count(), mail.outbox) == (True, 0, [])

    def it_refuses_while_a_payment_is_on_its_way(fake: FakeStripe):  # noqa: F811
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.process("cs_1")
        with pytest.raises(fines.FineError, match="payment for this fine is on its way"):
            _hold(fine)
        assert not FineRecompense.objects.exists()

    def it_records_a_payment_stripe_already_took_instead(fake: FakeStripe):  # noqa: F811
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.pay("cs_1")
        with pytest.raises(fines.FineError, match="just paid"):
            _hold(fine)
        fine.refresh_from_db()
        assert (fine.is_paid, fine.recompenses.count(), _subjects()) == (True, 0, ["Receipt for your fine"])

    def it_leaves_the_48_hours_to_contest_open_and_the_contest_waits_for_its_decision():
        executor, fine = _executor(), _hold(_sent(), at=NOW)
        assert fine.contest_open(ENDED - timedelta(seconds=1))
        with _at(NOW):
            fine = fines.contest(fine, text="Not me.")
            assert fine.outcome_label == "Contested"
            with pytest.raises(fines.FineError, match="waits for a decision"):
                fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=True)
        mail.outbox.clear()
        with _at(LATER):
            fines.decide(fine, by=executor, decision="uphold", note="It was you.")
        fine.refresh_from_db()
        assert (fine.is_held, fine.invoiced_at) == (True, None)
        [email] = mail.outbox
        assert "Your fine stands. It stays on hold while you do the work you agreed on." in email.body

    def it_can_be_reduced_or_voided_while_it_is_held():
        executor, fine = _executor(), _hold(_hundred(), covers=D(60))
        mail.outbox.clear()
        with _at(LATER):
            fine = fines.decide(fine, by=executor, decision="reduce", note="Too much.", amount=D(50))
        assert (fine.is_held, fine.is_payable, fine.amount) == (True, False, 50)
        assert "You don't have to pay anything while it is on hold." in mail.outbox[0].body
        assert fines.work_line(fine, fine.recompense) == "When it's done, you owe nothing."
        with _at(LATER):
            fine = fines.decide(fine, by=executor, decision="void", note="Never mind.")
        assert (fine.is_held, fine.owed_cents, fine.outcome_label) == (False, 0, "Voided")
        with pytest.raises(fines.FineError, match="No work on this fine"):
            fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=True)

    def it_can_still_be_cancelled_in_its_48_hours():
        fine = _hold(_sent(), at=NOW)
        with _at(NOW):
            fine = fines.cancel(fine, by=fine.issued_by)
        assert (fine.is_held, fine.outcome_label) == (False, "Cancelled")

    @pytest.mark.parametrize(
        ("fields", "says"),
        [
            ({"status": "draft", "sent_at": None}, "notice has not gone out"),
            ({"status": "contested"}, "waits for a decision first"),
            ({"decision": "void"}, "Nothing is owed"),
            ({"status": "cancelled"}, "Nothing is owed"),
            ({"paid_at": NOW}, "already paid"),
        ],
    )
    def it_is_for_a_sent_fine_nobody_contested_or_paid(fields, says):
        fine = _sent()
        for name, value in fields.items():
            setattr(fine, name, value)
        assert says in fines.hold_problem(fine)

    def it_refuses_a_second_hold_and_the_database_does_too():
        fine = _hold(_sent(), at=NOW)
        with pytest.raises(fines.FineError, match="already on hold"):
            _hold(fine)
        with pytest.raises(IntegrityError), transaction.atomic():
            FineRecompense.objects.create(
                fine=fine, kind="other", due_on=DUE, note="x", approved_by=fine.issued_by, approved_at=NOW
            )

    @pytest.mark.parametrize(
        ("covers", "says"),
        [
            ("0", "Say how much"),
            ("-1", "Say how much"),
            ("5.005", "whole cents"),
            ("20", "That is all of it"),
            ("21", "That is all of it"),
            ("19.51", r"less than \$0.50"),
        ],
    )
    def it_covers_all_of_it_or_leaves_enough_to_charge(covers, says):
        with pytest.raises(fines.FineError, match=says):
            _hold(_sent(), at=NOW, covers=D(covers))

    def it_refuses_a_day_gone_by_and_takes_today():
        fine = _sent()
        with pytest.raises(fines.FineError, match="today or a later day"):
            _hold(fine, at=NOW, due_on=date(2026, 12, 27))
        assert _hold(fine, at=NOW, due_on=date(2026, 12, 28)).is_held


def describe_who_approves_and_marks_it():
    def it_is_the_source_of_authority_and_not_another_admin():
        admin, fine = _person("Ada Admin", admin=True), _sent()
        assert list(fines.judges(fine)) == [fine.source_of_authority]
        with pytest.raises(fines.FineError, match="Only the source of authority can approve"):
            _hold(fine, at=NOW, by=admin)
        held = _hold(fine, at=NOW)
        with pytest.raises(fines.FineError, match="Only the source of authority can mark"):
            _mark(held, done=True, by=admin)

    @pytest.mark.parametrize("gone", ["left", "no email", "fined", "no longer an officer"])
    def it_is_the_admins_when_that_person_cannot_be_reached_or_is_fined(gone):
        admin, fine = _person("Ada Admin", admin=True), _sent()
        authority = fine.source_of_authority
        if gone == "left":
            Member.objects.filter(pk=authority.pk).update(status=Member.Status.FORMER)
        elif gone == "no longer an officer":
            authority.guild_staff_roles.all().delete()
        elif gone == "no email":
            type(authority.user).objects.filter(pk=authority.user.pk).update(email="")
        else:
            Fine.objects.filter(pk=fine.pk).update(source_of_authority=fine.member)
        fine = Fine.objects.get(pk=fine.pk)
        assert list(fines.judges(fine)) == [admin]
        if gone != "fined":
            with pytest.raises(fines.FineError, match="Only the source of authority can approve"):
                _hold(fine, at=NOW, by=authority)


def describe_marking_it():
    def it_owes_nothing_once_work_covering_all_of_it_is_done():
        fine = _mark(_hold(_invoiced()), done=True)
        assert (fine.is_held, fine.is_worked_off, fine.owed_cents) == (False, True, 0)
        with _at(LATER):
            assert not fine.can_change
        assert (fine.outcome_label, fine.payment_label, fine.amount) == ("Settled by repair", "", 20)
        [email] = mail.outbox
        assert email.subject == "The work on your fine was marked"
        assert "The work you agreed on is done. You owe nothing." in email.body
        with _at(ENDED + timedelta(days=90)):
            assert fines.send_due_invoices().sent == 0
        assert fines.outcome_line(fine) == "Your fine stands."

    def it_ends_a_fine_worked_off_inside_its_48_hours():
        fine = _mark(_hold(_sent(), at=NOW, kind="other"), done=True, at=NOW)
        assert fine.outcome_label == "Settled by other work"
        with _at(NOW):
            assert not fine.contest_open()
            with pytest.raises(fines.FineError, match="settled this fine"):
                fines.contest(fine, text="Not me.")
            with pytest.raises(fines.FineError, match="settled this fine"):
                fines.cancel(fine, by=fine.issued_by)
        assert "settled this fine" in fines.hold_problem(fine)

    def it_takes_part_off_every_line_and_invoices_the_rest_again():
        fine = _mark(_hold(_hundred(), covers=D("33.33")), done=True)
        assert (fine.amount, fine.original_amount, fine.came_down, fine.decision) == (D("66.67"), 100, True, "")
        assert _rows(fine) == [
            ("member", "labor", D("46.67")),
            ("guild", "share", D("10.00")),
            ("admin", "share", D("10.00")),
        ]
        assert (fine.invoiced_at, fine.is_payable, fine.recompense.covers) == (LATER, True, D("33.33"))
        assert _subjects() == ["The work on your fine was marked", "Invoice for your $66.67 fine"]
        assert "$33.33 came off your fine. You owe $66.67." in mail.outbox[0].body
        assert "The work you agreed on is done, so $33.33 came off it." in mail.outbox[1].body
        assert "2 hours of labor" not in mail.outbox[1].body  # how the original amount added up

    def it_stands_in_full_and_is_invoiced_when_the_work_is_not_good_enough():
        fine = _mark(_hold(_hundred(), covers=D(40)), done=False)
        with _at(LATER):
            assert (fine.amount, fine.is_payable, fine.payment_label) == (100, True, "Unpaid")
        assert _subjects() == ["The work on your fine was marked", "Invoice for your $100.00 fine"]
        assert "not good enough. You owe $100.00." in mail.outbox[0].body
        assert "not good enough, so it stands." in mail.outbox[1].body

    def it_waits_for_the_48_hours_before_it_invoices_what_is_left():
        fine = _mark(_hold(_sent(), at=NOW), done=False, at=NOW)
        assert (fine.invoiced_at, fine.contest_open(NOW), _subjects()) == (
            None,
            True,
            ["The work on your fine was marked"],
        )
        with _at(ENDED):
            assert fines.send_due_invoices().sent == 1

    def it_settles_it_when_a_reduction_left_no_more_than_the_work_covers():
        executor, fine = _executor(), _hold(_hundred(), covers=D(40))
        with _at(LATER):
            fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=D("40.25"))
        fine = _mark(fine, done=True)
        assert (fine.is_worked_off, fine.owed_cents, fine.recompense.covers) == (True, 0, None)

    def it_is_marked_once():
        fine = _mark(_hold(_invoiced()), done=False)
        with pytest.raises(fines.FineError, match="No work on this fine is waiting"):
            _mark(fine, done=True)
        with pytest.raises(fines.FineError, match="No work on this fine is waiting"):
            _mark(_invoiced(), done=True)

    def it_never_marks_work_agreed_on_since_the_page_was_opened():
        fine = _hold(_invoiced())
        stale = _work_pk(fine)
        fine = _hold(_mark(fine, done=False), kind="other")
        with _at(LATER), pytest.raises(fines.FineError, match="Other work was agreed on since"):
            fines.mark_work(fine, by=fine.source_of_authority, work_pk=stale, done=True)
        fine.refresh_from_db()
        assert (fine.is_held, fine.is_worked_off) == (True, False)

    def it_can_be_approved_again_and_each_time_is_kept_and_invoiced():
        fine = _mark(_hold(_invoiced()), done=False)
        fine = _mark(_hold(fine, kind="other"), done=False)
        assert [work.kind for work in fine.recompenses.all()] == ["other", "repair"]
        assert _subjects()[-1] == "Invoice for your $20.00 fine"
        assert "Not good enough" in str(fine.recompense)

    def it_leaves_the_fine_due_when_the_new_invoice_does_not_go_out():
        fine = _hold(_invoiced())
        with patch("billing.fines._email_member", return_value=False):
            fine = _mark(fine, done=False)
        assert fine.awaits_invoice(LATER)

    def it_pays_the_rest_like_any_fine(fake: FakeStripe):  # noqa: F811
        fine = _mark(_hold(_hundred(), covers=D(40)), done=True)
        _pay(fine, fake)
        fine.refresh_from_db()
        assert (fine.paid_cents, fine.payment_label, fine.is_worked_off) == (6000, "Paid", False)
        assert fines.work_line(fine, fine.recompense).endswith("so $40.00 came off your fine.")
        assert fines.hold_problem(fine) == "This fine is already paid."

    def it_must_be_signed():
        fine = _hold(_sent(), at=NOW)
        with pytest.raises(IntegrityError), transaction.atomic():
            FineRecompense.objects.filter(fine=fine).update(outcome="done")


def describe_what_it_says_later():
    @pytest.mark.parametrize("done", [True, False])
    def it_states_no_amount_on_a_fine_voided_since(done):
        fine = _mark(_hold(_hundred(), covers=D(40)), done=done)
        with _at(LATER):
            fine = fines.decide(fine, by=_executor(), decision="void", note="Never mind.")
        assert "owe" not in fines.work_line(fine, fine.recompense)

    @pytest.mark.parametrize("move", ["contest", "cancel"])
    def it_states_no_amount_on_a_fine_contested_or_cancelled_since(move):
        fine = _mark(_hold(_sent(), at=NOW), done=False, at=NOW)
        assert fines.work_line(fine, fine.recompense).endswith("You owe $20.00.")
        with _at(NOW):
            fine = fines.contest(fine, text="Not me.") if move == "contest" else fines.cancel(fine, by=fine.issued_by)
        assert "owe" not in fines.work_line(fine, fine.recompense)


def describe_a_payment_that_lands_anyway():
    """The page was closed before the hold, so this should never happen; the money is recorded all the same."""

    def _lands(fine: Fine) -> Fine:
        mail.outbox.clear()
        assert fines.mark_paid(fine, payment_intent="pi_late", session_id="cs_late", amount_total=2000) == "paid"
        return Fine.objects.get(pk=fine.pk)

    def _alert(to: Member) -> str:
        [email] = [message for message in mail.outbox if message.to == [to.user.email]]
        assert email.subject == "A fine was paid while it could not be"
        return email.body

    def it_pays_a_held_fine_and_ends_the_hold(fake: FakeStripe):  # noqa: F811
        admin, fine = _billing_admin(), _lands(_hold(_invoiced()))
        assert (fine.is_held, fine.payment_label, fine.paid_cents, fake.refunds) == (False, "Paid", 2000, [])
        assert fine.invoiced_at is not None
        assert "the hold is over" in _alert(admin)
        assert "Receipt for your fine" in _subjects()

    def it_sends_all_of_it_back_on_a_fine_worked_off(fake: FakeStripe):  # noqa: F811
        admin, fine = _billing_admin(), _lands(_mark(_hold(_invoiced()), done=True))
        assert fake.refunds == [("pi_late", 2000)]
        assert (fine.payment_label, fine.owed_cents, fine.due_back_cents) == ("Refunded", 0, 0)
        assert "going back to their card" in _alert(admin)
        [receipt] = [message for message in mail.outbox if message.subject == "Receipt for your fine"]
        assert "after this fine was worked off, so $20.00 goes back to your card." in receipt.body

    def it_says_when_stripe_refused_that_refund(fake: FakeStripe):  # noqa: F811
        admin, fake.refusing = _billing_admin(), True
        fine = _lands(_mark(_hold(_invoiced()), done=True))
        assert fine.due_back_cents == 2000
        assert any("Stripe refused the refund" in email.body for email in mail.outbox if admin.user.email in email.to)

    def it_records_the_payment_even_when_the_alert_fails(fake: FakeStripe):  # noqa: F811
        with patch("core.events.senders.emit_flat_email", side_effect=RuntimeError("No.")):
            assert _lands(_hold(_invoiced())).is_paid

    def it_goes_back_when_the_fine_was_voided_while_held(fake: FakeStripe):  # noqa: F811
        admin, fine = _billing_admin(), _hold(_invoiced())
        with _at(LATER):
            fines.decide(fine, by=_executor(), decision="void", note="No.")
        assert _lands(fine).is_paid
        assert fake.refunds == [("pi_late", 2000)]
        assert not [email for email in mail.outbox if email.to == [admin.user.email]]  # as any voided fine


def describe_late_work():
    def _late(at: Any = NOW + timedelta(days=30)) -> fines.ReminderRun:
        with _at(at):
            return fines.tell_overdue_work()

    def it_tells_the_source_of_authority_once_after_the_day_and_changes_nothing():
        fine = _hold(_invoiced())
        mail.outbox.clear()
        assert _late(NOW + timedelta(days=17)) == fines.ReminderRun(sent=0, failed=0)  # January 14
        assert [_late().sent, _late().sent] == [1, 0]
        [email] = mail.outbox
        assert email.to == [fine.source_of_authority.user.email]
        assert "Is the work on" in email.subject and "Resurface the bench." in email.body
        fine.refresh_from_db()
        assert (fine.is_held, fine.recompense.is_open) == (True, True)

    def it_says_nothing_once_marked_voided_or_while_contested():
        executor = _executor()
        _mark(_hold(_invoiced()), done=True)
        voided = _hold(_invoiced())
        contested = _hold(_sent(), at=NOW)
        with _at(NOW):
            fines.contest(contested, text="Not me.")
        with _at(LATER):
            fines.decide(voided, by=executor, decision="void", note="No.")
        mail.outbox.clear()
        assert (_late(), mail.outbox) == (fines.ReminderRun(sent=0, failed=0), [])

    def it_waits_without_failing_when_nobody_who_marks_it_has_an_email():
        fine = _hold(_invoiced())
        Member.objects.filter(pk=fine.source_of_authority_id).update(status=Member.Status.FORMER)
        assert _late() == fines.ReminderRun(sent=0, failed=0)
        _person("Ada Admin", admin=True)
        assert _late().sent == 1

    def it_tries_again_when_the_email_does_not_go_out():
        fine = _hold(_invoiced())
        with patch("billing.fines._tell", return_value=False):
            assert _late() == fines.ReminderRun(sent=0, failed=1)
        assert Fine.objects.get(pk=fine.pk).recompense.overdue_told_at is None
        assert _late().sent == 1


def describe_unpaid_for_30_days():
    THIRTY = ENDED + timedelta(days=30)

    def _flag(at: Any = THIRTY) -> fines.ReminderRun:
        with _at(at):
            return fines.flag_unpaid_fines()

    def it_emails_the_admins_once_and_reads_so_from_the_30th_day():
        admin, fine = _person("Ada Admin", admin=True), _invoiced()
        assert _flag(THIRTY - timedelta(seconds=1)).sent == 0
        with _at(THIRTY - timedelta(seconds=1)):
            assert fine.payment_label == "Unpaid"
        assert [_flag().sent, _flag(THIRTY + timedelta(days=9)).sent] == [1, 0]
        [email] = mail.outbox
        assert (email.to, "unpaid after 30 days" in email.subject) == ([admin.user.email], True)
        assert "Wednesday, December 30" in email.body
        fine.refresh_from_db()
        with _at(THIRTY):
            assert (fine.payment_label, fine.is_payable) == ("Unpaid over 30 days", True)
        fine.member.refresh_from_db()
        assert fine.member.status == Member.Status.ACTIVE  # nobody is suspended

    def it_starts_again_and_tells_them_again_for_an_invoice_sent_after_a_hold():
        _person("Ada Admin", admin=True)
        fine = _invoiced()
        assert _flag().sent == 1
        fine = _hold(fine, at=THIRTY, due_on=THIRTY.date())
        assert fine.unpaid_flagged_at is None
        _mark(fine, done=False, at=THIRTY)
        mail.outbox.clear()
        assert _flag(THIRTY + timedelta(days=29)).sent == 0
        assert [_flag(THIRTY + timedelta(days=30)).sent, _flag(THIRTY + timedelta(days=31)).sent] == [1, 0]
        assert len(mail.outbox) == 1

    def it_waits_without_failing_the_job_until_an_admin_has_an_email():
        admin, fine = _person("Ada Admin", admin=True), _invoiced()
        type(admin.user).objects.filter(pk=admin.user.pk).update(email="")
        with _at(THIRTY):
            call_command("send_fine_invoices", stdout=StringIO())
        assert Fine.objects.get(pk=fine.pk).unpaid_flagged_at is None
        type(admin.user).objects.filter(pk=admin.user.pk).update(email="ada@example.com")
        assert _flag() == fines.ReminderRun(sent=1, failed=0)

    def it_never_goes_to_the_admin_it_fines():
        other, fined = _person("Ada Admin", admin=True), _person("Finn Fined", admin=True)
        _invoiced(member=fined)
        _flag()
        assert [email.to for email in mail.outbox] == [[other.user.email]]

    @pytest.mark.parametrize("ended", ["paid", "held", "worked off", "voided"])
    def it_leaves_alone_one_that_is_not_waiting_for_a_payment(ended, fake: FakeStripe):  # noqa: F811
        _person("Ada Admin", admin=True)
        executor, fine = _executor(), _invoiced()
        if ended == "paid":
            _pay(fine, fake)
        elif ended == "voided":
            fines.decide(fine, by=executor, decision="void", note="No.")
        else:
            held = _hold(fine)
            if ended == "worked off":
                _mark(held, done=True)
        mail.outbox.clear()
        assert (_flag(), mail.outbox) == (fines.ReminderRun(sent=0, failed=0), [])

    def it_reads_the_fine_again_under_its_lock():
        _person("Ada Admin", admin=True)
        fine = _invoiced()

        def _paid_meanwhile(stale: Fine) -> Fine:
            Fine.objects.filter(pk=stale.pk).update(unpaid_flagged_at=NOW)
            return Fine.objects.get(pk=stale.pk)

        with patch("billing.fines._locked", side_effect=_paid_meanwhile):
            assert _flag() == fines.ReminderRun(sent=0, failed=0)
        assert Fine.objects.get(pk=fine.pk).unpaid_flagged_at == NOW


def describe_the_hourly_job():
    def it_does_all_three_and_says_so():
        _person("Ada Admin", admin=True)
        _hold(_invoiced())
        _invoiced()
        out = StringIO()
        with _at(ENDED + timedelta(days=30)):
            call_command("send_fine_invoices", stdout=out)
        assert "Told 1 person(s) that work on a fine is late; flagged 1 unpaid fine(s)." in out.getvalue()

    def it_goes_on_past_one_that_fails_and_fails_the_run():
        _person("Ada Admin", admin=True)
        first, second = _invoiced(), _invoiced()
        real = fines._flag_unpaid

        def _breaks(fine: Fine) -> bool | None:
            if fine.pk == first.pk:
                raise stripe.APIConnectionError("Anything.")
            return real(fine)

        with patch("billing.fines._flag_unpaid", side_effect=_breaks), _at(ENDED + timedelta(days=30)):
            with pytest.raises(CommandError, match="1 fine invoice"):
                call_command("send_fine_invoices", stdout=StringIO())
        second.refresh_from_db()
        assert second.unpaid_flagged_at is not None


def describe_an_unpaid_fine_closing_its_guild():
    def it_runs_from_the_invoice_until_it_is_paid_held_or_voided(fake: FakeStripe):  # noqa: F811
        fine = _sent()
        member, guild = fine.member, fine.guild_id
        assert fines.unpaid_fine_for(member, guild) is None
        with _at(ENDED):
            fines.invoice(fine)
        assert fines.unpaid_fine_for(member, guild) == fine
        assert fines.unpaid_fine_for(fine.issued_by, guild) is None
        held = _hold(fine)
        assert fines.unpaid_fine_for(member, guild) is None
        fine = _mark(held, done=False)
        assert fines.unpaid_fine_for(member, guild) == fine
        _pay(fine, fake)
        assert fines.unpaid_fine_for(member, guild) is None

    def it_names_the_oldest_from_each_guild_and_never_one_with_no_guild():
        fined = _person("Finn Fined")
        first = _invoiced(member=fined)
        _invoiced(member=fined, guild=first.guild)
        other = _invoiced(member=fined)
        _invoiced(member=fined, guild=None, issued_by=_person("Ada Admin", admin=True))
        assert fines.unpaid_fines_of(fined) == [first, other]
        assert fines.unpaid_fine_for(fined, None) is None


def it_logs_each_email_it_sends():
    _mark(_hold(_labor_sent()), done=True)
    kinds = set(TransactionalEmailLog.objects.values_list("trigger_kind", flat=True))
    assert {"billing.fine_work_approved", "billing.fine_work_marked"} <= kinds


def _labor_sent() -> Fine:
    with _at(NOW):
        return fines.submit(_labor())
