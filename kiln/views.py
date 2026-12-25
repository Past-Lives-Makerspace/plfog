"""Kiln ticket screens for makers, and the crew's Load the Kiln, Unload, Kiln Log, ticket view and lists (#691)."""

from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.htmx import wants_fragment
from core.reports import report_months
from kiln.exports import kiln_use_csv
from kiln.reports import kiln_report_page
from kiln.access import (
    KilnNav,
    Station,
    can_run_kiln,
    crew_required,
    kiln_home_url,
    kiln_open_required,
    maker_required,
    station_required,
)
from kiln.forms import (
    ACTION_COVER,
    ACTION_DRAFT,
    ACTION_REMOVE,
    DeleteTicketForm,
    KilnReportForm,
    KilnTicketForm,
    ListOptionForm,
    LoadKilnForm,
    ManualFlagForm,
    ReplyForm,
    StationMakerForm,
    TicketPhotoForm,
    UnloadForm,
)
from kiln.models import (
    ClayOption,
    GlazeOption,
    KilnFiring,
    KilnFlag,
    KilnReply,
    KilnTicket,
    ListOption,
    ListOptionNameTaken,
)
from kiln.services import (
    FiringAlreadyUnloaded,
    TicketDeleted,
    TicketNotEditable,
    add_crew_flag,
    add_ticket_photo,
    clear_flag,
    delete_ticket,
    firing_sheet,
    first_unload_at,
    in_kiln_firings,
    kiln_home,
    kiln_log,
    kiln_use_period,
    load_kiln,
    load_queue,
    post_reply,
    primary_emails,
    save_ticket,
    tickets_for,
    unload_kiln,
    unload_sheet,
)
from membership.models import Member

# How many firings the Kiln Log shows before "Show older firings" (about half a year of firings).
LOG_PAGE = 50

LIST_MODELS: dict[str, type[ListOption]] = {"clay": ClayOption, "glaze": GlazeOption}


def _member(request: HttpRequest) -> Member:
    member: Member = request.user.member  # type: ignore[union-attr]  # maker_required / crew_required ran
    return member


def _crew_tabs(**counts: int) -> dict[str, Any]:
    """What the crew's tab row needs: the counts on Load the Kiln and Unload (pass one the page already has)."""
    return {
        "is_crew": True,
        "waiting_count": counts["waiting_count"] if "waiting_count" in counts else KilnTicket.objects.waiting().count(),
        "unload_count": counts["unload_count"] if "unload_count" in counts else KilnFiring.objects.in_kiln().count(),
    }


@login_required
@kiln_open_required
@maker_required
def my_tickets(request: HttpRequest) -> HttpResponse:
    """A guest's My Tickets. Everyone else keeps their tickets on the Ceramics Guild's Kiln Tickets
    tab, so this sends them there (notification links and old bookmarks still say ``/kiln/``).

    On a kiln station (#1659) it is the blank start, "Whose piece is this?", and lists nothing.
    Opening it changes nothing (a GET may be a prefetch): a save or Start Over forgets the person,
    and picking someone replaces them.
    """
    if Station(request).active:
        return render(request, "kiln/station.html", {"form": StationMakerForm()})
    member = _member(request)
    show_older = request.GET.get("older") == "1"
    if member.status != Member.Status.GUEST:
        return redirect(kiln_home_url(older=show_older))
    home = kiln_home(
        member, show_older=show_older, runs_kiln=can_run_kiln(member), older_url=f"{reverse('kiln:mine')}?older=1"
    )
    context = {
        "home": home,
        "is_crew": home.runs_kiln,
        "kiln_tab": "mine",
        "waiting_count": home.waiting_count,
        "unload_count": home.unload_count,
    }
    return render(request, "kiln/my_tickets.html", context)


@login_required
@kiln_open_required
@maker_required
@station_required
@require_POST
def station_pick(request: HttpRequest) -> HttpResponse:
    """Choose whose piece the station files next (#1659), then open a new ticket for them."""
    form = StationMakerForm(request.POST)
    if not form.is_valid():
        return render(request, "kiln/station.html", {"form": form})
    Station(request).choose(form.maker())
    return redirect("kiln:new")


@login_required
@kiln_open_required
@maker_required
@station_required
@require_POST
def station_clear(request: HttpRequest) -> HttpResponse:
    """Start over: forget whoever the station was filing for and go back to the blank start."""
    Station(request).clear()
    return redirect("kiln:mine")


