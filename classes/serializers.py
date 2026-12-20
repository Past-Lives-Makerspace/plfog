"""The shapes of the public classes API (#1756), for ``/api/v1/classes/``.

Each serializer reads a dict built in :mod:`classes.public_api`; the fields here are the whole
answer, so the schema on the docs page and a spec's exact key set agree with what is sent.
"""

from __future__ import annotations

from rest_framework import serializers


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
