"""Declared registry of every scheduled background job — one source of truth.

The dispatcher (``run_scheduled_tasks``) iterates this list instead of hard-coded
tuples, the standalone crons (``airtable_pull``) record through the same helper, and
the Automations page renders it. Because all three read the same
registry, the admin list can never drift out of sync with what actually runs.

``is_enabled`` and ``record_run`` are the two shared helpers. The dispatcher gates on
``is_enabled``; the "Run now" view deliberately does NOT, because a manual override
should run even a paused job. One job refuses: Discord removals raise :class:`JobSwitchedOffError`
while switched off, and that leaves no run behind (#1943). Both wrap each run in ``record_run``, so every run —
scheduled or manual — is recorded uniformly.

A failure alerts the Webmasters at once, except a scheduled DAILY, WEEKLY or MONTHLY run:
its window retries it, so the dispatcher holds that alert and sends it after the window only
if no retry recovered (``alert_unrecovered_failures``, #933).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.core.management.base import CommandError
from django.db import models
from django.utils import timezone

logger = logging.getLogger(__name__)

RUN_HISTORY_RETENTION_DAYS = 90

# The hour (UTC) the airtable_pull cron imports members: Render's "0 10 * * *". The schedule
# itself lives in the Render dashboard (render.yaml says the same but is not linked to the
# service), so this is the one place the code knows it. Keep the two in step.
AIRTABLE_PULL_UTC_HOUR = 10

# How much of a failed run's error line the Webmaster alert quotes (push trims it further).
ALERT_ERROR_LIMIT = 300

# How long a job's run may stay RUNNING before ``check_task_queue`` marks it FAILED (#1647). The slowest
# job took 6 minutes in the 60 days to 2026-12-12; a run still RUNNING an hour on lost its process (a
# deploy, an out of memory kill) and would otherwise say RUNNING for ever.
DEFAULT_RUN_TIMEOUT = timedelta(hours=1)

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from core.models import ScheduledTaskRun


class Cadence(models.TextChoices):
    ALWAYS = "always", "Every 15 minutes"  # dispatcher, every tick
    HOURLY = "hourly", "Hourly"  # dispatcher, once per UTC hour
    DAILY = "daily", "Daily (~6 AM PT)"  # dispatcher, only when UTC hour == 13
    WEEKLY = "weekly", "Weekly (Mon ~6 AM PT)"  # dispatcher, only Mondays when UTC hour == 13
    MONTHLY = "monthly", "Monthly (1st, ~6 AM PT)"  # dispatcher, only on the 1st when UTC hour == 13
    EXTERNAL = "external", "Own schedule"  # separate Render cron (airtable_pull)


# The frequencies an admin may pick for a job on Automations, in the dropdown's order (#1427).
PICKABLE_CADENCES: tuple[str, ...] = (Cadence.ALWAYS, Cadence.HOURLY, Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY)

# The cadences that run once per window (one UTC hour), a failed run retrying within it.
WINDOWED_CADENCES: tuple[str, ...] = (Cadence.HOURLY, Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY)


class Trigger(models.TextChoices):
    SCHEDULED = "scheduled", "Scheduled"
    MANUAL = "manual", "Run now"
    COMMAND = "command", "Command line"  # a one-time management command run by hand (#898)


@dataclass(frozen=True)
class ScheduledJob:
    """One row of the registry. ``key`` == the management command name, and is also the
    ``ScheduledTaskRun.task_key`` / ``ScheduledJobState.task_key`` this job records under."""

    key: str
    name: str
    description: str
    command: str
    schedule_label: str
    cadence: str
    toggleable: bool = True  # False → the dashboard shows a static "Always on" chip, no toggle
    money_job: bool = False  # True → "Run now" routes through a confirm modal; still never --force
    # True → same confirm modal, for a job that is irreversible but does not touch money.
    # Kept separate from money_job because that flag also renders a "charges cards" badge,
    # and labelling an email job that way would be false to the admin reading it.
    confirm_before_run: bool = False
    default_enabled: bool = True  # False → OFF until an admin turns it on; absence of a state row means OFF, not ON
    # The pickable frequencies this job's own logic cannot work at, each as (cadence, reason).
    # Every other one is offered on Automations (#1427: every job gets every frequency it can run at).
    excluded_cadences: tuple[tuple[str, str], ...] = ()
    # How long one run may take before it counts as lost (``fail_overdue_runs``).
    timeout: timedelta = DEFAULT_RUN_TIMEOUT
    # The key of a job above this one that it must follow within a tick, so when the dispatcher moves
    # that job to the end (``retry_order``) this one moves behind it.
    after: str = ""

    @property
    def cadence_choices(self) -> tuple[str, ...]:
        """The frequencies an admin may pick on Automations: every pickable one this job does not
        exclude. Empty for an ``EXTERNAL`` job, whose schedule is its own cron."""
        if self.cadence == Cadence.EXTERNAL:
            return ()
        excluded = {cadence for cadence, _reason in self.excluded_cadences}
        return tuple(cadence for cadence in PICKABLE_CADENCES if cadence not in excluded)

    def cadence_from(self, chosen: dict[str, str]) -> str:
        """The frequency this job runs at: the admin's pick from ``chosen`` when it is one this
        job offers, else its own ``cadence``."""
        pick = chosen.get(self.key, "")
        return pick if pick in self.cadence_choices else self.cadence


# Reasons shared by several jobs' ``excluded_cadences`` (#1427).
_NEXT_15_MINUTES = (
    "Sends only what falls due in the next 15 minutes (core.events.scheduling), so a wider gap skips "
    "the sends in between for good."
)
_ONE_DAY_AHEAD = (
    "Sends what falls due before the next morning run (core.events.scheduling.daily_batch), so runs "
    "a week or a month apart skip the reminders of the days between."
)
_MORNING_ONLY = "Sends only from {hour} AM Pacific, and the daily, weekly and monthly runs come at 5 or 6 AM."
_TEN_A_RUN = (
    "Posts at most 10 new ones a run (ANNOUNCE_CAP) and marks the rest posted without posting them, and "
    "skips any that started since the last run, so a week apart loses most of them."
)
_HOURLY_AND_BELOW = (Cadence.HOURLY, Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY)
_COUNCIL_CATCH_UP = (
    "Sends a reminder only within 6 hours after its time (CouncilReminder.CATCH_UP), so a wider gap skips "
    "reminders for good."
)


def _excluding(cadences: tuple[str, ...], reason: str) -> tuple[tuple[str, str], ...]:
    """``excluded_cadences`` entries for several frequencies that share one reason."""
    return tuple((cadence, reason) for cadence in cadences)


SCHEDULED_JOBS: list[ScheduledJob] = [
    ScheduledJob(
        key="send_daily_reminders",
        name="Daily reminders",
        description=(
            "Each morning, sends every reminder due before the next morning: class and tour reminders, "
            "event reminders, the warning on a class under its minimum signups, space agreement expiry, "
            "and the guild voting reminders on their day. Early, never late, and nobody gets one twice."
        ),
        command="send_daily_reminders",
        schedule_label="Daily (~6 AM PT)",
        cadence=Cadence.DAILY,
        excluded_cadences=_excluding((Cadence.WEEKLY, Cadence.MONTHLY), _ONE_DAY_AHEAD),
    ),
    ScheduledJob(
        key="take_cycle_snapshot",
        name="Funding cycle snapshots",
        description=(
            "On the 1st, records the month that just closed so its results are preserved, and makes its "
            "voting results draft."
        ),
        command="take_cycle_snapshot",
        schedule_label="Monthly (1st, ~6 AM PT)",
        cadence=Cadence.MONTHLY,
        excluded_cadences=(
            (
                Cadence.WEEKLY,
                "Counts the votes as they stand when it runs, so a run up to a week after the month closes counts the new month's changes.",
            ),
        ),
    ),
    ScheduledJob(
        key="rollup_page_views",
        name="Usage rollup",
        description=(
            "Folds each finished week of page views into the weekly usage table, then deletes page views older than 90 days."
        ),
        command="rollup_page_views",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="send_queued_announcements",
        name="Queued announcements",
        description="Sends the site-wide announcements queued from the composer, such as the monthly voting results.",
        command="send_queued_announcements",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        # Not toggleable. The dispatcher skips a disabled job before it records a run, so
        # pausing this one would leave an admin's queued announcement never sent, with no
        # run record and nothing in the composer or the voting UI to show it had stalled.
        toggleable=False,
    ),
    ScheduledJob(
        key="send_email_poll_reminders",
        name="Poll reminders",
        description=(
            "Sends the one reminder a sender asked for to everyone a poll from Email Members went to "
            "who has not answered, 1 to 3 days before it closes."
        ),
        command="send_email_poll_reminders",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "The reminder goes 1 to 3 days before the poll closes, so a run a week apart mostly finds it closed.",
        ),
    ),
    ScheduledJob(
        key="draft_email_poll_results",
        name="Poll results drafts",
        description=(
            "When a poll from Email Members closes, makes a results email draft in Drafts with its totals, "
            "for the sender to write a note and send."
        ),
        command="draft_email_poll_results",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="send_staff_digests",
        name="Staff request digest",
        description=("Sends each reviewer one email at 8 AM listing the class review requests still waiting on them."),
        command="send_staff_digests",
        schedule_label="Hourly (sends from 8 AM)",
        cadence=Cadence.HOURLY,
        # Not toggleable: review requests no longer email on their own (#894), so pausing
        # this would leave reviewers with the bell alone and nothing saying so.
        toggleable=False,
        excluded_cadences=_excluding((Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY), _MORNING_ONLY.format(hour=8)),
    ),
    ScheduledJob(
        key="take_reconciliation_snapshot",
        name="Reconciliation month-end snapshots",
        description="Freezes the prior month's per-recipient payout allocation once, at month end, and emails it to the admins.",
        command="take_reconciliation_snapshot",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="auto_complete_orientations",
        name="Auto-complete orientations",
        description="Marks past orientation bookings complete so members finish onboarding.",
        command="auto_complete_orientations",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="log_finished_reservations",
        name="Log finished reservations",
        description='Posts "Reservation happened" to the activity log once a confirmed equipment reservation ends.',
        command="log_finished_reservations",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="enforce_class_minimums",
        name="Class minimum signups",
        description=(
            "Cancels and refunds a class still under its minimum signups once its registration closes. "
            "The warning to its instructors a day before goes out with the daily reminders."
        ),
        command="enforce_class_minimums",
        schedule_label="Hourly",
        cadence=Cadence.HOURLY,
        excluded_cadences=_excluding(
            (Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY),
            "Cancels a class once its registration closes, so a day or more apart leaves a class that closed "
            "short open to signups and its refunds waiting.",
        ),
    ),
    ScheduledJob(
        key="publish_scheduled_posts",
        name="Publish scheduled Instagram posts",
        description=(
            "Posts each Content Calendar post to Instagram at its day and time. A post more than 2 hours "
            "past its time when first seen is left for posting by hand. Off while the Meta keys are blank."
        ),
        command="publish_scheduled_posts",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding(
            _HOURLY_AND_BELOW,
            "Posts go out within 15 minutes of their time, and one more than 2 hours late is left for posting "
            "by hand, so an hour or more apart would post late or not at all.",
        ),
    ),
    ScheduledJob(
        key="publish_due_events",
        name="Publish scheduled events",
        description="Makes scheduled events and announcements go live at their planned time.",
        command="publish_due_events",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="finish_event_announcements",
        name="Finish event announcements",
        description=(
            "Finishes telling members about a newly published event when the send was interrupted, "
            "such as by a redeploy. Nobody is told twice."
        ),
        command="finish_event_announcements",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        # Not toggleable, for the reason send_queued_announcements is not: paused, an
        # interrupted event announcement would stay unsent with no run record to show it.
        toggleable=False,
    ),
    ScheduledJob(
        key="send_event_reminders",
        name="Event starting now pings",
        description=(
            "Tells members an event they can attend is starting, as it starts, for events that ask for it. "
            "The reminders days before go out with the daily reminders."
        ),
        command="send_event_reminders",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding(_HOURLY_AND_BELOW, _NEXT_15_MINUTES),
    ),
    ScheduledJob(
        key="run_membership_dates",
        name="Membership dates",
        description=(
            "Starts each membership on the day set on Manage Memberships, ends each one after its last day, "
            "and sends Airtable any membership change it has not received."
        ),
        command="run_membership_dates",
        schedule_label="Hourly",
        cadence=Cadence.HOURLY,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "A last day or a start date set for this week would be acted on days late.",
        ),
    ),
    ScheduledJob(
        key="send_council_reminders",
        name="Council Meeting reminders",
        description=(
            "Sends the reminders set on the Council Reminders page before the next Council Meeting: Discord posts "
            "in #leadership-general and emails to guild leads and staff, each once per meeting."
        ),
        command="send_council_reminders",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding((Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY), _COUNCIL_CATCH_UP),
    ),
    ScheduledJob(
        key="send_tour_follow_ups",
        name="Tour follow up emails",
        description=(
            "Sends each guest the Tour Follow Up email the set number of hours after their tour ends. "
            "Idle while Tour Settings leaves the hours blank."
        ),
        command="send_tour_follow_ups",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="sync_tour_calendars",
        name="Tour guide Google Calendars",
        description=(
            "Adds booked facility tours to each Tour Guide's connected Google Calendar, moves and removes "
            "them as tours change, and reads the times the calendar shows them busy so those tour times "
            "are not offered. A write that fails is tried again on a later run."
        ),
        command="sync_tour_calendars",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="send_payouts",
        name="Send instructor and orientor payouts",
        description=(
            "Records each instructor and orientor share as it falls due and sends it through Stripe. "
            "Idle while payouts are off in Payments, Stripe tab."
        ),
        command="send_payouts",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        # Like bill_tabs: BillingSettings.connect_enabled is the switch, so no second, hidden one here.
        toggleable=False,
        money_job=True,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "A share still unsent 3 days after it falls due is given up and owed by hand (PAYOUT_SEND_WINDOW).",
        ),
    ),
    ScheduledJob(
        key="bill_tabs",
        name="Charge member tabs",
        description="Runs member-tab billing and sends receipts on scheduled billing days.",
        command="bill_tabs",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        toggleable=False,
        money_job=True,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "Charges only on the billing day set in Payments, which a Monday or a 1st run reaches only by chance.",
        ),
    ),
    ScheduledJob(
        key="retry_calendar_pushes",
        name="Retry Google Calendar pushes",
        description="Re-sends event updates to Google Calendar that didn't go through the first time.",
        command="retry_calendar_pushes",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="retry_discord_event_pushes",
        name="Retry Discord event pushes",
        description="Re-sends events to the Discord server's Events that didn't go through, and keeps repeating events current.",
        command="retry_discord_event_pushes",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="retry_eventbrite_pushes",
        name="Retry Eventbrite pushes",
        description="Re-sends class listings to Eventbrite that didn't go through the first time.",
        command="retry_eventbrite_pushes",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="refresh_class_posts",
        name="Class posts refresh",
        description=(
            "Queues a background task that redraws every class's Instagram posts and files the next 14-day post of "
            "a class run on single days. Never touches a posted, publishing or declined post. Newsletters and "
            "catalogs are built from the Newsletter tab instead. A class that can't be drawn shows as a failed "
            "background task, not here."
        ),
        command="refresh_class_posts",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "It files each class's next 14-day post as its day comes, so a week or a month apart would skip posts.",
        ),
    ),
    ScheduledJob(
        key="check_eventbrite_listings",
        name="Eventbrite listing check",
        description=(
            "Reads each class listed on Eventbrite: its status there, placed orders, attendees and "
            "refunded or cancelled orders, for the class's Eventbrite tab. Alerts the Webmasters once "
            "when a listing plfog published turns back to a draft or is deleted. Never changes a listing."
        ),
        command="check_eventbrite_listings",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="sync_discord_guild_roles",
        name="Sync Discord guild roles",
        description=(
            "Adds members who react in #choose-your-guild to that guild and gives every reactor the "
            "guild's Discord role. A member who took their reaction off leaves the guild and loses the role."
        ),
        command="sync_discord_guild_roles",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="announce_calendar_events",
        name="New-event Discord posts",
        description="Posts newly added calendar events and classes to the #calendar Discord channel.",
        command="announce_calendar_events",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding((Cadence.WEEKLY, Cadence.MONTHLY), _TEN_A_RUN),
    ),
    ScheduledJob(
        key="post_weekly_calendar_digest",
        name="Weekly calendar digest",
        description="Posts the coming week's calendar lineup to the #calendar Discord channel.",
        command="post_weekly_calendar_digest",
        schedule_label="Mon ~6 AM",
        cadence=Cadence.WEEKLY,
    ),
    ScheduledJob(
        key="announce_new_classes",
        name="New-class Discord posts",
        description="Posts newly published classes to the Discord #classes channel.",
        command="announce_new_classes",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding((Cadence.WEEKLY, Cadence.MONTHLY), _TEN_A_RUN),
    ),
    ScheduledJob(
        key="post_weekly_classes_digest",
        name="Weekly classes digest",
        description="Posts the coming week's class lineup to the Discord #classes channel.",
        command="post_weekly_classes_digest",
        schedule_label="Mon ~6 AM",
        cadence=Cadence.WEEKLY,
    ),
    ScheduledJob(
        key="sync_discord_roles",
        name="Daily Discord role sync",
        description=(
            "Gives each guild member who linked Discord their guild's role (never takes one away), then "
            "keeps the leadership, Guild Officers, Guild Leads, Tour Guides and Instructors roles in step."
        ),
        command="sync_discord_roles",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="sync_all_sources",
        name="Nightly calendar & class sync",
        description="Refreshes every calendar feed and imports classes overnight.",
        command="sync_all_sources",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        # Before generation (daily jobs run in list order), so the night starts from current Orientors.
        key="retire_stale_orientor_hours",
        name="Retire hours of former Orientors",
        description=(
            "Removes open orientation times posted by people who no longer run that guild or tool, "
            "or whose membership is no longer active. Times someone already booked stay, and so do the "
            "person's repeating hours, which offer times again if they come back."
        ),
        command="retire_stale_orientor_hours",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="start_mailchimp_series",
        name="Mailchimp email series",
        description=(
            "Tags first time students in Mailchimp the day after their class, and tour visitors who "
            "never joined the day after their first tour, so the Class Takers and Tour Takers series "
            "start. Only contacts already on the Mailchimp list, and never twice."
        ),
        command="start_mailchimp_series",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "Starts a series only for a class or tour in the last 3 days, so a week apart misses most of them.",
        ),
    ),
    ScheduledJob(
        key="refresh_class_states",
        name="Class states",
        description=("Moves each class between Scheduled, Between runs and Retired as its dates pass."),
        command="refresh_class_states",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="generate_orientation_slots",
        name="Generate orientation slots",
        description="Opens the next batch of bookable orientation time slots.",
        command="generate_orientation_slots",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
        after="retire_stale_orientor_hours",
    ),
    ScheduledJob(
        key="welcome_new_members",
        name="Welcome emails for new members",
        description=(
            "Emails new paying members their sign-in link once they're active in Airtable, so they know "
            "their account is ready. Off by default."
        ),
        command="welcome_new_members",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
        default_enabled=False,
        # "Run now" bypasses the enabled toggle by design, and this job sends mail that
        # cannot be recalled, so it asks first.
        confirm_before_run=True,
    ),
    ScheduledJob(
        key="expire_orientation_payment_holds",
        name="Release abandoned orientation checkouts",
        description="Releases orientation seats held by checkouts that were never completed.",
        command="expire_orientation_payment_holds",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="release_orientation_card_holds",
        name="Release unconfirmed orientation card holds",
        description=(
            "Declines orientation requests no Orientor confirmed within 72 hours or by their start time, releasing "
            "any hold on the member's card before Stripe's 7 day limit and emailing them why."
        ),
        command="release_orientation_card_holds",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "Must release the hold on day 6, before Stripe drops it on day 7; a week apart misses that day.",
        ),
    ),
    ScheduledJob(
        key="release_reservation_payment_holds",
        name="Release abandoned reservation checkouts",
        description="Releases equipment time held by paid reservations whose checkout was never completed.",
        command="release_reservation_payment_holds",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="release_cubby_payment_holds",
        name="Release abandoned cubby checkouts",
        description="Frees cubbies held by rent checkouts that were never paid, after asking Stripe about each.",
        command="release_cubby_payment_holds",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="release_abandoned_class_holds",
        name="Release abandoned class checkouts",
        description="Releases class seats held by signups whose Stripe checkout was never completed.",
        command="release_abandoned_class_holds",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="airtable_pull",
        name="Airtable member pull",
        description="Imports member and space updates from Airtable.",
        command="airtable_pull",
        schedule_label="Nightly ~3 AM",
        cadence=Cadence.EXTERNAL,
    ),
    ScheduledJob(
        key="sync_interested_rsvps",
        name="Discord Interested sync",
        description="Folds Interested marks on Discord server events into the event RSVP lists.",
        command="sync_interested_rsvps",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="sweep_stale_refunds",
        name="Sweep stale refunds",
        description="Marks refunds that never reached Stripe as failed so they can be retried.",
        command="sweep_stale_refunds",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="sync_stripe_fees",
        name="Stripe fees and payouts",
        description=(
            "Records what Stripe kept as its fee on each payment, what reached the bank, and the payout that "
            "carried it, for the Reconciliation and Payment reports."
        ),
        command="sync_stripe_fees",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="send_orientation_bill_reminders",
        name="Orientation bill reminders",
        description=(
            "Reminds members of an unpaid orientation bill 7, 14 and 30 days after it was sent, "
            "and tells the orientor who ran it when it is still unpaid at 30 days."
        ),
        command="send_orientation_bill_reminders",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
        excluded_cadences=(
            (
                Cadence.MONTHLY,
                "Sends only the latest step due, so a run a month apart skips the 7 and 14 day reminders.",
            ),
        ),
    ),
    ScheduledJob(
        key="send_fine_invoices",
        name="Fine invoices",
        description=(
            "Emails a member the invoice for a fine once their 48 hours to contest it are over. A fine that was "
            "upheld or reduced is invoiced when it is decided; this sends any that did not go out then. Also tells the "
            "source of authority when agreed work is past its due date, and admins when a fine is unpaid 30 days "
            "after its invoice, once each."
        ),
        command="send_fine_invoices",
        schedule_label="Hourly",
        cadence=Cadence.HOURLY,
    ),
    ScheduledJob(
        key="send_wiki_guild_digest",
        name="Guild wiki digest",
        description=(
            "Emails each guild's leadership a monthly summary of their wiki, and prunes old "
            "search-miss rows. The digest only goes out on the 1st; the prune runs daily."
        ),
        command="send_wiki_guild_digest",
        schedule_label="Daily (digest on the 1st)",
        cadence=Cadence.DAILY,
        excluded_cadences=(
            (Cadence.WEEKLY, "Sends only on the 1st, which a Monday run reaches about one month in seven."),
        ),
    ),
    ScheduledJob(
        key="remind_monthly_update",
        name="Monthly Update reminder",
        description=(
            "On the 1st, tells every admin in the bell and by email that last month's Monthly Update for "
            "members is drafted and ready to send."
        ),
        command="remind_monthly_update",
        schedule_label="Monthly (1st, ~6 AM PT)",
        cadence=Cadence.MONTHLY,
    ),
    ScheduledJob(
        key="send_kiln_use_report",
        name="Kiln use report",
        description=(
            "Emails the Ceramics Guild's lead and staff last month's Kiln Use Overview: bisque and glaze "
            "runs, pieces fired, and kiln space by maker, clay and glaze. Only on the 1st, and not for a "
            "month with no firings."
        ),
        command="send_kiln_use_report",
        schedule_label="Daily (report on the 1st)",
        cadence=Cadence.DAILY,
        excluded_cadences=(
            (Cadence.WEEKLY, "Sends only on the 1st, which a Monday run reaches about one month in seven."),
        ),
    ),
    ScheduledJob(
        key="send_overdue_review_alerts",
        name="Overdue class reviews",
        description=(
            "Posts each class review that has waited 3 days or more to the member portal alerts "
            "channel on Discord, again every 3 days while it waits."
        ),
        command="send_overdue_review_alerts",
        schedule_label="Nightly ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="prune_task_results",
        name="Background task cleanup",
        description="Deletes finished background task results: successes after 30 days, failures after 90.",
        command="prune_task_results",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="clearsessions",
        name="Expired login cleanup",
        description="Deletes logins and visitor sessions that have already expired. Nobody is logged out by it.",
        command="clearsessions",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
    ),
    ScheduledJob(
        key="check_task_queue",
        name="Background task watch",
        description=(
            "Alerts the Webmasters about every background task that failed, and fails when a task has "
            "waited over 10 minutes for the task worker or run over an hour. A task still running after "
            "6 hours, or an automation run still running past its time limit, is marked failed, because "
            "the process that ran it is gone."
        ),
        command="check_task_queue",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
        excluded_cadences=_excluding(
            (Cadence.WEEKLY, Cadence.MONTHLY),
            "Alerts the task failures of the last day only (FAILURES_LOOK_BACK), so a run a week apart misses most.",
        ),
    ),
    # Must stay after sync_all_sources: daily jobs run in list order, and the check reads the
    # Google rows that import brings in (#953).
    ScheduledJob(
        key="check_needs_attention",
        name="Guild needs attention",
        description=(
            "Checks every active guild for things its staff should have in order, such as something "
            "coming up, and puts an inbox item in front of its leads and staff when one is missing."
        ),
        command="check_needs_attention",
        schedule_label="Daily ~6 AM",
        cadence=Cadence.DAILY,
        after="sync_all_sources",
    ),
    ScheduledJob(
        key="announce_live_requests",
        name="Requests gone live",
        description=(
            "Once a release that lists feedback requests is serving, marks each one Live and tells "
            "the member who asked, once."
        ),
        command="announce_live_requests",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="fetch_video_thumbnails",
        name="Instagram video pictures",
        description=(
            "Copies the post picture for each class with an Instagram video link, so the class page "
            "shows it. A post that cannot be fetched is tried again a day later."
        ),
        command="fetch_video_thumbnails",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="queue_discord_pings",
        name="Discord pings to Spotlight",
        description=(
            "Reads new Discord messages and queues each one that pings @everyone or a guild for review "
            "in Admin Tools > Spotlight. Nothing goes live until an admin approves it."
        ),
        command="queue_discord_pings",
        schedule_label="Every 15 min",
        cadence=Cadence.ALWAYS,
    ),
    ScheduledJob(
        key="process_discord_removals",
        name="Remove ex-members from Discord",
        description=(
            "Warns members whose membership ended by Discord DM, and removes them from the Discord "
            "on the next run unless they are active again. While this is on, suspending a member also "
            "removes them from the Discord, at once and with no DM. Off by default."
        ),
        command="process_discord_removals",
        schedule_label="Weekly",
        cadence=Cadence.WEEKLY,
        default_enabled=False,
        excluded_cadences=_excluding(
            (Cadence.ALWAYS, Cadence.HOURLY, Cadence.MONTHLY),
            "Its warning's wait is set for daily and weekly only (DiscordRemoval.FORMER_WAITS).",
        ),
    ),
]

JOBS_BY_KEY: dict[str, ScheduledJob] = {job.key: job for job in SCHEDULED_JOBS}


def is_enabled(key: str) -> bool:
    """Whether a job is currently allowed to run.

    With no state row the answer is the job's own ``default_enabled``, so a job that ships
    off stays off on a fresh database instead of firing on the next deploy. Manual
    "Run now" bypasses this — a manual override should run even a paused job — unless the job's
    own work asks it, as Discord removals do (#1943)."""
    from core.models import ScheduledJobState

    return ScheduledJobState.objects.is_enabled(key)


def current_cadence(key: str) -> str:
    """The frequency a registry job runs at right now, with an admin's pick applied."""
    from core.models import ScheduledJobState

    return JOBS_BY_KEY[key].cadence_from(ScheduledJobState.objects.cadences())


def has_succeeded_since(key: str, since: datetime) -> bool:
    """Whether a job already completed OK at or after ``since``.

    The dispatcher uses this to make windowed jobs (``WINDOWED_CADENCES``) run once per window
    instead of once per 15-minute tick: those cadences qualify for a whole UTC hour, so the cron fires them
    ~4 times each window otherwise (the duplicate #classes digests were this bug). A FAILED
    run does not count, so a transient failure still retries within the same window — which
    is exactly how a job recovers mid-window once its underlying cause is fixed.
    """
    from core.models import ScheduledTaskRun

    return ScheduledTaskRun.objects.filter(
        task_key=key, status=ScheduledTaskRun.Status.OK, started_at__gte=since
    ).exists()


def retry_order(since: datetime) -> list[ScheduledJob]:
    """:data:`SCHEDULED_JOBS`, with each job a tick since ``since`` started and never finished moved to the end.

    A run still RUNNING from an earlier tick means its process died in that job (an out of memory kill), and
    every job listed after it never started. In list order each retry would die in the same place, which is how
    the daily jobs after ``refresh_class_posts`` missed two mornings (#1865). Several such jobs go oldest try
    first, so each gets a turn. A job that must follow one of them (``ScheduledJob.after``) stays behind it.
    """
    from core.models import ScheduledTaskRun

    unfinished: dict[str, datetime] = dict(
        ScheduledTaskRun.objects.filter(
            status=ScheduledTaskRun.Status.RUNNING, trigger=Trigger.SCHEDULED, started_at__gte=since
        )
        .order_by("started_at")  # a job's latest try is the one kept
        .values_list("task_key", "started_at")
    )
    in_turn = since - timedelta(seconds=1)  # sorts before every unfinished run; the sort keeps list order within a tie
    return sorted(
        SCHEDULED_JOBS, key=lambda job: max(unfinished.get(job.key, in_turn), unfinished.get(job.after, in_turn))
    )


class JobSwitchedOffError(CommandError):
    """A job that does nothing by hand while its switch is off was run by hand (#1943).

    A ``CommandError``, so the command run from a shell prints the sentence and no traceback.
    """

    def __init__(self, key: str) -> None:
        super().__init__(f"{JOBS_BY_KEY[key].name} is switched off, so nothing was done.")


@contextlib.contextmanager
def record_run(
    key: str,
    *,
    trigger: str,
    actor: User | None = None,
    defer_alert: bool = False,
) -> Iterator[ScheduledTaskRun]:
    """Open a ``ScheduledTaskRun`` (RUNNING), run the wrapped body, then mark it OK on a
    clean exit or FAILED (capturing the error) on an exception — and **re-raise**, so the
    dispatcher's per-task try/except still logs and continues. This is the single writer of
    ``ScheduledTaskRun``: the dispatcher, ``airtable_pull``, and the Run-now view all use it.

    A failure also alerts the Webmasters (:func:`alert_webmasters`) before the re-raise, for
    every trigger, unless ``defer_alert`` is set. The dispatcher sets it for a DAILY, WEEKLY or
    MONTHLY run, whose failure a later tick in the window retries; the window's end decides that
    alert instead (:func:`alert_unrecovered_failures`). The alert never raises, so the job's
    own exception is what propagates.

    A job that refuses because it is switched off (:class:`JobSwitchedOffError`) did not run: its
    row is deleted, nobody is alerted, and the refusal propagates for the caller to report.
    """
    from core.models import ScheduledTaskRun

    run = ScheduledTaskRun.objects.create(
        task_key=key,
        trigger=trigger,
        actor=actor if (actor is not None and getattr(actor, "pk", None)) else None,
        status=ScheduledTaskRun.Status.RUNNING,
        # The field default holds the original timezone.now, so a spec patching that name pins every clock but this one.
        started_at=timezone.now(),
    )
    token = _current_run.set(run)
    try:
        yield run
    except JobSwitchedOffError:
        run.delete()
        raise
    except Exception as exc:
        run.mark_failed(exc)
        if not defer_alert:
            alert_webmasters(run, exc)
        raise
    else:
        run.mark_ok()
        _prune_run_history(key)
    finally:
        _current_run.reset(token)


# The run ``record_run`` has open, so an action the wrapped command takes can name its run
# (``AutomationAction.record``) although ``call_command`` hands the command no run object.
_current_run: ContextVar[ScheduledTaskRun | None] = ContextVar("current_scheduled_run", default=None)


def current_run() -> ScheduledTaskRun | None:
    """The run ``record_run`` currently has open in this context, or ``None`` outside one."""
    return _current_run.get()


def automations_path() -> str:
    """The Automations page (#922), where every job's run history lives."""
    from django.urls import reverse

    return reverse("hub_admin_automations")


def alert_webmasters(run: ScheduledTaskRun, exc: Exception | None = None) -> None:
    """Tell the Webmasters that ``run`` failed: at most one alert per job per Pacific day.

    The ``automation.failed`` event reaches the WEBMASTER capability holders only. Its
    period is the job key plus the Pacific date of the failure, so the delivery ledger
    lets one alert through per job, per person, per day: a job failing every 15 minutes
    alerts once, and two jobs failing the same day alert twice.

    The alert has to survive the kind of failure it reports. The incident behind it was an
    email template that could not render in the cron, so the alert carries plain text with
    no template (``html_body`` stays ``None``, so nothing loads ``{% static %}``), and it goes
    out in two passes: the bell and push for every Webmaster first, then the email. Within
    one ``emit`` a raising channel stops the rest of that person's channels and every
    later person, so a failing email would otherwise cost the push and the other
    Webmasters their alerts. The bell and push slots are already claimed when the email
    pass runs, so it sends the email alone. An email that fails releases its slot and is
    retried on the job's next alert that day: its next failure, or for a held DAILY, WEEKLY or MONTHLY
    alert the next tick after its window.

    ``exc`` is ``None`` when the alert comes after the window, from the run row alone; it only
    names the exception type when the run's error is empty.

    Never raises: each pass logs its own failure with ``logger.exception``.
    """

    def describe() -> _Failure:
        # .get, not [key]: a KeyError here would be swallowed by _alert_pass and cost the
        # whole alert, so a key the registry no longer knows is named by its key instead.
        job = JOBS_BY_KEY.get(run.task_key)
        return _Failure(
            period_key=run.task_key,
            name=job.name if job is not None else run.task_key,
            failed_at=run.finished_at,
            # run.error is str(exc), not a traceback, so the headline is the FIRST line.
            error_lines=run.error.splitlines(),
            fallback=type(exc).__name__ if exc is not None else "no message",
            path=automations_path(),
            where="the run history on the Automations page",
        )

    _alert_twice(describe, f"the {run.task_key} automation")


def alert_task_failed(*, task_path: str, task_name: str, finished_at: datetime | None, error_lines: list[str]) -> None:
    """Tell the Webmasters that a durable queue task failed: at most one alert per task per Pacific day.

    The same ``automation.failed`` alert as :func:`alert_webmasters`, with the same plain text,
    the same two passes and the same once a day ledger; its period is the task's module path
    plus the Pacific date. ``error_lines`` is the failed exception's message (the receiver in
    ``core/tasks.py`` cuts it out of the traceback), and its first line is the headline. The
    link opens the failed tasks in the admin. Never raises.
    """

    def describe() -> _Failure:
        return _Failure(
            period_key=task_period_key(task_path),
            name=f"Background task {task_name}",
            failed_at=finished_at,
            error_lines=error_lines,
            fallback="no message",
            path=failed_tasks_path(),
            where="the failed background tasks in the admin",
        )

    _alert_twice(describe, f"the {task_path} task")


# The bell row keeps the emit's period (``Notification.period``, 100 characters, the tighter of
# it and the delivery ledger's 120), so a task alert's period is held to it.
ALERT_PERIOD_MAX = 100


def task_period_key(task_path: str) -> str:
    """The ledger key for a task's alert: ``task:<module path>``, shortened to fit when long.

    A path too long keeps its start and ends with a hash of the whole path, so two long paths
    with the same start still alert apart, and the same path always gets the same key.
    """
    import hashlib

    from core.events.registry import AUTOMATION_FAILED

    key = f"task:{task_path}"
    room = ALERT_PERIOD_MAX - len(f"{AUTOMATION_FAILED}::2026-01-01")  # the period around the key
    if len(key) <= room:
        return key
    digest = hashlib.sha256(task_path.encode()).hexdigest()[:16]
    return f"{key[: room - len(digest) - 1]}#{digest}"


def failed_tasks_path() -> str:
    """The admin list of failed durable queue tasks (``django_tasks_db``'s ``DBTaskResult``)."""
    from django.urls import reverse

    return f"{reverse('admin:django_tasks_database_dbtaskresult_changelist')}?status__exact=FAILED"


@dataclass(frozen=True)
class _Failure:
    """What one failure alert says, whether a scheduled job or a durable queue task failed."""

    period_key: str
    name: str
    failed_at: datetime | None
    error_lines: list[str]
    fallback: str
    path: str
    where: str


def _alert_twice(describe: Callable[[], _Failure], subject: str) -> None:
    """Bell and push first, then the email (see :func:`alert_webmasters` for why two passes)."""
    _alert_pass(describe, subject, suppress_email=True)
    _alert_pass(describe, subject, suppress_push=True)


def _alert_pass(
    describe: Callable[[], _Failure], subject: str, *, suppress_email: bool = False, suppress_push: bool = False
) -> None:
    """One emit of the failure alert, logging instead of raising (see :func:`alert_webmasters`)."""
    from django.conf import settings
    from django.utils.formats import date_format
    from django.utils.text import Truncator

    from core.events.channels import Message
    from core.events.emit import emit
    from core.events.registry import AUTOMATION_FAILED, Channel

    try:
        failure = describe()
        title = f"{failure.name} failed"
        failed_at = timezone.localtime(failure.failed_at)
        error_lines = [line.strip() for line in failure.error_lines if line.strip()]
        # Later lines are detail that must stay out of an inbox and a push tray: psycopg's
        # "DETAIL: Key (email)=(...)" carries member data, and httpx ends with a
        # "For more information check: <url>" footer.
        error = Truncator(error_lines[0]).chars(ALERT_ERROR_LIMIT) if error_lines else failure.fallback
        when = date_format(failed_at, r"l, F j \a\t g:i A")  # Saturday, October 3 at 6:15 AM
        body = "\n".join(
            [
                f"It failed on {when} Pacific time.",
                f"Error: {error}",
                "You will get at most one alert a day for this automation.",
            ]
        )
        link = f"{settings.MEMBER_BASE_URL.rstrip('/')}{failure.path}"
        email = Message(
            title=title,
            body=f"{body}\n\nSee {failure.where}: {link}",
            url=link,
            trigger_kind=AUTOMATION_FAILED,
        )
        emit(
            AUTOMATION_FAILED,
            context={},
            title=title,
            body=body,
            url=failure.path,
            period=f"{AUTOMATION_FAILED}:{failure.period_key}:{failed_at:%Y-%m-%d}",
            messages={Channel.EMAIL: email},
            suppress_email=suppress_email,
            suppress_push=suppress_push,
        )
    except Exception:
        logger.exception(
            "Could not send the Webmasters the %s alert that %s failed",
            "email" if suppress_push else "bell and push",
            subject,
        )


def alert_unrecovered_failures(keys: list[str], since: datetime, until: datetime) -> list[str]:
    """Alert the Webmasters for each job in ``keys`` whose scheduled runs failed in the window
    ``since`` to ``until`` and that has no OK run since ``since``; return the keys alerted.

    The dispatcher calls this after the DAILY/WEEKLY/MONTHLY window, on each tick of the hour after it
    (#933). A failure a later tick recovered stays silent; one that never recovered alerts with
    the window's last failed run, so the alert names the last error. The repeat ticks send
    nothing new, because :func:`alert_webmasters` lets one alert per job per Pacific day through.
    """
    from core.models import ScheduledTaskRun

    recovered = set(
        ScheduledTaskRun.objects.filter(
            task_key__in=keys, status=ScheduledTaskRun.Status.OK, started_at__gte=since
        ).values_list("task_key", flat=True)
    )
    failures = (
        ScheduledTaskRun.objects.filter(
            task_key__in=keys,
            trigger=Trigger.SCHEDULED,
            status=ScheduledTaskRun.Status.FAILED,
            started_at__gte=since,
            started_at__lt=until,
        )
        .exclude(task_key__in=recovered)
        .order_by("task_key", "-started_at")
    )
    last_failure: dict[str, ScheduledTaskRun] = {}
    for run in failures:
        last_failure.setdefault(run.task_key, run)
    for run in last_failure.values():
        alert_webmasters(run)
    return list(last_failure)


class RunLostError(Exception):
    """Recorded on a run its process never finished, so the run history and the alert can say so."""


def fail_overdue_runs(now: datetime) -> list[str]:
    """Mark every run still RUNNING past its job's ``timeout`` FAILED, alert for each job, and return the keys.

    ``record_run`` marks a run OK or FAILED as it ends, but a process killed mid run (a deploy, an out of
    memory kill) leaves its row RUNNING for ever (#1647). Each job's newest lost run speaks for it in the
    alert, whose ledger lets one through per job per Pacific day. A key the registry no longer knows gets
    :data:`DEFAULT_RUN_TIMEOUT`.
    """
    from core.models import ScheduledTaskRun

    shortest = min([DEFAULT_RUN_TIMEOUT, *(job.timeout for job in SCHEDULED_JOBS)])
    candidates = ScheduledTaskRun.objects.filter(
        status=ScheduledTaskRun.Status.RUNNING, started_at__lt=now - shortest
    ).order_by("task_key", "-started_at")
    newest: dict[str, tuple[ScheduledTaskRun, RunLostError]] = {}
    for run in candidates:
        job = JOBS_BY_KEY.get(run.task_key)  # a retired job's history outlives its registry row
        timeout = job.timeout if job is not None else DEFAULT_RUN_TIMEOUT
        if run.started_at >= now - timeout:
            continue
        error = RunLostError(
            f"The run was still marked running {timeout.total_seconds() / 60:.0f} minutes after it started; "
            "the process running it stopped (a deploy or an out of memory kill)."
        )
        run.mark_failed(error)
        newest.setdefault(run.task_key, (run, error))
    for run, error in newest.values():
        alert_webmasters(run, error)
    return list(newest)


def _prune_run_history(key: str) -> None:
    """Delete this task's run rows older than the retention window — self-pruning history.

    Keeps the append-only ``ScheduledTaskRun`` table bounded without a separate cron job or
    admin surface: every completed run trims its own key's stale rows past
    ``RUN_HISTORY_RETENTION_DAYS``.
    """
    from core.models import ScheduledTaskRun

    cutoff = timezone.now() - timedelta(days=RUN_HISTORY_RETENTION_DAYS)
    ScheduledTaskRun.objects.filter(task_key=key, started_at__lt=cutoff).delete()
