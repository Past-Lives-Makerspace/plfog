"""The shapes of the classes API: the public read (#1756) and the admins' authoring (#1793).

Each public serializer reads a dict built in :mod:`classes.public_api`; the fields there are the
whole answer, so the schema on the docs page and a spec's exact key set agree with what is sent.
The ``Managed*`` serializers read the models for ``/api/v1/classes/manage/`` and only read: every
write goes through the composer's forms (:mod:`classes.authoring_api`).
"""

from __future__ import annotations

from typing import Any

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from classes.models import (
    ClassFaq,
    ClassImage,
    ClassOffering,
    ClassSession,
    RegistrationQuestion,
    is_locked_class_faq,
)
from classes.public_api import absolute_url

#: The largest id a row can have (a Postgres integer), so a bigger number is a 400, not an overflow.
MAX_ID = 2**31 - 1


class ClassPhotoSerializer(serializers.Serializer):
    url = serializers.URLField(help_text="Absolute address of the photo.")
    alt = serializers.CharField(help_text="Alt text for the photo.")
    position = serializers.CharField(help_text="CSS `object-position` that keeps the photo's subject in frame.")


class ClassCategoryRefSerializer(serializers.Serializer):
    name = serializers.CharField()
    slug = serializers.CharField()


class ClassGuildSerializer(serializers.Serializer):
    name = serializers.CharField()
    slug = serializers.CharField()
    about = serializers.CharField(help_text="The guild's About text, as the class page shows it. May be blank.")


class ClassCardSerializer(serializers.Serializer):
    slug = serializers.CharField(
        help_text="The class's public slug; read the whole class at `/api/v1/classes/<slug>/`."
    )
    title = serializers.CharField()
    subtitle = serializers.CharField()
    url = serializers.URLField(help_text="The class's page on the portal.")
    image = ClassPhotoSerializer(allow_null=True, help_text="The class's photo, else its Class Type's, else null.")
    category = ClassCategoryRefSerializer()
    instructors = serializers.ListField(child=serializers.CharField(), help_text="Public names, in order.")
    price_cents = serializers.IntegerField(help_text="Full price of the soonest open run, in cents.")
    sale_price_cents = serializers.IntegerField(help_text="Its price after any sale; the full price with no sale.")
    flexible = serializers.BooleanField(help_text="Book any time: the student picks a day with the instructor.")
    flexible_window = serializers.CharField(help_text="A flexible class's booking window in words, or blank.")
    starts_at = serializers.DateTimeField(allow_null=True, help_text="First session of the soonest open run.")
    ends_at = serializers.DateTimeField(allow_null=True, help_text="End of that first session.")
    sessions = serializers.IntegerField(help_text="Sessions in the soonest open run; 1 for a flexible class.")
    spots_left = serializers.IntegerField(allow_null=True, help_text="Seats left in the soonest run; null if flexible.")
    sold_out = serializers.BooleanField(help_text="True when every open run is full (each still takes a waitlist).")
    open_runs = serializers.IntegerField(help_text="How many runs (dates) of this class are open for sign up.")


class ClassSessionSerializer(serializers.Serializer):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()


class ClassRunSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    starts_at = serializers.DateTimeField(allow_null=True, help_text="First session; null for a flexible run.")
    ends_at = serializers.DateTimeField(allow_null=True, help_text="End of the last session; null if flexible.")
    sessions = ClassSessionSerializer(many=True, help_text="Every session; one sign-up covers all of a series.")
    series = serializers.BooleanField(help_text="One registration enrolls in every session.")
    flexible = serializers.BooleanField()
    flexible_window = serializers.CharField(help_text="The booking window in words, or blank.")
    price_cents = serializers.IntegerField()
    sale_price_cents = serializers.IntegerField(help_text="Price after any sale; equals `price_cents` with no sale.")
    sale_label = serializers.CharField(help_text='What the sale saves, as "20% off" or "$15 off"; blank with no sale.')
    capacity = serializers.IntegerField(allow_null=True, help_text="Largest class size; null if flexible.")
    spots_left = serializers.IntegerField(allow_null=True, help_text="Seats left; null if flexible (no seat cap).")
    sold_out = serializers.BooleanField()
    waitlist_open = serializers.BooleanField(help_text="A full run takes a waitlist through its register link.")
    registration_closes_at = serializers.DateTimeField(allow_null=True)
    minimum_signups = serializers.IntegerField(
        allow_null=True, help_text="Sign-ups the run needs by the close, or it is cancelled and refunded."
    )
    register_url = serializers.URLField(
        allow_null=True,
        help_text="This run's register page on the portal (its waitlist when full); null while sign-up is off.",
    )


class ClassTeacherSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Public name.")
    photo = serializers.URLField(allow_null=True)
    bio = serializers.CharField(help_text="Teaching bio. May be blank.")
    profile_url = serializers.URLField(allow_null=True, help_text="Public instructor page, or null when none.")


class ClassDetailSerializer(serializers.Serializer):
    slug = serializers.CharField()
    title = serializers.CharField()
    subtitle = serializers.CharField()
    url = serializers.URLField()
    description_html = serializers.CharField(help_text="Sanitized HTML, as the class page renders it.")
    image = ClassPhotoSerializer(allow_null=True)
    gallery = ClassPhotoSerializer(many=True)
    category = ClassCategoryRefSerializer()
    guild = ClassGuildSerializer(allow_null=True)
    instructors = ClassTeacherSerializer(many=True)
    prerequisites = serializers.CharField()
    materials_included = serializers.CharField()
    materials_to_bring = serializers.CharField()
    safety_requirements = serializers.CharField()
    age_minimum = serializers.IntegerField(allow_null=True)
    age_note = serializers.CharField(help_text="A note on minors and guardians. May be blank.")
    flexible = serializers.BooleanField()
    flexible_booking = serializers.CharField(help_text="How booking a flexible class works, or blank.")
    flexible_note = serializers.CharField(help_text="The instructor's note on a flexible class, or blank.")
    runs = ClassRunSerializer(many=True, help_text="Every run open for sign up, soonest first; empty when none is.")


class ClassCategorySerializer(serializers.Serializer):
    name = serializers.CharField()
    slug = serializers.CharField(help_text="Filter the class list with `?category=<slug>`.")
    url = serializers.URLField(help_text="The Class Type's page on the portal.")
    guild = ClassGuildSerializer(allow_null=True)
    image = ClassPhotoSerializer(allow_null=True)
    open_classes = serializers.IntegerField(help_text="Classes open for sign up listed under it.")


class ClassInstructorClassSerializer(serializers.Serializer):
    slug = serializers.CharField()
    title = serializers.CharField()
    url = serializers.URLField()


class ClassInstructorSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Public name.")
    slug = serializers.CharField()
    url = serializers.URLField(help_text="The public instructor page.")
    photo = serializers.URLField(allow_null=True)
    bio = serializers.CharField(help_text="Teaching bio. May be blank.")
    classes = ClassInstructorClassSerializer(many=True, help_text="Their classes open for sign up, soonest first.")


# --- Authoring (#1793): ``/api/v1/classes/manage/``, admins only -----------------------------


class ManagedSessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassSession
        fields = ["id", "starts_at", "ends_at"]


class ManagedFaqSerializer(serializers.ModelSerializer):
    class Meta:
        model = ClassFaq
        fields = ["id", "question", "answer"]


def _photo_url(serializer: serializers.Serializer, file: Any) -> str | None:
    """A stored photo's absolute address, as the public read gives it, or None when there is none."""
    if not file:
        return None
    return absolute_url(serializer.context["request"], file.url)


# The bounds below are the schema's only. The range is the composer form's rule
# (``classes.class_images.hero_crop_box`` and ``card_focus_point``), checked after the JSON type, so a
# value out of range is refused with the composer's own words rather than DRF's.


@extend_schema_field({"type": "integer", "minimum": 0, "maximum": MAX_ID})
class _PixelEdge(serializers.IntegerField):
    """A crop box edge: 0 up to the largest value the row holds."""


@extend_schema_field({"type": "integer", "minimum": 1, "maximum": MAX_ID})
class _PixelLength(serializers.IntegerField):
    """A crop box width or height: at least one pixel."""


@extend_schema_field({"type": "integer", "minimum": 0, "maximum": 100})
class _Percent(serializers.IntegerField):
    """A focal point's percentage."""


