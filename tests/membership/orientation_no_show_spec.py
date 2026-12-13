"""BDD specs for marking a booked orientation as a no-show (#1680).

The model's transitions and the flag that offers Mark No-Show, the service that charges the
owner's late cancel fee and emails the member once, the undo that waives an unpaid fee
silently, and the sweep leaving a no-show alone. Member names are factory strings.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from billing.late_fees import pay_url
from billing.models import LateCancellationFee
from core.models import Notification, SiteActivity, SiteConfiguration
from membership import orientations
from membership.models import Member, OrientationBooking, OrientationError
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _site(*, enabled: bool = True) -> None:
    config = SiteConfiguration.load()
    config.late_cancel_fees_enabled = enabled
    config.save()


def _member(username: str) -> Member:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, email=f"{username}@example.com").member


def _actor(username: str = "ns_actor") -> User:
    return User.objects.create_user(username=username)


def _guild(fee_cents: int = 2500) -> Any:
    return GuildOrientationSettingsFactory(guild=GuildFactory(), is_enabled=True, late_cancel_fee_cents=fee_cents).guild


def _booking(
    guild: Any = None, *, hours: float = -2, member: Member | None = None, **kwargs: Any
) -> OrientationBooking:
    starts = timezone.now() + timedelta(hours=hours)
    slot = OrientationSlotFactory(guild=guild or _guild(), starts_at=starts, ends_at=starts + timedelta(hours=1))
    return OrientationBookingFactory(
        slot=slot,
        member=member or _member(f"ns_member_{slot.pk}"),
        status=kwargs.pop("status", OrientationBooking.Status.CONFIRMED),
        **kwargs,
    )


def _equipment_booking(fee_cents: int) -> OrientationBooking:
    tool = EquipmentFactory(name="Nsfixture Lathe", late_cancel_fee_cents=fee_cents)
    orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=tool)
    starts = timezone.now() - timedelta(hours=2)
    slot = OrientationSlotFactory(
        equipment_owned=True, orientation_type=orientation_type, starts_at=starts, ends_at=starts + timedelta(hours=1)
    )
    return OrientationBookingFactory(
        slot=slot, member=_member("ns_tool_member"), status=OrientationBooking.Status.CONFIRMED
    )


def _fees(booking: OrientationBooking) -> list[LateCancellationFee]:
    return list(LateCancellationFee.objects.filter(orientation_booking=booking))


def describe_can_mark_no_show():
    def it_is_offered_on_a_started_confirmed_booking_completed_or_not():
        assert _booking().can_mark_no_show is True
        assert _booking(is_completed=True).can_mark_no_show is True

    def it_is_offered_from_the_start_time_not_only_after_the_end():
        assert _booking(hours=-0.25).can_mark_no_show is True

    def it_is_not_offered_on_a_future_booking():
        assert _booking(hours=3).can_mark_no_show is False

    @pytest.mark.parametrize(
        "status",
        [
            OrientationBooking.Status.REQUESTED,
            OrientationBooking.Status.CANCELLED,
            OrientationBooking.Status.DECLINED,
            OrientationBooking.Status.NO_SHOW,
        ],
    )
    def it_is_not_offered_on_any_other_status(status: str):
        assert _booking(status=status).can_mark_no_show is False

    def it_is_not_offered_on_a_bill():
        assert _booking(billed_at=timezone.now(), bill_amount_cents=4000).can_mark_no_show is False

    def it_is_not_offered_on_a_booking_holding_an_uncharged_card():
        assert _booking(authorized_cents=2500, amount_paid_cents=0).can_mark_no_show is False


def describe_mark_no_show():
    def it_marks_a_free_booking_a_no_show_and_charges_the_guilds_fee():
        _site()
        booking = _booking(_guild(2500))
        fee = orientations.mark_no_show(booking, actor=_actor())
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW
        assert booking.is_completed is False
        assert fee is not None
        assert _fees(booking) == [fee]
        assert fee.status == LateCancellationFee.Status.UNPAID
        assert fee.amount_cents == 2500
        assert fee.member_id == booking.member_id

    def it_refuses_the_members_next_booking_until_the_fee_is_paid():
        _site()
        guild = _guild(2500)
        booking = _booking(guild)
        fee = orientations.mark_no_show(booking, actor=_actor())
        assert fee is not None
        starts = timezone.now() + timedelta(days=5)
        other = OrientationSlotFactory(
            guild=guild,
            orientation_type=OrientationTypeFactory(guild=guild, name="Nsfixture Second Type"),
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
        )
        with pytest.raises(OrientationError, match="late"):
            other.ensure_bookable_for(booking.member)
        fee.status = LateCancellationFee.Status.PAID
        fee.save(update_fields=["status"])
        other.ensure_bookable_for(booking.member)

    def it_charges_the_equipments_fee_on_an_equipment_owned_orientation():
        _site()
        booking = _equipment_booking(1200)
        fee = orientations.mark_no_show(booking, actor=_actor())
        assert fee is not None
        assert fee.amount_cents == 1200

    def it_charges_nothing_with_the_site_switch_off():
        _site(enabled=False)
        booking = _booking(_guild(2500))
        assert orientations.mark_no_show(booking, actor=_actor()) is None
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW
        assert _fees(booking) == []

    def it_charges_nothing_when_the_owners_fee_is_zero():
        _site()
        booking = _booking(_guild(0))
        assert orientations.mark_no_show(booking, actor=_actor()) is None
        assert _fees(booking) == []

    def it_still_charges_a_booking_the_guild_moved():
        _site()
        booking = _booking(_guild(2500), moved_by_guild_at=timezone.now() - timedelta(days=1))
        assert orientations.mark_no_show(booking, actor=_actor()) is not None

    def it_clears_a_completion_the_sweep_already_made_and_charges_the_fee():
        _site()
        booking = _booking(_guild(2500))
        assert orientations.auto_complete() == 1
        booking.refresh_from_db()
        assert booking.is_completed is True
        fee = orientations.mark_no_show(booking, actor=_actor())
        booking.refresh_from_db()
        assert booking.is_completed is False
        assert booking.status == OrientationBooking.Status.NO_SHOW
        assert fee is not None

    def it_charges_one_fee_and_sends_one_email_when_marked_twice():
        _site()
        booking = _booking(_guild(2500))
        orientations.mark_no_show(booking, actor=_actor())
        with pytest.raises(OrientationError, match="already marked as a no-show"):
            orientations.mark_no_show(booking, actor=_actor("ns_second"))
        assert len(_fees(booking)) == 1
        assert len(mail.outbox) == 1

    def it_refuses_a_booking_that_has_not_started():
        booking = _booking(hours=3)
        with pytest.raises(OrientationError, match="has started"):
            orientations.mark_no_show(booking, actor=_actor())
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert mail.outbox == []

    def it_logs_one_activity_row_naming_who_marked_it():
        actor = _actor()
        booking = _booking()
        orientations.mark_no_show(booking, actor=actor)
        rows = SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_NO_SHOW)
        assert [(row.actor_id, row.target_id) for row in rows] == [(actor.pk, booking.pk)]

    def it_emails_the_member_once_with_the_fee_and_its_pay_link():
        _site()
        booking = _booking(_guild(2500))
        fee = orientations.mark_no_show(booking, actor=_actor())
        assert fee is not None
        assert len(mail.outbox) == 1
        message = mail.outbox[0]
        assert message.to == [booking.member.primary_email]
        assert message.subject == f"You missed your orientation for {booking.guild.name}"
        assert "You were marked as missing your orientation" in message.body
        assert "$25.00 late cancellation fee" in message.body
        assert pay_url(fee) in message.body
        html = message.alternatives[0][0]
        assert "data-no-show-fee" in html
        assert pay_url(fee) in html

    def it_puts_a_bell_row_in_the_members_notifications():
        booking = _booking()
        orientations.mark_no_show(booking, actor=_actor())
        assert Notification.objects.filter(user=booking.member.user, title="Orientation missed").count() == 1

    def it_leaves_the_fee_line_out_of_the_email_with_no_fee():
        _site(enabled=False)
        booking = _booking(_guild(2500))
        orientations.mark_no_show(booking, actor=_actor())
        assert len(mail.outbox) == 1
        assert "late cancellation fee" not in mail.outbox[0].body
        assert "data-no-show-fee" not in mail.outbox[0].alternatives[0][0]

    def it_charges_nothing_again_after_an_undo_waived_the_fee():
        _site()
        booking = _booking(_guild(2500))
        orientations.mark_no_show(booking, actor=_actor())
        orientations.undo_no_show(booking, actor=_actor("ns_undo"))
        assert orientations.mark_no_show(booking, actor=_actor("ns_again")) is None
        assert [fee.status for fee in _fees(booking)] == [LateCancellationFee.Status.WAIVED]


def describe_undo_no_show():
    def it_returns_the_booking_to_confirmed_not_completed_and_waives_an_unpaid_fee_silently():
        _site()
        booking = _booking(_guild(2500))
        orientations.mark_no_show(booking, actor=_actor())
        mail.outbox.clear()
        undoer = _actor("ns_undoer")
        orientations.undo_no_show(booking, actor=undoer)
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.is_completed is False
        fee = _fees(booking)[0]
        assert fee.status == LateCancellationFee.Status.WAIVED
        assert fee.waived_by == undoer
        assert mail.outbox == []

    def it_leaves_a_paid_fee_paid():
        _site()
        booking = _booking(_guild(2500))
        fee = orientations.mark_no_show(booking, actor=_actor())
        assert fee is not None
        fee.status = LateCancellationFee.Status.PAID
        fee.save(update_fields=["status"])
        orientations.undo_no_show(booking, actor=_actor("ns_paid_undo"))
        fee.refresh_from_db()
        assert fee.status == LateCancellationFee.Status.PAID

    def it_undoes_a_no_show_that_charged_nothing():
        _site(enabled=False)
        booking = _booking()
        orientations.mark_no_show(booking, actor=_actor())
        orientations.undo_no_show(booking, actor=_actor("ns_free_undo"))
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED

    def it_refuses_a_booking_that_is_not_a_no_show():
        booking = _booking()
        with pytest.raises(OrientationError, match="isn't marked as a no-show"):
            orientations.undo_no_show(booking, actor=_actor())

    def it_refuses_when_the_member_booked_this_orientation_again():
        _site(enabled=False)
        booking = _booking()
        orientations.mark_no_show(booking, actor=_actor())
        starts = timezone.now() + timedelta(days=3)
        again = OrientationSlotFactory(
            guild=booking.guild,
            orientation_type=booking.orientation_type,
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
        )
        OrientationBookingFactory(slot=again, member=booking.member, status=OrientationBooking.Status.REQUESTED)
        with pytest.raises(OrientationError, match="booked this orientation again"):
            orientations.undo_no_show(booking, actor=_actor("ns_blocked"))
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW


def describe_auto_complete():
    def it_leaves_a_no_show_untouched_so_no_thank_you_or_welcome_goes_out():
        booking = _booking()
        orientations.mark_no_show(booking, actor=_actor())
        mail.outbox.clear()
        assert orientations.auto_complete() == 0
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW
        assert booking.is_completed is False
        assert mail.outbox == []
        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_COMPLETED).exists()
