"""Settings > API (#1792): an admin makes, sees and revokes their own API token.

The token is DRF's ``rest_framework.authtoken`` ``Token``, one per user, the same one the API's
``TokenAuthentication`` reads, so revoking it here makes the old key answer 401 at once.

Who gets the tab is :func:`api_tab_allowed`: the ``IsFogAdmin`` rule (``api/permissions.py``: the
admin fog role or a superuser), honouring View As, so an admin previewing as a member or a guest
neither sees the tab nor mints a token from a POST sent while previewing.

The three actions POST to the Settings page itself, told apart by ``form_id`` like its other
forms. The full key is shown once: only the page answering a create or a replace carries it
(``new_key``), rendered straight from that POST, never stored in the session, a message, a log or
an activity row. Every later load shows its last five characters and its created date.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect
from django.utils.cache import patch_cache_control
from django.urls import reverse
from rest_framework.authtoken.models import Token

from core.models import SiteActivity
from membership.models import Member

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
    from django.http import HttpRequest

    from hub.view_as import ViewAs

API_TAB = "api"
CREATE = "api_token_create"
REVOKE = "api_token_revoke"
REPLACE = "api_token_replace"
FORM_IDS = frozenset({CREATE, REVOKE, REPLACE})

#: How many of the key's last characters the tab shows once the full key is gone.
VISIBLE_TAIL = 5


def _is_fog_admin(user: AbstractBaseUser | AnonymousUser) -> bool:
    """The ``IsFogAdmin`` rule: a superuser, or a linked Member with the admin fog role.

    A signed out visitor has neither (``user_settings`` never reaches here for one anyway).
    """
    if getattr(user, "is_superuser", False):
        return True
    return user.pk is not None and Member.objects.filter(user_id=user.pk, fog_role=Member.FogRole.ADMIN).exists()


def api_tab_allowed(request: HttpRequest) -> bool:
    """Whether this request gets the API tab and may create, revoke or replace a token.

    The ``IsFogAdmin`` rule on the signed in account, unless an admin is previewing a role below
    admin through View As: the preview hides the tab and refuses its POSTs.
    """
    if not _is_fog_admin(request.user):
        return False
    view_as: ViewAs = request.view_as  # type: ignore[attr-defined]  # ViewAsMiddleware sets it
    return view_as.is_admin or not view_as.is_previewing


def settings_url() -> str:
    """The API tab's own address, where its forms post and its revoke lands."""
    return f"{reverse('hub_user_settings')}?tab={API_TAB}"


def handle_post(request: HttpRequest) -> tuple[str, HttpResponse | None]:
    """The API tab's branch of ``user_settings``: ``(new_key, response)``.

    Not an API tab POST: ``("", None)`` and the page carries on. A viewer without the tab: 403
    and nothing changes. Revoke, and a create while a token already exists (a second submit),
    answer with a redirect back to the tab. Create and replace answer ``(key, None)`` so the page
    renders the key in this one response.
    """
    if request.method != "POST" or request.POST.get("form_id") not in FORM_IDS:
        return "", None
    if not api_tab_allowed(request):
        return "", HttpResponseForbidden("Only admins can manage an API token.")
    user = request.user
    form_id = request.POST["form_id"]
    with transaction.atomic():
        existing = Token.objects.select_for_update().filter(user_id=user.pk).first()
        if form_id == REVOKE:
            if existing is not None:
                existing.delete()
                SiteActivity.log(SiteActivity.Kind.API_TOKEN_REVOKED, actor=user)
                messages.success(request, "Token revoked.")
            return "", redirect(settings_url())
        if form_id == CREATE and existing is not None:
            return "", redirect(settings_url())
        if existing is not None:
            existing.delete()
        token = Token.objects.create(user=user)
        kind = SiteActivity.Kind.API_TOKEN_REPLACED if existing is not None else SiteActivity.Kind.API_TOKEN_CREATED
        SiteActivity.log(kind, actor=user)
    return token.key, None


def tab_context(request: HttpRequest, *, allowed: bool, new_key: str) -> dict[str, object]:
    """The template's API tab context; empty values when the viewer has no tab."""
    token = Token.objects.filter(user_id=request.user.pk).first() if allowed else None
    return {
        "api_tab": allowed,
        "api_token": token,
        "api_token_tail": token.key[-VISIBLE_TAIL:] if token is not None else "",
        "api_token_new_key": new_key,
        "api_token_post_url": settings_url(),
        "api_guide_url": settings.API_GUIDE_URL,
    }


def keep_key_out_of_caches(response: HttpResponse, *, new_key: str) -> HttpResponse:
    """Mark the page holding a new key ``private, no-store``, so Back or a cache never brings it back."""
    if new_key:
        patch_cache_control(response, private=True, no_store=True)
    return response
