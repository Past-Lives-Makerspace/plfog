"""Authoring classes through the API (#1793): what ``/api/v1/classes/manage/`` writes, for admins only.

Every write is an admin composer save. The JSON body is laid over what the composer would post for
the class as it is saved (:func:`composer_post`: an unbound :class:`ClassOfferingForm`'s values, the
class's dates and its FAQ rows), bound to the composer's own form and formsets, then checked and
saved by :mod:`classes.composer_saves`. So the API refuses what the composer refuses, with the
composer's messages, and a save has the composer's side effects: instructors, search text, a
flexible class shedding its dates, a live class's later dates split into runs and new dates
announced, the Google Calendar sync queued by ``ClassOffering.save`` and ``ClassSession.save``.

A change to a date or an FAQ row is one composer save too: the class's other fields post as saved,
and its dates and FAQ post as saved with that one row added, changed or deleted. Registration
questions are site wide, saved through :class:`RegistrationQuestionForm` as the admin page saves them.

Nothing here submits, approves or publishes a class, and a new class is never put on Eventbrite:
both follow publish. The lifecycle steps (#1794) are :mod:`classes.lifecycle_actions`, the code
the class screens' buttons run; only Cancel class has a body to check, in :func:`cancel_class`.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Max
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from classes import class_images, lifecycle_actions
from classes.composer_saves import accepts_class_edit, accepts_new_class, save_class_edit, save_new_class
from classes.forms import (
    ClassCancelForm,
    ClassOfferingForm,
    ClassSessionFormSet,
    RegistrationQuestionForm,
    build_class_faq_formset,
)
from classes.serializers import (
    ManagedCancelSerializer,
    ManagedClassWriteSerializer,
    ManagedFaqWriteSerializer,
    ManagedHeroWriteSerializer,
    ManagedImageWriteSerializer,
    ManagedQuestionWriteSerializer,
    ManagedReorderSerializer,
    ManagedSessionWriteSerializer,
)
from classes.models import (
    Category,
    ClassFaq,
    ClassImage,
    ClassOffering,
    ClassSession,
    RegistrationQuestion,
    is_locked_class_faq,
)
from core.images import gallery_focus_point

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.core.files.uploadedfile import UploadedFile
    from django.db.models import QuerySet
    from django.forms import BaseForm

NOT_WRITABLE = "This field cannot be set here."
NOT_AN_OBJECT = "Send a JSON object."
WHOLE_CENTS = "Send the price as a whole number of cents."
QUESTION_HAS_ANSWERS = (
    "This question has answers from past registrations, so it cannot be deleted. "
    "Retire it instead: send is_active false, which keeps its answers and stops asking it."
)
REORDER_MISMATCH = "Send every id once, in the order you want: {ids}."
NON_FIELD = "non_field_errors"
NO_REFUND_AUTHORITY = (
    "This account may not issue refunds, so it cannot cancel with refund_paid true. Nothing was cancelled. "
    "Send refund_paid false to cancel and leave the refunds to an admin, or ask someone who issues refunds."
)


def _refuse(errors: dict[str, list[str]]) -> None:
    if errors:
        raise ValidationError(errors)


def typed(body: Any, shape: type[serializers.Serializer], *, partial: bool = True) -> dict[str, Any]:
    """``body``'s fields with their JSON types checked by ``shape``, else a 400 naming each bad one.

    A key ``shape`` does not have is refused too. Only the keys sent come back, typed: lists as
    lists, dates as dates. What a value may be beyond its type is the forms' rule, checked after.
    ``partial=False`` makes the shape's required fields required.
    """
    if not isinstance(body, Mapping):
        raise ValidationError({NON_FIELD: [NOT_AN_OBJECT]})
    _refuse({key: [NOT_WRITABLE] for key in body if key not in shape().fields})
    if "price_cents" in body and shape is ManagedClassWriteSerializer:
        price = body["price_cents"]
        # Checked before the serializer, which would read "95.00" as 95 cents.
        if not isinstance(price, int) or isinstance(price, bool):
            raise ValidationError({"price_cents": [WHOLE_CENTS]})
    checked = shape(data=body, partial=partial)
    checked.is_valid(raise_exception=True)
    return dict(checked.validated_data)


#: A date's database constraint's own message, which Django adds beside the form's plainer one for
#: the same refusal ("Session end time must be after start time."); the API answers the form's alone.
_CONSTRAINT_REPEATS = frozenset(
    str(constraint.get_violation_error_message()) for constraint in ClassSession._meta.constraints
)


def _errors(form: BaseForm, *formsets: Any) -> dict[str, list[str]]:
    """Every refusal of a composer save by field, the form's and each formset row's, as DRF answers them."""
    errors: dict[str, list[str]] = {}

    def add(field: str, messages: list[str]) -> None:
        kept = [message for message in messages if message not in _CONSTRAINT_REPEATS]
        errors.setdefault(NON_FIELD if field == NON_FIELD_ERRORS else field, []).extend(kept)

    for field, messages in form.errors.items():
        add(field, [str(message) for message in messages])
    for formset in formsets:
        for row in formset.errors:
            for field, messages in row.items():
                add(field, [str(message) for message in messages])
        add(NON_FIELD_ERRORS, [str(message) for message in formset.non_form_errors()])
    return {field: messages for field, messages in errors.items() if messages}


def composer_post(form: BaseForm) -> dict[str, Any]:
    """What the composer posts for ``form`` left untouched: every field at the value the page shows.

    File fields are left out, so a saved photo stays as it is. A field the page posts back with
    its shown value (``show_hidden_initial``) carries that too, so it reads as unchanged.
    """
    data: dict[str, Any] = {}
    for name, field in form.fields.items():
        if isinstance(field, forms.FileField):
            continue
        value = form[name].value()
        data[name] = value
        if field.show_hidden_initial:
            data[form[name].html_initial_name] = value
    return data


#: The Class Type fields, which the API names by slug where the composer posts a pk.
SLUG_FIELDS = ("category", "also_listed_under")


def _as_slugs(data: dict[str, Any]) -> None:
    """Turn the composer's posted Class Type pks in ``data`` into the slugs the API names them by."""
    slugs = dict(Category.objects.values_list("pk", "slug"))
    data["category"] = slugs.get(data["category"])
    data["also_listed_under"] = [slugs[pk] for pk in data["also_listed_under"] or ()]  # None on a new class


