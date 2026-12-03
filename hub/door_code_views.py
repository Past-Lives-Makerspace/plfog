"""The Door Code's Change save at /manage/door-code/ (#813).

Admin only (``@fog_admin_required``, the actual role, so a view as preview can neither grant
nor revoke it). A plain POST from the door-code-change modal that lands back on Home with a message, shown
as a toast: the refusal for a blank code, and a save of the code already stored. A changed code
drafts its announcement to every member and lands the admin on that draft in the composer to
preview and send (#1416).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from hub.door_code import DoorCodeForm
from hub.view_as import fog_admin_required

if TYPE_CHECKING:
    from django.contrib.auth.models import User


# The toast for a save of the code already stored, and for a changed code that drafted its announcement (#1416).
SAVED_MESSAGE = "Door code saved. Members see it now."
DRAFTED_MESSAGE = f"{SAVED_MESSAGE} This is its announcement to every member: preview it, then send."


def _my_home() -> str:
    """My Home: the Door Code lives there, and an admin's Home opens on the Admin tab (#1360)."""
    return f"{reverse('hub_home')}?tab=mine"


@fog_admin_required
@require_POST
def hub_admin_door_code(request: HttpRequest) -> HttpResponse:
    """Save a new door code for every member and open its drafted announcement, or refuse it with the form's message."""
    form = DoorCodeForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(str(error) for error in form.errors["door_code"]))
        return redirect(_my_home())
    user: User = request.user  # type: ignore[assignment]  # @fog_admin_required guarantees a User
    draft = form.save(by=user, now=timezone.now())
    if draft is None:
        messages.success(request, SAVED_MESSAGE)
        return redirect(_my_home())
    messages.success(request, DRAFTED_MESSAGE)
    return redirect("hub_compose_resume", draft_pk=draft.pk)
