"""The event registry — legacy-trigger seed PLUS the Phase-6 net-new events."""

from __future__ import annotations

import pytest
from django.urls import reverse

from core import triggers
from core.events import registry
from core.events.registry import Channel, ChannelDefault, Recipients, get_event

# The Phase-6 net-new event keys, appended to (or replacing) the trigger seed.
_NEW_KEYS = {e.key for e in registry._NEW_EVENTS}
# The two announcement events re-use a seeded key (they REPLACE the Phase-1 entry);
# the rest are brand-new keys not present in the legacy catalogue.
_BRAND_NEW_KEYS = {
    "member.invited",
    "member.login_invite",
    "voting.closing_soon",
    "voting.vote_soon",
    "voting.officers_closing_soon",
    "voting.results_published",
    "voting.results_ready",
    "voting.discord_reminder",
    "voting.results_discord",
    "class_review_overdue",
    "release.published",
    "event.guild_published",
    "event.event_published",
    "event.lead_meeting_published",
    "event.submitted",
    "event.approved",
    "event.changes_requested",
    "event.declined",
    "event.reminder",
    "event.happening_now",
    "discord_guilds_imported",
    "orientation.completed",
    "space.lease_requested",
    "space.cubby_requested",
    "space.request_approved",
    "space.request_declined",
    "discount_code.instructor_made",
    "billing.charge_failed_admin",
    "class_announcement",
    "waitlist_promoted",
    "waitlist_promoted_pay",
    "registration_removed",
    "registration_moved",
    "guild_welcome",
    "equipment.reservation_confirmed",
    "equipment.reservation_cancelled_by_manager",
    "equipment.reservation_made",
    "equipment.reservation_cancelled",
    "equipment.reservation_requested",
    "equipment.reservation_needs_approval",
    "equipment.reservation_declined",
    "equipment.credit_granted",
    "billing.late_fee_paid",
    "billing.late_fee_waived",
    "billing.gift_certificate",
    "billing.gift_certificate_receipt",
    "billing.gift_certificate_reversed",
    "classes.order_receipt",
    "classes.gifted_seat",
    "billing.orientation_bill",
    "billing.orientation_bill_reminder",
    "billing.orientation_bill_unpaid",
    "billing.fine_notice",
    "billing.fine_decided",
    "billing.fine_cancelled",
    "billing.fine_needs_approval",
    "billing.fine_contested",
    "billing.fine_invoice",
    "billing.fine_paid",
    "billing.fine_changed",
    "billing.fine_refunded",
    "billing.fine_work_approved",
    "billing.fine_work_marked",
    "billing.fine_work_overdue",
    "billing.fine_unpaid",
    "billing.payout_failed_admin",
    "billing.payouts_invite",
    "billing.payout_reversal_failed_admin",
    "billing.tour_credit_earned",
    "billing.tour_credit_owed_admin",
    "class_cancelled_admin_notice",
    "class_rescheduled",
    "class_rescheduled_lead_notice",
    "wiki.guild_digest_monthly",
    "member_portal.monthly_update",
    "member_portal.monthly_update_ready",
    "class_registration_admin_notice",
    "classes.duplicate_payment_alert",
    "classes.orphaned_payment_alert",
    "classes.billing_review_alert",
    "classes.eventbrite_finish_registration",
    "billing.late_fee_orphan_payment",
    "membership.orientation_orphan_payment",
    "sell.gift_code_short",
    "automation.failed",
    "feedback.request_updated",
    "feedback.request_live",
    "feedback.comment_added",
    "feedback.member_replied",
    "feedback.request_assigned",
    "orientation.message_to_member",
    "orientation.message_to_orientors",
    "orientation.confirmed_to_lead",
    "orientation.waiting_to_lead",
    "equipment.reservation_message_to_member",
    "equipment.reservation_message_to_managers",
    "class.message_to_instructors",
    "class.message_to_reviewers",
    "class.under_minimum",
    "kiln.crew_replied",
    "kiln.maker_replied",
    "kiln.ready_for_pickup",
    "kiln.ticket_deleted",
    "kiln.use_report_monthly",
    "tour.booked",
    "tour.visitor_changed",
    "tour.visitor_update",
    "tour.checked_in",
    "tour.trade",
    "tour.note_added",
    "tour.calendar_busy",
    "tour.calendar_broken",
    "tour.calendar_gone",
    "tour.calendar_unread",
    "guild.needs_attention",
    "cubbies.rented",
    "cubbies.payment_failed",
    "cubbies.rental_ended",
    "cubbies.rental_refunded",
    "cubbies.rental_started",
    "cubbies.rental_past_due",
    "cubbies.staff_rental_ended",
    "cubbies.rental_unfollowable",
    "cubbies.waitlist_opened",
    "guild_staff.welcome",
    "guild.invited",
    "membership.discord_reconnect",
    "council.notes_posted",
    "guild.mailing_list_unsubscribed",
    "council.meeting_reminder",
    "sell.piece_sold",
    "sell.piece_sold_admin",
    "sell.piece_receipt",
    "permission.granted",
    "polls.email_poll_live",
    "polls.email_poll_reminder",
}

