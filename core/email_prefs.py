"""No-login access to a member's notification preferences from an email link.

Every email footer carries a "manage your email preferences or unsubscribe" link
pointing at ``/settings/?tab=notifications``. So a member can act on it straight from
their inbox, the link also carries a signed, per-recipient token that authorizes
editing *only* that one page without signing in. Every other settings surface still
requires a real login.

The link is built once per email (a placeholder in the footer template), then
:func:`finalize_manage_prefs_link` swaps in the recipient's own token at send time,
in ``core.email.send`` — the one place that knows who each message is going to.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings
from django.core import signing

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

# Salt scoping the signature to this feature (a token signed here can't be replayed
# against another ``signing`` consumer).
_SALT = "email-notification-prefs"

# Baked into the rendered footer at template time; ``core.email.send`` replaces it with
# the recipient's real token (or "" when the recipient is not a known member) right
# before the message is handed to the mail backend.
PREFS_TOKEN_PLACEHOLDER = "__PL_PREFS_TOKEN__"


def make_prefs_token(user: AbstractBaseUser) -> str:
    """A signed token authorizing notification-preference edits for ``user``."""
    return signing.dumps(user.pk, salt=_SALT)


def read_prefs_token(token: str) -> AbstractBaseUser | None:
    """Resolve a prefs token to its user, or ``None`` if missing or invalid.

    No ``max_age``: an unsubscribe link must keep working however long the email sits
    in an inbox. The token grants access to the notification matrix only, so a
    non-expiring link is an acceptable trade for that narrow scope.
    """
    if not token:
        return None
    from django.contrib.auth import get_user_model

    try:
        user_pk = signing.loads(token, salt=_SALT)
    except signing.BadSignature:
        return None
    return get_user_model().objects.filter(pk=user_pk).first()


def user_for_email(email: str) -> AbstractBaseUser | None:
    """The user who owns ``email`` (a verified alias or the direct address), or ``None``."""
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    address = EmailAddress.objects.filter(email__iexact=email).select_related("user").first()
    if address is not None:
        return address.user
    return get_user_model().objects.filter(email__iexact=email).first()


def finalize_manage_prefs_link(text_body: str, html_body: str | None, recipients: list[str]) -> tuple[str, str | None]:
    """Swap the footer's token placeholder for the recipient's real token.

    Only a single, known-member recipient gets a token. A multi-recipient send or a
    non-member address gets an empty token, so the link degrades to the plain settings
    page that asks them to sign in. A no-op (returns the bodies unchanged) when the
    placeholder is absent, so it never touches free-text or third-party templates.
    """
    has_text = PREFS_TOKEN_PLACEHOLDER in text_body
    has_html = html_body is not None and PREFS_TOKEN_PLACEHOLDER in html_body
    if not has_text and not has_html:
        return text_body, html_body

    token = ""
    if len(recipients) == 1:
        user = user_for_email(recipients[0])
        if user is not None:
            token = make_prefs_token(user)

    if has_text:
        text_body = text_body.replace(PREFS_TOKEN_PLACEHOLDER, token)
    if has_html and html_body is not None:
        html_body = html_body.replace(PREFS_TOKEN_PLACEHOLDER, token)
    return text_body, html_body


# The past students stop link (#1042): an instructor's email to everyone who took their classes
# links to a no login page that stops that instructor's emails to the address it went to. The
# token signs the instructor and the address together. Which instructor is never read from the
# email's text: the send names it in a :class:`StopLink`, whose placeholder is random per message
# and carries no pk, and ``core.email.send`` fills only that placeholder, for only that instructor.
# Anything an author types into the message renders as typed and is never signed.
_STOP_SALT = "past-students-stop"


@dataclass(frozen=True)
class StopLink:
    """What an email's stop link stops, and where each recipient's token goes.

    Either one instructor's past students emails (#1042, :meth:`for_instructor`) or one event's
    email row on the settings page (#1778, :meth:`for_event`): exactly one of ``instructor_pk``
    and ``event_key`` is set. Built once per message; the message carries it to every send.
    """

    placeholder: str
    instructor_pk: int | None = None
    event_key: str = ""

    @classmethod
    def for_instructor(cls, instructor_pk: int) -> StopLink:
        """A stop link for ``instructor_pk`` with a fresh placeholder no author can guess."""
        return cls(instructor_pk=instructor_pk, placeholder=_fresh_placeholder())

    @classmethod
    def for_event(cls, event_key: str) -> StopLink:
        """A stop link that turns off ``event_key``'s email for the recipient, with a fresh placeholder.

        Raises:
            KeyError: ``event_key`` is not a registered event.
        """
        from core.events.registry import get_event

        get_event(event_key)
        return cls(event_key=event_key, placeholder=_fresh_placeholder())

    @property
    def url(self) -> str:
        """The stop page URL with the placeholder where each recipient's token goes."""
        return self.url_for(self.placeholder)

    def token(self, email: str) -> str:
        """The signed token for one recipient address."""
        if self.instructor_pk is not None:
            return make_stop_token(self.instructor_pk, email)
        return make_event_stop_token(self.event_key, email)

    def url_for(self, token: str) -> str:
        """The stop page URL for ``token``: the past students page, or the event email one."""
        return stop_url(token) if self.instructor_pk is not None else event_stop_url(token)


def _fresh_placeholder() -> str:
    """A placeholder random per message, so nothing an author types can be signed."""
    return f"__PL_STOP_{secrets.token_hex(16)}__"


def make_stop_token(instructor_pk: int, email: str) -> str:
    """A signed token naming one instructor and one address (lowercased) for the stop page."""
    return signing.dumps([instructor_pk, email.strip().lower()], salt=_STOP_SALT)


def read_stop_token(token: str) -> tuple[int, str] | None:
    """The ``(instructor pk, address)`` a stop token names, or ``None`` when this site did not sign it.

    No ``max_age``, as with the prefs token: the link must keep working however long the email
    sits in an inbox, and it can only stop one instructor's emails to the address it names.
    """
    try:
        payload = signing.loads(token, salt=_STOP_SALT)
    except signing.BadSignature:
        return None
    if not (isinstance(payload, list) and len(payload) == 2):
        return None
    instructor_pk, email = payload
    if not isinstance(instructor_pk, int) or not isinstance(email, str) or not email:
        return None
    return instructor_pk, email


def stop_url(token: str) -> str:
    """The absolute stop page URL for ``token``, on the members site."""
    from django.urls import reverse

    return settings.MEMBER_BASE_URL.rstrip("/") + reverse("classes:stop_past_student_emails", args=[token])


def finalize_stop_link(
    text_body: str, html_body: str | None, recipients: list[str], stop_link: StopLink | None
) -> tuple[str, str | None, str]:
    """Fill ``stop_link``'s placeholder with a token of what it stops and the one recipient's address.

    Returns the bodies and the stop URL for the ``List-Unsubscribe`` header, ``""`` with no stop
    link. Without a ``stop_link`` the bodies are returned untouched, whatever they contain. A send
    to several addresses at once gets an empty token (its link is refused) and no header.
    """
    if stop_link is None:
        return text_body, html_body, ""
    token = stop_link.token(recipients[0]) if len(recipients) == 1 else ""
    text_body = text_body.replace(stop_link.placeholder, token)
    if html_body is not None:
        html_body = html_body.replace(stop_link.placeholder, token)
    return text_body, html_body, stop_link.url_for(token) if token else ""


# The event email stop link (#1778): the Monthly Update ends with a link that turns off its own row
# on the settings page for the address it went to, with no sign in, and the same link rides the one
# click ``List-Unsubscribe`` headers. The token signs the event key and the address together.
_EVENT_STOP_SALT = "event-email-stop"


def make_event_stop_token(event_key: str, email: str) -> str:
    """A signed token naming one event key and one address (lowercased) for the event stop page."""
    return signing.dumps([event_key, email.strip().lower()], salt=_EVENT_STOP_SALT)


def read_event_stop_token(token: str) -> tuple[str, str] | None:
    """The ``(event key, address)`` an event stop token names, or ``None`` when this site did not sign it.

    No ``max_age``, as with the other stop tokens: all it can do is turn off one event's email for
    the account that owns the address.
    """
    try:
        payload = signing.loads(token, salt=_EVENT_STOP_SALT)
    except signing.BadSignature:
        return None
    if not (isinstance(payload, list) and len(payload) == 2):
        return None
    event_key, email = payload
    if not isinstance(event_key, str) or not event_key or not isinstance(email, str) or not email:
        return None
    return event_key, email


def event_stop_url(token: str) -> str:
    """The absolute event stop page URL for ``token``, on the members site."""
    from django.urls import reverse

    return settings.MEMBER_BASE_URL.rstrip("/") + reverse("hub_email_stop", args=[token])


# The guild mailing list unsubscribe link (#1763): a guild email to a guest (an address on the guild's
# mailing list with no account) ends with "You're on the <Guild> mailing list. Unsubscribe" in place of
# the footer's account sentence, linking to a no login page signed for that guild and that address.
# The send names the guild in a :class:`GuildListLink` and only the guest fan out passes one, so a
# guild member's copy of the same email keeps the account footer.
_GUILD_LIST_SALT = "guild-mailing-list-unsubscribe"

# The footer's "why you got this" sentence, wrapped in ``_footer.html`` so a guest's copy can swap it.
_FOOTER_WHY = re.compile(r"<span data-pl-footer-why>.*?</span>", re.DOTALL)
# The text footer's preferences line, which sends a guest to a sign in page they cannot pass.
_TEXT_PREFS_LINE = re.compile(r"^Manage your email preferences or unsubscribe: .*$\n?", re.MULTILINE)


@dataclass(frozen=True)
class GuildListLink:
    """Which guild's mailing list a guest's email unsubscribes them from.

    Attributes:
        guild_pk: The guild whose mailing list the address is on.
        guild_name: Its name, as the unsubscribe line shows it.
    """

    guild_pk: int
    guild_name: str


def make_guild_list_token(guild_pk: int, email: str) -> str:
    """A signed token naming one guild and one address (lowercased) for the unsubscribe page."""
    return signing.dumps([guild_pk, email.strip().lower()], salt=_GUILD_LIST_SALT)


def read_guild_list_token(token: str) -> tuple[int, str] | None:
    """The ``(guild pk, address)`` an unsubscribe token names, or ``None`` when this site did not sign it.

    No ``max_age``, as with the stop token: the link must keep working however long the email sits in
    an inbox, and all it can do is take that one address off that one guild's list.
    """
    try:
        payload = signing.loads(token, salt=_GUILD_LIST_SALT)
    except signing.BadSignature:
        return None
    if not (isinstance(payload, list) and len(payload) == 2):
        return None
    guild_pk, email = payload
    if not isinstance(guild_pk, int) or not isinstance(email, str) or not email:
        return None
    return guild_pk, email


def guild_list_url(token: str) -> str:
    """The absolute unsubscribe page URL for ``token``, on the members site."""
    from django.urls import reverse

    return settings.MEMBER_BASE_URL.rstrip("/") + reverse("hub_guild_mailing_list_unsubscribe", args=[token])


def guild_list_lines(guild_name: str, url: str) -> tuple[str, str]:
    """The ``(html, text)`` unsubscribe line a guest's guild email carries in its footer."""
    from django.utils.html import escape

    html = (
        f"<span data-guild-list-unsubscribe>You're on the {escape(guild_name)} mailing list.<br>"
        f'<a href="{escape(url)}" style="color:#092E4C; text-decoration:underline;">Unsubscribe</a></span>'
    )
    return html, f"You're on the {guild_name} mailing list. Unsubscribe: {url}"


def finalize_guild_list_link(
    text_body: str, html_body: str | None, recipients: list[str], link: GuildListLink | None
) -> tuple[str, str | None, str]:
    """Give a guest's guild email its own unsubscribe line in place of the account footer.

    Returns the bodies and the unsubscribe URL for the ``List-Unsubscribe`` header, ``""`` when
    nothing changed. Without a ``link``, or on a send to several addresses at once, the bodies are
    returned untouched. The HTML footer's "why you got this" sentence is replaced; a body with no such
    footer gets the line at its end. The text part loses its preferences line and ends with the
    unsubscribe line.
    """
    if link is None or len(recipients) != 1:
        return text_body, html_body, ""
    url = guild_list_url(make_guild_list_token(link.guild_pk, recipients[0]))
    line_html, line_text = guild_list_lines(link.guild_name, url)
    if html_body is not None:
        if _FOOTER_WHY.search(html_body):
            html_body = _FOOTER_WHY.sub(lambda _match: line_html, html_body, count=1)
        else:
            paragraph = f'<p style="font-size:11px; color:#5B6B77;">{line_html}</p>'
            index = html_body.rfind("</body>")
            html_body = html_body + paragraph if index == -1 else html_body[:index] + paragraph + html_body[index:]
    text_body = f"{_TEXT_PREFS_LINE.sub('', text_body).rstrip()}\n\n{line_text}"
    return text_body, html_body, url
