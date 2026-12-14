"""The admin Feedback inbox at /manage/feedback/ (#693).

Every request sent from the Feedback page, filterable by category, status and Member replied,
and a page per request where an admin reads and answers its comment thread, sets its status and
keeps the GitHub issue link. Opening that page marks the request seen, which clears its Member
replied pill. Admin only (``@fog_admin_required``), except that a request's assignee (#1678) may
open that one request's page and comment on it: those two views check it inline
(:func:`_admin_or_assignee`). Saves are plain POSTs that redirect back with a message, which the
hub shows as a toast. The inbox's query string rides along to the request page and back, so Back
to inbox keeps the filters.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from classes.table import prepare_table
from core.models import FeedbackRequest, FeedbackRequestError
from hub.forms import FeedbackAssignForm, FeedbackCommentForm, FeedbackRequestAdminForm, FeedbackResolveForm
from hub.view_as import fog_admin_required
from hub.views import _get_hub_context
from membership.permissions import is_actual_admin

if TYPE_CHECKING:
    from django.contrib.auth.models import User

_SORTABLE = frozenset({"created_at", "subject", "category", "status"})


def _told(feedback_request: FeedbackRequest, actor: User, notified: bool) -> str:
    """Who heard about what an admin just did, as the toast's second sentence, or nothing.

    The sender, unless the admin is the sender: then their comment went to the other Webmasters.
    """
    if not notified:
        return ""
    if actor.pk == feedback_request.user_id:
        return " The Webmasters were notified."
    return f" {feedback_request.sender_label} was notified."


def _saved_message(feedback_request: FeedbackRequest, actor: User, notified: bool) -> str:
    """The toast after a save: who heard about it, if anyone."""
    return "Saved." + _told(feedback_request, actor, notified)


def _request_url(feedback_request: FeedbackRequest, query: str) -> str:
    """This request's admin page, keeping the inbox's filters in the query string."""
    url = reverse("hub_admin_feedback_request", args=[feedback_request.pk])
    return f"{url}?{query}" if query else url


@fog_admin_required
def hub_admin_feedback_inbox(request: HttpRequest) -> HttpResponse:
    """Every feedback request, newest first, filterable by category and status."""
    category = request.GET.get("category", "")
    status = request.GET.get("status", "")
    replied = request.GET.get("replied", "") == "1"
    rows = FeedbackRequest.objects.select_related("user__member", "assignee__member")
    if category in FeedbackRequest.Category.values:
        rows = rows.filter(category=category)
    if status in FeedbackRequest.Status.values:
        rows = rows.filter(status=status)
    elif status == "closed_all":
        rows = rows.closed()
    elif status != "all":
        status = ""  # the default view, and what any unknown value falls back to
        rows = rows.open()
    if replied:
        rows = rows.member_replied()
    table = prepare_table(
        request,
        rows,
        search_fields=[],
        default_sort="created_at",
        default_dir="desc",
        sortable=_SORTABLE,
    )
    return render(
        request,
        "hub/admin/feedback_inbox.html",
        {
            **_get_hub_context(request),
            "page": table["page"],
            "sort": table["sort"],
            "sort_dir": table["sort_dir"],
            "base_params": table["base_params"],
            "filters": {"category": category, "status": status, "replied": replied},
            "categories": FeedbackRequest.Category.choices,
            "statuses": FeedbackRequest.Status.choices,
            "views": [("", "Open"), ("closed_all", "All closed"), ("all", "All statuses")],
            "is_filtered": bool(category or status or replied),
            "inbox_query": request.GET.urlencode(),
        },
    )


def _request_page(
    request: HttpRequest,
    feedback_request: FeedbackRequest,
    *,
    form: FeedbackRequestAdminForm | None = None,
    comment_form: FeedbackCommentForm | None = None,
    assign_form: FeedbackAssignForm | None = None,
) -> HttpResponse:
    """Render a request's page, with any form bound when its post was refused.

    An admin gets every card. An assignee who is not an admin gets From, Assigned To and the
    Conversation only, so the admin forms (and the picker's list of every account) are not built.
    """
    is_admin = is_actual_admin(request)
    context = {
        **_get_hub_context(request),
        "feedback_request": feedback_request,
        "is_admin": is_admin,
        "sender_member": getattr(feedback_request.user, "member", None),
        "comment_form": comment_form or FeedbackCommentForm(),
        "inbox_query": request.GET.urlencode(),
    }
    if is_admin:
        context |= {
            "form": form or FeedbackRequestAdminForm(feedback_request=feedback_request),
            "assign_form": assign_form or FeedbackAssignForm(),
            "open_assign_modal": assign_form is not None,
            "not_a_bug_form": FeedbackResolveForm.for_not_a_bug(),
            "close_form": FeedbackResolveForm.for_close(),
        }
    return render(request, "hub/admin/feedback_request.html", context)


def _get_request(pk: int) -> FeedbackRequest:
    """The request with its sender, assignee and whole thread loaded, or a 404."""
    return get_object_or_404(
        FeedbackRequest.objects.select_related("user__member", "assignee__member").with_thread(), pk=pk
    )


def _admin_or_assignee(request: HttpRequest, feedback_request: FeedbackRequest) -> bool:
    """An actual admin, or this request's assignee (#1678); a View As preview neither grants nor revokes."""
    return is_actual_admin(request) or feedback_request.is_assigned_to(cast("User", request.user))


@login_required
def hub_admin_feedback_request(request: HttpRequest, pk: int) -> HttpResponse:
    """One request: its sender, assignee, thread and comment box, and the admin's status, comment and link.

    Checks inline: an actual admin, or the request's assignee, who may read it and comment but
    never save the status form (403). Every other account gets a 403. An admin opening it marks
    the request seen by staff, which clears the inbox's Member replied pill.
    """
    feedback_request = _get_request(pk)
    if not _admin_or_assignee(request, feedback_request):
        return HttpResponseForbidden("Admin access required.")
    is_admin = is_actual_admin(request)
    if is_admin:
        feedback_request.mark_seen_by_staff()
    if request.method != "POST":
        return _request_page(request, feedback_request)
    if not is_admin:
        return HttpResponseForbidden("Admin access required.")
    form = FeedbackRequestAdminForm(request.POST, feedback_request=feedback_request)
    if not form.is_valid():
        return _request_page(request, feedback_request, form=form)
    notified = feedback_request.apply_admin_update(
        status=form.cleaned_data["status"],
        comment=form.cleaned_data["comment"],
        github_issue_url=form.cleaned_data["github_issue_url"],
        actor=cast("User", request.user),
    )
    messages.success(request, _saved_message(feedback_request, cast("User", request.user), notified))
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


@login_required
@require_POST
def hub_admin_feedback_comment(request: HttpRequest, pk: int) -> HttpResponse:
    """Post an admin's or the assignee's comment, with photos, on a request's thread; the sender is always told.

    Checks inline: an actual admin, or the request's assignee, else 403.
    """
    feedback_request = _get_request(pk)
    if not _admin_or_assignee(request, feedback_request):
        return HttpResponseForbidden("Admin access required.")
    comment_form = FeedbackCommentForm(request.POST, request.FILES)
    if not comment_form.is_valid():
        return _request_page(request, feedback_request, comment_form=comment_form)
    author = cast("User", request.user)
    comment = feedback_request.add_comment(
        author=author, body=comment_form.cleaned_data["body"], photos=comment_form.cleaned_data["photos"]
    )
    messages.success(request, "Sent." + comment.told_sentence())
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


@fog_admin_required
@require_POST
def hub_admin_feedback_assign(request: HttpRequest, pk: int) -> HttpResponse:
    """Assign the request to the person picked, or change who has it, and email them (#1678).

    A name that matches nobody reopens the modal with the error. Assigning yourself, or the
    person who already has it, emails nobody (:meth:`FeedbackRequest.assign`).
    """
    feedback_request = _get_request(pk)
    form = FeedbackAssignForm(request.POST)
    if not form.is_valid():
        return _request_page(request, feedback_request, assign_form=form)
    emailed = feedback_request.assign(assignee=form.cleaned_data["assignee"], actor=cast("User", request.user))
    told = " They were emailed." if emailed else ""
    messages.success(request, f"Assigned to {feedback_request.assignee_label}.{told}")
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


@fog_admin_required
@require_POST
def hub_admin_feedback_unassign(request: HttpRequest, pk: int) -> HttpResponse:
    """Take the request back from its assignee; nobody is told."""
    feedback_request = get_object_or_404(FeedbackRequest, pk=pk)
    feedback_request.assign(assignee=None, actor=cast("User", request.user))
    messages.success(request, "Unassigned.")
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


@fog_admin_required
@require_POST
def hub_admin_feedback_mark_live(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark a request Live (Fixed for a bug) in one click, for anything shipped without a fragment.

    General feedback stays Received, so it is refused with the model's message.
    """
    feedback_request = get_object_or_404(FeedbackRequest.objects.select_related("user__member"), pk=pk)
    try:
        notified = feedback_request.mark_live(actor=cast("User", request.user))
    except FeedbackRequestError as refusal:
        messages.error(request, str(refusal))
    else:
        messages.success(request, _saved_message(feedback_request, cast("User", request.user), notified))
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


def _resolve(request: HttpRequest, pk: int, *, not_a_bug: bool) -> HttpResponse:
    """Post Not a bug or Close with its comment in one save and one notice; a refusal is a message."""
    feedback_request = get_object_or_404(FeedbackRequest.objects.select_related("user__member"), pk=pk)
    actor = cast("User", request.user)
    form = FeedbackResolveForm(request.POST)
    form.is_valid()  # one optional text field: it always cleans
    comment = form.cleaned_data["comment"]
    try:
        if not_a_bug:
            notified = feedback_request.mark_not_a_bug(actor=actor, comment=comment)
        else:
            notified = feedback_request.close(actor=actor, comment=comment)
    except FeedbackRequestError as refusal:
        messages.error(request, str(refusal))
    else:
        messages.success(request, _saved_message(feedback_request, actor, notified))
    return redirect(_request_url(feedback_request, request.GET.urlencode()))


@fog_admin_required
@require_POST
def hub_admin_feedback_not_a_bug(request: HttpRequest, pk: int) -> HttpResponse:
    """Close a bug report as Not a bug with the required comment telling the sender the right way."""
    return _resolve(request, pk, not_a_bug=True)


@fog_admin_required
@require_POST
def hub_admin_feedback_close(request: HttpRequest, pk: int) -> HttpResponse:
    """Close any request, general feedback included, with an optional comment."""
    return _resolve(request, pk, not_a_bug=False)
