"""BDD specs for the orientation orchestration service (emails, iCal, activity, notifications)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import PropertyMock, patch
from urllib.parse import urlsplit

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.core import mail, signing
from django.urls import reverse
from django.utils import timezone

from core.events import discord as discord_module
from core.events.discord import build_embed_payload
from core.models import EventDelivery, Notification, SiteActivity
from membership import orientations
from membership.models import GuildStaffMembership, OrientationBooking, OrientationError, OrientationSlot
from tests.membership.factories import (
    EquipmentReservationFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildOrientationSettingsFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationAvailabilityFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

_GUILD_HOOK = "https://discord.com/api/webhooks/900/orientation-guild"


def _guild_member(guild: object, username: str) -> object:
    """An active member with a linked User who has joined ``guild`` (a welcome recipient)."""
    member = _member_with_user(username)
    GuildMembershipFactory(guild=guild, member=member)
    return member


def _guild_url(guild: object) -> str:
    return orientations._absolute_url(reverse("hub_guild_detail", args=[guild.slug]))


pytestmark = pytest.mark.django_db


def _member_with_user(username: str) -> object:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, email=f"{username}@example.com").member


def _enabled_guild_with_lead(username: str = "svc_lead") -> tuple[object, object]:
    lead = _member_with_user(username)
    guild = GuildFactory(guild_lead=lead)
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
    return guild, lead


def _ics_bytes(message: object) -> bytes:
    return message.attachments[0].get_content().encode()


def describe_build_ics():
    def it_builds_a_tentative_request_vevent():
        booking = OrientationBookingFactory()
        ics = orientations.build_ics(booking, method="REQUEST", status="TENTATIVE")
        assert b"BEGIN:VEVENT" in ics
        assert b"STATUS:TENTATIVE" in ics
        assert b"METHOD:REQUEST" in ics
        assert booking.guild.name.encode() in ics

    def it_marks_a_cancellation():
        booking = OrientationBookingFactory()
        ics = orientations.build_ics(booking, method="CANCEL", status="CANCELLED")
        assert b"STATUS:CANCELLED" in ics
        assert b"METHOD:CANCEL" in ics

    def it_includes_the_location_when_set():
        slot = OrientationSlotFactory(location="Front desk")
        booking = OrientationBookingFactory(slot=slot)
        assert b"LOCATION" in orientations.build_ics(booking, method="REQUEST", status="CONFIRMED")

    def it_is_an_invitation_from_the_sending_address_to_the_member(settings):
        settings.DEFAULT_FROM_EMAIL = "Past Lives <hello@pastlives.space>"
        booking = OrientationBookingFactory(member=MemberFactory(preferred_name="Wren"))
        ics = orientations.build_ics(booking, method="REQUEST", status="CONFIRMED").decode().replace("\r\n ", "")
        assert 'ORGANIZER;CN="Past Lives Makerspace":mailto:hello@pastlives.space' in ics
        assert f"ATTENDEE;CN=Wren;ROLE=REQ-PARTICIPANT;RSVP=FALSE:mailto:{booking.member.primary_email}" in ics


def describe_request_orientation():
    def it_creates_a_requested_booking_and_emails_member_and_lead():
        guild, lead = _enabled_guild_with_lead()
        member = _member_with_user("svc_member")
        slot = OrientationSlotFactory(guild=guild, enabled_settings=False)

        booking = orientations.request_orientation(slot, member, note="hi")

        assert booking.status == OrientationBooking.Status.REQUESTED
        recipients = {m.to[0] for m in mail.outbox}
        assert recipients == {member.primary_email, lead.primary_email}
        member_email = next(m for m in mail.outbox if m.to == [member.primary_email])
        assert b"BEGIN:VCALENDAR" in _ics_bytes(member_email)
        assert member_email.attachments[0].get_param("method") == "REQUEST"
        assert "Answering the calendar\ninvite changes nothing." in member_email.body
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_REQUESTED).exists()
        assert Notification.objects.filter(user=lead.user, trigger="orientation_requested").exists()

    def it_sends_a_shared_slot_request_to_every_orientor_and_not_the_rest_of_the_team():
        # #1127: the Orientors act on a request; the lead, co-leads, secretaries and
        # treasurers are not copied on it.
        guild, lead = _enabled_guild_with_lead("svc_lead_staff")
        orientors = []
        for name in ("svc_orientor_a", "svc_orientor_b"):
            orientor = _member_with_user(name)
            GuildStaffMembershipFactory(guild=guild, member=orientor, role=GuildStaffMembership.Role.ORIENTER)
            orientors.append(orientor)
        others = []
        for name, role in (
            ("svc_colead", GuildStaffMembership.Role.CO_LEAD),
            ("svc_secretary", GuildStaffMembership.Role.SECRETARY),
            ("svc_treasurer", GuildStaffMembership.Role.TREASURER),
        ):
            staff = _member_with_user(name)
            GuildStaffMembershipFactory(guild=guild, member=staff, role=role)
            others.append(staff)
        member = _member_with_user("svc_member_staff")
        slot = OrientationSlotFactory(guild=guild, enabled_settings=False)

        orientations.request_orientation(slot, member, note="hi")

        requests = [m for m in mail.outbox if m.subject.startswith("New orientation request")]
        assert sorted(addr for m in requests for addr in m.to) == sorted(o.primary_email for o in orientors)
        notified = set(Notification.objects.filter(trigger="orientation_requested").values_list("user_id", flat=True))
        assert notified == {o.user_id for o in orientors}
        assert lead.user_id not in notified

    def it_skips_the_lead_email_when_the_guild_has_no_lead():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        member = _member_with_user("svc_solo")
        slot = OrientationSlotFactory(guild=guild, enabled_settings=False)

        orientations.request_orientation(slot, member)

        assert [m.to for m in mail.outbox] == [[member.primary_email]]

    def it_sends_a_personal_slot_request_to_that_orientor_alone():
        # #1127: the Orientor the member booked gets the email and the bell; the lead and
        # the guild's other Orientors do not.
        guild, lead = _enabled_guild_with_lead("o7_lead")
        orienter = _member_with_user("o7_orienter")
        GuildStaffMembershipFactory(guild=guild, member=orienter, role=GuildStaffMembership.Role.ORIENTER)
        other = _member_with_user("o7_other")
        GuildStaffMembershipFactory(guild=guild, member=other, role=GuildStaffMembership.Role.ORIENTER)
        member = _member_with_user("o7_member")
        slot = OrientationSlotFactory(guild=guild, orienter=orienter, enabled_settings=False)

        orientations.request_orientation(slot, member)

        requests = [m for m in mail.outbox if m.subject.startswith("New orientation request")]
        assert [m.to for m in requests] == [[orienter.primary_email]]
        notified = set(Notification.objects.filter(trigger="orientation_requested").values_list("user_id", flat=True))
        assert notified == {orienter.user_id}

    def it_credits_the_actual_runner_who_confirms_not_the_lead():
        # Decision 7: confirm passes the acting staffer as oriented_by; the booking is
        # credited to them, not defaulted to the guild lead.
        guild, _lead = _enabled_guild_with_lead("o7c_lead")
        orienter = _member_with_user("o7c_orienter")
        GuildStaffMembershipFactory(guild=guild, member=orienter, role=GuildStaffMembership.Role.ORIENTER)
        member = _member_with_user("o7c_member")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

        orientations.confirm_orientation(booking, oriented_by=orienter)

        booking.refresh_from_db()
        assert booking.oriented_by_id == orienter.pk

    def it_skips_a_lead_without_a_user_on_every_channel():
        # #524: the request goes through the event system, which reaches only people who
        # hold switches. A lead with no login gets neither the email nor the bell.
        lead = MemberFactory()
        guild = GuildFactory(guild_lead=lead)
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        member = _member_with_user("svc_nuser")
        slot = OrientationSlotFactory(guild=guild, enabled_settings=False)

        orientations.request_orientation(slot, member)

        assert lead.primary_email not in {m.to[0] for m in mail.outbox}
        assert Notification.objects.filter(trigger="orientation_requested").count() == 0


def describe_confirm_orientation():
    def it_confirms_emails_the_member_and_logs_activity():
        guild, _lead = _enabled_guild_with_lead("conf_lead")
        member = _member_with_user("conf_member")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

        orientations.confirm_orientation(booking)

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert mail.outbox[0].to == [member.primary_email]
        assert b"BEGIN:VCALENDAR" in _ics_bytes(mail.outbox[0])
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_CONFIRMED).exists()
        assert Notification.objects.filter(user=member.user, trigger="orientation_update").exists()

    def it_confirms_when_the_guild_has_no_lead():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        member = _member_with_user("conf_nolead")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

        orientations.confirm_orientation(booking)

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.oriented_by is None


def describe_decline_orientation():
    def it_declines_with_a_note_and_emails_the_member():
        member = _member_with_user("dec_member")
        booking = OrientationBookingFactory(member=member)

        orientations.decline_orientation(booking, note="try next month")

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.DECLINED
        [message] = booking.thread()
        assert (message.body, message.author_id, message.is_from_staff) == ("try next month", None, True)
        assert "try next month" in mail.outbox[0].body
        assert mail.outbox[0].to == [member.primary_email]
        (invite,) = mail.outbox[0].attachments
        assert invite.get_param("method") == "CANCEL"
        assert f"UID:orientation-{booking.pk}@pastlives" in invite.get_content()
        assert "STATUS:CANCELLED" in invite.get_content()
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_DECLINED).exists()

    def it_cancels_the_requests_invite_with_the_same_uid_and_sequence():
        booking = OrientationBookingFactory(member=_member_with_user("dec_seq"))
        requested = orientations.build_ics(booking, method="REQUEST", status="TENTATIVE")
        orientations.decline_orientation(booking)
        cancel = mail.outbox[0].attachments[0].get_content().encode()
        for line in (f"UID:orientation-{booking.pk}@pastlives".encode(), b"SEQUENCE"):
            assert (line in requested) == (line in cancel)


def describe_cancel_orientation():
    def it_cancels_emails_the_member_and_notifies_the_lead():
        guild, lead = _enabled_guild_with_lead("can_lead")
        member = _member_with_user("can_member")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

        orientations.cancel_orientation(booking, actor_label="Sam")

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED
        assert mail.outbox[0].to == [member.primary_email]
        assert b"METHOD:CANCEL" in _ics_bytes(mail.outbox[0])
        assert mail.outbox[0].attachments[0].get_param("method") == "CANCEL"
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_CANCELLED).exists()
        assert Notification.objects.filter(user=lead.user, trigger="orientation_requested").exists()
        assert Notification.objects.filter(user=member.user, trigger="orientation_update").exists()

    def it_cancels_when_the_guild_has_no_lead():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        member = _member_with_user("can_nolead")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

        orientations.cancel_orientation(booking, actor_label="Pat")

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED
        assert mail.outbox[0].to == [member.primary_email]


def describe_action_tokens():
    def it_round_trips_a_token():
        booking = OrientationBookingFactory()
        token = orientations.make_action_token(booking, "confirm")
        decoded_booking, action, recipient = orientations.read_action_token(token)
        assert decoded_booking.pk == booking.pk
        assert action == "confirm"
        assert recipient is None  # payload without a recipient reads back as None

    def it_rejects_a_tampered_token():
        with pytest.raises(signing.BadSignature):
            orientations.read_action_token("not-a-real-token")

    def it_rejects_an_unknown_action():
        booking = OrientationBookingFactory()
        token = signing.dumps({"booking": booking.pk, "action": "destroy"}, salt="orientation-action")
        with pytest.raises(signing.BadSignature):
            orientations.read_action_token(token)


def describe_apply_token_action():
    def it_confirms_a_requested_booking():
        booking = OrientationBookingFactory()
        assert orientations.apply_token_action(booking, "confirm") == "confirmed"
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED

    def it_declines_a_requested_booking():
        booking = OrientationBookingFactory()
        assert orientations.apply_token_action(booking, "decline") == "declined"
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.DECLINED

    def it_cancels_a_confirmed_booking():
        booking = OrientationBookingFactory()
        booking.confirm()
        assert orientations.apply_token_action(booking, "cancel") == "cancelled"
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED

    def it_reports_already_for_a_resolved_request():
        booking = OrientationBookingFactory()
        booking.decline()
        assert orientations.apply_token_action(booking, "confirm") == "already"

    def it_reports_already_when_cancelling_a_resolved_booking():
        booking = OrientationBookingFactory()
        booking.cancel()
        assert orientations.apply_token_action(booking, "cancel") == "already"


def describe_cancel_slot():
    def it_cancels_the_slot_and_every_active_booking():
        guild, _lead = _enabled_guild_with_lead("slot_lead")
        slot = OrientationSlotFactory(guild=guild, seats=3)
        first = OrientationBookingFactory(slot=slot, member=MemberFactory())
        second = OrientationBookingFactory(slot=slot, member=MemberFactory())

        orientations.cancel_slot(slot, reason="closed")

        slot.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        assert slot.is_cancelled is True
        assert first.status == OrientationBooking.Status.CANCELLED
        assert second.status == OrientationBooking.Status.CANCELLED
        assert len(mail.outbox) == 2


def _past_confirmed_booking(guild: object) -> OrientationBooking:
    slot = OrientationSlotFactory(
        guild=guild,
        starts_at=timezone.now() - timedelta(hours=3),
        ends_at=timezone.now() - timedelta(hours=2),
    )
    booking = OrientationBookingFactory(slot=slot)
    booking.confirm()
    return booking


def describe_complete_orientation():
    def it_marks_complete_and_sends_the_guilds_custom_thankyou_email():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(
            guild=guild,
            is_enabled=True,
            thankyou_email_enabled=True,
            thankyou_email_subject="Thanks!",
            thankyou_email_body="Here are your next steps.",
        )
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

        orientations.complete_orientation(booking)

        booking.refresh_from_db()
        assert booking.is_completed is True
        assert mail.outbox[0].subject == "Thanks!"
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_COMPLETED).exists()

    def it_sends_the_standard_thankyou_when_enabled_with_no_custom_copy():
        # thankyou_email_enabled defaults True and the guild left subject/body blank,
        # so the standard copy from membership.orientation_copy stands in.
        from membership.orientation_copy import STANDARD_THANKYOU_BODY, standard_thankyou_subject

        guild = GuildFactory(name="Fallback Guild")
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

        orientations.complete_orientation(booking)

        booking.refresh_from_db()
        assert booking.is_completed is True
        assert mail.outbox[0].subject == standard_thankyou_subject("Fallback Guild")
        assert STANDARD_THANKYOU_BODY in mail.outbox[0].body

    def it_sends_the_standard_thankyou_when_the_guild_has_no_orientation_settings_at_all():
        from membership.orientation_copy import STANDARD_THANKYOU_BODY, standard_thankyou_subject

        guild = GuildFactory(name="No Settings Guild")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild, enabled_settings=False))

        orientations.complete_orientation(booking)

        booking.refresh_from_db()
        assert booking.is_completed is True
        assert mail.outbox[0].subject == standard_thankyou_subject("No Settings Guild")
        assert STANDARD_THANKYOU_BODY in mail.outbox[0].body

    def it_skips_the_email_when_the_guild_turned_it_off():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True, thankyou_email_enabled=False)
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

        orientations.complete_orientation(booking)

        booking.refresh_from_db()
        assert booking.is_completed is True
        assert mail.outbox == []

    def it_posts_the_welcome_to_the_guild_channel_on_manual_complete():
        # The welcome is Discord-only: the newcomer's and the guild's names render into the
        # guild's own post, and no member gets a bell row for it.
        guild = GuildFactory(name="Metal Guild", discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)
        _guild_member(guild, "welcome_first")
        newcomer = MemberFactory(full_legal_name="Robin Newcomer")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=newcomer)

        with patch("core.events.discord.post_embed", return_value=True) as mock_post:
            orientations.complete_orientation(booking)

        guild_calls = [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK]
        assert len(guild_calls) == 1
        message = guild_calls[0].args[1]
        assert message.title == "Welcome to the Metal Guild, Robin!"
        assert message.body.startswith("Robin finished their Metal Guild orientation today.")
        assert message.discord_author_name == "Robin Newcomer"
        assert not Notification.objects.filter(trigger="orientation.completed").exists()

    def it_logs_exactly_one_completion_activity():
        # emit's activity_kind is None, so the only ORIENTATION_COMPLETED row is the one
        # complete_orientation logs directly — never a duplicate from the welcome emit.
        guild = GuildFactory(name="Glass Guild")
        _guild_member(guild, "activity_existing")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

        orientations.complete_orientation(booking)

        assert (
            SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_COMPLETED, target_id=booking.pk).count() == 1
        )

    def describe_idempotency():
        def it_does_not_double_post_when_completed_twice():
            guild = GuildFactory(name="Wood Guild", discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)
            _guild_member(guild, "idem_existing")
            booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

            with patch("core.events.discord.post_embed", return_value=True) as mock_post:
                orientations.complete_orientation(booking)
                orientations.complete_orientation(booking)

            # The period slot dedupes: exactly one guild post, however often it is completed.
            guild_calls = [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK]
            assert len(guild_calls) == 1

    def describe_discord_gating():
        def it_posts_to_the_guild_channel_when_discord_is_enabled():
            guild = GuildFactory(name="Fiber Guild", discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)
            booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

            with patch("core.events.discord.post_embed", return_value=True) as mock_post:
                orientations.complete_orientation(booking)

            guild_calls = [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK]
            assert len(guild_calls) == 1
            assert _guild_url(guild) in guild_calls[0].args[1].body

        def it_silently_skips_discord_when_no_webhook():
            # Default guild has a blank webhook → the guild-own Discord post never fires, and
            # the completion itself is unaffected.
            guild = GuildFactory(name="Clay Guild")
            _guild_member(guild, "nodiscord_existing")
            booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

            with patch("core.events.discord.post_embed", return_value=True) as mock_post:
                orientations.complete_orientation(booking)

            assert not EventDelivery.objects.filter(target_ref__startswith="broadcast:guild:").exists()
            assert [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK] == []
            booking.refresh_from_db()
            assert booking.is_completed is True


def describe_guild_welcome_discord_message():
    """The finished-orientation Discord card, dressed as the guild's own (#1326)."""

    def _welcome(booking: OrientationBooking) -> object:
        with patch("core.events.discord.post_embed", return_value=True) as mock_post:
            orientations.complete_orientation(booking)
        guild_calls = [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK]
        assert len(guild_calls) == 1
        return guild_calls[0].args[1]

    def _metal_booking(**member_kwargs: object) -> OrientationBooking:
        guild = GuildFactory(
            name="Metalworkers Guild",
            calendar_color="#E4572E",
            discord_webhook_url=_GUILD_HOOK,
            discord_post_enabled=True,
        )
        member = MemberFactory(**{"full_legal_name": "Jay Gifford", **member_kwargs})
        return OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)

    def it_posts_the_approved_card():
        booking = _metal_booking()
        guild_url = _guild_url(booking.guild)

        payload = build_embed_payload(_welcome(booking))

        embed = payload["embeds"][0]
        assert embed["color"] == 0xE4572E
        assert embed["title"] == "Welcome to the Metalworkers Guild, Jay!"
        assert embed["description"] == (
            "Jay finished their Metalworkers Guild orientation today. "
            "Say hi next time you see them around the space! 👋\n\n"
            f"[Visit the Metalworkers Guild →]({guild_url})"
        )
        assert embed["author"] == {"name": "Jay Gifford"}
        assert embed["footer"]["text"] == "Metalworkers Guild · New member"
        # The title is plain text, as in the mockup: the named link carries the guild page.
        assert "url" not in embed

    def it_shows_the_guild_color_logo_as_an_absolute_png():
        embed = build_embed_payload(_welcome(_metal_booking()))["embeds"][0]

        logo = embed["thumbnail"]["url"]
        assert urlsplit(logo).netloc
        assert "/img/guild_logos/png/metalworking_color" in logo
        assert logo.endswith(".png")
        assert embed["footer"]["icon_url"] == logo

    def it_greets_by_the_first_word_of_the_preferred_name_and_authors_as_the_display_name():
        booking = _metal_booking(preferred_name="Wren Lee", full_legal_name="Quinn Ashdown")

        message = _welcome(booking)

        assert message.title == "Welcome to the Metalworkers Guild, Wren!"
        assert message.discord_author_name == booking.member.display_name

    def describe_when_the_member_has_no_name():
        def it_drops_the_comma_from_the_title_and_greets_someone_new():
            booking = _metal_booking(full_legal_name="", preferred_name="")

            message = _welcome(booking)

            assert message.title == "Welcome to the Metalworkers Guild!"
            assert message.body.startswith("Someone new finished their Metalworkers Guild orientation today.")

        def it_greets_by_the_display_name_when_there_is_no_first_word():
            booking = _metal_booking(full_legal_name="", preferred_name="")

            with patch.object(type(booking.member), "display_name", new_callable=PropertyMock, return_value="J. G."):
                message = _welcome(booking)

            assert message.title == "Welcome to the Metalworkers Guild!"
            assert message.body.startswith("J. G. finished their Metalworkers Guild orientation today.")

    def it_puts_the_profile_photo_beside_the_name_as_an_absolute_url():
        booking = _metal_booking()
        booking.member.profile_photo.name = "members/profile/jay.png"

        message = _welcome(booking)

        assert urlsplit(message.discord_author_icon_url).netloc
        assert message.discord_author_icon_url.endswith("members/profile/jay.png")

    def it_puts_the_square_the_member_framed_beside_the_name():
        """The cut copy from the photo crop (#1814) wins over the original."""
        booking = _metal_booking()
        booking.member.profile_photo.name = "members/profile/jay.png"
        booking.member.profile_photo_cropped.name = "members/profile-crops/jay-crop.jpg"

        assert _welcome(booking).discord_author_icon_url.endswith("members/profile-crops/jay-crop.jpg")

    def it_keeps_the_default_color_for_a_malformed_guild_color():
        booking = _metal_booking()
        booking.guild.calendar_color = "orange"

        assert build_embed_payload(_welcome(booking))["embeds"][0]["color"] == discord_module._EMBED_COLOR

    def it_shows_no_logo_for_a_guild_without_one():
        guild = GuildFactory(name="Cartographers Guild", discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))

        embed = build_embed_payload(_welcome(booking))["embeds"][0]

        assert "thumbnail" not in embed
        assert embed["footer"] == {"text": "Cartographers Guild · New member"}

    def it_keeps_the_default_color_and_no_logo_for_an_equipment_owned_booking():
        from tests.membership.factories import EquipmentFactory

        orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=EquipmentFactory(name="CNC Router"))
        booking = OrientationBookingFactory(
            slot=OrientationSlotFactory(equipment_owned=True, orientation_type=orientation_type)
        )
        context = {"first_name": "Jay", "guild_name": "CNC Router", "guild_url": "https://x.test/"}

        message = orientations.guild_welcome_discord_message(booking, context)

        assert booking.guild is None
        assert message.discord_color is None
        assert message.discord_thumbnail_url == ""
        assert build_embed_payload(message)["embeds"][0]["color"] == discord_module._EMBED_COLOR

    def it_ships_a_png_for_every_color_logo():
        # Discord cannot render SVG, so each color logo carries a committed PNG twin.
        logos = Path(django_settings.BASE_DIR) / "static" / "img" / "guild_logos"
        svgs = sorted(svg.stem for svg in logos.glob("*_color.svg"))
        assert svgs
        assert sorted(png.stem for png in (logos / "png").glob("*_color.png")) == svgs


