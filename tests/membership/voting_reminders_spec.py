"""BDD specs for the per-member voting reminder sources (closing_soon + vote_soon).

Timing tests freeze ``now`` so the month-end close + configurable lead window are
deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals

from decimal import Decimal

from core.events.scheduler import run_daily
from core.events.scheduling import daily_batch
from core.models import EventDelivery, Notification
from membership.models import Member, VotingSettings
from membership.voting import (
    close_period,
    closed_cycle_end,
    closes_on_display,
    closing_soon_occurrences,
    cycle_label,
    cycle_period,
    cycle_start,
    cycle_turnout_stats,
    month_end_close,
    officers_closing_soon_occurrences,
    previous_cycle_label,
    reminder_due_by,
    reminder_offset,
    vote_soon_occurrences,
    voting_discord_reminder_occurrences,
)
from tests.membership.factories import GuildFactory, MemberFactory, VotePreferenceFactory

pytestmark = pytest.mark.django_db


def _linked(member, email, *, last_login):
    with mute_signals(post_save):
        user = User.objects.create_user(username=f"u{member.pk}", email=email)
    if last_login is not None:
        user.last_login = last_login
        user.save(update_fields=["last_login"])
    member.user = user
    member.save(update_fields=["user"])
    return user


def _voted(email, *, picks=None):
    member = MemberFactory()  # ACTIVE + STANDARD (paying)
    _linked(member, email, last_login=timezone.now())
    g1, g2, g3 = picks or (GuildFactory(), GuildFactory(), GuildFactory())
    VotePreferenceFactory(member=member, guild_1st=g1, guild_2nd=g2, guild_3rd=g3, signed_up=False)
    return member


def _logged_in_no_vote(email, *, member_type=Member.MemberType.STANDARD):
    member = MemberFactory(member_type=member_type)
    _linked(member, email, last_login=timezone.now())
    return member


def _aware(y, m, d, h=0):
    return timezone.make_aware(datetime(y, m, d, h, 0))


def _morning(y, m, d):
    """The morning run on that local day (6 AM Pacific)."""
    return _aware(y, m, d, 6)


def _batch(y, m, d):
    """The batch the morning run on that local day sends."""
    return daily_batch(_morning(y, m, d))


# June 30 is the cycle's last day; the default 3 day lead puts the reminders on June 27.
REMINDER_DAY = (2026, 6, 27)


def describe_cycle_timing_helpers():
    def it_closes_a_mid_year_cycle_on_the_first_of_next_month():
        assert month_end_close(_aware(2026, 6, 15)) == _aware(2026, 7, 1)

    def it_rolls_a_december_cycle_into_next_january():
        assert month_end_close(_aware(2026, 12, 15)) == _aware(2027, 1, 1)

    def it_derives_the_just_closed_cycle_for_a_mid_year_tick():
        assert cycle_start(_aware(2026, 7, 5)) == _aware(2026, 6, 1)
        assert previous_cycle_label(_aware(2026, 7, 5)) == "June 2026"
        assert close_period(_aware(2026, 7, 5)) == "voting_close:2026-06"

    def it_handles_the_january_rollover_for_the_just_closed_cycle():
        assert cycle_start(_aware(2027, 1, 3)) == _aware(2026, 12, 1)
        assert previous_cycle_label(_aware(2027, 1, 3)) == "December 2026"
        assert close_period(_aware(2027, 1, 3)) == "voting_close:2026-12"

    def it_keeps_the_month_open_until_local_midnight_when_now_is_utc():
        """5:01 PM Pacific on Oct 31 is already November in UTC; the cycle has not closed (#1078)."""
        five_pm = _aware(2026, 10, 31, 17).astimezone(UTC) + timedelta(minutes=1)
        assert five_pm.month == 11  # what the old code read
        assert previous_cycle_label(five_pm) == "September 2026"
        assert close_period(five_pm) == "voting_close:2026-09"
        assert closed_cycle_end(five_pm) == _aware(2026, 10, 1)

    def it_reads_the_open_cycle_in_local_time_on_the_last_evening_of_the_month():
        """5:30 PM Pacific on Oct 31 is November in UTC; the open cycle is still October (#1078)."""
        evening = _aware(2026, 10, 31, 17).astimezone(UTC) + timedelta(minutes=30)
        assert evening.month == 11  # what the old code read
        assert month_end_close(evening) == _aware(2026, 11, 1)
        assert cycle_period(evening) == "voting:2026-10"
        assert cycle_label(evening) == "October 2026"
        assert closes_on_display(evening) == "October 31, 2026"

    def it_closes_the_month_at_local_midnight_on_the_first():
        just_after = _aware(2026, 11, 1).astimezone(UTC) + timedelta(minutes=1)
        assert cycle_start(just_after) == _aware(2026, 10, 1)
        assert previous_cycle_label(just_after) == "October 2026"
        assert close_period(just_after) == "voting_close:2026-10"
        assert closed_cycle_end(just_after) == _aware(2026, 11, 1)

    def it_rolls_over_into_january_in_local_time():
        """New Year's Eve evening is January in UTC; December closes only at local midnight."""
        new_years_eve = _aware(2026, 12, 31, 17).astimezone(UTC) + timedelta(minutes=30)
        assert new_years_eve.year == 2027
        assert previous_cycle_label(new_years_eve) == "November 2026"
        assert closed_cycle_end(new_years_eve) == _aware(2026, 12, 1)

        new_year = _aware(2027, 1, 1).astimezone(UTC) + timedelta(minutes=1)
        assert cycle_start(new_year) == _aware(2026, 12, 1)
        assert previous_cycle_label(new_year) == "December 2026"
        assert close_period(new_year) == "voting_close:2026-12"
        assert closed_cycle_end(new_year) == _aware(2027, 1, 1)


def describe_closing_soon_occurrences():
    def it_yields_one_per_voted_member_with_their_vote_context():
        now = _morning(*REMINDER_DAY)
        picks = (GuildFactory(name="Metal"), GuildFactory(name="Fiber"), GuildFactory(name="Wood"))
        member = _voted("v@x.com", picks=picks)

        occ = list(closing_soon_occurrences(*daily_batch(now)))

        assert len(occ) == 1
        o = occ[0]
        assert o.event_key == "voting.closing_soon"
        assert o.context["member"].pk == member.pk
        assert o.context["vote_1st"] == "Metal"
        assert o.context["cycle_label"] == "June 2026"
        assert o.anchor == month_end_close(now)
        assert o.fire_at == _aware(2026, 6, 27, 12)  # noon, 3 days before the last day

    def it_fires_lead_days_before_close_and_dedupes_per_cycle():
        _voted("v@x.com")
        fire = _morning(*REMINDER_DAY)

        first = run_daily([closing_soon_occurrences], now=fire)
        second = run_daily([closing_soon_occurrences], now=fire)

        assert first == 1
        assert second == 0  # EventDelivery period voting:2026-06 dedupes
        assert EventDelivery.objects.filter(event_key="voting.closing_soon", period="voting:2026-06").exists()

    def it_honors_a_changed_lead_time():
        settings = VotingSettings.load()
        settings.reminder_lead_days = 5
        settings.save()
        _voted("v@x.com")

        # With a 5 day lead the morning before sends nothing...
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 6, 24)) == 0
        # ...but the morning 5 days before the last day does.
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 6, 25)) == 1

    def it_yields_nothing_when_reminders_are_disabled():
        settings = VotingSettings.load()
        settings.reminders_enabled = False
        settings.save()
        _voted("v@x.com")

        assert list(closing_soon_occurrences(*_batch(*REMINDER_DAY))) == []