# The five staff emails #524 moved off fixed address lists, pinned as a literal: who gets
# each one and whether their Email switch can stop it is the whole point of the ticket.
_STAFF_EMAIL_EVENTS = {
    "class_registration_admin_notice": ("New class registration", "Classes", Recipients.FOG_ADMINS, ChannelDefault.ON),
    "classes.duplicate_payment_alert": (
        "Duplicate class payment",
        "Classes",
        Recipients.FOG_ADMINS,
        ChannelDefault.FORCED,
    ),
    "classes.orphaned_payment_alert": (
        "Class payment needs a decision",
        "Classes",
        Recipients.FOG_ADMINS,
        ChannelDefault.FORCED,
    ),
    "classes.billing_review_alert": (
        "Class payment needs a billing review",
        "Billing",
        Recipients.BILLING_APPROVERS,
        ChannelDefault.FORCED,
    ),
    "billing.late_fee_orphan_payment": (
        "Orphaned late fee payment",
        "Billing",
        Recipients.BILLING_APPROVERS,
        ChannelDefault.FORCED,
    ),
    "membership.orientation_orphan_payment": (
        "Orphaned orientation payment",
        "Billing",
        Recipients.BILLING_APPROVERS,
        ChannelDefault.FORCED,
    ),
}


def describe_event_registry():
    def describe_seeding():
        def it_registers_every_legacy_trigger_plus_the_new_events():
            # Each trigger key still maps to an event; the brand-new keys are extra.
            assert len(registry.EVENTS) == len(triggers.TRIGGERS) + len(_BRAND_NEW_KEYS)

        def it_keeps_the_legacy_keys_as_a_subset():
            event_keys = {e.key for e in registry.EVENTS}
            trigger_keys = {t.key for t in triggers.TRIGGERS}
            assert trigger_keys <= event_keys
            assert _BRAND_NEW_KEYS <= event_keys

        def it_copies_label_description_and_category_for_unreplaced_triggers():
            # The announcement events are deliberately replaced (their resolver +
            # channels change); every OTHER trigger still mirrors the legacy copy.
            for trigger in triggers.TRIGGERS:
                if trigger.key in _NEW_KEYS:
                    continue
                event = get_event(trigger.key)
                assert event.label == trigger.label
                assert event.description == trigger.description
                assert event.category == trigger.category

    def describe_channels():
        def it_includes_in_app_on_for_every_per_recipient_event():
            # These member-email events are email-only (the invitee has no account; the
            # login-invite reaches someone who hasn't signed in; the Discord-guilds import
            # is a transactional email_to confirmation with no bell row), so the in-app
            # invariant holds for every event outside this set.
            # Discord-broadcast events have no in-app bell (they're @everyone channel posts),
            # and orientation.completed is one of them: the guild welcome belongs in the
            # guild's channel, not in every member's notification list.
            no_bell = {
                "member.invited",
                "member.login_invite",
                "discord_guilds_imported",
                "guild_welcome",
                # The Eventbrite buyer's finish link goes by email_to to an address that may have no account (#652).
                "classes.eventbrite_finish_registration",
                # A gift certificate's code and receipt go by email_to; either person may have no account (#1490).
                "billing.gift_certificate",
                "billing.gift_certificate_receipt",
                # A class order's receipt goes by email_to the buyer, who may have no account (#1671).
                "classes.order_receipt",
                # A Gift a Class seat's email goes by email_to its holder, who may have no account (#1703).
                "classes.gifted_seat",
                # A piece's receipt goes by email_to the address the Shopper gave Stripe Checkout (#1584).
                "sell.piece_receipt",
                # A facility tour visitor's emails go by email_to; most visitors have no account (#948).
                "tour.visitor_update",
                "voting.discord_reminder",
                "voting.results_discord",
                # A plain post to the portal alerts channel; the admin queue and Home carry the rest (#817).
                "class_review_overdue",
                "orientation.completed",
                # A poll's go-live email carries each member's own answer link; no bell or push (#1142).
                "polls.email_poll_live",
                "polls.email_poll_reminder",
                # The five #524 staff emails never had a bell; they stay email only.
                *_STAFF_EMAIL_EVENTS,
                # A waiting orientation request is a line in the lead's morning digest; the digest is the nudge (#1299).
                "orientation.waiting_to_lead",
                # Forced billing alerts, email only like the #524 staff emails: a gift certificate's payment
                # went back, and a piece sale's gift code came up short.
                "billing.gift_certificate_reversed",
                "sell.gift_code_short",
                # A fine's notice and invoice are their email alone: a bell would claim one that failed (#1676).
                "billing.fine_notice",
                "billing.fine_invoice",
                # A Council Meeting reminder is an email the guild officers can turn off, no bell (#1737).
                "council.meeting_reminder",
                # The Monthly Update is an email with its own row, no bell (#1778).
                "member_portal.monthly_update",
            }
            for event in registry.EVENTS:
                if event.key in no_bell:
                    assert event.channel(Channel.IN_APP) is None
                    continue
                spec = event.channel(Channel.IN_APP)
                assert spec is not None
                assert spec.default is ChannelDefault.ON

        def it_forces_email_when_a_trigger_declares_force_email():
            # No shipping trigger sets force_email anymore, but the seed translation still
            # honors the flag: a forced trigger seeds an EMAIL channel with the FORCED default.
            forced = triggers.Trigger(
                key="forced_probe", label="Probe", description="d", category="Security", force_email=True
            )
            email = next(spec for spec in registry._channels_from_trigger(forced) if spec.channel is Channel.EMAIL)
            assert email.default is ChannelDefault.FORCED
            assert email.is_forced

        def it_forces_email_for_the_member_invite():
            # member.invited is a forced email (the invitee must receive it).
            spec = get_event("member.invited").channel(Channel.EMAIL)
            assert spec is not None
            assert spec.is_forced

        def it_defaults_email_off_for_non_default_triggers():
            # class_reminder has email_default=False in the legacy catalogue.
            spec = get_event("class_reminder").channel(Channel.EMAIL)
            assert spec is not None
            assert spec.default is ChannelDefault.OFF
            assert not spec.is_forced

        def it_declares_no_email_channel_when_a_trigger_sets_no_email():
            # The no_email flag suppresses the EMAIL channel entirely — the trigger seeds
            # in-app + push + Discord DM only. (Both branches of the email guard are exercised:
            # this one skips EMAIL; the force/default tests above append it.)
            silent = triggers.Trigger(
                key="silent_probe", label="Probe", description="d", category="Guilds", no_email=True
            )
            channels = registry._channels_from_trigger(silent)
            assert all(spec.channel is not Channel.EMAIL for spec in channels)
            assert any(spec.channel is Channel.IN_APP for spec in channels)

        def it_gives_guild_joined_no_email_channel():
            # guild_joined is the first spine event to declare no_email — its welcome email
            # was removed, so the in-app notice + push + Discord DM are its only channels.
            assert get_event("guild_joined").channel(Channel.EMAIL) is None
            assert get_event("guild_joined").has_channel(Channel.IN_APP)

        def it_offers_push_on_every_in_app_event():
            # Every event that writes an in-app bell row also OFFERS Push (a toggle);
            # events with no bell (forced-email / broadcast-only) declare no Push channel.
            for event in registry.EVENTS:
                push = event.channel(Channel.PUSH)
                if event.channel(Channel.IN_APP) is None:
                    assert push is None
                else:
                    assert push is not None

        def it_defaults_push_on_only_for_the_important_set():
            # Push defaults ON exactly for the curated "relatively important" events; every
            # other event that offers Push defaults OFF (available but quiet).
            on = {
                event.key
                for event in registry.EVENTS
                if (spec := event.channel(Channel.PUSH)) is not None and spec.default is ChannelDefault.ON
            }
            assert on == registry._PUSH_ON_BY_DEFAULT
            assert registry.get_event("class_cancelled").channel(Channel.PUSH).default is ChannelDefault.ON
            # routine / FYI notices stay OFF by default (offered, not forced on)
            for quiet in ("cubbies.rental_started", "orientation_requested"):
                spec = registry.get_event(quiet).channel(Channel.PUSH)
                assert spec is not None
                assert spec.default is ChannelDefault.OFF

        def it_broadcasts_announcements_and_releases_on_discord():
            for key in (
                "guild_announcement",
                "site_announcement",
                "release.published",
                # New bookings post to the #reservations channel (site-config pinned).
                "equipment.reservation_made",
            ):
                assert get_event(key).has_channel(Channel.DISCORD)

        def it_keeps_only_rows_whose_event_is_still_registered_in_order():
            from types import SimpleNamespace

            from core.events.registry import registered_rows

            rows = [
                SimpleNamespace(event_key="class_review_requested"),
                SimpleNamespace(event_key="meeting.item_proposed"),
                SimpleNamespace(event_key="event.submitted"),
            ]
            assert [row.event_key for row in registered_rows(rows)] == ["class_review_requested", "event.submitted"]

        def it_registers_no_request_a_change_event():
            # #1186: instructors change their own dates; nobody asks an admin.
            with pytest.raises(KeyError):
                get_event("class_change_requested")

        def it_registers_none_of_the_retired_meeting_workspace_events():
            # #1113: proposals, their decisions and minutes approvals are gone.
            for key in (
                "meeting.item_proposed",
                "meeting.item_decided",
                "meeting.minutes_approved",
                "meeting.council_minutes_approved",
            ):
                with pytest.raises(KeyError):
                    get_event(key)

    def describe_resolvers():
        def it_assigns_a_resolver_reference_to_every_event():
            for event in registry.EVENTS:
                assert isinstance(event.recipient, Recipients)

        def it_routes_class_review_to_guild_leadership_or_class_approvers():
            assert get_event("class_review_requested").recipient is Recipients.GUILD_LEADERSHIP_OR_CLASS_APPROVERS

        def it_has_no_admin_sign_off_event_after_a_guild_lead_approves():
            """A guild lead's approval publishes the class (#1183); nothing asks an admin after it."""
            with pytest.raises(KeyError):
                get_event("class_validation_requested")

        @pytest.mark.parametrize(
            "key",
            ["instructor_application_received", "instructor_application_approved", "instructor_application_declined"],
        )
        def it_has_no_teaching_application_event_left(key):
            """Becoming an instructor is self serve (#1295): nobody applies, so nobody is asked or answered."""
            with pytest.raises(KeyError):
                get_event(key)

        def it_routes_the_move_notice_to_the_registrant():
            assert get_event("registration_moved").recipient is Recipients.REGISTRANT

        def it_routes_orientation_requested_to_orienters_or_equipment_managers():
            # Composed for equipment-owned orientations: equipment in context routes
            # to the equipment's managers; a guild context keeps the orientor fan-out.
            assert get_event("orientation_requested").recipient is Recipients.GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS

        def it_routes_login_invite_to_single_user():
            assert get_event("member.login_invite").recipient is Recipients.SINGLE_USER

        def it_routes_new_member_joined_to_fog_admins():
            assert get_event("new_member_joined").recipient is Recipients.FOG_ADMINS

    def describe_activity_kind():
        def it_maps_known_triggers_to_their_activity_kind():
            assert get_event("new_member_joined").activity_kind == "member_signup"
            assert get_event("tab_charged").activity_kind == "tab_charged"

        def it_leaves_activity_kind_none_when_no_log_exists():
            assert get_event("class_reminder").activity_kind is None

        def it_leaves_activity_kind_none_when_classes_cmsactivity_mirror_owns_the_site_row():
            # These classes events write their SiteActivity via the CmsActivity mirror
            # (classes.activity._SITE_KIND_MAP), so emit must NOT log a duplicate.
            assert get_event("registration_confirmed").activity_kind is None
            assert get_event("waitlist_confirmed").activity_kind is None
            assert get_event("class_review_requested").activity_kind is None
            assert get_event("instructor_class_approved").activity_kind is None

    def describe_get_event():
        def it_returns_the_event_for_a_known_key():
            assert get_event("class_reminder").key == "class_reminder"

        def it_raises_keyerror_for_an_unknown_key():
            with pytest.raises(KeyError):
                get_event("does_not_exist")

    def describe_eventtype_helpers():
        def it_reports_declared_channels():
            assert get_event("class_reminder").has_channel(Channel.EMAIL)

        def it_reports_undeclared_channels_as_absent():
            assert not get_event("class_reminder").has_channel(Channel.DISCORD)

        def it_lists_channels_in_declared_order():
            # site_announcement REPLACES the seed to add the Discord broadcast channel, and
            # _with_push appends Push last — so the list is declaration order, not a sort.
            assert get_event("site_announcement").channel_list == [
                Channel.IN_APP,
                Channel.EMAIL,
                Channel.DISCORD,
                Channel.PUSH,
            ]


