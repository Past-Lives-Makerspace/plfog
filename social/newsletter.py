"""A month's class newsletter, built from the month's classes (Morlock, 2026-12-05).

"When someone posts a class, I want it to automatically end up ... ready for the monthly newsletter."
``build`` draws the month as pictures (``social.render.newsletter``) from the same classes the catalog lists
(``class_posts.catalog_entries``), saves the pictures to the public media storage and keeps the email's
HTML on the month's :class:`~social.models.Newsletter`. It runs in the background when someone presses Build
on the Newsletter tab (``social.month_builds``, #1865) and stops once the newsletter is sent.

Mailchimp is reached only from the team's Newsletter tab: ``send_test`` puts the current email in a
Mailchimp draft and sends it to the person asking; ``send`` sends that draft to the whole list, and
refuses unless a test went out of exactly what would be sent.

The list gets one copy (#1867). ``send`` marks the newsletter Sending under a row lock before it asks Mailchimp
for anything, so a second press finds it taken. Without a clear yes it reads the campaign's status there before
it says a word, and ``check`` reads it again later. One campaign carries a newsletter from its first test on: a
new one is made only when Mailchimp says the old one was deleted, never when it might have gone out.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import io
from typing import TYPE_CHECKING, cast

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from PIL import Image

from social.render import newsletter as render

if TYPE_CHECKING:
    from membership.models import Member
    from social.models import Newsletter

NAVY = "#16223a"
CREAM = "#F4EEE2"
MUTED = "#6b5d44"
FROM_NAME = "Past Lives"
REPLY_TO = "classes@pastlives.space"

#: How long after Send was pressed a campaign Mailchimp still calls a draft may yet be going out: the press may be
#: under way, or Mailchimp still working through one it was slow to answer.
SEND_SETTLES_AFTER = datetime.timedelta(minutes=5)


class NewsletterError(ValueError):
    """A newsletter action that cannot happen now; the message says why, in the team's words."""


def _utm(url: str, month: datetime.date) -> str:
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}utm_source=newsletter&utm_medium=email&utm_campaign={month:%b}-catalog".lower()


def _photo(post: object) -> Image.Image | None:
    """The class's best square, or None for a class saved without a photo (it shows without one)."""
    try:
        photo: Image.Image = post.slides().photo  # type: ignore[attr-defined]
        return photo
    except (ValueError, FileNotFoundError, OSError):
        return None


def chapters_for(year: int, month: int) -> list[tuple[str, list[render.NewsletterClass]]]:
    """The month's classes, each under its guild, the guilds in the order their first class runs."""
    from social.class_posts import catalog_entries, note_text, when_line

    month_start = datetime.date(year, month, 1)
    chapters: dict[str, list[render.NewsletterClass]] = {}
    for post, guild, lead in catalog_entries(year, month):
        chapter = lead.category.guild.name if getattr(lead.category, "guild", None) else guild  # type: ignore[attr-defined]
        seats = post.open_seats
        chapters.setdefault(chapter or "Classes", []).append(
            render.NewsletterClass(
                title=post.title,
                guild=guild,
                first_date=f"{post.first_starts_on:%b} {post.first_starts_on.day}",
                photo=_photo(post),
                when=when_line(post.runs),
                who=post.who,
                price=post.cost,
                about=note_text(post.about),
                link=_utm(lead.public_url, month_start),  # type: ignore[attr-defined]
                seats_note=f"Only {seats} seat{'s' if seats != 1 else ''} left"
                if seats is not None and 0 < seats <= 2
                else "",
            )
        )
    return list(chapters.items())


def any_time_for(year: int, month: int) -> list[render.AnyTimeClass]:
    """The month's Book any time section: public flexible classes bookable in it, past-month titles left out."""
    from social.class_posts import flexible_entries

    month_start = datetime.date(year, month, 1)
    entries, _skipped = flexible_entries(year, month)
    return [
        render.AnyTimeClass(title=e.title, who=e.who, price=e.cost, link=_utm(e.offering.public_url, month_start))
        for e in entries
    ]