def _class_changes(body: Mapping[str, Any]) -> dict[str, Any]:
    """The body as the composer posts it: dollars for cents, the cutoff as its switch and hours."""
    changes: dict[str, Any] = {}
    for name, value in body.items():
        if name == "price_cents":
            changes[name] = Decimal(value) / 100
        elif name == "registration_cutoff_hours":
            changes["registration_cutoff_enabled"] = value is not None
            changes[name] = value
        else:
            changes[name] = value
    return changes


def class_form(offering: ClassOffering | None, body: Mapping[str, Any]) -> ClassOfferingForm:
    """The admin composer's form for ``offering`` (None for a new class), posted with ``body``'s changes.

    ``category`` and ``also_listed_under`` are matched by slug. A field the form has locked
    (disabled: a live class's minimum once registration has closed) is refused when ``body`` asks
    to change it, with the note the composer shows under it.
    """
    data = composer_post(ClassOfferingForm(instance=offering))
    if offering is None and "eventbrite_enabled" in data:
        # The composer starts a new class ticked onto Eventbrite, which is a person agreeing to its
        # rules. A class made here is not listed; that follows publish (#1794).
        data["eventbrite_enabled"] = False
    _as_slugs(data)
    data.update(_class_changes(body))
    form = ClassOfferingForm(data, instance=offering)
    for name in SLUG_FIELDS:
        # Matched by slug, so a pk or an unknown slug is no choice and the form refuses it.
        form.fields[name].to_field_name = "slug"  # type: ignore[attr-defined]
    _refuse(
        {
            name: [str(form.fields[name].help_text)]
            for name, value in body.items()
            if form.fields[name].disabled and value != form[name].initial
        }
    )
    return form