def describe_auto_complete():
    def it_completes_only_past_confirmed_bookings():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        past_confirmed = _past_confirmed_booking(guild)
        future_confirmed = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild))
        future_confirmed.confirm()
        past_requested = OrientationBookingFactory(
            slot=OrientationSlotFactory(
                guild=guild,
                starts_at=timezone.now() - timedelta(hours=3),
                ends_at=timezone.now() - timedelta(hours=2),
            )
        )

        completed = orientations.auto_complete()

        assert completed == 1
        past_confirmed.refresh_from_db()
        future_confirmed.refresh_from_db()
        past_requested.refresh_from_db()
        assert past_confirmed.is_completed is True
        assert future_confirmed.is_completed is False
        assert past_requested.is_completed is False

    def it_posts_the_welcome_when_auto_complete_closes_the_booking():
        # The cron path loops complete_orientation, so the welcome ships on auto-completion too.
        guild = GuildFactory(name="Bronze Guild", discord_webhook_url=_GUILD_HOOK, discord_post_enabled=True)
        _guild_member(guild, "autocomplete_existing")
        _past_confirmed_booking(guild)

        with patch("core.events.discord.post_embed", return_value=True) as mock_post:
            completed = orientations.auto_complete()

        assert completed == 1
        assert [call for call in mock_post.call_args_list if call.args[0] == _GUILD_HOOK] != []


