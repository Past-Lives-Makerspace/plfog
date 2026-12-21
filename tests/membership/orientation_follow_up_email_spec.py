"""BDD specs for each orientation's own follow-up email (#1813).

Subject and message each resolve on their own: the orientation's field when filled, else the
guild's Thank-you Email field, else the standard copy. The guild's switch alone decides whether
anything sends. The nightly sweep sends through :func:`orientations.send_thankyou_email`, the
same function Mark Oriented calls, and a bill stays silent.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from membership import orientations
from membership.models import OrientationBooking, OrientationType
from membership.orientation_copy import STANDARD_THANKYOU_BODY, standard_thankyou_subject
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

TYPE_SUBJECT = "Your drum kit next steps"
TYPE_BODY = "<p>Book the drum room from the guild page.</p>"
GUILD_SUBJECT = "Thanks from the guild"
GUILD_BODY = "<p>Here are the guild next steps.</p>"


def _guild_type(*, subject: str = "", body: str = "", guild_subject: str = "", guild_body: str = "", **settings: Any):
    guild = GuildFactory(name="Follow Guild")
    GuildOrientationSettingsFactory(
        guild=guild,
        is_enabled=True,
        thankyou_email_subject=guild_subject,
        thankyou_email_body=guild_body,
        **settings,
    )
    return OrientationTypeFactory(guild=guild, name="Drums", thankyou_subject=subject, thankyou_body=body)


def _equipment_type(*, subject: str = "", body: str = "") -> OrientationType:
    otype = OrientationTypeFactory(equipment_owned=True, name="Lathe")
    otype.thankyou_subject = subject
    otype.thankyou_body = body
    otype.save(update_fields=["thankyou_subject", "thankyou_body"])
    return otype


def _ended_booking(otype: OrientationType) -> OrientationBooking:
    starts = timezone.now() - timedelta(hours=3)
    kwargs: dict[str, Any] = {"orientation_type": otype, "starts_at": starts, "ends_at": starts + timedelta(hours=1)}
    if otype.is_equipment_owned:
        slot = OrientationSlotFactory(equipment_owned=True, **kwargs)
    else:
        slot = OrientationSlotFactory(guild=otype.guild, **kwargs)
    booking = OrientationBookingFactory(slot=slot)
    booking.confirm()
    return booking


def _sweep(otype: OrientationType) -> list[Any]:
    """Run the nightly sweep over one ended booking; return the follow-up emails it sent."""
    _ended_booking(otype)
    mail.outbox.clear()
    with patch("core.events.discord.post_embed", return_value=True):
        assert orientations.auto_complete() == 1
    return list(mail.outbox)


def describe_OrientationType_thankyou_email():
    def it_reads_back_empty_for_a_type_saved_without_them():
        otype = OrientationTypeFactory(guild=GuildFactory())
        otype.refresh_from_db()
        assert (otype.thankyou_subject, otype.thankyou_body) == ("", "")

    def it_falls_back_field_by_field():
        otype = _guild_type(subject=TYPE_SUBJECT, guild_body=GUILD_BODY)
        assert otype.thankyou_email() == (TYPE_SUBJECT, GUILD_BODY)

    def it_uses_the_type_copy_for_a_guild_with_no_settings_row():
        guild = GuildFactory(name="Bare Guild")
        otype = OrientationTypeFactory(guild=guild, name="Drums", thankyou_body=TYPE_BODY)
        assert otype.thankyou_email() == (standard_thankyou_subject("Bare Guild"), TYPE_BODY)

    def it_returns_none_when_the_guild_switched_it_off():
        otype = _guild_type(subject=TYPE_SUBJECT, body=TYPE_BODY, thankyou_email_enabled=False)
        assert otype.thankyou_email() is None


def describe_the_nightly_sweep():
    def it_sends_the_orientations_own_subject_and_message():
        sent = _sweep(
            _guild_type(subject=TYPE_SUBJECT, body=TYPE_BODY, guild_subject=GUILD_SUBJECT, guild_body=GUILD_BODY)
        )
        assert len(sent) == 1
        assert sent[0].subject == TYPE_SUBJECT
        assert "Book the drum room" in sent[0].body
        assert "guild next steps" not in sent[0].body

    def it_sends_its_own_subject_with_the_guilds_message():
        sent = _sweep(_guild_type(subject=TYPE_SUBJECT, guild_subject=GUILD_SUBJECT, guild_body=GUILD_BODY))
        assert sent[0].subject == TYPE_SUBJECT
        assert "Here are the guild next steps." in sent[0].body

    def it_sends_the_guilds_subject_with_its_own_message():
        sent = _sweep(_guild_type(body=TYPE_BODY, guild_subject=GUILD_SUBJECT, guild_body=GUILD_BODY))
        assert sent[0].subject == GUILD_SUBJECT
        assert "Book the drum room" in sent[0].body

    def it_sends_the_guilds_thankyou_when_both_are_blank():
        sent = _sweep(_guild_type(guild_subject=GUILD_SUBJECT, guild_body=GUILD_BODY))
        assert sent[0].subject == GUILD_SUBJECT
        assert "Here are the guild next steps." in sent[0].body

    def it_sends_the_standard_copy_when_the_guilds_is_blank_too():
        sent = _sweep(_guild_type())
        assert sent[0].subject == standard_thankyou_subject("Follow Guild")
        assert STANDARD_THANKYOU_BODY in sent[0].body

    def it_sends_nothing_when_the_guild_switched_it_off_even_with_the_fields_filled():
        assert _sweep(_guild_type(subject=TYPE_SUBJECT, body=TYPE_BODY, thankyou_email_enabled=False)) == []

    def it_sends_an_equipment_orientations_own_fields():
        sent = _sweep(_equipment_type(subject=TYPE_SUBJECT, body=TYPE_BODY))
        assert sent[0].subject == TYPE_SUBJECT
        assert "Book the drum room" in sent[0].body

    def it_sends_the_standard_copy_for_a_blank_equipment_orientation():
        otype = _equipment_type()
        sent = _sweep(otype)
        assert sent[0].subject == standard_thankyou_subject(otype.owner_name)
        assert STANDARD_THANKYOU_BODY in sent[0].body


def describe_send_thankyou_email():
    def it_sends_once_however_often_it_is_called():
        booking = _ended_booking(_guild_type(subject=TYPE_SUBJECT))
        booking.mark_completed()
        mail.outbox.clear()
        orientations.send_thankyou_email(booking)
        orientations.send_thankyou_email(booking)
        assert [m.subject for m in mail.outbox] == [TYPE_SUBJECT]

    def it_keeps_a_bill_silent():
        booking = _ended_booking(_guild_type(subject=TYPE_SUBJECT))
        OrientationBooking.objects.filter(pk=booking.pk).update(billed_at=timezone.now())
        booking.refresh_from_db()
        mail.outbox.clear()
        orientations.send_thankyou_email(booking)
        assert mail.outbox == []
