"""Mailchimp tags that start and stop the follow up email series (#1396).

The portal owns timing and eligibility; Mailchimp only sends. For one contact (an email
address) :class:`ContactHistory` reads what the portal knows, its confirmed class bookings,
its valid tour bookings and the status of any Member at that address, and
:meth:`ContactHistory.tag_changes` turns that into the six managed tags. :func:`sync_contact`
writes them in one call to the tags endpoint, which only ever touches a contact already in
the audience: Mailchimp answers 404 for anyone else and nothing is created or resubscribed.

A series start tag (``first-time-student``, ``start-tour-series``) goes out once per contact
ever: a ``MailchimpSeriesEntry`` row is written once Mailchimp accepts it, and a contact with
that row never gets the start tag again. Start tags are only sent the day after a class or tour
that began after its series went live (:func:`launched_at`: when :data:`LAUNCH_MIGRATION` or
:data:`TOUR_LAUNCH_MIGRATION` was applied), within :data:`CATCH_UP_DAYS`, so nothing held before
the deploy ever starts a series. A class booking counts only while both the registration is
confirmed and the class itself is not cancelled; a tour counts while booked, attended or no show.

Every change is a durable task (:func:`sync_mailchimp_tags`) enqueued on commit by the save
that changed it: ``Registration.save``, ``TourBooking.save``, ``Member.save``, a class cancel
(``ClassOffering.cancel``, for each confirmed registrant) and a successful class or tour
subscribe. The daily ``start_mailchimp_series`` job enqueues the same task for the contacts whose
class or tour was yesterday (:func:`start_due_series`). The ``backfill_mailchimp_tags`` command
writes the exclusion tags once for contacts already in the audience (:func:`exclusion_backfill`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from allauth.account.models import EmailAddress
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Min, Q, QuerySet
from django.tasks import task
from django.utils import timezone

from classes.models import ClassOffering, Registration
from core.integrations.mailchimp import MailchimpClient, TagWrite
from core.models import MailchimpSeriesEntry
from core.tasks import enqueue_at_on_commit, enqueue_on_commit
from membership.models import Member, MemberEmail
from tours.models import TourBooking

#: The migration that shipped this feature: a class that began before it was applied never starts a series.
LAUNCH_MIGRATION = ("core", "0151_mailchimp_series_entry")
#: The migration that shipped the Tour Takers series: a tour that began before it was applied never starts one.
TOUR_LAUNCH_MIGRATION = ("core", "0152_mailchimp_tour_series_launch")
#: How many days after a class date the start tag may still go out, so a missed daily run catches up.
CATCH_UP_DAYS = 3
#: How many times a failed tags write is tried before the task fails and alerts the Webmasters.
MAX_ATTEMPTS = 5
#: The wait before the first retry; each later retry waits twice as long as the one before.
RETRY_AFTER = timedelta(minutes=10)
#: A valid tour booking: booked, attended or no show (never pending or cancelled).
VALID_TOUR_STATUSES = TourBooking.COUNTS_AS_TOUR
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


#: The tags that keep a contact out of a series, written once for the existing audience by the backfill.
EXCLUSION_TAGS = (Tag.SECOND_TIME_STUDENT, Tag.HAS_BOOKED_TOUR, Tag.MEMBER, Tag.FORMER_MEMBER)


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
        class_starts: When the first session of each class booking starts (None for a class
            with no session, such as a flexible class).
        tour_starts: When each valid tour booking (booked, attended or no show) starts.
        member_statuses: ``Member.Status`` values of every Member at this address.
        entered: ``MailchimpSeriesEntry.Series`` values this address has entered.
        launched_at: When the Class Takers series went live (:func:`launched_at`); None never starts it.
        tour_launched_at: When the Tour Takers series went live; None never starts it.
    """

    email: str
    class_starts: tuple[datetime | None, ...]
    tour_starts: tuple[datetime, ...]
    member_statuses: frozenset[str]
    entered: frozenset[str]
    launched_at: datetime | None
    tour_launched_at: datetime | None

    @classmethod
    def load(cls, email: str) -> ContactHistory:
        """Read one contact's bookings, membership, series entries and the launch times (seven queries)."""
        address = email.lower()
        first_sessions = (
            class_bookings()
            .filter(email__iexact=address)
            .annotate(first_at=Min("class_offering__sessions__starts_at"))
            .values_list("first_at", flat=True)
        )
        tours = TourBooking.objects.filter(visitor_email__iexact=address, status__in=VALID_TOUR_STATUSES)
        return cls(
            email=address,
            class_starts=tuple(first_sessions),
            tour_starts=tuple(tours.values_list("starts_at", flat=True)),
            member_statuses=frozenset(_member_statuses(address)),
            entered=frozenset(MailchimpSeriesEntry.objects.entered(address)),
            launched_at=launched_at(),
            tour_launched_at=launched_at(TOUR_LAUNCH_MIGRATION),
        )

    @classmethod
    def load_all(cls) -> list[ContactHistory]:
        """Every contact the portal knows by a class booking, a valid tour or a Member, read in a fixed
        number of queries however many there are (for the backfill), sorted by address.

        A Member's addresses are its three email stores, as :func:`_member_statuses` reads them.
        """
        class_starts: defaultdict[str, list[datetime | None]] = defaultdict(list)
        rows = class_bookings().annotate(first_at=Min("class_offering__sessions__starts_at"))
        for email, first_at in rows.values_list("email", "first_at"):
            class_starts[email.lower()].append(first_at)
        tour_starts: defaultdict[str, list[datetime]] = defaultdict(list)
        tours = TourBooking.objects.filter(status__in=VALID_TOUR_STATUSES)
        for email, starts_at in tours.values_list("visitor_email", "starts_at"):
            tour_starts[email.lower()].append(starts_at)
        statuses: defaultdict[str, set[str]] = defaultdict(set)
        for email, status in _member_addresses():
            statuses[email.lower()].add(status)
        entered: defaultdict[str, set[str]] = defaultdict(set)
        for email, series in MailchimpSeriesEntry.objects.values_list("email", "series"):
            entered[email].add(series)
        launched, tour_launched = launched_at(), launched_at(TOUR_LAUNCH_MIGRATION)
        return [
            cls(
                email=email,
                class_starts=tuple(class_starts[email]),
                tour_starts=tuple(tour_starts[email]),
                member_statuses=frozenset(statuses[email]),
                entered=frozenset(entered[email]),
                launched_at=launched,
                tour_launched_at=tour_launched,
            )
            for email in sorted(class_starts.keys() | tour_starts.keys() | statuses.keys())
        ]

    @property
    def tour_count(self) -> int:
        """Valid tour bookings: booked, attended or no show."""
        return len(self.tour_starts)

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
        return len(self.class_starts) == 1 and self.tour_count == 0 and not self.has_been_member

    def class_series_due(self, today: date) -> bool:
        """The Class Takers series starts today: a first time student, the day after their class."""
        if not self.is_first_time_student or MailchimpSeriesEntry.Series.CLASS_TAKERS in self.entered:
            return False
        start = self.class_starts[0]
        return start is not None and self.launched_at is not None and is_start_day(start, today, self.launched_at)

    def tour_series_due(self, today: date) -> bool:
        """The Tour Takers series starts today: never a member, the day after their first valid tour."""
        if not self.tour_starts or self.has_been_member or MailchimpSeriesEntry.Series.TOUR_TAKERS in self.entered:
            return False
        launched = self.tour_launched_at
        return launched is not None and is_start_day(min(self.tour_starts), today, launched)

    def exclusion_tags(self) -> dict[Tag, bool]:
        """Each of :data:`EXCLUSION_TAGS` and whether this contact should carry it."""
        return {
            Tag.SECOND_TIME_STUDENT: len(self.class_starts) >= 2,
            Tag.HAS_BOOKED_TOUR: self.tour_count > 0,
            Tag.MEMBER: self.is_member,
            Tag.FORMER_MEMBER: self.is_former_member,
        }

    def tag_changes(self, today: date) -> TagChanges:
        """The six managed tags for this contact today: which go on, which come off, which series start."""
        wanted = self.exclusion_tags()
        active = [str(tag) for tag, on in wanted.items() if on]
        inactive = [str(tag) for tag, on in wanted.items() if not on]
        entering: list[str] = []
        if self.class_series_due(today):
            active.append(Tag.FIRST_TIME_STUDENT)
            entering.append(MailchimpSeriesEntry.Series.CLASS_TAKERS)
        elif len(self.class_starts) >= 2 or self.tour_count > 0 or self.has_been_member:
            inactive.append(Tag.FIRST_TIME_STUDENT)
        if self.tour_series_due(today):
            active.append(Tag.START_TOUR_SERIES)
            entering.append(MailchimpSeriesEntry.Series.TOUR_TAKERS)
        elif self.tour_count == 0 or self.has_been_member:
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