def describe_member_joined_guild():
    def it_notifies_the_lead_and_logs_activity_without_emailing():
        lead = _member_with_user("join_lead")
        guild = GuildFactory(guild_lead=lead)
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        member = _member_with_user("join_member")

        orientations.member_joined_guild(guild, member)

        # The welcome email was removed with its dead trigger; only the lead-only "New
        # follower" notice and the GUILD_JOINED activity remain — no email is sent.
        assert mail.outbox == []
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.GUILD_JOINED).exists()
        notice = Notification.objects.get(user=lead.user, trigger="guild_joined")
        assert notice.title == "New follower"
        assert notice.body == f"{member.display_name} now follows {guild.name}."


def describe_generate_slots():
    def it_creates_future_slots_from_an_active_rule():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        OrientationAvailabilityFactory(guild=guild)

        created = orientations.generate_slots()

        assert created >= 1
        assert OrientationSlot.objects.filter(guild=guild, source=OrientationSlot.Source.GENERATED).exists()

    def it_carries_the_rules_orientation_type_onto_every_generated_slot():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        lathe = OrientationTypeFactory(guild=guild, name="Lathe", default_location="Lathe Corner")
        rule = OrientationAvailabilityFactory(guild=guild, orientation_type=lathe, location="")

        assert orientations.generate_slots() >= 1
        generated = OrientationSlot.objects.filter(guild=guild, source=OrientationSlot.Source.GENERATED)
        assert generated.exists()
        assert all(slot.orientation_type == lathe for slot in generated)
        # A rule with no location falls back to the TYPE's default location.
        assert all(slot.location == "Lathe Corner" for slot in generated)
        assert rule.orientation_type == lathe

    def it_stops_generating_for_a_retired_type():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        retired = OrientationTypeFactory(guild=guild, name="Retired", is_active=False)
        OrientationAvailabilityFactory(guild=guild, orientation_type=retired)

        assert orientations.generate_slots() == 0

    def it_is_idempotent():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        OrientationAvailabilityFactory(guild=guild)

        first = orientations.generate_slots()
        second = orientations.generate_slots()

        assert first >= 1
        assert second == 0

    def it_skips_closed_guilds():
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True, is_closed=True)
        OrientationAvailabilityFactory(guild=guild)

        assert orientations.generate_slots() == 0

    def it_skips_guilds_without_settings():
        guild = GuildFactory()
        OrientationAvailabilityFactory(guild=guild)

        assert orientations.generate_slots() == 0

    def it_can_target_a_single_guild():
        target = GuildFactory()
        other = GuildFactory()
        for g in (target, other):
            GuildOrientationSettingsFactory(guild=g, is_enabled=True)
            OrientationAvailabilityFactory(guild=g)

        created = orientations.generate_slots(guild=target)

        assert created >= 1
        assert OrientationSlot.objects.filter(guild=target).exists()
        assert not OrientationSlot.objects.filter(guild=other).exists()