def _form_context(
    form: KilnTicketForm, ticket: KilnTicket | None, copied_from: KilnTicket | None, new_token: str, station: Station
) -> dict[str, Any]:
    photos = list(ticket.photos.all()) if ticket is not None else []
    return {
        "station_for": station.maker if station.active else None,
        "form": form,
        "ticket": ticket,
        "new_token": new_token,
        "photos": photos,
        "copied_from": copied_from,
        "flag_notes": KilnFlag.MAKER_NOTES,
        "photo_long_edge": settings.IMAGE_MAX_LONG_EDGE_GALLERY,
    }


def _after_save(
    request: HttpRequest, form: KilnTicketForm, ticket: KilnTicket, was_draft: bool, station: Station
) -> HttpResponse:
    """Where each button lands: the photo buttons back on the form, the rest on My Tickets, or on a
    station back at the blank start with nobody chosen."""
    if form.action in (ACTION_COVER, ACTION_REMOVE):
        return redirect(f"{reverse('kiln:edit', args=[ticket.pk])}#kiln-photos")
    if station.active:
        station.clear()
        name = ticket.maker.public_name
        text = f"Ticket {ticket.pk} is in the queue for {name}." if form.is_strict else f"Draft saved for {name}."
        messages.success(request, text)
        return redirect("kiln:mine")
    if form.is_strict:
        text = f"Ticket {ticket.pk} is in the queue." if was_draft else f"Ticket {ticket.pk} is updated."
        messages.success(request, text)
    else:
        messages.success(request, "Draft saved. Finish it any time from My Tickets.")
    return redirect(KilnNav(_member(request)).home_url)


def _handle_form(
    request: HttpRequest,
    ticket: KilnTicket | None,
    copied_from: KilnTicket | None,
    *,
    maker: Member,
    station: Station,
    new_token: str = "",
) -> HttpResponse:
    photo_pks = [p.pk for p in ticket.photos.all()] if ticket is not None else []
    instance = ticket if ticket is not None else KilnTicket(maker=maker)
    if request.method == "POST":
        was_draft = instance.status == KilnTicket.Status.DRAFT
        form = KilnTicketForm(
            request.POST,
            request.FILES,
            instance=instance,
            action=request.POST.get("action", ACTION_DRAFT),
            maker_photo_pks=photo_pks,
        )
        if form.is_valid():
            try:
                saved = save_ticket(form, maker)
            except TicketNotEditable:
                return _already_loaded(request, instance)
            except TicketDeleted:
                return _already_deleted(request, instance.pk)
            if station.active:
                station.started(saved.pk)
            return _after_save(request, form, saved, was_draft, station)
    else:
        initial = copied_from.copy_initial() if copied_from is not None else None
        form = KilnTicketForm(instance=instance, initial=initial, maker_photo_pks=photo_pks)
    return render(request, "kiln/ticket_form.html", _form_context(form, ticket, copied_from, new_token, station))


@login_required
@kiln_open_required
@maker_required
def ticket_new(request: HttpRequest) -> HttpResponse:
    """A new ticket, blank or copied from one of the maker's own (``?from=<pk>``).

    On a kiln station it is for the person chosen on "Whose piece is this?" (#1659), and with
    nobody chosen it goes back there. A station owns no ticket, so it has none to copy.
    """
    station = Station(request)
    maker = station.filing_for()
    if maker is None:
        return redirect("kiln:mine")
    copied_from = None
    source = request.GET.get("from", "")
    if source:
        if not source.isdigit():
            raise Http404("No such ticket.")
        copied_from = get_object_or_404(tickets_for(_member(request)), pk=int(source))
    # The form's token (#1246): its first photo may have started a draft already (even when the
    # reply never reached the page), so a save with that token writes onto that draft.
    if request.method != "POST":
        return _handle_form(request, None, copied_from, maker=maker, station=station, new_token=uuid.uuid4().hex)
    new_token = request.POST.get("new_token", "")[:64]
    key = f"kiln-new-{new_token}"
    started = KilnTicket.objects.started_draft(maker, request.session.get(key)) if new_token else None
    response = _handle_form(request, started, copied_from, maker=maker, station=station, new_token=new_token)
    if started is not None and response.status_code == 302:
        # Saved: the token is spent, so a copy of this page restored by Back starts its own ticket.
        request.session.pop(key, None)
    return response