def _save_piece(piece: render.Piece, month: datetime.date, number: int) -> str:
    """Save one picture under its content's fingerprint, so a changed picture never reuses an old URL."""
    buffer = io.BytesIO()
    piece.image.convert("RGB").save(buffer, "JPEG", quality=80, optimize=True)
    body = buffer.getvalue()
    name = f"social/newsletters/{month:%Y-%m}/{number:02d}-{hashlib.sha256(body).hexdigest()[:10]}.jpg"
    if not default_storage.exists(name):
        name = default_storage.save(name, ContentFile(body))
    return default_storage.url(name)


def email_html(month_name: str, rows: list[list[tuple[str, render.Piece]]], backdrop_url: str) -> str:
    """The email: the paisley around a 480px column of pictures, then the real-text unsubscribe line.

    ``rows`` pairs each piece with its saved URL. Phones lose the paisley (it only showed as a strip); the
    unsubscribe line sits on solid cream so dark mode cannot hide it; ``color-scheme: light only`` keeps
    Apple Mail from recolouring anything.
    """
    e = html.escape

    def piece(url: str, p: render.Piece) -> str:
        img = (
            f'<img src="{e(url)}" width="{round(p.css_width)}" alt="{e(p.alt)}" '
            f'style="display:block;width:100%;max-width:{round(p.css_width)}px;height:auto;border:0">'
        )
        return f'<a href="{e(p.link)}" target="_blank" style="display:block">{img}</a>' if p.link else img

    def line(row: list[tuple[str, render.Piece]]) -> str:
        if len(row) == 1:
            return f'<tr><td style="padding:0;line-height:0;font-size:0">{piece(*row[0])}</td></tr>'
        cells = "".join(
            f'<td width="{p.css_width / render.COLUMN * 100:.3f}%" style="padding:0;line-height:0;font-size:0" valign="top">{piece(u, p)}</td>'
            for u, p in row
        )
        return (
            '<tr><td style="padding:0;line-height:0;font-size:0"><table width="100%" border="0" cellpadding="0" '
            f'cellspacing="0" role="presentation" style="table-layout:fixed"><tr>{cells}</tr></table></td></tr>'
        )

    footer = (
        f'<tr><td bgcolor="{CREAM}" style="background:{CREAM};padding:14px 20px 22px;text-align:center;'
        f'font-family:Georgia,serif;font-size:13px;line-height:1.5;color:{MUTED}">'
        f'<a href="*|UNSUB|*" style="color:{MUTED}">Unsubscribe</a> · '
        f'<a href="*|UPDATE_PROFILE|*" style="color:{MUTED}">Update your preferences</a></td></tr>'
    )
    w = render.COLUMN
    return (
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<meta name="color-scheme" content="light only"><meta name="supported-color-schemes" content="light only">'
        "<style>@media only screen and (max-width:520px){.m-outer{padding:0!important}"
        f".m-backdrop{{background:{CREAM}!important;background-image:none!important}}}}</style>"
        f"<title>{e(month_name)} Class Catalog</title></head>"
        f'<body style="margin:0;padding:0;background:{NAVY}">'
        f'<table class="m-backdrop" width="100%" border="0" cellpadding="0" cellspacing="0" role="presentation" '
        f'bgcolor="{NAVY}" background="{e(backdrop_url)}" style="background:{NAVY} url(\'{e(backdrop_url)}\') repeat 0 0;'
        f'background-size:230px auto"><tr><td class="m-outer" align="center" style="padding:24px 0">'
        f'<table width="{w}" border="0" cellpadding="0" cellspacing="0" role="presentation" style="width:100%;max-width:{w}px">'
        + "".join(line(r) for r in rows)
        + footer
        + "</table></td></tr></table></body></html>"
    )


def _backdrop_url() -> str:
    """The paisley behind the page: "Navy Blue Paisley Silk Brocade Fabric" by Scott Moore, Bellevue Fine Art
    (flickr.com/photos/panacheart/5611531492; free for commercial use, not to be reshared as a texture),
    cut to its weave's repeat so it tiles with no join."""
    from social.render.slides import ASSETS

    name = "social/newsletters/backdrop-paisley.jpg"
    if not default_storage.exists(name):
        name = default_storage.save(name, ContentFile((ASSETS / "newsletter-paisley.jpg").read_bytes()))
    return default_storage.url(name)