def describe_equipment_owned_orientations_service():
    """The full pipeline re-plumbed for an equipment owner — request through unlock."""

    def _equipment_slot(name: str = "CNC Router", **kwargs):
        from tests.membership.factories import EquipmentFactory

        equipment = EquipmentFactory(name=name)
        orientation_type = OrientationTypeFactory(
            equipment_owned=True, equipment=equipment, name="Operator Basics", **kwargs
        )
        return OrientationSlotFactory(equipment_owned=True, orientation_type=orientation_type)

    def it_runs_the_full_free_unlock_loop():
        from membership.models import EquipmentStaffMembership

        slot = _equipment_slot()
        equipment = slot.orientation_type.equipment
        equipment.unlocking_orientations.set([slot.orientation_type])
        manager = _member_with_user("eq_mgr_loop")
        EquipmentStaffMembership.objects.create(equipment=equipment, member=manager)
        member = _member_with_user("eq_loop")
        assert equipment.booking_blockers(member)  # gated before

        booking = orientations.request_orientation(slot, member)
        assert booking.guild is None
        orientations.confirm_orientation(booking, oriented_by=manager)
        orientations.complete_orientation(booking)
        assert member.is_oriented_for_type(slot.orientation_type) is True
        assert equipment.booking_blockers(member) == []  # the unlock

    def it_routes_a_personal_slot_to_its_manager_and_the_guild_lead_only():
        from membership.models import AdminCapability, EquipmentStaffMembership
        from tests.membership.factories import EquipmentFactory

        lead = _member_with_user("eq_p_lead")
        guild = GuildFactory(guild_lead=lead)
        staffer = _member_with_user("eq_p_staffer")
        GuildStaffMembershipFactory(guild=guild, member=staffer, role=GuildStaffMembership.Role.TREASURER)
        equipment = EquipmentFactory(name="CNC Router", guild=guild)
        orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=equipment, name="Operator Basics")
        dana = _member_with_user("eq_p_dana")
        EquipmentStaffMembership.objects.create(equipment=equipment, member=dana)
        other_manager = _member_with_user("eq_p_other")
        EquipmentStaffMembership.objects.create(equipment=equipment, member=other_manager)
        holder = _member_with_user("eq_p_holder")
        holder.admin_capabilities.create(capability=AdminCapability.Capability.EQUIPMENT)
        slot = OrientationSlotFactory(equipment_owned=True, orientation_type=orientation_type, orienter=dana)
        requester = _member_with_user("eq_p_member")
        mail.outbox.clear()
        with patch.object(orientations, "_action_url", wraps=orientations._action_url) as spy:
            orientations.request_orientation(slot, requester)
        # One message per recipient: union the whole request fan-out.
        addressed = {addr for m in mail.outbox if "New orientation request" in m.subject for addr in m.to}
        # #746: the item's other managers, the guild's other staff and the Equipment
        # Administrators hear nothing; the guild lead alone rides along.
        assert addressed == {dana.primary_email, lead.primary_email}
        assert other_manager.primary_email not in addressed
        assert staffer.primary_email not in addressed
        # The confirm and decline links credit the manager the member booked.
        confirm_call = next(call for call in spy.call_args_list if call.args[1] == "confirm")
        assert confirm_call.kwargs["recipient"] == dana
        assert Notification.objects.filter(user=dana.user, trigger="orientation_requested").exists()
        assert not Notification.objects.filter(user=other_manager.user, trigger="orientation_requested").exists()
        assert not Notification.objects.filter(user=holder.user, trigger="orientation_requested").exists()
        assert not Notification.objects.filter(user=staffer.user, trigger="orientation_requested").exists()

    def it_dedupes_a_manager_who_is_also_a_holder_and_lead_and_copes_with_a_standalone_tool():
        from membership.models import AdminCapability, EquipmentStaffMembership
        from tests.membership.factories import EquipmentFactory

        # The personal-slot audience is the orientation_requested resolver's (#524), so a
        # manager who is also the EQUIPMENT holder and the owning guild's lead is one
        # recipient, on an owned tool and on a standalone one alike.
        dana = _member_with_user("eq_d_dana")
        dana.admin_capabilities.create(capability=AdminCapability.Capability.EQUIPMENT)
        owned = EquipmentFactory(guild=GuildFactory(guild_lead=dana))
        standalone = EquipmentFactory(guild=None)
        for index, equipment in enumerate((owned, standalone)):
            EquipmentStaffMembership.objects.create(equipment=equipment, member=dana)
            orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=equipment, name="Basics")
            # A day apart: one person is never booked twice at once (#1300).
            starts_at = timezone.now() + timedelta(days=2 + index)
            slot = OrientationSlotFactory(
                equipment_owned=True,
                orientation_type=orientation_type,
                orienter=dana,
                starts_at=starts_at,
                ends_at=starts_at + timedelta(hours=1),
            )
            mail.outbox.clear()
            orientations.request_orientation(slot, _member_with_user(f"eq_d_member_{index}"))
            requests = [m.to for m in mail.outbox if "New orientation request" in m.subject]
            assert requests == [[dana.primary_email]], equipment

    def it_routes_the_request_to_the_equipment_managers_only():
        from membership.models import EquipmentStaffMembership

        slot = _equipment_slot()
        equipment = slot.orientation_type.equipment
        manager = _member_with_user("eq_aud_mgr")
        EquipmentStaffMembership.objects.create(equipment=equipment, member=manager)
        bystander_lead = _member_with_user("eq_aud_lead")
        GuildFactory(guild_lead=bystander_lead)
        member = _member_with_user("eq_aud_member")
        mail.outbox.clear()
        orientations.request_orientation(slot, member)
        lead_request = next(m for m in mail.outbox if "New orientation request" in m.subject)
        assert lead_request.to == [manager.primary_email]
        assert equipment.name in lead_request.subject
        # The in-app row lands for the manager via the composed resolver.
        assert Notification.objects.filter(user=manager.user, trigger="orientation_requested").exists()
        assert not Notification.objects.filter(user=bystander_lead.user, trigger="orientation_requested").exists()

    def _holder(username: str):
        from membership.models import AdminCapability

        holder = _member_with_user(username)
        holder.admin_capabilities.create(capability=AdminCapability.Capability.EQUIPMENT)
        return holder

    def _requests_to(user) -> bool:
        return Notification.objects.filter(user=user, trigger="orientation_requested").exists()

    def it_leaves_out_an_equipment_administrator_who_does_not_manage_a_guildless_tool():
        # #746: Amber holds the capability and manages other equipment; Sami's CNC is not hers.
        from membership.models import EquipmentStaffMembership

        slot = _equipment_slot(name="CNC Machine")
        sami = _member_with_user("eq_746_sami")
        EquipmentStaffMembership.objects.create(equipment=slot.orientation_type.equipment, member=sami)
        amber = _holder("eq_746_amber")
        mail.outbox.clear()
        orientations.request_orientation(slot, _member_with_user("eq_746_member"))
        addressed = {addr for m in mail.outbox if "New orientation request" in m.subject for addr in m.to}
        assert addressed == {sami.primary_email}
        assert _requests_to(sami.user)
        assert not _requests_to(amber.user)

    def it_routes_a_guild_tool_to_its_managers_and_the_guild_leadership_only():
        from membership.models import EquipmentStaffMembership
        from tests.membership.factories import EquipmentFactory

        lead = _member_with_user("eq_746g_lead")
        guild = GuildFactory(guild_lead=lead)
        staffer = _member_with_user("eq_746g_staff")
        GuildStaffMembershipFactory(guild=guild, member=staffer, role=GuildStaffMembership.Role.SECRETARY)
        equipment = EquipmentFactory(name="Etching Press", guild=guild)
        manager = _member_with_user("eq_746g_mgr")
        EquipmentStaffMembership.objects.create(equipment=equipment, member=manager)
        holder = _holder("eq_746g_holder")
        orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=equipment, name="Press Basics")
        slot = OrientationSlotFactory(equipment_owned=True, orientation_type=orientation_type)
        mail.outbox.clear()
        orientations.request_orientation(slot, _member_with_user("eq_746g_member"))
        addressed = {addr for m in mail.outbox if "New orientation request" in m.subject for addr in m.to}
        assert addressed == {lead.primary_email, staffer.primary_email, manager.primary_email}
        assert not _requests_to(holder.user)

    def it_falls_back_to_the_equipment_administrators_for_a_tool_nobody_runs():
        slot = _equipment_slot(name="Orphan Lathe")
        holder = _holder("eq_746_fallback")
        mail.outbox.clear()
        orientations.request_orientation(slot, _member_with_user("eq_746_fb_member"))
        addressed = {addr for m in mail.outbox if "New orientation request" in m.subject for addr in m.to}
        assert addressed == {holder.primary_email}
        assert _requests_to(holder.user)

    def it_sends_the_cancel_ping_to_the_same_audience():
        from membership.models import EquipmentStaffMembership

        slot = _equipment_slot(name="CNC Machine")
        sami = _member_with_user("eq_746c_sami")
        EquipmentStaffMembership.objects.create(equipment=slot.orientation_type.equipment, member=sami)
        amber = _holder("eq_746c_amber")
        booking = OrientationBookingFactory(slot=slot, member=_member_with_user("eq_746c_member"))
        Notification.objects.all().delete()
        orientations.cancel_orientation(booking, actor_label="the member")
        pinged = set(
            Notification.objects.filter(trigger="orientation_requested", title="Orientation cancelled").values_list(
                "user", flat=True
            )
        )
        assert pinged == {sami.user.pk}
        assert amber.user.pk not in pinged

    def it_builds_the_ics_and_emails_around_the_equipment_name():
        slot = _equipment_slot(name="Big Laser")
        member = _member_with_user("eq_ics")
        mail.outbox.clear()
        booking = orientations.request_orientation(slot, member)
        payload = orientations.build_ics(booking, method="REQUEST", status="TENTATIVE").decode()
        assert "Big Laser" in payload
        member_email = next(m for m in mail.outbox if "request received" in m.subject)
        assert "Big Laser" in member_email.subject
        assert "[missing:" not in member_email.body
        assert "{{" not in member_email.body
        assert f"/reservations/{slot.orientation_type.equipment.slug}/" in member_email.body

    def it_cancels_an_equipment_slot_with_the_full_fan_out():
        slot = _equipment_slot()
        member = _member_with_user("eq_slotcancel")
        booking = orientations.request_orientation(slot, member)
        mail.outbox.clear()
        orientations.cancel_slot(slot, reason="Machine down.")
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED
        cancelled_email = next(m for m in mail.outbox if "cancelled" in m.subject)
        assert slot.orientation_type.owner_name in cancelled_email.subject

    def it_sends_the_standard_thankyou_with_the_equipment_name():
        slot = _equipment_slot(name="Kiln Room")
        member = _member_with_user("eq_thanks")
        booking = orientations.request_orientation(slot, member)
        orientations.confirm_orientation(booking)
        mail.outbox.clear()
        orientations.complete_orientation(booking)
        thankyou = next(m for m in mail.outbox if "Kiln Room" in m.subject)
        assert "[missing:" not in thankyou.body


