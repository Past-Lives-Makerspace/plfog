"""The Email Queue tab under Manage > Site Activity (#894 part 2): what the email cron will send.

Read only. Three answers, each from the same rules the senders use, so the screen cannot
drift from what goes out:

* :meth:`DigestQueue.load` — what waits for the next 8 AM staff email, one person at a time,
  with each request's state from the event's still-open check and the newest line per link
  (:func:`core.events.channels.digest_context`'s rule).
* :func:`upcoming_timed_emails` — the timed emails in the next 24 hours: the next morning run's
  batch of reminders and the "starting now" pings, found by asking the same sources the jobs
  ask, minus what the :class:`core.models.EventDelivery` ledger already holds.
* :func:`sent_digests` — the staff emails sent in the last 7 days, with the counts each one
  recorded when it went out.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from core.events.channels import DIGEST_HOUR, DIGEST_TRIGGER_KIND, PACIFIC
from core.events.registry import Channel, get_event, registered_rows
from core.events.scheduling import DEFAULT_WINDOW
from core.models import EventDelivery

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.contrib.auth.models import User

    from core.events.scheduler import ScheduledOccurrence

#: How far ahead "Coming up" looks, and how far back "Sent" looks.
UPCOMING_HOURS = 24
SENT_DAYS = 7


def next_digest_at(now: datetime) -> datetime:
    """The next 8:00 AM Pacific at or after ``now``: when the queued lines go out."""
    local = now.astimezone(PACIFIC)
    today = local.replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
    if local <= today:
        return today
    return (local + timedelta(days=1)).replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)


def _person(user: User) -> tuple[str, str]:
    """A recipient's staff label and email, for a row on the tab."""
    member = getattr(user, "member", None)
    name = member.staff_label if member is not None else user.get_full_name() or user.email
    return name, user.email


# --- Waiting for the next digest ----------------------------------------------


@dataclass(frozen=True)
class QueuedItem:
    """One request on a person's next 8 AM email, as the send will see it."""

    label: str
    title: str
    queued_at: datetime
    url: str
    is_open: bool
    reminded_by: str
    #: Why the 8 AM send will skip a still-open line: "email off" or "no email address".
    skip_reason: str = ""

    @property
    def is_waiting(self) -> bool:
        """Whether the 8 AM email will carry this line."""
        return self.is_open and not self.skip_reason

    @property
    def pill_label(self) -> str:
        if not self.is_open:
            return "Handled, will be left out"
        if self.skip_reason:
            return f"Will be skipped: {self.skip_reason}"
        if self.reminded_by:
            return f"Reminded by {self.reminded_by}"
        return "Still waiting"

    @property
    def pill_tone(self) -> str:
        """The ``hub-pill--*`` modifier for :attr:`pill_label`."""
        if not self.is_waiting:
            return "neutral"
        return "warn" if self.reminded_by else "ok"


def _skip_reason(email_on: bool, address: str) -> str:
    """Why the 8 AM send skips a still-open line, in the send's order: the switch, then the address."""
    if not email_on:
        return "email off"
    if not address:
        return "no email address"
    return ""


@dataclass(frozen=True)
class QueuedPerson:
    """Everyone with something queued: their name, address and requests, oldest first."""

    name: str
    email: str
    items: list[QueuedItem]

    @property
    def waiting_count(self) -> int:
        return sum(1 for item in self.items if item.is_waiting)

    @property
    def handled_count(self) -> int:
        return sum(1 for item in self.items if not item.is_open)


