"""A named admin's API token works on every portal page and button (#1899).

``/api/v1/`` covers a small part of the portal. A request to any other address that carries
``Authorization: Token <key>`` runs that same view as the token's person, so the permission checks,
validation, emails and Discord posts are the ones a click gets, and the answer comes back as JSON
(:mod:`core.portal_answer`).

Who may: an account whose user id is in ``settings.PORTAL_TOKEN_USER_IDS`` (an environment variable,
so neither an admin nor a leaked token can widen it) that also passes ``IsFogAdmin`` at the time of
the call. Anyone else gets a 403, an unknown token a 401, and no view runs.

What makes it safe:

- A request with no token header, and everything under ``/api/``, passes straight through.
- A token request is judged by its token alone. Every cookie is dropped before anything reads one, so
  a browser's session, View As preview or kiosk key never mixes in.
- The session is Django's signed cookie store with its cookie never sent: views may write to it, and
  nothing is saved or signed in afterwards. No answer sets a cookie.
- CSRF is skipped only by the flag set after the token, the list and the admin rule all passed. The
  browser never adds this header by itself, which is what the CSRF check is there to tell apart.
- The key is taken off the request before any other code sees it and held only under the name
  ``api_token_key``, which Sentry's scrubber filters (``hub/api_token.py``).
- A token never becomes a login or a new token: :data:`REFUSED_AREAS` stay closed, and so do the
  portal's own password pages (:data:`REFUSED_WRITES`) and an admin's sign in emails
  (:data:`ADMIN_EMAIL_WRITES`). ``tests/core/portal_token_spec.py`` fails when a new password or email
  route is not sorted into these or its list of harmless ones.

Every call by a known account writes a :class:`core.models.PortalTokenCall`. An accepted call's row is
written before the view runs, so it is there whatever the view does; without the row nothing runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.db import DatabaseError
from django.db.models import Q
from django.urls import Resolver404, resolve

from core.form_refusals import watching
from core.portal_answer import SAFE_METHODS, json_answer, refusal

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.http import HttpRequest, HttpResponseBase
    from rest_framework.request import Request
    from rest_framework.views import APIView

    from core.models import PortalTokenCall

logger = logging.getLogger(__name__)

#: The REST API reads tokens itself (DRF).
API_PREFIX = "/api/"

#: Closed to every token, with why. ``/auth/`` hands a signed in visitor over to our other host as a
#: new browser login (``core.views.relay_issue``).
REFUSED_AREAS: dict[str, str] = {
    "/accounts/": "Sign in, passwords and email addresses are changed by a person in the portal, not by a token.",
    "/admin/": "Django admin is closed to tokens.",
    "/auth/": "Handing a sign in to another site is closed to tokens.",
    "/o/": "Single sign-on is closed to tokens.",
}
#: Views outside those areas that no token may write to, for any account.
REFUSED_WRITES: dict[str, str] = {
    "hub_own_password": "A password is set by a person in the portal, not by a token.",
    "hub_own_password_remove": "A password is removed by a person in the portal, not by a token.",
    "hub_admin_member_password_sign_in": "Password sign in is changed by a person in the portal, not by a token.",
    # The caller's own account, so always an admin's: it takes the sign in emails and the password with it.
    "hub_account_delete": "An account is deleted by its owner in the portal, not by a token.",
}
#: Views that change the sign in emails of the account they name. Open for a member, closed for an admin.
ADMIN_EMAIL_WRITES: frozenset[str] = frozenset(
    f"hub_admin_{who}_email_{what}"
    for who in ("member", "user")
    for what in ("add", "remove", "set_primary", "toggle_verified")
)
ADMIN_EMAILS_REFUSED = "An admin's sign in emails are changed by a person in the portal, not by a token."
TOKEN_FORMS_REFUSED = "An API token is made, replaced or revoked by a person on Settings, not by a token."

BAD_TOKEN = "Invalid token."
NOT_LISTED = "This account's token works on /api/v1/ only."
NOT_ADMIN = "Only an admin's token works here."
NOT_AVAILABLE = "The token could not be checked just now, so nothing ran. Try again."
NOT_LOGGED = "The call could not be logged, so nothing ran. Try again."


class PortalTokenMiddleware:
    """Run a portal request as the person its API token names, and answer in JSON.

    Directly inside ``SessionMiddleware``, so every other middleware (surface, CSRF, sign in, lockout,
    agreement, feature gate) treats the request as that person's.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        if not _has_token_header(request) or request.path_info.startswith(API_PREFIX):
            return self.get_response(request)
        api_token_key = _take_key(request)
        request.COOKIES = {}
        request.META.pop("HTTP_COOKIE", None)
        request.session = SessionStore()
        try:
            response = self._answer(request, api_token_key)
        finally:
            # An untouched session, so SessionMiddleware has nothing to save or send.
            request.session = SessionStore()
        response.cookies.clear()
        return response

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponseBase],
        view_args: Any,
        view_kwargs: dict[str, Any],
    ) -> HttpResponseBase | None:
        """Note that the request reached its view, and refuse one that would turn the token into a login."""
        if not getattr(request, "by_portal_token", False):
            return None
        request.portal_view_ran = True  # type: ignore[attr-defined]
        reason = "" if request.method in SAFE_METHODS else _refused_write(request, view_kwargs)
        return refusal(403, reason) if reason else None

    def _answer(self, request: HttpRequest, api_token_key: str) -> HttpResponseBase:
        try:
            user = _user_of(api_token_key)
        except DatabaseError as error:
            # No traceback: Django's own frames hold the key among the query's parameters.
            logger.error("Could not check an API token: %s", type(error).__name__)
            return refusal(503, NOT_AVAILABLE)
        if user is None:
            return refusal(401, BAD_TOKEN)
        refused = _refusal_for(user, request)
        call = _start_log(user, request, status=None if refused is None else refused.status_code)
        if refused is not None:
            return refused
        if call is None:
            return refusal(503, NOT_LOGGED)
        answer = self._run_as(user, request)
        _finish_log(call, request, answer.status_code)
        return answer

    def _run_as(self, user: User, request: HttpRequest) -> HttpResponseBase:
        """Run the rest of the site as ``user``. A view that raises comes back as its logged 500."""
        request.user = user
        # Where AuthenticationMiddleware keeps the user it found; with it set, it looks no further.
        request._cached_user = user  # type: ignore[attr-defined]
        request._dont_enforce_csrf_checks = True  # type: ignore[attr-defined]
        request.by_portal_token = True  # type: ignore[attr-defined]
        with watching() as checked:
            response = self.get_response(request)
        return json_answer(request, response, view_ran=getattr(request, "portal_view_ran", False), checked=checked)


