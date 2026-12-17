"""Council Meeting reminders (#1737): what each reminder says and the quarter hour send.

The schedule is :class:`membership.models.CouncilReminder` rows, kept on the Council Reminders page by the Council
Secretary and admins. The ``send_council_reminders`` job calls :func:`send_due` on every quarter hour tick: it reads
every Council Meeting a reminder could fall due for from ``hub.officer_home.council_meetings_on`` (published Guild
Lead Meetings and General Calendar entries naming the Council), and sends each reminder
:meth:`~membership.models.CouncilReminder.is_due` for a meeting's day, once: the reminder is claimed in
:class:`~membership.models.CouncilReminderSend` first and the claim dropped when the send fails or an email reached
nobody, so the next tick tries again. With no council meeting on the calendar nothing sends.

- **Discord** posts as the bot in #leadership-general and mentions @Leadership (:data:`LEADERSHIP_GENERAL_CHANNEL_ID`,
  :data:`LEADERSHIP_ROLE_ID`); nobody opts out. The post carries a nonce from the ledger key (:func:`discord_nonce`),
  so the one immediate retry after a timeout never posts twice.
- **Email** is the ``council.meeting_reminder`` notification to every active guild lead and staffer who has signed in
  (``Recipients.ALL_GUILD_LEADS``), each of whom can turn it off; its period is the reminder and the meeting date, so
  a retry after an outage never reaches anyone twice. One that reached anyone counts as sent: a single address that
  fails is left to the Email Log ``emit`` already writes, never retried, so it cannot fail the job every tick.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils import timezone

from membership.models import CouncilReminder, CouncilReminderSend

if TYPE_CHECKING:
    from datetime import date, datetime

    from hub.officer_home import NextCouncilMeeting

logger = logging.getLogger(__name__)

#: #leadership-general on the Past Lives server, where the Discord reminders post.
LEADERSHIP_GENERAL_CHANNEL_ID = "1024430487722270770"
#: The @Leadership role every Discord reminder mentions.
LEADERSHIP_ROLE_ID = "1534289988139880519"
#: The hour from which a meeting that day is "tonight" rather than "today".
_EVENING_HOUR = 17


def _day_label(day: date) -> str:
    return f"{day:%A, %B} {day.day}"


def _local_day(meeting: NextCouncilMeeting) -> date:
    """The day the calendar draws the meeting on: an all day entry stored at UTC midnight keeps the date it names."""
    return meeting.day if meeting.day is not None else timezone.localdate(meeting.start)


def _today_word(meeting: NextCouncilMeeting) -> str:
    """ "tonight" for a meeting that starts in the evening, else "today"; an all day entry is "today"."""
    if meeting.end is None:
        return "today"
    return "tonight" if timezone.localtime(meeting.start).hour >= _EVENING_HOUR else "today"


def _time_range(meeting: NextCouncilMeeting) -> str:
    """ "6:30 to 8:00 pm", or blank for an all day entry."""
    from hub.officer_home import clock_range

    if meeting.end is None:
        return ""
    return clock_range(timezone.localtime(meeting.start).time(), timezone.localtime(meeting.end).time())


def _lead_in(days_before: int) -> str:
    """The word before the meeting's date: "tomorrow, ", "this " within the week, "on " further out."""
    if days_before == 1:
        return "tomorrow, "
    if days_before < 7:
        return "this "
    return "on "


def _where(meeting: NextCouncilMeeting) -> str:
    """ " in the Common Area", or blank when the calendar names no place."""
    place = meeting.location.strip()
    if not place:
        return ""
    if place.lower().startswith("the "):
        place = place[4:]
    return f" in the {place}"


def _absolute(path: str) -> str:
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{path}"