def build(year: int, month: int) -> str:
    """Draw or redraw the month's newsletter from its classes; one sent or being sent is left alone. Returns what
    happened."""
    from django.urls import reverse

    from social.models import Newsletter

    month_start = datetime.date(year, month, 1)
    letter, _ = Newsletter.objects.get_or_create(month=month_start)
    if letter.status == Newsletter.Status.SENT:
        return "sent already"
    if letter.status == Newsletter.Status.SENDING:
        return "being sent now"
    chapters = chapters_for(year, month)
    if not chapters:
        if letter.html:
            letter.html, letter.class_count, letter.built_at = "", 0, timezone.now()
            return "emptied" if _keep(letter) else "sent meanwhile"
        return "nothing to do"
    from classes.emails import _absolute_url

    catalog_url = _utm(_absolute_url(reverse("classes:public_list")), month_start)
    saved: list[list[tuple[str, render.Piece]]] = []

    def keep(row: list[render.Piece]) -> None:
        """Save a row's pictures the moment they are drawn and let go of their pixels (bugs/2026-12-23-newsletter-held-every-picture)."""
        saved_row: list[tuple[str, render.Piece]] = []
        for piece in row:
            saved_row.append((_save_piece(piece, month_start, sum(map(len, saved)) + len(saved_row) + 1), piece))
            piece.release()
        saved.append(saved_row)

    render.sections(month_start.strftime("%B"), chapters, catalog_url, any_time_for(year, month), sink=keep)
    letter.html = email_html(month_start.strftime("%B"), saved, _backdrop_url())
    letter.class_count = sum(len(cs) for _g, cs in chapters)
    letter.built_at = timezone.now()
    return "built" if _keep(letter) else "sent meanwhile"


def _keep(letter: Newsletter) -> bool:
    """Save what a build drew, unless Send was pressed while it drew: the email that went out stays."""
    drafts = type(letter).objects.filter(pk=letter.pk, status=letter.Status.DRAFT)
    return bool(drafts.update(html=letter.html, class_count=letter.class_count, built_at=letter.built_at))


def _draft(letter: Newsletter) -> str:
    """Write the current email into the month's Mailchimp draft; its campaign id.

    Raises:
        NewsletterError: Mailchimp is not set up, did not take it, or can't say whether the campaign it has is
            still a draft. One that already went out marks the newsletter sent.
    """
    from core.integrations.mailchimp import (
        CampaignDraft,
        CampaignState,
        MailchimpClient,
        campaign_state,
        save_campaign_draft,
    )

    client = MailchimpClient.from_site_config()
    if not client.enabled:
        raise NewsletterError("Mailchimp isn't set up in Site Settings yet.")
    existing = letter.mailchimp_campaign_id
    if existing:
        state = campaign_state(client, existing)
        if state == CampaignState.OUT:
            _mark_sent(letter)
            raise NewsletterError("Mailchimp says this newsletter already went out, so it's marked sent.")
        if state == CampaignState.UNKNOWN:
            raise NewsletterError("Mailchimp isn't answering right now, so nothing was sent. Try again in a minute.")
        if state == CampaignState.GONE:
            existing = ""
    month_name = f"{letter.month:%B}"
    draft = CampaignDraft(
        subject=f"{month_name} Class Catalog",
        preview_text=f"What's being taught at Past Lives in {month_name}.",
        title=f"{letter.month:%B %Y} class catalog",
        from_name=FROM_NAME,
        reply_to=REPLY_TO,
        html=letter.html,
    )
    campaign_id = save_campaign_draft(client, draft, existing)
    if not campaign_id:
        raise NewsletterError("Mailchimp didn't take the draft. Try again in a minute.")
    return campaign_id


def send_test(letter: Newsletter, member: Member) -> None:
    """Send the current email as a test to ``member`` only, and remember what was tested."""
    from core.integrations.mailchimp import MailchimpClient, send_campaign_test

    _refuse_unless_draft(letter)
    if not letter.html:
        raise NewsletterError("There are no classes in this month yet.")
    email = member.user.email if member.user is not None else ""
    if not email:
        raise NewsletterError("Your account has no email address to send the test to.")
    letter.mailchimp_campaign_id = _draft(letter)
    if not send_campaign_test(MailchimpClient.from_site_config(), letter.mailchimp_campaign_id, [email]):
        raise NewsletterError("Mailchimp didn't send the test. Try again in a minute.")
    letter.tested_hash, letter.tested_at, letter.tested_by = letter.html_hash, timezone.now(), member
    letter.save(update_fields=["mailchimp_campaign_id", "tested_hash", "tested_at", "tested_by"])


