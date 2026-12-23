"""A month's class newsletter, built from the month's classes and kept in step with them (Morlock, 2026-12-05).

"When someone posts a class, I want it to automatically end up ... ready for the monthly newsletter."
``build`` draws the month as pictures (``social.render.newsletter``) from the same classes the catalog lists
(``class_posts.catalog_entries``), saves the pictures to the public media storage and keeps the email's
HTML on the month's :class:`~social.models.Newsletter`. It runs after every change to a class in the
month (``social.tasks.refresh_class_posts``) and stops once the newsletter is sent.

Mailchimp is reached only from the team's Newsletter tab: ``send_test`` puts the current email in a
Mailchimp draft and sends it to the person asking; ``send`` sends that draft to the whole list, and
refuses unless a test went out of exactly what would be sent.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import io
from typing import TYPE_CHECKING

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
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
    """Draw or redraw the month's newsletter from its classes; a sent one is left alone. Returns what happened."""
    from django.urls import reverse

    from social.models import Newsletter

    month_start = datetime.date(year, month, 1)
    letter, _ = Newsletter.objects.get_or_create(month=month_start)
    if letter.status == Newsletter.Status.SENT:
        return "sent already"
    chapters = chapters_for(year, month)
    if not chapters:
        if letter.html:
            letter.html, letter.class_count, letter.built_at = "", 0, timezone.now()
            letter.save(update_fields=["html", "class_count", "built_at"])
            return "emptied"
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
    letter.save(update_fields=["html", "class_count", "built_at"])
    return "built"


def _draft(letter: Newsletter) -> str:
    """Write the current email into the month's Mailchimp draft; its campaign id."""
    from core.integrations.mailchimp import CampaignDraft, MailchimpClient, save_campaign_draft

    client = MailchimpClient.from_site_config()
    if not client.enabled:
        raise NewsletterError("Mailchimp isn't set up in Site Settings yet.")
    month_name = f"{letter.month:%B}"
    draft = CampaignDraft(
        subject=f"{month_name} Class Catalog",
        preview_text=f"What's being taught at Past Lives in {month_name}.",
        title=f"{letter.month:%B %Y} class catalog",
        from_name=FROM_NAME,
        reply_to=REPLY_TO,
        html=letter.html,
    )
    campaign_id = save_campaign_draft(client, draft, letter.mailchimp_campaign_id)
    if not campaign_id:
        raise NewsletterError("Mailchimp didn't take the draft. Try again in a minute.")
    return campaign_id


def send_test(letter: Newsletter, member: Member) -> None:
    """Send the current email as a test to ``member`` only, and remember what was tested."""
    from core.integrations.mailchimp import MailchimpClient, send_campaign_test

    if letter.status == letter.Status.SENT:
        raise NewsletterError("This newsletter has already gone out.")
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


def send(letter: Newsletter, member: Member) -> None:
    """Send the tested email to the whole list. Refused unless a test went out of exactly this email."""
    from core.integrations.mailchimp import MailchimpClient, send_campaign

    if letter.status == letter.Status.SENT:
        raise NewsletterError("This newsletter has already gone out.")
    if not letter.tested_as_built:
        raise NewsletterError("Send yourself a test of this version first, and read it on your phone.")
    letter.mailchimp_campaign_id = _draft(letter)  # the draft holds exactly what was tested
    if not send_campaign(MailchimpClient.from_site_config(), letter.mailchimp_campaign_id):
        raise NewsletterError("Mailchimp didn't send it. Nothing went out; try again in a minute.")
    letter.status, letter.sent_at, letter.sent_by = letter.Status.SENT, timezone.now(), member
    letter.save(update_fields=["mailchimp_campaign_id", "status", "sent_at", "sent_by"])
