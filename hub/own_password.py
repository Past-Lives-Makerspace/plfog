"""Settings > Account > Password: a member sets, changes or removes their own password (#1844).

Each of the three first asks for proof that it is them, though they are signed in, so a session left
open on a shared computer is not enough. The proof is allauth's reauthentication, drawn in the portal:
a code emailed to a verified address, or the current password while password sign in is on
(:meth:`plfog.adapters.AdminRedirectAccountAdapter.get_reauthentication_methods`). It lasts allauth's
five minutes.

allauth's ``reauthentication_required`` decorator is not used: it keeps the interrupted POST in the
session, which would store a typed password in plain text. :func:`_ask_for_proof` drops it instead.

A shared iPad's dummy account keeps the admin's password, so every page here is a 404 for it.
"""

from __future__ import annotations

from typing import Any, cast
from urllib.parse import urlencode

from allauth.account.adapter import get_adapter
from allauth.account.internal.flows.reauthentication import did_recently_reauthenticate
from allauth.account.views import (
    ConfirmReauthenticationCodeView,
    ReauthenticateView,
    RequestReauthenticationCodeView,
)
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from hub.views import _get_hub_context
from membership.models import Member
from plfog.password_sign_in import ChoosePasswordForm


def _account_tab() -> str:
    return f"{reverse('hub_user_settings')}?tab=account"


def _member_or_404(request: HttpRequest) -> Member:
    """The signed in account's member, or a 404 when it may not have a password of its own."""
    member: Member | None = getattr(request.user, "member", None)
    if member is None or member.shared_device:
        raise Http404("This account does not set its own password.")
    return member


def _ask_for_proof(request: HttpRequest, back_to: str) -> HttpResponse | None:
    """Send the member to Confirm It's You, then back to ``back_to``; None when they proved it already.

    What they typed is dropped, never stored.
    """
    if did_recently_reauthenticate(request):
        return None
    methods = get_adapter(request).get_reauthentication_methods(request.user)
    if not methods:
        messages.error(request, "Verify an email address first, so we can send you a code.")
        return redirect(_account_tab())
    if request.method == "POST":
        messages.info(request, "That took a while, so confirm it's you again first.")
    return redirect(f"{methods[0]['url']}?{urlencode({'next': reverse(back_to)})}")


@login_required
@never_cache
@sensitive_post_parameters()
def own_password(request: HttpRequest) -> HttpResponse:
    """Set a first password or change the one they have. This session stays; every other one ends."""
    member = _member_or_404(request)
    proof = _ask_for_proof(request, "hub_own_password")
    if proof is not None:
        return proof
    changing = member.may_sign_in_with_password
    form = ChoosePasswordForm(request.user, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        form.save()
        update_session_auth_hash(request, form.user)
        messages.success(request, "Your password is changed." if changing else "Your password is set.")
        return redirect(_account_tab())
    return render(request, "hub/own_password.html", {**_get_hub_context(request), "form": form, "changing": changing})


@login_required
@never_cache
def own_password_remove(request: HttpRequest) -> HttpResponse:
    """Back to emailed codes only: the page says what happens, and its button does it."""
    member = _member_or_404(request)
    if not member.may_sign_in_with_password:
        return redirect(_account_tab())
    proof = _ask_for_proof(request, "hub_own_password_remove")
    if proof is not None:
        return proof
    if request.method == "POST":
        member.remove_password()
        update_session_auth_hash(request, cast(User, member.user))
        messages.success(request, "Your password is removed. You sign in with emailed codes.")
        return redirect(_account_tab())
    return render(request, "hub/own_password_remove.html", _get_hub_context(request))


class _ConfirmInPortal:
    """allauth's confirm pages in the portal's own look, on the members host, for whoever may use this page."""

    template_name = "hub/own_password_confirm.html"
    step: str
    request: HttpRequest

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        """404 on the guest hosts, which have no Settings, and for an account with no password of its own."""
        if getattr(request, "surface", "members") != "members":
            raise Http404("Confirming an account happens on the members site.")
        if request.user.is_authenticated:
            _member_or_404(request)
        response: HttpResponseBase = super().dispatch(request, *args, **kwargs)  # type: ignore[misc]  # mixed into a View
        return response

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """allauth's context plus the portal's, and which of the three steps to draw."""
        context: dict[str, Any] = super().get_context_data(**kwargs)  # type: ignore[misc]  # mixed into a FormView
        return {**_get_hub_context(self.request), **context, "step": self.step, "account_tab_url": _account_tab()}


class ConfirmByPasswordView(_ConfirmInPortal, ReauthenticateView):
    """Confirm with the current password; a code is the other way."""

    step = "password"


class ConfirmBySendingCodeView(_ConfirmInPortal, RequestReauthenticationCodeView):
    """Email a code to one of the account's verified addresses."""

    step = "send"


class ConfirmByCodeView(_ConfirmInPortal, ConfirmReauthenticationCodeView):
    """Type the emailed code."""

    step = "code"
