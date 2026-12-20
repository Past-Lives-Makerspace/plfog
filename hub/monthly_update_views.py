"""The Monthly Update page (#1778, was the Release Update page of #922) and its email's stop page.

The page opens a draft of last month's lines (:class:`hub.forms.MonthlyUpdateForm`). A POST with one
of :data:`hub.views._RELEASE_ACTIONS` previews the email as one role gets it, sends that copy to the
admin as a test, or queues the send to every activated member whose roles match a kept line; anything
else opens a fresh draft. One send per month: once last month's update is in the delivery ledger, the
page says when it went out in place of Send. When that send stopped short of someone it was for, the
preview offers to send to the ones who didn't get it, on the same month's period; otherwise a Send
posted anyway queues nothing. The send is a task (:func:`core.monthly_update.send_monthly_update`), so a
fan out to every member never runs inside the request.

The stop page is where the email's footer link and the one click ``List-Unsubscribe`` header go. The
token signs the event key and the address the email went to
(:func:`core.email_prefs.read_event_stop_token`). A GET or HEAD only shows a button, so a mail scanner
that opens links turns off nothing; a POST turns off that event's email for the account owning the
address and says so. The POST from a mail client carries no CSRF token: the signed token is the
authority, and all it can do is turn off one email for one account. A link this site did not sign, or
one naming an address or an event no longer here, is a 404.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.email_prefs import StopLink, read_event_stop_token, user_for_email
from core.events.registry import MONTHLY_UPDATE, get_event
from core.monthly_update import PREVIEW_ROLES, preview_tabs, send_monthly_update, send_period, sent_record
from core.tasks import enqueue_on_commit
from hub.forms import MonthlyUpdateForm
from hub.view_as import fog_admin_required
from hub.views import _RELEASE_ACTIONS, _get_hub_context

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.http import HttpRequest, HttpResponse


def _act(request: HttpRequest, form: MonthlyUpdateForm, action: str) -> HttpResponse | dict[str, Any] | None:
    """Carry out a valid form's ``action``: a redirect for Send, else the preview (``None`` when the role gets nothing)."""
    from core.email import send

    update = form.update()
    if action == "announce_send":
        sent = sent_record()
        missing = update.missing_count(send_period()) if sent is not None else 0
        if sent is not None and not missing:
            # Everyone already has this month's update: a second send would deliver nothing, so it is not queued.
            messages.info(request, sent.sentence)
            return redirect("hub_announcements")
        # A first send, or the rest of one that stopped part way: the same month's period, so the
        # ledger skips everyone who already got it.
        enqueue_on_commit(send_monthly_update, update.as_json(), send_period())
        if sent is None:
            count = update.audience_count()
            messages.success(request, f"Sending the Monthly Update to {count} member{'' if count == 1 else 's'}.")
        else:
            messages.success(request, f"Sending the Monthly Update to the {missing} who didn't get it.")
        return redirect("hub_announcements")
    role = form.cleaned_data["preview_role"]
    stop_link = StopLink.for_event(MONTHLY_UPDATE)
    rendered = update.render(preview_tabs(role), stop_link)
    if rendered is None:
        form.add_error("preview_role", f"No kept line is for a {PREVIEW_ROLES[role].lower()}, so they get no email.")
        return None
    html, text = rendered
    if action == "announce_test":
        admin_user = cast("User", request.user)  # @fog_admin_required guarantees a signed in admin
        send(
            to=admin_user.email,
            subject=update.subject,
            trigger_kind="monthly_update.test",
            text_body=text,
            html_body=html,
            best_effort=True,
            stop_link=stop_link,
        )
        messages.success(request, f"Test sent to {admin_user.email}. Check your inbox.")
    return {
        "html": html,
        "text": text,
        "count": update.audience_count(),
        "subject": update.subject,
        "preheader": update.preheader,
        "role": PREVIEW_ROLES[role],
        # Once the month went out: how many it is still owed to (0 hides the button).
        "missing": update.missing_count(send_period()) if sent_record() is not None else None,
    }


@fog_admin_required
def monthly_update(request: HttpRequest) -> HttpResponse:
    """The Monthly Update page: a fresh draft on a GET, or a preview, a test or a send on a POST."""
    action = request.POST.get("action") if request.method == "POST" else None
    preview: dict[str, Any] | None = None
    if action in _RELEASE_ACTIONS:
        form = MonthlyUpdateForm(request.POST)
        if form.is_valid():
            outcome = _act(request, form, cast(str, action))
            if isinstance(outcome, dict):
                preview = outcome
            elif outcome is not None:
                return outcome
    else:
        form = MonthlyUpdateForm.fresh()
    return render(
        request,
        "hub/email_members_release.html",
        {**_get_hub_context(request), "release_form": form, "release_preview": preview, "monthly_sent": sent_record()},
    )


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def email_stop(request: HttpRequest, token: str) -> HttpResponse:
    """Show the Unsubscribe button, or turn off the event's email on a POST."""
    from core.events.preferences import turn_off_email

    payload = read_event_stop_token(token)
    user = user_for_email(payload[1]) if payload is not None else None
    if payload is None or user is None:
        raise Http404("This link is not valid.")
    try:
        event = get_event(payload[0])
    except KeyError:
        raise Http404("This link is not valid.") from None
    stopped = request.method == "POST"
    if stopped:
        turn_off_email(cast("User", user), event.key)
    return render(request, "hub/email_stop.html", {"label": event.label, "stopped": stopped})