class ManagedCropBoxSerializer(serializers.Serializer):
    x = _PixelEdge(help_text="Left edge, in the uploaded photo's pixels.")
    y = _PixelEdge(help_text="Top edge, in the uploaded photo's pixels.")
    w = _PixelLength(help_text="Width in pixels.")
    h = _PixelLength(help_text="Height in pixels.")


class ManagedPointSerializer(serializers.Serializer):
    x = _Percent(help_text="Percent across, 0 to 100.")
    y = _Percent(help_text="Percent down, 0 to 100.")


class ManagedHeroSerializer(serializers.Serializer):
    """A class's hero photo as the composer holds it: the upload, its cropped copy, the box and the card's focus."""

    image = serializers.SerializerMethodField(help_text="Absolute address of the uploaded photo, or null.")
    cropped = serializers.SerializerMethodField(
        help_text="Absolute address of the copy cut to the crop box, which the class page and cards show; "
        "null with no box."
    )
    hero_crop = serializers.SerializerMethodField(help_text="The crop box, or null.")
    card_focus = serializers.SerializerMethodField(
        help_text="Where the catalog card centres the photo, or null to follow the banner."
    )

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, offering: ClassOffering) -> str | None:
        return _photo_url(self, offering.image)

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_cropped(self, offering: ClassOffering) -> str | None:
        return _photo_url(self, offering.hero_cropped)

    @extend_schema_field(ManagedCropBoxSerializer(allow_null=True))
    def get_hero_crop(self, offering: ClassOffering) -> dict[str, int] | None:
        if not (offering.hero_crop_w and offering.hero_crop_h):
            return None
        return {
            "x": offering.hero_crop_x or 0,
            "y": offering.hero_crop_y or 0,
            "w": offering.hero_crop_w,
            "h": offering.hero_crop_h,
        }

    @extend_schema_field(ManagedPointSerializer(allow_null=True))
    def get_card_focus(self, offering: ClassOffering) -> dict[str, int] | None:
        if offering.card_focus_x is None or offering.card_focus_y is None:
            return None
        return {"x": offering.card_focus_x, "y": offering.card_focus_y}


class ManagedImageSerializer(serializers.ModelSerializer):
    """One gallery photo."""

    url = serializers.SerializerMethodField(help_text="Absolute address of the photo.")
    focus = serializers.SerializerMethodField(help_text="Where the gallery frame centres the photo, or null.")

    class Meta:
        model = ClassImage
        fields = ["id", "url", "alt_text", "sort_order", "focus"]
        read_only_fields = fields

    @extend_schema_field(serializers.URLField())
    def get_url(self, img: ClassImage) -> str | None:
        return _photo_url(self, img.image)

    @extend_schema_field(ManagedPointSerializer(allow_null=True))
    def get_focus(self, img: ClassImage) -> dict[str, int] | None:
        if img.focus_x is None or img.focus_y is None:
            return None
        return {"x": img.focus_x, "y": img.focus_y}


