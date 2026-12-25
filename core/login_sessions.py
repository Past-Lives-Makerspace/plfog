"""How long a login lasts: ``settings.LOGIN_SESSION_AGE`` (90 days) from the last visit (#1845).

``SESSION_COOKIE_AGE`` stays Django's two weeks, for visitors who are not logged in: their session
remembers where they came from (``core/visit_source.py``) and which registrations their browser may
open, and neither should last longer. A logged in session gets the longer length of its own, set at
login and pushed out by a visit at most once a day, so a page view does not write the session row.
"""

from __future__ import annotations

from collections.abc import Callable

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends.base import SessionBase
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.cache import get_max_age

#: The session key holding the day a visit last pushed the login's end out.
RENEWED_ON_KEY = "login_renewed_on"


def renew(session: SessionBase) -> None:
    """Make this login end ``LOGIN_SESSION_AGE`` from now, and note the day."""
    session.set_expiry(settings.LOGIN_SESSION_AGE)
    session[RENEWED_ON_KEY] = timezone.localdate().isoformat()


def renewal_due(session: SessionBase) -> bool:
    """Whether a visit should renew this logged in session.

    The site default length means nobody chose one: a login from before #1845, or the default allauth
    stores after a password sign in. Any length other than that and ours was set on purpose and stays.
    """
    if session.get_expire_at_browser_close():
        return False
    age = session.get_expiry_age()
    if age == settings.SESSION_COOKIE_AGE:
        return True
    return age == settings.LOGIN_SESSION_AGE and session.get(RENEWED_ON_KEY) != timezone.localdate().isoformat()


class LoginSessionMiddleware:
    """Renew the login of whoever made this request, when it is due.

    Runs on the way out, so a password sign in is renewed on its own response and a logout has
    already emptied the session. The session must hold the login itself: an API request signed in by
    a token has a user but no login to renew. A response a shared cache may keep (public, or with a
    lifetime) is never given the login cookie by a renewal; the next request renews instead.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if (
            request.user.is_authenticated
            and SESSION_KEY in request.session
            and not self._cacheable(response)
            and renewal_due(request.session)
        ):
            self._renew_latest(request)
        return response

    @staticmethod
    def _cacheable(response: HttpResponse) -> bool:
        return "public" in response.get("Cache-Control", "") or bool(get_max_age(response))

    @staticmethod
    def _renew_latest(request: HttpRequest) -> None:
        """Renew the session as it is stored now, not as this request read it when it began.

        Saving writes the whole session, so a slow page's old copy would undo what another tab changed
        meanwhile (a View as role, a shared iPad's chosen maker). A session this request changed is saved
        anyway and is renewed as it is; one that ended meanwhile is left ended.
        """
        session = request.session
        if not session.modified:
            session = type(session)(session.session_key)
        if SESSION_KEY in session:
            renew(session)
            request.session = session
