"""Kiln ticket steps that touch more than one model (#691).

Saving a ticket (answers, photos, cover and flags in one step), loading a firing, posting
to a ticket's reply thread with its notification, and unloading a firing with its ready
for pickup notices; plus the reads behind a maker's kiln home (the Ceramics Guild's Kiln
Tickets tab, or a guest's ``/kiln/``) and the crew's Unload, Kiln Log and firing pages.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Min, Prefetch, Q
from django.urls import reverse
from django.utils import dateformat, timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

from core.files import delete_files_after_commit, delete_files_now
from kiln.access import can_file_tickets, can_run_kiln, is_crew, kiln_home_url, kiln_is_open, maker_type_for
from kiln.forms import ACTION_COVER, ACTION_REMOVE, ExceptionNote, KilnTicketForm
from kiln.models import (
    KilnFiring,
    KilnFlag,
    KilnReply,
    KilnTicket,
    KilnTicketPhoto,
    member_name,
)

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile
    from django.db.models import QuerySet
    from django.db.models.fields.files import FieldFile

    from membership.models import Guild, Member

# How many fired tickets a kiln home shows before "Show older tickets".
HISTORY_PAGE = 10


class TicketNotEditable(Exception):
    """The crew loaded the piece while the maker was editing it, so the edit is refused."""


class TicketDeleted(Exception):
    """The ticket was deleted (by its maker or the crew) before this request got to it."""


def _lock_ticket(ticket_pk: int) -> None:
    """Lock a ticket's row for the rest of the transaction, so a delete cannot land mid-write.

    Raises:
        TicketDeleted: The ticket is gone.
    """
    if not list(KilnTicket.objects.select_for_update().filter(pk=ticket_pk).values_list("pk", flat=True)):
        raise TicketDeleted(ticket_pk)


def save_ticket(form: KilnTicketForm, maker: Member) -> KilnTicket:
    """Save a valid ticket form for ``maker`` and apply the button that was pressed.

    New photos are stored first, so a Remove or Make cover pressed in the same request sees
    them. A strict save (Submit, or any save of a ticket already in the queue) puts the
    ticket in the queue and re-runs the automatic flags.

    An existing ticket's row is locked first and checked still editable, so an edit that
    arrives just after the crew loaded the piece cannot write the old status back over the
    load (:func:`load_kiln` takes the same lock).

    Args:
        form: A bound, valid :class:`KilnTicketForm`.
        maker: The signed-in member saving it; becomes the maker of a new ticket.

    Returns:
        The saved ticket.

    Raises:
        TicketNotEditable: The ticket was loaded since the maker opened it.
        TicketDeleted: The ticket was deleted since the maker opened it (a save would
            otherwise write it back as a new row).
    """
    with transaction.atomic():
        ticket = form.save(commit=False)
        if ticket.pk is None:
            ticket.maker = maker
        else:
            _lock_editable(ticket.pk)
        ticket.maker_type = maker_type_for(ticket.maker)
        ticket.save()
        form.save_glazes(ticket)
        for upload in form.new_photos:
            ticket.add_photo(upload)
        if form.action == ACTION_REMOVE and form.target_photo_pk is not None:
            ticket.remove_photo(form.target_photo_pk)
        if form.action == ACTION_COVER and form.target_photo_pk is not None:
            ticket.set_cover(form.target_photo_pk)
        if form.is_strict:
            ticket.submit()
    return ticket


def _lock_editable(ticket_pk: int) -> None:
    """Lock a ticket's row and check the maker may still change it (a draft, or in the queue).

    Raises:
        TicketDeleted: The ticket is gone.
        TicketNotEditable: The crew loaded the piece since the maker opened it.
    """
    status = list(KilnTicket.objects.select_for_update().filter(pk=ticket_pk).values_list("status", flat=True))
    if not status:
        raise TicketDeleted(ticket_pk)
    if status[0] not in (KilnTicket.Status.DRAFT, KilnTicket.Status.SUBMITTED):
        raise TicketNotEditable(ticket_pk)


def add_ticket_photo(maker: Member, ticket: KilnTicket | None, upload: UploadedFile) -> KilnTicketPhoto:
    """Store one photo on the maker's ticket the moment it is picked (#1246).

    The ticket form uploads each photo on its own, so a dropped connection costs one photo
    and the photos already stored stay. With no ticket yet, the first photo starts a blank
    draft for ``maker``; the form then saves its answers onto that draft.

    Args:
        maker: The signed-in member, the ticket's maker.
        ticket: The maker's own ticket, or None on a new ticket.
        upload: A photo that passed ``kiln.forms.PHOTO_CHECKS``.

    Returns:
        The stored photo; its ``ticket`` is the draft when one was started.

    Raises:
        TicketDeleted: The ticket was deleted since the form opened.
        TicketNotEditable: The crew loaded the piece since the form opened.
    """
    with transaction.atomic():
        if ticket is None:
            ticket = KilnTicket.objects.create(maker=maker, maker_type=maker_type_for(maker))
        else:
            _lock_editable(ticket.pk)
        return ticket.add_photo(upload)


# ---- loading ---------------------------------------------------------------------------


def primary_emails(user_path: str) -> Prefetch:
    """Prefetch the primary email of the users at ``user_path``, where ``Member.primary_email`` reads it.

    Without it, naming a member with no name on file (``kiln.models.member_name``) costs a
    query for each one on the page.
    """
    from allauth.account.models import EmailAddress

    return Prefetch(
        f"{user_path}__emailaddress_set",
        queryset=EmailAddress.objects.filter(primary=True),
        to_attr="_primary_emailaddresses",
    )


@dataclass(frozen=True)
class LoadQueue:
    """Every ticket waiting for the kiln, and the counts the Load the Kiln filters show."""

    tickets: list[KilnTicket]

    @property
    def bisque_count(self) -> int:
        return sum(1 for t in self.tickets if t.firing_type == KilnTicket.FiringType.BISQUE)

    @property
    def glaze_count(self) -> int:
        return sum(1 for t in self.tickets if t.firing_type == KilnTicket.FiringType.GLAZE)

    @property
    def flagged_count(self) -> int:
        return sum(1 for t in self.tickets if t.open_flags())

    @property
    def longest_waiting_type(self) -> str:
        """The firing the longest waiting piece needs; bisque when nothing waits."""
        return self.tickets[0].firing_type if self.tickets else KilnTicket.FiringType.BISQUE


def load_queue() -> LoadQueue:
    """The waiting tickets, the longest wait first, with what every tile shows loaded at once.

    The makers' primary email rows come along too: a maker with no name on file is named by
    their email (``member_name``), which would otherwise cost a query per tile.
    """
    tickets = (
        KilnTicket.objects.waiting()
        .select_related("maker__user", "clay")
        .prefetch_related("photos", "flags", "studio_glazes", primary_emails("maker__user"))
    )
    return LoadQueue(tickets=list(tickets))


@dataclass(frozen=True)
class LoadSplit:
    """One ticket loaded in part (#1595): how many went in, and the new ticket holding the rest."""

    ticket: int
    loaded: int
    rest_ticket: int
    rest: int

    @property
    def message(self) -> str:
        """ "Ticket 88 split: 4 in the kiln, 2 back in the queue as ticket 91." """
        return (
            f"Ticket {self.ticket} split: {self.loaded} in the kiln, "
            f"{self.rest} back in the queue as ticket {self.rest_ticket}."
        )


@dataclass(frozen=True)
class LoadResult:
    """What a Confirm loaded did: the new firing (if anything went in), what was skipped, and any splits."""

    firing: KilnFiring | None
    loaded: int
    skipped: int
    deleted: int = 0
    splits: tuple[LoadSplit, ...] = ()

    @property
    def message(self) -> str:
        """The toast the crew member sees."""
        skipped = ""
        if self.skipped:
            noun = "ticket was" if self.skipped == 1 else "tickets were"
            skipped = (
                f" {self.skipped} {noun} left out: already loaded by someone else, changed by the maker, "
                "or not this firing's type."
            )
        skipped += deleted_note(self.deleted)
        if self.firing is None:
            return f"Nothing was loaded.{skipped}"
        noun = "ticket" if self.loaded == 1 else "tickets"
        splits = "".join(f" {split.message}" for split in self.splits)
        return f"{self.firing.name} is loaded with {self.loaded} {noun}.{splits}{skipped}"


def deleted_note(count: int) -> str:
    """The toast's line for tickets deleted while the page was open, or blank when none were."""
    if not count:
        return ""
    if count == 1:
        return " 1 ticket was deleted while this page was open, so it was left out."
    return f" {count} tickets were deleted while this page was open, so they were left out."


def load_kiln(
    *, firing_type: str, ticket_pks: Iterable[int], by: Member, pieces: Mapping[int, int] | None = None
) -> LoadResult:
    """Start a firing and move the ticked tickets into it, all in one transaction.

    Every ticked row is locked before it is read, so two crew members confirming at once
    cannot both load a piece: the second one waits, then sees it already loaded and skips
    it. A ticket the maker changed to the other firing type, or that is no longer in the
    queue, is skipped the same way, and a ticket deleted since the page opened is counted
    apart. No firing is made when nothing goes in. Makers are not notified; their ticket
    simply reads In the kiln.

    A ticket whose Going in number is below its pieces is split under the same lock
    (:meth:`KilnTicket.split_off`, #1595): it goes in with that many and the rest wait in
    the queue as a new ticket. A number at or above its pieces (the maker lowered them
    since the page opened) loads it whole. The copied photo files are removed again if the
    transaction fails.

    Args:
        firing_type: ``KilnTicket.FiringType`` of the firing.
        ticket_pks: The tickets the crew member ticked.
        by: The crew member confirming the load.
        pieces: Going in per ticket pk, from ``LoadKilnForm``; a ticket left out goes in whole.

    Returns:
        The firing (or None), how many tickets went in, were left out and were deleted, and the splits.
    """
    wanted = set(ticket_pks)
    going_in_count = pieces or {}
    written: list[FieldFile] = []
    try:
        with transaction.atomic():
            locked = list(KilnTicket.objects.select_for_update().filter(pk__in=wanted).order_by("pk"))
            deleted = len(wanted) - len(locked)
            going_in = [t for t in locked if t.status == KilnTicket.Status.SUBMITTED and t.firing_type == firing_type]
            skipped = len(locked) - len(going_in)
            if not going_in:
                return LoadResult(firing=None, loaded=0, skipped=skipped, deleted=deleted)
            firing = KilnFiring.start(firing_type, by)
            splits: list[LoadSplit] = []
            for ticket in going_in:
                count = going_in_count.get(ticket.pk)  # None: a one-piece tile, which goes in whole
                if count is None or count >= ticket.piece_count:
                    continue
                rest = ticket.split_off(count)
                written += rest.photo_files
                splits.append(LoadSplit(ticket=ticket.pk, loaded=count, rest_ticket=rest.pk, rest=rest.piece_count))
            KilnTicket.objects.filter(pk__in=[t.pk for t in going_in]).update(
                status=KilnTicket.Status.LOADED, firing=firing, updated_at=timezone.now()
            )
    except BaseException:
        delete_files_now(written)
        raise
    return LoadResult(firing=firing, loaded=len(going_in), skipped=skipped, deleted=deleted, splits=tuple(splits))


# ---- replies ---------------------------------------------------------------------------


def post_reply(ticket: KilnTicket, author: Member, body: str, photo: UploadedFile | None = None) -> KilnReply:
    """Add a message to a ticket's thread and tell the other side.

    The maker writing tells the crew (the kiln guild's lead and staff, minus the author when
    the maker is crew too); anyone else writing is the crew and tells the maker, who may be
    a class guest. Bell, push and email follow each person's own switches. No Discord.

    The crew may attach one photo (#1026), checked by ``kiln.forms.ReplyForm`` and resized
    like a ticket photo. A photo from the maker is never stored, whatever was posted.

    The ticket row is locked while the message is written, so a delete committing at the
    same moment either waits or has already won; the photo's files are then removed again.

    Raises:
        TicketDeleted: The ticket was deleted since the page opened; nothing is written or sent.
    """
    reply = KilnReply(ticket=ticket, author=author, body=body)
    with _photo_files_kept_on_success([reply]):
        if photo is not None and author.pk != ticket.maker_id:
            reply.attach_photo(photo)
        with transaction.atomic():
            _lock_ticket(ticket.pk)
            reply.save()
    _notify_reply(reply)
    return reply


@contextmanager
def _photo_files_kept_on_success(replies: list[KilnReply]) -> Iterator[None]:
    """Remove the photo files written for ``replies`` when the block fails, so no file is left without its row."""
    try:
        yield
    except BaseException:
        delete_files_now([file for reply in replies for file in reply.photo_files])
        raise


PHOTO_ATTACHED = "A photo is attached. Open the ticket to see it"


def _photo_lines(reply: KilnReply, url: str) -> dict[str, object]:
    """The crew message email's photo line (#1026): blank without a photo, else a line linking the ticket.

    The email never carries the image itself, only the link to the ticket where it shows.
    """
    if not reply.has_photo:
        return {"photo_text": "", "photo_block": SafeString("")}
    return {
        "photo_text": f"{PHOTO_ATTACHED}: {url}\n\n",
        "photo_block": format_html('<p><a href="{}">{}</a>.</p>', url, PHOTO_ATTACHED),
    }


def add_crew_flag(ticket: KilnTicket, note: str, by: Member) -> KilnFlag:
    """The crew flag a ticket by hand, under the ticket's row lock.

    Raises:
        TicketDeleted: The ticket was deleted since the page opened.
    """
    with transaction.atomic():
        _lock_ticket(ticket.pk)
        return ticket.add_flag(note, by=by)


def clear_flag(*, ticket_pk: int, flag_pk: int, by: Member) -> KilnFlag:
    """The crew clear a flag on a ticket, under the ticket's row lock.

    Raises:
        TicketDeleted: The ticket (and so the flag) was deleted since the page opened.
        KilnFlag.DoesNotExist: The ticket exists but has no such flag.
    """
    with transaction.atomic():
        _lock_ticket(ticket_pk)
        flag = KilnFlag.objects.get(pk=flag_pk, ticket_id=ticket_pk)
        flag.clear(by=by)
    return flag


def _notify_reply(reply: KilnReply) -> None:
    from core.events.emit import emit
    from core.events.registry import KILN_CREW_REPLIED, KILN_MAKER_REPLIED
    from core.events.resolvers import kiln_crew

    ticket, author = reply.ticket, reply.author
    context: dict[str, object] = {
        "author_name": reply.author_name,
        "ticket_label": f"Ticket {ticket.pk}",
        "ticket_summary": ticket.summary,
        "reply_body": reply.body,
        "ticket_url": ticket.member_url,
        **_photo_lines(reply, ticket.member_url),
    }
    # The period is the message itself: each one notifies once, and a retry never twice; an edit or
    # delete finds the bell rows by it (KilnReply.notice_period, #1140).
    period = reply.notice_period
    if reply.from_crew:
        emit(
            KILN_CREW_REPLIED,
            target=reply,
            context={**context, "user": ticket.maker.user},
            url=ticket.member_url,
            period=period,
        )
        return
    # The kiln crew minus the author: a crew member writing on their own ticket is not told.
    crew_user_ids = {user.pk for user, _reason in kiln_crew({}) if user.pk != author.user_id}
    emit(
        KILN_MAKER_REPLIED,
        target=reply,
        context=context,
        url=ticket.member_url,
        period=period,
        recipient_user_ids=crew_user_ids,
    )


# ---- deleting a ticket -----------------------------------------------------------------


@dataclass(frozen=True)
class DeletedTicket:
    """What Delete ticket did: which ticket went, whose it was, and whether the maker was told."""

    pk: int
    maker_name: str
    notified: bool

    @property
    def message(self) -> str:
        """The toast the person who deleted it sees."""
        if self.notified:
            return f"Ticket {self.pk} is deleted. {self.maker_name} got your note."
        return f"Ticket {self.pk} is deleted."


def delete_ticket(*, ticket_pk: int, by: Member, note: str = "") -> DeletedTicket:
    """Delete a ticket at any status, with its photos, flags and replies, and tell its maker when the crew did it.

    The ticket row is locked first (as :func:`load_kiln` and :func:`unload_kiln` lock it), so a
    load or an unload that already holds the row finishes before the delete reads it, and one
    arriving after finds it gone and skips it. The photo files go once the delete commits
    (:meth:`KilnTicket.delete_with_photos`). The firing the piece was in is kept.

    A maker deleting their own ticket (crew or not) is not notified. Anyone else is the crew
    (the view lets only the crew and site admins reach another maker's ticket), and the maker
    gets one ``kiln.ticket_deleted`` notice with ``note`` and a description of the piece, since
    the ticket is gone.

    Args:
        ticket_pk: The ticket to delete.
        by: Who is deleting it.
        note: Why, for the maker; required by the form when ``by`` is not the maker.

    Returns:
        The deleted ticket's number, maker and whether the maker was told.

    Raises:
        TicketDeleted: Someone else deleted it first.
    """
    with transaction.atomic():
        _lock_ticket(ticket_pk)
        ticket = KilnTicket.objects.select_related("clay", "maker__user").get(pk=ticket_pk)
        maker, description = ticket.maker, ticket.description
        ticket.delete_with_photos()
    notified = False
    if maker.pk != by.pk:
        notified = _notify_deleted(ticket_pk, maker, by, description, note)
    return DeletedTicket(pk=ticket_pk, maker_name=member_name(maker), notified=notified)


def _notify_deleted(ticket_pk: int, maker: Member, by: Member, description: str, note: str) -> bool:
    """Tell the maker the crew deleted their ticket, and say whether it reached anyone."""
    from core.events.emit import emit
    from core.events.registry import KILN_TICKET_DELETED

    tickets_url = f"{settings.MEMBER_BASE_URL}{reverse('kiln:mine')}"
    sent = emit(
        KILN_TICKET_DELETED,
        context={
            "user": maker.user,
            "author_name": member_name(by),
            "ticket_label": f"Ticket {ticket_pk}",
            "ticket_description": description,
            "note": note,
            "tickets_url": tickets_url,
        },
        url=tickets_url,
        # The ticket is gone, so its number is the period: one notice per ticket.
        period=f"ticket-{ticket_pk}",
    )
    return sent.recipient_count > 0


# ---- unloading -------------------------------------------------------------------------


class FiringAlreadyUnloaded(Exception):
    """Another crew member unloaded this firing first; nothing was changed or sent."""

    def __init__(self, firing: KilnFiring) -> None:
        super().__init__(firing.pk)
        self.firing = firing

    @property
    def message(self) -> str:
        """The toast the second crew member sees."""
        firing = self.firing
        when = dateformat.format(timezone.localtime(firing.unloaded_at), "g:i a")
        return (
            f"{firing.name} was already unloaded by {firing.unloaded_by_name} at {when}. "
            "Nothing changed and no one was notified twice."
        )


def in_kiln_firings() -> list[KilnFiring]:
    """The firings waiting to be unloaded, oldest load first, with their ticket counts and loaders."""
    return list(
        KilnFiring.objects.in_kiln()
        .select_related("loaded_by__user")
        .prefetch_related(primary_emails("loaded_by__user"))
        .annotate(ticket_count=Count("tickets"))
    )


def unload_sheet(firing: KilnFiring) -> list[KilnTicket]:
    """The tickets still in ``firing``, as Unload shows them: cover photo, maker and glazes loaded at once."""
    return list(
        firing.tickets.filter(status=KilnTicket.Status.LOADED)
        .select_related("maker__user", "clay")
        .prefetch_related("photos", "studio_glazes", primary_emails("maker__user"))
        .order_by("maker_id", "pk")
    )


@dataclass(frozen=True)
class UnloadResult:
    """What Mark fired and notify did."""

    firing: KilnFiring
    fired: int
    returned: int
    notified: int
    deleted: int = 0

    @property
    def message(self) -> str:
        """The toast the crew member sees."""
        fired = f"{self.fired} ticket{'' if self.fired == 1 else 's'} ready for pickup"
        returned = f", {self.returned} back in the queue" if self.returned else ""
        makers = f"{self.notified} maker{'' if self.notified == 1 else 's'} notified"
        return f"{self.firing.name} is unloaded: {fired}{returned}. {makers}.{deleted_note(self.deleted)}"


def unload_kiln(
    *, firing_pk: int, exceptions: dict[int, ExceptionNote], by: Member, shown: Iterable[int] = ()
) -> UnloadResult:
    """Unload a firing: mark its tickets fired or send them back, record the notes, tell each maker once.

    One transaction locks the firing row first, so a second crew member pressing Mark fired
    and notify on the same firing waits, then finds it unloaded and is refused
    (:class:`FiringAlreadyUnloaded`) with nothing written and nothing sent. Every ticket of
    the firing still in the kiln is fired unless it is in ``exceptions``; an exception is
    fired with its note, or goes back to the queue (status In the queue, firing cleared, so
    the maker can edit it again; ``submitted_at`` is kept, and so is its place in the queue). One
    sent back quietly (:attr:`ExceptionNote.quiet`, #1369) goes back the same way with no note and
    no notice: its maker is told nothing about it. Each note is saved on the ticket's thread as a crew reply
    that carries the firing, what happened and the outcome. It does not send a message
    notification of its own: the maker reads it in the one ready for pickup notice
    (:func:`_notify_makers`), sent after the transaction commits.

    A ticket deleted while the page was open is simply not in the firing any more: it is
    skipped and counted in the toast. A firing whose tickets were all deleted still unloads.

    Args:
        firing_pk: The firing being unloaded.
        exceptions: The unticked tickets by pk. A pk that is not in the firing is ignored.
        by: The crew member unloading.
        shown: The tickets the Unload page listed, to count the ones deleted since.

    Returns:
        How many tickets were fired and sent back, and how many makers were notified.

    Raises:
        FiringAlreadyUnloaded: The firing was unloaded before this request got the lock.
        KilnFiring.DoesNotExist: No such firing.
    """
    # Photos are resized and written before any lock is taken, so a slow resize never holds the
    # firing and its tickets (#1026). Every file written here is removed if the unload is refused
    # or rolls back, and a photo whose ticket left the firing meanwhile is removed afterwards.
    written: list[KilnReply] = []
    with _photo_files_kept_on_success(written):
        photos: dict[int, KilnReply] = {}
        for pk, exception in exceptions.items():
            if exception.photo is not None:
                photos[pk] = KilnReply()
                written.append(photos[pk])
                photos[pk].attach_photo(exception.photo)
        with transaction.atomic():
            firing = KilnFiring.objects.select_for_update().get(pk=firing_pk)
            if firing.is_unloaded:
                raise FiringAlreadyUnloaded(_with_unloader(firing))
            # Lock the rows on their own: a select_related join through the maker's nullable user
            # would be an outer join, which PostgreSQL refuses to lock.
            tickets = list(firing.tickets.select_for_update().filter(status=KilnTicket.Status.LOADED).order_by("pk"))
            shown_pks = set(shown)
            deleted = len(shown_pks - set(KilnTicket.objects.filter(pk__in=shown_pks).values_list("pk", flat=True)))
            now = timezone.now()
            notes = [exceptions[t.pk] for t in tickets if t.pk in exceptions]
            returned = [n.ticket_pk for n in notes if n.back_to_queue]
            fired = [t.pk for t in tickets if t.pk not in returned]
            KilnTicket.objects.filter(pk__in=fired).update(status=KilnTicket.Status.FIRED, fired_at=now, updated_at=now)
            KilnTicket.objects.filter(pk__in=returned).update(
                status=KilnTicket.Status.SUBMITTED, firing=None, updated_at=now
            )
            replies: list[KilnReply] = []
            # A quiet one went back through the same update above, with no reply and no notice (#1369).
            for n in (n for n in notes if not n.quiet):
                # The note takes the photo already stored for it, if any (an unticked piece's only).
                reply = photos.pop(n.ticket_pk, None) or KilnReply()
                reply.ticket_id = n.ticket_pk
                reply.author = by
                reply.body = n.note
                reply.firing = firing
                reply.what_happened = n.what_happened
                reply.outcome = n.outcome
                replies.append(reply)
            KilnReply.objects.bulk_create(replies)
            firing.unloaded_by = by
            firing.unloaded_at = now
            firing.save(update_fields=["unloaded_by", "unloaded_at"])
    quiet = {n.ticket_pk for n in notes if n.quiet}
    told = [t.pk for t in tickets if t.pk not in quiet]
    notified = _notify_makers(firing, told, {r.ticket_id: r for r in replies}, by)
    # A photo for a ticket no longer in the firing (deleted or moved meanwhile) has no note to go
    # on. The unload has committed and the makers are told, so a storage error here is logged,
    # never raised (on_commit runs it at once, robust, outside a transaction).
    delete_files_after_commit([file for reply in photos.values() for file in reply.photo_files])
    return UnloadResult(firing=firing, fired=len(fired), returned=len(returned), notified=notified, deleted=deleted)


def _with_unloader(firing: KilnFiring) -> KilnFiring:
    """The firing again with who unloaded it, for the refusal's toast."""
    return (
        KilnFiring.objects.select_related("unloaded_by__user")
        .prefetch_related(primary_emails("unloaded_by__user"))
        .get(pk=firing.pk)
    )


# ---- the ready for pickup notice ---------------------------------------------------------


def _ticket_numbers(tickets: list[KilnTicket]) -> str:
    """ "Ticket 409", "Tickets 409 and 412", "Tickets 401, 409 and 412"."""
    numbers = [str(t.pk) for t in tickets]
    if len(numbers) == 1:
        return f"Ticket {numbers[0]}"
    return f"Tickets {', '.join(numbers[:-1])} and {numbers[-1]}"


@dataclass(frozen=True)
class PickupNotice:
    """One maker's notice for one unloaded firing: every piece of theirs in it, and the crew's notes.

    A maker whose pieces all came out gets "ready for pickup"; one whose only piece went back
    to the queue gets "back in the queue" with the note; a maker with both gets one notice
    that says both. Never more than one per maker per firing.
    """

    firing: KilnFiring
    unloaded_by: Member
    fired: list[KilnTicket]
    returned: list[KilnTicket]
    notes: dict[int, KilnReply]

    @property
    def headline(self) -> str:
        if not self.returned:
            return "Your piece is ready for pickup" if len(self.fired) == 1 else "Your pieces are ready for pickup"
        if not self.fired:
            return "Your piece is back in the queue" if len(self.returned) == 1 else "Your pieces are back in the queue"
        return "Some of your pieces are ready for pickup"

    @property
    def summary(self) -> str:
        """The bell's line: what came out, what went back, and whether the crew left a note."""
        parts: list[str] = []
        if self.fired:
            pronoun = "It is" if len(self.fired) == 1 else "They are"
            parts.append(
                f"{_ticket_numbers(self.fired)} came out of {self.firing.name}. {pronoun} on the pickup shelf."
            )
        if self.returned:
            verb = "was" if len(self.returned) == 1 else "were"
            parts.append(f"{_ticket_numbers(self.returned)} {verb} not fired and {verb} put back in the queue.")
        if self.notes:
            photo = " with a photo" if any(note.has_photo for note in self.notes.values()) else ""
            parts.append(f"The kiln crew left you a note{photo}.")
        return " ".join(parts)

    def _outcome(self, ticket: KilnTicket) -> str:
        return "Back in the queue" if ticket in self.returned else "Ready for pickup"

    def _note_text(self, ticket: KilnTicket) -> str:
        note = self.notes.get(ticket.pk)
        if note is None:
            return ""
        return f"{note.get_what_happened_display()}. {member_name(self.unloaded_by)}: {note.body}"

    def _has_photo(self, ticket: KilnTicket) -> bool:
        note = self.notes.get(ticket.pk)
        return note is not None and note.has_photo

    @property
    def tickets(self) -> list[KilnTicket]:
        return sorted(self.fired + self.returned, key=lambda t: t.pk)

    @property
    def pieces_text(self) -> str:
        """One line per piece for the plain text email, with any note under it."""
        lines: list[str] = []
        for ticket in self.tickets:
            lines.append(f"{ticket} ({ticket.summary}): {self._outcome(ticket)}")
            note = self._note_text(ticket)
            if note:
                lines.append(f"  {note}")
            if self._has_photo(ticket):
                lines.append(f"  {PHOTO_ATTACHED}: {ticket_url(ticket)}")
        return "\n".join(lines)

    @property
    def pieces_block(self) -> SafeString:
        """The pieces as the email's table, escaped here because the renderer passes it through."""
        rows = format_html_join(
            "",
            '<tr><td style="padding:12px;border-top:1px solid #e3e7ec;">'
            '<a href="{}" style="color:#092E4C;font-weight:700;">{}</a> '
            '<span style="font-size:14px;color:#5B6B77;">{} · {}</span>{}{}</td></tr>',
            (
                (
                    ticket_url(ticket),
                    str(ticket),
                    ticket.summary,
                    self._outcome(ticket),
                    format_html('<br><span style="white-space:pre-line;">{}</span>', self._note_text(ticket))
                    if ticket.pk in self.notes
                    else "",
                    format_html('<br><a href="{}" style="color:#092E4C;">{}</a>.', ticket_url(ticket), PHOTO_ATTACHED)
                    if self._has_photo(ticket)
                    else "",
                )
                for ticket in self.tickets
            ),
        )
        return format_html(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="margin:0 0 22px;border:1px solid #e3e7ec;border-radius:10px;">{}</table>',
            rows,
        )

    @property
    def unloaded_line(self) -> str:
        when = dateformat.format(timezone.localtime(self.firing.unloaded_at), "D, M j")
        return f"Unloaded {when} by {member_name(self.unloaded_by)}."

    @property
    def url(self) -> str:
        """The one ticket when there is one, else My Tickets."""
        tickets = self.tickets
        return ticket_url(tickets[0]) if len(tickets) == 1 else f"{settings.MEMBER_BASE_URL}{reverse('kiln:mine')}"


def ticket_url(ticket: KilnTicket) -> str:
    """Absolute link to a ticket's page, for a notice."""
    return f"{settings.MEMBER_BASE_URL}{reverse('kiln:detail', args=[ticket.pk])}"


def _notify_makers(firing: KilnFiring, ticket_pks: list[int], notes: dict[int, KilnReply], by: Member) -> int:
    """Send each maker with a piece in ``firing`` one notice, and say how many it reached.

    The period is the firing, so even a retry of the same firing never tells a maker twice.
    The crew member unloading is not told about their own pieces. Guests (class students)
    are told like members: the notice goes to the maker's account.
    """
    from core.events.emit import emit
    from core.events.registry import KILN_READY_FOR_PICKUP

    tickets = (
        KilnTicket.objects.filter(pk__in=ticket_pks)
        .exclude(maker=by)
        .select_related("maker__user")
        .order_by("maker_id", "pk")
    )
    by_maker: dict[int, list[KilnTicket]] = {}
    for ticket in tickets:
        by_maker.setdefault(ticket.maker_id, []).append(ticket)
    reached = 0
    for maker_tickets in by_maker.values():
        notice = PickupNotice(
            firing=firing,
            unloaded_by=by,
            fired=[t for t in maker_tickets if t.status == KilnTicket.Status.FIRED],
            returned=[t for t in maker_tickets if t.status == KilnTicket.Status.SUBMITTED],
            notes={t.pk: notes[t.pk] for t in maker_tickets if t.pk in notes},
        )
        sent = emit(
            KILN_READY_FOR_PICKUP,
            target=firing,
            context={
                "user": maker_tickets[0].maker.user,
                "headline": notice.headline,
                "summary": notice.summary,
                "firing_name": firing.name,
                "pieces_text": notice.pieces_text,
                "pieces_block": notice.pieces_block,
                "unloaded_line": notice.unloaded_line,
                "tickets_url": notice.url,
            },
            url=notice.url,
            period=f"firing-{firing.pk}",
        )
        # A member with no login (kept on purpose after account merges) has nobody to tell.
        reached += sent.recipient_count > 0
    return reached


# ---- the kiln log ----------------------------------------------------------------------


def _exceptions() -> Prefetch:
    return Prefetch("exceptions", queryset=KilnReply.objects.order_by("pk"))


def kiln_log() -> list[KilnFiring]:
    """Every firing, newest first, with who loaded and unloaded it, its ticket count and its exceptions.

    A ticket sent back to the queue at the unload has left the firing, so it is counted
    through its note: the count is the pieces that went in.
    """
    return list(
        KilnFiring.objects.order_by("-loaded_at", "-pk")
        .select_related("loaded_by__user", "unloaded_by__user")
        .prefetch_related(primary_emails("loaded_by__user"), primary_emails("unloaded_by__user"), _exceptions())
        .annotate(
            ticket_count=Count("tickets", distinct=True)
            + Count(
                "exceptions",
                filter=Q(exceptions__outcome=KilnReply.Outcome.BACK_TO_QUEUE),
                distinct=True,
            )
        )
    )


@dataclass(frozen=True)
class FiringRow:
    """A ticket on a firing's page, with the crew's unload note when it has one."""

    ticket: KilnTicket
    note: KilnReply | None

    @property
    def returned(self) -> bool:
        return self.note is not None and self.note.outcome == KilnReply.Outcome.BACK_TO_QUEUE


def firing_sheet(pk: int) -> tuple[KilnFiring, list[FiringRow]]:
    """One firing and every ticket that went in, including the ones sent back to the queue.

    Raises:
        KilnFiring.DoesNotExist: No such firing.
    """
    tile = ("maker__user", "clay")
    tile_prefetch = ("photos", "studio_glazes", primary_emails("maker__user"))
    firing = (
        KilnFiring.objects.select_related("loaded_by__user", "unloaded_by__user")
        .prefetch_related(
            primary_emails("loaded_by__user"),
            primary_emails("unloaded_by__user"),
            Prefetch(
                "exceptions",
                queryset=KilnReply.objects.select_related(*(f"ticket__{p}" for p in tile)).prefetch_related(
                    *(f"ticket__{p}" for p in ("photos", "studio_glazes")),
                    primary_emails("ticket__maker__user"),
                ),
            ),
            Prefetch(
                "tickets",
                queryset=KilnTicket.objects.select_related(*tile).prefetch_related(*tile_prefetch),
            ),
        )
        .get(pk=pk)
    )
    notes = {note.ticket_id: note for note in firing.exceptions.all()}
    rows = [FiringRow(ticket=t, note=notes.pop(t.pk, None)) for t in firing.tickets.all()]
    rows += [FiringRow(ticket=note.ticket, note=note) for note in notes.values()]
    return firing, sorted(rows, key=lambda r: r.ticket.pk)


# ---- a maker's kiln home ---------------------------------------------------------------


def tickets_for(member: Member) -> QuerySet[KilnTicket]:
    """A maker's tickets, fired ones by when they came out (newest first), with what a row shows."""
    return (
        member.kiln_tickets.newest_fired_first()  # type: ignore[attr-defined]  # KilnTicketQuerySet manager
        .select_related("clay")
        .prefetch_related("photos", "flags", "studio_glazes")
    )


@dataclass(frozen=True)
class KilnHome:
    """A maker's tickets by status, and for the crew and admins the counts their links show.

    One shape for both homes: a guest's ``/kiln/`` page and everyone else's Kiln Tickets tab on
    the Ceramics Guild page (``kiln/partials/_home.html``).
    """

    drafts: list[KilnTicket]
    queued: list[KilnTicket]
    loaded: list[KilnTicket]
    history: list[KilnTicket]
    has_older: bool
    older_url: str
    runs_kiln: bool
    waiting_count: int
    unload_count: int

    @property
    def is_empty(self) -> bool:
        return not (self.drafts or self.queued or self.loaded or self.history)


def kiln_home(member: Member, *, show_older: bool, runs_kiln: bool, older_url: str) -> KilnHome:
    """``member``'s kiln home in a fixed number of queries, however many tickets they have.

    Args:
        member: The maker.
        show_older: Show every fired ticket, not just the newest :data:`HISTORY_PAGE`.
        runs_kiln: Whether the viewer sees the crew links (:func:`kiln.access.can_run_kiln`);
            their two counts are read only then.
        older_url: Where "Show older tickets" goes on this home.
    """
    by_status: dict[str, list[KilnTicket]] = {status: [] for status in KilnTicket.Status.values}
    for ticket in tickets_for(member):
        by_status[ticket.status].append(ticket)
    history = by_status[KilnTicket.Status.FIRED]
    return KilnHome(
        drafts=by_status[KilnTicket.Status.DRAFT],
        queued=by_status[KilnTicket.Status.SUBMITTED],
        loaded=by_status[KilnTicket.Status.LOADED],
        history=history if show_older else history[:HISTORY_PAGE],
        has_older=not show_older and len(history) > HISTORY_PAGE,
        older_url=older_url,
        runs_kiln=runs_kiln,
        waiting_count=KilnTicket.objects.waiting().count() if runs_kiln else 0,
        unload_count=KilnFiring.objects.in_kiln().count() if runs_kiln else 0,
    )


def guild_kiln_home(
    guild: Guild, member: Member | None, *, guilds_surface: bool, show_older: bool, acting_admin: bool
) -> KilnHome | None:
    """The Kiln Tickets tab on a guild page, or None where the tab does not show.

    It shows on the kiln guild's page alone, on the members surface, to a signed in maker:
    everyone while the launch switch is on, the crew and admins while it is off. Every other
    guild page returns before any query. ``acting_admin`` is the View As role, so an admin
    previewing as a member sees the tab a member would; the kiln URLs still answer to the
    real role, like every admin page.
    """
    if guild.slug != settings.KILN_GUILD_SLUG or guilds_surface or member is None or not can_file_tickets(member):
        return None
    runs_kiln = is_crew(member, guild) if member.is_fog_admin and not acting_admin else can_run_kiln(member, guild)
    if not runs_kiln and not kiln_is_open():
        return None
    return kiln_home(member, show_older=show_older, runs_kiln=runs_kiln, older_url=kiln_home_url(older=True))


# ---- the monthly kiln use report (#1228) ---------------------------------------------

# The rows that close the clay and glaze lists, after the list clays and studio glazes.
OTHER_CLAY = "Other"
NO_CLAY = "Not given"
COMMERCIAL_GLAZE = "Commercial"
SELF_MADE_GLAZE = "Self made or other"


def cubic_inches_label(value: Decimal) -> str:
    """Whole cubic inches with thousands separators: "1,536"."""
    return f"{value.quantize(Decimal('1'), rounding=ROUND_HALF_UP):,}"


@dataclass(frozen=True)
class KilnUseRow:
    """One line of the report: a maker, a clay or a glaze, with the kiln use summed under it."""

    name: str
    cubic_inches: Decimal
    pieces: int = 0

    @property
    def cubic_inches_label(self) -> str:
        return cubic_inches_label(self.cubic_inches)


@dataclass(frozen=True)
class KilnUseReport:
    """A month of firings for the Ceramics Guild's Kiln Use Overview email.

    A firing counts in the month it was unloaded and a ticket in the month it was fired;
    unloading stamps both with the same moment, so a firing and its pieces land together.
    """

    month_start: datetime
    month_end: datetime
    bisque_runs: int
    glaze_runs: int
    pieces_fired: int
    unmeasured_tickets: int
    makers: tuple[KilnUseRow, ...]
    clays: tuple[KilnUseRow, ...]
    glazes: tuple[KilnUseRow, ...]

    @property
    def month_label(self) -> str:
        """ "October 2026"."""
        return f"{timezone.localdate(self.month_start):%B %Y}"

    @property
    def dates_label(self) -> str:
        """The days it covers in Portland time: "October 1 to October 31, 2026", with the
        first year too when the days span two ("December 15, 2025 to January 10, 2026")."""
        first = timezone.localdate(self.month_start)
        last = self.last_day
        first_year = f", {first.year}" if first.year != last.year else ""
        return f"{first:%B} {first.day}{first_year} to {last:%B} {last.day}, {last.year}"

    @property
    def last_day(self) -> date:
        """The last day it covers in Portland time (``month_end`` is exclusive)."""
        return timezone.localdate(self.month_end) - timedelta(days=1)

    @property
    def is_whole_month(self) -> bool:
        """Whether it covers exactly one calendar month, as the monthly email always does."""
        first = timezone.localdate(self.month_start)
        return first.day == 1 and timezone.localdate(self.month_end) == _next_month(first)

    @property
    def period_label(self) -> str:
        """The Reports tab's heading (#1234): "October 2026" for a whole month, else :attr:`dates_label`."""
        return self.month_label if self.is_whole_month else self.dates_label

    @property
    def file_stamp(self) -> str:
        """The period in a filename: "2026-10", or "2026-09-01-to-2026-11-15" for any other range."""
        first = timezone.localdate(self.month_start)
        if self.is_whole_month:
            return f"{first:%Y-%m}"
        return f"{first.isoformat()}-to-{self.last_day.isoformat()}"

    @property
    def cubic_inches(self) -> Decimal:
        """All the period's kiln use: every maker's cubic inches (each ticket counts once, under its maker)."""
        return sum((row.cubic_inches for row in self.makers), Decimal(0))

    @property
    def has_firings(self) -> bool:
        """Whether any firing was unloaded in it (a report from :func:`kiln_use_period` may be all zeros)."""
        return bool(self.bisque_runs or self.glaze_runs)


def _next_month(day: date) -> date:
    """The first of the month after ``day``'s."""
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


def _ticket_clay(ticket: KilnTicket) -> str:
    """The clay row a ticket's kiln use goes under: the list clay's name, or Other for any Other clay."""
    if ticket.clay_other:
        return OTHER_CLAY
    if ticket.clay is not None:
        return ticket.clay.name
    return NO_CLAY


def _ticket_glazes(ticket: KilnTicket) -> list[str]:
    """Every glaze row a ticket counts under: each studio glaze on it, then Commercial, then Self made."""
    if ticket.firing_type != KilnTicket.FiringType.GLAZE:
        return []
    names: list[str] = []
    if ticket.glaze_studio:
        names.extend(glaze.name for glaze in ticket.studio_glazes.all())
    if ticket.glaze_commercial:
        names.append(COMMERCIAL_GLAZE)
    if ticket.glaze_self_made:
        names.append(SELF_MADE_GLAZE)
    return names


def _use_rows(use: dict[str, Decimal]) -> tuple[KilnUseRow, ...]:
    """Every row largest first, the catch-all rows (Other, Commercial) by their size too; ties by name."""
    return tuple(KilnUseRow(name=name, cubic_inches=use[name]) for name in sorted(use, key=lambda n: (-use[n], n)))


def kiln_use_report(month_start: datetime, month_end: datetime) -> KilnUseReport | None:
    """Sum one month of kiln use, or None when no firing was unloaded in it (nothing is sent).

    Runs are the firings unloaded in ``[month_start, month_end)``; pieces are the tickets fired
    in it. A piece sent back to the queue was never fired and a deleted ticket is gone, so
    neither counts. A ticket's kiln use is :attr:`KilnTicket.kiln_use`; one with a blank size
    adds its pieces and no volume and is counted in ``unmeasured_tickets``. A piece with several
    glazes counts its whole kiln use under each one.

    Args:
        month_start: Inclusive start, project timezone (``previous_month_window``).
        month_end: Exclusive end.

    Returns:
        The report, or None for a month with no firing unloaded.
    """
    runs = Counter(
        KilnFiring.objects.filter(unloaded_at__gte=month_start, unloaded_at__lt=month_end).values_list(
            "firing_type", flat=True
        )
    )
    if not runs:
        return None
    tickets = (
        KilnTicket.objects.filter(status=KilnTicket.Status.FIRED, fired_at__gte=month_start, fired_at__lt=month_end)
        .select_related("maker__user", "clay")
        .prefetch_related("studio_glazes", primary_emails("maker__user"))
        .order_by("pk")
    )
    maker_names: dict[int, str] = {}
    maker_pieces: Counter[int] = Counter()
    maker_use: defaultdict[int, Decimal] = defaultdict(Decimal)
    clay_use: defaultdict[str, Decimal] = defaultdict(Decimal)
    glaze_use: defaultdict[str, Decimal] = defaultdict(Decimal)
    unmeasured = 0
    for ticket in tickets:
        use = ticket.kiln_use
        if use is None:
            unmeasured += 1
            use = Decimal(0)
        maker_names[ticket.maker_id] = member_name(ticket.maker)
        maker_pieces[ticket.maker_id] += ticket.piece_count
        maker_use[ticket.maker_id] += use
        clay_use[_ticket_clay(ticket)] += use
        for glaze in _ticket_glazes(ticket):
            glaze_use[glaze] += use
    makers = sorted(maker_names, key=lambda pk: (-maker_use[pk], -maker_pieces[pk], maker_names[pk]))
    return KilnUseReport(
        month_start=month_start,
        month_end=month_end,
        bisque_runs=runs[KilnTicket.FiringType.BISQUE],
        glaze_runs=runs[KilnTicket.FiringType.GLAZE],
        pieces_fired=sum(maker_pieces.values()),
        unmeasured_tickets=unmeasured,
        makers=tuple(
            KilnUseRow(name=maker_names[pk], cubic_inches=maker_use[pk], pieces=maker_pieces[pk]) for pk in makers
        ),
        clays=_use_rows(clay_use),
        glazes=_use_rows(glaze_use),
    )


def kiln_use_period(start: datetime, end: datetime) -> KilnUseReport:
    """Any window's report for the Reports tab (#1234): :func:`kiln_use_report`, or all zeros
    when no firing was unloaded in it, so the page, the CSV and the print page say so instead
    of failing. The figures are always :func:`kiln_use_report`'s, so the page and the email agree.
    """
    report = kiln_use_report(start, end)
    if report is not None:
        return report
    return KilnUseReport(
        month_start=start,
        month_end=end,
        bisque_runs=0,
        glaze_runs=0,
        pieces_fired=0,
        unmeasured_tickets=0,
        makers=(),
        clays=(),
        glazes=(),
    )


def report_months(today: date | None = None, *, at_least: int = 12) -> list[date]:
    """The months the Reports tab's picker offers, newest first: this month back to the month
    of the first unloaded firing, and never fewer than ``at_least`` months.

    Each is the first of its month in Portland time.
    """
    this_month = (today if today is not None else timezone.localdate()).replace(day=1)
    first_unload = KilnFiring.objects.filter(unloaded_at__isnull=False).aggregate(first=Min("unloaded_at"))["first"]
    months = [this_month]
    oldest = timezone.localdate(first_unload).replace(day=1) if first_unload is not None else this_month
    while len(months) < at_least or months[-1] > oldest:
        last = months[-1]
        months.append(date(last.year - (last.month == 1), (last.month - 2) % 12 + 1, 1))
    return months


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def kiln_use_subject(report: KilnUseReport) -> str:
    """ "Kiln Use Overview: October 2026"."""
    return f"Kiln Use Overview: {report.month_label}"


def kiln_use_in_app_body(report: KilnUseReport) -> str:
    """The bell row: "October 2026: 3 bisque runs, 1 glaze run, 41 pieces fired."."""
    runs = f"{_count(report.bisque_runs, 'bisque run', 'bisque runs')}, {_count(report.glaze_runs, 'glaze run', 'glaze runs')}"
    return f"{report.month_label}: {runs}, {_count(report.pieces_fired, 'piece', 'pieces')} fired."


def kiln_use_email_context(report: KilnUseReport) -> dict[str, Any]:
    """What ``kiln/emails/kiln_use_report.{txt,html}`` render, with absolute links."""
    return {
        "report": report,
        "guild_url": f"{settings.MEMBER_BASE_URL}{kiln_home_url()}",
        "log_url": f"{settings.MEMBER_BASE_URL}{reverse('kiln:log')}",
    }


def send_kiln_use_report(report: KilnUseReport) -> None:
    """Email and bell the kiln crew (the kiln guild's lead and staff) one month's report.

    The period is the month, so a re-run, a manual Run now and a retry deliver nothing twice.
    """
    from core.events.registry import KILN_USE_REPORT_MONTHLY
    from core.events.senders import emit_with_email_shell

    context = kiln_use_email_context(report)
    emit_with_email_shell(
        KILN_USE_REPORT_MONTHLY,
        context={},
        subject=kiln_use_subject(report),
        text_template="kiln/emails/kiln_use_report.txt",
        html_template="kiln/emails/kiln_use_report.html",
        template_context=context,
        in_app_title="Kiln Use Overview",
        in_app_body=kiln_use_in_app_body(report),
        url=context["log_url"],
        period=f"kiln-use:{timezone.localdate(report.month_start):%Y-%m}",
    )