class ManagedClassSerializer(serializers.ModelSerializer):
    """A class as its composer holds it, in every status: what a create or edit takes, plus its rows.

    Every writable field reads back as it was written: ``category`` and ``also_listed_under`` as
    Class Type slugs, ``instructors`` as member ids in order, ``area`` as a location id.
    """

    category = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    also_listed_under = serializers.SlugRelatedField(slug_field="slug", many=True, read_only=True)
    instructors = serializers.SerializerMethodField(help_text="Member ids, in the order the class lists them.")
    area = serializers.PrimaryKeyRelatedField(read_only=True, help_text="Location id, or null.")
    search_title = serializers.SerializerMethodField(
        help_text="The class's search title; blank uses the generated one."
    )
    search_description = serializers.SerializerMethodField(
        help_text="The class's search description; blank uses the generated one."
    )
    sessions = ManagedSessionSerializer(many=True, read_only=True, help_text="Every date, soonest first.")
    faqs = serializers.SerializerMethodField(
        help_text="The class's own FAQ rows in order. Empty shows the standard questions on the class page."
    )
    hero = serializers.SerializerMethodField(help_text="The hero photo; change it under `hero/`.")
    images = serializers.SerializerMethodField(help_text="The gallery, cover first; change it under `images/`.")

    class Meta:
        model = ClassOffering
        fields = [
            "id",
            "status",
            "slug",
            "title",
            "subtitle",
            "category",
            "also_listed_under",
            "instructors",
            "area",
            "description",
            "prerequisites",
            "materials_included",
            "materials_to_bring",
            "safety_requirements",
            "age_minimum",
            "age_guardian_note",
            "price_cents",
            "capacity",
            "minimum_signups",
            "scheduling_model",
            "scheduling_type",
            "flexible_note",
            "flexible_booking_text",
            "flexible_starts_on",
            "flexible_ends_on",
            "registration_cutoff_hours",
            "space_open",
            "space_note",
            "is_private",
            "private_for_name",
            "video_url",
            "search_title",
            "search_description",
            "sessions",
            "faqs",
            "hero",
            "images",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_instructors(self, offering: ClassOffering) -> list[int]:
        return [member.pk for member in offering.instructor_list]

    def get_search_title(self, offering: ClassOffering) -> str:
        return offering.class_record.search_title if offering.class_record_id else ""

    def get_search_description(self, offering: ClassOffering) -> str:
        return offering.class_record.search_description if offering.class_record_id else ""

    @extend_schema_field(ManagedFaqSerializer(many=True))
    def get_faqs(self, offering: ClassOffering) -> list[dict[str, Any]]:
        own = [faq for faq in offering.faqs.all() if not is_locked_class_faq(faq.question)]
        return list(ManagedFaqSerializer(own, many=True).data)

    @extend_schema_field(ManagedHeroSerializer)
    def get_hero(self, offering: ClassOffering) -> dict[str, Any]:
        return dict(ManagedHeroSerializer(offering, context=self.context).data)

    @extend_schema_field(ManagedImageSerializer(many=True))
    def get_images(self, offering: ClassOffering) -> list[dict[str, Any]]:
        return list(ManagedImageSerializer(offering.gallery_images.all(), many=True, context=self.context).data)


class ManagedQuestionSerializer(serializers.ModelSerializer):
    """A registration question, asked of every registrant on every class."""

    choices = serializers.ListField(
        source="choices_json", child=serializers.CharField(), help_text="A Single choice question's options."
    )

    class Meta:
        model = RegistrationQuestion
        fields = [
            "id",
            "prompt",
            "question_type",
            "choices",
            "is_required",
            "is_active",
            "sort_order",
            "mailchimp_tag",
            "created_at",
        ]
        read_only_fields = fields


# What a write sends. These document the request on the docs page and check the body's JSON types
# before the composer's forms see it (``authoring_api.typed``): a wrong type is a 400 here, never a
# 500 or a value misread. Every field is optional and blank text passes, because what a class or
# question needs is the forms' rule, refused there with the portal's own words.


class ManagedClassWriteSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True)
    subtitle = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False, help_text="The Class Type's slug.")
    also_listed_under = serializers.ListField(
        child=serializers.CharField(), required=False, help_text="More Class Type slugs it is listed under."
    )
    instructors = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID),
        required=False,
        help_text="Member ids, first one paid.",
    )
    area = serializers.IntegerField(required=False, allow_null=True, help_text="A location id, or null.")
    description = serializers.CharField(
        required=False, allow_blank=True, help_text="HTML, cleaned as the composer cleans it, or plain text."
    )
    prerequisites = serializers.CharField(required=False, allow_blank=True)
    materials_included = serializers.CharField(required=False, allow_blank=True)
    materials_to_bring = serializers.CharField(required=False, allow_blank=True)
    safety_requirements = serializers.CharField(required=False, allow_blank=True)
    age_minimum = serializers.IntegerField(required=False, allow_null=True)
    age_guardian_note = serializers.CharField(required=False, allow_blank=True)
    price_cents = serializers.IntegerField(required=False, help_text="Whole cents; at least 100.")
    capacity = serializers.IntegerField(required=False)
    minimum_signups = serializers.IntegerField(required=False, allow_null=True)
    scheduling_model = serializers.ChoiceField(ClassOffering.SchedulingModel.choices, required=False)
    scheduling_type = serializers.ChoiceField(ClassOffering.SchedulingType.choices, required=False)
    flexible_note = serializers.CharField(required=False, allow_blank=True)
    flexible_booking_text = serializers.CharField(required=False, allow_blank=True)
    flexible_starts_on = serializers.DateField(required=False, allow_null=True)
    flexible_ends_on = serializers.DateField(required=False, allow_null=True)
    registration_cutoff_hours = serializers.IntegerField(
        required=False, allow_null=True, help_text="Hours before the first date sign-up closes; null never closes."
    )
    space_open = serializers.BooleanField(required=False)
    space_note = serializers.CharField(required=False, allow_blank=True)
    is_private = serializers.BooleanField(required=False)
    private_for_name = serializers.CharField(required=False, allow_blank=True)
    video_url = serializers.CharField(required=False, allow_blank=True)
    search_title = serializers.CharField(required=False, allow_blank=True)
    search_description = serializers.CharField(required=False, allow_blank=True)


