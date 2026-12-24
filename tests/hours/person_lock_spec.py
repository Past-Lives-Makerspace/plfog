"""Every booking path takes the person lock before it checks (#1300, part 2), on PostgreSQL.

The lock is ``hours.follow.lock_person``: ``FOR NO KEY UPDATE`` on the person's member row, the one
lock every tour booking, every orientation booking (request, checkout hold, open window, move,
staff add) and every save of their hours shares, so a tour and an orientation racing for one
person cannot both land. SQLite writes no ``FOR UPDATE``, so these run on PostgreSQL only.
"""

from __future__ import annotations

import threading
import time as clock
from collections.abc import Callable
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import hours.models as hours_models
from hours.follow import lock_person
from membership import equipment as equipment_service
from membership import orientations
from membership.models import (
    EquipmentReservation,
    Member,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
    OrientationType,
)
from membership.orientation_pricing import PRICE_CHANGED_MESSAGE
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationAvailabilityBlockFactory,
    OrientationAvailabilityFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)
from tests.tours.conftest import make_guide
from tests.tours.factories import TourBookingFactory, TourHoursFactory
from tours import availability
from tours.booking import TourUnavailableError, Visitor, book_tour
from tours.models import TourBooking

# Committed setup: a factory saving a person's hours takes their lock inside the test's own
# transaction otherwise, and the path under test would find it already held and send nothing.
pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]

SESSION = {"id": "cs_lock_1", "url": "https://checkout.stripe.example/cs_lock_1"}


def _day() -> date:
    return timezone.localdate() + timedelta(days=5)


def _at(hour: int, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime.combine(_day(), time(hour, minute)))


def _slot(orienter: Member, hour: int = 10, **fields: Any) -> OrientationSlot:
    guild = fields.pop("guild", None) or GuildFactory(guild_lead=orienter)
    return OrientationSlotFactory(
        guild=guild, orienter=orienter, starts_at=_at(hour), ends_at=_at(hour + 1), seats=2, **fields
    )


def _visitor() -> Visitor:
    return Visitor(name="Sam Rivera", email="sam@example.com", phone="5035550100", party_size=1)


def _sql(action: Callable[[], object]) -> list[str]:
    with CaptureQueriesContext(connection) as queries:
        action()
    return [query["sql"] for query in queries.captured_queries]


def _locked_before(sql: list[str], person: Member, statement: str) -> None:
    """The person's member row is locked FOR NO KEY UPDATE before the first ``statement``."""
    lock = next(
        index
        for index, text in enumerate(sql)
        if "FOR NO KEY UPDATE" in text and '"membership_member"' in text and str(person.pk) in text
    )
    first = next(index for index, text in enumerate(sql) if statement in text)
    assert lock < first


def describe_the_lock_order():
    def it_locks_the_guide_before_reading_their_orientations_and_booking_a_tour():
        guide = make_guide()
        TourHoursFactory(guide=guide, weekday=_day().weekday(), start_time=time(10), end_time=time(11))
        sql = _sql(lambda: book_tour(guide=guide, starts_at=_at(10), visitor=_visitor()))
        _locked_before(sql, guide, 'INSERT INTO "tours_tourbooking"')
        # The time is read once to find whose it is, then again under that guide's lock.
        reads = [index for index, text in enumerate(sql) if '"membership_orientationslot"' in text]
        assert len(reads) == 2
        _locked_before(sql[reads[0] + 1 :], guide, '"membership_orientationslot"')

    def it_locks_the_orientor_before_a_request_and_a_staff_add():
        orientor = MemberFactory()
        slot = _slot(orientor)
        sql = _sql(lambda: orientations.request_orientation(slot, MemberFactory()))
        _locked_before(sql, orientor, 'INSERT INTO "membership_orientationbooking"')
        sql = _sql(lambda: orientations.request_orientation(slot, MemberFactory(), by_staff=True))
        _locked_before(sql, orientor, 'INSERT INTO "membership_orientationbooking"')

    @patch("billing.stripe_utils.create_checkout_session", return_value=SESSION)
    def it_locks_the_orientor_before_a_checkout_holds_the_seat(_create: Any):
        orientor = MemberFactory()
        settings_obj = GuildOrientationSettingsFactory(guild=GuildFactory(guild_lead=orientor), is_enabled=True)
        paid = OrientationTypeFactory(guild=settings_obj.guild, price_cents=2500)
        slot = _slot(orientor, guild=settings_obj.guild, orientation_type=paid)
        sql = _sql(lambda: orientations.start_orientation_checkout(slot, MemberFactory()))
        _locked_before(sql, orientor, 'INSERT INTO "membership_orientationbooking"')
        assert OrientationBooking.objects.get(slot=slot).status == OrientationBooking.Status.PENDING_PAYMENT

    def it_locks_the_orientor_before_carving_an_open_window():
        orientor = MemberFactory()
        window = OrientationAvailabilityBlockFactory(orienter=orientor, starts_at=_at(9), ends_at=_at(12))
        kind = OrientationTypeFactory(guild=window.guild)
        sql = _sql(
            lambda: orientations.request_block_orientation(window, MemberFactory(), _at(10), orientation_type=kind)
        )
        _locked_before(sql, orientor, 'INSERT INTO "membership_orientationslot"')

    def it_locks_the_orientor_before_a_move_lands():
        orientor = MemberFactory()
        booking = OrientationBookingFactory(slot=_slot(orientor), status=OrientationBooking.Status.CONFIRMED)
        sql = _sql(lambda: orientations.move_orientation(booking, _at(14), actor=None))
        _locked_before(sql, orientor, 'INSERT INTO "membership_orientationslot"')


