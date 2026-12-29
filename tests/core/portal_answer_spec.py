"""How a portal view's answer reads as JSON (#1899): what counts as refused, and what passes through."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from django import forms
from django.contrib import messages
from django.contrib.messages.storage.base import BaseStorage
from django.http import (
    FileResponse,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseForbidden,
    HttpResponseNotModified,
    HttpResponseRedirect,
    JsonResponse,
    StreamingHttpResponse,
)
from django.test import RequestFactory

from core.form_refusals import errors_by_field, install, watching
from core.portal_answer import json_answer
from hub.toast import trigger_toast


class _Memory(BaseStorage):
    def _get(self, *args: Any, **kwargs: Any) -> tuple[list[Any], bool]:
        return [], True


class _Form(forms.Form):
    day = forms.CharField()


class _Rows(forms.BaseFormSet):
    def clean(self) -> None:
        raise forms.ValidationError("Shares must add up to 100.")


def _request(method: str = "POST", path: str = "/page/") -> HttpRequest:
    request = RequestFactory().generic(method, path)
    request._messages = _Memory(request)  # type: ignore[attr-defined]
    return request


def _answer(
    response: HttpResponseBase, request: HttpRequest | None = None, *, view_ran: bool = True, checked: Any = ()
) -> HttpResponseBase:
    return json_answer(request or _request(), response, view_ran=view_ran, checked=list(checked))


def _body(answer: HttpResponseBase) -> dict[str, Any]:
    assert isinstance(answer, JsonResponse)
    body: dict[str, Any] = json.loads(answer.content)
    assert body["status"] == answer.status_code
    assert (body["ok"] is False) is (answer.status_code >= 400)
    return body


def describe_what_passes_through():
    @pytest.mark.parametrize(
        "response",
        [
            JsonResponse({"error": "No"}, status=400),
            HttpResponse("a,b", content_type="text/csv"),
            HttpResponse("<p>x</p>", headers={"Content-Disposition": "attachment; filename=x.html"}),
            StreamingHttpResponse(["<p>x</p>"]),
            FileResponse(b"x"),
            HttpResponseNotModified(),
        ],
    )
    def it_is_the_same_response(response: HttpResponseBase):
        assert _answer(response) is response


def describe_redirects():
    def it_gives_the_address():
        assert _body(_answer(HttpResponseRedirect("/next/"))) == {
            "ok": None,
            "status": 200,
            "messages": [],
            "errors": {},
            "redirect": "/next/",
        }

    def it_reads_htmx_redirects_and_gives_another_sites_address():
        response = HttpResponse(status=204, headers={"HX-Redirect": "https://checkout.stripe.com/accounts/pay"})

        assert _body(_answer(response))["redirect"] == "https://checkout.stripe.com/accounts/pay"

    @pytest.mark.parametrize(
        ("address", "cause"),
        [
            ("/accounts/login/?next=/x/", "sign in"),
            ("http://testserver/accounts/login/", "sign in"),
            ("/accounts/locked/?reason=former", "locks this account out"),
            ("/agreement/?next=/x/", "Member Agreement"),
        ],
    )
    @pytest.mark.parametrize("view_ran", [True, False])
    def it_is_a_403_that_names_the_closed_door(address: str, cause: str, view_ran: bool):
        body = _body(_answer(HttpResponseRedirect(address), view_ran=view_ran))

        assert body["status"] == 403
        assert cause in body["errors"]["__all__"][0]

    def it_names_a_closed_door_on_our_other_host(settings: Any):
        settings.ALLOWED_HOSTS = ["testserver", "classes.example.org"]

        assert _body(_answer(HttpResponseRedirect("https://classes.example.org/accounts/login/")))["status"] == 403

    def it_is_not_ok_when_no_view_ran():
        body = _body(_answer(HttpResponseRedirect("/page/x/"), view_ran=False))

        assert (body["status"], body["redirect"]) == (404, "/page/x/")

    def it_is_a_400_when_the_view_only_left_an_error_message():
        request = _request("GET")
        messages.error(request, "That class is full.")
        messages.warning(request, "Heads up.")

        body = _body(_answer(HttpResponseRedirect("/next/"), request))

        assert body["status"] == 400
        assert body["errors"] == {"__all__": ["That class is full."]}
        assert body["messages"][1] == {"level": "warning", "text": "Heads up."}


def describe_toasts():
    def it_reads_the_toast_event_as_a_message():
        response = HttpResponse("<p>Row</p>")
        trigger_toast(response, "Too late.", "error")

        body = _body(_answer(response))

        assert body["status"] == 400
        assert body["messages"] == [{"level": "error", "text": "Too late."}]

    @pytest.mark.parametrize("event", ["close-marker-edit", '"named"', '{"compose-count": {"count": 1}}'])
    def it_ignores_other_events(event: str):
        assert _body(_answer(HttpResponse("<p>Row</p>", headers={"HX-Trigger": event})))["messages"] == []


def describe_pages():
    def it_is_ok_for_an_empty_answer():
        assert _body(_answer(HttpResponse(status=204))) == {"ok": True, "status": 200, "messages": [], "errors": {}}

    def it_carries_the_reason_of_a_plain_refusal():
        body = _body(_answer(HttpResponseForbidden("Admin access required.")))

        assert (body["status"], body["errors"]) == (403, {"__all__": ["Admin access required."]})

    def it_is_a_400_when_a_write_draws_an_error_no_form_made():
        response = HttpResponse('<p class="pl-field-error">That time is gone.</p>')

        assert _body(_answer(response))["errors"] == {"__all__": ["That time is gone."]}

    def it_is_ok_when_the_write_says_it_went_through():
        request = _request()
        messages.success(request, "Saved.")
        response = HttpResponse('<p class="pl-sync__error">Last sync failed.</p>')

        assert _body(_answer(response, request))["ok"] is True

    def it_only_reads_a_page_that_already_shows_an_error():
        response = HttpResponse('<p class="pl-field-error">Old.</p>')

        assert _body(_answer(response, _request("GET")))["ok"] is True

    def it_never_shows_what_broke():
        body = _body(_answer(HttpResponse("<h1>Traceback: secret</h1>", status=500)))

        assert body["status"] == 500
        assert "secret" not in str(body)

    def it_still_answers_when_the_page_cannot_be_read(caplog: pytest.LogCaptureFixture):
        with patch("core.portal_answer.read_page", side_effect=RecursionError):
            body = _body(_answer(HttpResponse("<p>Charged</p>")))

        assert body["ok"] is None
        assert "page" not in body
        assert "Could not read a portal page" in caplog.text

    def it_is_never_cached():
        assert "no-store" in _answer(HttpResponse("<p>x</p>"))["Cache-Control"]


def describe_ok():
    @pytest.mark.parametrize(
        ("levels", "ok"),
        [
            (["success"], True),
            (["success", "info"], True),
            (["success", "warning"], None),
            (["warning"], None),
            (["info"], None),
            (["warning", "error"], False),
            (["success", "error"], False),
            (["error"], False),
        ],
    )
    def it_follows_what_the_portal_said_however_it_answered(levels: list[str], ok: bool | None):
        answers = {}
        for name, response in {
            "redirect": HttpResponseRedirect("/next/"),
            "empty": HttpResponse(status=204),
            "drawn": HttpResponse("<p>Your booking</p>"),
        }.items():
            request = _request()
            for level in levels:
                getattr(messages, level)(request, f"A {level}.")
            body = _body(_answer(response, request))
            assert [message["level"] for message in body["messages"]] == levels
            answers[name] = body["ok"]

        assert answers == {"redirect": ok, "empty": ok, "drawn": ok}

    def it_takes_only_an_empty_answer_for_done_when_nothing_was_said():
        assert _body(_answer(HttpResponse(status=204)))["ok"] is True
        assert _body(_answer(HttpResponseRedirect("/next/")))["ok"] is None
        assert _body(_answer(HttpResponse(status=204, headers={"HX-Redirect": "/next/"})))["ok"] is None
        assert _body(_answer(HttpResponse("<p>Your booking</p>")))["ok"] is None

    def it_gives_the_words_of_a_page_that_confirms_nothing():
        body = _body(_answer(HttpResponse("<p>Stripe is not set up.</p>")))

        assert (body["ok"], body["status"]) == (None, 200)
        assert body["page"]["text"] == "Stripe is not set up."

    def it_does_not_call_a_saved_change_refused_when_a_warning_says_what_was_left_out():
        request = _request()
        messages.warning(request, "Saved, but the photo was not.")
        with watching() as checked:
            _Form({}).is_valid()

        assert _body(_answer(HttpResponseRedirect("/next/"), request, checked=checked))["ok"] is None

    def it_lists_the_errors_of_a_form_that_did_not_matter():
        request = _request()
        messages.success(request, "Saved.")
        with watching() as checked:
            _Form({}).is_valid()

        body = _body(_answer(HttpResponseRedirect("/next/"), request, checked=checked))

        assert body["ok"] is True
        assert body["errors"] == {"day": ["This field is required."]}

    def it_does_not_judge_a_read():
        request = _request("GET")
        messages.info(request, "Draft restored.")
        messages.warning(request, "Two rows skipped.")

        assert _body(_answer(HttpResponse("<p>Page</p>"), request))["ok"] is True


def describe_refused_forms():
    def it_names_prefixed_fields_and_errors_added_later():
        with watching() as checked:
            form = _Form({}, prefix="row")
            assert not form.is_valid()
            form.add_error(None, "The guild is closed.")
            form.add_error("day", "This field is required.")
            _Form({"day": "Mon"}).is_valid()

        body = _body(_answer(HttpResponseRedirect("/next/"), checked=checked))

        assert body["status"] == 400
        assert body["errors"] == {"row-day": ["This field is required."], "__all__": ["The guild is closed."]}

    def it_reads_the_errors_of_a_formset():
        rows = forms.formset_factory(_Form, formset=_Rows)
        data = {"form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1", "form-0-day": ""}
        with watching() as checked:
            rows(data).is_valid()

        assert _body(_answer(HttpResponse(""), checked=checked))["errors"] == {
            "form-0-day": ["This field is required."],
            "__all__": ["Shares must add up to 100."],
        }

    def it_skips_a_row_marked_for_deletion():
        rows = forms.formset_factory(_Form, can_delete=True)
        data = {"form-TOTAL_FORMS": "2", "form-INITIAL_FORMS": "2", "form-0-day": "", "form-0-DELETE": "on"}
        with watching() as checked:
            assert rows({**data, "form-1-day": "Mon"}).is_valid()
            assert not rows({**data, "form-1-day": ""}).is_valid()

        assert errors_by_field(checked[: len(checked) // 2]) == {}
        assert errors_by_field(checked) == {"form-1-day": ["This field is required."]}

    def it_notes_a_form_once_and_never_an_unbound_one():
        with watching() as checked:
            form = _Form({})
            form.full_clean()
            form.full_clean()
            _Form().full_clean()

        assert checked == [form]

    def it_notes_nothing_outside_a_token_request():
        with watching() as checked:
            pass
        _Form({}).full_clean()

        assert checked == []

    def it_installs_once():
        before = forms.BaseForm.full_clean
        install()

        assert forms.BaseForm.full_clean is before
