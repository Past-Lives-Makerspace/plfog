from django.urls import path
from django.views.generic import RedirectView

from billing import gift_certificate_views

from . import (
    admin_home_views,
    council_notes_views,
    guild_mailing_list_views,
    monthly_update_views,
    council_reminders_views,
    announcement_admin_views,
    cubby_rental_views,
    cubby_staff_views,
    cubby_views,
    cubby_waitlist_views,
    day_off_views,
    discord_views,
    door_code_views,
    equipment_access_views,
    equipment_session_views,
    equipment_views,
    event_admin_views,
    event_media_views,
    feedback_views,
    fine_views,
    checkout_views,
    growth_views,
    guild_invite_views,
    guild_members_views,
    guild_teacher_views,
    leadership_views,
    location_views,
    manage_bookings,
    member_actions,
    membership_views,
    notification_views,
    orientations_views,
    own_password,
    permission_setup_views,
    reserve_views,
    search_views,
    spotlight_views,
    staff_onboarding_views,
    thread_views,
    usage_views,
    views,
    whats_new_views,
    wiki_views,
)

urlpatterns = [
    path("guilds/voting/", views.guild_voting, name="hub_guild_voting"),
    path("guilds/voting/history/", views.snapshot_history, name="hub_snapshot_history"),
    path("guilds/voting/history/<int:pk>/", views.snapshot_detail, name="hub_snapshot_detail"),
    path("members/", views.member_directory, name="hub_member_directory"),
    path("members/<int:pk>/actions/", member_actions.hub_member_actions, name="hub_member_actions"),
    path(
        "members/<int:pk>/actions/<slug:action>/",
        member_actions.hub_member_action_guild,
        name="hub_member_action_guild",
    ),
    path("leadership/", views.leadership_directory, name="hub_leadership_directory"),
    # The guild directory, members only (#1616).
    path("guilds/", views.guild_directory, name="hub_guild_directory"),
    # Old numeric guild URLs (already shared in Discord/emails) 301 → the slug URL.
    path("guilds/<int:pk>/", views.guild_detail_redirect, name="hub_guild_detail_by_id"),
    path("guilds/<slug:slug>/", views.guild_detail, name="hub_guild_detail"),
    path("guilds/<slug:slug>/announcements/", views.guild_announcements, name="hub_guild_announcements"),
    path("guilds/<int:pk>/edit/", views.guild_edit, name="hub_guild_edit"),
    # --- Guild cubbies (#977): the staff manager; unit and cubby URLs carry no guild, it is read from the record ---
    path("cubbies/", cubby_views.hub_cubbies_home, name="hub_cubbies_home"),
    path("guilds/<int:pk>/cubbies/", cubby_views.hub_guild_cubbies, name="hub_guild_cubbies"),
    path("guilds/<int:pk>/cubbies/pricing/", cubby_views.hub_guild_cubbies_pricing, name="hub_guild_cubbies_pricing"),
    path(
        "guilds/<int:pk>/cubbies/stripe/link/",
        cubby_views.hub_guild_stripe_account_link,
        name="hub_guild_stripe_account_link",
    ),
    path(
        "guilds/<int:pk>/cubbies/stripe/remove/",
        cubby_views.hub_guild_stripe_account_remove,
        name="hub_guild_stripe_account_remove",
    ),
    # --- Rentals (#979): the staff list, Assign a Cubby, End Rental and the CSV; 404 to anyone who does not run the guild ---
    path(
        "guilds/<int:pk>/cubbies/rentals/",
        cubby_staff_views.hub_guild_cubbies_rentals,
        name="hub_guild_cubbies_rentals",
    ),
    path(
        "guilds/<int:pk>/cubbies/rentals.csv",
        cubby_staff_views.hub_guild_cubbies_rentals_csv,
        name="hub_guild_cubbies_rentals_csv",
    ),
    path(
        "guilds/<int:pk>/cubbies/rentals/assign/",
        cubby_staff_views.hub_guild_cubby_assign,
        name="hub_guild_cubby_assign",
    ),
    path("cubbies/rentals/<int:rental_pk>/end/", cubby_staff_views.hub_cubby_rental_end, name="hub_cubby_rental_end"),
    # --- Link Existing Subscription (#1533): an open cubby's page of the guild account's live subscriptions ---
    path("cubbies/<int:cubby_pk>/link/", cubby_staff_views.hub_cubby_link, name="hub_cubby_link"),
    # --- The cubby waitlist (#980): join and leave from the Cubbies tab, staff Remove from Rentals ---
    path(
        "guilds/<int:pk>/cubbies/waitlist/join/",
        cubby_waitlist_views.hub_cubby_waitlist_join,
        name="hub_cubby_waitlist_join",
    ),
    path(
        "guilds/<int:pk>/cubbies/waitlist/leave/",
        cubby_waitlist_views.hub_cubby_waitlist_leave,
        name="hub_cubby_waitlist_leave",
    ),
    path(
        "cubbies/waitlist/<int:entry_pk>/remove/",
        cubby_waitlist_views.hub_cubby_waitlist_remove,
        name="hub_cubby_waitlist_remove",
    ),
    path(
        "guilds/<int:pk>/cubbies/settings/save/",
        cubby_views.hub_guild_cubbies_settings_save,
        name="hub_guild_cubbies_settings_save",
    ),
    path("guilds/<int:pk>/cubbies/units/add/", cubby_views.hub_shelf_unit_add, name="hub_shelf_unit_add"),
    path("cubbies/units/<int:unit_pk>/save/", cubby_views.hub_shelf_unit_save, name="hub_shelf_unit_save"),
    path("cubbies/units/<int:unit_pk>/archive/", cubby_views.hub_shelf_unit_archive, name="hub_shelf_unit_archive"),
    path("cubbies/units/<int:unit_pk>/restore/", cubby_views.hub_shelf_unit_restore, name="hub_shelf_unit_restore"),
    path("cubbies/units/<int:unit_pk>/add/", cubby_views.hub_cubby_add, name="hub_cubby_add"),
    path("cubbies/<int:cubby_pk>/", cubby_views.hub_cubby_edit, name="hub_cubby_edit"),
    path("cubbies/<int:cubby_pk>/archive/", cubby_views.hub_cubby_archive, name="hub_cubby_archive"),
    path("cubbies/<int:cubby_pk>/restore/", cubby_views.hub_cubby_restore, name="hub_cubby_restore"),
    path("cubbies/<int:cubby_pk>/photo/delete/", cubby_views.hub_cubby_photo_delete, name="hub_cubby_photo_delete"),
    # --- Renting a cubby (#978): the rent sheet, Stripe's return and cancel pages, the Your Cubby buttons ---
    path("cubbies/<int:cubby_pk>/rent/", cubby_rental_views.hub_cubby_rent, name="hub_cubby_rent"),
    path("cubbies/<int:cubby_pk>/rent/sheet/", cubby_rental_views.hub_cubby_rent_sheet, name="hub_cubby_rent_sheet"),
    path(
        "cubbies/checkout/<str:token>/", cubby_rental_views.hub_cubby_checkout_return, name="hub_cubby_checkout_return"
    ),
    path(
        "cubbies/checkout/<str:token>/cancelled/",
        cubby_rental_views.hub_cubby_checkout_cancelled,
        name="hub_cubby_checkout_cancelled",
    ),
    path(
        "cubbies/rentals/<int:rental_pk>/amount/",
        cubby_rental_views.hub_cubby_rental_amount,
        name="hub_cubby_rental_amount",
    ),
    path(
        "cubbies/rentals/<int:rental_pk>/cancel/",
        cubby_rental_views.hub_cubby_rental_cancel,
        name="hub_cubby_rental_cancel",
    ),
    path(
        "cubbies/rentals/<int:rental_pk>/keep/", cubby_rental_views.hub_cubby_rental_keep, name="hub_cubby_rental_keep"
    ),
    path(
        "cubbies/rentals/<int:rental_pk>/payment/",
        cubby_rental_views.hub_cubby_rental_portal,
        name="hub_cubby_rental_portal",
    ),
    path(
        "cubbies/rentals/<int:rental_pk>/payment/return/",
        cubby_rental_views.hub_cubby_rental_portal_return,
        name="hub_cubby_rental_portal_return",
    ),
    path("guilds/<int:pk>/orientations/", views.guild_orientations, name="hub_guild_orientations"),
    # The Members tab's Mark Oriented and Remove Orientation (#1735).
    path(
        "guilds/<int:pk>/members/mark-oriented/",
        guild_members_views.hub_guild_mark_oriented,
        name="hub_guild_mark_oriented",
    ),
    path(
        "guilds/<int:pk>/members/records/<int:record_pk>/remove/",
        guild_members_views.hub_guild_orientation_record_remove,
        name="hub_guild_orientation_record_remove",
    ),
    path("guilds/<int:pk>/qr.<str:fmt>/", views.guild_qr_download, name="hub_guild_qr"),
    path("guilds/<int:pk>/flyer/", views.guild_flyer, name="hub_guild_flyer"),
    path("guilds/<int:pk>/donate-qr.<str:fmt>/", views.guild_donate_qr_download, name="hub_guild_donate_qr"),
    path("guilds/<int:pk>/donate-flyer/", views.guild_donate_flyer, name="hub_guild_donate_flyer"),
    path("guilds/<int:pk>/delete/", views.guild_delete, name="hub_guild_delete"),
    path("guilds/<int:pk>/visibility/save/", views.guild_visibility_save, name="hub_guild_visibility_save"),
    path("hero-adjust/", views.hub_hero_adjust, name="hub_hero_adjust"),
    path("guilds/<int:pk>/banner/delete/", views.guild_banner_delete, name="hub_guild_banner_delete"),
    path("guilds/<int:pk>/orientation/edit/", views.guild_orientation_edit, name="hub_guild_orientation_edit"),
    path(
        "guilds/<int:pk>/orientation/types/save/",
        views.guild_orientation_types_save,
        name="hub_guild_orientation_types_save",
    ),
    path(
        "guilds/<int:pk>/orientation/hours/save/",
        views.guild_orientation_hours_save,
        name="hub_guild_orientation_hours_save",
    ),
    path(
        "guilds/<int:pk>/orientation/hours/form/",
        views.guild_orientation_hours_form,
        name="hub_guild_orientation_hours_form",
    ),
    # The old Days Off modal (#767): each route redirects to My Hours' Days Off since #1300.
    path(
        "guilds/<int:pk>/orientation/days-off/",
        day_off_views.old_days_off,
        name="hub_guild_orientation_days_off",
    ),
    path(
        "guilds/<int:pk>/orientation/days-off/preview/",
        day_off_views.old_days_off,
        name="hub_guild_orientation_day_off_preview",
    ),
    path(
        "guilds/<int:pk>/orientation/days-off/save/",
        day_off_views.old_days_off,
        name="hub_guild_orientation_day_off_save",
    ),
    path(
        "guilds/<int:pk>/orientation/days-off/<int:day_off_pk>/delete/",
        day_off_views.old_days_off,
        name="hub_guild_orientation_day_off_delete",
    ),
    path(
        "guilds/<int:pk>/studio-hours/save/",
        views.guild_studio_hours_save,
        name="hub_guild_studio_hours_save",
    ),
    path("guilds/<int:pk>/lead/set/", views.guild_lead_set, name="hub_guild_lead_set"),
    path("guilds/<int:pk>/staff/add/", views.guild_staff_add, name="hub_guild_staff_add"),
    path("guilds/<int:pk>/staff/order/", views.guild_staff_order, name="hub_guild_staff_order"),
    path("guilds/<int:pk>/staff/sections/add/", views.guild_staff_heading_add, name="hub_guild_staff_heading_add"),
    path(
        "guilds/<int:pk>/staff/sections/<int:heading_pk>/rename/",
        views.guild_staff_heading_rename,
        name="hub_guild_staff_heading_rename",
    ),
    path(
        "guilds/<int:pk>/staff/sections/<int:heading_pk>/remove/",
        views.guild_staff_heading_delete,
        name="hub_guild_staff_heading_delete",
    ),
    path(
        "guilds/<int:pk>/staff/<int:staff_pk>/remove/",
        views.guild_staff_remove,
        name="hub_guild_staff_remove",
    ),
    path(
        "guilds/<int:pk>/staff/<int:member_pk>/class-reviewer/",
        views.guild_staff_class_reviewer,
        name="hub_guild_staff_class_reviewer",
    ),
    path(
        "guilds/<int:pk>/orientation/slots/add/",
        views.guild_orientation_slot_add,
        name="hub_guild_orientation_slot_add",
    ),
    path(
        "guilds/<int:pk>/orientation/slots/<int:slot_pk>/space/",
        views.guild_orientation_slot_space,
        name="hub_guild_orientation_slot_space",
    ),
    path(
        "guilds/<int:pk>/orientation/slots/<int:slot_pk>/cancel/",
        views.guild_orientation_slot_cancel,
        name="hub_guild_orientation_slot_cancel",
    ),
    path(
        "guilds/<int:pk>/orientation/times/bulk-cancel/",
        views.guild_orientation_times_bulk_cancel,
        name="hub_guild_orientation_times_bulk_cancel",
    ),
    path("guilds/<int:pk>/orientation/", views.orientation_info, name="hub_orientation_info"),
    path("guilds/<int:pk>/calendar/events/", views.guild_calendar_events_partial, name="hub_guild_calendar_events"),
    path(
        "guilds/<int:pk>/orientation/request-custom/",
        views.guild_orientation_request_custom,
        name="hub_guild_orientation_request_custom",
    ),
    path("orientation/slots/<int:slot_pk>/book/", views.orientation_book, name="hub_orientation_book"),
    path(
        "orientation/blocks/<int:block_pk>/starts/<int:type_pk>/",
        views.orientation_block_starts,
        name="hub_orientation_block_starts",
    ),
    path(
        "orientation/blocks/<int:block_pk>/book/",
        views.orientation_block_book,
        name="hub_orientation_block_book",
    ),
    path(
        "orientation/blocks/<int:block_pk>/cancel/",
        views.orientation_block_cancel,
        name="hub_orientation_block_cancel",
    ),
    path("orientation/bills/<int:booking_pk>/", orientations_views.hub_orientation_bill, name="hub_orientation_bill"),
    path(
        "orientation/bills/<int:booking_pk>/pay/",
        orientations_views.hub_orientation_bill_pay,
        name="hub_orientation_bill_pay",
    ),
    path(
        "orientation/bills/<int:booking_pk>/resend/",
        orientations_views.hub_orientation_bill_resend,
        name="hub_orientation_bill_resend",
    ),
    path(
        "orientation/bills/<int:booking_pk>/cancel/",
        orientations_views.hub_orientation_bill_cancel,
        name="hub_orientation_bill_cancel",
    ),
    path(
        "orientation/bills/return/<str:token>/",
        orientations_views.hub_orientation_bill_return,
        name="hub_orientation_bill_return",
    ),
    path(
        "orientation/bills/cancelled/<str:token>/",
        orientations_views.hub_orientation_bill_checkout_cancelled,
        name="hub_orientation_bill_checkout_cancelled",
    ),
    path("orientation/bookings/<int:booking_pk>/", views.orientation_booking, name="hub_orientation_booking"),
    path("orientation/bookings/<int:booking_pk>/messages/", views.orientation_message, name="hub_orientation_message"),
    path("orientation/bookings/<int:booking_pk>/respond/", views.orientation_respond, name="hub_orientation_respond"),
    path(
        "orientation/bookings/<int:booking_pk>/lead-cancel/",
        views.orientation_lead_cancel,
        name="hub_orientation_lead_cancel",
    ),
    path(
        "orientation/bookings/<int:booking_pk>/move/",
        views.orientation_move,
        name="hub_orientation_move",
    ),
    path(
        "orientation/bookings/<int:booking_pk>/new-time/",
        views.orientation_proposal_answer,
        name="hub_orientation_proposal_answer",
    ),
    path(
        "orientation/bookings/<int:booking_pk>/change/",
        views.orientation_change_mine,
        name="hub_orientation_change_mine",
    ),
    path(
        "orientation/bookings/<int:booking_pk>/change/keep/",
        views.orientation_change_keep,
        name="hub_orientation_change_keep",
    ),
    path(
        "orientation/bookings/<int:booking_pk>/cancel/",
        views.orientation_cancel_mine,
        name="hub_orientation_cancel_mine",
    ),
    path("orientation/act/<str:token>/", views.orientation_action, name="hub_orientation_action"),
    path(
        "orientation/checkout/return/<str:token>/",
        views.orientation_checkout_return,
        name="hub_orientation_checkout_return",
    ),
    path(
        "orientation/checkout/cancelled/<str:token>/",
        views.orientation_checkout_cancelled,
        name="hub_orientation_checkout_cancelled",
    ),
    path(
        "orientation/checkout/<int:booking_pk>/cancel-hold/",
        views.orientation_checkout_cancel_hold,
        name="hub_orientation_checkout_cancel_hold",
    ),
    path(
        "orientation/checkout/<int:booking_pk>/resume/",
        views.orientation_checkout_resume,
        name="hub_orientation_checkout_resume",
    ),
    # Late cancellation fees (#456): the fee's own page with its Pay button (what emails
    # link), the Pay POST that mints a Checkout, and the Stripe return and cancelled landings.
    path("late-fees/<int:pk>/", views.hub_late_fee_detail, name="hub_late_fee_detail"),
    path("late-fees/<int:pk>/pay/", views.hub_late_fee_pay, name="hub_late_fee_pay"),
    path("late-fees/<int:pk>/waive/", views.hub_late_fee_waive, name="hub_late_fee_waive"),
    path("late-fees/return/<str:token>/", views.hub_late_fee_return, name="hub_late_fee_return"),
    path(
        "late-fees/cancelled/<str:token>/",
        views.hub_late_fee_checkout_cancelled,
        name="hub_late_fee_checkout_cancelled",
    ),
    # Fines (#1676): writing one, its page, and each move between its states.
    path("fines/new/", fine_views.hub_fine_new, name="hub_fine_new"),
    path("manage/violations/", fine_views.hub_violation_register, name="hub_violation_register"),
    path("fines/preview/", fine_views.hub_fine_preview, name="hub_fine_preview"),
    path("fines/history/", fine_views.hub_fine_history, name="hub_fine_history"),
    path("fines/<int:pk>/", fine_views.hub_fine, name="hub_fine"),
    path("fines/<int:pk>/edit/", fine_views.hub_fine_edit, name="hub_fine_edit"),
    path("fines/<int:pk>/photo/", fine_views.hub_fine_photo, name="hub_fine_photo"),
    path("fines/<int:pk>/send/", fine_views.hub_fine_send, name="hub_fine_send"),
    path("fines/<int:pk>/approve/", fine_views.hub_fine_approve, name="hub_fine_approve"),
    path("fines/<int:pk>/delete/", fine_views.hub_fine_delete, name="hub_fine_delete"),
    path("fines/<int:pk>/cancel/", fine_views.hub_fine_cancel, name="hub_fine_cancel"),
    path("fines/<int:pk>/contest/", fine_views.hub_fine_contest, name="hub_fine_contest"),
    path("fines/<int:pk>/decide/", fine_views.hub_fine_decide, name="hub_fine_decide"),
    path("fines/<int:pk>/hold/", fine_views.hub_fine_hold, name="hub_fine_hold"),
    path("fines/<int:pk>/work/<int:work_pk>/", fine_views.hub_fine_mark_work, name="hub_fine_mark_work"),
    path("fines/<int:pk>/pay/", fine_views.hub_fine_pay, name="hub_fine_pay"),
    path("fines/<int:pk>/return/", fine_views.hub_fine_return, name="hub_fine_return"),
    # The Orientations page (#502) and its Bookings tab (#626); manage/ is the old dashboard, now a redirect to the tab.
    path("orientations/", orientations_views.hub_orientations, name="hub_orientations"),
    path("orientations/bookings/", orientations_views.hub_orientations_bookings, name="hub_orientations_bookings"),
    # The Discounts tab (#1856): the report, its CSV and its print page.
    path("orientations/discounts/", orientations_views.hub_orientation_discounts, name="hub_orientation_discounts"),
    path(
        "orientations/discounts/csv/",
        orientations_views.hub_orientation_discounts_csv,
        name="hub_orientation_discounts_csv",
    ),
    path(
        "orientations/discounts/print/",
        orientations_views.hub_orientation_discounts_print,
        name="hub_orientation_discounts_print",
    ),
    path("orientations/add/", orientations_views.hub_orientation_add, name="hub_orientation_add"),
    path(
        "orientations/calendar/events/",
        orientations_views.hub_orientations_calendar_events,
        name="hub_orientations_calendar_events",
    ),
    path(
        "orientations/types/<int:pk>/photo/delete/",
        orientations_views.hub_orientation_type_photo_delete,
        name="hub_orientation_type_photo_delete",
    ),
    # The orientation QR sheet (#631): the stable permalink its QR encodes, the flyer and the downloads.
    path(
        "orientations/types/<int:pk>/",
        orientations_views.hub_orientation_type_permalink,
        name="hub_orientation_type_permalink",
    ),
    path(
        "orientations/types/<int:pk>/flyer/",
        orientations_views.hub_orientation_type_flyer,
        name="hub_orientation_type_flyer",
    ),
    path(
        "orientations/types/<int:pk>/qr.<str:fmt>/",
        orientations_views.hub_orientation_type_qr,
        name="hub_orientation_type_qr",
    ),
    path("orientations/manage/", views.orientations_dashboard, name="hub_orientations_dashboard"),
    # The Manage Bookings home (#768): one page for everyone who runs orientations or equipment.
    path("manage/bookings/", manage_bookings.hub_manage_bookings, name="hub_manage_bookings"),
    path("orientations/manage/export/", views.orientations_export, name="hub_orientations_export"),
    path("orientations/manage/add-member/", views.orientation_add_member, name="hub_orientation_add_member"),
    path("orientations/manage/records/", orientations_views.hub_orientation_record, name="hub_orientation_record"),
    path(
        "orientations/manage/records/<int:pk>/remove/",
        orientations_views.hub_orientation_record_remove,
        name="hub_orientation_record_remove",
    ),
    path(
        "orientations/manage/bookings/<int:booking_pk>/toggle-completed/",
        views.orientation_toggle_completed,
        name="hub_orientation_toggle_completed",
    ),
    path(
        "orientations/manage/bookings/<int:booking_pk>/no-show/",
        views.orientation_no_show,
        name="hub_orientation_no_show",
    ),
    path(
        "guilds/<int:pk>/images/<int:image_pk>/delete/",
        views.guild_image_delete,
        name="hub_guild_image_delete",
    ),
    path(
        "guilds/<int:pk>/images/upload/",
        views.guild_image_upload,
        name="hub_guild_image_upload",
    ),
    path(
        "guilds/<int:pk>/images/reorder/",
        views.guild_image_reorder,
        name="hub_guild_image_reorder",
    ),
    path(
        "guilds/<int:pk>/images/<int:image_pk>/alt/",
        views.guild_image_alt_update,
        name="hub_guild_image_alt",
    ),
    path(
        "guilds/<int:pk>/announcements/<int:announcement_pk>/delete/",
        views.guild_announcement_delete,
        name="hub_guild_announcement_delete",
    ),
    path(
        "guilds/<int:pk>/announcements/<int:announcement_pk>/edit/",
        views.guild_announcement_edit,
        name="hub_guild_announcement_edit",
    ),
    # Staff / leadership tools hub (Email Members, orientations, push diagnostics).
    path("tools/", views.hub_admin_tools, name="hub_admin_tools"),
    # Push notification diagnostics (admin-only): inspect a member's devices, send a test push.
    path("announcements/push-test/", views.hub_push_test, name="hub_push_test"),
    # The Email Members page (#920; the sending feature was called Announcements): drafts and sent,
    # shared by everyone who may address each audience. The path keeps its old name, so every link
    # in an email or notification already sent still lands.
    path("announcements/", views.announcements_overview, name="hub_announcements"),
    # The Monthly Update page (#1778): the path and name kept from the Release Update page (#922).
    path("announcements/release/", monthly_update_views.monthly_update, name="hub_email_members_release"),
    path("mailing-lists/", views.manage_mailing_lists, name="hub_mailing_lists"),
    path("announcements/sent/<int:pk>/", views.announcement_sent, name="hub_announcement_sent"),
    path("announcements/sent/<int:pk>/progress/", views.announcement_progress, name="hub_announcement_progress"),
    path(
        "announcements/sent/<int:pk>/recipients/",
        views.announcement_recipients,
        name="hub_announcement_recipients",
    ),
    # Announcement compose wizard (admins: site-wide; guild leads/staff: their guilds).
    path("announcements/compose/", views.hub_compose, name="hub_compose"),
    path("announcements/compose/preview/", views.hub_compose_preview, name="hub_compose_preview"),
    path("announcements/compose/count/", views.hub_compose_count, name="hub_compose_count"),
    path("announcements/compose/site-add/", views.hub_compose_site_add, name="hub_compose_site_add"),
    path("announcements/compose/add/", views.hub_compose_add_addresses, name="hub_compose_add_addresses"),
    path("announcements/compose/test/", views.hub_compose_test, name="hub_compose_test"),
    path("announcements/compose/poll-test/", views.hub_compose_poll_test, name="hub_compose_poll_test"),
    path("announcements/compose/push-test/", views.hub_compose_push_test, name="hub_compose_push_test"),
    path("announcements/compose/save/", views.hub_compose_save_draft, name="hub_compose_save_draft"),
    path("announcements/compose/send/", views.hub_compose_send, name="hub_compose_send"),
    path("announcements/compose/<int:draft_pk>/", views.hub_compose, name="hub_compose_resume"),
    path(
        "announcements/compose/<int:draft_pk>/delete/",
        views.hub_compose_delete_draft,
        name="hub_compose_delete_draft",
    ),
    path("guilds/<int:pk>/join/", views.guild_join, name="hub_guild_join"),
    path("guilds/<int:pk>/leave/", views.guild_leave, name="hub_guild_leave"),
    path("guilds/<int:pk>/invite/", guild_invite_views.hub_guild_invite_panel, name="hub_guild_invite_panel"),
    path("guilds/<int:pk>/invite/send/", guild_invite_views.hub_guild_invite_send, name="hub_guild_invite_send"),
    path(
        "guilds/invites/<int:pk>/accept/",
        guild_invite_views.hub_guild_invite_accept,
        name="hub_guild_invite_accept",
    ),
    path("guilds/<int:pk>/emails/save/", views.guild_emails_save, name="hub_guild_emails_save"),
    path("guilds/<int:pk>/welcome-email/test/", views.guild_welcome_test, name="hub_guild_welcome_test"),
    path("guilds/<int:pk>/welcome-email/preview/", views.guild_welcome_preview, name="hub_guild_welcome_preview"),
    path(
        "guilds/<int:pk>/reservations/save/",
        views.guild_reservations_settings_save,
        name="hub_guild_reservations_settings_save",
    ),
    path(
        "guilds/<int:pk>/teachers/save/",
        guild_teacher_views.guild_teachers_settings_save,
        name="hub_guild_teachers_settings_save",
    ),
    path(
        "guilds/<int:pk>/teachers/add/",
        guild_teacher_views.guild_approved_teacher_add,
        name="hub_guild_approved_teacher_add",
    ),
    path(
        "guilds/<int:pk>/teachers/<int:member_pk>/remove/",
        guild_teacher_views.guild_approved_teacher_remove,
        name="hub_guild_approved_teacher_remove",
    ),
    path("guilds/<int:pk>/faq/save/", views.guild_faq_save, name="hub_guild_faq_save"),
    path("guilds/<int:pk>/links/save/", views.guild_links_save, name="hub_guild_links_save"),
    path(
        "guilds/<int:pk>/mailing-list/save/",
        views.guild_mailing_list_save,
        name="hub_guild_mailing_list_save",
    ),
    path(
        "guilds/<int:pk>/mailing-list/import/",
        views.guild_mailing_list_import,
        name="hub_guild_mailing_list_import",
    ),
    # No login unsubscribe link at the foot of a guild email to a mailing list guest (#1763).
    path(
        "guild-emails/unsubscribe/<str:token>/",
        guild_mailing_list_views.guild_mailing_list_unsubscribe,
        name="hub_guild_mailing_list_unsubscribe",
    ),
    # No login unsubscribe link at the foot of the Monthly Update and the mail client's one click header (#1778).
    path("email/stop/<str:token>/", monthly_update_views.email_stop, name="hub_email_stop"),
    # Spaces page — the map (tab 1) and the full space listings (tab 2).
    path("spaces/", views.spaces, name="hub_spaces"),
    # Interactive space map — public-read map + admin placement editor + request review.
    path("spaces/map/edit/", views.org_map_edit, name="hub_org_map_edit"),
    path("spaces/map/floors/save/", views.org_map_floors_save, name="hub_org_map_floors_save"),
    path("spaces/map/floors/<int:pk>/delete/", views.org_map_floor_delete, name="hub_org_map_floor_delete"),
    path("spaces/map/markers/save/", views.map_hotspots_save, name="hub_map_hotspots_save"),
    path("spaces/map/markers/create/", views.map_hotspot_create, name="hub_map_hotspot_create"),
    path("spaces/map/markers/<int:pk>/position/", views.map_hotspot_position, name="hub_map_hotspot_position"),
    path("spaces/map/markers/<int:pk>/status/", views.map_hotspot_status, name="hub_map_hotspot_status"),
    path("spaces/map/markers/<int:pk>/edit/", views.map_hotspot_edit, name="hub_map_hotspot_edit"),
    path(
        "spaces/map/markers/<int:pk>/inline-edit/",
        views.map_hotspot_inline_edit,
        name="hub_map_hotspot_inline_edit",
    ),
    path("spaces/map/markers/<int:pk>/delete/", views.map_hotspot_delete, name="hub_map_hotspot_delete"),
    path("spaces/map/markers/<int:pk>/", views.map_hotspot_detail, name="hub_map_hotspot_detail"),
    path("spaces/map/markers/<int:pk>/request/", views.space_request_create, name="hub_space_request_create"),
    path("spaces/requests/<int:pk>/withdraw/", views.space_request_withdraw, name="hub_space_request_withdraw"),
    path("spaces/requests/review/", views.space_request_review_queue, name="hub_space_request_review_queue"),
    path(
        "spaces/requests/review/<int:pk>/decision/",
        views.space_request_review_decision,
        name="hub_space_request_review_decision",
    ),
    # Equipment directory (equipment-reservations spec §6 — PR 1). /add/ must stay above <slug>/.
    path("reservations/", equipment_views.hub_equipment_index, name="hub_equipment_index"),
    # "Reserve or Create an Event" (#1952): the guide and its live day check.
    path("reserve/", reserve_views.hub_reserve, name="hub_reserve"),
    path("reserve/day/", reserve_views.hub_reserve_day, name="hub_reserve_day"),
    path("reservations/add/", equipment_views.hub_equipment_add, name="hub_equipment_add"),
    path("reservations/bookings/", equipment_views.hub_equipment_bookings, name="hub_equipment_bookings"),
    path(
        "reservations/calendar/events/",
        equipment_views.hub_equipment_calendar_events,
        name="hub_equipment_calendar_events",
    ),
    path("reservations/<slug:slug>/", equipment_views.hub_equipment_detail, name="hub_equipment_detail"),
    path("reservations/<slug:slug>/manage/", equipment_views.hub_equipment_manage, name="hub_equipment_manage"),
    # The equipment QR sheet (#631): under the slug, so no fixed /equipment/<word>/ route is added.
    path("reservations/<slug:slug>/flyer/", equipment_views.hub_equipment_flyer, name="hub_equipment_flyer"),
    path("reservations/<slug:slug>/qr.<str:fmt>/", equipment_views.hub_equipment_qr, name="hub_equipment_qr"),
    path(
        "reservations/<slug:slug>/manage/details/",
        equipment_views.hub_equipment_details_save,
        name="hub_equipment_details_save",
    ),
    path(
        "reservations/<slug:slug>/manage/photo/delete/",
        equipment_views.hub_equipment_photo_delete,
        name="hub_equipment_photo_delete",
    ),
    path(
        "reservations/<slug:slug>/manage/staff/add/",
        equipment_views.hub_equipment_staff_add,
        name="hub_equipment_staff_add",
    ),
    path(
        "reservations/<slug:slug>/manage/staff/<int:pk>/remove/",
        equipment_views.hub_equipment_staff_remove,
        name="hub_equipment_staff_remove",
    ),
    # Who Can Reserve (#1952): the setting, and the approved members behind its middle choice.
    path(
        "reservations/<slug:slug>/manage/access/",
        equipment_access_views.hub_equipment_access_save,
        name="hub_equipment_access_save",
    ),
    path(
        "reservations/<slug:slug>/manage/access/members/add/",
        equipment_access_views.hub_equipment_reserver_add,
        name="hub_equipment_reserver_add",
    ),
    path(
        "reservations/<slug:slug>/manage/access/members/<int:member_pk>/remove/",
        equipment_access_views.hub_equipment_reserver_remove,
        name="hub_equipment_reserver_remove",
    ),
    # Equipment-owned orientations: type formset, one-off slots, slot cancel (manage tab).
    path(
        "reservations/<slug:slug>/manage/orientation/types/save/",
        equipment_views.hub_equipment_orientation_types_save,
        name="hub_equipment_orientation_types_save",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/hours/form/",
        equipment_views.hub_equipment_orientation_hours_form,
        name="hub_equipment_orientation_hours_form",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/hours/save/",
        equipment_views.hub_equipment_orientation_hours_save,
        name="hub_equipment_orientation_hours_save",
    ),
    # The old Days Off modal's equipment twin (#767): redirects to My Hours since #1300.
    path(
        "reservations/<slug:slug>/manage/orientation/days-off/",
        day_off_views.old_days_off,
        name="hub_equipment_orientation_days_off",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/days-off/preview/",
        day_off_views.old_days_off,
        name="hub_equipment_orientation_day_off_preview",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/days-off/save/",
        day_off_views.old_days_off,
        name="hub_equipment_orientation_day_off_save",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/days-off/<int:day_off_pk>/delete/",
        day_off_views.old_days_off,
        name="hub_equipment_orientation_day_off_delete",
    ),
    path(
        "reservations/<slug:slug>/manage/blocks/add/",
        equipment_views.hub_equipment_block_add,
        name="hub_equipment_block_add",
    ),
    path(
        "reservations/<slug:slug>/manage/blocks/<int:pk>/remove/",
        equipment_views.hub_equipment_block_remove,
        name="hub_equipment_block_remove",
    ),
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/end-early/",
        equipment_views.hub_equipment_reservation_end_early,
        name="hub_equipment_reservation_end_early",
    ),
    # Sessions (#1096): Start and Stop on the member's own reservation, the page the session QR opens, its downloads.
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/session/start/",
        equipment_session_views.hub_equipment_session_start,
        name="hub_equipment_session_start",
    ),
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/session/stop/",
        equipment_session_views.hub_equipment_session_stop,
        name="hub_equipment_session_stop",
    ),
    path(
        "reservations/<slug:slug>/session/", equipment_session_views.hub_equipment_session, name="hub_equipment_session"
    ),
    path(
        "reservations/<slug:slug>/session-qr.<str:fmt>/",
        equipment_session_views.hub_equipment_session_qr,
        name="hub_equipment_session_qr",
    ),
    path(
        "reservations/<slug:slug>/manage/credit/add/",
        equipment_views.hub_equipment_credit_add,
        name="hub_equipment_credit_add",
    ),
    path(
        "reservations/<slug:slug>/manage/credit/<int:member_pk>/take-back/",
        equipment_views.hub_equipment_credit_take_back,
        name="hub_equipment_credit_take_back",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/slots/add/",
        equipment_views.hub_equipment_orientation_slot_add,
        name="hub_equipment_orientation_slot_add",
    ),
    path(
        "reservations/<slug:slug>/manage/orientation/slots/<int:pk>/cancel/",
        equipment_views.hub_equipment_orientation_slot_cancel,
        name="hub_equipment_orientation_slot_cancel",
    ),
    # Reservations (PR 2): the HTMX schedule partial, instant booking, cancels, hours.
    path("reservations/<slug:slug>/schedule/", equipment_views.hub_equipment_schedule, name="hub_equipment_schedule"),
    path("reservations/<slug:slug>/reserve/", equipment_views.hub_equipment_reserve, name="hub_equipment_reserve"),
    path("reservations/<slug:slug>/agree/", equipment_views.hub_equipment_agree, name="hub_equipment_agree"),
    path(
        "reservations/<slug:slug>/orientation/request-custom/",
        equipment_views.hub_equipment_orientation_request_custom,
        name="hub_equipment_orientation_request_custom",
    ),
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/cancel/",
        equipment_views.hub_equipment_reservation_cancel,
        name="hub_equipment_reservation_cancel",
    ),
    # Priced reservations (#749): Pay now and the Stripe Checkout landings, under the slug like the rest.
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/pay/",
        equipment_views.hub_equipment_reservation_pay,
        name="hub_equipment_reservation_pay",
    ),
    # Stripe's return pages stay under /equipment/ (the page moved to /reservations/): the installed Android app keeps
    # links out of itself by this path (core/app_links.py, LinkTarget.java), and a Checkout already open returns here.
    path(
        "equipment/<slug:slug>/checkout/<str:token>/",
        equipment_views.hub_equipment_checkout_return,
        name="hub_equipment_checkout_return",
    ),
    path(
        "equipment/<slug:slug>/checkout/<str:token>/cancelled/",
        equipment_views.hub_equipment_checkout_cancelled,
        name="hub_equipment_checkout_cancelled",
    ),
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/approve/",
        equipment_views.hub_equipment_reservation_approve,
        name="hub_equipment_reservation_approve",
    ),
    path(
        "reservations/<slug:slug>/reservations/<int:pk>/decline/",
        equipment_views.hub_equipment_reservation_decline,
        name="hub_equipment_reservation_decline",
    ),
    path(
        "reservations/reservations/<int:pk>/messages/",
        equipment_views.hub_equipment_reservation_messages,
        name="hub_equipment_reservation_messages",
    ),
    path(
        "reservations/reservations/<int:pk>/messages/send/",
        equipment_views.hub_equipment_reservation_message,
        name="hub_equipment_reservation_message",
    ),
    path(
        "reservations/<slug:slug>/manage/hours/",
        equipment_views.hub_equipment_hours_save,
        name="hub_equipment_hours_save",
    ),
    # Reservations used to live at /equipment/: printed QR sheets, emails, Discord posts and wiki links still say so.
    path("equipment/", equipment_views.equipment_old_address, name="hub_equipment_old_index"),
    path("equipment/<path:rest>", equipment_views.equipment_old_address, name="hub_equipment_old_address"),
    # Help — how the app works: intro, guides, parking, who-to-contact, FAQ, code of conduct, resources.
    # --- Member wiki (spec A §3). The fixed ``p/`` segment means there are no catch-all
    # routes here at all, so unlike /help/ nothing has to stay last.
    path("wiki/", wiki_views.hub_wiki_home, name="hub_wiki_home"),
    path("wiki/search/", wiki_views.hub_wiki_search, name="hub_wiki_search"),
    # One guild's wiki inside the wiki (#1531); ``space-wide`` is the pages with no guild.
    path("wiki/g/<slug:slug>/", wiki_views.hub_wiki_guild, name="hub_wiki_guild"),
    path("wiki/new/", wiki_views.hub_wiki_new, name="hub_wiki_new"),
    # Upload A File (#1532); ``upload`` is in RESERVED_WIKI_SLUGS like every fixed segment.
    path("wiki/upload/", wiki_views.hub_wiki_upload, name="hub_wiki_upload"),
    path("wiki/new/<slug:kind>/", wiki_views.hub_wiki_create, name="hub_wiki_create"),
    path("wiki/new/<slug:kind>/autosave/", wiki_views.hub_wiki_new_autosave, name="hub_wiki_new_autosave"),
    path("wiki/drafts/", wiki_views.hub_wiki_drafts, name="hub_wiki_drafts"),
    # Spec B. Fixed segments, so they can never collide with a page slug (``wanted`` is
    # already in RESERVED_WIKI_SLUGS) and no catch-all ordering rule applies.
    path("wiki/wanted/", wiki_views.hub_wiki_wanted, name="hub_wiki_wanted"),
    path("wiki/wanted/request/", wiki_views.hub_wiki_wanted_request, name="hub_wiki_wanted_request"),
    path("wiki/wanted/<int:pk>/claim/", wiki_views.hub_wiki_wanted_claim, name="hub_wiki_wanted_claim"),
    path("wiki/wanted/<int:pk>/fulfil/", wiki_views.hub_wiki_wanted_fulfil, name="hub_wiki_wanted_fulfil"),
    path("wiki/drafts/<int:pk>/discard/", wiki_views.hub_wiki_draft_discard, name="hub_wiki_draft_discard"),
    path("wiki/p/<slug:slug>/", wiki_views.hub_wiki_page, name="hub_wiki_page"),
    path("wiki/p/<slug:slug>/edit/", wiki_views.hub_wiki_edit, name="hub_wiki_edit"),
    path("wiki/p/<slug:slug>/autosave/", wiki_views.hub_wiki_autosave, name="hub_wiki_autosave"),
    path("wiki/p/<slug:slug>/confirm/", wiki_views.hub_wiki_confirm, name="hub_wiki_confirm"),
    path("wiki/p/<slug:slug>/verify/", wiki_views.hub_wiki_verify, name="hub_wiki_verify"),
    path("wiki/p/<slug:slug>/photo/", wiki_views.hub_wiki_quick_photo, name="hub_wiki_quick_photo"),
    path("wiki/p/<slug:slug>/tip/", wiki_views.hub_wiki_quick_tip, name="hub_wiki_quick_tip"),
    path("wiki/p/<slug:slug>/image/", wiki_views.hub_wiki_image_upload, name="hub_wiki_image_upload"),
    path("wiki/p/<slug:slug>/qr/", wiki_views.hub_wiki_qr_download, name="hub_wiki_qr_download"),
    path("wiki/p/<slug:slug>/flyer/", wiki_views.hub_wiki_flyer, name="hub_wiki_flyer"),
    # --- Moderation (spec D). Everything hangs off the fixed ``p/`` segment except the
    # queue and the two report actions, whose top-level segments are already in
    # RESERVED_WIKI_SLUGS, so no page slug can ever shadow one.
    path("wiki/review/", wiki_views.hub_wiki_review, name="hub_wiki_review"),
    path("wiki/report/<int:pk>/resolve/", wiki_views.hub_wiki_report_resolve, name="hub_wiki_report_resolve"),
    path("wiki/p/<slug:slug>/report/", wiki_views.hub_wiki_report, name="hub_wiki_report"),
    path(
        "wiki/p/<slug:slug>/report/withdraw/",
        wiki_views.hub_wiki_report_withdraw,
        name="hub_wiki_report_withdraw",
    ),
    path("wiki/p/<slug:slug>/note/", wiki_views.hub_wiki_official_note, name="hub_wiki_official_note"),
    path(
        "wiki/p/<slug:slug>/note/remove/",
        wiki_views.hub_wiki_official_note_remove,
        name="hub_wiki_official_note_remove",
    ),
    path("wiki/p/<slug:slug>/archive/", wiki_views.hub_wiki_archive, name="hub_wiki_archive"),
    path("wiki/p/<slug:slug>/restore/", wiki_views.hub_wiki_restore, name="hub_wiki_restore"),
    path("wiki/p/<slug:slug>/delete/", wiki_views.hub_wiki_delete, name="hub_wiki_delete"),
    path("wiki/p/<slug:slug>/redirect/", wiki_views.hub_wiki_set_redirect, name="hub_wiki_set_redirect"),
    path("wiki/p/<slug:slug>/history/", wiki_views.hub_wiki_history, name="hub_wiki_history"),
    path("wiki/p/<slug:slug>/revert/<int:pk>/", wiki_views.hub_wiki_revert, name="hub_wiki_revert"),
    path("wiki/p/<slug:slug>/conflict/<int:pk>/", wiki_views.hub_wiki_conflict, name="hub_wiki_conflict"),
    path(
        "wiki/p/<slug:slug>/conflict/<int:pk>/keep/",
        wiki_views.hub_wiki_conflict_keep,
        name="hub_wiki_conflict_keep",
    ),
    path("wiki/p/<slug:slug>/publish/", wiki_views.hub_wiki_publish_proposal, name="hub_wiki_publish_proposal"),
    path("wiki/p/<slug:slug>/decline/", wiki_views.hub_wiki_decline_proposal, name="hub_wiki_decline_proposal"),
    path("wiki/stickers/", wiki_views.hub_wiki_stickers, name="hub_wiki_stickers"),
    # The sticker link itself is top level and deliberately short: it is read off a dusty
    # label in bad light and sometimes typed by hand. core.urls carries slug catch-alls at
    # one AND two segments, so what keeps this route safe is the include order —
    # plfog/urls.py mounts hub.urls before core.urls, both at "".
    path("m/<str:code>/", wiki_views.hub_wiki_qr, name="hub_wiki_qr"),
    path("help/", views.help_page, name="hub_help"),
    path("help/edit/", views.help_edit, name="hub_help_edit"),
    path("help/floorplan/delete/", views.org_info_floorplan_delete, name="hub_org_info_floorplan_delete"),
    path("help/faq/save/", views.org_info_faq_save, name="hub_org_info_faq_save"),
    path("help/links/save/", views.org_info_links_save, name="hub_org_info_links_save"),
    path("help/articles/save/", views.help_articles_save, name="hub_help_articles_save"),
    path("help/categories/save/", views.help_categories_save, name="hub_help_categories_save"),
    path("help/search/", views.help_search, name="hub_help_search"),
    # The slug catch-alls MUST stay below every fixed /help/… route. "more" is the reserved
    # uncategorized article segment — /help/more/ itself has no listing view and 404s in
    # help_category by design.
    path("help/<slug:category_slug>/", views.help_category, name="hub_help_category"),
    path("help/<slug:category_slug>/<slug:article_slug>/", views.help_article, name="hub_help_article"),
    # Legacy: /info/ was the combined Space & Org Info page. Space-request emails and Discord
    # posts already carry /info/#hotspot-N links, so this must keep resolving — to the map.
    path(
        "info/",
        RedirectView.as_view(pattern_name="hub_spaces", permanent=True),
        name="hub_org_info_legacy",
    ),
    path("guilds/<int:pk>/meeting-notes/", views.guild_meeting_notes, name="hub_guild_meeting_notes"),
    path(
        "guilds/<int:pk>/meeting-notes/add/",
        views.guild_meeting_note_edit,
        name="hub_guild_meeting_note_add",
    ),
    path(
        "guilds/<int:pk>/meeting-notes/<int:note_pk>/edit/",
        views.guild_meeting_note_edit,
        name="hub_guild_meeting_note_edit",
    ),
    path(
        "guilds/<int:pk>/meeting-notes/<int:note_pk>/delete/",
        views.guild_meeting_note_delete,
        name="hub_guild_meeting_note_delete",
    ),
    path("guilds/<int:pk>/events/", views.guild_events, name="hub_guild_events"),
    path("guilds/<int:pk>/events/add/", views.guild_event_edit, name="hub_guild_event_add"),
    path(
        "guilds/<int:pk>/events/<int:event_pk>/edit/",
        views.guild_event_edit,
        name="hub_guild_event_edit",
    ),
    path(
        "guilds/<int:pk>/events/<int:event_pk>/delete/",
        views.guild_event_delete,
        name="hub_guild_event_delete",
    ),
    path(
        "guilds/<int:pk>/events/<int:event_pk>/skip-dates/",
        views.guild_event_skip_dates,
        name="hub_guild_event_skip_dates",
    ),
    path("guilds/<int:pk>/cart/confirm/", views.guild_cart_confirm, name="hub_guild_cart_confirm"),
    path("guilds/<int:pk>/eyop-form/", views.guild_eyop_form, name="hub_guild_eyop_form"),
    path(
        "guilds/<int:pk>/products/add/",
        views.guild_product_create,
        name="hub_guild_product_create",
    ),
    path(
        "guilds/<int:pk>/products/<int:product_pk>/edit/",
        views.guild_product_update,
        name="hub_guild_product_update",
    ),
    path(
        "guilds/<int:pk>/products/<int:product_pk>/delete/",
        views.guild_product_delete,
        name="hub_guild_product_delete",
    ),
    path("welcome/dismiss/", views.welcome_dismiss, name="hub_welcome_dismiss"),
    path("staff-tools/rules/confirm/", staff_onboarding_views.staff_rules_confirm, name="hub_staff_rules_confirm"),
    path("walkthroughs/choice/", staff_onboarding_views.walkthrough_choice, name="hub_walkthrough_choice"),
    path("welcome/guild-updates/", views.guild_updates_prompt, name="hub_guild_updates_prompt"),
    path("agreement/", views.hub_member_agreement, name="hub_member_agreement"),
    # Guided tours (Spec C): the one state-recording endpoint — the offer card's
    # "No thanks" and the tour runtime's end-of-tour hook both POST here.
    path("tours/<slug:tour_key>/state/", views.tour_state, name="hub_tour_state"),
    path("settings/onboarding/dismiss/", views.onboarding_dismiss, name="hub_onboarding_dismiss"),
    path("settings/tutorials/reset/", views.reset_tutorials, name="hub_reset_tutorials"),
    path(
        "setup/<str:permission>/got-it/",
        permission_setup_views.permission_setup_got_it,
        name="hub_permission_setup_got_it",
    ),
    path(
        "setup/<str:permission>/skip/", permission_setup_views.permission_setup_skip, name="hub_permission_setup_skip"
    ),
    path(
        "setup/<str:permission>/hide/", permission_setup_views.permission_setup_hide, name="hub_permission_setup_hide"
    ),
    path("setup/<str:permission>/guide/", permission_setup_views.permission_guide, name="hub_permission_guide"),
    path("settings/", views.user_settings, name="hub_user_settings"),
    path(
        "settings/profile-photo/delete/",
        views.profile_photo_delete,
        name="hub_profile_photo_delete",
    ),
    path(
        "settings/notification-email/",
        views.notification_email_set,
        name="hub_notification_email_set",
    ),
    path("settings/password/", own_password.own_password, name="hub_own_password"),
    path("settings/password/remove/", own_password.own_password_remove, name="hub_own_password_remove"),
    path("settings/delete-account/", views.account_delete, name="hub_account_delete"),
    path("account-deleted/", views.account_deleted, name="hub_account_deleted"),
    path("settings/skills/add/", views.skill_add, name="hub_skill_add"),
    path("settings/skills/<int:skill_pk>/remove/", views.skill_remove, name="hub_skill_remove"),
    path("settings/skills/suggest/", views.skill_suggest, name="hub_skill_suggest"),
    path("settings/guilds/<int:pk>/", views.guild_membership_set, name="hub_guild_membership_set"),
    # Revoke one phone's biometric sign in from the Signed In Devices card.
    path("settings/biometric/<int:pk>/revoke/", views.biometric_revoke, name="hub_biometric_revoke"),
    # Discord account-linking for the per-member Discord DM notification channel.
    path("settings/discord/connect/", discord_views.discord_connect, name="hub_discord_connect"),
    path("settings/discord/callback/", discord_views.discord_callback, name="hub_discord_callback"),
    path("settings/discord/disconnect/", discord_views.discord_disconnect, name="hub_discord_disconnect"),
    path(
        "settings/discord/reconnect/dismiss/",
        discord_views.discord_reconnect_dismiss,
        name="hub_discord_reconnect_dismiss",
    ),
    # Anon-allowed low-friction link (posted in Discord): click once → linked + guilds set up.
    path("discord/link/", discord_views.discord_link_start, name="hub_discord_link_start"),
    path("discord/link/callback/", discord_views.discord_link_callback, name="hub_discord_link_callback"),
    # Old settings routes redirect to the tabbed User Settings page.
    path(
        "settings/profile/",
        RedirectView.as_view(pattern_name="hub_user_settings", query_string=False, permanent=False),
        name="hub_profile_settings",
    ),
    path("feedback/", views.beta_feedback, name="hub_beta_feedback"),
    path("feedback/<int:pk>/comment/", views.feedback_comment, name="hub_feedback_comment"),
    # Edit or delete a posted message on any shared thread (#1140): its author or an admin.
    path("threads/<str:kind>/<int:pk>/edit/", thread_views.thread_message_edit, name="hub_thread_message_edit"),
    path("threads/<str:kind>/<int:pk>/delete/", thread_views.thread_message_delete, name="hub_thread_message_delete"),
    path("tab/", views.tab_detail, name="hub_tab_detail"),
    path("tab/redeem/", views.tab_redeem_code, name="hub_tab_redeem_code"),
    path("tab/use-credit/", views.tab_use_credit, name="hub_tab_use_credit"),
    path("tab/history/", views.tab_history, name="hub_tab_history"),
    # Buy a Gift Certificate from My Tab (#1490 part 2); 404 while selling is off.
    path("tab/gift-certificate/", gift_certificate_views.member_buy, name="hub_gift_certificate"),
    path("tab/void/<int:entry_pk>/", views.void_tab_entry, name="hub_void_tab_entry"),
    path("home/", views.home, name="hub_home"),
    path("home/admin/csv/", admin_home_views.home_admin_csv, name="hub_home_admin_csv"),
    # The Guild Officers tab's dashboard as a CSV (#1514): guild officers and admins, a 404 for anyone else.
    path("home/officers/csv/", admin_home_views.home_officers_csv, name="hub_home_officers_csv"),
    # The Council Meeting's notes on Home's Guild Officers tab (#1359): guild officers and admins, a 404 for anyone else.
    path("home/council-notes/", council_notes_views.council_notes_list, name="hub_council_notes"),
    path("home/council-reminders/", council_reminders_views.council_reminders, name="hub_council_reminders"),
    path("home/council-reminders/add/", council_reminders_views.council_reminder_add, name="hub_council_reminder_add"),
    path(
        "home/council-reminders/<int:pk>/edit/",
        council_reminders_views.council_reminder_edit,
        name="hub_council_reminder_edit",
    ),
    path(
        "home/council-reminders/<int:pk>/delete/",
        council_reminders_views.council_reminder_delete,
        name="hub_council_reminder_delete",
    ),
    path("home/council-notes/add/", council_notes_views.council_note_edit, name="hub_council_note_add"),
    path("home/council-notes/<int:pk>/edit/", council_notes_views.council_note_edit, name="hub_council_note_edit"),
    path(
        "home/council-notes/<int:pk>/delete/", council_notes_views.council_note_delete, name="hub_council_note_delete"
    ),
    # What's New (#1007): the modal body by tab and feature, and the seen write a badge click makes.
    path("search/index/", search_views.hub_search_index, name="hub_search_index"),
    path("whats-new/", whats_new_views.hub_whats_new, name="hub_whats_new"),
    path("whats-new/seen/<str:key>/", whats_new_views.hub_whats_new_seen, name="hub_whats_new_seen"),
    path("calendar/", views.community_calendar, name="hub_community_calendar"),
    path("calendar/events/", views.calendar_events_partial, name="hub_community_calendar_events"),
    path("calendar/export.ics", views.calendar_export_ics, name="hub_calendar_export_ics"),
    # One synced row's .ics, for Home's Next Council Meeting (#1513); signed in members only.
    path("calendar/entries/<int:pk>/event.ics", views.calendar_entry_ics, name="hub_calendar_entry_ics"),
    # Admin site-wide event authoring — the LIST is the Events tab on the calendar.
    path("events/add/", views.event_edit, name="hub_event_add"),
    path("events/<int:event_pk>/edit/", views.event_edit, name="hub_event_edit"),
    path("events/<int:event_pk>/delete/", views.event_delete, name="hub_event_delete"),
    path("events/<int:event_pk>/skip-dates/", views.event_skip_dates, name="hub_event_skip_dates"),
    # The editor's reminder toggles with fresh send times, for the guild and admin surfaces alike.
    path("events/send-toggles/", views.event_send_toggles, name="hub_event_send_toggles"),
    path("events/repeat/", views.event_repeat, name="hub_event_repeat"),
    path("events/room-check/", views.event_room_check, name="hub_event_room_check"),
    path("events/<int:event_pk>/room-check/", views.event_room_check, name="hub_saved_event_room_check"),
    # Shared by all three composers — the photo field's own delete endpoint.
    path("events/<int:event_pk>/photo/delete/", views.event_photo_delete, name="hub_event_photo_delete"),
    # The hero upload and the gallery routes the composers' photo tools post to (#831 part 3),
    # the shapes of their class twins; gated by can_edit_event on the event.
    path("events/<int:pk>/hero/upload/", event_media_views.event_hero_upload, name="hub_event_hero_upload"),
    path("events/<int:pk>/images/upload/", event_media_views.event_image_upload, name="hub_event_image_upload"),
    path("events/<int:pk>/images/reorder/", event_media_views.event_image_reorder, name="hub_event_image_reorder"),
    path("events/images/<int:pk>/delete/", event_media_views.event_image_delete, name="hub_event_image_delete"),
    path("events/images/<int:pk>/alt/", event_media_views.event_image_alt, name="hub_event_image_alt"),
    path("events/images/<int:pk>/focus/", event_media_views.event_image_focus, name="hub_event_image_focus"),
    # Member event proposals + reviewer queue.
    path("events/propose/", views.propose_event, name="hub_propose_event"),
    path("events/propose/<int:pk>/edit/", views.propose_event_edit, name="hub_propose_event_edit"),
    path("events/<int:pk>/withdraw/", views.event_withdraw, name="hub_event_withdraw"),
    path("events/<int:pk>/retry-sync/", views.event_retry_sync, name="hub_event_retry_sync"),
    path("events/review/", views.event_review_queue, name="hub_event_review_queue"),
    path("events/review/<int:pk>/decision/", views.event_review_decision, name="hub_event_review_decision"),
    # Public per-event pages + QR (bare-pk route can't shadow the siblings above: it
    # won't match the literal events/add/ nor any deeper events/<int>/<segment>/ path).
    path("events/<int:pk>/", views.event_detail, name="hub_event_detail"),
    path("events/<int:pk>/rsvp/", views.event_rsvp, name="hub_event_rsvp"),
    path("events/<int:pk>/rsvp/guest/", views.event_rsvp_guest, name="hub_event_rsvp_guest"),
    path("events/<int:pk>/event.ics", views.event_ics, name="hub_event_ics"),
    path("events/<int:pk>/qr.<str:fmt>/", views.event_qr, name="hub_event_qr"),
    path("events/<int:pk>/flyer/", views.event_flyer, name="hub_event_flyer"),
    path("view-as/set/", views.view_as_set, name="hub_view_as_set"),
    path("view-as/capability/set/", views.view_as_capability_set, name="hub_view_as_capability_set"),
    path("view-as/instructor/set/", views.view_as_instructor_set, name="hub_view_as_instructor_set"),
    path("manage/voting/", views.voting_overview, name="hub_admin_voting_overview"),
    path("manage/voting/history/", views.voting_history, name="hub_admin_voting_history"),
    path("manage/voting/history/<int:pk>/", views.voting_history_detail, name="hub_admin_voting_history_detail"),
    path(
        "manage/voting/history/<int:pk>/delete/",
        views.voting_snapshot_delete,
        name="hub_admin_voting_snapshot_delete",
    ),
    path("manage/voting/snapshots/", views.voting_snapshots, name="hub_admin_voting_snapshots"),
    path("manage/voting/snapshots/take/", views.voting_snapshot_take, name="hub_admin_voting_snapshot_take"),
    path(
        "manage/voting/history/<int:pk>/draft-announcement/",
        views.voting_results_draft,
        name="hub_admin_voting_results_draft",
    ),
    path("manage/voting/settings/", views.voting_settings, name="hub_admin_voting_settings"),
    path("manage/guilds/", views.admin_guilds, name="hub_admin_guilds"),
    # Manage Memberships (#1894): admins only, each view gated by fog_admin_required.
    path("manage/memberships/", membership_views.hub_admin_memberships, name="hub_admin_memberships"),
    path("manage/memberships/add/", membership_views.hub_admin_membership_add, name="hub_admin_membership_add"),
    path(
        "manage/memberships/<int:pk>/edit/",
        membership_views.hub_admin_membership_edit,
        name="hub_admin_membership_edit",
    ),
    path(
        "manage/memberships/<int:pk>/book/",
        membership_views.hub_admin_membership_book,
        name="hub_admin_membership_book",
    ),
    path(
        "manage/memberships/<int:pk>/cancel/",
        membership_views.hub_admin_membership_cancel,
        name="hub_admin_membership_cancel",
    ),
    path(
        "manage/memberships/<int:pk>/cancel/undo/",
        membership_views.hub_admin_membership_undo_cancel,
        name="hub_admin_membership_undo_cancel",
    ),
    path(
        "manage/memberships/<int:pk>/restart/",
        membership_views.hub_admin_membership_restart,
        name="hub_admin_membership_restart",
    ),
    path(
        "manage/memberships/<int:pk>/start/remove/",
        membership_views.hub_admin_membership_remove_start,
        name="hub_admin_membership_remove_start",
    ),
    path("manage/memberships/plans/", membership_views.hub_admin_membership_plans, name="hub_admin_membership_plans"),
    path(
        "manage/memberships/plans/add/",
        membership_views.hub_admin_membership_plan_add,
        name="hub_admin_membership_plan_add",
    ),
    path(
        "manage/memberships/plans/<int:pk>/edit/",
        membership_views.hub_admin_membership_plan_edit,
        name="hub_admin_membership_plan_edit",
    ),
    path(
        "manage/memberships/plans/<int:pk>/delete/",
        membership_views.hub_admin_membership_plan_delete,
        name="hub_admin_membership_plan_delete",
    ),
    path("manage/members/", views.admin_members, name="hub_admin_members"),
    path("manage/members/invite/", views.admin_member_invite, name="hub_admin_member_invite"),
    path("manage/members/create/", views.admin_member_create, name="hub_admin_member_create"),
    path(
        "manage/members/invites/clear-expired/",
        views.admin_invite_clear_expired,
        name="hub_admin_invite_clear_expired",
    ),
    path(
        "manage/members/invites/<int:pk>/resend/",
        views.admin_invite_resend,
        name="hub_admin_invite_resend",
    ),
    path(
        "manage/members/invites/<int:pk>/revoke/",
        views.admin_invite_revoke,
        name="hub_admin_invite_revoke",
    ),
    path("manage/members/<int:pk>/edit/", views.admin_member_edit, name="hub_admin_member_edit"),
    path(
        "manage/members/<int:pk>/teaching/",
        views.admin_member_teaching_set,
        name="hub_admin_member_teaching",
    ),
    path(
        "manage/members/<int:pk>/password-sign-in/",
        views.admin_member_password_sign_in,
        name="hub_admin_member_password_sign_in",
    ),
    path(
        "manage/members/<int:pk>/guild-staff/add/",
        views.admin_member_guild_staff_add,
        name="hub_admin_member_guild_staff_add",
    ),
    path(
        "manage/members/<int:pk>/guild-staff/<int:staff_pk>/edit/",
        views.admin_member_guild_staff_edit,
        name="hub_admin_member_guild_staff_edit",
    ),
    path(
        "manage/members/<int:pk>/guild-staff/<int:staff_pk>/remove/",
        views.admin_member_guild_staff_remove,
        name="hub_admin_member_guild_staff_remove",
    ),
    path(
        "manage/members/<int:pk>/guild-lead/",
        views.admin_member_guild_lead_set,
        name="hub_admin_member_guild_lead_set",
    ),
    path(
        "manage/members/<int:pk>/guild-lead/<int:guild_pk>/clear/",
        views.admin_member_guild_lead_clear,
        name="hub_admin_member_guild_lead_clear",
    ),
    path(
        "manage/members/<int:pk>/orientations/record/",
        views.admin_member_orientation_record,
        name="hub_admin_member_orientation_record",
    ),
    path(
        "manage/members/<int:pk>/orientations/<int:record_pk>/remove/",
        views.admin_member_orientation_record_remove,
        name="hub_admin_member_orientation_record_remove",
    ),
    path(
        "manage/members/<int:pk>/send-login-invite/",
        views.admin_member_send_login_invite,
        name="hub_admin_member_send_login_invite",
    ),
    path(
        "manage/members/<int:pk>/emails/add/",
        views.admin_member_email_add,
        name="hub_admin_member_email_add",
    ),
    path(
        "manage/members/<int:pk>/emails/<int:email_pk>/remove/",
        views.admin_member_email_remove,
        name="hub_admin_member_email_remove",
    ),
    path(
        "manage/members/<int:pk>/emails/<int:email_pk>/set-primary/",
        views.admin_member_email_set_primary,
        name="hub_admin_member_email_set_primary",
    ),
    path(
        "manage/members/<int:pk>/emails/<int:email_pk>/toggle-verified/",
        views.admin_member_email_toggle_verified,
        name="hub_admin_member_email_toggle_verified",
    ),
    # Non-member users (a User with no Member — e.g. a book.* class registrant).
    # Keyed on user_pk because they have no Member pk (Review fix #5).
    path("manage/users/<int:user_pk>/edit/", views.admin_user_edit, name="hub_admin_user_edit"),
    path(
        "manage/users/<int:user_pk>/emails/add/",
        views.admin_user_email_add,
        name="hub_admin_user_email_add",
    ),
    path(
        "manage/users/<int:user_pk>/emails/<int:email_pk>/remove/",
        views.admin_user_email_remove,
        name="hub_admin_user_email_remove",
    ),
    path(
        "manage/users/<int:user_pk>/emails/<int:email_pk>/set-primary/",
        views.admin_user_email_set_primary,
        name="hub_admin_user_email_set_primary",
    ),
    path(
        "manage/users/<int:user_pk>/emails/<int:email_pk>/toggle-verified/",
        views.admin_user_email_toggle_verified,
        name="hub_admin_user_email_toggle_verified",
    ),
    path("manage/site-settings/", views.admin_site_settings, name="hub_admin_site_settings"),
    path("manage/member-agreement/", views.admin_member_agreement, name="hub_admin_member_agreement"),
    path("manage/automations/", views.admin_automations, name="hub_admin_automations"),
    path("manage/features/", views.admin_manage_features, name="hub_admin_features"),
    path(
        "manage/features/<slug:key>/people/add/",
        views.admin_feature_people_add,
        name="hub_admin_feature_people_add",
    ),
    path(
        "manage/features/<slug:key>/people/<int:member_pk>/remove/",
        views.admin_feature_people_remove,
        name="hub_admin_feature_people_remove",
    ),
    path("manage/cms/", views.admin_manage_cms, name="hub_admin_cms"),
    path(
        "manage/site-settings/automations/<slug:key>/",
        views.admin_automation_history,
        name="hub_admin_automation_history",
    ),
    path(
        "manage/discord-removals/<int:pk>/cancel/",
        views.admin_discord_removal_cancel,
        name="hub_admin_discord_removal_cancel",
    ),
    path(
        "manage/site-settings/brand/logo/delete/",
        views.admin_brand_logo_delete,
        name="hub_admin_brand_logo_delete",
    ),
    path("manage/slideshow/", views.hub_admin_slideshow, name="hub_admin_slideshow"),
    # The two save paths are deliberately unchanged: retargeting them would break both form
    # actions and three tests for no gain.
    path(
        "manage/site-settings/slideshow/zones/save/",
        views.admin_slideshow_zones_save,
        name="hub_admin_slideshow_zones_save",
    ),
    path(
        "manage/site-settings/slideshow/slides/save/",
        views.admin_slideshow_slides_save,
        name="hub_admin_slideshow_slides_save",
    ),
    # The Locations admin (#616): the list with its add form, and one edit page per location.
    path("manage/locations/", location_views.hub_admin_locations, name="hub_admin_locations"),
    path("manage/locations/<int:pk>/", location_views.hub_admin_location_edit, name="hub_admin_location_edit"),
    # Manage Events (#831): the list, one screen per event, and its Duplicate and Unpublish actions.
    # Reserved beside them: manage/events/<pk>/eventbrite/ (track B).
    path("manage/events/", event_admin_views.hub_admin_events, name="hub_admin_events"),
    path("manage/events/<int:pk>/", event_admin_views.hub_admin_event, name="hub_admin_event"),
    path("manage/events/<int:pk>/guests/", event_admin_views.hub_admin_event_guests, name="hub_admin_event_guests"),
    path(
        "manage/events/<int:pk>/guests.csv",
        event_admin_views.hub_admin_event_guests_csv,
        name="hub_admin_event_guests_csv",
    ),
    path(
        "manage/events/<int:pk>/guests/add/",
        event_admin_views.hub_admin_event_guest_add,
        name="hub_admin_event_guest_add",
    ),
    path(
        "manage/events/<int:pk>/guests/<int:rsvp_pk>/checkin/",
        event_admin_views.hub_admin_event_guest_checkin,
        name="hub_admin_event_guest_checkin",
    ),
    path(
        "manage/events/<int:pk>/guests/<int:rsvp_pk>/remove/",
        event_admin_views.hub_admin_event_guest_remove,
        name="hub_admin_event_guest_remove",
    ),
    path(
        "manage/events/<int:pk>/duplicate/",
        event_admin_views.hub_admin_event_duplicate,
        name="hub_admin_event_duplicate",
    ),
    path(
        "manage/events/<int:pk>/unpublish/",
        event_admin_views.hub_admin_event_unpublish,
        name="hub_admin_event_unpublish",
    ),
    path(
        "manage/events/<int:pk>/announce/",
        event_admin_views.hub_admin_event_announce_now,
        name="hub_admin_event_announce_now",
    ),
    # The admin Feedback inbox (#693): every request from the Feedback page, and one page per request.
    path("manage/feedback/", feedback_views.hub_admin_feedback_inbox, name="hub_admin_feedback_inbox"),
    # The admin Growth dashboard (#795): counts since launch for a date range, a GET page.
    path("manage/growth/", growth_views.hub_admin_growth, name="hub_admin_growth"),
    path("manage/usage/", usage_views.hub_admin_usage, name="hub_admin_usage"),
    # The Checkout report (#1937): how far people get in the class sign-up form.
    path("manage/checkout/", checkout_views.hub_admin_checkout, name="hub_admin_checkout"),
    path("manage/checkout/csv/", checkout_views.hub_admin_checkout_csv, name="hub_admin_checkout_csv"),
    path("manage/checkout/print/", checkout_views.hub_admin_checkout_print, name="hub_admin_checkout_print"),
    # The Door Code card on Home (#813): its Change save, admin only.
    path("manage/door-code/", door_code_views.hub_admin_door_code, name="hub_admin_door_code"),
    path("manage/spotlight/", spotlight_views.hub_admin_spotlight, name="hub_admin_spotlight"),
    path(
        "manage/spotlight/crawl-speed/",
        spotlight_views.hub_admin_spotlight_crawl_speed,
        name="hub_admin_spotlight_crawl_speed",
    ),
    # The Home announcements (#889), in the Spotlight page's Announcements section.
    # Discord pings waiting for review (#943): Edit, Approve and Discard.
    path("manage/spotlight/discord/<int:pk>/edit/", spotlight_views.hub_admin_ping_edit, name="hub_admin_ping_edit"),
    path(
        "manage/spotlight/discord/<int:pk>/approve/",
        spotlight_views.hub_admin_ping_approve,
        name="hub_admin_ping_approve",
    ),
    path(
        "manage/spotlight/discord/<int:pk>/discard/",
        spotlight_views.hub_admin_ping_discard,
        name="hub_admin_ping_discard",
    ),
    path(
        "manage/spotlight/announcements/new/",
        announcement_admin_views.hub_admin_announcement_new,
        name="hub_admin_announcement_new",
    ),
    path(
        "manage/spotlight/announcements/order/",
        announcement_admin_views.hub_admin_announcement_reorder,
        name="hub_admin_announcement_reorder",
    ),
    path(
        "manage/spotlight/announcements/<int:pk>/",
        announcement_admin_views.hub_admin_announcement_edit,
        name="hub_admin_announcement_edit",
    ),
    path(
        "manage/spotlight/announcements/<int:pk>/active/",
        announcement_admin_views.hub_admin_announcement_toggle,
        name="hub_admin_announcement_toggle",
    ),
    path(
        "manage/spotlight/announcements/<int:pk>/delete/",
        announcement_admin_views.hub_admin_announcement_delete,
        name="hub_admin_announcement_delete",
    ),
    path("manage/feedback/<int:pk>/", feedback_views.hub_admin_feedback_request, name="hub_admin_feedback_request"),
    path(
        "manage/feedback/<int:pk>/comment/",
        feedback_views.hub_admin_feedback_comment,
        name="hub_admin_feedback_comment",
    ),
    path(
        "manage/feedback/<int:pk>/assign/",
        feedback_views.hub_admin_feedback_assign,
        name="hub_admin_feedback_assign",
    ),
    path(
        "manage/feedback/<int:pk>/unassign/",
        feedback_views.hub_admin_feedback_unassign,
        name="hub_admin_feedback_unassign",
    ),
    path(
        "manage/feedback/<int:pk>/mark-live/",
        feedback_views.hub_admin_feedback_mark_live,
        name="hub_admin_feedback_mark_live",
    ),
    path(
        "manage/feedback/<int:pk>/not-a-bug/",
        feedback_views.hub_admin_feedback_not_a_bug,
        name="hub_admin_feedback_not_a_bug",
    ),
    path(
        "manage/feedback/<int:pk>/close/",
        feedback_views.hub_admin_feedback_close,
        name="hub_admin_feedback_close",
    ),
    # The Leadership Directory editor (#476; tabs and auto save, #564): the page, then one
    # endpoint per object, every one of them POST only (hub/leadership_views.py).
    path("manage/leadership/", leadership_views.hub_admin_leadership, name="hub_admin_leadership"),
    path(
        "manage/leadership/page/save/",
        leadership_views.admin_leadership_page_save,
        name="hub_admin_leadership_page_save",
    ),
    path("manage/leadership/tabs/add/", leadership_views.admin_leadership_tab_add, name="hub_admin_leadership_tab_add"),
    path(
        "manage/leadership/tabs/order/",
        leadership_views.admin_leadership_tab_order,
        name="hub_admin_leadership_tab_order",
    ),
    path(
        "manage/leadership/tabs/<int:pk>/save/",
        leadership_views.admin_leadership_tab_save,
        name="hub_admin_leadership_tab_save",
    ),
    path(
        "manage/leadership/tabs/<int:pk>/delete/",
        leadership_views.admin_leadership_tab_delete,
        name="hub_admin_leadership_tab_delete",
    ),
    path(
        "manage/leadership/tabs/<int:pk>/people/add/",
        leadership_views.admin_leadership_person_add,
        name="hub_admin_leadership_person_add",
    ),
    path(
        "manage/leadership/tabs/<int:pk>/people/order/",
        leadership_views.admin_leadership_people_order,
        name="hub_admin_leadership_people_order",
    ),
    path(
        "manage/leadership/people/<int:pk>/remove/",
        leadership_views.admin_leadership_person_remove,
        name="hub_admin_leadership_person_remove",
    ),
    path(
        "manage/leadership/people/<int:pk>/roles/add/",
        leadership_views.admin_leadership_role_add,
        name="hub_admin_leadership_role_add",
    ),
    path(
        "manage/leadership/roles/<int:pk>/save/",
        leadership_views.admin_leadership_role_save,
        name="hub_admin_leadership_role_save",
    ),
    path(
        "manage/leadership/roles/<int:pk>/delete/",
        leadership_views.admin_leadership_role_delete,
        name="hub_admin_leadership_role_delete",
    ),
    path(
        "manage/leadership/badges/add/",
        leadership_views.admin_leadership_badge_add,
        name="hub_admin_leadership_badge_add",
    ),
    path(
        "manage/leadership/badges/<int:pk>/save/",
        leadership_views.admin_leadership_badge_save,
        name="hub_admin_leadership_badge_save",
    ),
    path(
        "manage/leadership/badges/<int:pk>/delete/",
        leadership_views.admin_leadership_badge_delete,
        name="hub_admin_leadership_badge_delete",
    ),
    path(
        "manage/leadership/badges/<int:pk>/give/<int:member_pk>/",
        leadership_views.admin_leadership_badge_give,
        name="hub_admin_leadership_badge_give",
    ),
    path(
        "manage/leadership/badges/<int:pk>/take/<int:member_pk>/",
        leadership_views.admin_leadership_badge_take,
        name="hub_admin_leadership_badge_take",
    ),
    # --- Notification copy catalogue (design §2.3 + §2.4, Decision 6) ---
    path("manage/notifications/", notification_views.catalogue, name="hub_admin_notifications"),
    path(
        "manage/notifications/<str:event_key>/<str:channel>/edit/",
        notification_views.edit_copy,
        name="hub_admin_notification_edit",
    ),
    path(
        "manage/notifications/<str:event_key>/<str:channel>/preview/",
        notification_views.preview_copy,
        name="hub_admin_notification_preview",
    ),
    path(
        "manage/notifications/<str:event_key>/email/visual/",
        notification_views.preview_email_visual,
        name="hub_admin_notification_visual",
    ),
    path(
        "manage/notifications/<str:event_key>/<str:channel>/revert/<int:version_id>/",
        notification_views.revert_copy,
        name="hub_admin_notification_revert",
    ),
    path(
        "manage/notifications/<str:event_key>/discord/",
        notification_views.edit_discord_route,
        name="hub_admin_notification_discord",
    ),
]
