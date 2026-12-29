"""Fines under real concurrency (#1676): one notice however many times it is sent, and a contest racing a decision.

SQLite takes no row locks, so these run in CI's ``postgres-only`` job on PostgreSQL.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest
from django.core import mail
from django.db import connection

from billing import fines
from billing.models import Fine
from tests.billing.fines_spec import _draft, _executor, _person

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]


def _at_once(*moves: Callable[[], object]) -> list[str]:
    """Run every move at the same moment on its own connection; each one's refusal, or "" when it went through."""
    gate = threading.Barrier(len(moves))
    said = [""] * len(moves)

    def _run(index: int, move: Callable[[], object]) -> None:
        try:
            gate.wait(timeout=20)
            move()
        except fines.FineError as error:
            said[index] = str(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=_run, args=pair) for pair in enumerate(moves)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return sorted(said)


def it_sends_one_notice_when_sent_twice_at_once():
    fine = _draft()
    said = _at_once(*(lambda: fines.submit(Fine.objects.get(pk=fine.pk)) for _ in range(2)))
    assert said == ["", "This fine was already sent."]
    assert (Fine.objects.get().status, len(mail.outbox)) == ("sent", 1)


def it_records_one_contest_and_one_decision():
    executor, fine = _executor(), _draft()
    fines.submit(fine)
    assert _at_once(*(lambda: fines.contest(fine, text="Not me.") for _ in range(2))) == [
        "",
        "You already contested this fine.",
    ]
    said = _at_once(
        lambda: fines.decide(fine, by=executor, decision="void", note="A"),
        lambda: fines.decide(fine, by=executor, decision="uphold", note="B"),
    )
    assert said == ["", "This fine is not waiting for a decision."]


def it_cancels_once_or_is_contested_and_never_both():
    executor, writer = _executor(), _person("Wri Ter")
    fine = _draft(issued_by=writer)
    fines.submit(fine)
    said = _at_once(lambda: fines.cancel(fine, by=writer), lambda: fines.contest(fine, text="Not me."))
    fine.refresh_from_db()
    refusals = {
        "cancelled": "This fine was cancelled. You owe nothing.",
        "contested": "The member contested this fine, so it can't be cancelled. It waits for a decision.",
    }
    assert said == ["", refusals[fine.status]]
    assert (fine.cancelled_at is None) is (fine.contested_at is not None)
    # Each side emails only for the move that went through: the notice, then one more.
    assert [message.to for message in mail.outbox[1:]] == [
        [(fine.member if fine.is_cancelled else executor).user.email]
    ]


def it_cancels_once_when_cancelled_twice_at_once():
    writer = _person("Wri Ter")
    fine = _draft(issued_by=writer)
    fines.submit(fine)
    said = _at_once(*(lambda: fines.cancel(fine, by=writer) for _ in range(2)))
    assert said == ["", "This fine was already cancelled."]
    assert len(mail.outbox) == 2


def it_never_deletes_a_fine_being_sent():
    fine = _draft()
    said = _at_once(
        lambda: fines.submit(Fine.objects.get(pk=fine.pk)), lambda: fines.delete_unsent(Fine.objects.get(pk=fine.pk))
    )
    assert said.count("") == 1
    assert Fine.objects.count() == len(mail.outbox)
