"""Tour and referral credits (#1311): $50 to a new member's tour guide, and $50 to whoever referred them.

Someone joins (their row's first time Active, ``Member._stamp_became_member``) and ``Member.save`` queues
:func:`record_tour_credits`. It finds their newest attended tour, by email or account, else by full name or
phone, and credits the tour's guide; the tour's "Referred by" answer credits the one active member it names.
A row that was ever a member, or whose email is on a Former row, earns nobody anything. ``backfill_tour_credits``
runs the same steps over everyone who joined since tours began. An admin names a joiner no tour matched with
:func:`credit_tour_by_admin` (#1711), from the Past tab or ``/api/v1/tour-credits/``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.tasks import task
from django.utils import timezone

from billing.models import TourCredit
from billing.notifications import send_tour_credit_earned
from core.mailchimp_tags import member_emails
from membership.models import Member
from tours.kiosk import full_name_matches, name_matches
from tours.models import TourBooking

if TYPE_CHECKING:
    from django.db.models import QuerySet

#: The first day of tours on the portal: the backfill looks no further back.
TOURS_BEGAN = date(2026, 11, 17)


@dataclass(frozen=True)
class DueCredit:
    """A credit someone joining earns, recorded or not."""

    kind: str
    earner: Member
    tour: TourBooking
    matched_by: str


def due_credits(member: Member) -> list[DueCredit]:
    """The credits ``member`` joining earns: the tour's guide, and the one active member the tour's referral names.

    Nothing for someone whose email is on a Former row, whose joining is unknown (no Join Date and on file
    before tours began), who has no attended tour that started by the time they joined
    (:func:`tours_count_until`), or for themself.
    """
    emails = member_emails(member)
    if _former_row_shares_an_email(member, emails):
        return []
    until = tours_count_until(member)
    if until is None:
        return []
    found = find_tour(member, emails, until=until)
    if found is None:
        return []
    tour, matched_by = found
    due = []
    if tour.guide is not None and tour.guide_id != member.pk:
        due.append(DueCredit(TourCredit.Kind.TOUR, tour.guide, tour, matched_by))
    referrer = find_referrer(tour.referred_by, member)
    if referrer is not None:
        due.append(DueCredit(TourCredit.Kind.REFERRAL, referrer, tour, matched_by))
    return due


def find_tour(member: Member, emails: set[str], *, until: datetime) -> tuple[TourBooking, str] | None:
    """``member``'s newest attended tour that started at or before ``until``, and how it was found.

    Their email or account first; failing that, the newest whose visitor has their full name (legal or
    preferred, first and last, never a first name alone) or their phone number. A tour after they joined
    (one a member booked for a friend under their own email) never counts.
    """
    attended = TourBooking.objects.filter(status=TourBooking.Status.ATTENDED, starts_at__lte=until)
    attended = attended.select_related("guide")
    attended = attended.order_by("-starts_at", "-pk")
    theirs = [Q(visitor_email__iexact=email) for email in emails]
    if member.user_id is not None:
        theirs.append(Q(user_id=member.user_id))
    if theirs:
        by_address = Q()
        for clause in theirs:
            by_address |= clause
        tour = attended.filter(by_address).first()
        if tour is not None:
            matched_by = (
                TourCredit.MatchedBy.EMAIL if tour.visitor_email.lower() in emails else TourCredit.MatchedBy.ACCOUNT
            )
            return tour, matched_by
    names = [name for name in (member.full_legal_name, member.preferred_name) if name]
    phone = phone_digits(member.phone)
    for tour in attended:
        if any(full_name_matches(name, tour.visitor_name) for name in names):
            return tour, TourCredit.MatchedBy.NAME
        if phone and phone_digits(tour.visitor_phone) == phone:
            return tour, TourCredit.MatchedBy.PHONE
    return None


def find_referrer(typed: str, member: Member) -> Member | None:
    """The one active member other than ``member`` that a "Referred by" answer names, or None for none or several."""
    if not typed.strip():
        return None
    named = [
        candidate
        for candidate in Member.objects.filter(status=Member.Status.ACTIVE).exclude(pk=member.pk)
        if any(name_matches(typed, name) for name in (candidate.full_legal_name, candidate.preferred_name) if name)
    ]
    return named[0] if len(named) == 1 else None


def phone_digits(value: str) -> str:
    """A phone number's last ten digits, so "+1 (503) 555-0100" matches "503.555.0100"; "" for anything shorter."""
    digits = re.sub(r"\D", "", value)
    return digits[-10:] if len(digits) >= 10 else ""


def credit_member(member: Member, *, origin: str) -> list[TourCredit]:
    """Record the credits ``member`` joining earns and tell each earner. Returns only the new ones; safe to run twice."""
    created = []
    for due in due_credits(member):
        credit, made = TourCredit.objects.get_or_create(
            new_member=member,
            kind=due.kind,
            defaults={"earner": due.earner, "tour": due.tour, "matched_by": due.matched_by, "origin": origin},
        )
        if made:
            created.append(credit)
    for credit in created:
        send_tour_credit_earned(credit)
    return created