@dataclass(frozen=True)
class DigestQueue:
    """The top card and per-person rows of "Waiting for the next digest"."""

    next_send: datetime
    people: list[QueuedPerson]

    @property
    def waiting_count(self) -> int:
        return sum(person.waiting_count for person in self.people)

    @property
    def handled_count(self) -> int:
        return sum(person.handled_count for person in self.people)

    @property
    def skipped_count(self) -> int:
        """Still-open lines the send will skip: email switched off, or no address."""
        return sum(len(person.items) - person.waiting_count - person.handled_count for person in self.people)

    @classmethod
    def load(cls, now: datetime) -> DigestQueue:
        """Read every pending digest line and judge it as the 8 AM send will.

        Three queries plus one per digest event, then the send's own per-person checks: the
        Email switch (:meth:`DigestAdapter.wanted_event_keys`, one query per person and event)
        and the address (:func:`notification_email_for`).
        """
        from django.contrib.auth.models import User

        from core.events.channels import DigestAdapter, digest_line_key, notification_email_for
        from core.events.resolvers import open_request_urls

        # A row queued for a since retired event is skipped, as the 8 AM send skips it (#1113).
        pending = registered_rows(
            EventDelivery.objects.filter(channel=Channel.DIGEST.value, status=EventDelivery.Status.PENDING).order_by(
                "created_at"
            )
        )
        rows_by_event: dict[str, list[EventDelivery]] = {}
        for row in pending:
            rows_by_event.setdefault(row.event_key, []).append(row)
        open_urls = {key: open_request_urls(key, event_rows) for key, event_rows in rows_by_event.items()}
        users = User.objects.select_related("member").in_bulk({row.recipient_user_id for row in pending})
        newest: dict[int, dict[str, EventDelivery]] = {}
        for row in pending:
            newest.setdefault(row.recipient_user_id, {})[digest_line_key(row)] = row
        people = []
        for user_pk, rows in newest.items():
            if user_pk not in users:
                continue  # the account is gone; the send drops these lines too
            user = users[user_pk]
            name, _login_email = _person(user)
            address = notification_email_for(user).strip()
            wanted = DigestAdapter.wanted_event_keys(user, {row.event_key for row in rows.values()})
            items = [
                QueuedItem(
                    label=get_event(row.event_key).label,
                    title=row.title,
                    queued_at=row.created_at,
                    url=row.url,
                    is_open=row.url in open_urls[row.event_key],
                    reminded_by=row.reminded_by,
                    skip_reason=_skip_reason(row.event_key in wanted, address),
                )
                for row in sorted(rows.values(), key=lambda row: row.created_at)
            ]
            people.append(QueuedPerson(name=name, email=address or "no email address", items=items))
        people.sort(key=lambda person: person.name.lower())
        return cls(next_send=next_digest_at(now), people=people)


# --- Sent digests, last 7 days -------------------------------------------------


@dataclass(frozen=True)
class SentDigest:
    """One staff email that went out: the Pacific date, who, and what it carried."""

    sent_on: date
    name: str
    email: str
    included: int
    left_out: int


def sent_digests(now: datetime) -> list[SentDigest]:
    """The staff emails sent in the last 7 days, newest first, in two queries.

    Only rows that recorded their counts at send (#894 part 2) are listed: a day's ledger
    row kept after two failed sends holds no counts and is not a sent email.
    """
    from django.contrib.auth.models import User

    rows = list(
        EventDelivery.objects.filter(
            event_key=DIGEST_TRIGGER_KIND,
            channel=Channel.EMAIL.value,
            created_at__gte=now - timedelta(days=SENT_DAYS),
        )
        .exclude(body="")
        .order_by("-created_at")
    )
    users = User.objects.select_related("member").in_bulk({row.recipient_user_id for row in rows})
    sent = []
    for row in rows:
        if row.recipient_user_id not in users:
            continue
        included, left_out = row.digest_counts
        name, email = _person(users[row.recipient_user_id])
        sent.append(
            SentDigest(
                sent_on=date.fromisoformat(row.period.removeprefix("digest:")),
                name=name,
                email=email,
                included=included,
                left_out=left_out,
            )
        )
    return sent


# --- Coming up in the next 24 hours --------------------------------------------


@dataclass(frozen=True)
class UpcomingEmail:
    """One timed email the cron will send: when, which, about what, to how many people."""

    send_at: datetime
    label: str
    about: str
    reach: int


def daily_email_sources() -> list[Callable[[datetime, datetime], Iterable[ScheduledOccurrence]]]:
    """The daily reminder sources that send email, as ``send_daily_reminders`` runs them.

    The Discord only voting reminder is not listed: it sends no email.
    """
    from classes.tasks import class_reminder_occurrences, class_thank_you_occurrences, minimum_warning_occurrences
    from membership.events import event_reminder_occurrences
    from membership.voting import closing_soon_occurrences, officers_closing_soon_occurrences, vote_soon_occurrences

    return [
        class_reminder_occurrences,
        minimum_warning_occurrences,
        class_thank_you_occurrences,
        event_reminder_occurrences,
        closing_soon_occurrences,
        vote_soon_occurrences,
        officers_closing_soon_occurrences,
    ]


def _sends_email(occurrence: ScheduledOccurrence) -> bool:
    """Whether ``occurrence`` sends an email: its event's email channel, or an explicit address."""
    return get_event(occurrence.event_key).has_channel(Channel.EMAIL) or bool(occurrence.email_to)