def describe_equipment_request_lock():
    """An equipment-owned request books under the Equipment row lock ``reserve()`` takes (PR 2)."""

    def it_refuses_a_request_under_a_confirmed_reservation():
        slot = OrientationSlotFactory(equipment_owned=True)
        EquipmentReservationFactory(
            equipment=slot.orientation_type.equipment, starts_at=slot.starts_at, ends_at=slot.ends_at
        )
        with pytest.raises(OrientationError, match="not available to book"):
            orientations.request_orientation(slot, _member_with_user("lock_refused"))
        assert not slot.bookings.exists()

    def it_books_under_the_lock_otherwise():
        slot = OrientationSlotFactory(equipment_owned=True)
        booking = orientations.request_orientation(slot, _member_with_user("lock_booked"))
        assert booking.status == OrientationBooking.Status.REQUESTED
        assert slot.bookings.count() == 1


def describe_late_cancel_policy_in_the_confirmed_email():
    """The confirmation carries the policy line only while a fee applies (#456, part 1)."""

    def _late_fees(enabled: bool) -> None:
        from core.models import SiteConfiguration

        config = SiteConfiguration.load()
        config.late_cancel_fees_enabled = enabled
        config.save()

    def _confirmation(username: str, *, fee_cents: int) -> object:
        guild, _lead = _enabled_guild_with_lead(f"{username}_lead")
        settings_obj = guild.orientation_settings
        settings_obj.late_cancel_fee_cents = fee_cents
        settings_obj.save(update_fields=["late_cancel_fee_cents"])
        member = _member_with_user(username)
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=member)
        mail.outbox.clear()
        orientations.confirm_orientation(booking)
        message = mail.outbox[0]
        assert message.to == [member.primary_email]
        return message

    def it_names_the_fee_in_both_bodies_when_the_guild_charges_one():
        _late_fees(True)
        message = _confirmation("lcf_conf_on", fee_cents=3750)
        assert "$37.50" in message.body
        assert "$37.50" in message.alternatives[0][0]

    def it_says_nothing_about_fees_with_no_fee():
        _late_fees(True)
        message = _confirmation("lcf_conf_free", fee_cents=0)
        assert "$37.50" not in message.body
        assert "$37.50" not in message.alternatives[0][0]

    def it_says_nothing_about_fees_while_the_site_switch_is_off():
        _late_fees(False)
        message = _confirmation("lcf_conf_off", fee_cents=3750)
        assert "$37.50" not in message.body
        assert "$37.50" not in message.alternatives[0][0]


