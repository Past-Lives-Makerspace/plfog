"""REST serializers for the FOG API's ``/api/v1/feedback/`` (#1220), ``/api/v1/spotlight/`` (#1509),
``/api/v1/features/`` (#1815) and ``/api/v1/actions/`` (#1899)."""

from __future__ import annotations

from typing import ClassVar

from django.db.models.fields.files import FieldFile
from rest_framework import serializers

from core.models import Announcement, FeedbackComment, FeedbackRequest


def _photo_urls(serializer: serializers.Serializer, images: list[FieldFile]) -> list[str]:
    """Absolute URLs for ``images``; storage that already gives absolute ones is left alone."""
    request = serializer.context["request"]
    return [request.build_absolute_uri(image.url) for image in images]


class FeedbackCommentSerializer(serializers.ModelSerializer):
    """One message on a request's thread, as the inbox shows it: who, when, what, photos."""

    author_name = serializers.CharField(read_only=True)
    from_staff = serializers.BooleanField(source="is_from_staff", read_only=True)
    photo_urls = serializers.SerializerMethodField()

    class Meta:
        model = FeedbackComment
        fields: ClassVar = [
            "id",
            "author",
            "author_name",
            "from_staff",
            "body",
            "created_at",
            "edited_at",
            "photo_urls",
        ]
        read_only_fields: ClassVar = fields

    def get_photo_urls(self, comment: FeedbackComment) -> list[str]:
        return _photo_urls(self, [photo.image for photo in comment.photos.all()])


class FeedbackRequestSerializer(serializers.ModelSerializer):
    """One feedback request with its photos and whole comment thread. Read only."""

    sender_name = serializers.CharField(source="sender_label", read_only=True)
    status_label = serializers.CharField(read_only=True)
    assignee_name = serializers.CharField(source="assignee_label", read_only=True)
    photo_urls = serializers.SerializerMethodField()
    comments = FeedbackCommentSerializer(many=True, read_only=True)

    class Meta:
        model = FeedbackRequest
        fields: ClassVar = [
            "id",
            "category",
            "status",
            "status_label",
            "subject",
            "message",
            "user",
            "sender_name",
            "assignee",
            "assignee_name",
            "created_at",
            "status_changed_at",
            "github_issue_url",
            "photo_urls",
            "comments",
        ]
        read_only_fields: ClassVar = fields

    def get_photo_urls(self, feedback_request: FeedbackRequest) -> list[str]:
        return _photo_urls(self, [photo.image for photo in feedback_request.photos.all()])


class SpotlightSerializer(serializers.ModelSerializer):
    """One Spotlight message as Admin Tools > Spotlight lists it, with its status at ``context["now"]``. Read only.

    ``body`` is the stored sanitized HTML; ``text`` is its visible words, what the 160 limit counts.
    """

    text = serializers.CharField(read_only=True)
    status = serializers.SerializerMethodField()

    class Meta:
        model = Announcement
        fields: ClassVar = [
            "id",
            "body",
            "text",
            "is_active",
            "show_from",
            "show_until",
            "position",
            "status",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields: ClassVar = fields

    def get_status(self, announcement: Announcement) -> str:
        return announcement.status(self.context["now"]).value


class ChosenPersonSerializer(serializers.Serializer):
    """One member chosen for a feature (#1815): their member id, their name as staff screens show it, when added."""

    member = serializers.IntegerField(source="member_id", read_only=True)
    name = serializers.CharField(source="member.staff_label", read_only=True)
    added_at = serializers.DateTimeField(source="created_at", read_only=True)


class FeatureSerializer(serializers.Serializer):
    """One registry feature as Manage Features shows it (#1815): its state and its chosen people. Read only.

    Takes a mapping with ``key``, ``name``, ``state``, ``message`` and ``people`` (``FeatureAccess`` rows).
    ``message`` is the stored Coming soon text, blank when the default shows.
    """

    key = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    state = serializers.CharField(read_only=True)
    message = serializers.CharField(read_only=True)
    people = ChosenPersonSerializer(many=True, read_only=True)


class ActionParameterSerializer(serializers.Serializer):
    """One value in an action's address."""

    name = serializers.CharField()
    type = serializers.CharField(
        help_text="`int`, `slug`, `str`, `path`, `uuid`, or `regex` for one the path spells out."
    )


class ActionFieldSerializer(serializers.Serializer):
    """One name an action reads."""

    name = serializers.CharField()
    where = serializers.ChoiceField(
        ["form", "file", "query", "json"], help_text="Form body, uploaded file, query string or JSON body."
    )


class RefusedWritesSerializer(serializers.Serializer):
    """Why a token's writes to an action are refused."""

    when = serializers.ChoiceField(["always", "sometimes"])
    reason = serializers.CharField()


class PortalActionSerializer(serializers.Serializer):
    """One portal page or button (:class:`core.portal_actions.PortalAction`). Read only."""

    name = serializers.CharField(help_text="The view's name, as the call log records it.")
    surfaces = serializers.ListField(
        child=serializers.ChoiceField(["members", "public", "tours", "signage"]), help_text="The hosts that serve it."
    )
    path = serializers.CharField(help_text="The URL pattern, its parameters as `<type:name>`.")
    parameters = ActionParameterSerializer(many=True)
    methods = serializers.ListField(child=serializers.CharField())
    description = serializers.CharField(help_text="From the view's docstring; empty when it has none.")
    fields = ActionFieldSerializer(many=True)  # type: ignore[assignment]  # DRF takes it off the class.
    fields_complete = serializers.BooleanField(
        help_text="Whether the code reads no other name. When false, GET the page that carries the form."
    )
    refused = RefusedWritesSerializer(allow_null=True, help_text="Null when a token may write here.")
