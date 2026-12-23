"""Email and password sign in, for the accounts that have a password (#1659, #1844).

Sign in is login codes by default. A member sets their own password in Settings
(:mod:`hub.own_password`, :meth:`membership.models.Member.choose_password`). An admin can turn it on
for one account with a temporary password from the member edit page's Permissions tab
(:meth:`membership.models.Member.set_password_sign_in`), for a member whose mail provider swallows
the codes, or for a shared iPad's dummy account.

- :class:`PasswordSignInBackend` replaces allauth's backend, so every email and password sign in
  (the login page's password form, and any POST to ``/accounts/login/``) is refused for an account
  without it turned on. The refusal is allauth's ordinary failure: the same generic error and the
  same ``login_failed`` rate limit as a wrong password.
- :class:`PasswordLoginForm` keeps the password field allauth drops from ``/accounts/login/``
  when sign up asks for no password: without it that view only ever sends a login code.
- A password sign in on an admin's temporary password sends the member to Set your password
  (:func:`choose_password`) before any other page, through :class:`PasswordChoiceMiddleware`.
  A dummy account (``shared_device``) is never sent there.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from allauth.account.adapter import get_adapter
from allauth.account.auth_backends import AuthenticationBackend
from allauth.account.forms import LoginForm
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

#: The attribute the backend sets on a user it signed in by password, read by the adapter's login.
SIGNED_IN_BY_PASSWORD = "_signed_in_by_password"

#: The session key marking a session that began with a password sign in.
PASSWORD_SESSION_KEY = "password_sign_in"


def password_sign_in_on(user: AbstractBaseUser) -> bool:
    """Whether this account has password sign in turned on; an account with no Member never has."""
    member = getattr(user, "member", None)
    return member is not None and member.may_sign_in_with_password


class PasswordSignInBackend(AuthenticationBackend):
    """allauth's email backend, refusing a password for any account without password sign in on.

    The check sits in ``_check_password``, not ``user_can_authenticate``: allauth stashes a user
    whose password matched but who failed ``user_can_authenticate`` and signs them in anyway (its
    inactive account page), which would both admit them and tell an attacker the password was
    right. Returning before the password is checked leaves allauth's timing mitigation to hash
    the attempt, so a refused account answers as slowly as a wrong password.

    Django's own ``ModelBackend`` stays in ``AUTHENTICATION_BACKENDS`` for username sign in. No
    page offers it: ``/admin/login/`` is replaced (``plfog/admin_login.py``) and the API takes
    tokens and sessions only. The test suite's ``client.login`` uses it.
    """

    def authenticate(  # type: ignore[override]  # allauth's signature: credentials by keyword
        self, request: HttpRequest | None, **credentials: Any
    ) -> AbstractBaseUser | None:
        """Authenticate as allauth does, marking a user it signed in by password for the adapter."""
        user = super().authenticate(request, **credentials)
        if user is not None:
            setattr(user, SIGNED_IN_BY_PASSWORD, True)
        return user

    def _check_password(self, user: AbstractBaseUser | None, password: str) -> AbstractBaseUser | None:
        """Refuse before the password is checked when the account does not have password sign in on."""
        if user is None or not password_sign_in_on(user):
            return None
        return super()._check_password(user, password)


class PasswordLoginForm(LoginForm):
    """allauth's login form with its password field kept: the login page's Log in with password.

    allauth deletes the field when ``ACCOUNT_SIGNUP_FIELDS`` has no ``password1`` (ours asks for an
    email only), and the form then starts a login code instead. Login codes have their own view
    (``account_request_login_code``), so this form is password only.
    """

    def _setup_password_field(self) -> None:
        """Keep the password field, required, whatever sign up asks for."""


def mark_password_session(request: HttpRequest, user: AbstractBaseUser) -> None:
    """After a sign in, remember on the session that it was by password, for the middleware."""
    if getattr(user, SIGNED_IN_BY_PASSWORD, False):
        request.session[PASSWORD_SESSION_KEY] = True


class ChoosePasswordForm(SetPasswordForm):
    """Set your password: Django's two password fields, checked against ``AUTH_PASSWORD_VALIDATORS``."""

    def save(self, commit: bool = True) -> Any:
        """Store the password through the member, which also marks it as the member's own."""
        self.user.member.choose_password(self.cleaned_data["new_password1"])
        return self.user


@login_required
def choose_password(request: HttpRequest) -> HttpResponse:
    """Set your password: the first page after a password sign in on an admin's temporary password.

    Anyone else who opens it (a member who already picked one, a dummy account, a code sign in)
    goes to where a sign in lands: typing the temporary password is this page's proof that it is
    them, and Settings asks everyone else for one (#1844). Saving keeps the member signed in on this session.
    """
    member = getattr(request.user, "member", None)
    if member is None or not member.needs_password_choice or PASSWORD_SESSION_KEY not in request.session:
        request.session.pop(PASSWORD_SESSION_KEY, None)
        return redirect(get_adapter(request).get_login_redirect_url(request))
    if request.method == "POST":
        form = ChoosePasswordForm(request.user, request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, form.user)
            request.session.pop(PASSWORD_SESSION_KEY, None)
            messages.success(request, "Your password is set. Use it with your email next time you sign in.")
            return redirect(get_adapter(request).get_login_redirect_url(request))
    else:
        form = ChoosePasswordForm(request.user)
    return render(request, "account/choose_password.html", {"form": form})


#: Paths a session waiting on Set your password still reaches: that page, sign out and the plumbing.
_EXEMPT_PREFIXES = ("/static/", "/media/", "/health/", "/sw.js", "/manifest.json")


class PasswordChoiceMiddleware:
    """Send a password sign in on a temporary password to Set your password before any other page."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if (
            request.user.is_authenticated
            and PASSWORD_SESSION_KEY in request.session
            and request.path not in (reverse("account_choose_password"), reverse("account_logout"))
            and not request.path.startswith(_EXEMPT_PREFIXES)
        ):
            member = getattr(request.user, "member", None)
            if member is not None and member.needs_password_choice:
                if not self._locked_out_here(request):
                    return redirect("account_choose_password")
            else:
                del request.session[PASSWORD_SESSION_KEY]
        return self.get_response(request)

    @staticmethod
    def _locked_out_here(request: HttpRequest) -> bool:
        """A locked out account on the members host, which ``MemberLockoutMiddleware`` keeps to its own pages.

        Sending it to Set your password there would loop: the lockout sends every members page,
        that one included, back to the kiln or the lockout page.
        """
        from core.member_lockout import lockout_reason

        return getattr(request, "surface", None) == "members" and lockout_reason(request.user) is not None
