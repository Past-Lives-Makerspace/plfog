"""The no login unsubscribe page a guild email to a mailing list guest links to (#1763).

The token signs the guild and the address the email went to together
(:func:`core.email_prefs.read_guild_list_token`). A GET or HEAD only shows an Unsubscribe button, so a
mail scanner that opens links unsubscribes nobody; a POST records a
:class:`~membership.models.GuildMailingListOptOut` and says so in one sentence. The POST is also the one
click unsubscribe mail clients send from the ``List-Unsubscribe`` header (RFC 8058), which carries no
CSRF token: the signed token is the authority, and all it can do is take that one address off that one
guild's list. A link this site did not sign, or one naming a guild no longer here, is a 404.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.http import Http404
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.email_prefs import read_guild_list_token
from membership.models import Guild, GuildMailingListOptOut

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def guild_mailing_list_unsubscribe(request: HttpRequest, token: str) -> HttpResponse:
    """Show the Unsubscribe button, or record the opt out on a POST."""
    payload = read_guild_list_token(token)
    guild = Guild.objects.filter(pk=payload[0]).first() if payload is not None else None
    if payload is None or guild is None:
        raise Http404("This link is not valid.")
    unsubscribed = request.method == "POST"
    if unsubscribed:
        GuildMailingListOptOut.objects.record(guild=guild, email=payload[1])
    return render(
        request,
        "hub/guild_mailing_list_unsubscribe.html",
        {"guild_name": guild.name, "unsubscribed": unsubscribed},
    )
