"""The guild Wiki tab's payload, the guild wiki landing's and the wiki home's (#1531), and the monthly lead digest's (spec B).

Everything here is a *filtered view of the one global* :class:`~membership.models.WikiPage`
store. There is no guild-local wiki, no per-guild namespace, and no page that lives "in" a
tab: every row links to ``/wiki/p/<slug>/``, and a page whose scope changes simply stops
appearing here. The guild page's Wiki tab and ``/wiki/g/<slug>/`` render the same partial
on the context :func:`guild_wiki_tab_context` builds, so the two can never disagree.

Kept out of ``hub/views.py`` so ``guild_detail`` stays thin, and out of ``models.py``
because this is cross-model assembly rather than one object's business logic.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from membership.models import (
    MISS_RETENTION_DAYS,
    WikiPage,
    WikiSearchMiss,
    WikiWantedPage,
)

# The one absolute-URL helper every other caller in this repo lazily imports. There is no
# shared "spine resolver"; this private four-line function exists twice (orientations and
# equipment) and a dozen call sites import the orientations one. Do not write a third copy
# and do not tidy the duplication here.
from membership.orientations import _absolute_url
from membership.permissions import can_edit_guild, is_effective_staff, sidebar_guilds, visible_wiki_pages

if TYPE_CHECKING:
    from django.http import HttpRequest

    from membership.models import Guild

# The grouped list's fixed order and its member-facing headings. Machines first because
# that is what somebody standing in the shop opened the tab for.
GROUP_ORDER: tuple[tuple[str, str], ...] = (
    (WikiPage.Kind.MACHINE, "Machines"),
    (WikiPage.Kind.HOWTO, "How-To"),
    (WikiPage.Kind.MATERIAL, "Materials"),
    (WikiPage.Kind.GUILD_INFO, "Guild Info"),
    (WikiPage.Kind.REFERENCE, "Reference"),
    (WikiPage.Kind.DOCUMENT, "Files And Documents"),
    (WikiPage.Kind.PROJECT, "Projects"),
)

# The scope slug that stands for the pages with no guild wherever a URL names a scope: the
# landing's ``/wiki/g/space-wide/`` and the home's and the search's ``?guild=space-wide``.
# ``Guild.save`` slugifies the guild's name, so only a guild called "Space Wide" could shadow it.
SPACE_WIDE_SLUG = "space-wide"
SPACE_WIDE_LABEL = "Space wide"
# The space wide landing's last group (#1531): the pages a permission's Guide tab shows, the
# ones with ``guide_for`` set. They are How-To by kind and fifteen in production, so left in
# How-To they were most of that group and read as the whole wiki.
ROLE_GUIDES_LABEL = "Role Guides"

# A group longer than this ends with a "See all N" link into the scoped search: the tab is
# a directory, not an index.
GROUP_ROW_LIMIT = 12
RECENT_LIMIT = 5
PANEL_ROW_LIMIT = 8
MISS_PANEL_LIMIT = 5
MISS_DIGEST_LIMIT = 5
WANTED_CARD_LIMIT = 8
DIGEST_SECTION_LIMIT = 10

# The failed-search panel's window is a ROLLING 30 days, not the calendar month. "This
# month" would show a false all-clear on the 1st — the exact day the digest lands and the
# lead most likely to open the panel is looking at it. The digest keeps the calendar month,
# because a monthly report of a month is what it is.
MISS_PANEL_DAYS = 30


def _search_url(**params: str) -> str:
    """A ``/wiki/search/`` link carrying only the parameters that are set."""
    query = urlencode({key: value for key, value in params.items() if value})
    base = reverse("hub_wiki_search")
    return f"{base}?{query}" if query else base


def _scoped_url(name: str, guild: Guild | None) -> str:
    """``reverse(name)`` carrying ``?guild=<slug>`` for a guild; the bare URL for the space wide scope.

    Blank is how ``/wiki/new/`` and ``/wiki/wanted/`` already read the space wide scope, so
    the landing sends them nothing rather than a slug they would 404 on.
    """
    base = reverse(name)
    return f"{base}?{urlencode({'guild': guild.slug})}" if guild is not None else base


def guild_wiki_tab_context(request: HttpRequest, guild: Guild | None) -> dict[str, Any]:
    """Everything ``_guild_wiki_tab.html`` renders, in a constant number of queries.

    One page query feeds the grouped list, Recently Updated and the Overdue panel; the
    lead-only panels add the wanted rows and the failed searches. Nothing here is
    per-row, which is the whole N+1 guard: a guild with 12 pages and a guild with 72 cost
    the same.

    Called from ``guild_detail`` **only inside the ``wiki_tab_enabled`` guard**, so a wiki
    that is off, half-deployed, or raising can never take the guild page down with it, and
    from ``hub_wiki_guild`` (#1531), where ``None`` is the space wide landing.

    Args:
        request: The viewing request; carries the ``view_as`` preview the filters honor.
        guild: The guild whose tab or landing this is, or None for the pages with no guild.

    Returns:
        The template context block, ready to merge into ``guild_detail``'s dict.
    """
    # can_edit_guild is now the WHOLE of can_verify_wiki_page's guild-scoped leg, asked
    # once for the tab instead of once per row, so the two can no longer disagree about who
    # may verify. The per-row flag below re-adds the guards that are about the page rather
    # than the person: Official is never verifiable, and neither is a page carrying an open
    # report. This used to miss the Equipment-orientor leg; brief section 9.1 defers that
    # case and can_verify_wiki_page no longer admits it either. The space wide scope takes
    # is_effective_staff, the rule the wanted and review views already apply to it
    # (_can_manage_wanted_scope): there is no guild whose authority could stand behind it.
    can_verify = can_edit_guild(request, guild) if guild is not None else is_effective_staff(request)
    scope_slug = guild.slug if guild is not None else SPACE_WIDE_SLUG

    # not_archived() on purpose: visible_for() hands effective staff EVERYTHING, archived
    # rows included, because A's tombstone needs to reach them by URL. A directory is a
    # different question — an archived page leaves the lists.
    visible = visible_wiki_pages(request)
    scoped = visible.for_guild(guild) if guild is not None else visible.space_wide()
    pages = list(scoped.not_archived().select_related("guild", "updated_by", "verified_by").order_by("title"))
    # A file card names its type and size from its first attachment (#1532); one query for
    # every file page here, and none when the scope holds no file.
    WikiPage.prefetch_document_attachments(pages)
    for page in pages:
        # Attached to the object rather than passed alongside it, so A's shared card partial
        # can hand it to the actions slot without B forking a second card shape. The compact
        # control is one-tap Verify and nothing else, so it shows only on a page that is
        # still Community: Official is never verifiable and re-verify / remove live on the
        # page itself, where there is room to explain them.
        #
        # And never on a page carrying an open report. verify() clears the denormalized
        # needs-review pair, so a one-tap Verify sitting beside an amber "Needs review"
        # pill would let a lead make the banner disappear from a list, without ever opening
        # the page or reading what somebody said was wrong. A reported page is spec D's
        # surface: the lead follows the title, reads the report, and verifies from there.
        page.tab_show_verify = (  # type: ignore[attr-defined]
            can_verify and page.status == WikiPage.Status.COMMUNITY and page.needs_review_since is None
        )

    # Role Guides (#1531) is a space wide group only: a guide page is space wide by the
    # Guide For picker's own rule, so a guild's pages are grouped by kind alone and a guild
    # landing never grows the group.
    guides = [page for page in pages if page.guide_for] if guild is None else []
    guide_ids = {page.pk for page in guides}

    groups: list[dict[str, Any]] = []
    for kind, label in GROUP_ORDER:
        rows = [page for page in pages if page.kind == kind and page.pk not in guide_ids]
        if not rows:
            continue  # an empty group is omitted entirely — no "0 pages" headings
        groups.append(
            {
                "kind": kind,
                "label": label,
                "rows": rows[:GROUP_ROW_LIMIT],
                "total": len(rows),
                "has_more": len(rows) > GROUP_ROW_LIMIT,
                "see_all_url": _search_url(guild=scope_slug, kind=kind),
            }
        )
    if guides:
        # Last, after Projects, and uncapped: the search has no facet for guide pages, so
        # there is no "See all" to put the rows past the twelfth behind.
        groups.append(
            {
                "kind": "",
                "label": ROLE_GUIDES_LABEL,
                "rows": guides,
                "total": len(guides),
                "has_more": False,
                "see_all_url": "",
            }
        )

    recent = sorted(pages, key=lambda page: page.updated_at, reverse=True)[:RECENT_LIMIT]

    context: dict[str, Any] = {
        "wiki_tab_guild": guild,
        # The partial names the scope through these two, never through wiki_tab_guild alone,
        # because on the space wide landing there is no guild to name (#1531).
        "wiki_tab_scope_label": guild.name if guild is not None else SPACE_WIDE_LABEL,
        "wiki_tab_scope_slug": scope_slug,
        # The tab's way into the landing. The landing view blanks it, because on the landing
        # the link would point at the page it is on.
        "wiki_tab_landing_url": reverse("hub_wiki_guild", args=[scope_slug]),
        "wiki_tab_page_count": len(pages),
        # The File or document pages among them, which the landing's count line names apart.
        "wiki_tab_file_count": sum(1 for page in pages if page.kind == WikiPage.Kind.DOCUMENT),
        "wiki_tab_groups": groups,
        "wiki_tab_recent": recent,
        "wiki_tab_can_verify": can_verify,
        # Drives .pl-wp-tab__grid--lead, which reorders the two columns at <=900px so a
        # lead's to-do list is not underneath as many as 72 page rows. The ordering lives
        # in that CSS class and never in an inline style on the x-show element (Rule 12).
        "wiki_tab_lead_panels_first": can_verify,
        "wiki_tab_search_url": reverse("hub_wiki_search"),
        "wiki_tab_new_url": _scoped_url("hub_wiki_new", guild),
        "wiki_tab_wanted_url": _scoped_url("hub_wiki_wanted", guild),
        "wiki_tab_has_pages": bool(pages),
    }

    wanted_rows = list(WikiWantedPage.objects.for_guild(guild).open().with_people()[: WANTED_CARD_LIMIT + 1])
    context.update(
        {
            "wiki_tab_wanted": wanted_rows[:WANTED_CARD_LIMIT],
            "wiki_tab_wanted_has_more": len(wanted_rows) > WANTED_CARD_LIMIT,
        }
    )

    if not can_verify:
        # A work queue shown to people who cannot work it is noise. Members still see the
        # Out of date chip on the page itself, and they still see the wanted list.
        context.update(_panel_visibility(recent=recent, overdue=[], misses=[], wanted=context["wiki_tab_wanted"]))
        return context

    overdue = sorted(
        (page for page in pages if page.is_out_of_date and page.needs_review_since is None),
        key=lambda page: page.freshness_at,
    )
    misses = WikiSearchMiss.objects.top_for_guild(guild, since=timezone.now() - timedelta(days=MISS_PANEL_DAYS))
    open_titles = WikiWantedPage.objects.open_titles_for_guild(guild)
    for miss in misses[:MISS_PANEL_LIMIT]:
        # An actioned row that still shows a live "Add To Wanted" button is a control that
        # lies: a second tap re-posts, and the panel's headline number is supposed to count
        # people who asked. Annotated here so the check costs no extra query.
        miss["on_wanted"] = miss["query_normalized"] in open_titles

    context.update(
        {
            "wiki_tab_overdue": overdue[:PANEL_ROW_LIMIT],
            "wiki_tab_overdue_total": len(overdue),
            "wiki_tab_overdue_has_more": len(overdue) > PANEL_ROW_LIMIT,
            "wiki_tab_overdue_url": _search_url(guild=scope_slug, stale="1"),
            "wiki_tab_misses": misses[:MISS_PANEL_LIMIT],
        }
    )
    context.update(
        _panel_visibility(
            recent=recent,
            overdue=overdue,
            misses=context["wiki_tab_misses"],
            wanted=context["wiki_tab_wanted"],
        )
    )
    return context


def _panel_visibility(
    *,
    recent: list[WikiPage],
    overdue: list[WikiPage],
    misses: list[dict[str, Any]],
    wanted: list[WikiWantedPage],
) -> dict[str, bool]:
    """Which of the right-hand column's cards render, and whether the column renders.

    A panel whose only content is a sentence saying it has no content teaches nobody
    anything and cannot be acted on. On a wiki that launched empty that was the entire
    right-hand column — "Nothing overdue", "No failed searches", "No requests yet" — three
    cards explaining curation machinery for content that does not exist yet, stacked above
    the one thing a member could actually do. So each card is gated on having rows.

    The wanted card is the exception, and only in one direction: it also renders whenever
    the failed-search panel does, because "Add To Wanted" there swaps the new row into
    ``#wiki-tab-wanted-rows`` out of band. With the card gone that target does not exist,
    htmx drops the swap, and a lead who just filed a request watches nothing happen.
    """
    show_wanted = bool(wanted) or bool(misses)
    return {
        "wiki_tab_show_overdue": bool(overdue),
        "wiki_tab_show_misses": bool(misses),
        "wiki_tab_show_wanted": show_wanted,
        # Nothing in the column means the grid drops to one column rather than reserving a
        # third of the page for whitespace beside the list. Two terms, not four: an overdue
        # page is one of this guild's pages, so Recently Updated is never empty while the
        # overdue panel has a row, and misses are already inside show_wanted. Spelling out
        # all four would read as thoroughness and be two conditions that cannot change the
        # answer.
        "wiki_tab_has_panels": bool(recent) or show_wanted,
    }


def landing_count_line(guild: Guild | None, page_count: int, file_count: int = 0) -> str:
    """The landing header's muted line (#1531): how many pages, from where, and who leads.

    "7 pages from the Ceramics Guild. Kate M. is the guild lead." The lead sentence is left
    out when the guild has no lead, and the space wide line names the space instead. Files
    (#1532) are counted apart once there is one: ``page_count`` includes them, so a scope
    with 10 pages of which 3 are files reads "7 pages and 3 files", and one holding only
    files reads "3 files".
    """
    pages = _plural(page_count - file_count, "page", "pages")
    if file_count:
        files = _plural(file_count, "file", "files")
        pages = files if page_count == file_count else f"{pages} and {files}"
    if guild is None:
        return f"{pages} about the whole space."
    line = f"{pages} from the {guild.name}."
    if guild.guild_lead is not None:
        line = f"{line} {guild.guild_lead.short_name} is the guild lead."
    return line


# --- The wiki home's collection of guild wikis (#1531 part 2) ----------------------------

# A guild card's newest titles, and the aside's Recently Updated rows.
HOME_CARD_TITLES = 3
HOME_RECENT_LIMIT = 8

# The what-is-inside line's nouns ("2 machines, 2 how-tos, 3 files"), one per kind, in the
# landing's GROUP_ORDER so a card lists its contents in the order the landing shows them.
_INSIDE_NOUNS: dict[str, tuple[str, str]] = {
    WikiPage.Kind.MACHINE: ("machine", "machines"),
    WikiPage.Kind.HOWTO: ("how-to", "how-tos"),
    WikiPage.Kind.MATERIAL: ("material", "materials"),
    WikiPage.Kind.GUILD_INFO: ("guild info page", "guild info pages"),
    WikiPage.Kind.REFERENCE: ("reference page", "reference pages"),
    WikiPage.Kind.DOCUMENT: ("file", "files"),
    WikiPage.Kind.PROJECT: ("project", "projects"),
}


def _when(moment: datetime) -> str:
    """A list row's date: "today", "2 Dec", or "2 Dec 2025" outside this year, in local time."""
    day = timezone.localtime(moment).date()
    today = timezone.localdate()
    if day == today:
        return "today"
    return day.strftime("%-d %b" if day.year == today.year else "%-d %b %Y")


def _card_count_line(pages: list[WikiPage], guides: list[WikiPage], *, space_wide: bool) -> str:
    """ "7 pages, 3 files · updated today", or "No pages yet".

    Files are the File or document pages, counted apart as the landing's own line counts them;
    the space wide card also names its role guides apart, because they are what swelled it. The
    "updated" date is the newest WRITTEN page's: a seeded stub's date is the day a command made it.
    """
    files = sum(1 for page in pages if page.kind == WikiPage.Kind.DOCUMENT)
    parts = []
    if len(pages) - files:
        parts.append(_plural(len(pages) - files, "page", "pages"))
    if files:
        parts.append(_plural(files, "file", "files"))
    if guides:
        parts.append(_plural(len(guides), "role guide", "role guides"))
    if not parts:
        return "No pages yet"
    line = ", ".join(parts)
    written = [page.updated_at for page in (*pages, *guides) if page.body_edited_at is not None]
    if written:
        line = f"{line} · updated {_when(max(written))}"
    return f"{SPACE_WIDE_LABEL} · {line}" if space_wide else line


def _inside_parts(pages: list[WikiPage], guides: list[WikiPage]) -> list[str]:
    """What is inside, from the kinds: ["2 machines", "2 how-tos", "3 files"] (and the role guides last).

    A list, so the card keeps each item whole and breaks the line only between items.
    """
    parts = []
    for kind, _label in GROUP_ORDER:
        count = sum(1 for page in pages if page.kind == kind)
        if count:
            parts.append(_plural(count, *_INSIDE_NOUNS[kind]))
    if guides:
        parts.append(_plural(len(guides), "role guide", "role guides"))
    return parts


def _newest_titles(pages: list[WikiPage]) -> list[WikiPage]:
    """The three newest pages, written ones first, then by ``updated_at``, newest first."""
    ordered = sorted(pages, key=lambda page: page.updated_at, reverse=True)
    ordered.sort(key=lambda page: page.body_edited_at is None)
    return ordered[:HOME_CARD_TITLES]


def _guild_card(guild: Guild | None, pages: list[WikiPage], *, is_yours: bool) -> dict[str, Any]:
    """One card of the Guild Wikis grid: a guild (None for space wide), not a page."""
    guides = [page for page in pages if page.guide_for]
    plain = [page for page in pages if not page.guide_for]
    slug = guild.slug if guild is not None else SPACE_WIDE_SLUG
    return {
        "guild": guild,
        "is_space_wide": guild is None,
        "is_yours": is_yours,
        "url": reverse("hub_wiki_guild", args=[slug]),
        "count_line": _card_count_line(plain, guides, space_wide=guild is None),
        "titles": _newest_titles(plain),
        "inside_parts": _inside_parts(plain, guides),
        "is_empty": not pages,
        # An empty card's two ways in. Only the member's own guild gets an empty card, and owning
        # a guild here takes the member role, which only an active membership carries: the same
        # gate writing has (_active_member), so whoever sees these may use them.
        "new_url": _scoped_url("hub_wiki_new", guild),
        "upload_url": _scoped_url("hub_wiki_upload", guild),
    }


def wiki_home_collection(request: HttpRequest, *, joined_guild_ids: list[int]) -> dict[str, Any]:
    """The wiki home's Guild Wikis grid, its quiet chip row and its aside's Recently Updated (#1531 part 2).

    Two queries whatever the size of the wiki: one over the visible, unarchived pages (only the
    fields a card names, with the guild joined), grouped here in Python, and one over the guilds
    (:func:`~membership.permissions.sidebar_guilds`, so a hidden guild shows on the home exactly
    when it shows in the sidebar). A third, attachments, runs only when a card names a file's
    type, and once for every card. The counts agree with the landing's, which lists the same
    visible, unarchived pages.

    Order: space wide first, then the member's own guilds, then every other guild with a page,
    each by name. A guild with no page the member is not in becomes a chip under the grid.

    Args:
        request: The viewing request; carries the ``view_as`` preview the filters honor.
        joined_guild_ids: The guilds the member belongs to, which come first and say "Your guild".

    Returns:
        ``wiki_guild_cards``, ``wiki_quiet_guilds`` and ``wiki_recent_rows`` for the template.
    """
    pages = list(
        visible_wiki_pages(request)
        .not_archived()
        .select_related("guild")
        .only("title", "slug", "kind", "updated_at", "body_edited_at", "guide_for", "guild__name", "guild__slug")
    )
    by_guild: dict[int | None, list[WikiPage]] = {}
    for page in pages:
        by_guild.setdefault(page.guild_id, []).append(page)

    joined = set(joined_guild_ids)
    cards = [_guild_card(None, by_guild.get(None, []), is_yours=False)]
    others: list[dict[str, Any]] = []
    quiet: list[Guild] = []
    listed: set[int] = set()
    for guild in sidebar_guilds(request):
        listed.add(guild.pk)
        guild_pages = by_guild.get(guild.pk, [])
        if guild.pk in joined:
            cards.append(_guild_card(guild, guild_pages, is_yours=True))
        elif guild_pages:
            others.append(_guild_card(guild, guild_pages, is_yours=False))
        else:
            quiet.append(guild)
    cards += others
    # A file's type comes from its first attachment: one query for every file a card names, and
    # none when no card names one. The date stands where a page is not a file.
    WikiPage.prefetch_document_attachments([page for card in cards for page in card["titles"]])
    for card in cards:
        card["titles"] = [
            {"page": page, "when": page.file_type_label or _when(page.updated_at)} for page in card["titles"]
        ]

    # Recently Updated follows the grid's guild rule: a page of a guild the sidebar does not list
    # (a hidden guild, to anyone but its admins and staff) stays off the home.
    recent = sorted(
        (
            page
            for page in pages
            if page.body_edited_at is not None
            and not page.guide_for
            and (page.guild_id is None or page.guild_id in listed)
        ),
        key=lambda page: page.updated_at,
        reverse=True,
    )[:HOME_RECENT_LIMIT]
    return {
        "wiki_guild_cards": cards,
        "wiki_quiet_guilds": [
            {
                "guild": guild,
                "label": guild.name.removesuffix(" Guild"),
                "url": reverse("hub_wiki_guild", args=[guild.slug]),
            }
            for guild in quiet
        ],
        "wiki_recent_rows": [
            {
                "page": page,
                "scope": page.guild.name if page.guild is not None else SPACE_WIDE_LABEL,
                "when": _when(page.updated_at),
            }
            for page in recent
        ],
    }


# --- The monthly digest ----------------------------------------------------------------


def previous_month_window(today: date | None = None) -> tuple[datetime, datetime]:
    """``(start, end)`` of last calendar month as aware datetimes in the project timezone.

    Computed from ``timezone.localdate()`` and not UTC: the job fires at 13:00 UTC, which
    is 06:00 in Portland, so "last month" has to mean last month *here*. A run at 23:30 PT
    on the last day of a month must not slip a day forward into the next one.
    """
    from dateutil.relativedelta import relativedelta

    local_today = today if today is not None else timezone.localdate()
    end_date = local_today.replace(day=1)
    start_date = end_date - relativedelta(months=1)
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(start_date, datetime.min.time()), tz)
    end = timezone.make_aware(datetime.combine(end_date, datetime.min.time()), tz)
    return start, end


def guild_digest_payload(guild: Guild, *, month_start: datetime, month_end: datetime) -> dict[str, Any] | None:
    """The one guild's digest content, or ``None`` when there is nothing to say.

    ``None`` means **do not send**. A guild with a quiet month gets no email at all rather
    than an email of three empty sections, which is the difference between a digest people
    open and a digest people filter.

    Args:
        guild: The guild whose leadership receives it.
        month_start: Inclusive start of the reporting window, project timezone.
        month_end: Exclusive end of the same window.

    Returns:
        The template context, or None when all three sections are empty.
    """
    live = WikiPage.objects.published().not_archived().for_guild(guild)
    new_pages = list(
        live.filter(created_at__gte=month_start, created_at__lt=month_end)
        .select_related("created_by")
        .order_by("-created_at")[:DIGEST_SECTION_LIMIT]
    )
    # needs_review() is a SUPERSET of "overdue": it ORs the per-kind interval cutoffs with
    # spec D's reported-page state. A reported page in a list whose only verb is "still
    # accurate" is the wrong answer to "somebody says this is wrong", and duplicates D's
    # own queue, so it is filtered back out here and on the panel alike.
    overdue_pages = list(
        live.needs_review()
        .filter(needs_review_since__isnull=True)
        .select_related("last_checked_by")
        # The freshness clock spelled out rather than ordering on needs_review()'s own
        # ``_freshness_at`` alias, which is invisible to the type checker.
        .order_by(Coalesce("last_checked_at", "verified_at", "created_at").asc())[:DIGEST_SECTION_LIMIT]
    )
    misses = WikiSearchMiss.objects.top_for_guild(guild, since=month_start, until=month_end, limit=MISS_DIGEST_LIMIT)
    if not (new_pages or overdue_pages or misses):
        return None

    guild_url = _absolute_url(reverse("hub_guild_detail", args=[guild.slug]))
    tab_url = f"{guild_url}?{urlencode({'tab': 'wiki'})}"
    new_url = _absolute_url(f"{reverse('hub_wiki_new')}?{urlencode({'guild': guild.slug})}")
    wanted_url = _absolute_url(f"{reverse('hub_wiki_wanted')}?{urlencode({'guild': guild.slug})}")
    return {
        "guild": guild,
        "guild_url": guild_url,
        "tab_url": tab_url,
        "new_url": new_url,
        "wanted_url": wanted_url,
        "wanted_open_count": WikiWantedPage.objects.for_guild(guild).open().count(),
        "new_pages": [
            {
                "title": page.title,
                "url": _absolute_url(page.get_absolute_url()),
                "author": page.created_by.staff_label if page.created_by is not None else "",
                "kind": page.get_kind_display(),
            }
            for page in new_pages
        ],
        "overdue": [
            {
                "title": page.title,
                # Lands on the page with "Still accurate" cued, rather than a mutating GET
                # in an email: a lead reading a monthly digest is already signed in, and a
                # one-click GET is a mail-client-prefetch hazard. One extra tap buys
                # correctness.
                "url": _absolute_url(f"{page.get_absolute_url()}?{urlencode({'confirm': '1'})}"),
                "last_checked": timezone.localtime(page.last_checked_at).strftime("%-d %b %Y")
                if page.last_checked_at is not None
                else "",
                "kind": page.get_kind_display(),
            }
            for page in overdue_pages
        ],
        "misses": [
            {
                "query": miss["query"],
                "people": miss["people"],
                "start_url": _absolute_url(
                    f"{reverse('hub_wiki_new')}?{urlencode({'guild': guild.slug, 'title': miss['query']})}"
                ),
            }
            for miss in misses
        ],
    }


def _plural(count: int, singular: str, plural: str) -> str:
    """``"1 page"`` / ``"3 pages"`` — written out, because "1 pages" is what leads notice."""
    return f"{count} {singular if count == 1 else plural}"


def digest_subject(guild: Guild, payload: dict[str, Any]) -> str:
    """The subject: the guild plus the single largest actionable count.

    Precedence is overdue, then failed searches, then new pages — most actionable first.
    There is no all-empty case, because :func:`guild_digest_payload` returns None and
    nothing is sent. No time of day appears, so subject and body cannot disagree about a
    timezone.
    """
    if payload["overdue"]:
        return f"{guild.name} wiki: {_plural(len(payload['overdue']), 'page needs', 'pages need')} a look"
    if payload["misses"]:
        return f"{guild.name} wiki: {_plural(len(payload['misses']), 'search', 'searches')} found nothing"
    return f"{guild.name} wiki: {_plural(len(payload['new_pages']), 'new page', 'new pages')}"


def digest_in_app_body(payload: dict[str, Any]) -> str:
    """The bell row's one plain sentence, mirroring the subject's precedence.

    A section with a zero count is omitted from the sentence rather than rendered as "0",
    and the sentence is never empty because an all-empty payload sends nothing at all.
    """
    parts: list[str] = []
    if payload["overdue"]:
        parts.append(_plural(len(payload["overdue"]), "page needs", "pages need") + " a look")
    if payload["misses"]:
        parts.append(_plural(len(payload["misses"]), "search", "searches") + " found nothing")
    if payload["new_pages"]:
        parts.append(_plural(len(payload["new_pages"]), "new page", "new pages") + " went up")
    if len(parts) == 1:
        return f"{parts[0]}."
    return f"{', '.join(parts[:-1])}, and {parts[-1]}."


def purge_old_search_misses() -> int:
    """Drop failed searches past their retention window. Runs on EVERY digest invocation.

    Riding the daily command rather than a second job row is what keeps the table bounded
    without another cron, another dashboard entry, and another thing to forget.
    """
    return WikiSearchMiss.objects.purge_before(timezone.now() - timedelta(days=MISS_RETENTION_DAYS))