def _formset_data(prefix: str, rows: list[dict[str, Any]], saved: int) -> dict[str, Any]:
    """A formset's POST for ``rows``, the first ``saved`` of them saved rows carrying their ``id``."""
    data: dict[str, Any] = {
        f"{prefix}-TOTAL_FORMS": len(rows),
        f"{prefix}-INITIAL_FORMS": saved,
        f"{prefix}-MIN_NUM_FORMS": 0,
        f"{prefix}-MAX_NUM_FORMS": 1000,
    }
    for index, row in enumerate(rows):
        for key, value in row.items():
            data[f"{prefix}-{index}-{key}"] = value
    return data


def _wanted(formset: Any) -> Any:
    """``formset`` with every new row checked even when blank: a row sent here is a row asked for."""
    for form in formset.forms[formset.initial_form_count() :]:
        form.empty_permitted = False
    return formset


def session_rows(offering: ClassOffering) -> list[dict[str, Any]]:
    """The class's dates as the composer posts them back."""
    return [
        {"id": session.pk, "starts_at": session.starts_at, "ends_at": session.ends_at}
        for session in offering.sessions.all()
    ]


def own_faqs(offering: ClassOffering) -> QuerySet[ClassFaq]:
    """The class's own FAQ rows in order, never one asking a locked question: the rows the editor holds."""
    locked = [faq.pk for faq in offering.faqs.all() if is_locked_class_faq(faq.question)]
    return offering.faqs.exclude(pk__in=locked)


def faq_rows(offering: ClassOffering) -> list[dict[str, Any]]:
    """The class's own FAQ rows as the composer posts them back."""
    return [{"id": faq.pk, "question": faq.question, "answer": faq.answer} for faq in own_faqs(offering)]


def create_class(user: User, body: Any) -> ClassOffering:
    """Save a new draft class from ``body`` as the admin composer's Save Draft does, with no dates.

    Raises:
        ValidationError: Whatever the composer refuses, by field, with its messages.
    """
    form = class_form(None, typed(body, ManagedClassWriteSerializer))
    sessions = ClassSessionFormSet(_formset_data("sessions", [], 0), prefix="sessions")
    if not accepts_new_class(form, sessions, user):
        raise ValidationError(_errors(form, sessions))
    return save_new_class(form, sessions)


def save_class(
    offering: ClassOffering,
    user: User,
    *,
    body: Any = None,
    sessions: list[dict[str, Any]] | None = None,
    faqs: list[dict[str, Any]] | None = None,
) -> list[ClassFaq]:
    """One admin composer save of ``offering``: ``body``'s field changes, and its dates and FAQ as given.

    Args:
        offering: The saved class.
        user: Who is saving.
        body: Class field changes; the rest post as saved.
        sessions: Every date as the composer would post them (:func:`session_rows`, then the one
            change): saved rows first, then any new one. None posts the dates as saved.
        faqs: Every own FAQ row the same way (:func:`faq_rows`). None posts them as saved.

    Returns:
        The FAQ rows this save created.

    Raises:
        ValidationError: Whatever the composer refuses, by field, with its messages.
    """
    dates_before = offering.date_lines
    form = class_form(offering, {} if body is None else typed(body, ManagedClassWriteSerializer))
    saved_sessions = offering.sessions.count()
    session_formset = _wanted(
        ClassSessionFormSet(
            _formset_data("sessions", session_rows(offering) if sessions is None else sessions, saved_sessions),
            instance=offering,
            prefix="sessions",
        )
    )
    saved_faqs = own_faqs(offering).count()
    faq_formset = _wanted(
        build_class_faq_formset(
            _formset_data("faq", faq_rows(offering) if faqs is None else faqs, saved_faqs), offering
        )
    )
    if not accepts_class_edit(form, session_formset, faq_formset, user):
        raise ValidationError(_errors(form, session_formset, faq_formset))
    save_class_edit(form, session_formset, faq_formset, actor=user, dates_before=dates_before)
    return list(faq_formset.new_objects)


def _row(rows: list[dict[str, Any]], pk: int) -> dict[str, Any]:
    """The posted row saved as ``pk``; the caller has already found it on this class."""
    return next(row for row in rows if row["id"] == pk)


def add_session(offering: ClassOffering, user: User, body: Any) -> None:
    """Add one date, as the composer's scheduler adds a row and saves."""
    rows = [*session_rows(offering), (typed(body, ManagedSessionWriteSerializer))]
    save_class(offering, user, sessions=rows)


