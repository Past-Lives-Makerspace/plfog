"""Tour and referral credits (#1311): $50 to a new member's tour guide, and $50 to whoever referred them.

Someone joins (their row's first time Active, ``Member._stamp_became_member``) and ``Member.save`` queues
:func:`record_tour_credits`. It finds their newest attended tour, by email or account, else by full name or
phone, and credits the tour's guide; the tour's "Referred by" answer credits the one active member it names.
A row that was ever a member, or whose email is on a Former row, earns nobody anything. ``backfill_tour_credits``
runs the same steps over everyone who joined since tours began.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import TYPE_CHECKING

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

    Nothing for someone whose email is on a Former row, who has no attended tour, or for themself.
    """
    emails = member_emails(member)
    if _former_row_shares_an_email(member, emails):
        return []
    found = find_tour(member, emails)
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


def find_tour(member: Member, emails: set[str]) -> tuple[TourBooking, str] | None:
    """``member``'s newest attended tour and how it was found, or None.

    Their email or account first; failing that, the newest whose visitor has their full name (legal or
    preferred, first and last, never a first name alone) or their phone number.
    """
    attended = TourBooking.objects.filter(status=TourBooking.Status.ATTENDED).select_related("guide")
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


def joined_since_tours_began() -> QuerySet[Member]:
    """Everyone who became a member on or after :data:`TOURS_BEGAN`, whatever their status now: the backfill's rows."""
    since = timezone.make_aware(datetime.combine(TOURS_BEGAN, time.min))
    return Member.objects.filter(status__in=Member.MEMBER_STATUSES, became_member_at__gte=since).order_by(
        "became_member_at", "pk"
    )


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