def discord_text(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> str:
    """The Discord post: the role mention, the meeting's title, when and where, and on days before, the calendar link."""
    mention = f"<@&{LEADERSHIP_ROLE_ID}>"
    if reminder.days_before == 0:
        times = _time_range(meeting)
        when = f"{_today_word(meeting)}, {times}" if times else _today_word(meeting)
        return f"{mention} The **{meeting.title}** is **{when}**{_where(meeting)}. See you there."
    return (
        f"{mention} Reminder: the **{meeting.title}** is {_lead_in(reminder.days_before)}**{meeting.when}**"
        f"{_where(meeting)}.\nAdd it to your calendar: {_absolute(meeting.ics_url)}"
    )


def email_subject(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> str:
    """ "Council Meeting this Thursday, January 21", "Council Meeting tomorrow, ...", "Council Meeting tonight"."""
    if reminder.days_before == 0:
        return f"Council Meeting {_today_word(meeting)}"
    return f"Council Meeting {_lead_in(reminder.days_before)}{_day_label(_local_day(meeting))}"


def email_context(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> dict[str, Any]:
    """What ``membership/emails/council_meeting_reminder.{txt,html}`` reads."""
    day = _local_day(meeting)
    days = reminder.days_before
    if days == 0:
        headline = f"Council Meeting {_today_word(meeting)}"
        meets = _today_word(meeting)
    elif days == 1:
        headline, meets = "Council Meeting tomorrow", "tomorrow"
    elif days < 7:
        headline, meets = f"Council Meeting this {day:%A}", "this week"
    else:
        meets = f"on {_day_label(day)}"
        headline = f"Council Meeting {meets}"
    return {
        "headline": headline,
        "meets": meets,
        "when": meeting.when,
        "where": meeting.location.strip(),
        "calendar_url": _absolute(meeting.ics_url),
    }


def discord_nonce(reminder: CouncilReminder, meeting_day: date) -> str:
    """The post's nonce, the ledger's key in 25 characters or fewer: "cr42-20270121"."""
    return f"cr{reminder.pk}-{meeting_day:%Y%m%d}"


def _post_discord(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> None:
    """Post in #leadership-general; a timeout is tried once more at once with the same nonce.

    Discord may have stored the post when the answer timed out. The second try, within the few minutes Discord
    remembers a nonce for, then gets the stored message back instead of a second post. A refusal (a status code) is
    not retried here; it raises and the next tick tries again.
    """
    from core.integrations import discord_channel

    def post() -> None:
        discord_channel.post_channel_message(
            LEADERSHIP_GENERAL_CHANNEL_ID,
            [],
            content=discord_text(reminder, meeting),
            allowed_mentions={"parse": [], "roles": [LEADERSHIP_ROLE_ID]},
            timeout=discord_channel.SCHEDULED_READ_TIMEOUT_SECONDS,
            nonce=discord_nonce(reminder, _local_day(meeting)),
        )

    try:
        post()
    except discord_channel.DiscordChannelError as error:
        if error.status_code is not None:
            raise
        post()


def _send_email(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> bool:
    """Email every guild lead and staffer; False only when it reached nobody it tried (a provider outage).

    A recipient whose send failed is in the Email Log and keeps no delivery slot; with anyone else reached the
    reminder still counts as sent.
    """
    from core.events.registry import COUNCIL_MEETING_REMINDER
    from core.events.senders import emit_with_email_shell

    result = emit_with_email_shell(
        COUNCIL_MEETING_REMINDER,
        target=reminder,
        context={},
        subject=email_subject(reminder, meeting),
        text_template="membership/emails/council_meeting_reminder.txt",
        html_template="membership/emails/council_meeting_reminder.html",
        template_context=email_context(reminder, meeting),
        period=f"council_reminder:{reminder.pk}:{_local_day(meeting).isoformat()}",
        log_activity=False,
    )
    return bool(result.delivered) or not result.released


class CouncilReminderNotDeliveredError(Exception):
    """An email reminder reached none of the guild officers it tried; the next tick tries again."""


def send(reminder: CouncilReminder, meeting: NextCouncilMeeting) -> None:
    """Send one reminder for one meeting by its channel.

    Raises when Discord refuses the post, and :class:`CouncilReminderNotDeliveredError` when an email reached
    nobody.
    """
    if reminder.channel == CouncilReminder.Channel.DISCORD:
        _post_discord(reminder, meeting)
    elif not _send_email(reminder, meeting):
        raise CouncilReminderNotDeliveredError(f"Council reminder {reminder.pk} reached nobody.")


def send_due(now: datetime) -> int:
    """Send every reminder due at ``now`` for every Council Meeting it is due for, each once; return how many went out.

    The meetings are every one whose day a reminder could fall due for now: from the start of the late window
    (:attr:`CouncilReminder.CATCH_UP`) to :attr:`CouncilReminder.MAX_DAYS_BEFORE` days past this tick, ended or not
    (``hub.officer_home.council_meetings_on``). A send that fails, or an email that reached nobody, gives back its
    claim, so the next tick retries it while it is still in its late window. An email that reached anyone is sent;
    the addresses that failed are in the Email Log and are not retried. The others still send, and the first error is
    raised after them so the job's run records the failure.
    """
    from core.events.scheduling import DEFAULT_WINDOW
    from hub.officer_home import council_meetings_on

    frm = timezone.localdate(now - CouncilReminder.CATCH_UP)
    to = timezone.localdate(now + DEFAULT_WINDOW) + timedelta(days=CouncilReminder.MAX_DAYS_BEFORE)
    reminders = list(CouncilReminder.objects.all())
    sent = 0
    errors: list[Exception] = []
    for meeting in council_meetings_on(frm, to):
        day = _local_day(meeting)
        for reminder in reminders:
            if not reminder.is_due(day, now):
                continue
            claim = reminder.claim(day)
            if claim is None:
                continue
            try:
                send(reminder, meeting)
            except Exception as error:
                claim.delete()
                logger.exception("Council reminder %s failed for the %s meeting", reminder.pk, day)
                errors.append(error)
                continue
            sent += 1
    if errors:
        raise errors[0]
    return sent


@dataclass(frozen=True)
class ReminderRow:
    """One row of the Council Reminders table: the reminder and when it next goes out, in words."""

    reminder: CouncilReminder
    next_send: str


def _next_send(reminder: CouncilReminder, meeting: NextCouncilMeeting | None, sent: set[int], now: datetime) -> str:
    """ "Mon, Jan 18 · 10:00 am", or why there is none: sent already, its time passed, or no meeting."""
    from hub.officer_home import clock_range

    if meeting is None:
        return "No meeting on the calendar"
    if reminder.pk in sent:
        return "Sent"
    fire = reminder.fire_at(_local_day(meeting))
    if fire < now:
        return "Passed for this meeting"
    local = timezone.localtime(fire)
    return f"{local:%a, %b} {local.day} · {clock_range(local.time(), None)}"


def schedule_rows(meeting: NextCouncilMeeting | None, now: datetime) -> list[ReminderRow]:
    """Every reminder with its next send for ``meeting``, in two queries."""
    reminders = list(CouncilReminder.objects.all())
    sent: set[int] = set()
    if meeting is not None:
        sent = set(
            CouncilReminderSend.objects.filter(meeting_date=_local_day(meeting)).values_list("reminder_id", flat=True)
        )
    return [ReminderRow(reminder, _next_send(reminder, meeting, sent, now)) for reminder in reminders]