def edit_session(offering: ClassOffering, user: User, session_pk: int, body: Any) -> None:
    """Move one date: the fields sent change, the rest stay."""
    rows = session_rows(offering)
    _row(rows, session_pk).update(typed(body, ManagedSessionWriteSerializer))
    save_class(offering, user, sessions=rows)


def delete_session(offering: ClassOffering, user: User, session_pk: int) -> None:
    """Remove one date, as the scheduler's remove and save."""
    rows = session_rows(offering)
    _row(rows, session_pk)["DELETE"] = True
    save_class(offering, user, sessions=rows)


def add_faq(offering: ClassOffering, user: User, body: Any) -> None:
    """Add one FAQ row at the end of the class's list."""
    rows = [*faq_rows(offering), (typed(body, ManagedFaqWriteSerializer))]
    last = offering.faqs.aggregate(last=Max("sort_order"))["last"]
    for faq in save_class(offering, user, faqs=rows):
        faq.sort_order = 0 if last is None else last + 1
        faq.save(update_fields=["sort_order"])


def edit_faq(offering: ClassOffering, user: User, faq_pk: int, body: Any) -> None:
    """Change one FAQ row's question or answer."""
    rows = faq_rows(offering)
    _row(rows, faq_pk).update(typed(body, ManagedFaqWriteSerializer))
    save_class(offering, user, faqs=rows)


def delete_faq(offering: ClassOffering, user: User, faq_pk: int) -> None:
    """Remove one FAQ row. A class left with none shows the standard questions again."""
    rows = faq_rows(offering)
    _row(rows, faq_pk)["DELETE"] = True
    save_class(offering, user, faqs=rows)


def renumber(rows: QuerySet[Any], body: Any) -> None:
    """Put ``rows`` in the order of the body's ``ids`` by numbering their ``sort_order`` from 0.

    Raises:
        ValidationError: When ``ids`` is not every row's id exactly once.
    """
    for index, pk in enumerate(reorder_ids(rows, body)):
        rows.filter(pk=pk).update(sort_order=index)


def reorder_ids(rows: QuerySet[Any], body: Any) -> list[int]:
    """The body's ``ids``, checked to be every one of ``rows`` exactly once.

    Raises:
        ValidationError: When ``ids`` is not every row's id exactly once.
    """
    ids: list[int] = typed(body, ManagedReorderSerializer, partial=False)["ids"]
    current = list(rows.values_list("pk", flat=True))
    if sorted(ids) != sorted(current):
        raise ValidationError({"ids": [REORDER_MISMATCH.format(ids=", ".join(map(str, current)) or "none")]})
    return ids


def upload_hero(offering: ClassOffering, file: UploadedFile | None) -> None:
    """Store ``file`` as the class's hero, as the composer's upload does.

    Raises:
        ValidationError: The composer's refusal, under ``image``.
    """
    try:
        class_images.replace_hero(offering, file)
    except class_images.PhotoRefused as exc:
        raise ValidationError({"image": [exc.message]}) from None


def add_image(offering: ClassOffering, file: UploadedFile | None) -> ClassImage:
    """Add ``file`` to the end of the class's gallery, as the composer's upload does.

    Raises:
        ValidationError: The composer's refusal: a full gallery under ``non_field_errors``, the file's under ``image``.
    """
    try:
        return class_images.add_gallery_image(offering, file)
    except class_images.PhotoRefused as exc:
        field = NON_FIELD if exc.message == class_images.GALLERY_FULL else "image"
        raise ValidationError({field: [exc.message]}) from None


#: The composer form's own check of each hero framing field (``_HeroCropMixin``, ``_CardFocusMixin``).
_FRAMING_RULES = {"hero_crop": class_images.hero_crop_box, "card_focus": class_images.card_focus_point}