def _race(hold: Callable[[], None], book: Callable[[], None]) -> None:
    """Run ``hold`` in a thread inside a transaction that keeps the person lock a moment, then ``book`` here."""
    held = threading.Event()

    def holder() -> None:
        try:
            with transaction.atomic():
                hold()
                held.set()
                # Without the lock, the booking below would not wait and would not see this one.
                clock.sleep(0.5)
        finally:
            connection.close()

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        book()
    finally:
        thread.join()


def describe_a_tour_and_an_orientation_racing_for_one_person():
    def it_lets_only_the_first_land_when_the_orientation_is_first():
        guide = make_guide()
        TourHoursFactory(guide=guide, weekday=_day().weekday(), start_time=time(10), end_time=time(11))
        slot = _slot(guide)

        def hold() -> None:
            lock_person(guide.pk)
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)

        def book() -> None:
            with pytest.raises(TourUnavailableError):
                book_tour(guide=guide, starts_at=_at(10), visitor=_visitor())

        _race(hold, book)

    def it_lets_only_the_first_land_when_the_tour_is_first():
        guide = make_guide()
        slot = _slot(guide)

        def hold() -> None:
            lock_person(guide.pk)
            TourBookingFactory(guide=guide, starts_at=_at(10), ends_at=_at(11))

        def book() -> None:
            with pytest.raises(OrientationError):
                orientations.request_orientation(slot, MemberFactory())

        _race(hold, book)
        assert not OrientationBooking.objects.filter(slot=slot).exists()