def describe_late_cancel_fee_on_cancel():
    """Only a member's late self cancel of a CONFIRMED booking creates a fee (#456, part 2)."""

    def _late_fees(enabled: bool) -> None:
        from core.models import SiteConfiguration

        config = SiteConfiguration.load()
        config.late_cancel_fees_enabled = enabled
        config.save()

    def _confirmed(username: str, *, hours_ahead: int = 3, fee_cents: int = 1500, **booking_kwargs) -> object:
        guild, _lead = _enabled_guild_with_lead(f"{username}_lead")
        settings_obj = guild.orientation_settings
        settings_obj.late_cancel_fee_cents = fee_cents
        settings_obj.save(update_fields=["late_cancel_fee_cents"])
        member = _member_with_user(username)
        starts = timezone.now() + timedelta(hours=hours_ahead)
        slot = OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1))
        booking_kwargs.setdefault("status", OrientationBooking.Status.CONFIRMED)
        return OrientationBookingFactory(slot=slot, member=member, **booking_kwargs)

    def _fees():
        from billing.models import LateCancellationFee

        return LateCancellationFee.objects.all()

    def it_charges_a_late_self_cancel_of_a_confirmed_booking_and_links_the_fee_in_the_email():
        from billing import late_fees

        _late_fees(True)
        booking = _confirmed("lcf_self_late")
        mail.outbox.clear()

        fee = orientations.cancel_orientation(booking, actor_label="Sam", self_cancel=True)

        assert fee is not None
        assert fee.orientation_booking == booking
        assert fee.amount_cents == 1500
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED
        message = next(m for m in mail.outbox if m.to == [booking.member.primary_email])
        assert "A $15.00 late cancellation fee applies to this cancellation." in message.body
        assert late_fees.pay_url(fee) in message.body
        html = message.alternatives[0][0]
        assert f'href="{late_fees.pay_url(fee)}"' in html
        assert "$15.00" in html

    def it_charges_nothing_for_an_early_self_cancel():
        _late_fees(True)
        booking = _confirmed("lcf_self_early", hours_ahead=40)
        mail.outbox.clear()
        assert orientations.cancel_orientation(booking, actor_label="Sam", self_cancel=True) is None
        assert not _fees().exists()
        message = next(m for m in mail.outbox if m.to == [booking.member.primary_email])
        assert "late cancellation fee" not in message.body
        assert "late cancellation fee" not in message.alternatives[0][0]

    def it_never_charges_a_requested_booking():
        _late_fees(True)
        booking = _confirmed("lcf_requested", status=OrientationBooking.Status.REQUESTED)
        assert orientations.cancel_orientation(booking, actor_label="Sam", self_cancel=True) is None
        assert not _fees().exists()

    def it_never_charges_a_lead_cancel():
        _late_fees(True)
        booking = _confirmed("lcf_lead")
        assert orientations.cancel_orientation(booking, actor_label="the guild") is None
        assert not _fees().exists()

    def it_never_charges_a_slot_cancel():
        _late_fees(True)
        booking = _confirmed("lcf_slot")
        orientations.cancel_slot(booking.slot, reason="closed")
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED
        assert not _fees().exists()

    def it_never_charges_a_decline():
        _late_fees(True)
        booking = _confirmed("lcf_decline", status=OrientationBooking.Status.REQUESTED)
        orientations.decline_orientation(booking, note="no")
        assert not _fees().exists()

    def it_never_charges_releasing_an_unpaid_hold():
        _late_fees(True)
        booking = _confirmed("lcf_hold", status=OrientationBooking.Status.PENDING_PAYMENT)
        assert orientations.release_hold_if_unpaid(booking) == "released"
        assert not _fees().exists()

    def it_charges_nothing_while_the_site_switch_is_off():
        _late_fees(False)
        booking = _confirmed("lcf_off")
        assert orientations.cancel_orientation(booking, actor_label="Sam", self_cancel=True) is None
        assert not _fees().exists()

    @patch("billing.stripe_utils.create_refund", return_value={"id": "re_lcf_1", "status": "succeeded", "amount": 2000})
    def it_still_refunds_a_paid_booking_in_full_and_keeps_the_fee_separate(mock_refund):
        from billing.models import PaymentRefund

        _late_fees(True)
        booking = _confirmed("lcf_paid", amount_paid_cents=2000, stripe_payment_id="pi_lcf_1")
        fee = orientations.cancel_orientation(booking, actor_label="Sam", self_cancel=True)
        assert fee is not None
        assert fee.amount_cents == 1500
        refund = PaymentRefund.objects.get(orientation_booking=booking)
        assert refund.amount_cents == 2000
        assert mock_refund.call_args.kwargs["amount_cents"] == 2000  # the full payment, never netted

    def it_charges_through_the_members_emailed_cancel_link():
        _late_fees(True)
        booking = _confirmed("lcf_token")
        assert orientations.apply_token_action(booking, "cancel", recipient=booking.member) == "cancelled"
        assert _fees().get().orientation_booking == booking

    @patch("billing.stripe_utils.create_checkout_session", return_value={"id": "cs_blk", "url": "https://x/cs_blk"})
    def it_refuses_a_block_booking_and_a_block_checkout_before_any_slot_or_stripe_call(mock_create):
        from tests.billing.factories import LateCancellationFeeFactory
        from tests.membership.factories import OrientationAvailabilityBlockFactory

        block = OrientationAvailabilityBlockFactory()
        free_type = OrientationTypeFactory(guild=block.guild, name="Free Basics", duration_minutes=60)
        paid_type = OrientationTypeFactory(guild=block.guild, name="Paid Basics", duration_minutes=60, price_cents=1500)
        member = _member_with_user("lcf_block")
        LateCancellationFeeFactory(orientation_booking=OrientationBookingFactory(member=member, status="cancelled"))
        start = block.starts_at + timedelta(minutes=60)
        with pytest.raises(OrientationError, match="Pay your late cancellation fee to book again."):
            orientations.request_block_orientation(block, member, start, orientation_type=free_type)
        with pytest.raises(OrientationError, match="Pay your late cancellation fee to book again."):
            orientations.start_block_orientation_checkout(block, member, start, orientation_type=paid_type)
        # The carved slots rolled back with their transactions, and Stripe was never asked.
        assert not OrientationSlot.objects.filter(block=block).exists()
        assert not mock_create.called
        assert block.free_intervals() == [(block.starts_at, block.ends_at)]

    def it_refuses_a_custom_request_while_a_fee_is_unpaid():
        from tests.billing.factories import LateCancellationFeeFactory

        guild, _lead = _enabled_guild_with_lead("lcf_custom_lead")
        settings_obj = guild.orientation_settings
        settings_obj.allow_custom_requests = True
        settings_obj.save(update_fields=["allow_custom_requests"])
        orientation_type = OrientationTypeFactory(guild=guild)
        member = _member_with_user("lcf_custom")
        LateCancellationFeeFactory(orientation_booking=OrientationBookingFactory(member=member, status="cancelled"))
        with pytest.raises(OrientationError, match="Pay your late cancellation fee to book again."):
            orientations.request_custom_orientation(
                guild, member, timezone.now() + timedelta(days=3), orientation_type=orientation_type
            )
        # The one-off slot the request would have carved is gone with it.
        assert not guild.orientation_slots.filter(source=OrientationSlot.Source.MANUAL).exists()


