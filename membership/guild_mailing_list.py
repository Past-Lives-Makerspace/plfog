"""A guild mailing list guest unsubscribing (#1763), and the notice that tells the guild's staff.

A guild email to a guest (an address on the guild's mailing list with no account) ends with an
unsubscribe line (:func:`core.email_prefs.finalize_guild_list_link`). Pressing it records a
:class:`~membership.models.GuildMailingListOptOut`, which enqueues :func:`notify_unsubscribed` once it
commits: ``guild.mailing_list_unsubscribed`` gives the guild's lead and staff
(``Recipients.GUILD_LEADERSHIP``) a bell notice and an email, each with its own switch in Notification
settings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.tasks import task
from django.urls import reverse

if TYPE_CHECKING:
    from membership.models import GuildMailingListOptOut


def list_path(guild_pk: int) -> str:
    """The guild's mailing list card in Guild Settings: where the bell and the email land."""
    return f"{reverse('hub_guild_edit', args=[guild_pk])}?tab=announcements#mailing-list"


def subject(opt_out: GuildMailingListOptOut) -> str:
    return f"{opt_out.email} unsubscribed from the {opt_out.guild.name} mailing list"


def email_context(opt_out: GuildMailingListOptOut) -> dict[str, Any]:
    """What ``membership/emails/guild_mailing_list_unsubscribed.{txt,html}`` reads."""
    return {
        "headline": "Someone left your mailing list",
        "email": opt_out.email,
        "guild_name": opt_out.guild.name,
        "list_url": f"{settings.MEMBER_BASE_URL.rstrip('/')}{list_path(opt_out.guild_id)}",
    }


@task
def notify_unsubscribed(opt_out_id: int) -> None:
    """``guild.mailing_list_unsubscribed``: one bell notice and one email to the guild's lead and staff.

    Safe to run twice: the period is the opt out's own, so the delivery ledger drops a second send. An
    opt out deleted before this runs sends nothing.
    """
    from core.events.registry import GUILD_MAILING_LIST_UNSUBSCRIBED
    from core.events.senders import emit_with_email_shell
    from membership.models import GuildMailingListOptOut

    opt_out = GuildMailingListOptOut.objects.select_related("guild").filter(pk=opt_out_id).first()
    if opt_out is None:
        return
    emit_with_email_shell(
        GUILD_MAILING_LIST_UNSUBSCRIBED,
        target=opt_out.guild,
        context={"guild": opt_out.guild},
        subject=subject(opt_out),
        text_template="membership/emails/guild_mailing_list_unsubscribed.txt",
        html_template="membership/emails/guild_mailing_list_unsubscribed.html",
        template_context=email_context(opt_out),
        in_app_title=subject(opt_out),
        in_app_body="They won't get your guild's emails, and the list won't take the address back.",
        url=list_path(opt_out.guild_id),
        period=f"guild_list_opt_out:{opt_out.pk}",
        log_activity=False,
    )