def _member_addresses() -> list[tuple[str, str]]:
    """Every (address, ``Member.Status``) pair across the three email stores, in three queries.

    The bulk form of :func:`_member_statuses`, for :meth:`ContactHistory.load_all`.
    """
    pre_signup = Member.objects.exclude(_pre_signup_email="").values_list("_pre_signup_email", "status")
    staged = MemberEmail.objects.values_list("email", "member__status")
    verified = EmailAddress.objects.filter(verified=True, user__member__isnull=False).values_list(
        "email", "user__member__status"
    )
    return [*pre_signup, *staged, *verified]


def class_bookings() -> QuerySet[Registration]:
    """Every class booking: a confirmed registration for a class that was not cancelled.

    ``ClassOffering.cancel`` leaves its registrations confirmed (free seats, Eventbrite seats and
    paid seats not yet refunded), so the class's own status decides too.
    """
    return Registration.objects.filter(status=Registration.Status.CONFIRMED).exclude(
        class_offering__status=ClassOffering.Status.CANCELLED
    )


def launched_at(migration: tuple[str, str] = LAUNCH_MIGRATION) -> datetime | None:
    """When a series went live: the moment its launch migration was applied here, or None.

    Args:
        migration: :data:`LAUNCH_MIGRATION` (Class Takers, the default) or :data:`TOUR_LAUNCH_MIGRATION`.
    """
    app, name = migration
    return MigrationRecorder.Migration.objects.filter(app=app, name=name).values_list("applied", flat=True).first()