def describe_activity_rows_name_who_acted():
    """Each orientation row's actor is the person who did it, never "System" for a person's action."""

    def _row(kind: str) -> SiteActivity:
        return SiteActivity.objects.get(kind=kind)

    def it_names_the_member_who_requested():
        guild, _lead = _enabled_guild_with_lead("act_req_lead")
        member = _member_with_user("act_req_member")

        orientations.request_orientation(OrientationSlotFactory(guild=guild), member)

        assert _row(SiteActivity.Kind.ORIENTATION_REQUESTED).actor == member.user

    def it_names_the_staffer_who_seated_a_member_by_hand():
        guild, lead = _enabled_guild_with_lead("act_seat_lead")
        member = _member_with_user("act_seat_member")

        orientations.request_orientation(OrientationSlotFactory(guild=guild), member, by_staff=True, actor=lead.user)

        assert _row(SiteActivity.Kind.ORIENTATION_REQUESTED).actor == lead.user

    def it_names_the_decliner_and_keeps_their_note():
        _guild, lead = _enabled_guild_with_lead("act_dec_lead")
        booking = OrientationBookingFactory(member=_member_with_user("act_dec_member"))

        orientations.decline_orientation(booking, note="Try the March date", actor=lead.user)

        row = _row(SiteActivity.Kind.ORIENTATION_DECLINED)
        assert (row.actor, row.payload) == (lead.user, {"note": "Try the March date"})

    def it_writes_no_note_for_a_decline_without_one():
        _guild, lead = _enabled_guild_with_lead("act_dec_bare_lead")
        booking = OrientationBookingFactory(member=_member_with_user("act_dec_bare_member"))

        orientations.decline_orientation(booking, actor=lead.user)

        assert _row(SiteActivity.Kind.ORIENTATION_DECLINED).payload == {}

    def it_marks_the_systems_own_decline_automatic_with_its_reason():
        booking = OrientationBookingFactory(member=_member_with_user("act_dec_auto"))

        assert orientations._decline_unconfirmed(booking, reason=orientations.DECLINE_HOLD_EXPIRED)

        row = _row(SiteActivity.Kind.ORIENTATION_DECLINED)
        assert row.actor is None
        assert row.payload == {
            "automatic": True,
            "note": "Nobody confirmed the request before the hold on the card ran out.",
        }

    def it_names_the_member_who_cancelled_their_own():
        member = _member_with_user("act_self_cancel")
        booking = OrientationBookingFactory(member=member)

        orientations.cancel_orientation(booking, actor_label=member.display_name, actor=member.user, self_cancel=True)

        row = _row(SiteActivity.Kind.ORIENTATION_CANCELLED)
        assert (row.actor, row.payload) == (member.user, {})

    def it_marks_a_cancel_nobody_made_automatic():
        booking = OrientationBookingFactory(member=_member_with_user("act_auto_cancel"))

        orientations.cancel_orientation(booking, actor_label="the guild", automatic=True)

        row = _row(SiteActivity.Kind.ORIENTATION_CANCELLED)
        assert (row.actor, row.payload) == (None, {"automatic": True})

    def it_names_who_cancelled_a_slot_and_carries_the_reason_onto_each_booking():
        guild, lead = _enabled_guild_with_lead("act_slot_lead")
        slot = OrientationSlotFactory(guild=guild, seats=2)
        OrientationBookingFactory(slot=slot, member=MemberFactory())
        OrientationBookingFactory(slot=slot, member=MemberFactory())

        orientations.cancel_slot(slot, reason="Kiln is down", actor=lead.user)

        rows = SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_CANCELLED)
        assert [(row.actor, row.payload) for row in rows] == [(lead.user, {"note": "Kiln is down"})] * 2

    def it_writes_no_request_row_for_the_cancel_or_proposal_answer_bells():
        guild, _lead = _enabled_guild_with_lead("act_bells_lead")
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(guild=guild), member=MemberFactory())

        orientations.cancel_orientation(booking, actor_label="the guild")
        orientations._tell_leaders_of_answer(booking, "proposal-key", accepted=True)

        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_REQUESTED).exists()
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_CANCELLED).count() == 1