def describe_the_staff_emails_from_524():
    def it_registers_each_with_its_audience_and_one_email_channel():
        for key, (label, category, recipient, email_default) in _STAFF_EMAIL_EVENTS.items():
            event = get_event(key)
            assert (event.label, event.category, event.recipient) == (label, category, recipient), key
            # Email only: no bell, so _with_push adds no Push, and no Discord.
            assert event.channels == (registry.ChannelSpec(Channel.EMAIL, email_default),), key
            assert event.activity_kind is None, key


def describe_the_class_review_row():
    def it_reads_as_the_email_subject_and_names_both_reviewers():
        event = get_event("class_review_requested")
        assert event.label == "Class review request"
        assert event.description == (
            "An instructor submitted a class for review. The guild lead and the staff they switched on as "
            "Class Reviewers review their guild's classes; CMS Administrators review classes with no guild lead."
        )


def describe_the_orientation_request_row():
    def it_forces_the_email_so_the_orientor_who_acts_always_gets_it():
        # #1127: the request reaches only the Orientors who must act on it, so its email is
        # essential like other booking mail. Push and Discord DM stay the person's choice.
        event = get_event("orientation_requested")
        email = event.channel(Channel.EMAIL)
        assert email is not None
        assert email.default is ChannelDefault.FORCED
        assert event.channel(Channel.PUSH).default is not ChannelDefault.FORCED
        assert event.channel(Channel.DISCORD_DM).default is ChannelDefault.OFF
        assert get_event("orientation.message_to_orientors").channel(Channel.EMAIL).default is ChannelDefault.ON


