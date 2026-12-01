"""Mailchimp tags that start and stop the follow up email series (#1396).

The portal owns timing and eligibility; Mailchimp only sends. For one contact (an email
address) :class:`ContactHistory` reads what the portal knows, its confirmed class bookings,
its valid tour bookings and the status of any Member at that address, and
:meth:`ContactHistory.tag_changes` turns that into the six managed tags. :func:`sync_contact`
writes them in one call to the tags endpoint, which only ever touches a contact already in
the audience: Mailchimp answers 404 for anyone else and nothing is created or resubscribed.

A series start tag (``first-time-student``) goes out once per contact ever: a
``MailchimpSeriesEntry`` row is written once Mailchimp accepts it, and a contact with that row
never gets the start tag again. Start tags are only sent the day after a class date that falls
on or after :data:`SERIES_START_FROM`, within :data:`CATCH_UP_DAYS`, so history before the
feature shipped never starts a series.

Every change is a durable task (:func:`sync_mailchimp_tags`) enqueued on commit by the save
that changed it: ``Registration.save``, ``Member.save`` and a successful class subscribe. The
daily ``start_mailchimp_series`` job enqueues the same task for the contacts whose class date
was yesterday (:func:`start_due_series`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from allauth.account.models import EmailAddress
from django.db.models import Min, Q
from django.tasks import task
from django.utils import timezone

from classes.models import Registration
from core.integrations.mailchimp import MailchimpClient, TagWrite
from core.models import MailchimpSeriesEntry
from core.tasks import enqueue_at_on_commit, enqueue_on_commit
from membership.models import Member
from tours.models import TourBooking

#: Class dates before this day never start a series: start tags are for activity after launch.
SERIES_START_FROM = date(2026, 12, 2)
#: How many days after a class date the start tag may still go out, so a missed daily run catches up.
CATCH_UP_DAYS = 3
#: How many times a failed tags write is tried before the task fails and alerts the Webmasters.
MAX_ATTEMPTS = 5
#: The wait before the first retry; each later retry waits twice as long as the one before.
RETRY_AFTER = timedelta(minutes=10)
#: A valid tour booking: booked, attended or no show (never pending or cancelled).
VALID_TOUR_STATUSES = (TourBooking.Status.BOOKED, TourBooking.Status.ATTENDED, TourBooking.Status.NO_SHOW)
#: Member statuses that mean someone at the address is or was a member.
BEEN_MEMBER_STATUSES = frozenset({Member.Status.ACTIVE, Member.Status.FORMER, Member.Status.SUSPENDED})


class Tag(StrEnum):
    """The Mailchimp tags this module manages. Every other tag on a contact is left alone."""

    FIRST_TIME_STUDENT = "first-time-student"
    SECOND_TIME_STUDENT = "second-time-student"
    HAS_BOOKED_TOUR = "has-booked-tour"
    START_TOUR_SERIES = "start-tour-series"
    MEMBER = "member"
    FORMER_MEMBER = "former-member"


class MailchimpTagWriteError(Exception):
    """A contact's tags write failed on every attempt; raised so the task fails and alerts."""


@dataclass(frozen=True)
class TagChanges:
    """One tags write: the tags to add and remove, and the series this write enters."""

    active: list[str]
    inactive: list[str]
    entering: list[str]


@dataclass(frozen=True)
class ContactHistory:
    """What the portal knows about one email address, as far as the series tags care.

    Attributes:
        email: The address, lowercased.
        class_days: The Portland date of the first session of each confirmed class booking
            (None for a class with no session, such as a flexible class).
        tour_count: Valid tour bookings: booked, attended or no show.
        member_statuses: ``Member.Status`` values of every Member at this address.
        entered: ``MailchimpSeriesEntry.Series`` values this address has entered.
    """

    email: str
    class_days: tuple[date | None, ...]
    tour_count: int
    member_statuses: frozenset[str]
    entered: frozenset[str]

    @classmethod
    def load(cls, email: str) -> ContactHistory:
        """Read one contact's bookings, membership and series entries (four queries)."""
        address = email.lower()
        first_sessions = (
            Registration.objects.filter(email__iexact=address, status=Registration.Status.CONFIRMED)
            .annotate(first_at=Min("class_offering__sessions__starts_at"))
            .values_list("first_at", flat=True)
        )
        tours = TourBooking.objects.filter(visitor_email__iexact=address, status__in=VALID_TOUR_STATUSES)
        return cls(
            email=address,
            class_days=tuple(timezone.localdate(at) if at is not None else None for at in first_sessions),
            tour_count=tours.count(),
            member_statuses=frozenset(_member_statuses(address)),
            entered=frozenset(MailchimpSeriesEntry.objects.entered(address)),
        )

    @property
    def is_member(self) -> bool:
        """An Active Member is at this address."""
        return Member.Status.ACTIVE in self.member_statuses

    @property
    def is_former_member(self) -> bool:
        """A Former Member is at this address and no Active one."""
        return Member.Status.FORMER in self.member_statuses and not self.is_member

    @property
    def has_been_member(self) -> bool:
        """Someone at this address is or was a member (Active, Former or Suspended)."""
        return bool(self.member_statuses & BEEN_MEMBER_STATUSES)

    @property
    def is_first_time_student(self) -> bool:
        """Exactly one class booking, no tour booking and never a member: the Class Takers rule."""
        return len(self.class_days) == 1 and self.tour_count == 0 and not self.has_been_member

    def class_series_due(self, today: date) -> bool:
        """The Class Takers series starts today: a first time student, the day after their class."""
        if not self.is_first_time_student or MailchimpSeriesEntry.Series.CLASS_TAKERS in self.entered:
            return False
        day = self.class_days[0]
        return day is not None and is_start_day(day, today)

    def tag_changes(self, today: date) -> TagChanges:
        """The six managed tags for this contact today: which go on, which come off, which series start."""
        wanted = {
            Tag.SECOND_TIME_STUDENT: len(self.class_days) >= 2,
            Tag.HAS_BOOKED_TOUR: self.tour_count > 0,
            Tag.MEMBER: self.is_member,
            Tag.FORMER_MEMBER: self.is_former_member,
        }
        active = [str(tag) for tag, on in wanted.items() if on]
        inactive = [str(tag) for tag, on in wanted.items() if not on]
        entering: list[str] = []
        if self.class_series_due(today):
            active.append(Tag.FIRST_TIME_STUDENT)
            entering.append(MailchimpSeriesEntry.Series.CLASS_TAKERS)
        elif len(self.class_days) >= 2 or self.tour_count > 0 or self.has_been_member:
            inactive.append(Tag.FIRST_TIME_STUDENT)
        if self.tour_count == 0 or self.has_been_member:
            inactive.append(Tag.START_TOUR_SERIES)
        return TagChanges(active=active, inactive=inactive, entering=entering)


