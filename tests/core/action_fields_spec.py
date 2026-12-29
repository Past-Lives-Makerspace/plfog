"""What :class:`core.action_fields.FieldReader` finds in a view's code, and when it says it may have missed some (#1899).

The views and forms below are only ever read. Each raises when it is run.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

import pytest
from django import forms
from django.contrib import messages
from django.contrib.sitemaps.views import sitemap
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import FormView, TemplateView

from core.action_fields import FieldReader, ViewCode, declared_methods

FIELD_NAME = "from_a_constant"
NAMES = ("one", "two")
HANDLERS: dict[str, Callable[..., Any]] = {}
SENDERS = {"info": messages.info, "error": messages.error}


class ThingForm(forms.Form):
    """A plain form: a file that may be cleared, a disabled field and names read past the fields."""

    MARKER = "sent_marker"

    title = forms.CharField()
    fixed = forms.CharField(disabled=True)
    photo = forms.ImageField(required=False)
    proof = forms.FileField()

    def __init__(self, *args: Any, wants_extra: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("label_suffix", "")
        super().__init__(*args, **kwargs)
        if wants_extra:
            self.fields["extra"] = forms.CharField()
            self.fields["scan"] = forms.FileField()
        del self.fields["fixed"]

    @property
    def is_marked(self) -> bool:
        return self.MARKER in self.data

    def clean(self) -> dict[str, Any]:
        if self.is_marked and self.data.get(self.add_prefix("prefixed")):
            raise AssertionError("Never run.")
        return super().clean() or {}


THING_FIELDS = {
    ("title", "form"),
    ("photo", "file"),
    ("photo-clear", "form"),
    ("proof", "file"),
    ("extra", "form"),
    ("scan", "file"),
    ("sent_marker", "form"),
    ("prefixed", "form"),
}


class RowForm(forms.Form):
    """A form that picks its own prefix."""

    title = forms.CharField()

    def __init__(self, *args: Any, row: int, **kwargs: Any) -> None:
        kwargs["prefix"] = f"row-{row}"
        super().__init__(*args, **kwargs)


class ParentPrefixForm(forms.Form):
    title = forms.CharField()

    def __init__(self, data: Any) -> None:
        super().__init__(data, prefix="mine")


class AttributePrefixForm(forms.Form):
    title = forms.CharField()

    def __init__(self, data: Any) -> None:
        super().__init__(data)
        self.prefix = "mine"


class QuestionsForm(forms.Form):
    """A form whose fields are its questions."""

    def __init__(self, *args: Any, questions: list[str], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for question in questions:
            self.fields[question] = forms.CharField()


def _add_questions(form: forms.Form, questions: list[str]) -> None:
    for question in questions:
        form.fields[question] = forms.CharField()


class HelpedForm(forms.Form):
    """A form whose questions a helper adds."""

    def __init__(self, *args: Any, questions: list[str], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        _add_questions(self, questions)


class NestingForm(forms.Form):
    """Builds another form with whatever it was built with."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.other = ThingForm(*args, **kwargs)


class LoopingForm(ThingForm):
    """Reads a name its parent reads too, and leads back to whoever built it."""

    def clean(self) -> dict[str, Any]:
        self.data.get("looped")
        _build_looping(self.data)
        return super().clean()


def _build_looping(data: Any) -> None:
    LoopingForm(data)
    _build_looping(data)


class PeekingForm(forms.Form):
    """Looks for one of the arguments it is built with, by a name the code does not show."""

    def __init__(self, *args: Any, key: str, **kwargs: Any) -> None:
        kwargs.pop(key)
        super().__init__(*args, **kwargs)


class SplitForm(forms.Form):
    when = forms.SplitDateTimeField()


class OwnWidget(forms.TextInput):
    def value_from_datadict(self, data: Any, files: Any, name: str) -> Any:
        raise AssertionError("Never run.")


class OwnWidgetForm(forms.Form):
    title = forms.CharField(widget=OwnWidget)


