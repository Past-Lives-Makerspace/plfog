"""Fines (#1676): the form an officer writes one on, the fine's page, and each move between its states.

Every rule is :mod:`billing.fines`'s; these views only read the request and answer. Writing one is a 403
to anyone who may not fine (:func:`membership.permissions.can_fine`). A fine itself is a 404 to anyone who
may not see it, so a guessed number says nothing, and a 403 to someone who may see it but not do that.

Fine Member in the member Actions menu (``hub/member_actions.py``) opens the form on ``?member=<pk>``, and on
``?guild=<pk>`` from a guild's page. The fine's page is also its invoice: a GET never charges, and Pay posts
to :func:`hub_fine_pay`, which opens Stripe Checkout.

:func:`hub_violation_register` lists every fine sent, for admins and the Guild Executor.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from billing import fines
from billing.models import Fine, FineRecompense
from core.htmx import wants_fragment
from hub.fine_forms import NO_GUILD, ContestForm, DecisionForm, FineForm, HoldForm
from hub.view_as import has_refund_authority
from membership.models import Guild, Member
from membership.permissions import actionable_members, can_fine, fining_guilds, is_effective_staff

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest

logger = logging.getLogger(__name__)

SENDING = "send"
REGISTER_PAGE_SIZE = 50
#: ``?period=`` on the violation register for the policy's rolling 6 months; anything else is every fine.
LAST_SIX_MONTHS = "6-months"


def _own_member(request: HttpRequest) -> Member:
    """The viewer's own member record, which every recorded move is signed with; 403 without one."""
    member = getattr(request.user, "member", None)
    if member is None:
        raise PermissionDenied
    return member


def _require_writer(request: HttpRequest) -> Member:
    """The member writing a fine; 403 unless they may fine someone somewhere."""
    if not (is_effective_staff(request) or fining_guilds(request).exists()):
        raise PermissionDenied
    return _own_member(request)


def _visible_fine(request: HttpRequest, pk: int) -> Fine:
    """The fine, when this viewer may see it; 404 otherwise."""
    fine = get_object_or_404(
        Fine.objects.select_related(
            "member__user", "guild", "issued_by", "source_of_authority", "approved_by", "decided_by"
        ),
        pk=pk,
    )
    if not fines.can_view(request, fine):
        raise Http404("No such fine.")
    return fine


def _private(response: HttpResponse) -> HttpResponse:
    """Keep a fine out of every cache, the browser's Back included."""
    patch_cache_control(response, private=True, no_store=True)
    return response


def _pk_param(request: HttpRequest, name: str) -> int | None:
    """``?<name>=<pk>`` as a number; None when it is not there. A 404 when it is not a number."""
    raw = request.GET.get(name, "")
    if not raw:
        return None
    if not raw.isdecimal():
        raise Http404(f"No such {name}.")
    return int(raw)


def _opening_values(request: HttpRequest, writer: Member) -> dict[str, Any]:
    """What the new form opens on: the member and guild the link named, each checked."""
    initial: dict[str, Any] = {}
    member_pk = _pk_param(request, "member")
    if member_pk is not None:
        people = actionable_members(request).active().exclude(pk=writer.pk)  # type: ignore[attr-defined]
        initial["member"] = get_object_or_404(people, pk=member_pk).pk
    if request.GET.get("guild") == NO_GUILD:
        if not can_fine(request, None):
            raise PermissionDenied
        initial["guild"] = NO_GUILD
        return initial
    guild_pk = _pk_param(request, "guild")
    if guild_pk is not None:
        guild = get_object_or_404(Guild, pk=guild_pk)
        if not can_fine(request, guild):
            raise PermissionDenied
        initial["guild"] = str(guild.pk)
    return initial


def _form_page(request: HttpRequest, form: FineForm, fine: Fine | None = None) -> HttpResponse:
    from hub.views import _get_hub_context

    picked = form["member"].value()
    member = form.fields["member"].queryset.filter(pk=picked).first() if str(picked or "").isdecimal() else None  # type: ignore[attr-defined]
    return _private(
        render(
            request,
            "hub/fines/form.html",
            {
                **_get_hub_context(request),
                "form": form,
                "fine": fine,
                "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
                **_history(member),
            },
        )
    )