def _has_token_header(request: HttpRequest) -> bool:
    """Whether the request offers a token, by the same reading of the header as DRF's."""
    return "".join(request.META.get("HTTP_AUTHORIZATION", "").split(None, 1)[:1]).lower() == "token"


def _take_key(request: HttpRequest) -> str:
    """The key, taken off the request so no view, log or error report can read it there."""
    authorization = request.META.pop("HTTP_AUTHORIZATION").strip()
    request.__dict__.pop("headers", None)
    return authorization[len("Token") :].strip()


def _user_of(api_token_key: str) -> User | None:
    """The account the key belongs to, active or not."""
    if not (api_token_key.isascii() and api_token_key.isalnum()):
        return None
    return cast("User | None", get_user_model().objects.filter(auth_token__key=api_token_key).first())


def _refusal_for(user: User, request: HttpRequest) -> HttpResponseBase | None:
    """Why this account may not make this call; None when it may."""
    if not user.is_active:
        return refusal(401, BAD_TOKEN)
    # The path the resolver matches, already decoded.
    reason = refused_account(user) or refused_area(request.path_info)
    return refusal(403, reason) if reason else None


def refused_account(user: User) -> str:
    """Why this account's token does not work on portal pages; ``""`` when it does.

    The one rule on who, for the pages and for the list of them (``api.permissions.IsPortalTokenAccount``).
    """
    from rest_framework.exceptions import PermissionDenied

    from api.permissions import IsFogAdmin

    if user.pk not in settings.PORTAL_TOKEN_USER_IDS:
        return NOT_LISTED
    try:
        is_admin = IsFogAdmin().has_permission(cast("Request", SimpleNamespace(user=user)), cast("APIView", None))
    except PermissionDenied as locked_out:
        return str(locked_out.detail)
    return "" if is_admin else NOT_ADMIN


