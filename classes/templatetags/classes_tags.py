"""Template tags for the classes public portal."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Iterable

from django import template
from django.http import QueryDict
from django.urls import reverse

from classes.access import (
    TAB_DISCOUNT_CODES,
    TAB_EMAILS,
    TAB_EVENTBRITE,
    TAB_OVERVIEW,
    TAB_REGISTRATIONS,
    TAB_WAITLIST,
    ClassAccess,
)
from classes.video_providers import YOUTUBE, VideoLink, recognize

if TYPE_CHECKING:
    from classes.models import ClassApproval, ClassOffering, ClassSession, DiscountApprover, DiscountCode

register = template.Library()

#: Where each per-class tab lives; every one takes the class's pk.
_CLASS_TAB_URLS = {
    TAB_OVERVIEW: "classes:teach_class_detail",
    TAB_REGISTRATIONS: "classes:teach_class_registrations",
    TAB_WAITLIST: "classes:teach_class_waitlist",
    TAB_DISCOUNT_CODES: "classes:teach_class_discount_codes",
    TAB_EMAILS: "classes:teach_class_emails",
    TAB_EVENTBRITE: "classes:teach_class_eventbrite",
}


@dataclass(frozen=True)
class ClassSection:
    """One per-class tab as the strip and the phone's section list draw it."""

    key: str
    label: str
    hint: str
    url: str
    count: int | None
    current: bool
    position: int


@register.inclusion_tag("classes/_components/class_sections.html", takes_context=True)
def class_sections(context: template.Context) -> dict[str, Any]:
    """The per-class tabs (#852): the desktop strip and, beside it, the phone's list or back row.

    Reads ``access``, ``offering``, ``active_subtab``, ``seat_taken_count`` and
    ``waitlist_count`` off the class screen's context (``_class_screen_context``), so a screen
    that forgets one fails loudly. Only the tabs ``access.tabs`` offers are drawn, and a viewer
    with fewer than two gets nothing (decision D2). Registrations and Waitlist carry their counts.
    """
    access: ClassAccess = context["access"]
    counts = {TAB_REGISTRATIONS: context["seat_taken_count"], TAB_WAITLIST: context["waitlist_count"]}
    pk = context["offering"].pk
    active = context["active_subtab"]
    sections = [
        ClassSection(
            key=tab.key,
            label=tab.label,
            hint=tab.hint,
            url=reverse(_CLASS_TAB_URLS[tab.key], kwargs={"pk": pk}),
            count=counts.get(tab.key),
            current=tab.key == active,
            position=index,
        )
        for index, tab in enumerate(access.tabs, start=1)
    ]
    if len(sections) < 2:
        return {"sections": []}
    by_key = {section.key: section for section in sections}
    return {
        "sections": sections,
        "current": by_key[active],
        "overview": by_key[TAB_OVERVIEW],
        "others": [section for section in sections if section.key != TAB_OVERVIEW],
        "total": len(sections),
    }


@register.inclusion_tag("classes/emails/_review_pipeline.html")
def review_pipeline(offering: ClassOffering) -> dict:
    """The email-safe review pipeline table (inline styles, no SVG) for ``offering``.

    Renders from the same :meth:`ClassOffering.review_pipeline` the pages use, so an
    email and the portal can never disagree on a step.
    """
    return {"pipeline": offering.review_pipeline()}


@register.inclusion_tag("classes/emails/_review_pipeline.txt")
def review_pipeline_text(offering: ClassOffering) -> dict:
    """The one-line bracketed pipeline plus headline for text emails."""
    return {"pipeline": offering.review_pipeline()}


@register.filter
def first_with_role(approvals: Iterable[ClassApproval], role: str) -> ClassApproval | None:
    """Return the first ClassApproval row from ``approvals`` with the given role.

    Used by the reviewer page to render a per-required-role progress list
    without N database queries. The ``approvals`` argument is the prefetched
    iterable on ``offering.approvals.all``.
    """
    for row in approvals:
        if row.role == role:
            return row
    return None


@register.filter
def approvable_by(code: DiscountCode, approver: DiscountApprover) -> bool:
    """Whether ``code`` may be approved — the template guard for the Approve button.

    Takes a :class:`DiscountApprover` resolved once in the view (``DiscountCode.approver_for``)
    and reused for every row, so rendering a list of codes costs a single Member query
    instead of one per row. The model owns the rule: admins and Discount Code
    Administrators approve any code, nobody else any.
    """
    return approver.can_approve(code)


