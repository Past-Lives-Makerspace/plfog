"""Which forms were refused while a token request ran, so its answer can say why by field (#1899).

A portal view that refuses a form draws its page again with the errors in it, usually with status
200, and nothing outside the view can see the form. Django has no signal for it either. So
:func:`install` (from ``core.apps``) wraps the one method every bound form and formset is validated
through, ``full_clean``, to note the object on a context variable. The variable is None unless
:func:`watching` is open, which only ``core.portal_token`` does: for every other request the wrapper
is one lookup and changes nothing.

The object is kept, not its errors, so an error a view adds later (``form.add_error``) is included.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from django.core.exceptions import NON_FIELD_ERRORS
from django.forms.forms import BaseForm
from django.forms.formsets import BaseFormSet

type Checked = BaseForm | BaseFormSet[Any]

_checked: ContextVar[list[Checked] | None] = ContextVar("checked_forms", default=None)


@contextmanager
def watching() -> Iterator[list[Checked]]:
    """Collect every bound form and formset validated inside the block, in order."""
    checked: list[Checked] = []
    reset = _checked.set(checked)
    try:
        yield checked
    finally:
        _checked.reset(reset)


def install() -> None:
    """Wrap ``full_clean`` of forms and formsets; a second call changes nothing."""
    for form_class in (BaseForm, BaseFormSet):
        if not hasattr(form_class.full_clean, "__wrapped__"):
            form_class.full_clean = _noting(form_class.full_clean)  # type: ignore[method-assign, assignment]


def _noting(full_clean: Callable[[Any], None]) -> Callable[[Any], None]:
    @wraps(full_clean)
    def noted(self: Checked) -> None:
        full_clean(self)
        checked = _checked.get()
        if checked is not None and self.is_bound and not any(seen is self for seen in checked):
            checked.append(self)

    return noted


def errors_by_field(checked: list[Checked]) -> dict[str, list[str]]:
    """The errors of ``checked`` by HTML field name; those about no one field are under ``__all__``.

    A formset row marked for deletion is left out, as Django leaves it out of ``is_valid``.
    """
    found: dict[str, list[str]] = {}
    formsets = [each for each in checked if isinstance(each, BaseFormSet) and each.can_delete]
    # Django's own question, asked of every row: ``deleted_forms`` answers only for a valid formset.
    deleted = {
        id(row)
        for formset in formsets
        for row in formset.forms
        if formset._should_delete_form(row)  # type: ignore[attr-defined]  # Missing from the stubs.
    }
    for form in list(checked):
        if id(form) in deleted:
            continue
        if isinstance(form, BaseFormSet):
            _add(found, NON_FIELD_ERRORS, form.non_form_errors())
            continue
        for name, errors in form.errors.items():
            _add(found, name if name == NON_FIELD_ERRORS else form.add_prefix(name), errors)
    return found


def _add(found: dict[str, list[str]], name: str, errors: Any) -> None:
    for error in errors:
        texts = found.setdefault(name, [])
        if str(error) not in texts:
            texts.append(str(error))