def describe_vote_soon_occurrences():
    def it_targets_all_active_members_with_accounts_who_havent_voted():
        paying = _logged_in_no_vote("p@x.com")
        nonpaying = _logged_in_no_vote("np@x.com", member_type=Member.MemberType.WORK_TRADE)
        # member with account but never logged in — still included (has a user)
        never_logged_in = MemberFactory()
        _linked(never_logged_in, "never@x.com", last_login=None)
        voted = _voted("voted@x.com")
        unlinked = MemberFactory()  # no user at all — excluded

        members = {o.context["member"].pk for o in vote_soon_occurrences(*_batch(*REMINDER_DAY))}

        assert paying.pk in members
        assert nonpaying.pk in members  # non-paying now included
        assert never_logged_in.pk in members  # linked user, no login → included
        assert voted.pk not in members  # already voted
        assert unlinked.pk not in members  # no user account

    def it_emits_the_vote_soon_event_key():
        _logged_in_no_vote("p@x.com")
        occ = list(vote_soon_occurrences(*_batch(*REMINDER_DAY)))
        assert occ and all(o.event_key == "voting.vote_soon" for o in occ)

    def it_yields_nothing_when_vote_soon_is_disabled():
        settings = VotingSettings.load()
        settings.send_vote_soon_enabled = False
        settings.save()
        _logged_in_no_vote("p@x.com")

        assert list(vote_soon_occurrences(*_batch(*REMINDER_DAY))) == []

    def it_yields_nothing_when_the_reminders_master_switch_is_off():
        settings = VotingSettings.load()
        settings.reminders_enabled = False  # send_vote_soon_enabled still True
        settings.save()
        _logged_in_no_vote("p@x.com")

        assert list(vote_soon_occurrences(*_batch(*REMINDER_DAY))) == []


