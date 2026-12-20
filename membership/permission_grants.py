"""Telling a member about a permission someone else turned on for them (#1163).

Each grant method (:meth:`Member.sync_admin_capabilities`, :meth:`Member.grant_instructor`,
:meth:`Member.apply_admin_role`, :meth:`Guild.set_class_reviewer`) works out what it newly
turned on and hands that to :func:`record`, which enqueues one :func:`send_permission_granted`
task per permission after the save commits. Each task rings the bell and sends one email about
its permission: what it lets them do, how, and a button per page, worded from
:attr:`AdminCapability.GUIDES`. A permission with a Get Set Up card (#1167,
:mod:`membership.permission_setup`) sends the card's step names and one Get Set Up button instead,
so the email cannot drift from the page. A save that turns on two sends two emails (Felix: each
email separate). A grant a member makes to themself sends nothing, except a self serve one: a member
who becomes a Tour Guide on Give Tours (#1278) gets the same email, worded as their own doing.

:func:`log_change` is the Activity Feed and leadership channel side (#1361): every permission turned
on or off, removals and guild leads and staff included, writes one row naming who did it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from django.tasks import task
from django.urls import reverse

from core.tasks import enqueue_on_commit
from core.urls_util import member_absolute_url

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from core.models import SiteActivity
    from membership.models import GuidePage, Guild, Member, PermissionGuide

PERMISSION_GRANTED_EVENT = "permission.granted"

#: The two grant keys that are not in :attr:`AdminCapability.GUIDES`: a guild's lead and one of its
#: staff roles. They are logged (:func:`log_change`) but send no "You have been granted" email.
GUILD_LEAD = "guild_lead"
GUILD_STAFF = "guild_staff"
#: An admin turning email and password sign in on or off for one account (#1659); logged only.
PASSWORD_SIGN_IN = "password_sign_in"
#: A member put on or taken off a guild's approved teachers list (#1677); logged only.
GUILD_TEACHER = "guild_teacher"

#: ``change`` in a permission row's payload.
GRANTED = "granted"
REMOVED = "removed"


def log_change(
    member: Member,
    grant: str,
    change: str,
    *,
    by: User | None,
    guild: Guild | None = None,
    title: str = "",
    self_serve: bool = False,
    replaced: Member | None = None,
) -> None:
    """Write one Activity Feed row for one permission turned on or off for ``member`` (#1361).

    The row is ``PERMISSION_GRANTED`` or ``PERMISSION_REMOVED`` with ``by`` as its actor and the
    member as its target; both kinds are on ``ACTIVITY_LOG_KINDS``, so the row also posts one line
    to the leadership activity channel once the save commits. :meth:`Member.describe_activity`
    words it from the payload. Each method that changes a permission calls this once per
    permission it changed, so every caller (Staff tab, member edit, View As, the API, a command)
    is covered and a save that changes nothing writes nothing.

    Args:
        member: Whose permission changed.
        grant: An :class:`AdminCapability.Capability` value, ``AdminCapability.INSTRUCTOR``,
            ``ADMIN_ROLE`` or ``CLASS_REVIEWER``, :data:`GUILD_LEAD`, :data:`GUILD_STAFF` or
            :data:`PASSWORD_SIGN_IN` or :data:`GUILD_TEACHER`.
        change: :data:`GRANTED` or :data:`REMOVED`.
        by: Who did it: the admin, lead or staff member who saved, or the member themself.
        guild: The guild a Class Reviewer, lead or staff change is on.
        title: A staff row's title, preset or custom.
        self_serve: The member chose it themself on a page made for that (Become a Tour Guide,
            Host a Class).
        replaced: The lead a new lead replaced.

    Raises:
        ValueError: ``change`` is neither :data:`GRANTED` nor :data:`REMOVED`.
    """
    from core.models import SiteActivity

    kinds = {GRANTED: SiteActivity.Kind.PERMISSION_GRANTED, REMOVED: SiteActivity.Kind.PERMISSION_REMOVED}
    if change not in kinds:
        raise ValueError(f"Unknown permission change: {change!r}")
    payload: dict[str, Any] = {"grant": grant, "change": change}
    if guild is not None:
        payload.update(guild_id=guild.pk, guild_name=guild.name)
    if title:
        payload["title"] = title
    if self_serve:
        payload["self_serve"] = True
    if replaced is not None:
        payload["replaced_id"] = replaced.pk
    SiteActivity.log(kinds[change], actor=by, target=member, payload=payload)


#: Where :func:`prime_replaced` leaves a feed page's replaced leads on each row it read.
_REPLACED_ATTR = "_permission_replaced"


def prime_replaced(rows: Iterable[SiteActivity]) -> None:
    """Read every replaced lead a page of rows names in one query, so wording them costs none more.

    A lead row names the lead it replaced by ``replaced_id`` (no name sits in the payload after
    an account is deleted); without this, each such row on the Activity Feed would read its own.
    Rows of other kinds carry the same empty lookup and never use it.
    """
    from membership.models import Member

    rows = list(rows)
    members = Member.objects.in_bulk({row.payload["replaced_id"] for row in rows if "replaced_id" in row.payload})
    for row in rows:
        setattr(row, _REPLACED_ATTR, members)


def replaced_member(activity: SiteActivity) -> Member | None:
    """The lead a lead row replaced, or None when it replaced nobody or that member is gone.

    Read from :func:`prime_replaced`'s lookup when the row has one, else with one query (a
    single row, as the Discord post words it).
    """
    from membership.models import Member

    replaced_id = activity.payload.get("replaced_id")
    if replaced_id is None:
        return None
    primed: dict[int, Member] | None = getattr(activity, _REPLACED_ATTR, None)
    if primed is None:
        return Member.objects.filter(pk=replaced_id).first()
    return primed.get(replaced_id)


def _grant_label(grant: str) -> str:
    """``grant``'s name, or its stored key as words once it is retired (Sell Your Work, #1753): old
    activity rows keep the key, so they must still read."""
    from membership.models import SetupPermission

    try:
        return SetupPermission(grant).label
    except ValueError:
        return grant.replace("_", " ").title()


def change_headline(payload: dict[str, Any], member_name: str, replaced_name: str = "") -> str:
    """What a permission row (:func:`log_change`) says happened, naming the member as ``member_name``.

    "Granted Billing Administrator to Mel", "Removed Class Reviewer for Wood Shop from Alex",
    "Added Sam to Jewelry staff as Treasurer", "Made Jay lead of Ceramics (replacing Kate)",
    "Mel made themselves a Tour Guide". ``replaced_name`` is the lead a new lead replaced, or ""
    when there was none or they are gone. Who did it is the line's actor, never part of this.
    """
    from membership.models import AdminCapability

    grant = payload["grant"]
    granted = payload["change"] == GRANTED
    if grant == GUILD_LEAD:
        if not granted:
            return f"Removed {member_name} as lead of {payload['guild_name']}"
        replacing = f" (replacing {replaced_name})" if replaced_name else ""
        return f"Made {member_name} lead of {payload['guild_name']}{replacing}"
    if grant == GUILD_STAFF:
        if not granted:
            return f"Removed {member_name} as {payload['title']} of {payload['guild_name']}"
        return f"Added {member_name} to {payload['guild_name']} staff as {payload['title']}"
    if grant == GUILD_TEACHER:
        if not granted:
            return f"Removed {member_name} from {payload['guild_name']} approved teachers"
        return f"Approved {member_name} to teach for {payload['guild_name']}"
    if grant == PASSWORD_SIGN_IN:
        return f"Turned {'on' if granted else 'off'} password sign in for {member_name}"
    label = _grant_label(grant)
    if grant == AdminCapability.CLASS_REVIEWER:
        label = f"{label} for {payload['guild_name']}"
    if payload.get("self_serve"):
        article = "an" if label[0] in "AEIOU" else "a"
        return f"{member_name} made themselves {article} {label}"
    return f"Granted {label} to {member_name}" if granted else f"Removed {label} from {member_name}"


def record(
    member: Member,
    grants: Sequence[str],
    *,
    granted_by: User | None,
    guild: Guild | None = None,
    self_serve: bool = False,
) -> None:
    """Email ``member`` once this save commits, one email per permission in ``grants`` (newly turned on).

    Nothing is sent for an empty list or when ``granted_by`` is the member themself (the View As
    toggles, their own edit page), unless ``self_serve`` says the member chose it on a page made
    for that (Give Tours, #1278). ``guild`` is the guild a Class Reviewer grant is for.

    Raises:
        KeyError: A grant has no entry in :attr:`AdminCapability.GUIDES`.
    """
    from membership.models import AdminCapability

    if not grants or (not self_serve and granted_by is not None and granted_by.pk == member.user_id):
        return
    for grant in grants:
        AdminCapability.GUIDES[grant]  # fail at the save, not in the worker
    for grant in grants:
        enqueue_on_commit(
            send_permission_granted,
            member.pk,
            grant,
            granted_by.pk if granted_by is not None else None,
            guild.pk if guild is not None else None,
            uuid.uuid4().hex,
        )


def _page_url(page: GuidePage) -> str:
    """An email-ready link to one of a guide's pages."""
    return member_absolute_url(f"{reverse(page.url_name)}{page.query}")


def granted_subject(grant: str, guild: Guild | None) -> str:
    """The email subject and the bell title: ``You have been granted Billing Administrator``."""
    return f"You have been granted {card_title(grant, guild)}"


def card_title(grant: str, guild: Guild | None) -> str:
    """A grant's name as the email shows it; a Class Reviewer card names its guild."""
    from membership.models import AdminCapability

    title = AdminCapability.GUIDES[grant].title
    if grant == AdminCapability.CLASS_REVIEWER:
        if guild is None:
            raise ValueError("A Class Reviewer grant needs its guild")
        return f"{title} for {guild.name}"
    return title


def _card(member: Member, grant: str, guide: PermissionGuide, guild: Guild | None) -> dict[str, Any]:
    from membership.permission_setup import spec_for

    card: dict[str, Any] = {
        "title": card_title(grant, guild),
        "what": guide.what,
        "how": guide.how,
        "pages": [(page.label, _page_url(page)) for page in guide.pages],
        "steps": [],
    }
    spec = spec_for(grant)
    if spec is not None:
        # A Class Reviewer's card is on the guild the grant is for.
        page = reverse("hub_guild_edit", args=[guild.pk]) if guild is not None else spec.page_url_of(member)
        setup_url = member_absolute_url(page)
        card.update(
            steps=[step.email_line for step in spec.email_steps(member)],
            page_name=spec.page_name,
            rule_line=spec.rule_line,
            pages=[("Get Set Up", setup_url)],
        )
    return card


def email_context(member: Member, grant: str, granter: Member | None, guild: Guild | None) -> dict[str, Any]:
    """What ``membership/emails/permission_granted.{txt,html}`` reads.

    ``granter`` is whoever turned it on; None (a superuser with no member record) reads "An admin".
    The member themself (a self serve grant, #1278) reads "You turned this on yourself", and their
    questions go to an admin.
    """
    from membership.models import AdminCapability

    self_serve = granter is not None and granter.pk == member.pk
    return {
        "first_name": member.greeting_name.split(" ")[0],
        "headline": granted_subject(grant, guild),
        "self_serve": self_serve,
        "granter_name": granter.display_name if granter is not None else "An admin",
        "help_contact": granter.display_name if granter is not None and not self_serve else "an admin",
        "card": _card(member, grant, AdminCapability.GUIDES[grant], guild),
        "portal_url": member_absolute_url(reverse("hub_home")),
    }


@task
def send_permission_granted(
    member_id: int, grant: str, granted_by_id: int | None, guild_id: int | None, batch: str
) -> None:
    """``permission.granted``: the bell and a forced email to the member about one permission.

    Safe to run twice: ``batch`` is this grant's own token, so the spine's delivery ledger drops a
    second run. A member with no account still gets the email at their staged address.
    """
    from django.contrib.auth.models import User

    from core.events.senders import emit_with_email_shell
    from membership.models import Guild, Member

    member = Member.objects.select_related("user").get(pk=member_id)
    granted_by = User.objects.get(pk=granted_by_id) if granted_by_id is not None else None
    granter = Member.objects.filter(user=granted_by).first() if granted_by is not None else None
    guild = Guild.objects.get(pk=guild_id) if guild_id is not None else None
    subject = granted_subject(grant, guild)
    context = email_context(member, grant, granter, guild)
    emit_with_email_shell(
        PERMISSION_GRANTED_EVENT,
        actor=granted_by,
        target=member,
        context={"user": member.user},
        subject=subject,
        text_template="membership/emails/permission_granted.txt",
        html_template="membership/emails/permission_granted.html",
        template_context=context,
        in_app_title=subject,
        in_app_body="Get set up in a few short steps."
        if context["card"]["steps"]
        else "What it lets you do and where to find it.",
        url=context["card"]["pages"][0][1],
        email_to=member.primary_email or None,
        period=f"permission_granted:{batch}",
    )