def _due_emails(now: datetime) -> list[tuple[ScheduledOccurrence, datetime]]:
    """Every email occurrence sent in ``[now, now + 24h)``, each with when it goes out.

    The next morning run's batch (:func:`core.events.scheduling.daily_batch`) goes out at that run,
    under the same rule as :func:`core.events.scheduler.run_daily`. The event "starting now" ping
    still rides the 15 minute ticks, so its source is walked tick by tick.
    """
    from core.events.scheduling import daily_batch, send_tick
    from membership.events import event_happening_now_occurrences

    end = now + timedelta(hours=UPCOMING_HOURS)
    run_at, _ = daily_batch(now)
    if run_at < now:
        run_at += timedelta(days=1)
    batch_end = run_at + timedelta(days=1)
    due = [
        (occurrence, run_at)
        for source in daily_email_sources()
        for occurrence in source(run_at, batch_end)
        if occurrence.fire_at < batch_end and occurrence.anchor > run_at and _sends_email(occurrence)
    ]
    tick = now
    while tick < end:
        for occurrence in event_happening_now_occurrences(tick):
            sent_at = send_tick(occurrence.fire_at)
            if _sends_email(occurrence) and now <= sent_at < end:
                due.append((occurrence, sent_at))
        tick += DEFAULT_WINDOW
    return due


def _target_refs(occurrence: ScheduledOccurrence) -> list[str]:
    """The ledger ``target_ref`` of everyone the occurrence's email will actually reach.

    Mirrors :func:`core.events.emit.emit`: an explicit ``email_to`` sends to each non-blank
    address with no preference check; otherwise each resolved person counts only while their
    Email switch is on (:func:`core.events.preferences.wants`, the call emit's
    ``enabled_channels`` makes per channel) and they have an address
    (:func:`core.events.channels.notification_email_for`, as the email adapter checks).
    """
    from core.events import preferences, resolvers
    from core.events.channels import notification_email_for

    if occurrence.email_to:
        addresses = [occurrence.email_to] if isinstance(occurrence.email_to, str) else occurrence.email_to
        return [f"email:{address.strip().lower()}" for address in addresses if address.strip()]
    recipients = resolvers.resolve(get_event(occurrence.event_key).recipient, occurrence.context)
    return [
        f"user:{user.pk}"
        for user, _reason in recipients
        if preferences.wants(user, occurrence.event_key, Channel.EMAIL) and notification_email_for(user).strip()
    ]


def _subject_key(occurrence: ScheduledOccurrence) -> tuple[str, Any]:
    """What an occurrence is about: its class, its event or its voting cycle.

    Fails loudly for a target no timed email source produces today.
    """
    from classes.models import Registration
    from membership.models import CommunityEvent

    target = occurrence.target
    if target is None:
        return ("cycle", occurrence.context["cycle_label"])
    if isinstance(target, Registration):
        return ("class", target.class_offering_id)
    if isinstance(target, CommunityEvent):
        return ("event", target.title)
    raise ValueError(f"No Email Queue subject for a {type(target).__name__} target")


def upcoming_timed_emails(now: datetime) -> list[UpcomingEmail]:
    """The timed emails due in the next 24 hours, grouped by event, subject and send time.

    Read only: the sources are called as the cron calls them, but nothing is emitted. An
    occurrence whose every recipient the ledger already holds is left out, and the reach
    counts only the people still owed it.
    """
    from classes.models import ClassOffering

    unique: dict[tuple[str, str, tuple[str, ...]], tuple[ScheduledOccurrence, datetime]] = {}
    for occurrence, sent_at in _due_emails(now):
        # Two ticks can see one "starting now" ping; one row per person and request.
        unique[(occurrence.event_key, occurrence.period, tuple(_target_refs(occurrence)))] = (occurrence, sent_at)
    due = [occurrence for occurrence, _sent_at in unique.values()]
    sent_at_of = {id(occurrence): sent_at for occurrence, sent_at in unique.values()}
    refs = {id(occurrence): list(key[2]) for key, (occurrence, _sent_at) in unique.items()}
    delivered = set(
        EventDelivery.objects.filter(
            channel=Channel.EMAIL.value,
            event_key__in={occurrence.event_key for occurrence in due},
            period__in={occurrence.period for occurrence in due},
        ).values_list("event_key", "target_ref", "period")
    )
    reach: Counter[tuple[str, tuple[str, Any], datetime]] = Counter()
    for occurrence in due:
        owed = [ref for ref in refs[id(occurrence)] if (occurrence.event_key, ref, occurrence.period) not in delivered]
        if owed:
            key = (occurrence.event_key, _subject_key(occurrence), sent_at_of[id(occurrence)])
            reach[key] += len(owed)
    class_titles = dict(
        ClassOffering.objects.filter(
            pk__in=[subject[1] for _key, subject, _at in reach if subject[0] == "class"]
        ).values_list("pk", "title")
    )
    upcoming = [
        UpcomingEmail(
            send_at=send_at,
            label=get_event(event_key).label,
            about=class_titles[subject[1]] if subject[0] == "class" else str(subject[1]),
            reach=count,
        )
        for (event_key, subject, send_at), count in reach.items()
    ]
    return sorted(upcoming, key=lambda email: (email.send_at, email.label))