@login_required
@kiln_open_required
@maker_required
def ticket_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Change a draft, or a ticket in the queue until the crew loads it. A kiln station changes only
    the tickets started for the person chosen now (#1659)."""
    station = Station(request)
    maker = station.filing_for()
    if maker is None:
        return redirect("kiln:mine")
    ticket = get_object_or_404(station.tickets(maker), pk=pk)
    if not ticket.is_editable:
        return _already_loaded(request, ticket)
    return _handle_form(request, ticket, None, maker=maker, station=station)


@login_required
@kiln_open_required
@maker_required
@require_POST
def ticket_photo_add(request: HttpRequest, pk: int | None = None) -> HttpResponse:
    """Store one photo the ticket form uploads as soon as it is picked (#1246), answered as JSON.

    The maker's own ticket only (``pk``), or, from a new ticket, a blank draft the first photo
    starts. A new ticket form sends its ``new_token`` with each upload and the session maps it to
    that draft, so a Retry after a lost reply adds to the draft instead of starting a second. The answer carries the stored tile and the ticket's edit and upload addresses, so
    the page keeps saving to that draft; a refused photo answers 400, a ticket loaded or
    deleted since the form opened 409, each with the words to show. On a kiln station the photo is
    the chosen person's (#1659), and with nobody chosen it is refused with a 409.
    """
    station = Station(request)
    maker = station.filing_for()
    if maker is None:
        return JsonResponse({"error": "Nobody is chosen for this ticket. Press Start Over."}, status=409)
    ticket = get_object_or_404(station.tickets(maker), pk=pk) if pk is not None else None
    form = TicketPhotoForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({"error": form.first_error}, status=400)
    new_key = f"kiln-new-{form.cleaned_data['new_token']}" if pk is None and form.cleaned_data["new_token"] else ""
    if new_key:
        ticket = KilnTicket.objects.started_draft(maker, request.session.get(new_key))
    try:
        photo = add_ticket_photo(maker, ticket, form.cleaned_data["photo"])
    except (TicketNotEditable, TicketDeleted):
        return JsonResponse({"error": "This ticket can no longer change, so the photo was not kept."}, status=409)
    if new_key:
        request.session[new_key] = photo.ticket_id
    if station.active:
        station.started(photo.ticket_id)
    number = photo.ticket.photos.count()
    return JsonResponse(
        {
            "tile": render_to_string("kiln/partials/_photo_tile.html", {"photo": photo, "number": number}),
            "edit_url": reverse("kiln:edit", args=[photo.ticket_id]),
            "upload_url": reverse("kiln:photo_add", args=[photo.ticket_id]),
        }
    )


def _already_loaded(request: HttpRequest, ticket: KilnTicket) -> HttpResponse:
    messages.info(request, "This piece is already in the kiln, so the ticket can no longer change.")
    if Station(request).active:
        return redirect("kiln:mine")
    return redirect("kiln:detail", pk=ticket.pk)


def _already_deleted(request: HttpRequest, pk: int) -> HttpResponse:
    messages.info(request, f"Ticket {pk} was deleted, so nothing was saved.")
    return redirect(KilnNav(_member(request)).home_url)


def _visible_ticket(member: Member, pk: int, *, crew: bool) -> KilnTicket:
    """A ticket the viewer may open (any, for the crew; their own, for a maker), or a 404."""
    tickets = (
        KilnTicket.objects.visible_to(member, crew=crew)
        .select_related("maker__user", "clay", "firing__loaded_by__user", "firing__unloaded_by__user")
        .prefetch_related(
            "photos",
            "studio_glazes",
            "flags__added_by",
            "flags__cleared_by",
            "replies__author__user",
            "replies__firing",
            primary_emails("maker__user"),
            primary_emails("firing__loaded_by__user"),
            primary_emails("firing__unloaded_by__user"),
            primary_emails("replies__author__user"),
        )
    )
    return get_object_or_404(tickets, pk=pk)


@login_required
@kiln_open_required
@maker_required
def ticket_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """One ticket. A maker sees their own; the crew see any, with every flag and the maker's contact."""
    member = _member(request)
    crew = can_run_kiln(member)
    ticket = _visible_ticket(member, pk, crew=crew)
    context = {
        "ticket": ticket,
        "photos": list(ticket.photos.all()),
        "replies": ticket.thread_replies(),
        "viewer": member,
        # A message refused a moment ago (a photo that did not pass) comes back in the box.
        "reply_form": ReplyForm(
            initial={"body": request.session.pop(_unsent_key(ticket), "")}, takes_photo=_takes_photo(ticket, member)
        ),
        "photo_max_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
        "photo_long_edge": settings.IMAGE_MAX_LONG_EDGE_GALLERY,
    }
    if crew:
        context["flag_form"] = ManualFlagForm()
        return render(request, "kiln/ticket_detail_crew.html", context)
    return render(request, "kiln/ticket_detail.html", context)


def _takes_photo(ticket: KilnTicket, member: Member) -> bool:
    """Only the crew writing on another maker's ticket may attach a photo (#1026); the maker's box is text only."""
    return ticket.maker_id != member.pk


def _unsent_key(ticket: KilnTicket) -> str:
    """Where a refused message waits in the session for the ticket page to put it back in the box."""
    return f"kiln-unsent-{ticket.pk}"


def _to_messages(ticket: KilnTicket) -> HttpResponse:
    return redirect(_messages_url(ticket))


@login_required
@kiln_open_required
@maker_required
@require_POST
def ticket_reply(request: HttpRequest, pk: int) -> HttpResponse:
    """Post to a ticket's thread: the maker on their own ticket, the crew on any."""
    member = _member(request)
    ticket = _visible_ticket(member, pk, crew=can_run_kiln(member))
    form = ReplyForm(request.POST, request.FILES, takes_photo=_takes_photo(ticket, member))
    if not form.is_valid():
        messages.error(request, form.first_error)
        # Keep what was typed: the page fills the box again, so only the photo needs picking again.
        request.session[_unsent_key(ticket)] = request.POST.get("body", "")
        return _to_messages(ticket)
    try:
        post_reply(ticket, member, form.cleaned_data["body"], photo=form.attached_photo)
    except TicketDeleted:
        return _deleted_meanwhile(request, ticket, "your message was not sent")
    messages.success(request, "Message sent.")
    return _to_messages(ticket)


def _changeable_reply(request: HttpRequest, pk: int, reply_pk: int) -> KilnReply:
    """A message on a ticket the viewer may open, that they may change: its author, or an admin (#1140).

    A ticket they cannot open, or a message not on it (or a deleted unload note), is a 404, like
    every page of the ticket; someone else's message on a ticket they can open is a 403.
    """
    from hub.thread_views import check_may_change

    member = _member(request)
    ticket = _visible_ticket(member, pk, crew=can_run_kiln(member))
    reply = next((r for r in ticket.thread_replies() if r.pk == reply_pk), None)
    if reply is None:
        raise Http404("No such message.")
    check_may_change(request, reply, sees_thread=True)
    return reply


def _render_reply(request: HttpRequest, pk: int, reply_pk: int, form: Any) -> HttpResponse:
    """One message as the ticket's thread draws it (``kiln/partials/_reply.html``), read again after the edit."""
    member = _member(request)
    ticket = _visible_ticket(member, pk, crew=can_run_kiln(member))
    reply = next((r for r in ticket.thread_replies() if r.pk == reply_pk), None)
    if reply is None:
        raise Http404("The message was deleted meanwhile.")
    return render(
        request,
        "kiln/partials/_reply.html",
        {
            "reply": reply,
            "ticket": ticket,
            "viewer": member,
            "refused_edit": form,
            "thread_next": _messages_url(ticket),
        },
    )


def _messages_url(ticket: KilnTicket) -> str:
    return f"{reverse('kiln:detail', args=[ticket.pk])}#kiln-messages"


@login_required
@kiln_open_required
@maker_required
@require_POST
def reply_edit(request: HttpRequest, pk: int, reply_pk: int) -> HttpResponse:
    """Edit a message on a ticket's thread, its text and its photo: its author, or an admin; tells nobody.

    An unload note's text and photo can be edited too; what happened and the outcome stay.
    """
    from hub.thread_views import edit_message

    reply = _changeable_reply(request, pk, reply_pk)
    return edit_message(
        request,
        reply,
        render_message=lambda form: _render_reply(request, pk, reply_pk, form),
        back=_messages_url(reply.ticket),
        body_max_length=KilnReply.BODY_MAX_LENGTH,
        auto_id=f"{reply.dom_id}-%s",
    )


@login_required
@kiln_open_required
@maker_required
@require_POST
def reply_delete(request: HttpRequest, pk: int, reply_pk: int) -> HttpResponse:
    """Delete a message from a ticket's thread for both sides: its author, or an admin; tells nobody.

    An unload note leaves the thread but keeps its row as the firing's exception record
    (:meth:`KilnReply.remove`), so the Kiln Log still counts the piece.
    """
    from hub.thread_views import delete_message

    reply = _changeable_reply(request, pk, reply_pk)
    return delete_message(request, reply, back=_messages_url(reply.ticket))


def _deleted_meanwhile(request: HttpRequest, ticket: KilnTicket, what: str) -> HttpResponse:
    """The ticket was deleted while the page was open: say so, and go where the ticket would have been."""
    member = _member(request)
    messages.info(request, f"Ticket {ticket.pk} was deleted, so {what}.")
    # A maker goes back to My Tickets; the crew on someone else's ticket to the queue.
    return redirect(KilnNav(member).home_url if ticket.maker_id == member.pk else "kiln:load")


@login_required
@kiln_open_required
@maker_required
@require_POST
def ticket_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a ticket at any status: the maker their own, the crew and site admins any.

    Another maker's ticket answers 404, like every page of it. Deleting someone else's ticket
    needs a note, which reaches its maker (:func:`kiln.services.delete_ticket`).
    """
    member = _member(request)
    ticket = get_object_or_404(KilnTicket.objects.visible_to(member, crew=can_run_kiln(member)), pk=pk)
    own = ticket.maker_id == member.pk
    form = DeleteTicketForm(request.POST, needs_note=not own)
    if not form.is_valid():
        messages.error(request, form.first_error)
        return redirect("kiln:detail", pk=ticket.pk)
    try:
        deleted = delete_ticket(ticket_pk=ticket.pk, by=member, note=form.cleaned_data["note"].strip())
    except TicketDeleted:
        messages.info(request, f"Ticket {ticket.pk} was already deleted.")
    else:
        messages.success(request, deleted.message)
    # The crew deleting a maker's ticket go back to the queue they came from; a maker to My Tickets.
    return redirect(KilnNav(member).home_url if own else "kiln:load")


@login_required
@kiln_open_required
@crew_required
@require_POST
def flag_add(request: HttpRequest, pk: int) -> HttpResponse:
    """The crew flag a ticket by hand, with a note only the crew see."""
    ticket = get_object_or_404(KilnTicket, pk=pk)
    form = ManualFlagForm(request.POST)
    if not form.is_valid():
        messages.error(request, form.first_error)
    else:
        try:
            add_crew_flag(ticket, form.cleaned_data["note"], by=_member(request))
        except TicketDeleted:
            return _deleted_meanwhile(request, ticket, "the flag was not added")
        messages.success(request, "Flag added. Only the crew can see it.")
    return redirect("kiln:detail", pk=ticket.pk)


@login_required
@kiln_open_required
@crew_required
@require_POST
def flag_clear(request: HttpRequest, pk: int, flag_pk: int) -> HttpResponse:
    """The crew checked a flag, automatic or by hand, and clear it."""
    flag = get_object_or_404(KilnFlag.objects.select_related("ticket"), pk=flag_pk, ticket_id=pk)
    try:
        clear_flag(ticket_pk=pk, flag_pk=flag.pk, by=_member(request))
    except TicketDeleted:
        return _deleted_meanwhile(request, flag.ticket, "the flag was not cleared")
    except KilnFlag.DoesNotExist:
        # A maker's edit dropped the automatic flag while the page was open.
        raise Http404("No such flag.") from None
    messages.success(request, "Flag cleared.")
    return redirect("kiln:detail", pk=pk)


# ---- loading the kiln ------------------------------------------------------------------


@login_required
@kiln_open_required
@crew_required
def load(request: HttpRequest) -> HttpResponse:
    """Load the Kiln: every waiting ticket as a photo tile; tick the ones going in and confirm."""
    if request.method == "POST":
        form = LoadKilnForm(request.POST)
        if not form.is_valid():
            messages.error(request, form.first_error)
            return redirect("kiln:load")
        firing_type = form.cleaned_data["firing_type"]
        result = load_kiln(
            firing_type=firing_type,
            ticket_pks=form.cleaned_data["tickets"],
            by=_member(request),
            pieces=form.cleaned_data["going_in"],
        )
        if result.firing is None:
            messages.error(request, result.message)
        else:
            messages.success(request, result.message)
        return redirect(f"{reverse('kiln:load')}?type={firing_type}")
    queue = load_queue()
    chosen = request.GET.get("type", "")
    firing_type = chosen if chosen in KilnTicket.FiringType.values else queue.longest_waiting_type
    context = {
        "queue": queue,
        "firing_type": firing_type,
        "next_number": KilnFiring.next_number(),
        "kiln_tab": "load",
        **_crew_tabs(waiting_count=len(queue.tickets)),
    }
    return render(request, "kiln/load.html", context)


# ---- unloading and the log -------------------------------------------------------------


@login_required
@kiln_open_required
@crew_required
def unload_list(request: HttpRequest) -> HttpResponse:
    """Unload: the firings still in the kiln, oldest load first."""
    firings = in_kiln_firings()
    context = {"firings": firings, "kiln_tab": "unload", **_crew_tabs(unload_count=len(firings))}
    return render(request, "kiln/unload_list.html", context)


@login_required
@kiln_open_required
@crew_required
def unload(request: HttpRequest, pk: int) -> HttpResponse:
    """One firing's tickets, all ticked; untick a piece that did not come out right, then Mark fired and notify."""
    firing = get_object_or_404(
        KilnFiring.objects.select_related("loaded_by__user").prefetch_related(primary_emails("loaded_by__user")),
        pk=pk,
    )
    if firing.is_unloaded:
        messages.info(request, f"{firing.name} is already unloaded.")
        return redirect("kiln:firing", pk=firing.pk)
    tickets = unload_sheet(firing)
    # Bound on the method, not on the data: a firing whose tickets were all deleted posts no rows.
    posted = request.method == "POST"
    form = UnloadForm(request.POST if posted else None, request.FILES if posted else None, tickets=tickets)
    if posted and form.is_valid():
        try:
            result = unload_kiln(
                firing_pk=firing.pk, exceptions=form.exception_notes, by=_member(request), shown=form.shown
            )
        except FiringAlreadyUnloaded as refused:
            messages.error(request, refused.message)
            return redirect("kiln:firing", pk=firing.pk)
        messages.success(request, result.message)
        return redirect("kiln:log")
    context = {
        "firing": firing,
        "form": form,
        "kiln_tab": "unload",
        "photo_max_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
        "photo_long_edge": settings.IMAGE_MAX_LONG_EDGE_GALLERY,
        **_crew_tabs(),
    }
    return render(request, "kiln/unload.html", context)


@login_required
@kiln_open_required
@crew_required
def log(request: HttpRequest) -> HttpResponse:
    """Kiln Log: every firing, newest first, with who loaded and unloaded it and how many pieces went in."""
    firings = kiln_log()
    show_older = request.GET.get("older") == "1"
    context = {
        "firings": firings if show_older else firings[:LOG_PAGE],
        "has_older": not show_older and len(firings) > LOG_PAGE,
        "kiln_tab": "log",
        **_crew_tabs(unload_count=sum(1 for f in firings if not f.is_unloaded)),
    }
    return render(request, "kiln/log.html", context)


@login_required
@kiln_open_required
@crew_required
def firing(request: HttpRequest, pk: int) -> HttpResponse:
    """One firing from the log: every piece that went in, and what the crew noted at the unload."""
    try:
        the_firing, rows = firing_sheet(pk)
    except KilnFiring.DoesNotExist:
        raise Http404("No such firing.") from None
    context = {"firing": the_firing, "rows": rows, "kiln_tab": "log", **_crew_tabs()}
    return render(request, "kiln/firing.html", context)


# ---- the crew's Reports tab (#1234) ----------------------------------------------------


def _report_form(request: HttpRequest) -> KilnReportForm:
    return KilnReportForm(request.GET, months=report_months(first_unload_at()))


def _back_to_reports(request: HttpRequest) -> HttpResponse:
    """A CSV or print link with a bad period goes to the Reports tab, which says what is wrong."""
    return redirect(f"{reverse('kiln:reports')}?{request.GET.urlencode()}")


@login_required
@kiln_open_required
@crew_required
def reports(request: HttpRequest) -> HttpResponse:
    """Reports: the Kiln Use Overview for last month, any other month, or a From and To range."""
    form = _report_form(request)
    page = kiln_report_page(kiln_use_period(*form.window)) if form.is_valid() else None
    context = {
        "form": form,
        "page": page,
        "report": page.report if page else None,
        "previous_month": form.step(-1),
        "next_month": form.step(1),
        "query": request.GET.urlencode(),
        "kiln_tab": "reports",
        **_crew_tabs(),
    }
    return render(request, "kiln/reports.html", context)


@login_required
@kiln_open_required
@crew_required
def reports_csv(request: HttpRequest) -> HttpResponse:
    """The chosen period as one CSV, every section in it."""
    form = _report_form(request)
    if not form.is_valid():
        return _back_to_reports(request)
    return kiln_use_csv(kiln_use_period(*form.window))


@login_required
@kiln_open_required
@crew_required
def reports_print(request: HttpRequest) -> HttpResponse:
    """The chosen period as a Letter page with no site navigation, for the browser to print or save as PDF."""
    form = _report_form(request)
    if not form.is_valid():
        return _back_to_reports(request)
    page = kiln_report_page(kiln_use_period(*form.window))
    return render(
        request, "kiln/report_print.html", {"page": page, "report": page.report, "printed_on": timezone.localdate()}
    )


# ---- the crew's lists ------------------------------------------------------------------


def _list_model(kind: str) -> type[ListOption]:
    if kind not in LIST_MODELS:
        raise Http404("No such list.")
    return LIST_MODELS[kind]


def _list_card_context(kind: str, error: str = "", saved_pk: int | None = None) -> dict[str, Any]:
    from django.db.models import Count

    model = _list_model(kind)
    options = list(model.objects.annotate(ticket_count=Count("tickets")).select_related("archived_by"))  # type: ignore[attr-defined]
    return {
        "kind": kind,
        "title": "Clay Bodies" if kind == "clay" else "Studio Glazes",
        "noun": "clay" if kind == "clay" else "glaze",
        "active": [o for o in options if o.archived_at is None],
        "archived": [o for o in options if o.archived_at is not None],
        "error": error,
        "saved_pk": saved_pk,
    }


@login_required
@kiln_open_required
@crew_required
def lists(request: HttpRequest) -> HttpResponse:
    """The clay and studio glaze lists every new ticket offers."""
    context = {
        "cards": [_list_card_context("clay"), _list_card_context("glaze")],
        "kiln_tab": "lists",
        **_crew_tabs(),
    }
    return render(request, "kiln/lists.html", context)


def _list_response(request: HttpRequest, kind: str, error: str = "", saved_pk: int | None = None) -> HttpResponse:
    """The refreshed card for htmx, or the Lists page for a plain form post."""
    if wants_fragment(request):
        return render(request, "kiln/partials/_list_card.html", {"card": _list_card_context(kind, error, saved_pk)})
    if error:
        messages.error(request, error)
    return redirect("kiln:lists")


def _first_error(form: ListOptionForm) -> str:
    return str(form.errors["name"][0])


@login_required
@kiln_open_required
@crew_required
@require_POST
def list_add(request: HttpRequest, kind: str) -> HttpResponse:
    """Add a clay or glaze to the end of its list."""
    model = _list_model(kind)
    form = ListOptionForm(request.POST, model=model)
    if not form.is_valid():
        return _list_response(request, kind, error=_first_error(form))
    option = model.objects.append(form.cleaned_data["name"])  # type: ignore[attr-defined]
    return _list_response(request, kind, saved_pk=option.pk)


@login_required
@kiln_open_required
@crew_required
@require_POST
def list_rename(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """Fix the spelling of an option. Tickets that use it show the new name."""
    model = _list_model(kind)
    option = get_object_or_404(model, pk=pk)
    form = ListOptionForm(request.POST, model=model, instance=option)
    if not form.is_valid():
        return _list_response(request, kind, error=_first_error(form))
    option.name = form.cleaned_data["name"]
    option.save(update_fields=["name"])
    return _list_response(request, kind, saved_pk=option.pk)


@login_required
@kiln_open_required
@crew_required
@require_POST
def list_archive(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """Take an option off new tickets. Old tickets keep showing it."""
    option = get_object_or_404(_list_model(kind), pk=pk)
    option.archive(by=_member(request))
    return _list_response(request, kind)


@login_required
@kiln_open_required
@crew_required
@require_POST
def list_restore(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """Offer an archived option on new tickets again."""
    option = get_object_or_404(_list_model(kind), pk=pk)
    try:
        option.restore()
    except ListOptionNameTaken:
        return _list_response(request, kind, error=f"{option.name} is already on the list.")
    return _list_response(request, kind)