def _member_statuses(email: str) -> set[str]:
    """Statuses of every Member at this address, across the three email stores (membership/CLAUDE.md).

    The member's stored pre-signup email, any staged alias, and any verified allauth address
    of a linked member.
    """
    return set(
        Member.objects.filter(
            Q(_pre_signup_email__iexact=email)
            | Q(emails__email__iexact=email)
            | Q(user__emailaddress__email__iexact=email, user__emailaddress__verified=True)
        ).values_list("status", flat=True)
    )


def is_start_day(day: date, today: date) -> bool:
    """A series may start today for something on ``day``: it is past, recent, and after launch."""
    return SERIES_START_FROM <= day < today and today - day <= timedelta(days=CATCH_UP_DAYS)


def sync_contact(email: str) -> TagWrite:
    """Write one contact's managed tags to Mailchimp in one call, and record any series it entered.

    Returns:
        What the write did. ``DISABLED`` when Mailchimp is not set up: nothing is read or sent.
    """
    client = MailchimpClient.from_site_config()
    if not client.enabled:
        return TagWrite.DISABLED
    history = ContactHistory.load(email)
    changes = history.tag_changes(timezone.localdate())
    result = client.update_member_tags(history.email, active=changes.active, inactive=changes.inactive)
    if result is TagWrite.OK:
        for series in changes.entering:
            MailchimpSeriesEntry.objects.get_or_create(email=history.email, series=series)
    return result


@task
def sync_mailchimp_tags(email: str, attempt: int = 1) -> None:
    """Bring one contact's managed Mailchimp tags up to date (#1396). Safe to run twice.

    A failed write is retried later, waiting :data:`RETRY_AFTER` and then twice as long each
    time; after :data:`MAX_ATTEMPTS` the task fails, which alerts the Webmasters. A contact
    not in the audience is not a failure.

    Raises:
        MailchimpTagWriteError: The write failed on the last attempt.
    """
    if sync_contact(email) is not TagWrite.FAILED:
        return
    if attempt >= MAX_ATTEMPTS:
        raise MailchimpTagWriteError(f"Mailchimp tags write failed {attempt} times for one contact.")
    run_after = timezone.now() + RETRY_AFTER * 2 ** (attempt - 1)
    enqueue_at_on_commit(sync_mailchimp_tags, run_after, email, attempt + 1)


@task
def sync_member_mailchimp_tags(member_id: int) -> None:
    """Queue a tags sync for every address of a member whose status changed. Safe to run twice."""
    member = Member.objects.filter(pk=member_id).first()
    if member is None:
        return
    for email in member_emails(member):
        queue_tag_sync(email)


def member_emails(member: Member) -> set[str]:
    """Every address a member is known by, lowercased: primary, pre-signup, staged and verified."""
    emails = {member.primary_email, member._pre_signup_email}
    emails.update(member.emails.values_list("email", flat=True))
    if member.user_id is not None:
        emails.update(
            EmailAddress.objects.filter(user_id=member.user_id, verified=True).values_list("email", flat=True)
        )
    return {email.lower() for email in emails if email}


def queue_tag_sync(email: str) -> None:
    """Enqueue :func:`sync_mailchimp_tags` for this address once the current transaction commits."""
    if email:
        enqueue_on_commit(sync_mailchimp_tags, email.lower())


def _local_midnight(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min))


def start_due_series(today: date) -> int:
    """Queue a tags sync for every contact with a class date in the start window (the daily job).

    The window is yesterday back :data:`CATCH_UP_DAYS` days, never before
    :data:`SERIES_START_FROM`; the sync itself decides who is a first time student.

    Returns:
        How many contacts were queued.
    """
    first_day = max(SERIES_START_FROM, today - timedelta(days=CATCH_UP_DAYS))
    emails = {
        email.lower()
        for email in Registration.objects.filter(status=Registration.Status.CONFIRMED)
        .annotate(first_at=Min("class_offering__sessions__starts_at"))
        .filter(first_at__gte=_local_midnight(first_day), first_at__lt=_local_midnight(today))
        .values_list("email", flat=True)
    }
    for email in sorted(emails):
        queue_tag_sync(email)
    return len(emails)
