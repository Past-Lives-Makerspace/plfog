"""The admin composer's checks and saves, shared by the composer page and the authoring API (#1793).

The admin composer (``classes.views.admin_class_create`` and ``_admin_composer``) validates a class
through :class:`~classes.forms.ClassOfferingForm`, its dates through ``ClassSessionFormSet`` and its
FAQ through ``build_class_faq_formset``, then saves them in a set order with the save's side effects:
the instructors and search text, the dates, a flexible class shedding its dates, a live single
class's later dates split into runs and the new dates announced, the Eventbrite listing marked for
its next push. ``ClassOffering.save`` and ``ClassSession.save`` queue the Google Calendar sync
themselves. Both callers run these functions, so a class saved through the API is checked and
saved exactly as one saved on the page.

Neither function here submits, approves or publishes; the page does that after the save, the API
not at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.db import transaction

from classes.models import ClassOffering

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from classes.forms import BaseClassFaqFormSet, ClassOfferingForm


def accepts_new_class(form: ClassOfferingForm, session_formset: Any, user: User) -> bool:
    """Whether a new class may be saved: the form and its dates are valid and Eventbrite's rules hold.

    Args:
        form: The bound class form.
        session_formset: The bound dates.
        user: Who is saving, recorded as agreeing to Eventbrite's rules when the class goes on it.
    """
    return form.is_valid() and session_formset.is_valid() and form.accepts_eventbrite_listing(user)


def save_new_class(form: ClassOfferingForm, session_formset: Any) -> ClassOffering:
    """Save a valid new class as a draft with its instructors, search text and dates.

    Args:
        form: A class form :func:`accepts_new_class` passed.
        session_formset: Its dates, passed with it.

    Returns:
        The saved draft.
    """
    offering = form.save(commit=False)
    offering.status = ClassOffering.Status.DRAFT
    offering.save()
    form.save_m2m()  # the Also listed under Class Types (#1375)
    form.save_instructors(offering)
    form.save_search_text(offering)
    session_formset.instance = offering
    session_formset.save()
    offering.apply_scheduling_model()
    offering.finalize_recurring_slug()
    return offering


def accepts_class_edit(
    form: ClassOfferingForm, session_formset: Any, faq_formset: BaseClassFaqFormSet, user: User
) -> bool:
    """Whether an edit may be saved: every form valid, Eventbrite's rules, the registration close and its Location hold.

    Args:
        form: The class form bound to the class.
        session_formset: Its bound dates.
        faq_formset: Its bound FAQ rows.
        user: Who is saving, recorded as agreeing to Eventbrite's rules when the class goes on it.
    """
    return (
        form.is_valid()
        and session_formset.is_valid()
        and faq_formset.is_valid()
        and form.accepts_eventbrite_listing(user, faq_formset)
        and form.accepts_registration_close(session_formset)
        and form.accepts_room(session_formset)
    )


def save_class_edit(
    form: ClassOfferingForm,
    session_formset: Any,
    faq_formset: BaseClassFaqFormSet,
    *,
    actor: User,
    dates_before: list[str],
) -> list[ClassOffering]:
    """Save a valid edit: the class, its dates and FAQ, a live class's splits and new dates notice.

    Args:
        form: A class form :func:`accepts_class_edit` passed.
        session_formset: Its dates, passed with it.
        faq_formset: Its FAQ rows, passed with it.
        actor: Who is saving.
        dates_before: :attr:`ClassOffering.date_lines` read before the forms were bound (#1740),
            so a live class's moved date is announced and opens the refund.

    Returns:
        The runs a live single class's later dates became (#823); empty when none did.

    Raises:
        RoomTakenError: Somebody took the class's Location since :func:`accepts_class_edit` (#1952).
            Nothing was saved.
    """
    with form.taking_room():
        offering = form.save()
        runs: list[ClassOffering] = []
        # One transaction: a split that fails leaves no new dates on an unsplit live class.
        with transaction.atomic():
            session_formset.save()
            offering.apply_scheduling_model()
            faq_formset.save()
            if offering.status == ClassOffering.Status.PUBLISHED:
                # A live single class given several dates becomes one run per date on this save (#823).
                runs = offering.split_dates_into_runs(actor)
                offering.announce_new_dates(dates_before, actor=actor)
    offering.mark_eventbrite_edit_saved()
    return runs