def _lead(email):
    """An active guild lead with a linked, signed-in user — an ALL_GUILD_LEADS recipient."""
    member = MemberFactory()
    _linked(member, email, last_login=timezone.now())
    GuildFactory(name=f"Guild for {email}", guild_lead=member)
    return member


def describe_cycle_turnout_stats():
    def it_counts_voters_nonvoters_and_applies_the_pool_floor():
        _voted("v@x.com")  # one paying voter → $10 contributed
        _logged_in_no_vote("nv@x.com")  # one eligible non-voter

        stats = cycle_turnout_stats()

        assert stats["turnout_count"] == "1"
        assert stats["not_voted_count"] == "1"
        # $10 contributed is below the default $1,000 floor, so the floor wins.
        assert stats["pool_display"] == "$1,000"

    def it_uses_the_contributed_pool_when_it_exceeds_the_floor():
        settings = VotingSettings.load()
        settings.minimum_pool_floor = Decimal("5.00")
        settings.save()
        _voted("a@x.com")
        _voted("b@x.com")  # two paying voters → $20 contributed, above the $5 floor

        assert cycle_turnout_stats()["pool_display"] == "$20"

    def it_formats_a_fractional_pool_with_cents():
        settings = VotingSettings.load()
        settings.minimum_pool_floor = Decimal("1000.50")
        settings.save()
        _voted("v@x.com")

        assert cycle_turnout_stats()["pool_display"] == "$1,000.50"

    def it_counts_a_nonpaying_voter_in_turnout_but_not_the_pool():
        # Separates turnout from the paying pool: a mutant dropping ``.paying()`` from the
        # pool count would compute $20 here instead of $10 and be caught.
        settings = VotingSettings.load()
        settings.minimum_pool_floor = Decimal("5.00")  # let the contributed pool win
        settings.save()
        _voted("pay@x.com")  # paying voter → contributes $10
        nonpaying = MemberFactory(member_type=Member.MemberType.WORK_TRADE)
        _linked(nonpaying, "np@x.com", last_login=timezone.now())
        VotePreferenceFactory(
            member=nonpaying,
            guild_1st=GuildFactory(),
            guild_2nd=GuildFactory(),
            guild_3rd=GuildFactory(),
            signed_up=False,
        )

        stats = cycle_turnout_stats()

        assert stats["turnout_count"] == "2"  # both voters counted
        assert stats["pool_display"] == "$10"  # only the one paying voter contributes

    def it_excludes_a_voter_with_no_linked_account():
        # Matches FundingSnapshot.take (signed-up voters only): an Airtable-imported vote
        # from a member who never signed up must not inflate turnout or the pool.
        _voted("linked@x.com")
        unlinked = MemberFactory()  # no user
        VotePreferenceFactory(
            member=unlinked,
            guild_1st=GuildFactory(),
            guild_2nd=GuildFactory(),
            guild_3rd=GuildFactory(),
            signed_up=False,
        )

        assert cycle_turnout_stats()["turnout_count"] == "1"


