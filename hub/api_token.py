"""Settings > API (#1792): an admin makes, sees and revokes their own API token.

The token is DRF's ``rest_framework.authtoken`` ``Token``, one per user, the same one the API's
``TokenAuthentication`` reads, so revoking it here makes the old key answer 401 at once.

Who gets the tab is :func:`api_tab_allowed`: the ``IsFogAdmin`` rule (``api/permissions.py``: the
admin fog role or a superuser) and admin by the effective View As role. View As gives the admin
role only to an active member (or a superuser), so an invited, former, suspended or guest account
with the admin fog role gets no tab, and an admin previewing as a member or a guest neither sees
the tab nor mints a token from a POST sent while previewing.

The three actions POST to the Settings page itself, told apart by ``form_id`` like its other
forms. The full key is shown once: only the page answering a create or a replace carries it
(``api_token_key``), rendered straight from that POST, never stored in the session, a message, a log or
an activity row. Every later load shows its last five characters and its created date.

Sentry (``plfog/settings.py``) sends frame locals and template context, and its scrubber matches
whole names. So no ``Token`` instance (whose ``str`` is the key) is ever held here or put in the
context: the token is read as its created date and a tail cut in SQL, and the one fresh key lives
only under the name ``api_token_key`` (:data:`KEY_NAME`), which the scrubber's denylist carries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models.functions import Right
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

#: The one name a fresh key is held under, in a local or the template context. ``plfog/settings.py``
#: adds it to Sentry's scrubber denylist, so an error report carries "[Filtered]" in its place.
KEY_NAME = "api_token_key"


def _is_fog_admin(user: AbstractBaseUser | AnonymousUser) -> bool:
    """The ``IsFogAdmin`` rule: a superuser, or a linked Member with the admin fog role.

    A signed out visitor has neither (``user_settings`` never reaches here for one anyway).
    """
    if getattr(user, "is_superuser", False):
        return True
    return user.pk is not None and Member.objects.filter(user_id=user.pk, fog_role=Member.FogRole.ADMIN).exists()


def api_tab_allowed(request: HttpRequest) -> bool:
    """Whether this request gets the API tab and may create, revoke or replace a token.

    The ``IsFogAdmin`` rule on the signed in account, and admin by the effective View As role: a
    member who is not active has no admin role there, and a preview below admin hides the tab and
    refuses its POSTs. A superuser with no Member row passes both.
    """
    view_as: ViewAs = request.view_as  # type: ignore[attr-defined]  # ViewAsMiddleware sets it
    return view_as.is_admin and _is_fog_admin(request.user)


def settings_url() -> str:
    """The API tab's own address, where its forms post and its revoke lands."""
    return f"{reverse('hub_user_settings')}?tab={API_TAB}"


def handle_post(request: HttpRequest) -> tuple[str, HttpResponse | None]:
    """The API tab's branch of ``user_settings``: ``(api_token_key, response)``.

    Not an API tab POST: ``("", None)`` and the page carries on. A viewer without the tab: 403
    and nothing changes. Revoke, a create while a token already exists (a second submit), and a
    create or replace that lost a race to a concurrent one (the one token per user constraint)
    answer with a redirect back to the tab. Create and replace answer ``(key, None)`` so the page
    renders the key in this one response.
    """
    if request.method != "POST" or request.POST.get("form_id") not in FORM_IDS:
        return "", None
    if not api_tab_allowed(request):
        return "", HttpResponseForbidden("Only admins can manage an API token.")
    user = request.user
    form_id = request.POST["form_id"]
    try:
        with transaction.atomic():
            # Locks the row by its user, never reading the key (the token's primary key) into a local.
            had_token = bool(Token.objects.select_for_update().filter(user_id=user.pk).values_list("user_id"))
            if form_id == REVOKE:
                if had_token:
                    Token.objects.filter(user_id=user.pk).delete()
                    SiteActivity.log(SiteActivity.Kind.API_TOKEN_REVOKED, actor=user)
                    messages.success(request, "Token revoked.")
                return "", redirect(settings_url())
            if form_id == CREATE and had_token:
                return "", redirect(settings_url())
            Token.objects.filter(user_id=user.pk).delete()
            api_token_key = Token.objects.create(user=user).key
            kind = SiteActivity.Kind.API_TOKEN_REPLACED if had_token else SiteActivity.Kind.API_TOKEN_CREATED
            SiteActivity.log(kind, actor=user)
    except IntegrityError:
        return "", redirect(settings_url())
    return api_token_key, None


def tab_context(request: HttpRequest, *, allowed: bool, api_token_key: str) -> dict[str, object]:
    """The template's API tab context; empty values when the viewer has no tab.

    The saved token is read as its created date and its last characters only (``Right`` in SQL),
    so the live key is never in Python on a later load. ``api_token_key`` is the fresh key on a
    create or replace answer, else "".
    """
    saved = (
        Token.objects.filter(user_id=request.user.pk)
        .annotate(tail=Right("key", VISIBLE_TAIL))
        .values("created", "tail")
        .first()
        if allowed
        else None
    )
    return {
        "api_tab": allowed,
        "api_token_created": saved["created"] if saved else None,
        "api_token_tail": saved["tail"] if saved else "",
        KEY_NAME: api_token_key,
        "api_token_post_url": settings_url(),
        "api_guide_url": settings.API_GUIDE_URL,
    }


def keep_key_out_of_caches(response: HttpResponse, *, api_token_key: str) -> HttpResponse:
    """Mark the page holding a new key ``private, no-store``, so Back or a cache never brings it back."""
    if api_token_key:
        patch_cache_control(response, private=True, no_store=True)
    return response