def frame_hero(offering: ClassOffering, body: Any) -> None:
    """Save the crop box and card focal point sent, checked by the composer form's rules; the rest stay.

    Raises:
        ValidationError: A value the composer refuses, by field, with its message. Nothing is saved.
    """
    checked: dict[str, Any] = {}
    errors: dict[str, list[str]] = {}
    for name, value in typed(body, ManagedHeroWriteSerializer).items():
        if value is None:  # only card_focus takes null: follow the banner
            checked[name] = None
            continue
        try:
            checked[name] = _FRAMING_RULES[name](value)
        except DjangoValidationError as exc:
            errors[name] = exc.messages
    _refuse(errors)
    class_images.frame_hero(offering, checked)


def change_image(img: ClassImage, body: Any) -> None:
    """Save a gallery photo's alt text and focal point as the composer's routes do; what is left out stays.

    Raises:
        ValidationError: A focus the composer's Set focus refuses, under ``focus``. Nothing is saved.
    """
    changes = typed(body, ManagedImageWriteSerializer)
    point: tuple[int, int] | None = None
    if "focus" in changes:
        try:
            point = gallery_focus_point(changes["focus"])
        except DjangoValidationError as exc:
            raise ValidationError({"focus": exc.messages}) from None
    if "alt_text" in changes:
        class_images.set_alt_text(img, changes["alt_text"])
    if "focus" in changes:
        img.set_focus(point)


def question_form(question: RegistrationQuestion | None, body: Any) -> RegistrationQuestionForm:
    """The admin page's question form, posted with ``body``'s changes over the question as saved."""
    changes = typed(body, ManagedQuestionWriteSerializer)
    data = composer_post(RegistrationQuestionForm(instance=question))
    if "choices" in changes:
        choices = changes.pop("choices")
        data["choices_text"] = "\n".join(choices)
    data.update(changes)
    return RegistrationQuestionForm(data, instance=question)


def save_question(question: RegistrationQuestion | None, body: Any) -> RegistrationQuestion:
    """Create or change a registration question as the admin page does.

    Raises:
        ValidationError: Whatever the page refuses, by field, with its messages.
    """
    form = question_form(question, body)
    if not form.is_valid():
        errors = _errors(form)
        if "choices_text" in errors:
            errors["choices"] = errors.pop("choices_text")
        raise ValidationError(errors)
    return form.save()


def cancel_class(offering: ClassOffering, user: User, body: Any) -> lifecycle_actions.Cancelled:
    """Cancel a live class as the Cancel class box does, checked by that box's form.

    ``refund_paid`` is the box's Refund all paid students, and is required: the box is ticked by
    default, but over the API silence never moves money, so a cancel always says which. Refund all
    queues a full refund for each site signup paid by card or credit; an Eventbrite ticket or money
    paid by hand is left to the refunders, as on the page.

    Who may refund is the portal's rule, read from the token's user
    (:func:`hub.view_as.user_has_class_refund_authority`): an admin whose membership is active, a
    superuser, a ``REFUNDS`` holder, or the class's instructor. An admin token is not enough on its
    own: an admin whose membership is suspended, former or still invited keeps the token but not the
    authority, and asking them to refund is refused before anything is cancelled. The refunders are
    told what the cancel left them, since nobody is on a page to see it.

    Returns:
        What the cancel did about money.

    Raises:
        ValidationError: ``refund_paid`` left out, or the form's refusal, by field (a blank reason:
            "Please tell people why."). Nothing is cancelled.
        PermissionDenied: ``refund_paid`` true from someone who may not refund this class. Nothing
            is cancelled.
        LifecycleRefused: The class is not live, or has already happened.
    """
    from hub.view_as import user_has_class_refund_authority, user_has_refund_authority

    changes = typed(body, ManagedCancelSerializer, partial=False)
    form = ClassCancelForm({"reason": changes.get("reason", ""), "refund_paid": changes["refund_paid"]})
    if not form.is_valid():
        raise ValidationError(_errors(form))
    may_refund = user_has_class_refund_authority(user, offering)
    if form.cleaned_data["refund_paid"] and not may_refund:
        raise PermissionDenied(NO_REFUND_AUTHORITY)
    return lifecycle_actions.cancel(
        offering,
        user,
        form.cleaned_data["reason"],
        refund_ticked=form.cleaned_data["refund_paid"],
        may_refund=may_refund,
        full_refunder=user_has_refund_authority(user),
        tell_refunders=True,
    )
