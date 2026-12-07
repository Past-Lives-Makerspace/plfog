"""Voting-cycle timing + the per-member scheduled reminder sources.

The monthly guild funding vote *closes at month end* — the instant the calendar
month rolls over (midnight on the 1st of the next month, in the project timezone).
Reminders hang off that close, fired N days before it where N is
``VotingSettings.reminder_lead_days`` (configurable, replacing the old fixed 48h):

* :data:`voting.closing_soon` — to each member who has voted, carrying their own
  recorded 1st/2nd/3rd (:func:`closing_soon_occurrences`);
* :data:`voting.vote_soon` — to each paying, signed-in member who hasn't voted yet
  (:func:`vote_soon_occurrences`);
* :data:`voting.officers_closing_soon` — a turnout heads-up to guild leadership
  (:func:`officers_closing_soon_occurrences`).

Both are *per-member* sources: the spine renders one message per ``emit`` (the
context is shared across recipients), so personalization is done by emitting once
per member — each occurrence carries that member's context and resolves via the
per-member ``registrant`` resolver. They share the same close anchor/offset, so
they all go out on the same morning run and each member's
:class:`core.models.EventDelivery` (``user:<pk>`` × ``voting:YYYY-MM``) dedupes to
once per cycle.

The :func:`previous_cycle_label` / :func:`close_period` / :func:`cycle_start` /
:func:`closed_cycle_end` helpers serve the auto-snapshot job (``take_cycle_snapshot``).
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.utils import timezone

from core.events.scheduling import local_noon

from core.events.registry import (
    VOTING_CLOSING_SOON,
    VOTING_DISCORD_REMINDER,
    VOTING_OFFICERS_CLOSING_SOON,
    VOTING_VOTE_SOON,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from core.events.scheduler import ScheduledOccurrence


def cycle_label(moment: datetime) -> str:
    """The voting cycle label for ``moment`` (e.g. ``"June 2026"``), read in local time (#1078)."""
    return timezone.localtime(moment).strftime("%B %Y")


def cycle_period(moment: datetime) -> str:
    """The dedupe period bucket for the cycle containing ``moment`` (``"voting:YYYY-MM"``), in local time."""
    return f"voting:{timezone.localtime(moment):%Y-%m}"


def month_end_close(moment: datetime) -> datetime:
    """The close instant for the voting cycle containing ``moment``.

    The cycle closes when the month rolls over: midnight on the 1st of the *next*
    month, in the active (project) timezone. Returned as an aware datetime so the
    scheduler's window math compares like-for-like with ``timezone.now()``. ``moment`` is
    read in local time (#1078), so 5 PM Pacific on the last day is not already next month.
    """
    local = timezone.localtime(moment)
    if local.month == 12:
        next_year, next_month = local.year + 1, 1
    else:
        next_year, next_month = local.year, local.month + 1
    naive_close = datetime(next_year, next_month, 1, 0, 0, 0)
    return timezone.make_aware(naive_close, timezone.get_current_timezone())


def reminder_offset(close: datetime, lead_days: int) -> timedelta:
    """How far before ``close`` the cycle's reminders are due: noon on the day ``lead_days`` before
    the cycle's last day (December 28 for a December cycle with a lead of 3), so the morning run
    that day sends them."""
    last_day = timezone.localdate(close) - timedelta(days=1)
    return local_noon(last_day - timedelta(days=lead_days)) - close


def reminder_due_by(start: datetime, end: datetime, lead_days: int) -> bool:
    """Whether the reminders of the cycle containing ``start`` are due by ``end``: from the reminder
    day's run until the close, so a run that failed on the day is made up the next morning."""
    close = month_end_close(start)
    return close + reminder_offset(close, lead_days) < end


def closes_on_display(moment: datetime) -> str:
    """A member-friendly date for when the cycle closes (e.g. ``"June 30, 2026"``).

    The close *instant* is midnight on the 1st of next month, but members think of
    voting as closing on the last day of the current month — so we display that last
    day, matching ``membership.cycle.get_cycle_context``. Read in local time (#1078).
    """
    local = timezone.localtime(moment)
    last_day = calendar.monthrange(local.year, local.month)[1]
    return local.replace(day=last_day).strftime("%B %d, %Y").replace(" 0", " ")


def cycle_start(moment: datetime) -> datetime:
    """The first instant of the month that *just closed* relative to ``moment``.

    Once the calendar has rolled into a new month, the cycle that just closed is the
    previous month — its start is midnight on the 1st of that month (an aware
    datetime). Handles the January rollover (previous month is the prior December).

    ``moment`` is read in local time (#1078): ``timezone.now()`` is UTC, which rolls the
    month over at 5 PM Pacific on the last day, seven hours before the cycle really closes.
    """
    local = timezone.localtime(moment)
    if local.month == 1:
        year, month = local.year - 1, 12
    else:
        year, month = local.year, local.month - 1
    naive_start = datetime(year, month, 1, 0, 0, 0)
    return timezone.make_aware(naive_start, timezone.get_current_timezone())


def closed_cycle_end(moment: datetime) -> datetime:
    """The instant the cycle that just closed relative to ``moment`` ended: local midnight on the 1st.

    The auto-snapshot job's duplicate guard counts only snapshots taken since then (#1078). The
    previous cycle's snapshot is taken in the first days of the month now closing, so a guard
    from the closed cycle's start always matched and the auto snapshot never ran.
    """
    local = timezone.localtime(moment)
    return timezone.make_aware(datetime(local.year, local.month, 1, 0, 0, 0), timezone.get_current_timezone())


def previous_cycle_label(moment: datetime) -> str:
    """The label of the cycle that just closed relative to ``moment`` (e.g. ``"May 2026"``)."""
    return cycle_start(moment).strftime("%B %Y")


def close_period(moment: datetime) -> str:
    """The once-per-cycle dedupe bucket for the just-closed cycle (``"voting_close:YYYY-MM"``)."""
    return f"voting_close:{cycle_start(moment):%Y-%m}"


def _format_pool(amount: Decimal) -> str:
    """Format a dollar pool for member copy: ``$1,000`` whole, ``$1,050.50`` with cents."""
    if amount == amount.to_integral_value():
        return f"${amount:,.0f}"
    return f"${amount:,.2f}"


def cycle_turnout_stats() -> dict[str, str]:
    """Live turnout + pool figures for the current cycle, as ready-to-render strings.

    Computed once per source run (not per member) so the reminder emails can carry
    "N members have voted" and the running pool without an N+1 over the audience:

    * ``turnout_count`` — active members who have cast a vote;
    * ``not_voted_count`` — paying, signed-in members with no vote yet (the audience
      the "Vote soon" nudge targets);
    * ``pool_display`` — the funding pool as it stands, ``max(paying voters × $10,
      floor)``, matching the snapshot's own formula (:func:`vote_calculator.calculate_results`).

    Turnout counts **signed-up** voters only (``user__isnull=False``), exactly as
    :meth:`FundingSnapshot.take` counts via ``VotePreference.from_signed_up_members``,
    so the "N members have voted" figure and the pool never overstate what the cycle-end
    snapshot will record (an Airtable-imported vote from a member who never signed up is
    excluded from both).
    """
    from membership.models import Member, VotingSettings
    from membership.vote_calculator import DOLLARS_PER_MEMBER

    voted = Member.objects.active().filter(vote_preference__isnull=False, user__isnull=False)
    turnout_count = voted.count()
    paying_voters = voted.paying().count()
    not_voted_count = (
        Member.objects.paying().active().filter(user__last_login__isnull=False, vote_preference__isnull=True).count()
    )
    floor = VotingSettings.load().minimum_pool_floor
    pool = max(Decimal(DOLLARS_PER_MEMBER * paying_voters), floor)
    return {
        "turnout_count": str(turnout_count),
        "not_voted_count": str(not_voted_count),
        "pool_display": _format_pool(pool),
    }


def closing_soon_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """Yield one ``voting.closing_soon`` occurrence per voted member (a scheduler source).

    Gated on ``VotingSettings.reminders_enabled``. Fires
    ``reminder_lead_days`` before the close, to every active member who has cast a
    vote, each occurrence carrying that member's own recorded 1st/2nd/3rd. The
    per-member ``registrant`` resolver finds their linked user (dropping no-account /
    no-email members and honoring email opt-outs); the ``voting:YYYY-MM`` period
    dedupes each member to once per cycle.
    """
    from membership.models import Member, VotingSettings

    settings = VotingSettings.load()
    if not settings.reminders_enabled:
        return
    now = start
    if not reminder_due_by(start, end, settings.reminder_lead_days):
        return

    from django.urls import reverse

    from core.events.scheduler import ScheduledOccurrence
    from core.models import EventDelivery
    from membership.orientations import _absolute_url

    close = month_end_close(now)
    offset = reminder_offset(close, settings.reminder_lead_days)
    label = cycle_label(now)
    closes_on = closes_on_display(now)
    period = cycle_period(now)
    voting_url = _absolute_url(reverse("hub_guild_voting"))
    stats = cycle_turnout_stats()
    # A member nudged to vote earlier the same day who has voted since already heard this cycle.
    nudged = set(
        EventDelivery.objects.filter(event_key=VOTING_VOTE_SOON, period=period).values_list("target_ref", flat=True)
    )
    voted = (
        Member.objects.active()
        .filter(vote_preference__isnull=False)
        .select_related(
            "user",
            "vote_preference__guild_1st",
            "vote_preference__guild_2nd",
            "vote_preference__guild_3rd",
        )
    )
    for member in voted:
        if f"user:{member.user_id}" in nudged:
            continue
        pref = member.vote_preference
        yield ScheduledOccurrence(
            event_key=VOTING_CLOSING_SOON,
            anchor=close,
            offset=offset,
            context={
                "member": member,
                "member_name": member.display_name,
                "cycle_label": label,
                "closes_on": closes_on,
                "vote_1st": pref.guild_1st.name,
                "vote_2nd": pref.guild_2nd.name if pref.guild_2nd else "",
                "vote_3rd": pref.guild_3rd.name if pref.guild_3rd else "",
                "turnout_count": stats["turnout_count"],
                "pool_display": stats["pool_display"],
                "voting_url": voting_url,
            },
            period=period,
            url=voting_url,
        )


def vote_soon_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """Yield one ``voting.vote_soon`` occurrence per active member with an account who hasn't voted.

    Gated on ``VotingSettings.reminders_enabled`` *and* ``send_vote_soon_enabled``.
    Same anchor/offset as :func:`closing_soon_occurrences`. Targets all active members
    with a linked user account — paying or not — who have not yet cast a vote, so every
    member who can log in and vote gets a nudge. The per-member ``registrant`` resolver
    + the ``voting:YYYY-MM`` period give the same safety + dedupe.
    """
    from membership.models import Member, VotingSettings

    settings = VotingSettings.load()
    if not (settings.reminders_enabled and settings.send_vote_soon_enabled):
        return
    now = start
    if not reminder_due_by(start, end, settings.reminder_lead_days):
        return

    from django.urls import reverse

    from core.events.scheduler import ScheduledOccurrence
    from membership.orientations import _absolute_url

    close = month_end_close(now)
    offset = reminder_offset(close, settings.reminder_lead_days)
    label = cycle_label(now)
    closes_on = closes_on_display(now)
    period = cycle_period(now)
    voting_url = _absolute_url(reverse("hub_guild_voting"))
    stats = cycle_turnout_stats()
    non_voters = Member.objects.active().filter(user__isnull=False, vote_preference__isnull=True).select_related("user")
    for member in non_voters:
        yield ScheduledOccurrence(
            event_key=VOTING_VOTE_SOON,
            anchor=close,
            offset=offset,
            context={
                "member": member,
                "member_name": member.display_name,
                "cycle_label": label,
                "closes_on": closes_on,
                "turnout_count": stats["turnout_count"],
                "pool_display": stats["pool_display"],
                "voting_url": voting_url,
            },
            period=period,
            url=voting_url,
        )


def officers_closing_soon_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """Yield the single ``voting.officers_closing_soon`` heads-up to guild leadership.

    Gated on ``VotingSettings.reminders_enabled`` *and* ``send_officer_reminder_enabled``.
    Same close anchor/offset as the member reminders, so it fires in the same tick. This
    is one shared occurrence — the ``ALL_GUILD_LEADS`` resolver expands it to every active
    guild lead and staffer, and ``emit`` fans out per recipient
    (deduped on ``user:<pk>`` × the ``voting:YYYY-MM`` period). The context carries live
    turnout so officers can see how many members still need to vote before rallying them.
    """
    from membership.models import VotingSettings

    settings = VotingSettings.load()
    if not (settings.reminders_enabled and settings.send_officer_reminder_enabled):
        return
    now = start
    if not reminder_due_by(start, end, settings.reminder_lead_days):
        return

    from django.urls import reverse

    from core.events.scheduler import ScheduledOccurrence
    from membership.orientations import _absolute_url

    voting_url = _absolute_url(reverse("hub_guild_voting"))
    stats = cycle_turnout_stats()
    yield ScheduledOccurrence(
        event_key=VOTING_OFFICERS_CLOSING_SOON,
        anchor=month_end_close(now),
        offset=reminder_offset(month_end_close(now), settings.reminder_lead_days),
        context={
            "cycle_label": cycle_label(now),
            "closes_on": closes_on_display(now),
            "turnout_count": stats["turnout_count"],
            "not_voted_count": stats["not_voted_count"],
            "pool_display": stats["pool_display"],
            "voting_url": voting_url,
        },
        period=cycle_period(now),
        url=voting_url,
    )


def voting_discord_reminder_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """Yield one ``voting.discord_reminder`` broadcast occurrence (Discord @everyone only).

    Fires in the same tick as the per-member reminders — same anchor/offset — but yields
    exactly one occurrence for the whole cycle so only a single webhook post goes to
    #general-member-chat. The period key is ``discord:voting:YYYY-MM`` (distinct from the
    per-member period) so this fires independently of whether the member reminders have
    already been deduped.

    The Discord body includes live standings built the same way as the ``/voting`` slash
    command: ranked bars for guilds with points, then zero-point guilds alphabetically.
    """
    from membership.models import VotingSettings

    settings = VotingSettings.load()
    if not settings.reminders_enabled:
        return
    now = start
    if not reminder_due_by(start, end, settings.reminder_lead_days):
        return

    from django.urls import reverse

    from core.events.scheduler import ScheduledOccurrence
    from membership.discord_commands import _BAR_WIDTH, _bar
    from membership.models import Guild
    from membership.orientations import _absolute_url
    from membership.vote_calculator import compute_live_standings

    standings = compute_live_standings()
    ranked_names = {row["guild_name"] for row in standings}
    active_names = list(Guild.objects.filter(is_active=True).order_by("name").values_list("name", flat=True))
    zero_point_names = [name for name in active_names if name not in ranked_names]

    _MEDALS = ["🥇", "🥈", "🥉"]
    lines: list[str] = []
    if not standings:
        lines.append("No votes yet this cycle — the standings are wide open. Be the first!")
    for rank, row in enumerate(standings, start=1):
        bar = f"`{_bar(row['bar_pct'])}`"
        if rank <= len(_MEDALS):
            lines.append(f"{_MEDALS[rank - 1]} {bar} **{row['guild_name']}** — {row['total_points']} pts")
        else:
            lines.append(f"`{rank}.` {bar} {row['guild_name']} — {row['total_points']} pts")
    empty_bar = "░" * _BAR_WIDTH
    lines.extend(f"`{empty_bar}` {name} — 0 pts" for name in zero_point_names)
    standings_text = "\n".join(lines)

    stats = cycle_turnout_stats()
    voting_url = _absolute_url(reverse("hub_guild_voting"))

    yield ScheduledOccurrence(
        event_key=VOTING_DISCORD_REMINDER,
        anchor=month_end_close(now),
        offset=reminder_offset(month_end_close(now), settings.reminder_lead_days),
        context={
            "cycle_label": cycle_label(now),
            "closes_on": closes_on_display(now),
            "turnout_count": stats["turnout_count"],
            "pool_display": stats["pool_display"],
            "standings_text": standings_text,
            "voting_url": voting_url,
        },
        period=f"discord:{cycle_period(now)}",
        url=voting_url,
        discord_mention="@everyone",
    )
