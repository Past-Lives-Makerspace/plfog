"""Two people taking one Location and time at once, through any two of the three forms (#1952, part 2).

Needs PostgreSQL: SQLite writes no FOR UPDATE, so CI's postgres-only job runs it (STANDARDS.md 8). Each save is
held open after its check found the Location free; without the floor's lock both would pass.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection

from classes.factories import READY_DESCRIPTION, UserFactory
from classes.models import ClassOffering
from membership import equipment as equipment_service
from membership.models import CommunityEvent, EquipmentError, EquipmentReservation, Member
from membership.services import room_clashes
from membership.services.room_clashes import RoomTakenError
from tests.membership.factories import LocationFactory, MembershipPlanFactory
from classes.spec.room_uses import a_class, a_room, an_event, at

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def floor():
    """Two Locations on one floor: each racer takes its own, so only the shared lock can order them."""
    studio, gallery = LocationFactory(name="Visual Arts"), LocationFactory(name="Gallery")
    studio.shares_space_with.add(gallery)
    return studio, gallery


def _admin() -> Member:
    member = User.objects.create_user(username="pepper", email="pepper@example.com", password="x").member
    member.status = Member.Status.ACTIVE
    member.fog_role = Member.FogRole.ADMIN
    member.save()
    member.sync_user_permissions()
    return member


def _publish_a_class(area) -> Callable[[], Any]:
    offering = a_class(area, at(18), at(20), status=ClassOffering.Status.DRAFT, description=READY_DESCRIPTION)
    actor = UserFactory()
    return lambda: ClassOffering.objects.get(pk=offering.pk).publish(actor)


def _approve_a_class(area) -> Callable[[], Any]:
    offering = a_class(area, at(18), at(20), status=ClassOffering.Status.PENDING, description=READY_DESCRIPTION)
    actor = UserFactory()
    return lambda: ClassOffering.objects.get(pk=offering.pk).approve(actor)


def _move_an_event(area) -> Callable[[], Any]:
    event = an_event(area, at(8), at(10))

    def move() -> None:
        moved = CommunityEvent.objects.get(pk=event.pk)
        moved.starts_at, moved.ends_at = at(18), at(20)
        moved.save_in_room()

    return move


def _reserve_a_room(area) -> Callable[[], Any]:
    room, member = a_room(area, name=f"Room in {area}"), _admin()
    return lambda: equipment_service.reserve(room, member, at(18), 120)


def _holding(area) -> int:
    live = ClassOffering.objects.filter(status=ClassOffering.Status.PUBLISHED).count()
    moved = CommunityEvent.objects.filter(starts_at=at(18)).count()
    return live + moved + EquipmentReservation.objects.count()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_move_an_event, _move_an_event),
        (_move_an_event, _publish_a_class),
        (_move_an_event, _reserve_a_room),
        (_publish_a_class, _reserve_a_room),
        (_publish_a_class, _approve_a_class),
        (_approve_a_class, _approve_a_class),
    ],
)
def it_lets_one_take_the_location_and_tells_the_other(floor, first, second):
    MembershipPlanFactory()
    studio, gallery = floor
    saves = [first(studio), second(gallery)]
    start = threading.Barrier(len(saves))
    outcomes: list[str] = []
    real_reader = room_clashes.activities_in

    def slow_reader(*args: Any, **kwargs: Any) -> Any:
        found = real_reader(*args, **kwargs)
        if connection.in_atomic_block:
            time.sleep(0.3)
        return found

    def racer(save: Callable[[], Any]) -> None:
        try:
            start.wait()
            save()
            outcomes.append("saved")
        except (RoomTakenError, EquipmentError) as refusal:
            outcomes.append("taken" if "is taken from 6:00 PM to 8:00 PM" in str(refusal) else str(refusal))
        except Exception as error:  # a deadlock, say: named in the assertion, not lost in the thread
            outcomes.append(repr(error))
        finally:
            connection.close()

    with (
        patch.object(room_clashes, "activities_in", slow_reader),
        patch("membership.equipment._notify_confirmed"),
        patch("membership.equipment._notify_managers"),
    ):
        threads = [threading.Thread(target=racer, args=(save,)) for save in saves]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    assert sorted(outcomes) == ["saved", "taken"]
    assert _holding(studio) == 1


def it_locks_the_floor_before_the_member_and_the_item(floor):
    from django.test.utils import CaptureQueriesContext

    MembershipPlanFactory()
    studio, _gallery = floor
    room, member = a_room(studio), _admin()
    with (
        patch("membership.equipment._notify_confirmed"),
        patch("membership.equipment._notify_managers"),
        CaptureQueriesContext(connection) as queries,
    ):
        equipment_service.reserve(room, member, at(18), 60, use_dollars=True)
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR NO KEY UPDATE" in q["sql"]]
    tables = [sql.split(' FROM "')[1].split('"')[0] for sql in locks]
    assert tables[0] == "membership_location"
    assert tables.index("membership_member") < tables.index("membership_equipment")