def describe_officers_closing_soon_occurrences():
    def it_yields_a_single_heads_up_carrying_turnout_context():
        now = _morning(*REMINDER_DAY)
        _voted("v@x.com")
        _logged_in_no_vote("nv@x.com")

        occ = list(officers_closing_soon_occurrences(*daily_batch(now)))

        assert len(occ) == 1
        o = occ[0]
        assert o.event_key == "voting.officers_closing_soon"
        assert "member" not in o.context  # broadcast-style: one shared occurrence
        assert o.context["cycle_label"] == "June 2026"
        assert o.context["turnout_count"] == "1"
        assert o.context["not_voted_count"] == "1"
        assert o.anchor == month_end_close(now)
        assert o.fire_at == _aware(2026, 6, 27, 12)

    def it_fires_to_guild_leadership_and_dedupes_per_cycle():
        lead = _lead("lead@x.com")
        fire = _morning(*REMINDER_DAY)

        first = run_daily([officers_closing_soon_occurrences], now=fire)
        second = run_daily([officers_closing_soon_occurrences], now=fire)

        assert first == 1
        assert second == 0  # EventDelivery period voting:2026-06 dedupes per officer
        assert Notification.objects.filter(trigger="voting.officers_closing_soon", user=lead.user).exists()
        assert EventDelivery.objects.filter(event_key="voting.officers_closing_soon", period="voting:2026-06").exists()

    def it_yields_nothing_when_the_officer_switch_is_off():
        settings = VotingSettings.load()
        settings.send_officer_reminder_enabled = False
        settings.save()

        assert list(officers_closing_soon_occurrences(*_batch(*REMINDER_DAY))) == []

    def it_yields_nothing_when_the_reminders_master_switch_is_off():
        settings = VotingSettings.load()
        settings.reminders_enabled = False  # send_officer_reminder_enabled still True
        settings.save()

        assert list(officers_closing_soon_occurrences(*_batch(*REMINDER_DAY))) == []


def describe_both_sources_together():
    def it_reminds_a_voter_closing_soon_and_non_voters_via_vote_soon():
        voted = _voted("voted@x.com")
        nonvoter = _logged_in_no_vote("nv@x.com")
        # never_logged_in still gets vote_soon — they have an account but haven't voted
        never_logged_in = MemberFactory()
        never_user = _linked(never_logged_in, "never@x.com", last_login=None)
        unlinked = MemberFactory()  # no user at all — excluded from both
        fire = _morning(*REMINDER_DAY)

        run_daily([closing_soon_occurrences, vote_soon_occurrences], now=fire)

        assert Notification.objects.filter(trigger="voting.closing_soon", user=voted.user).exists()
        assert Notification.objects.filter(trigger="voting.vote_soon", user=nonvoter.user).exists()
        assert Notification.objects.filter(trigger="voting.vote_soon", user=never_user).exists()
        assert not Notification.objects.filter(user__isnull=True).exists()
        # unlinked member has no user, so no notification for them

        assert not Notification.objects.filter(user__member=unlinked).exists()

    def it_does_not_tell_a_member_nudged_this_morning_again_after_they_vote():
        member = _logged_in_no_vote("nv@x.com")
        fire = _morning(*REMINDER_DAY)
        run_daily([closing_soon_occurrences, vote_soon_occurrences], now=fire)
        VotePreferenceFactory(member=member, signed_up=False)

        run_daily([closing_soon_occurrences, vote_soon_occurrences], now=fire + timedelta(hours=6))

        assert not Notification.objects.filter(trigger="voting.closing_soon", user=member.user).exists()


def describe_the_reminder_day():
    def it_sends_on_the_morning_three_days_before_the_last_day_and_not_before():
        _voted("v@x.com")
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 6, 26)) == 0
        assert run_daily([closing_soon_occurrences], now=_morning(*REMINDER_DAY)) == 1
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 6, 28)) == 0

    def it_makes_up_a_failed_reminder_day_the_next_morning():
        _voted("v@x.com")
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 6, 28)) == 1

    def it_sends_nothing_once_the_month_has_closed():
        _voted("v@x.com")
        assert run_daily([closing_soon_occurrences], now=_morning(2026, 7, 1)) == 0

    def it_falls_on_december_28():
        assert not reminder_due_by(*_batch(2026, 12, 27), 3)
        assert reminder_due_by(*_batch(2026, 12, 28), 3)

    def it_falls_three_days_before_the_last_day_of_february():
        assert reminder_due_by(*_batch(2027, 2, 25), 3)

    def it_puts_the_reminder_at_local_noon_of_its_day():
        close = month_end_close(_aware(2026, 12, 15))
        assert close + reminder_offset(close, 3) == _aware(2026, 12, 28, 12)