@register.filter
def youtube_embed_id(url: str | None) -> str:
    """Extract the 11-char video ID from any common YouTube URL form.

    Returns an empty string when the URL is missing, is not YouTube, or doesn't
    parse — a template uses this to skip rendering the iframe. Recognition lives in
    :mod:`classes.video_providers`; this filter is the YouTube-only view of it, kept
    for the surfaces that embed a YouTube link and nothing else (a guild's video).
    """
    link = recognize(url)
    if link is None or link.provider is not YOUTUBE:
        return ""
    return link.video_id


@register.filter
def video_link(url: str | None) -> VideoLink | None:
    """Resolve ``url`` to the provider that owns it, or None when nothing does.

    Templates use the result twice: as the truth test for whether there is a video
    section at all, and as the context for ``components/video_embed.html``, which
    renders the iframe or the linked card the provider asks for.
    """
    return recognize(url)


@register.inclusion_tag("components/table_sort_header.html")
def sort_header(label: str, field: str, current_sort: str, current_dir: str, base_params: str) -> dict:
    """Render a sortable table header cell.

    Every header carries a glyph so it reads as a control: a muted double arrow when the
    column is not the active sort, an up or down arrow when it is. ``aria_sort`` is the
    ``aria-sort`` value for the active column's ``<th>`` ("ascending" or "descending") and
    "" otherwise; it follows the same rule as the ordering, where anything but "desc" is
    ascending.
    """
    is_active = current_sort == field
    next_dir = "desc" if is_active and current_dir == "asc" else "asc"
    qd = QueryDict(base_params, mutable=True)
    qd["sort"] = field
    qd["dir"] = next_dir
    aria_sort = ""
    if is_active:
        aria_sort = "descending" if current_dir == "desc" else "ascending"
    return {
        "label": label,
        "href": f"?{qd.urlencode()}",
        "is_active": is_active,
        "direction": current_dir if is_active else "",
        "aria_sort": aria_sort,
    }


@register.filter
def cents_as_dollars(cents: int | None) -> str:
    """Format an integer cents value as $X.YY.

    Used by the /account/receipts/ template. Returns "$0.00" for None/0.
    """
    value = int(cents or 0)
    return f"${value / 100:,.2f}"


@register.filter
def cents_as_price(value: int | None) -> str:
    """Format integer cents as a dollar string. Zero renders as "Free"; whole dollars drop the decimals."""
    if value is None:
        return ""
    cents = int(value)
    if cents == 0:
        return "Free"
    dollars, remainder = divmod(cents, 100)
    if remainder == 0:
        return f"${dollars}"
    return f"${dollars}.{remainder:02d}"


@register.filter
def cents_as_amount(value: int) -> str:
    """An amount of money in a breakdown: like ``cents_as_price``, but zero is "$0", never "Free".

    Raises:
        ValueError: On a negative amount, which ``divmod`` would print wrong.
    """
    if value < 0:
        raise ValueError(f"A negative amount has no price form: {value}")
    return "$0" if value == 0 else cents_as_price(value)


@register.filter
def duration_words(minutes: int | None) -> str:
    """Human duration — '45m', '2h', '1h30m'."""
    if not minutes:
        return ""
    total = int(minutes)
    if total < 60:
        return f"{total}m"
    hours, rem = divmod(total, 60)
    return f"{hours}h" if rem == 0 else f"{hours}h{rem}m"


