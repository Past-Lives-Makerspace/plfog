"""The Monthly Update (#1778): last month's Member Portal changes as one short email, sorted by role.

On the 1st the ``remind_monthly_update`` job tells every admin the draft is ready
(:func:`remind_admins`). The Monthly Update page (``hub/monthly_update_views.py``) opens the draft
:func:`draft_lines` builds from last month's member facing changelog entries, by entry date, over
the whole CHANGELOG (swept and unswept). The admin keeps, rewords and places each line, and the
form hands back a :class:`MonthlyUpdate`. That renders the email for one set of What's New tabs
and sends it (:func:`send_monthly_update`, a task), once per group of members holding the same
tabs, so each member gets only the lines for their roles (:func:`core.whats_new.email_tabs`). An
entry for admins alone is never offered.

A line is a feature or a fix. An unswept fragment says which by its ``bump``; a swept entry by its
version, whose patch number never resets: a minor or major step from the entry before it is a
feature, a patch step a fix.
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.conf import settings
from django.db import models
from django.tasks import task
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import dateformat, timezone
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

from core.events.registry import MONTHLY_UPDATE, MONTHLY_UPDATE_READY
from core.guidance import GUIDANCE
from core.whats_new import EMAIL_TABS, TAB_LABELS, Entry, email_tabs, show_url
from plfog.changelog import AUDIENCES, SHOT_LEVELS, parse_version

if TYPE_CHECKING:
    from core.email_prefs import StopLink
    from membership.models import CommunityEvent

#: The longest a line may be, in characters.
MAX_LINE_CHARS = 160

#: How many features The Big Three holds.
BIG_THREE = 3

#: The title an event needs for Tell Us What You Think to name it.
ROUNDTABLE_TITLE = "Member Portal Roundtable"

#: A blank line, which starts a new paragraph in Tell Us What You Think, whatever line endings the browser sent.
_BLANK_LINE = re.compile(r"\r?\n[ \t]*\r?\n")

#: The house hues The Big Three's cards and numbers take, in order: clay, blue, green.
_BIG_COLORS = ("#c4532f", "#2f6fb0", "#1f7a52")

#: The roles Preview and Send test show the email as, by What's New tab.
PREVIEW_ROLES = {"members": "Member", "instructors": "Instructor", "guild-staff": "Guild Staff"}


class Kind(models.TextChoices):
    """Whether a changelog entry added something or fixed something."""

    FEATURE = "feature", "Feature"
    FIX = "fix", "Fix"


class Placement(models.TextChoices):
    """The section of the email a kept line goes in."""

    BIG = "big", "The Big Three"
    ALSO = "also", "Also New"
    FIXED = "fixed", "Fixed"


@dataclass(frozen=True)
class Line:
    """One line of the email, made from one changelog entry.

    Attributes:
        slug: The entry's slug, which keys its fields on the page.
        kind: A :class:`Kind` value.
        text: What the line says: the entry's title until the admin rewords it.
        tabs: The What's New tabs below For Admins the entry is on: who gets the line.
        link_label: "See how it works", "Open it", or ``""`` for a line with no feature.
        link_url: Where the link goes, absolute, or ``""``.
        placement: A :class:`Placement` value.
        picture_url: The entry's first walkthrough shot, absolute, or ``""`` when it has none.
        picture_alt: That shot's caption, the picture's alt text.
        show_picture: Whether the line shows its picture in The Big Three.
    """

    slug: str
    kind: str
    text: str
    tabs: frozenset[str]
    link_label: str
    link_url: str
    placement: str
    picture_url: str = ""
    picture_alt: str = ""
    show_picture: bool = False

    @property
    def who(self) -> str:
        """Who gets the line, by What's New tab label: "For Members", "For Instructors, For Guild Staff"."""
        return ", ".join(TAB_LABELS[tab] for tab in EMAIL_TABS if tab in self.tabs)

    def as_json(self) -> dict[str, Any]:
        """The line as JSON values, for the send task."""
        return {
            "slug": self.slug,
            "kind": self.kind,
            "text": self.text,
            "tabs": sorted(self.tabs),
            "link_label": self.link_label,
            "link_url": self.link_url,
            "placement": self.placement,
            "picture_url": self.picture_url,
            "picture_alt": self.picture_alt,
            "show_picture": self.show_picture,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Line:
        """The line :meth:`as_json` wrote."""
        return cls(
            slug=data["slug"],
            kind=data["kind"],
            text=data["text"],
            tabs=frozenset(data["tabs"]),
            link_label=data["link_label"],
            link_url=data["link_url"],
            placement=data["placement"],
            picture_url=data["picture_url"],
            picture_alt=data["picture_alt"],
            show_picture=data["show_picture"],
        )


def _absolute(path: str) -> str:
    """``path`` on the members site."""
    return settings.MEMBER_BASE_URL.rstrip("/") + path


def _picture(entry: Entry) -> tuple[str, str]:
    """The entry's first walkthrough shot as ``(absolute URL, caption)``, or ``("", "")`` when it has none.

    The same file What's New shows (:attr:`core.whats_new.Entry.pictures`): R2's public URL in
    production, a media path on a dev box, which is made absolute so a mail client can load it.
    """
    if entry.guidance not in SHOT_LEVELS or not entry.shots:
        return "", ""
    first = entry.pictures[0]
    url = first.url if first.url.startswith("http") else _absolute(first.url)
    return url, first.caption


def month_bounds(today: dt.date | None = None) -> tuple[dt.date, dt.date]:
    """The first day of last month and the first day of this one, in Portland."""
    from membership.wiki_guild import previous_month_window

    start, end = previous_month_window(today)
    return start.date(), end.date()


def fragment_bumps() -> dict[str, str]:
    """Each member facing unswept fragment's ``bump``, by its slug."""
    from plfog.changelog import load_fragments
    from plfog.version import FRAGMENTS_PATH

    return {fragment.slug: fragment.bump for fragment in load_fragments(FRAGMENTS_PATH) if fragment.is_member_facing}


def entry_kinds(changelog: list[dict[str, Any]], bumps: dict[str, str]) -> list[str]:
    """The :class:`Kind` of every row of ``changelog`` (newest first), in the same order.

    An unswept row (no ``version``) takes its fragment's ``bump`` from ``bumps``. A swept row is a
    feature when its major or minor number differs from the next older swept row's, or when no
    older row has a version; a fix otherwise.
    """
    kinds: list[str] = []
    for index, raw in enumerate(changelog):
        if "version" not in raw:
            kinds.append(Kind.FIX if bumps[raw["slug"]] == "patch" else Kind.FEATURE)
            continue
        older = next((row["version"] for row in changelog[index + 1 :] if "version" in row), None)
        if older is None:
            kinds.append(Kind.FEATURE)
            continue
        major, minor, _patch = parse_version(raw["version"])
        older_major, older_minor, _older_patch = parse_version(older)
        kinds.append(Kind.FEATURE if (major, minor) != (older_major, older_minor) else Kind.FIX)
    return kinds


def _link(entry: Entry, tab: str) -> tuple[str, str]:
    """The line's link label and absolute URL: its walkthrough, else its feature, else none.

    An entry with shots or a tour links to its walkthrough on What's New ("See how it works"). Otherwise
    "Open it" goes where the feature lives; a feature whose page depends on the member (their own
    guild) cannot be one link for everyone, so it opens the feature's entries on What's New, where
    each member's own Open it button resolves.
    """
    if not entry.feature:
        return "", ""
    whats_new = _absolute(f"{reverse('hub_whats_new')}?{urlencode({'tab': tab, 'feature': entry.feature})}")
    if entry.guidance in SHOT_LEVELS:
        return "See how it works", whats_new
    if entry.feature in GUIDANCE and GUIDANCE[entry.feature].url_kwargs is None:
        return "Open it", _absolute(show_url(GUIDANCE[entry.feature].url({}), entry.target))
    return "Open it", whats_new


def draft_lines(today: dt.date | None = None) -> list[Line]:
    """Last month's lines, newest first: every member facing entry dated in it that a non-admin can use.

    Features land under Also New and fixes under Fixed, each kept with the entry's title as its
    text. An entry for admins alone is left out.
    """
    from plfog import version

    start, end = month_bounds(today)
    first, last = start.isoformat(), end.isoformat()
    changelog = version.CHANGELOG
    kinds = entry_kinds(changelog, fragment_bumps())
    lines: list[Line] = []
    for raw, kind in zip(changelog, kinds, strict=True):
        if not first <= raw["date"] < last:
            continue
        entry = Entry.from_changelog(raw)
        held = {AUDIENCES[key] for key in entry.audiences}
        tabs = frozenset(tab for tab in EMAIL_TABS if tab in held)
        if not tabs:
            continue
        tab = next(tab for tab in EMAIL_TABS if tab in tabs)
        link_label, link_url = _link(entry, tab)
        picture_url, picture_alt = _picture(entry)
        lines.append(
            Line(
                slug=entry.slug,
                kind=kind,
                text=entry.title,
                tabs=tabs,
                link_label=link_label,
                link_url=link_url,
                placement=Placement.ALSO if kind == Kind.FEATURE else Placement.FIXED,
                picture_url=picture_url,
                picture_alt=picture_alt,
                show_picture=bool(picture_url),
            )
        )
    return lines


def next_roundtable() -> CommunityEvent | None:
    """The next published event titled "Member Portal Roundtable" that has not started, or ``None``."""
    from membership.models import CommunityEvent

    return (
        CommunityEvent.objects.published()
        .filter(title__iexact=ROUNDTABLE_TITLE, starts_at__gte=timezone.now())
        .order_by("starts_at")
        .first()
    )


def roundtable_url() -> str:
    """The next Member Portal Roundtable's page, absolute, or ``""`` when none is upcoming."""
    event = next_roundtable()
    return _absolute(reverse("hub_event_detail", args=[event.pk])) if event is not None else ""


def feedback_text() -> str:
    """Tell Us What You Think, prefilled: the next Roundtable when there is one, then Feedback."""
    feedback = (
        f"Anyone can send us feedback any time from [Feedback]({_absolute(reverse('hub_beta_feedback'))}) "
        "at the bottom left of the portal."
    )
    event = next_roundtable()
    if event is None:
        return feedback
    when = dateformat.format(timezone.localtime(event.starts_at), r"l, F j \a\t g:i A")
    url = _absolute(reverse("hub_event_detail", args=[event.pk]))
    return f"Come to the next Member Portal Roundtable on [{when}]({url}).\n\n{feedback}"


#: Linked words in Tell Us What You Think, written ``[words](https://...)``: the words show, the link stays out of sight.
_WORDS_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def _linked(paragraph: str) -> SafeString:
    """``paragraph`` escaped, with each ``[words](link)`` drawn as the words linked, in gold for the navy panel."""
    return mark_safe(  # escaped first; only the anchors added here are markup
        _WORDS_LINK.sub(lambda match: f'<a href="{match[2]}" style="{_LINK_STYLE}">{match[1]}</a>', escape(paragraph))
    )


def _plain(paragraph: str) -> str:
    """``paragraph`` for the plain text part: each ``[words](link)`` as ``words (link)``."""
    return _WORDS_LINK.sub(r"\1 (\2)", paragraph)


#: How a link in Tell Us What You Think is drawn: gold, readable on the navy panel (7.5:1).
_LINK_STYLE = "color: #EEB44B; font-weight: 700; text-decoration: underline;"


def month_label(today: dt.date | None = None) -> str:
    """Last month by name and year, as the email's header shows it."""
    start, _end = month_bounds(today)
    return f"{start:%B %Y}"


def default_subject(today: dt.date | None = None) -> str:
    """The subject a fresh draft opens with."""
    start, _end = month_bounds(today)
    return f"What's new in the Member Portal: {start:%B}"


def preview_tabs(role: str) -> frozenset[str]:
    """The tabs a member holding ``role`` (a :data:`PREVIEW_ROLES` key) has: theirs and For Members."""
    return frozenset({"members", role})


@dataclass(frozen=True)
class MonthlyUpdate:
    """The email as the admin composed it: only the kept lines, with their words and sections.

    Attributes:
        subject: The subject line.
        preheader: The inbox preview line, or ``""``.
        month: Last month as the header names it ("November 2026").
        lines: The kept lines.
        coming_soon: Coming Soon's text; ``""`` leaves the section out.
        feedback: Tell Us What You Think's text.
        roundtable_url: The next Member Portal Roundtable's page, for Join the Roundtable, or ``""``.
    """

    subject: str
    preheader: str
    month: str
    lines: tuple[Line, ...]
    coming_soon: str
    feedback: str
    roundtable_url: str = ""

    def lines_for(self, tabs: frozenset[str]) -> list[Line]:
        """The kept lines a member holding ``tabs`` gets."""
        return [line for line in self.lines if line.tabs & tabs]

    def context(self, lines: list[Line], stop_link: StopLink) -> dict[str, Any]:
        """What ``membership/emails/monthly_update.{html,txt}`` render ``lines`` from."""
        return {
            "subject": self.subject,
            "preheader": self.preheader,
            "month": self.month,
            "big_three": [
                {"line": line, "number": number, "color": _BIG_COLORS[number - 1]}
                for number, line in enumerate((line for line in lines if line.placement == Placement.BIG), start=1)
            ],
            "also_new": [line for line in lines if line.placement == Placement.ALSO],
            "fixed": [line for line in lines if line.placement == Placement.FIXED],
            "coming_soon": [part.strip() for part in self.coming_soon.splitlines() if part.strip()],
            "feedback": [_linked(part.strip()) for part in _BLANK_LINE.split(self.feedback) if part.strip()],
            "feedback_text": [_plain(part.strip()) for part in _BLANK_LINE.split(self.feedback) if part.strip()],
            "portal_url": _absolute(reverse("hub_home")),
            "roundtable_url": self.roundtable_url,
            "feedback_url": _absolute(reverse("hub_beta_feedback")),
            "footer_stop_url": stop_link.url,
            "footer_stop_label": "Unsubscribe from monthly Member Portal updates",
        }

    def render(self, tabs: frozenset[str], stop_link: StopLink) -> tuple[str, str] | None:
        """``(html, text)`` as a member holding ``tabs`` gets it, or ``None`` when no line is theirs."""
        lines = self.lines_for(tabs)
        if not lines:
            return None
        context = self.context(lines, stop_link)
        html = render_to_string("membership/emails/monthly_update.html", context)
        text = render_to_string("membership/emails/monthly_update.txt", context)
        return "" + html, text

    def groups(self) -> dict[frozenset[str], set[int]]:
        """Every activated member's user id, by the tabs they hold."""
        from core.events import resolvers
        from core.events.registry import Recipients

        users = [user for user, _reason in resolvers.resolve(Recipients.ALL_ACTIVE_MEMBERS, {})]
        held = email_tabs(user.pk for user in users)
        groups: dict[frozenset[str], set[int]] = defaultdict(set)
        for user in users:
            groups[held[user.pk]].add(user.pk)
        return dict(groups)

    def audience_count(self) -> int:
        """How many members get this email: those whose roles match at least one kept line."""
        return sum(len(ids) for tabs, ids in self.groups().items() if self.lines_for(tabs))

    def missing_count(self, period: str) -> int:
        """How many members this email is for who the ledger has not reached for ``period``.

        Members whose roles match a kept line and whose row is on, less everyone the ledger already
        has: after a send that stopped part way (a provider quota, an outage), the ones still owed.
        Three queries whatever the audience: the members, the switched-off rows and the ledger.
        """
        from core.events.channels import Channel
        from core.models import EventDelivery, NotificationPreference

        reached = set(
            EventDelivery.objects.filter(
                event_key=MONTHLY_UPDATE, period=period, channel=Channel.EMAIL.value, status=EventDelivery.Status.SENT
            ).values_list("target_ref", flat=True)
        )
        off = set(
            NotificationPreference.objects.filter(
                event_key=MONTHLY_UPDATE, channel=Channel.EMAIL.value, enabled=False
            ).values_list("user_id", flat=True)
        )
        return sum(
            1
            for tabs, ids in self.groups().items()
            if self.lines_for(tabs)
            for user_id in ids
            if user_id not in off and f"user:{user_id}" not in reached
        )

    def send(self, period: str) -> int:
        """Email every group its own lines, one emit per group; returns how many members it reached.

        The email's stop link turns off this event's row for its recipient. ``period`` is the
        month it reports (:func:`send_period`), so a second send of that month delivers nothing.
        """
        from core.email_prefs import StopLink
        from core.events.channels import Channel, Message
        from core.events.emit import emit

        reached = 0
        portal_url = _absolute(reverse("hub_home"))
        for tabs, user_ids in self.groups().items():
            stop_link = StopLink.for_event(MONTHLY_UPDATE)
            rendered = self.render(tabs, stop_link)
            if rendered is None:
                # A member whose roles match no kept line gets nothing at all.
                continue
            html, text = rendered
            message = Message(
                title=self.subject,
                body=text,
                url=portal_url,
                html_body=html,
                trigger_kind=MONTHLY_UPDATE,
                stop_link=stop_link,
            )
            result = emit(
                MONTHLY_UPDATE,
                context={},
                url=portal_url,
                period=period,
                messages={Channel.EMAIL: message},
                recipient_user_ids=user_ids,
                suppress_broadcast=True,
            )
            reached += result.recipient_count
        return reached

    def as_json(self) -> dict[str, Any]:
        """The update as JSON values, for the send task."""
        return {
            "subject": self.subject,
            "preheader": self.preheader,
            "month": self.month,
            "lines": [line.as_json() for line in self.lines],
            "coming_soon": self.coming_soon,
            "feedback": self.feedback,
            "roundtable_url": self.roundtable_url,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> MonthlyUpdate:
        """The update :meth:`as_json` wrote."""
        return cls(
            subject=data["subject"],
            preheader=data["preheader"],
            month=data["month"],
            lines=tuple(Line.from_json(line) for line in data["lines"]),
            coming_soon=data["coming_soon"],
            feedback=data["feedback"],
            roundtable_url=data["roundtable_url"],
        )


def send_period(today: dt.date | None = None) -> str:
    """The ledger period of last month's update: one send per month, however many times Send is pressed."""
    start, _end = month_bounds(today)
    return f"monthly-update:{start:%Y-%m}"


@dataclass(frozen=True)
class SentRecord:
    """Last month's update as the delivery ledger has it: when it first went out and to how many.

    Attributes:
        month: The first day of the month it reported.
        first_sent: When its first email went out.
        count: How many members it reached.
    """

    month: dt.date
    first_sent: dt.datetime
    count: int

    @property
    def sentence(self) -> str:
        """What the page says in place of Send: "November's update went out on December 1 to 120 members"."""
        when = dateformat.format(timezone.localtime(self.first_sent), "F j")
        return f"{self.month:%B}'s update went out on {when} to {self.count} member{'' if self.count == 1 else 's'}."


def sent_record(today: dt.date | None = None) -> SentRecord | None:
    """Last month's update from the delivery ledger, in one query, or ``None`` when it has not gone out."""
    from django.db.models import Count, Min

    from core.models import EventDelivery

    found = EventDelivery.objects.filter(
        event_key=MONTHLY_UPDATE, period=send_period(today), status=EventDelivery.Status.SENT
    ).aggregate(first=Min("created_at"), count=Count("pk"))
    if not found["count"]:
        return None
    return SentRecord(month=month_bounds(today)[0], first_sent=found["first"], count=found["count"])


@task
def send_monthly_update(update: dict[str, Any], period: str) -> None:
    """Send the Monthly Update an admin pressed Send on. Safe to run twice: ``period`` names the month it reports."""
    MonthlyUpdate.from_json(update).send(period)


def remind_admins(today: dt.date | None = None) -> None:
    """Tell every admin, in the bell and by email, that last month's Monthly Update is ready to send.

    Once per month: the period is the month, so a rerun or a Run now delivers nothing twice.
    """
    from core.events.senders import emit_with_email_shell

    start, _end = month_bounds(today)
    page_url = _absolute(reverse("hub_email_members_release"))
    count = len(draft_lines(today))
    subject = f"The {start:%B} Monthly Update is ready to send"
    drafted = "1 change" if count == 1 else f"{count} changes"
    verb = "is" if count == 1 else "are"
    body = f"{drafted} from {start:%B} {verb} drafted. Trim it, send a test to yourself, then send it."
    emit_with_email_shell(
        MONTHLY_UPDATE_READY,
        context={},
        subject=subject,
        text_template="membership/emails/monthly_update_ready.txt",
        html_template="membership/emails/monthly_update_ready.html",
        template_context={"subject": subject, "body": body, "page_url": page_url},
        in_app_title=subject,
        in_app_body=body,
        url=page_url,
        period=f"monthly-update-ready:{start:%Y-%m}",
    )
