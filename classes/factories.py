"""factory-boy factories for classes models."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import factory
from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import DjangoModelFactory, mute_signals

from classes import models
from membership.models import Member, MembershipPlan


class _MembershipPlanFactory(DjangoModelFactory):
    class Meta:
        model = MembershipPlan
        django_get_or_create = ("name",)

    name = "Standard"
    monthly_price = "50.00"


class CategoryFactory(DjangoModelFactory):
    class Meta:
        model = models.Category
        # An active guild makes its own Class Type on save (Guild.ensure_class_type), so asking
        # for that same name, slug and guild returns it; any other clash still fails loudly.
        django_get_or_create = ("name", "slug", "guild")

    name = factory.Sequence(lambda n: f"Category {n}")
    slug = factory.LazyAttribute(lambda o: o.name.lower().replace(" ", "-"))
    sort_order = 0
    guild = None


class UserFactory(DjangoModelFactory):
    class Meta:
        model = get_user_model()
        django_get_or_create = ("username",)

    username = factory.Sequence(lambda n: f"user{n}@example.com")
    email = factory.LazyAttribute(lambda o: o.username)


@mute_signals(post_save)
class InstructorFactory(DjangoModelFactory):
    """Creates a Member configured as an instructor (instructor_slug set).

    When ``user=`` is supplied the signal will have already auto-created a
    Member for that user. In that case we find and update it so the test isn't
    left with two conflicting records.

    ``post_save`` is muted so the ``auto_provision_member_user`` signal does not
    auto-provision a User for a default (``user=None``) instructor — instructors
    stay unlinked unless a test supplies a user, matching prior behaviour.
    """

    class Meta:
        model = Member

    membership_plan = factory.SubFactory(_MembershipPlanFactory)
    full_legal_name = factory.Sequence(lambda n: f"Instructor {n}")
    _pre_signup_email = factory.Sequence(lambda n: f"instructor{n}@example.com")
    instructor_slug = factory.LazyAttribute(lambda o: o.full_legal_name.lower().replace(" ", "-"))
    about_me = "A great teacher."
    status = Member.Status.ACTIVE
    # Slug holders are grandfathered into the teaching unlock by migration 0110;
    # the factory mirrors that so instructor fixtures pass the teach-portal gate.
    instructor_oriented_at = factory.LazyFunction(timezone.now)
    user = None

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        user = kwargs.get("user")
        if user is not None:
            # The signal auto-created a Member when the User was saved. Update it.
            member, _ = Member.objects.update_or_create(
                user=user,
                defaults={k: v for k, v in kwargs.items() if k != "user"},
            )
            return member
        return super()._create(model_class, *args, **kwargs)


READY_DESCRIPTION = "A hands-on class where you build a real project, learn the tools safely, and take your work home."
# A description in the shape that was refused in issue #425: 63 typed characters, two of its phrases
# in angle brackets. The class page renders every one of them (the description is escaped, never
# parsed as HTML), and strip_tags used to read the brackets as markup and count 27.
BRACKETED_DESCRIPTION = "Wear <closed toe shoes> and bring <safety glasses> to the shop."


def daytime(moment: datetime) -> datetime:
    """``moment`` at 10:00 local time, for a seeded session that must read the same at any hour (#1033).

    A session seeded at the current time of day sits two hours from midnight every night and,
    two nights before clocks fall back, ends or starts inside the 1 AM hour that happens twice,
    which the composer's ``datetime-local`` round trip cannot place. Ten in the morning is never
    in a transition and never crosses a date.
    """
    return timezone.localtime(moment).replace(hour=10, minute=0, second=0, microsecond=0)


class ClassOfferingFactory(DjangoModelFactory):
    class Meta:
        model = models.ClassOffering

    title = factory.Sequence(lambda n: f"Class {n}")
    slug = factory.LazyAttribute(lambda o: o.title.lower().replace(" ", "-"))
    category = factory.SubFactory(CategoryFactory)
    instructor = factory.SubFactory(InstructorFactory)
    description = "A hands-on class."
    price_cents = 5000
    capacity = 6
    # A class built with Eventbrite on has been agreed to (#725), as ticking Submit to Eventbrite
    # leaves it; pass eventbrite_rules_agreed_at=None for one switched on before the rules existed.
    eventbrite_enabled = False
    eventbrite_rules_agreed_at = factory.LazyAttribute(lambda o: timezone.now() if o.eventbrite_enabled else None)
    status = models.ClassOffering.Status.DRAFT
    scheduling_type = models.ClassOffering.SchedulingType.SINGLE_SESSION
    # Submitting a class for review requires its own hero photo AND one gallery
    # photo (see ClassOffering.has_submittable_image), so a factory-built offering
    # carries both by default. Pass image="" to model a class with no hero of its
    # own (e.g. category-hero-fallback tests) and gallery=0 for one with no
    # gallery (empty-state or exact-count tests).
    image = factory.django.ImageField(width=4, height=4, color="blue")

    @classmethod
    def _create(cls, model_class: Any, *args: Any, **kwargs: Any) -> models.ClassOffering:
        """``instructor=a`` lists ``a`` as the class's one instructor (#780).

        The member goes on the roster, never into the payee column: the save after
        :meth:`ClassOffering.set_instructors` writes the column from the first row, as it does for
        every class in production. ``instructor=None`` makes a class nobody is listed on.
        """
        instructor = kwargs.pop("instructor", None)
        offering = super()._create(model_class, *args, **kwargs)
        if instructor is not None:
            offering.set_instructors([instructor])
        return offering

    @classmethod
    def _build(cls, model_class: Any, *args: Any, **kwargs: Any) -> models.ClassOffering:
        """An unsaved class names ``instructor=a`` in :attr:`ClassOffering.instructor_list`, as the composer does."""
        instructor = kwargs.pop("instructor", None)
        offering = super()._build(model_class, *args, **kwargs)
        if instructor is not None:
            offering.pending_instructors = [instructor]
        return offering

    @factory.post_generation
    def gallery(obj, create, extracted, **kwargs):  # noqa: N805  # factory-boy hook, obj is the instance
        if not create:
            return
        count = 1 if extracted is None else extracted
        for i in range(count):
            ClassImageFactory(class_offering=obj, sort_order=i)

    @factory.post_generation
    def instructors(obj, create, extracted, **kwargs):  # noqa: N805  # factory-boy hook, obj is the instance
        """``instructors=[b, a]`` lists exactly those members in that order (#686): b first and the payee,
        whatever ``instructor`` said. The row ``_create`` listed from ``instructor`` is cleared first,
        because ``set_instructors`` keeps a listed member's place and would otherwise put a first
        ``instructor=a`` ahead of b. Left out, the class keeps that one row.
        """
        if not create or extracted is None:
            return
        obj.instructor_rows.all().delete()
        obj.set_instructors(list(extracted))

    @factory.post_generation
    def ready(obj, create, extracted, **kwargs):  # noqa: N805  # factory-boy hook, obj is the instance
        """``ready=True`` makes the class pass every readiness check (``ClassOffering.readiness``).

        Adds a real description and one session two days out on top of the default hero,
        gallery photo, and capacity. Specs that submit or publish a class use it; everything
        else keeps the lean default so unrelated suites never gain a session.
        """
        if not create or not extracted:
            return
        obj.description = READY_DESCRIPTION
        obj.save(update_fields=["description"])
        start = daytime(timezone.now() + timedelta(days=2))
        ClassSessionFactory(class_offering=obj, starts_at=start, ends_at=start + timedelta(hours=2))


class SeriesClassOfferingFactory(ClassOfferingFactory):
    """A series-package offering. Pass ``session_count=N`` to attach N weekly sessions."""

    class Meta:
        model = models.ClassOffering
        skip_postgeneration_save = True

    scheduling_type = models.ClassOffering.SchedulingType.SERIES_PACKAGE

    @factory.post_generation
    def session_count(self, create, extracted, **kwargs):
        if not create or not extracted:
            return
        # Start one week out so every session is upcoming (views filter on
        # ``starts_at >= now``); spacing one week apart mirrors a real course.
        base = daytime(timezone.now() + timedelta(days=7))
        for i in range(extracted):
            ClassSessionFactory(
                class_offering=self,
                starts_at=base + timedelta(days=7 * i),
                ends_at=base + timedelta(days=7 * i, hours=2),
            )


class ClassImageFactory(DjangoModelFactory):
    class Meta:
        model = models.ClassImage

    class_offering = factory.SubFactory(ClassOfferingFactory)
    image = factory.django.ImageField(width=4, height=4, color="red")
    alt_text = ""
    sort_order = 0


class ClassFaqFactory(DjangoModelFactory):
    class Meta:
        model = models.ClassFaq

    class_offering = factory.SubFactory(ClassOfferingFactory)
    question = factory.Sequence(lambda n: f"Question {n}?")
    answer = "An answer."
    sort_order = 0


class ClassSessionFactory(DjangoModelFactory):
    class Meta:
        model = models.ClassSession

    class_offering = factory.SubFactory(ClassOfferingFactory)
    starts_at = factory.LazyFunction(timezone.now)
    ends_at = factory.LazyAttribute(lambda o: o.starts_at + timedelta(hours=2))


class DiscountCodeFactory(DjangoModelFactory):
    class Meta:
        model = models.DiscountCode

    code = factory.Sequence(lambda n: f"CODE{n}")
    discount_pct = 20
    is_active = True
    # Codes default to unapproved on the model (approval is a deliberate act); the
    # factory approves by default so fixtures represent a usable code. Tests that
    # exercise the pending state pass ``is_approved=False`` explicitly.
    is_approved = True


class InstructorResourceFactory(DjangoModelFactory):
    """One link in the Instructor Resources card (#765); pass ``sort_order`` to fix its place."""

    class Meta:
        model = models.InstructorResource

    label = factory.Sequence(lambda n: f"Resource {n}")
    url = factory.Sequence(lambda n: f"https://resources.example.com/link-{n}")
    sort_order = factory.Sequence(lambda n: n)


class RegistrationFactory(DjangoModelFactory):
    class Meta:
        model = models.Registration

    class_offering = factory.SubFactory(ClassOfferingFactory)
    first_name = "Test"
    last_name = "User"
    email = factory.Sequence(lambda n: f"test{n}@example.com")
    amount_paid_cents = 0