@register.filter
def session_duration_words(session) -> str:
    """Duration for a ClassSession (ends_at - starts_at), formatted via duration_words."""
    if session is None or session.ends_at is None or session.starts_at is None:
        return ""
    delta: timedelta = session.ends_at - session.starts_at
    return duration_words(int(delta.total_seconds() // 60))


@register.filter
def total_session_minutes(sessions: Iterable) -> int:
    """Sum of minutes across a sequence of sessions."""
    total = 0
    for session in sessions or []:
        if session.starts_at and session.ends_at:
            total += int((session.ends_at - session.starts_at).total_seconds() // 60)
    return total


@register.filter
def spots_class(spots_left: int | None) -> str:
    """CSS class for the spots-left pill — 'full' / 'low' / 'ok'."""
    if spots_left is None:
        return ""
    remaining = int(spots_left)
    if remaining <= 0:
        return "full"
    if remaining <= 3:
        return "low"
    return "ok"


@register.filter
def initials(name: str | None) -> str:
    """First letter of each word, uppercase, for avatar fallbacks."""
    if not name:
        return ""
    parts = [word[0] for word in name.split() if word]
    return "".join(parts[:3]).upper()


@register.simple_tag
def classes_settings():
    """Load the ClassSettings singleton for use in templates."""
    from classes.models import ClassSettings

    return ClassSettings.load()


@register.filter
def short_date_list(sessions: list) -> str:
    """Format session dates as 'Jun 7, Jun 14, Jun 21 +2 more' (first 3 shown)."""
    from django.utils.timezone import localtime

    total = len(sessions)
    parts = [localtime(s.starts_at).strftime("%b %-d") for s in sessions[:3]]
    if total > 3:
        parts.append(f"+{total - 3} more")
    return ", ".join(parts)


@register.filter
def session_time_range(session) -> str:
    """Format a session's time window as '6–8 PM' or '10:30 AM–12:30 PM'.

    Drops the period from the start when both times share the same AM/PM half.
    Returns empty string when starts_at is missing.
    """
    from django.utils.timezone import localtime

    if not session or not session.starts_at:
        return ""
    start = localtime(session.starts_at)

    def _compact(dt) -> str:
        return dt.strftime("%-I") if dt.minute == 0 else dt.strftime("%-I:%M")

    if not session.ends_at:
        return start.strftime("%-I %p") if start.minute == 0 else start.strftime("%-I:%M %p")

    end = localtime(session.ends_at)
    if start.strftime("%p") == end.strftime("%p"):
        return f"{_compact(start)}–{_compact(end)} {end.strftime('%p')}"
    start_str = start.strftime("%-I %p") if start.minute == 0 else start.strftime("%-I:%M %p")
    end_str = end.strftime("%-I %p") if end.minute == 0 else end.strftime("%-I:%M %p")
    return f"{start_str}–{end_str}"


@register.filter
def session_date_range(sessions) -> str:
    """First–last date span of a session list, e.g. 'Jun 5 – Jun 19'.

    A single date (or a list whose dates all fall on the same day) renders as
    just that date. Used on catalog cards and the detail page to summarize a
    multi-session series option as one compact range. Returns "" when empty.
    """
    from django.utils.timezone import localtime

    items = sorted((s for s in (sessions or []) if s.starts_at), key=lambda s: s.starts_at)
    if not items:
        return ""
    first = localtime(items[0].starts_at).strftime("%b %-d")
    last = localtime(items[-1].starts_at).strftime("%b %-d")
    return first if first == last else f"{first} – {last}"


@register.filter
def session_dates(sessions: Iterable[ClassSession] | None) -> str:
    """Every date of a session list, comma separated, e.g. 'Oct 2, Oct 9, Oct 23'.

    The catalog card's series option rows and the class page's other-date rows use
    it so a member sees which days a session set commits them to, not just its first
    and last. Dates are local time, sorted, one per session; a session with no start
    is skipped. The register page's run picker keeps ``session_date_range`` because a
    ``<select>`` option cannot wrap. Returns "" when empty.
    """
    from django.utils.timezone import localtime

    items = sorted((s for s in (sessions or []) if s.starts_at), key=lambda s: s.starts_at)
    return ", ".join(localtime(s.starts_at).strftime("%b %-d") for s in items)


@register.filter
def strip_date_suffix(value: str | None) -> str:
    """Strip CMS-imported date suffixes like ' - 6/5/26' or ' 9/8/26, 9/10/26' from a title."""
    if not value:
        return value or ""
    return re.sub(r"(\s*[-–]\s*|\s+)\d{1,2}/\d{1,2}/\d{2,4}.*", "", value).strip()


@register.filter
def upcoming_sessions(sessions) -> list:
    """Filter a sessions queryset to upcoming ones, sorted by start time.

    Uses the prefetch cache when sessions have been prefetch_related — no extra
    DB query on the list page.
    """
    from django.utils.timezone import now

    cutoff = now()
    return sorted(
        (s for s in sessions if s.starts_at and s.starts_at >= cutoff),
        key=lambda s: s.starts_at,
    )


@register.filter
def recurrence_label(sessions: list) -> str:
    """Return 'Every Friday at 6 PM' if all sessions share the same weekday and time.

    Uses local time so evening classes near midnight UTC don't get the wrong day.
    """
    from django.utils.timezone import localtime

    if len(sessions) < 2:
        return ""
    local_starts = [localtime(s.starts_at) for s in sessions]
    weekdays = {dt.weekday() for dt in local_starts}
    times = {(dt.hour, dt.minute) for dt in local_starts}
    if len(weekdays) != 1 or len(times) != 1:
        return ""
    dt0 = local_starts[0]
    day = dt0.strftime("%A")
    t_str = dt0.strftime("%-I %p") if dt0.minute == 0 else dt0.strftime("%-I:%M %p")
    return f"Every {day} at {t_str}"


@register.simple_tag
def concat(*parts) -> str:
    """Concatenate arbitrary args as strings — safe for building DOM ids.

    Django's built-in ``add`` filter tries numeric addition first and returns ""
    when mixing a string prefix with an int pk. Use ``{% concat "del-" obj.pk as mid %}``
    instead so template-rendered ids stay unique.
    """
    return "".join("" if p is None else str(p) for p in parts)


@register.filter
def move_price_note_needed(move_form, reg) -> bool:
    """Whether the move-student modal should warn about a price difference.

    Instructor-scoped modals only, and only when at least one offered class's
    price differs from what this student actually paid — admins already see
    payment detail on the registration page, and an all-equal picker has
    nothing to warn about.
    """
    return move_form.is_instructor_scoped and move_form.any_target_price_differs(reg.amount_paid_cents)


@register.simple_tag(takes_context=True)
def reviews_classes(context: template.Context) -> bool:
    """Whether the viewer may open the class review pages (admins and CMS Administrators), for the All Classes tab."""
    from hub.view_as import has_classes_review_access

    request = context.get("request")
    return request is not None and has_classes_review_access(request)


@dataclass(frozen=True)
class SharePrintLinks:
    """Everything the class's Share & Print card links to, for the plain card or one picked code (#1452)."""

    qr_svg: str
    share_url: str
    svg_url: str
    png_url: str
    flyer_url: str
    instagram_story_url: str
    instagram_post_url: str


@register.simple_tag
def share_print_links(offering: ClassOffering, code: DiscountCode | None = None) -> SharePrintLinks:
    """The Share & Print card's QR and links: plain, or every one carrying ``?code=`` when a code is picked (#1452).

    The downloads and the flyer check the code again (``classes.views._marketing_gate``), so a
    link is only ever as good as the code still being live on this class.
    """
    from membership.qr import qr_svg

    # A page that picked no code passes an unset ``qr_code``, which a tag argument reads as "".
    code = code or None
    query = "" if code is None else "?" + QueryDict.fromkeys(["code"], value=code.code).urlencode()
    link = offering.share_link(code)
    return SharePrintLinks(
        qr_svg=qr_svg(link),
        share_url=link,
        svg_url=reverse("classes:class_qr", args=[offering.pk, "svg"]) + query,
        png_url=reverse("classes:class_qr", args=[offering.pk, "png"]) + query,
        flyer_url=reverse("classes:class_flyer", args=[offering.pk]) + query,
        instagram_story_url=reverse("classes:class_instagram", args=[offering.pk, "story"]) + query,
        instagram_post_url=reverse("classes:class_instagram", args=[offering.pk, "post"]) + query,
    )


@register.filter
def share_print_path(offering: ClassOffering, code: DiscountCode) -> str:
    """``offering``'s Share & Print with ``code`` picked (#1452): ``{{ offering|share_print_path:code }}``."""
    return offering.share_print_path(code)


@register.inclusion_tag("classes/_components/qr_flyer_menu.html")
def qr_flyer_menu(
    code: DiscountCode | None, menus: dict[int, list[ClassOffering]] | None, place: str = "row"
) -> dict[str, Any]:
    """A code's QR & Flyer action on the instructor's Discount Codes page (#1452).

    ``menus`` is the view's ``qr_menus``: a code with no entry (site wide, or not live) gets no
    action; an empty entry, a disabled one with its reason; otherwise a dialog listing the
    published classes it works on, each opening that class's Share & Print with the code
    picked. ``place`` keeps the dialog's id unique when one code's action shows twice.
    """
    if code is None or not menus or code.pk not in menus:
        return {"show": False}
    runs = menus[code.pk]
    return {
        "show": True,
        "code": code,
        "modal_id": f"qr-flyer-{place}-{code.pk}",
        "items": [(run, run.share_print_path(code)) for run in runs],
    }