class RenamedDataForm(forms.Form):
    """Takes its data under a name of its own."""

    title = forms.CharField()

    def __init__(self, sent: Any) -> None:
        super().__init__(sent)


class ArgumentsForm(forms.Form):
    """Looks into the arguments it is built with."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["data"] = kwargs["data"].copy()
        super().__init__(*args, **kwargs)


ThingFormSet = forms.formset_factory(ThingForm)


class Keeper:
    def __init__(self, request: HttpRequest) -> None:
        self.request = request


class Picker:
    def __init__(self, request: HttpRequest) -> None:
        self.pick = request.POST.get("picked")

    def also(self, request: HttpRequest) -> str:
        return request.POST["also"]

    @classmethod
    def build(cls, request: HttpRequest) -> str:
        return request.POST["built"]


def _fields(view: Callable[..., Any]) -> set[tuple[str, str]]:
    """The fields of a view whose list must be complete."""
    code = FieldReader().read(view)
    assert code.fields_complete
    return code.fields


def _code(view: Callable[..., Any]) -> ViewCode:
    return FieldReader().read(view)


def _helper(request: HttpRequest, data: Any, *, key: str = "by_default") -> Any:
    data.get(key)
    return data


def _only_if(test: Callable[[HttpRequest], bool]) -> Callable[..., Any]:
    """One of our own decorators: it asks ``test`` first."""

    def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
            return view(request, *args, **kwargs) if test(request) else None

        return wrapped

    return decorator


def describe_names_read_straight_from_the_request():
    def it_finds_each_name_and_where_it_is_sent():
        def view(request: HttpRequest) -> None:
            request.POST["a"], request.POST.get("b", ""), request.POST.getlist("c")
            request.FILES.get("photo")
            if "d" in request.POST and request.GET.get("tab"):
                request.GET.urlencode()

        assert _fields(view) == {
            ("a", "form"),
            ("b", "form"),
            ("c", "form"),
            ("d", "form"),
            ("photo", "file"),
            ("tab", "query"),
        }

    def it_reads_constants_loops_and_strings_put_together():
        def view(request: HttpRequest) -> None:
            request.POST.get(FIELD_NAME)
            for name in NAMES:
                request.POST.get(f"day-{name}")
                request.POST.get(name + "-end")
            [request.POST.get(key) for key in ("x", "y")]

        assert {name for name, _ in _fields(view)} == {
            "from_a_constant",
            "day-one",
            "day-two",
            "one-end",
            "two-end",
            "x",
            "y",
        }

    def it_follows_the_data_under_other_names():
        def view(request: HttpRequest) -> None:
            data = request.POST if request.method == "POST" else None
            copied = (data or request.POST).copy()
            copied["written"] = "1"
            copied.get("a")
            plain, other = cast("Any", copied), dict(request.GET)
            plain.get("b")
            other.get("q")
            if found := getattr(request, "FILES", None):
                found.get("photo")

        assert _fields(view) == {("a", "form"), ("b", "form"), ("q", "query"), ("photo", "file")}

    def it_reads_a_json_body():
        def view(request: HttpRequest) -> None:
            try:
                body = json.loads(request.body.decode() or "{}")
            except ValueError as error:
                raise AssertionError from error
            body["order"]
            body.get("alt_text")

        assert _fields(view) == {("order", "json"), ("alt_text", "json")}

    @pytest.mark.parametrize("where", ["items", "loop", "name", "raw", "stream", "stored", "passed", "sliced"])
    def it_says_so_when_it_cannot_follow(where: str):
        def items(request: HttpRequest) -> None:
            request.POST.items()

        def loop(request: HttpRequest) -> None:
            for _name in request.POST:
                pass

        def name(request: HttpRequest, pk: int) -> None:
            request.POST.get(f"row-{pk}")

        def raw(request: HttpRequest) -> None:
            request.body[:10]

        def stream(request: HttpRequest) -> None:
            request.read()

        def stored(request: HttpRequest) -> None:
            Keeper(request)

        def passed(request: HttpRequest, kind: str) -> None:
            HANDLERS[kind](request)
            map(request.POST.get, ["a"])

        def sliced(request: HttpRequest) -> None:
            json.dumps(request.POST)

        views = {view.__name__: view for view in (items, loop, name, raw, stream, stored, passed, sliced)}

        assert _code(views[where]).fields_complete is False


def describe_code_the_view_calls():
    def it_follows_helpers_and_what_they_return():
        def view(request: HttpRequest) -> None:
            _helper(request, request.POST).get("returned")
            _helper(request, data=request.POST, key="named")

        assert {name for name, _ in _fields(view)} == {"by_default", "named", "returned"}

    def it_follows_our_decorators_and_the_lambda_they_ask():
        @_only_if(lambda request: bool(request.POST.get("asked")))
        @require_POST
        def view(request: HttpRequest) -> None:
            request.POST.get("a")

        assert _fields(view) == {("asked", "form"), ("a", "form")}

    def it_follows_objects_and_their_methods():
        def view(request: HttpRequest) -> None:
            Picker(request).also(request)
            Picker.build(request)

        assert {name for name, _ in _fields(view)} == {"picked", "also", "built"}

    def it_reads_a_function_inside_the_view_in_place():
        def view(request: HttpRequest) -> None:
            def inner(request: HttpRequest) -> None:
                request.POST.get("inside")

            inner(request)
            sorted(NAMES, key=lambda name: request.POST[name + "!"] if name == "never" else name)

        code = _code(view)

        assert ("inside", "form") in code.fields
        assert code.fields_complete is False  # The lambda's name can be anything.

    def it_trusts_only_code_known_to_read_no_name():
        def django(request: HttpRequest, level: str) -> HttpResponse:
            getattr(messages, level)(request, "Hello")
            SENDERS[level](request, "Hello")
            return render(request, "page.html", {"name": str(request.user)})

        def other(request: HttpRequest) -> None:
            json.dumps(request)

        def reads(request: HttpRequest) -> HttpResponse:
            return sitemap(request, {})  # Reads ``p`` from the address.

        assert _fields(django) == set()
        assert _code(other).fields_complete is False
        assert _code(reads).fields_complete is False

    def it_says_so_when_it_cannot_tell_which_argument_or_function():
        def starred(request: HttpRequest, *args: Any) -> None:
            first, *others = args
            _helper(*others, request.POST, first)

        def twins(request: HttpRequest) -> None:
            pick = [lambda sent: sent.POST.get("a"), lambda sent: sent.POST.get("b")]  # Two on one line.
            pick[0](request)
            ONE_OF_TWINS(request)

        assert _code(starred).fields_complete is False
        assert _code(twins).fields_complete is False

    def it_skips_a_function_that_may_be_none():
        def view(request: HttpRequest) -> None:
            _maybe(request)

        assert _fields(view) == {("maybe", "form")}

    def it_reads_functions_that_call_each_other():
        def view(request: HttpRequest) -> None:
            _ping(request)

        reader = FieldReader()

        assert reader.read(view).fields == {("ping", "form"), ("pong", "form")}
        assert reader.read(_pong).fields == {("ping", "form"), ("pong", "form")}


ONE_OF_TWINS, _OTHER_TWIN = (lambda sent: sent.POST.get("a"), lambda sent: sent.POST.get("b"))


def _maybe(request: HttpRequest, after: Callable[..., Any] | None = None) -> None:
    request.POST.get("maybe")
    if after is not None:
        after(request)


def _ping(request: HttpRequest) -> None:
    request.POST.get("ping")
    _pong(request)


def _pong(request: HttpRequest) -> None:
    request.POST.get("pong")
    _ping(request)


def describe_forms():
    def it_lists_every_name_a_form_reads():
        def view(request: HttpRequest) -> None:
            form = ThingForm(request.POST or None, request.FILES or None)
            form.is_valid()

        assert _fields(view) == THING_FIELDS

    def it_reads_a_form_that_leads_back_to_its_builder():
        def view(request: HttpRequest) -> None:
            _build_looping(request.POST)

        reader = FieldReader()

        assert reader.read(view).fields == {*THING_FIELDS, ("looped", "form")}
        assert reader.form(LoopingForm, "", "form").fields == {*THING_FIELDS, ("looped", "form")}

    def it_puts_a_fixed_prefix_on_the_fields():
        def view(request: HttpRequest) -> None:
            ThingForm(data=request.POST, files=request.FILES, prefix="new")

        found = {name for name, _ in _fields(view)}

        assert {"new-title", "new-proof", "new-photo-clear", "new-extra", "new-prefixed", "sent_marker"} <= found
        assert "title" not in found

    def it_lists_a_form_read_from_the_address():
        def view(request: HttpRequest) -> None:
            ThingForm(request.GET)

        assert ("title", "query") in _fields(view)

    def it_reads_nothing_from_a_form_that_is_only_drawn():
        def view(request: HttpRequest) -> HttpResponse:
            form = ThingForm(initial={"title": "x"})
            form.fields["added"] = forms.CharField()
            return render(request, "page.html", {"form": form, "data": form.data.get("title")})

        assert _fields(view) == set()

    @pytest.mark.parametrize("form", [RowForm, ParentPrefixForm, AttributePrefixForm])
    def it_names_no_field_of_a_form_that_picks_its_own_prefix(form: type[forms.Form]):
        code = FieldReader().form(form, "", "form")

        assert code.fields == set()
        assert code.fields_complete is False

    @pytest.mark.parametrize(
        "form",
        [QuestionsForm, HelpedForm, NestingForm, PeekingForm, SplitForm, OwnWidgetForm, RenamedDataForm, ArgumentsForm],
    )
    def it_says_so_when_a_form_reads_names_of_its_own_making(form: type[forms.Form]):
        assert FieldReader().form(form, "", "form").fields_complete is False

    def it_says_so_for_a_prefix_a_formset_or_a_form_picked_at_run_time():
        def prefix(request: HttpRequest, pk: int) -> None:
            ThingForm(request.POST, prefix=f"row-{pk}")

        def formset(request: HttpRequest) -> None:
            ThingFormSet(request.POST)

        def picked(request: HttpRequest, form_class: Any) -> None:
            form_class(request.POST)

        def given_the_request(request: HttpRequest) -> None:
            ThingForm(request)

        codes = [_code(view) for view in (prefix, formset, picked, given_the_request)]

        assert [code.fields_complete for code in codes] == [False] * 4
        assert ("title", "form") not in codes[0].fields


def describe_class_views():
    def it_reads_our_methods_with_the_request_they_hold():
        class Page(TemplateView):
            def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
                self.request.GET.get("tab")
                return super().get_context_data(**kwargs)

            def post(self, request: HttpRequest) -> None:
                request.POST.get("a")

        code = _code(Page.as_view())

        assert code.fields == {("tab", "query"), ("a", "form")}
        assert code.fields_complete
        assert code.methods == {"GET", "POST"}

    def it_does_not_claim_to_know_a_form_views_form():
        assert _code(FormView.as_view(form_class=ThingForm)).fields_complete is False


def describe_methods():
    def it_reads_what_the_view_declares_through_other_decorators():
        @_only_if(lambda request: True)
        @require_http_methods(["GET", "POST"])
        def view(request: HttpRequest) -> None: ...

        assert declared_methods(view) == {"GET", "POST"}
        assert declared_methods(require_POST(view)) == {"POST"}
        assert declared_methods(_ping) == frozenset()

    def it_reads_what_the_code_tests_for():
        def view(request: HttpRequest) -> None:
            if request.method == "POST" or request.method in ("PUT", "DELETE"):
                raise AssertionError("Never run.")

        assert _code(view).methods == {"POST", "PUT", "DELETE"}