def describe_the_orientation_confirmed_row():
    def it_goes_to_the_lead_and_the_co_leads():
        # #1134: Co-Leads hear the outcome too; GUILD_LEAD stays lead only for guild_joined.
        assert get_event("orientation.confirmed_to_lead").recipient is Recipients.GUILD_LEAD_AND_CO_LEADS
        assert get_event("guild_joined").recipient is Recipients.GUILD_LEAD


def describe_the_automation_failed_alert():
    def it_reaches_the_webmasters_on_the_bell_email_and_push_by_default():
        event = get_event("automation.failed")
        assert (event.label, event.category, event.recipient) == (
            "Automation failed (webmaster alert)",
            "Membership",
            Recipients.WEBMASTERS,
        )
        assert event.channels == (
            registry.ChannelSpec(Channel.IN_APP, ChannelDefault.ON),
            registry.ChannelSpec(Channel.EMAIL, ChannelDefault.ON),
            registry.ChannelSpec(Channel.PUSH, ChannelDefault.ON),
        )
        assert event.activity_kind is None

    def it_reads_as_a_sentence_after_sent_when_on_the_emails_tab(db, client, django_user_model):
        # The tab builds "Sent when <description, first letter lowered>"; pin what it renders.
        django_user_model.objects.create_superuser(username="emails_tab", email="emails_tab@x.com", password="p")
        client.login(username="emails_tab", password="p")
        body = client.get(f"{reverse('hub_admin_site_settings')}?tab=emails").content.decode()
        assert (
            "<strong>When:</strong> Sent when an automation, such as the reminder emails, failed to run. "
            "At most one alert a day per automation.</span>"
        ) in body