def _save(request: HttpRequest, form: FineForm) -> HttpResponse:
    """Save a valid form as a draft, then send it when that was the button pressed."""
    try:
        fine = form.save_draft()
    except fines.FineError as error:
        messages.error(request, str(error))
        return redirect("hub_home") if form.instance.pk is None else redirect("hub_fine", pk=form.instance.pk)
    except IntegrityError:
        # The same form posted twice at once: the other post made the fine and is sending it.
        # An edit makes no row, so its error is never that.
        twin = None
        if form.instance.pk is None:
            twin = Fine.objects.filter(form_key=form.cleaned_data["form_key"], issued_by=form.writer).first()
        if twin is None:
            raise
        return redirect("hub_fine", pk=twin.pk)
    if form.sending:
        _send(request, fine)
    else:
        messages.success(request, "Saved as a draft. Nothing was sent.")
    return redirect("hub_fine", pk=fine.pk)


def _send(request: HttpRequest, fine: Fine) -> None:
    _say(request, lambda: fines.submit(fine))


def _say(request: HttpRequest, move: Callable[[], Fine]) -> None:
    """Make a move that may send the notice, and tell the viewer how it went."""
    try:
        moved = move()
    except fines.FineError as error:
        messages.error(request, str(error))
        return
    if moved.status == Fine.Status.AWAITING_APPROVAL:
        needs = "Another admin has to approve this fine before the notice goes out."
        if moved.told:
            messages.info(request, f"{needs} We emailed them.")
        else:
            messages.warning(request, f"{needs} We couldn't email one, so nobody has been asked yet.")
    else:
        messages.success(request, f"The notice was sent to {moved.member.display_name}.")


@login_required
@require_http_methods(["GET", "POST"])
def hub_fine_new(request: HttpRequest) -> HttpResponse:
    """Write a fine. A POST saves a draft, or sends the notice; the same form posted twice makes one fine."""
    writer = _require_writer(request)
    if request.method == "GET":
        return _form_page(request, FineForm(request=request, initial=_opening_values(request, writer)))
    form = FineForm(request.POST, request.FILES, request=request, sending=request.POST.get("action") == SENDING)
    if not form.is_valid():
        return _form_page(request, form)
    twin = Fine.objects.filter(form_key=form.cleaned_data["form_key"], issued_by=writer).first()
    if twin is not None:
        return redirect("hub_fine", pk=twin.pk)
    return _save(request, form)