def is_start_day(start: datetime, today: date, launched: datetime) -> bool:
    """A series may start today for something that began at ``start``: past, recent, and after launch."""
    day = timezone.localdate(start)
    return start >= launched and day < today and today - day <= timedelta(days=CATCH_UP_DAYS)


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


def _window_start(migration: tuple[str, str], today: date) -> datetime | None:
    """The start window's first moment for one series: :data:`CATCH_UP_DAYS` back, never before its launch."""
    launched = launched_at(migration)
    if launched is None:
        return None
    return max(launched, _local_midnight(today - timedelta(days=CATCH_UP_DAYS)))


def start_due_series(today: date) -> int:
    """Queue a tags sync for every contact with a class or tour in its start window (the daily job).

    Each window runs from :data:`CATCH_UP_DAYS` back to the end of yesterday, never before that
    series' launch (nothing is queued for a series without one); the sync itself decides who is a
    first time student and whose first tour this was.

    Returns:
        How many contacts were queued.
    """
    window_end = _local_midnight(today)
    emails: set[str] = set()
    class_start = _window_start(LAUNCH_MIGRATION, today)
    if class_start is not None:
        classes = (
            class_bookings()
            .annotate(first_at=Min("class_offering__sessions__starts_at"))
            .filter(first_at__gte=class_start, first_at__lt=window_end)
        )
        emails.update(email.lower() for email in classes.values_list("email", flat=True))
    tour_start = _window_start(TOUR_LAUNCH_MIGRATION, today)
    if tour_start is not None:
        tours = TourBooking.objects.filter(
            status__in=VALID_TOUR_STATUSES, starts_at__gte=tour_start, starts_at__lt=window_end
        )
        emails.update(email.lower() for email in tours.values_list("visitor_email", flat=True))
    for email in sorted(emails):
        queue_tag_sync(email)
    return len(emails)


def exclusion_backfill() -> dict[str, list[str]]:
    """The exclusion tags each known contact should carry, for the one time backfill (#1396).

    Only contacts with at least one of :data:`EXCLUSION_TAGS` on are listed, and only the tags
    that are on: the backfill adds tags and never takes one off or sends a start tag.

    Returns:
        Address to its exclusion tags, sorted by address.
    """
    backfill: dict[str, list[str]] = {}
    for history in ContactHistory.load_all():
        tags = [str(tag) for tag, on in history.exclusion_tags().items() if on]
        if tags:
            backfill[history.email] = tags
    return backfill