class ManagedSessionWriteSerializer(serializers.Serializer):
    starts_at = serializers.DateTimeField(required=False, help_text="With no UTC offset, read as Pacific time.")
    ends_at = serializers.DateTimeField(required=False, help_text="With no UTC offset, read as Pacific time.")


class ManagedFaqWriteSerializer(serializers.Serializer):
    question = serializers.CharField(required=False, allow_blank=True)
    answer = serializers.CharField(required=False, allow_blank=True)


class ManagedReorderSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID), help_text="Every row's id once, in order."
    )


class ManagedHeroWriteSerializer(serializers.Serializer):
    hero_crop = ManagedCropBoxSerializer(
        required=False,
        help_text="The crop box, in the uploaded photo's pixels. The class page shows what is inside it.",
    )
    card_focus = ManagedPointSerializer(
        required=False, allow_null=True, help_text="Where the catalog card centres the photo; null follows the banner."
    )


class ManagedImageWriteSerializer(serializers.Serializer):
    alt_text = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False, help_text="Kept to its first 255 characters."
    )
    focus = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text='Where the gallery frame centres the photo: `{"x": 0 to 100, "y": 0 to 100}`, '
        'or `{"x": null, "y": null}` for the centre.',
    )


class ManagedImageUploadSerializer(serializers.Serializer):
    image = serializers.ImageField(
        help_text="A JPG, PNG, WEBP or HEIC photo, stored as JPEG. One too big, or over 50 million pixels, is a 400 saying so."
    )


class ManagedQuestionWriteSerializer(serializers.Serializer):
    prompt = serializers.CharField(required=False, allow_blank=True)
    question_type = serializers.ChoiceField(RegistrationQuestion.QuestionType.choices, required=False)
    choices = serializers.ListField(child=serializers.CharField(), required=False)
    is_required = serializers.BooleanField(required=False)
    is_active = serializers.BooleanField(required=False)
    sort_order = serializers.IntegerField(required=False)
    mailchimp_tag = serializers.CharField(required=False, allow_blank=True)


class ManagedCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, help_text="Required. Emailed to everyone registered; at most 300 characters."
    )
    refund_paid = serializers.BooleanField(
        help_text=(
            "Required, with no default. True refunds in full every site signup paid by card or credit (the "
            "Cancel class box's Refund all); an Eventbrite ticket or money paid by hand is left to the "
            "refunders. False leaves every refund to the refunders. True needs refund authority."
        ),
    )


class ManagedRefundsSerializer(serializers.Serializer):
    refunded = serializers.IntegerField(
        help_text="Paid signups queued for a full refund with the cancel: site signups paid by card or credit."
    )
    left_for_refunders = serializers.IntegerField(
        help_text=(
            "Paid signups the cancel did not refund (an Eventbrite ticket, money paid by hand, or every paid one "
            "with refund_paid false). The refunders are told."
        )
    )


class ManagedCancelledClassSerializer(ManagedClassSerializer):
    """A class just cancelled, with what the cancel did about its paid signups."""

    refunds = serializers.SerializerMethodField()

    class Meta(ManagedClassSerializer.Meta):
        fields = [*ManagedClassSerializer.Meta.fields, "refunds"]

    @extend_schema_field(ManagedRefundsSerializer)
    def get_refunds(self, offering: ClassOffering) -> dict[str, int]:
        return dict(ManagedRefundsSerializer(self.context["refunds"]).data)