def _refuse_unless_draft(letter: Newsletter) -> None:
    """Raise :class:`NewsletterError` when it went out already or is being sent."""
    if letter.status == letter.Status.SENT:
        raise NewsletterError("This newsletter has already gone out.")
    if letter.status == letter.Status.SENDING:
        raise NewsletterError("This newsletter is already being sent.")


def _mark_sent(letter: Newsletter) -> None:
    """Record that it went out: at the time Send was pressed when it was from here, else now."""
    letter.status, letter.sent_at = letter.Status.SENT, letter.sent_at or timezone.now()
    letter.save(update_fields=["status", "sent_at"])


def _back_to_draft(letter: Newsletter) -> None:
    """Undo the claim :func:`send` made: nothing went out."""
    letter.status, letter.sent_at, letter.sent_by = letter.Status.DRAFT, None, None
    letter.save(update_fields=["status", "sent_at", "sent_by"])


def send(letter: Newsletter, member: Member) -> None:
    """Send the tested email to the whole list. Refused unless a test went out of exactly this email.

    Raises:
        NewsletterError: It was not sent, or Mailchimp has not confirmed it yet; the message says which.
    """
    from core.integrations.mailchimp import MailchimpClient, send_campaign

    # Claimed and committed before Mailchimp is asked, so no lock waits on the network and a second press is refused.
    with transaction.atomic():
        letter.refresh_from_db(from_queryset=type(letter).objects.select_for_update())
        _refuse_unless_draft(letter)
        if not letter.tested_as_built:
            raise NewsletterError("Send yourself a test of this version first, and read it on your phone.")
        letter.status, letter.sent_at, letter.sent_by = letter.Status.SENDING, timezone.now(), member
        letter.save(update_fields=["status", "sent_at", "sent_by"])
    try:
        letter.mailchimp_campaign_id = _draft(letter)  # the draft holds exactly what was tested
        letter.save(update_fields=["mailchimp_campaign_id"])
    except NewsletterError:
        if letter.status == letter.Status.SENDING:  # not found sent already: Mailchimp was never asked to send
            _back_to_draft(letter)
        raise
    answer = send_campaign(MailchimpClient.from_site_config(), letter.mailchimp_campaign_id)
    if answer:
        _mark_sent(letter)
    else:
        _settle(letter, refused=answer is False)


def check(letter: Newsletter) -> None:
    """Ask Mailchimp again about a newsletter left Sending, and record what it says.

    Raises:
        NewsletterError: Nothing is being sent, nothing went out, or Mailchimp still can't say.
    """
    if letter.status != letter.Status.SENDING:
        raise NewsletterError("This newsletter isn't being sent right now.")
    _settle(letter, refused=False)


def _settle(letter: Newsletter, *, refused: bool) -> None:
    """Read the campaign's real status and record it: sent, back to Draft, or still Sending.

    Args:
        letter: The newsletter, Sending.
        refused: Mailchimp said no to this send, so a campaign still in draft is settled at once. Otherwise it is
            settled only :data:`SEND_SETTLES_AFTER` the press.

    Raises:
        NewsletterError: Nothing went out, or there is no knowing yet.
    """
    from core.integrations.mailchimp import CampaignState, MailchimpClient, campaign_state

    state = campaign_state(MailchimpClient.from_site_config(), letter.mailchimp_campaign_id)
    if state == CampaignState.OUT:
        _mark_sent(letter)
        return
    pressed_at = cast("datetime.datetime", letter.sent_at)  # set by the claim that made it Sending
    if state == CampaignState.DRAFT and (refused or timezone.now() - pressed_at > SEND_SETTLES_AFTER):
        _back_to_draft(letter)
        raise NewsletterError("Mailchimp didn't send it. Nothing went out; try again in a minute.")
    raise NewsletterError(
        "Mailchimp hasn't confirmed it yet, so it may be on its way. Wait a few minutes, then press Check with Mailchimp."
    )