class TourCreditRefusedError(Exception):
    """An admin's credit that the usual rules refuse (#1711); the message is shown to them as it is."""


def credit_tour_by_admin(tour: TourBooking, member: Member) -> TourCredit:
    """Record the $50 tour credit for ``tour``'s guide because ``member`` joined from it, and tell the guide (#1711).

    For a party member nobody named, so no tour matched them. The usual rules hold: an attended tour with a
    guide other than ``member``; one tour credit per new member ever; nothing for someone who was a member
    before, by a Former row sharing an email, or joining before the tour or at an unknown time
    (:func:`tours_count_until`).

    Raises:
        TourCreditRefusedError: Naming the rule, for the admin to read.
    """
    name = member.staff_label
    if tour.status != TourBooking.Status.ATTENDED:
        raise TourCreditRefusedError("Mark this tour Attended first.")
    if tour.guide is None:
        raise TourCreditRefusedError("This tour has no guide to credit.")
    if tour.guide_id == member.pk:
        raise TourCreditRefusedError(f"{name} gave this tour.")
    if TourCredit.objects.filter(new_member=member, kind=TourCredit.Kind.TOUR).exists():
        raise TourCreditRefusedError(f"{name} already has a tour credit.")
    if member.became_member_at is None:
        raise TourCreditRefusedError(f"{name} has not joined yet.")
    until = tours_count_until(member)
    if _former_row_shares_an_email(member, member_emails(member)) or until is None or tour.starts_at > until:
        raise TourCreditRefusedError(f"{name} was a member before this tour.")
    try:
        with transaction.atomic():
            credit = TourCredit.objects.create(
                kind=TourCredit.Kind.TOUR,
                earner=tour.guide,
                new_member=member,
                tour=tour,
                matched_by=TourCredit.MatchedBy.ADMIN,
                origin=TourCredit.Origin.ADMIN,
            )
    except IntegrityError as error:  # another admin or the join task recorded it first
        raise TourCreditRefusedError(f"{name} already has a tour credit.") from error
    send_tour_credit_earned(credit)
    return credit


def recent_joiners() -> QuerySet[Member]:
    """Who an admin may pick as joining from a tour (#1711): every member who joined since tours began, by name.

    Members who already have a tour credit, or joined before a given tour, stay listed: picking them shows
    why :func:`credit_tour_by_admin` refuses.
    """
    return (
        Member.objects.filter(status__in=Member.MEMBER_STATUSES)
        .filter(Q(became_member_at__gte=_local_midnight(TOURS_BEGAN)) | Q(join_date__gte=TOURS_BEGAN))
        .order_by("full_legal_name", "pk")
    )


def tours_count_until(member: Member) -> datetime | None:
    """The latest start a tour may have and still earn a credit for ``member`` joining; None when unknown.

    The later of when the row first became a member and the end of their Join Date, so a tour on the day
    they joined counts. With no Join Date, a stamp from before :data:`TOURS_BEGAN` is only when a row on
    file before tours began was made (0323 stamped those from ``created_at``): when they joined is unknown,
    and a long time member who booked a friend's tour must never pay its guide, so they earn nobody anything.
    """
    joined = member.became_member_at
    if member.join_date is not None:
        end_of_join_day = _local_midnight(member.join_date + timedelta(days=1))
        return end_of_join_day if joined is None else max(joined, end_of_join_day)
    if joined is not None and joined >= _local_midnight(TOURS_BEGAN):
        return joined
    return None


def backfill_members() -> QuerySet[Member]:
    """The backfill's rows, whatever their status now: a Join Date on or after :data:`TOURS_BEGAN`, or none at all.

    Read off the Join Date, not ``became_member_at``: a row the pull makes as Former today is stamped today,
    and a row with no Join Date was stamped from when it was made, which says nothing about when they joined.
    """
    return (
        Member.objects.filter(status__in=Member.MEMBER_STATUSES)
        .filter(Q(join_date__gte=TOURS_BEGAN) | Q(join_date__isnull=True))
        .order_by("join_date", "pk")
    )


def _local_midnight(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min))


@task
def record_tour_credits(member_id: int) -> None:
    """Credit whoever toured or referred a member who just joined (#1311). Safe to run twice."""
    member = Member.objects.filter(pk=member_id).first()
    if member is None:
        return
    credit_member(member, origin=TourCredit.Origin.JOINED)


def _former_row_shares_an_email(member: Member, emails: set[str]) -> bool:
    """Whether another member row holding any of ``emails`` is Former: they have been a member before."""
    if not emails:
        return False
    holds = Q()
    for email in emails:
        holds |= (
            Q(_pre_signup_email__iexact=email)
            | Q(emails__email__iexact=email)
            | Q(user__emailaddress__email__iexact=email)
            | Q(user__email__iexact=email)
        )
    return Member.objects.filter(holds, status=Member.Status.FORMER).exclude(pk=member.pk).exists()