def refused_area(path: str) -> str:
    """Why every token is refused at ``path``; ``""`` when it is open. The added slash covers "/admin"."""
    return next((reason for area, reason in REFUSED_AREAS.items() if f"{path}/".startswith(area)), "")


class RefusedWrite(NamedTuple):
    """Why a view's writes are refused, and when. ``applies`` is None when every one is."""

    reason: str
    applies: Callable[[HttpRequest, dict[str, Any]], bool] | None = None


def refused_write_rule(view_name: str) -> RefusedWrite | None:
    """The rule on writes to ``view_name``, which the list of actions shows too; None when all are open."""
    if view_name in REFUSED_WRITES:
        return RefusedWrite(REFUSED_WRITES[view_name])
    if view_name in ADMIN_EMAIL_WRITES:
        return RefusedWrite(ADMIN_EMAILS_REFUSED, _names_an_admin)
    if view_name == "hub_user_settings":
        return RefusedWrite(TOKEN_FORMS_REFUSED, _is_token_form)
    return None


def _refused_write(request: HttpRequest, view_kwargs: dict[str, Any]) -> str:
    """Why no token may make this write, by the view it reached; ``""`` when it may."""
    rule = refused_write_rule(request.resolver_match.view_name)  # type: ignore[union-attr]  # Set before process_view.
    if rule is None or (rule.applies is not None and not rule.applies(request, view_kwargs)):
        return ""
    return rule.reason


def _names_an_admin(request: HttpRequest, view_kwargs: dict[str, Any]) -> bool:
    """Whether the address names an admin: a superuser, or a member of any status with the admin role."""
    from membership.models import Member

    is_admin = Q(fog_role=Member.FogRole.ADMIN) | Q(user__is_superuser=True)
    if "user_pk" not in view_kwargs:  # The member may have no account yet.
        return Member.objects.filter(is_admin, pk=view_kwargs["pk"]).exists()
    user_pk = view_kwargs["user_pk"]
    if Member.objects.filter(is_admin, user_id=user_pk).exists():
        return True
    return get_user_model().objects.filter(pk=user_pk, is_superuser=True).exists()


def _is_token_form(request: HttpRequest, view_kwargs: dict[str, Any]) -> bool:
    """Whether this submits Settings > API: any ``form_id`` it sends counts, not only the last."""
    from hub.api_token import FORM_IDS

    return not FORM_IDS.isdisjoint(request.POST.getlist("form_id"))


def _view_name(request: HttpRequest) -> str:
    try:
        return (request.resolver_match or resolve(request.path_info)).view_name
    except Resolver404:
        return ""


def _start_log(user: User, request: HttpRequest, *, status: int | None) -> PortalTokenCall | None:
    """Write the call's row; None when it could not be written (a path PostgreSQL refuses is a ValueError)."""
    from core.models import PortalTokenCall

    try:
        return PortalTokenCall.record(
            user, view_name=_view_name(request), method=request.method or "", path=request.path, status=status
        )
    except (DatabaseError, ValueError):
        logger.exception("Could not log a portal call made with an API token")
        return None


def _finish_log(call: PortalTokenCall, request: HttpRequest, status: int) -> None:
    """Add the answer's status. The view has run by now, so a failure here never changes the answer."""
    try:
        call.finish(view_name=_view_name(request), status=status)
    except DatabaseError:
        logger.exception("Could not log how a portal call made with an API token ended")
