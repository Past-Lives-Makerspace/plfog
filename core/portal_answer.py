"""What a portal view answered, as JSON for a request signed by an API token (#1899).

:func:`json_answer` turns a page or a redirect into ``ok``, ``status``, ``messages``, ``errors``,
``redirect`` (when there is one) and ``page`` (when the view drew one, :mod:`core.page_data`).
JSON, files and streams pass through untouched. ``status`` is the HTTP status of the answer itself.

A view says "refused" in several ways, and each is a 400 here:

- an error message, by Django's messages or by the ``showToast`` event of ``hub.toast``;
- a form it validated and refused (:mod:`core.form_refusals`), or an error element on the page it drew
  in answer to a write, unless a success message says the write went through.

A redirect to sign in, the lockout or the agreement page is a 403 that names the cause. A redirect
made before any view ran (a missing last slash, another host's page) is a 404 with the right address,
because nothing was done.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.exceptions import NON_FIELD_ERRORS
from django.http import HttpResponse, HttpResponseBase, JsonResponse
from django.http.request import split_domain_port, validate_host
from django.urls import reverse
from django.utils.cache import patch_cache_control

from core.form_refusals import errors_by_field
from core.page_data import Page, read_page

if TYPE_CHECKING:
    from django.http import HttpRequest

    from core.form_refusals import Checked

logger = logging.getLogger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

SIGN_IN_NEEDED = "The portal asks for a sign in or a fresh proof of who you are here, which a token cannot give."
LOCKED_OUT = "The portal locks this account out."
AGREEMENT_NEEDED = "This account has not accepted the Member Agreement yet, so the portal opens no other page."
WRONG_ADDRESS = "Nothing ran at this address. Send the request to the address in redirect."
PORTAL_FAILED = "The portal hit an error while running this. Check what was saved before you send it again."


def refusal(status: int, reason: str, *, redirect: str = "") -> JsonResponse:
    """A JSON answer for a request that was not run, or was not run to its end."""
    return _answer(status, [], {NON_FIELD_ERRORS: [reason]}, redirect=redirect)


def json_answer(
    request: HttpRequest, response: HttpResponseBase, *, view_ran: bool, checked: list[Checked]
) -> HttpResponseBase:
    """The answer to send for ``response``.

    Args:
        request: The request, after its view ran.
        response: What the view, or a middleware before it, answered.
        view_ran: Whether the view was reached. A redirect without it did nothing.
        checked: The bound forms validated on the way (:func:`core.form_refusals.watching`).
    """
    redirect = _redirect_of(response)
    if not redirect and not _is_page(response):
        return response
    turned_away = _turned_away(request, redirect, view_ran=view_ran)
    if turned_away is not None:
        return turned_away
    if response.status_code >= 500:
        return refusal(response.status_code, PORTAL_FAILED)

    messages = _messages(request, response)
    page = None if redirect else _page_of(request, response)
    errors = errors_by_field(checked)
    levels = {message["level"] for message in messages}
    unsettled = request.method not in SAFE_METHODS and "success" not in levels  # A write nothing calls done.
    if unsettled and not errors and page is not None and page.error_texts():
        errors = {NON_FIELD_ERRORS: page.error_texts()}
    status = response.status_code
    if status < 400:
        status = 400 if "error" in levels or (unsettled and errors) else 200
    if status >= 400 and not errors:
        errors = {NON_FIELD_ERRORS: _reasons(response, messages, page)}
    answer = _answer(status, messages, errors, redirect=redirect, page=page)
    if response.has_header("Allow"):
        answer["Allow"] = response["Allow"]
    return answer


def _turned_away(request: HttpRequest, redirect: str, *, view_ran: bool) -> JsonResponse | None:
    """The refusal for a redirect that means the request was not run; None when it was, or for no redirect."""
    if not redirect:
        return None
    closed = _closed_door(request, redirect)
    if closed:
        return refusal(403, closed)
    return None if view_ran else refusal(404, WRONG_ADDRESS, redirect=redirect)


def _answer(
    status: int,
    messages: list[dict[str, str]],
    errors: dict[str, list[str]],
    *,
    redirect: str = "",
    page: Page | None = None,
) -> JsonResponse:
    body: dict[str, Any] = {"ok": status < 400, "status": status, "messages": messages, "errors": errors}
    if redirect:
        body["redirect"] = redirect
    if page is not None:
        body["page"] = page.as_data()
    answer = JsonResponse(body, status=status)
    patch_cache_control(answer, private=True, no_store=True)
    return answer


def _redirect_of(response: HttpResponseBase) -> str:
    """Where the response sends the browser, by ``Location`` or htmx's ``HX-Redirect``; ``""`` when nowhere."""
    if 300 <= response.status_code < 400 and response.has_header("Location"):
        return response["Location"]
    return response["HX-Redirect"] if response.has_header("HX-Redirect") else ""


def _is_page(response: HttpResponseBase) -> bool:
    """Whether this is an HTML page or fragment, not data, a file or a stream."""
    if response.streaming or not response.get("Content-Type", "").startswith("text/html"):
        return False
    return not response.get("Content-Disposition", "").startswith("attachment")


def _closed_door(request: HttpRequest, redirect: str) -> str:
    """Why the portal turned this account away, when the redirect goes to one of its closed doors."""
    address = urlsplit(redirect)
    host = split_domain_port(address.netloc)[0]
    if host and host != split_domain_port(request.get_host())[0] and not validate_host(host, settings.ALLOWED_HOSTS):
        return ""
    if address.path == reverse("account_locked"):
        return LOCKED_OUT
    if address.path == reverse("hub_member_agreement"):
        return AGREEMENT_NEEDED
    return SIGN_IN_NEEDED if address.path.startswith("/accounts/") else ""


def _messages(request: HttpRequest, response: HttpResponseBase) -> list[dict[str, str]]:
    """What the view told the person: Django's messages, then a toast sent as an htmx event."""
    found = [{"level": message.level_tag, "text": str(message)} for message in get_messages(request)]
    try:
        events = json.loads(response.get("HX-Trigger", "{}"))
    except ValueError:  # An event sent by its bare name.
        events = {}
    toast = events.get("showToast") if isinstance(events, dict) else None
    if toast:
        found.append({"level": toast["type"], "text": toast["message"]})
    return found


def _page_of(request: HttpRequest, response: HttpResponseBase) -> Page | None:
    """The page the view drew, or None when it drew nothing.

    The action has already happened by now, so a page that cannot be read is logged and left out: a
    500 here would tell an agent that a charge failed when it went through.
    """
    if not isinstance(response, HttpResponse) or not response.content.strip():
        return None
    try:
        page = read_page(response.content.decode(response.charset), request.get_full_path())
        page.as_data()
    except Exception:
        logger.exception("Could not read a portal page for a token request")
        return None
    return page


def _reasons(response: HttpResponseBase, messages: list[dict[str, str]], page: Page | None) -> list[str]:
    """Why it was refused: the error messages, else the page's title or words, else the status."""
    told = [message["text"] for message in messages if message["level"] == "error"]
    if told:
        return told
    words = (page.title or page.text) if page is not None else ""
    return [words or getattr(response, "reason_phrase", "")]
