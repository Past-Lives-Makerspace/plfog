"""Reading a row that somebody is changing while the read waits for its lock (#1895).

PostgreSQL finds no row at all when a row it joined was swapped for another during the wait, so these locks join
nothing. Each spec commits the change only once the other side is seen waiting, so it never passes by luck.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.utils import timezone

from airtable_sync.management.commands.airtable_pull import Command
from membership import orientations
from membership.models import Member, OrientationBooking
from tests.membership.factories import (
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
)

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]


def _change_while_waiting(change: Callable[[], Any], act: Callable[[], Any]) -> Any:
    """Commit ``change`` only once ``act``, in its own connection, is blocked on a row it locked.

    So ``act`` always reads its row through PostgreSQL's re-check after a lock wait, never by luck.

    Returns:
        What ``act`` returned; whatever it raised is raised here.
    """
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["result"] = act()
        except BaseException as error:  # raised again below; a thread's exception is otherwise lost
            outcome["error"] = error
        finally:
            connection.close()

    waiter = threading.Thread(target=run)
    with transaction.atomic():
        change()
        waiter.start()
        deadline = time.monotonic() + 20
        while not _someone_waits_on_us():
            assert waiter.is_alive() and time.monotonic() < deadline, f"It never waited: {outcome}"
            time.sleep(0.02)
    waiter.join(timeout=40)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _someone_waits_on_us() -> bool:
    # pg_locks, not pg_stat_activity: that view is read once and kept for the whole transaction.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )
        return bool(cursor.fetchone()[0])


@pytest.mark.parametrize("linked", [True, False])
def it_pulls_into_the_person_whose_plan_an_admin_was_changing(linked):
    """The pull used to skip them, or make a second person when they had no Airtable record yet."""
    old, new = MembershipPlanFactory(name="Old"), MembershipPlanFactory(name="New")
    email = "wait@example.com"
    member = MemberFactory(
        _pre_signup_email=email, membership_plan=old, airtable_record_id="recWAIT" if linked else None
    )
    results = {"created": 0, "updated": 0, "skipped": 0}
    pulled = {"full_legal_name": "Pulled Name", "_pre_signup_email": email, "status": "active"}

    _change_while_waiting(
        lambda: Member.objects.filter(pk=member.pk).update(membership_plan=new),
        lambda: Command()._upsert_member(Member, "recWAIT", pulled, new, False, results, at_record_ids={"recWAIT"}),
    )

    assert results == {"created": 0, "updated": 1, "skipped": 0}
    [found] = Member.objects.filter(_pre_signup_email=email)
    assert (found.pk, found.full_legal_name, found.membership_plan) == (member.pk, "Pulled Name", new)


def it_marks_a_no_show_on_a_booking_whose_time_was_changing():
    """Every answer to a booking reads it under this lock: a no-show, a confirm or a move used to be an error page."""
    MembershipPlanFactory()
    actor = User.objects.create_user(username="lw_actor", email="lw_actor@example.com")
    past = {"starts_at": timezone.now() - timedelta(hours=3), "ends_at": timezone.now() - timedelta(hours=2)}
    booking = OrientationBookingFactory(slot=OrientationSlotFactory(**past))
    booking.confirm()
    other = OrientationSlotFactory(guild=booking.guild, orientation_type=booking.orientation_type, **past)

    _change_while_waiting(
        lambda: OrientationBooking.objects.filter(pk=booking.pk).update(slot=other),
        lambda: orientations.mark_no_show(OrientationBooking.objects.get(pk=booking.pk), actor=actor),
    )

    booking.refresh_from_db()
    assert (booking.status, booking.slot) == (OrientationBooking.Status.NO_SHOW, other)