def _both(first: Callable[[], object], second: Callable[[], object], *, slow: list[tuple[Any, str]]) -> list[object]:
    """Run both at the same moment, each in its own thread and connection, and return what each gave or raised.

    ``slow`` names each step that waits after it answers (a lock, or the read of who is new), so the two
    always overlap there: a missing lock or a wrong order fails here every time, not now and then.
    """
    ready = threading.Barrier(2)
    results: list[object] = [None, None]

    def slowly(real: Callable[..., Any]) -> Callable[..., Any]:
        def then_wait(*args: Any, **kwargs: Any) -> Any:
            result = real(*args, **kwargs)
            clock.sleep(0.3)
            return result

        return then_wait

    def run(index: int, action: Callable[[], object]) -> None:
        try:
            ready.wait(5)
            results[index] = action()
        except Exception as exc:
            results[index] = exc
        finally:
            connection.close()

    with ExitStack() as patches:
        for owner, name in slow:
            patches.enter_context(patch.object(owner, name, slowly(getattr(owner, name))))
        threads = [threading.Thread(target=run, args=pair) for pair in enumerate((first, second))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
    return results


def _new_member_type(name: str, guild: Any = None, **fields: Any) -> OrientationType:
    settings_obj = GuildOrientationSettingsFactory(guild=guild or GuildFactory(), allow_custom_requests=True)
    return OrientationTypeFactory(
        guild=settings_obj.guild, name=name, price_cents=5000, first_discount_percent=50, **fields
    )


def describe_the_booking_members_lock():
    def it_locks_both_people_lowest_first_before_a_booking_whichever_is_the_orientor():
        lower, higher = MemberFactory(), MemberFactory()
        assert lower.pk < higher.pk
        for orientor, member in ((lower, higher), (higher, lower)):
            slot = _slot(orientor)
            sql = _sql(lambda: orientations.request_orientation(slot, member))
            locks = [text for text in sql if "FOR NO KEY UPDATE" in text and '"membership_member"' in text]
            assert [str(person.pk) in text for person, text in zip((lower, higher), locks, strict=True)] == [True, True]
            _locked_before(sql, member, 'INSERT INTO "membership_orientationbooking"')

    def it_locks_the_member_before_carving_an_open_window():
        member = MemberFactory()
        window = OrientationAvailabilityBlockFactory(starts_at=_at(9), ends_at=_at(12))
        kind = OrientationTypeFactory(guild=window.guild)
        sql = _sql(lambda: orientations.request_block_orientation(window, member, _at(10), orientation_type=kind))
        _locked_before(sql, member, 'INSERT INTO "membership_orientationslot"')

    def it_takes_one_lock_when_a_person_books_their_own_time():
        person = MemberFactory()
        sql = _sql(lambda: orientations.request_orientation(_slot(person), person))
        assert len([text for text in sql if "FOR NO KEY UPDATE" in text]) == 1


def describe_two_first_orientations_booked_at_once():
    @pytest.mark.parametrize("shown", [True, False])
    @patch("billing.stripe_utils.create_checkout_session", return_value=SESSION)
    def it_gives_the_discount_to_only_one_of_them(_create: Any, shown: bool):
        """Two tabs on two orientations: the second waits, sees the first, and is refused or pays the regular price."""
        lathe = _new_member_type("Lathe")
        mill = _new_member_type("Mill", lathe.guild)
        slots = [_slot(MemberFactory(), guild=lathe.guild, orientation_type=kind) for kind in (lathe, mill)]
        for slot in slots:
            slot.guild.staff_memberships.create(member=slot.orienter, role="orienter")
        member = MemberFactory()
        quote = lathe.price_at(None, member).quote if shown else ""

        def book(slot: OrientationSlot) -> Callable[[], object]:
            return lambda: orientations.start_orientation_checkout(slot, member, quote=quote)

        results = _both(book(slots[0]), book(slots[1]), slow=[(Member, "first_discount_type_ids")])
        kinds = sorted(OrientationBooking.objects.filter(member=member).values_list("discount_kind", flat=True))
        if shown:
            assert kinds == ["first"]
            assert [str(result) for result in results if isinstance(result, Exception)] == [PRICE_CHANGED_MESSAGE]
        else:
            assert kinds == ["", "first"]

    @patch("billing.stripe_utils.create_checkout_session", return_value=SESSION)
    def it_gives_it_to_only_one_of_a_custom_time_and_an_open_window(_create: Any):
        lathe = _new_member_type("Lathe")
        mill = _new_member_type("Mill", lathe.guild)
        window = OrientationAvailabilityBlockFactory(guild=lathe.guild, starts_at=_at(9), ends_at=_at(12))
        member = MemberFactory()
        quote = lathe.price_at(None, member).quote
        results = _both(
            lambda: orientations.start_custom_orientation_checkout(
                lathe.guild, member, _at(14), orientation_type=lathe, quote=quote
            ),
            lambda: orientations.start_block_orientation_checkout(
                window, member, _at(10), orientation_type=mill, quote=quote
            ),
            slow=[(Member, "first_discount_type_ids")],
        )
        assert [booking.discount_kind for booking in OrientationBooking.objects.all()] == ["first"]
        assert [str(result) for result in results if isinstance(result, Exception)] == [PRICE_CHANGED_MESSAGE]
        # The refused one leaves no time of its own behind.
        assert OrientationSlot.objects.count() == 1


def describe_two_people_orienting_each_other():
    def it_books_both_and_never_deadlocks():
        one, two = MemberFactory(), MemberFactory()
        by_one, by_two = _slot(one, hour=10), _slot(two, hour=14)
        results = _both(
            lambda: orientations.request_orientation(by_one, two),
            lambda: orientations.request_orientation(by_two, one),
            slow=[(orientations, "lock_person")],
        )
        assert [type(result) for result in results] == [OrientationBooking, OrientationBooking]


def describe_an_orientation_and_a_reservation_on_one_tool_at_once():
    def it_never_deadlocks_when_the_reservation_reads_the_members_credit():
        member = MemberFactory(status=Member.Status.ACTIVE)
        tool = EquipmentFactory()
        EquipmentHoursFactory(equipment=tool, weekday=_day().weekday(), start_time=time(8), end_time=time(20))
        orientor = MemberFactory()
        slot = _slot(orientor)
        slot.orientation_type.uses_equipment.add(tool)

        def reserve() -> object:
            clock.sleep(0.1)  # the orientation holds the member, and has not reached the tool
            return equipment_service.reserve(tool, member, _at(16), 60, use_dollars=True)

        results = _both(
            lambda: orientations.request_orientation(slot, member), reserve, slow=[(orientations, "_lock_people")]
        )
        assert [type(result) for result in results] == [OrientationBooking, EquipmentReservation]


def _tour_hours(guide: Member, *, seats: int = 6) -> None:
    TourHoursFactory(guide=guide, weekday=_day().weekday(), start_time=time(10), end_time=time(11), seats=seats)


def _two_guides_the_higher_picked_first(*, seats: int = 6) -> tuple[Member, Member]:
    """Two guides at 10:00, the lower pk busier so visitors get the higher, whose tour has ``seats``."""
    lower, higher = make_guide(), make_guide()
    assert lower.pk < higher.pk
    _tour_hours(lower)
    _tour_hours(higher, seats=seats)
    TourBookingFactory(guide=lower, starts_at=_at(10) + timedelta(days=1), ends_at=_at(11) + timedelta(days=1))
    return lower, higher


def describe_a_tour_and_an_orientation_that_each_hold_two_people():
    def it_hands_off_past_a_guide_too_small_while_the_next_one_books_with_them():
        lower, higher = _two_guides_the_higher_picked_first(seats=1)
        asked = make_guide()
        request = TourBookingFactory(
            guide=asked, starts_at=_at(10), ends_at=_at(11), party_size=3, status=TourBooking.Status.PENDING
        )
        slot = _slot(higher, hour=14)

        def hand_off() -> Member:
            with transaction.atomic():
                tour = availability.hand_off_tour(request, now=timezone.now())
                assert tour is not None
                return tour.guide

        results = _both(
            hand_off,
            lambda: orientations.request_orientation(slot, lower),
            slow=[(availability, "lock_person"), (orientations, "lock_person")],
        )
        assert results[0] == lower
        assert isinstance(results[1], OrientationBooking)

    def it_books_the_next_guide_when_the_first_is_taken_while_it_waits():
        """The visitor's guide gets an orientation meanwhile; the next one is booking with that same guide."""
        lower, higher = _two_guides_the_higher_picked_first()
        busy, later = _slot(higher, hour=10), _slot(higher, hour=14)
        results: list[object] = []

        def orientation() -> None:
            clock.sleep(0.3)  # the tour picked the higher guide and waits for them; this takes the lower first
            try:
                results.append(orientations.request_orientation(later, lower))
            except Exception as exc:
                results.append(exc)
            finally:
                connection.close()

        def hold() -> None:
            lock_person(higher.pk)
            OrientationBookingFactory(slot=busy, status=OrientationBooking.Status.REQUESTED)

        waiting = threading.Thread(target=orientation)

        def book() -> None:
            waiting.start()
            results.append(book_tour(guide=None, starts_at=_at(10), visitor=_visitor()).guide)

        _race(hold, book)
        waiting.join(20)
        assert lower in results
        assert [type(result) for result in results if result != lower] == [OrientationBooking]


def describe_an_hours_row_changing_its_person():
    def it_never_deadlocks_with_the_two_of_them_booking():
        lower, higher = MemberFactory(), MemberFactory()
        slot = _slot(higher, hour=14)
        rule = OrientationAvailabilityFactory(guild=slot.guild, orienter=higher)

        def hand_over() -> str:
            with transaction.atomic():
                rule.orienter = lower
                rule.save()
            return "saved"

        results = _both(
            hand_over,
            lambda: orientations.request_orientation(slot, lower),
            slow=[(hours_models, "lock_person"), (orientations, "lock_person")],
        )
        assert results[0] == "saved" and isinstance(results[1], OrientationBooking)
        rule.refresh_from_db()
        assert rule.hours.member == lower
        assert not higher.hours.exists()
