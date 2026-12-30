"""A fine held for work under real concurrency (#1676, part 4): one hold, one outcome, and never a payment beside either.

SQLite takes no row locks, so these run in CI's ``postgres-only`` job on PostgreSQL.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.core import mail
from django.utils import timezone

from billing import fines
from billing.models import Fine
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fine_work_spec import _work_pk
from tests.billing.fines_race_spec import _at_once
from tests.billing.fines_spec import _draft

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]


def _invoiced() -> Fine:
    fine = fines.submit(_draft())
    Fine.objects.update(contest_deadline=fine.sent_at - timedelta(minutes=1))
    assert fines.invoice(fine) == "sent"
    mail.outbox.clear()
    return Fine.objects.get()


def _hold(fine: Fine) -> Any:
    due = timezone.localdate() + timedelta(days=7)
    return fines.hold(fine, by=fine.source_of_authority, kind="repair", covers=None, due_on=due, note="Sand it.")


def it_holds_once_and_marks_once():
    fine = _invoiced()
    assert _at_once(*(lambda: _hold(fine) for _ in range(2))) == ["", "This fine is already on hold for work."]
    said = _at_once(
        lambda: fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=True),
        lambda: fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=False),
    )
    assert said == ["", "No work on this fine is waiting to be marked."]


def it_never_leaves_an_open_checkout_on_a_held_fine():
    fine, fake = _invoiced(), FakeStripe()
    with fake.patched():
        said = _at_once(lambda: _hold(fine), lambda: fines.start_checkout(fine))
    fine.refresh_from_db()
    assert fine.is_held
    assert said in (["", ""], ["", "This fine is on hold, so there is nothing to pay now."])
    assert all(session["status"] == "expired" for session in fake.sessions.values())


def it_holds_or_sends_the_invoice_and_never_invoices_a_held_fine():
    fine = fines.submit(_draft())
    Fine.objects.update(contest_deadline=fine.sent_at - timedelta(minutes=1))
    _at_once(lambda: _hold(fine), lambda: fines.invoice(fine))
    fine.refresh_from_db()
    assert (fine.is_held, fine.invoiced_at) == (True, None)