@login_required
@require_http_methods(["GET", "POST"])
def hub_fine_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Edit a fine that was not sent yet. Its writer only; saving takes back any approval."""
    fine = _visible_fine(request, pk)
    if not fines.can_edit(request, fine):
        raise PermissionDenied
    if request.method == "GET":
        return _form_page(request, FineForm(instance=fine, request=request), fine)
    form = FineForm(
        request.POST, request.FILES, instance=fine, request=request, sending=request.POST.get("action") == SENDING
    )
    return _save(request, form) if form.is_valid() else _form_page(request, form, fine)


@login_required
@require_POST
def hub_fine_preview(request: HttpRequest) -> HttpResponse:
    """The form's live amount: the same split the saved fine gets, and whether an admin must approve it.

    Saves nothing. ``?fine=<pk>`` is the fine being edited, so it is not counted twice in its incident.
    """
    _require_writer(request)
    pk = _pk_param(request, "fine")
    fine = None if pk is None else _visible_fine(request, pk)
    if fine is not None and not fines.can_edit(request, fine):
        raise PermissionDenied
    form = FineForm(request.POST, instance=fine, request=request)
    form.is_valid()
    unknown = {
        "form_key",
        "tier",
        "guild",
        "named_fine",
        "nuisance_amount",
        "labor_hours",
        "parts_cost",
    } & form.errors.keys()
    context: dict[str, Any] = {"lines": []}
    if not unknown:
        lines = form.lines()
        draft = form.fine()
        draft.amount = fines.total(lines)
        payees = {"labor": draft.labor_payee, "parts": draft.parts_payee}
        guild_name = "" if draft.guild is None else draft.guild.name
        context = {
            "lines": [
                {
                    "line": line,
                    "amount": f"${line.amount:,.2f}",
                    "to": _paid_to(line, payees, guild_name),
                }
                for line in lines
            ],
            "total": draft.amount_display,
            "parts_unknown": draft.tier == Fine.Tier.DAMAGE and draft.parts_cost is None,
            # Its incident is known only once the member and the day are.
            "reasons": [] if {"member", "incident_date"} & form.errors.keys() else fines.approval_reasons(draft),
        }
    return _private(render(request, "hub/fines/_preview.html", context))


def _paid_to(line: fines.Line, payees: dict[str, Member | None], guild_name: str) -> str:
    if line.recipient_type == "guild":
        return guild_name
    if line.recipient_type == "admin":
        return "Admin"
    payee = payees[line.reason]
    return "Not named yet" if payee is None else payee.staff_label


def _history(member: Member | None) -> dict[str, Any]:
    return {"history_member": member, "history": [] if member is None else list(fines.recent_fines(member))}


@login_required
@require_GET
def hub_fine_history(request: HttpRequest) -> HttpResponse:
    """The picked member's fines from the last 6 months, for the officer writing another.

    Every guild's are listed, since the policy counts them all, but only the day, tier, amount and outcome:
    what happened stays with the people who may see that fine.
    """
    _require_writer(request)
    if not wants_fragment(request):
        return redirect("hub_fine_new")
    pk = _pk_param(request, "member")
    member = None if pk is None else get_object_or_404(actionable_members(request), pk=pk)
    return _private(render(request, "hub/fines/_history.html", _history(member)))


def _fine_page(
    request: HttpRequest,
    fine: Fine,
    *,
    decision_form: DecisionForm | None = None,
    refused_contest: ContestForm | None = None,
    refused_hold: HoldForm | None = None,
    payment_pending: bool = False,
) -> HttpResponse:
    """The fine's page; after a refused post, with that form, its errors and everything typed in it.

    ``payment_pending`` is the return from Stripe before Stripe has confirmed the payment.
    """
    from hub.views import _get_hub_context

    own = getattr(request.user, "member", None)
    is_fined = own is not None and own.pk == fine.member_id
    can_refund = has_refund_authority(request)
    if decision_form is None and fines.can_decide(request, fine):
        decision_form = DecisionForm(fine=fine)
    work = fine.recompense
    is_judge = fines.is_judge(request, fine)
    response = _private(
        render(
            request,
            "hub/fines/detail.html",
            {
                **_get_hub_context(request),
                "fine": fine,
                "basis": fines.basis(fine),
                "deadline": "" if fine.contest_deadline is None else fines.when_text(fine.contest_deadline),
                "sent_on": "" if fine.sent_at is None else fines.when_text(fine.sent_at),
                "is_fined": is_fined,
                "contest_open": fine.contest_open(),
                "contest_form": refused_contest or (ContestForm() if is_fined and fine.contest_open() else None),
                "contest_refused": refused_contest is not None,
                "outcome_line": fines.outcome_line(fine) if fine.decision else "",
                "splits": [] if is_fined else fine.splits.select_related("guild", "member"),
                "missing": list(fines.missing(fine).values()) if fine.is_unsent else [],
                "reasons": fines.approval_reasons(fine) if fine.is_unsent else [],
                "writer_may_edit": fine.is_unsent and fines.writer_may_edit(fine),
                "awaits_invoice": fine.awaits_invoice(),
                "work": work,
                "work_due": "" if work is None else fines.day_text(work.due_on),
                "work_settles_all": work is not None and fines.settles_all(fine, work),
                "work_line": "" if work is None else fines.work_line(fine, work),
                "hold_form": refused_hold
                or (HoldForm(fine=fine) if is_judge and not fines.hold_problem(fine) else None),
                "hold_refused": refused_hold is not None,
                "can_mark_work": is_judge and fine.is_held and fine.status != Fine.Status.CONTESTED,
                "damage_url": _damage_url(request, fine) if is_judge and work is not None else "",
                "is_reachable": fines.is_reachable(fine.member),
                "payment_pending": payment_pending,
                "refunds": fine.refunds.all(),
                "can_retry_refund": can_refund,
                "can_edit": fines.can_edit(request, fine),
                "can_send": fines.can_send(request, fine),
                "can_cancel": fine.contest_open() and fines.may_cancel(request, fine),
                "can_delete": fines.can_delete(request, fine),
                "seen": fines.version(fine),
                "can_approve": fines.can_approve(request, fine),
                "decision_form": decision_form,
            },
        )
    )
    if request.method == "POST":
        response["HX-Push-Url"] = reverse("hub_fine", args=[fine.pk])  # the post's own URL answers no reload
    return response


def _damage_url(request: HttpRequest, fine: Fine) -> str:
    """The Fine a Member form for damage the work caused, on this member and guild; "" to who may not send it."""
    if fine.member.status != Member.Status.ACTIVE or not can_fine(request, fine.guild):
        return ""
    return f"{reverse('hub_fine_new')}?member={fine.member_id}&guild={fine.guild_id or NO_GUILD}"


@login_required
@require_GET
def hub_fine(request: HttpRequest, pk: int) -> HttpResponse:
    """The fine's page: what the notice said, where it stands, and what this viewer may do about it."""
    return _fine_page(request, _visible_fine(request, pk))


