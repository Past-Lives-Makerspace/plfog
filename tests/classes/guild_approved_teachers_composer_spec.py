"""BDD specs for the instructor composer's approved teachers check (#1677).

With a guild's "Only approved teachers" switch on, ``TeachClassOfferingForm`` refuses to put a
class under that guild's Class Types (main or also listed) for a member the guild has not
approved. A class already under them saves as before, and the admin composer has no such check.
"""

from __future__ import annotations

import pytest

from classes.factories import CategoryFactory, ClassOfferingFactory, InstructorFactory
from classes.forms import ClassOfferingForm, TeachClassOfferingForm, TeachPublishedClassForm
from classes.models import ClassOffering
from classes.spec.live_edit import live_facts
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db


def _data(category, teacher, **overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "title": "Throw a Qzx Bowl",
        "category": str(category.pk),
        "instructors": [str(teacher.pk)],
        "description": "Hands-on intro.",
        "price_cents": "100.00",
        "capacity": "6",
        "scheduling_model": ClassOffering.SchedulingModel.FIXED,
        "scheduling_type": ClassOffering.SchedulingType.SINGLE_SESSION,
    }
    data.update(overrides)
    return data


def _clay(*, on: bool = True):
    guild = GuildFactory(name="Qzx Clay Guild", teachers_approved_only=on)
    return guild, CategoryFactory(name="Qzx Clay", guild=guild)


def _form(category, teacher, *, instance: ClassOffering | None = None, **overrides: object) -> TeachClassOfferingForm:
    return TeachClassOfferingForm(
        data=_data(category, teacher, **overrides), instance=instance, teaching_member=teacher
    )


def describe_a_new_class():
    def it_refuses_a_member_the_guild_has_not_approved():
        guild, clay = _clay()
        form = _form(clay, InstructorFactory())
        assert not form.is_valid()
        error = form.errors["category"][0]
        assert error.startswith("Only teachers approved by Qzx Clay Guild can file a class under Qzx Clay.")
        assert error.endswith(guild.teacher_request_text)

    def it_refuses_an_also_listed_class_type_of_that_guild():
        _guild, clay = _clay()
        other = CategoryFactory(name="Qzx Other")
        form = _form(other, InstructorFactory(), also_listed_under=[str(clay.pk)])
        assert not form.is_valid()
        assert "Qzx Clay Guild" in form.errors["also_listed_under"][0]
        assert "category" not in form.errors

    def it_saves_for_an_approved_teacher():
        guild, clay = _clay()
        teacher = InstructorFactory()
        guild.approved_teachers.add(teacher)
        assert _form(clay, teacher).is_valid()

    def it_saves_for_the_guilds_staff():
        guild, clay = _clay()
        teacher = InstructorFactory()
        GuildStaffMembershipFactory(guild=guild, member=teacher)
        assert _form(clay, teacher).is_valid()

    def it_saves_for_anyone_while_the_switch_is_off():
        _guild, clay = _clay(on=False)
        assert _form(clay, InstructorFactory()).is_valid()

    def it_saves_under_a_class_type_with_no_guild():
        assert _form(CategoryFactory(name="Qzx Loose"), InstructorFactory()).is_valid()


def describe_an_existing_class():
    def it_saves_a_class_already_under_the_guild():
        _guild, clay = _clay()
        teacher = InstructorFactory()
        offering = ClassOfferingFactory(category=clay, instructor=teacher, status=ClassOffering.Status.DRAFT)
        assert _form(clay, teacher, instance=offering).is_valid()

    def it_refuses_moving_a_class_under_the_guild():
        _guild, clay = _clay()
        teacher = InstructorFactory()
        offering = ClassOfferingFactory(
            category=CategoryFactory(name="Qzx Wood"), instructor=teacher, status=ClassOffering.Status.DRAFT
        )
        form = _form(clay, teacher, instance=offering)
        assert not form.is_valid()
        assert "category" in form.errors


def _live_form(offering: ClassOffering, teacher, category) -> TeachPublishedClassForm:
    data = {**live_facts(offering, category=str(category.pk)), "description": "A hands-on class."}
    return TeachPublishedClassForm(data, instance=offering, can_edit_instructors=False, teaching_member=teacher)


def describe_a_live_class():
    def it_refuses_moving_it_under_the_guild():
        _guild, clay = _clay()
        teacher = InstructorFactory()
        offering = ClassOfferingFactory(
            category=CategoryFactory(name="Qzx Metal"), instructor=teacher, status=ClassOffering.Status.PUBLISHED
        )
        form = _live_form(offering, teacher, clay)
        assert not form.is_valid()
        assert "Qzx Clay Guild" in form.errors["category"][0]

    def it_saves_one_already_under_the_guild():
        _guild, clay = _clay()
        teacher = InstructorFactory()
        offering = ClassOfferingFactory(category=clay, instructor=teacher, status=ClassOffering.Status.PUBLISHED)
        form = _live_form(offering, teacher, clay)
        assert form.is_valid(), form.errors


def describe_the_admin_composer():
    def it_has_no_approved_teachers_check():
        assert not hasattr(ClassOfferingForm, "clean_guild_teachers")