def describe_voting_email_rendering():
    """Render each reminder's EMAIL against its LIVE source context (not the sample data),
    so a future rename of a context key in voting.py that no longer matches the copy's
    placeholders surfaces as a failing test rather than a live ``[missing: x]`` marker."""

    def _assert_no_missing(event_key, context):
        from core.events.registry import Channel
        from core.events.templates import rendered_message

        message = rendered_message(event_key, Channel.EMAIL, context)
        for part in (message.title, message.body, message.html_body or ""):
            assert "[missing:" not in part, f"{event_key} email rendered a missing-placeholder marker"

    def it_renders_closing_soon_with_every_placeholder_supplied():
        _voted("v@x.com")
        occ = next(iter(closing_soon_occurrences(*_batch(*REMINDER_DAY))))
        _assert_no_missing("voting.closing_soon", occ.context)

    def it_renders_vote_soon_with_every_placeholder_supplied():
        _logged_in_no_vote("nv@x.com")
        occ = next(iter(vote_soon_occurrences(*_batch(*REMINDER_DAY))))
        _assert_no_missing("voting.vote_soon", occ.context)

    def it_renders_the_officer_email_with_every_placeholder_supplied():
        occ = next(iter(officers_closing_soon_occurrences(*_batch(*REMINDER_DAY))))
        _assert_no_missing("voting.officers_closing_soon", occ.context)


def describe_voting_discord_reminder_occurrences():
    def it_yields_one_broadcast_occurrence_with_standings_and_everyone_mention():
        now = _morning(*REMINDER_DAY)
        _voted("v@x.com")

        occ = list(voting_discord_reminder_occurrences(*daily_batch(now)))

        assert len(occ) == 1
        o = occ[0]
        assert o.event_key == "voting.discord_reminder"
        assert o.discord_mention == "@everyone"
        assert "member" not in o.context
        assert o.context["cycle_label"] == "June 2026"
        assert "standings_text" in o.context
        assert o.anchor == month_end_close(now)
        assert o.fire_at == _aware(2026, 6, 27, 12)

    def it_uses_a_distinct_period_from_the_per_member_reminders():
        occ = list(voting_discord_reminder_occurrences(*_batch(*REMINDER_DAY)))
        assert len(occ) == 1
        assert occ[0].period == "discord:voting:2026-06"

    def it_fires_once_per_cycle_and_dedupes():
        _voted("v@x.com")
        fire = _morning(*REMINDER_DAY)

        first = run_daily([voting_discord_reminder_occurrences], now=fire)
        second = run_daily([voting_discord_reminder_occurrences], now=fire)

        assert first == 1
        assert second == 0
        assert EventDelivery.objects.filter(
            event_key="voting.discord_reminder",
            target_ref="broadcast",
            period="discord:voting:2026-06",
        ).exists()

    def it_yields_nothing_when_reminders_are_disabled():
        settings = VotingSettings.load()
        settings.reminders_enabled = False
        settings.save()

        assert list(voting_discord_reminder_occurrences(*_batch(*REMINDER_DAY))) == []

    def it_includes_a_no_votes_placeholder_when_nobody_has_voted():
        occ = list(voting_discord_reminder_occurrences(*_batch(*REMINDER_DAY)))
        assert len(occ) == 1
        assert "No votes yet" in occ[0].context["standings_text"]

    def it_renders_the_discord_copy_with_every_placeholder_supplied():
        _voted("v@x.com")
        from core.events.registry import Channel
        from core.events.templates import rendered_message

        occ = next(iter(voting_discord_reminder_occurrences(*_batch(*REMINDER_DAY))))
        message = rendered_message("voting.discord_reminder", Channel.DISCORD, occ.context)
        for part in (message.title, message.body, message.html_body or ""):
            assert "[missing:" not in part, "voting.discord_reminder Discord copy has a missing placeholder"
