"""Where a class sign-up came from, in words: the piece of marketing that brought it.

The sign-up emails (the Admins' notice and the instructor's) say which piece brought each person, so
whoever made the marketing sees it working (Morlock, 2026-12-10). It reads the tags the registration
stored when the person arrived (``Registration.came_from_*``, ``core.visit_source``); nothing new is
stored.

The tags follow PLM's link convention: ``utm_source`` names the channel, ``utm_medium`` how it reached
them (``email``, ``social``, ``paid`` for a boosted post's button), ``utm_campaign`` the piece
(``dec-catalog``, or a class's slug on a boost).
"""

from __future__ import annotations

import calendar
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from classes.models import Registration

#: The channels PLM tags its links with, by the name a person would say.
CHANNEL_NAMES = {
    "instagram": "Past Lives Makerspace Instagram post",
    "facebook": "Past Lives Makerspace Facebook post",
    "nextdoor": "Past Lives Makerspace Nextdoor page",
    "craigslist": "Craigslist post",
    "everout": "EverOut listing",
    "pdxevents": "PDX Events listing",
    "partiful": "Partiful invite",
    "website": "pastlives.space",
    "eventbrite": "Eventbrite listing",
    "newsletter": "Past Lives newsletter",
}

#: The mediums that mean a paid placement: a boosted post's button.
PAID_MEDIUMS = frozenset({"paid", "boost", "ad", "cpc"})

#: The registration question that asks how they found PLM, however an admin words it.
_FIND_US_PROMPT = re.compile(r"\bhow did you (hear|find)\b", re.IGNORECASE)

_MONTHS = {name.lower(): number for number, name in enumerate(calendar.month_abbr) if name}
_CATALOG = re.compile(r"^(?P<month>[a-z]{3})-catalog$")


def _tag(value: str) -> str:
    return value.strip().lower()


def _newsletter_name(campaign: str) -> str:
    """The monthly catalog email by its month, with who sent it when the portal sent it."""
    match = _CATALOG.match(campaign)
    if match is None or match["month"] not in _MONTHS:
        return CHANNEL_NAMES["newsletter"] + (f" ({campaign})" if campaign else "")
    month = _MONTHS[match["month"]]
    name = f"{calendar.month_name[month]} class catalog email"
    from social.models import Newsletter

    sent = (
        Newsletter.objects.filter(month__month=month, sent_at__isnull=False)
        .select_related("sent_by")
        .order_by("-month")
        .first()
    )
    if sent is None or sent.sent_at is None:
        return name
    from django.utils import timezone

    day = timezone.localtime(sent.sent_at)
    sender = f" by {sent.sent_by.activity_log_name}" if sent.sent_by else ""
    return f"{name} (sent {day:%b} {day.day}{sender})"


def _campaign_words(campaign: str) -> str:
    """A class slug or campaign tag as words: ``start-your-zoo`` reads "start your zoo"."""
    return campaign.replace("-", " ").replace("_", " ")


def came_from(registration: Registration) -> str:
    """The piece of marketing that brought this sign-up, as a person would name it.

    When pastlives.space carried over where they were before it (``came_via``), that comes first
    and the website's link second: "google.com (another website), then pastlives.space (homepage link)".

    Returns:
        A short phrase for the ``Came from:`` line, never blank: "not known (no tracked link)" when
        the person arrived untagged from nowhere the portal could see.
    """
    origin = _origin(registration)
    if registration.came_via:
        return f"{origin}, then {_via(registration.came_via)}"
    return origin


def _via(via: str) -> str:
    """The website link they clicked, from its stored tags: "website · homepage" reads "pastlives.space (homepage link)"."""
    source, _, rest = via.partition(" · ")
    if source != "website":
        return via
    medium = rest.split(" · ")[0]
    return CHANNEL_NAMES["website"] + (f" ({_campaign_words(medium)} link)" if medium else "")


def _origin(registration: Registration) -> str:
    """The source the ``came_from_*`` fields name, before any way in through the website."""
    from classes.models import Registration as RegistrationModel

    source = _tag(registration.came_from_source)
    medium = _tag(registration.came_from_medium)
    campaign = _tag(registration.came_from_campaign)
    if source == "newsletter":
        return _newsletter_name(campaign)
    if source == "instagram" and medium in PAID_MEDIUMS:
        post = f" for {_campaign_words(campaign)}" if campaign else ""
        return f"Past Lives Makerspace Instagram ad (boosted post{post})"
    if source == "website" and medium:
        # Which link on pastlives.space they clicked: "homepage" was the whole lead on #665 (2026-12-13).
        return f"{CHANNEL_NAMES['website']} ({_campaign_words(medium)} link)"
    if source == "eventbrite" and campaign:
        return f"{CHANNEL_NAMES['eventbrite']} (Eventbrite's code: {campaign})"
    if source in CHANNEL_NAMES:
        return CHANNEL_NAMES[source]
    if source:
        return " · ".join(part for part in (source, medium, campaign) if part)
    if registration.came_from_site == "pastlives.space":
        return "pastlives.space (a link with no tag)"
    if registration.came_from_site:
        return f"{registration.came_from_site} (another website)"
    if registration.source == RegistrationModel.Source.EVENTBRITE:
        return CHANNEL_NAMES["eventbrite"]
    return "not known (no tracked link)"


def heard_about(registration: Registration) -> str:
    """What they answered on "How did you hear about us?", or "" when they left it blank or were never asked.

    The tags only see the last click; this is the person's own word for what came before it (a
    Google search, a friend), so every place that names the source shows it too.
    """
    for answer in registration.custom_answers.select_related("question"):
        if _FIND_US_PROMPT.search(answer.question.prompt):
            return answer.answer_text.strip()
    return ""


def they_said(registration: Registration) -> str:
    """Their own answer to "How did you hear about us?" for the ``They said:`` line, or "no answer"."""
    return heard_about(registration) or "no answer"


def came_from_tally(registration: Registration) -> tuple[int, int] | None:
    """How many confirmed sign-ups the same piece has brought, and what they paid, this one included.

    Returns:
        ``(count, cents)``, or ``None`` when the sign-up carried no tag to group by.
    """
    from django.db.models import Q, Sum

    from classes.models import Registration as RegistrationModel

    if registration.came_from_source:
        same = Q(
            came_from_source__iexact=registration.came_from_source,
            came_from_medium__iexact=registration.came_from_medium,
            came_from_campaign__iexact=registration.came_from_campaign,
        )
    elif registration.came_from_site:
        same = Q(came_from_source="", came_from_site__iexact=registration.came_from_site)
    else:
        return None
    rows = RegistrationModel.objects.filter(same).filter(
        Q(status=RegistrationModel.Status.CONFIRMED) | Q(pk=registration.pk)
    )
    totals = rows.aggregate(cents=Sum("amount_paid_cents"))
    return rows.count(), int(totals["cents"] or 0)


def came_from_lines(registration: Registration) -> list[str]:
    """The two answers to "how did they find us": what tracking saw, with its running total, and what they said.

    Both, always, on their own lines (Morlock, 2026-12-15: "I want both answers on each new registration email").
    """
    lines = [f"Came from (tracking): {came_from(registration)}"]
    tally = came_from_tally(registration)
    if tally is not None:
        count, cents = tally
        lines.append(f"Sign-ups from it so far: {count} (${cents / 100:,.2f} paid)")
    lines.append(f"They said: {they_said(registration)}")
    return lines