@login_required
@require_GET
def hub_fine_photo(request: HttpRequest, pk: int) -> FileResponse:
    """The fine's photo, read from storage for whoever may see the fine; its storage URL is never given out."""
    fine = _visible_fine(request, pk)
    if not fine.photo:
        raise Http404("This fine has no photo.")
    response = FileResponse(fine.photo.open("rb"), content_type="image/jpeg")
    response["X-Content-Type-Options"] = "nosniff"
    patch_cache_control(response, private=True, no_store=True)
    return response


@login_required
@require_POST
def hub_fine_send(request: HttpRequest, pk: int) -> HttpResponse:
    """Send a draft's notice, or ask for approval first when it needs that."""
    fine = _visible_fine(request, pk)
    if fine.is_unsent and not fines.can_send(request, fine):
        raise PermissionDenied
    _send(request, fine)
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_approve(request: HttpRequest, pk: int) -> HttpResponse:
    """An admin approves a waiting fine as they saw it (``seen``), which sends its notice."""
    fine = _visible_fine(request, pk)
    if not is_effective_staff(request):
        raise PermissionDenied
    by = _own_member(request)
    _say(request, lambda: fines.approve(fine, by=by, seen=request.POST.get("seen", "")))
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a fine that was never sent."""
    fine = _visible_fine(request, pk)
    if fine.is_unsent and not fines.can_delete(request, fine):
        raise PermissionDenied
    try:
        fines.delete_unsent(fine)
    except fines.FineError as error:
        messages.error(request, str(error))
        return redirect("hub_fine", pk=pk)
    messages.success(request, "The draft was deleted. Nothing was sent.")
    return redirect("hub_home")


@login_required
@require_POST
def hub_fine_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """Its writer or an admin cancels a sent fine within its 48 hours, before the member contests it."""
    fine = _visible_fine(request, pk)
    if not fines.may_cancel(request, fine):
        raise PermissionDenied
    try:
        cancelled = fines.cancel(fine, by=_own_member(request))
    except fines.FineError as error:
        messages.error(request, str(error))
        return redirect("hub_fine", pk=pk)
    name = cancelled.member.display_name
    if cancelled.told:
        messages.success(request, f"Cancelled. We emailed {name} that they owe nothing.")
    elif not fines.has_working_email(cancelled.member):
        messages.success(
            request,
            f"Cancelled. {cancelled.member.finance_name} has no working account and email, so nobody was emailed.",
        )
    else:
        messages.warning(request, f"Cancelled, but we couldn't email {name}. Tell them they owe nothing.")
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_contest(request: HttpRequest, pk: int) -> HttpResponse:
    """The fined member contests, within 48 hours of the notice; anyone else who can see it gets a 403."""
    fine = _own_fine(request, pk)
    form = ContestForm(request.POST)
    if not form.is_valid():
        return _fine_page(request, fine, refused_contest=form)
    try:
        fines.contest(fine, text=form.cleaned_data["text"])
    except fines.FineError as error:
        form.add_error(None, str(error))
        return _fine_page(request, _visible_fine(request, pk), refused_contest=form)
    messages.success(request, "You contested this fine. You owe nothing until it is decided, and we'll email you.")
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_decide(request: HttpRequest, pk: int) -> HttpResponse:
    """The Guild Executor, or an admin when nobody holds that title, settles a contested fine or changes one that stands."""
    fine = _visible_fine(request, pk)
    if not fines.can_decide(request, fine):
        if fine.status == Fine.Status.DECIDED:
            messages.error(request, "This fine was already decided.")
            return redirect("hub_fine", pk=pk)
        raise PermissionDenied
    form = DecisionForm(request.POST, fine=fine)
    if not form.is_valid():
        return _fine_page(request, fine, decision_form=form)
    picked = form.cleaned_data
    try:
        decided = fines.decide(
            fine,
            by=_own_member(request),
            decision=picked["decision"],
            note=picked["note"],
            amount=picked["amount"],
        )
    except fines.FineError as error:
        messages.error(request, str(error))
    else:
        _say_told(request, decided, "Decided.")
        _warn_uninvoiced(request, decided)
        if decided.refund_refused:
            messages.error(request, "Stripe refused the refund. We told the Billing Administrators.")
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_hold(request: HttpRequest, pk: int) -> HttpResponse:
    """The source of authority approves a repair or other work instead of payment, which puts the fine on hold."""
    fine = _visible_fine(request, pk)
    if not fines.is_judge(request, fine):
        raise PermissionDenied
    problem = fines.hold_problem(fine)
    if problem:
        messages.error(request, problem)
        return redirect("hub_fine", pk=pk)
    form = HoldForm(request.POST, fine=fine)
    if not form.is_valid():
        return _fine_page(request, fine, refused_hold=form)
    agreed = {name: form.cleaned_data[name] for name in ("kind", "covers", "due_on", "note")}
    try:
        held = fines.hold(fine, by=_own_member(request), **agreed)
    except fines.FineError as error:
        messages.error(request, str(error))
    else:
        _say_told(request, held, "This fine is on hold.")
    return redirect("hub_fine", pk=pk)


@login_required
@require_POST
def hub_fine_mark_work(request: HttpRequest, pk: int, work_pk: int) -> HttpResponse:
    """The source of authority marks the work their page showed (``work_pk``) done, or not good enough."""
    fine = _visible_fine(request, pk)
    if not fines.is_judge(request, fine):
        raise PermissionDenied
    outcome = request.POST.get("outcome", "")
    if outcome not in FineRecompense.Outcome.values:
        raise SuspiciousOperation("Unknown outcome of the work.")
    try:
        marked = fines.mark_work(
            fine, by=_own_member(request), work_pk=work_pk, done=outcome == FineRecompense.Outcome.DONE
        )
    except fines.FineError as error:
        messages.error(request, str(error))
    else:
        _say_told(request, marked, "Marked.")
        _warn_uninvoiced(request, marked)
    return redirect("hub_fine", pk=pk)


def _say_told(request: HttpRequest, moved: Fine, done: str) -> None:
    messages.success(
        request, f"{done} We {'emailed' if moved.told else 'could not email'} {moved.member.display_name}."
    )


def _warn_uninvoiced(request: HttpRequest, moved: Fine) -> None:
    if moved.awaits_invoice():
        messages.warning(request, "The invoice did not go out. We try again every hour.")


@login_required
@require_GET
def hub_violation_register(request: HttpRequest) -> HttpResponse:
    """The violation register: every fine sent, for admins and the Guild Executor; a 403 to anyone else."""
    from hub.views import _get_hub_context

    if not fines.can_see_register(request):
        raise PermissionDenied
    last_six_months = request.GET.get("period") == LAST_SIX_MONTHS
    rows = fines.register(last_six_months=last_six_months)
    context = {
        **_get_hub_context(request),
        "last_six_months": last_six_months,
        "base_params": f"period={LAST_SIX_MONTHS}" if last_six_months else "",
        "page": Paginator(rows, REGISTER_PAGE_SIZE).get_page(request.GET.get("page")),
    }
    return _private(render(request, "hub/fines/register.html", context))


def _own_fine(request: HttpRequest, pk: int) -> Fine:
    """The fine, when the viewer is the member it fines; 403 to anyone else who may see it, 404 to the rest."""
    fine = _visible_fine(request, pk)
    if _own_member(request).pk != fine.member_id:
        raise PermissionDenied
    return fine


@login_required
@require_POST
def hub_fine_pay(request: HttpRequest, pk: int) -> HttpResponse:
    """The fined member pays: opens Stripe Checkout for what the fine comes to now."""
    fine = _own_fine(request, pk)
    try:
        return redirect(fines.start_checkout(fine))
    except fines.FineError as error:
        messages.error(request, str(error))
    except Exception:
        logger.exception("Fine %s: could not open Checkout.", pk)
        messages.error(request, "We couldn't open the payment page just now. Try again in a minute.")
    return redirect("hub_fine", pk=pk)


@login_required
@require_GET
def hub_fine_return(request: HttpRequest, pk: int) -> HttpResponse:
    """Where Stripe sends the member back after paying: asks Stripe at once, so the page normally reads Paid.

    Until Stripe has confirmed it, the page says so at this address, and a refresh asks again.
    """
    fine = _own_fine(request, pk)
    if fines.reconcile(fine):
        if fine.is_void:
            messages.info(request, "This fine was voided before your payment came in, so you get that money back.")
        elif fine.is_worked_off:
            messages.info(request, "The work on this fine had already settled it, so you get that money back.")
        else:
            messages.success(request, "Paid. Thank you. Your receipt is on its way.")
        return redirect("hub_fine", pk=pk)
    return _fine_page(request, fine, payment_pending=True)
