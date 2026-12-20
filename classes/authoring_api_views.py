"""Authoring classes through the API (#1793): ``/api/v1/classes/manage/``, admin tokens only.

A separate surface from the public read in :mod:`classes.api_views`: token or session auth (the
API's defaults), :class:`~api.permissions.IsFogAdmin` on every route, reads included, JSON bodies,
and none of the public read's cross origin headers or cache. Every write is an admin composer save,
built in :mod:`classes.authoring_api`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema_view, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin
from api.schema import ADMIN_TOKEN, operation
from classes import authoring_api
from classes.models import ClassOffering, ClassOfferingQuerySet, RegistrationQuestion
from classes.serializers import ManagedClassSerializer, ManagedQuestionSerializer

if TYPE_CHECKING:
    from django.contrib.auth.models import User

_COMPOSER = (
    "Checked and saved exactly as the admin class composer saves: a refusal is a 400 naming the field "
    "with the composer's message (`non_field_errors` for one that names none)."
)
_NESTED = (
    f"{_COMPOSER} Answers with the whole class as saved. On a live single class, a later date becomes "
    "its own run of the class, as the composer does."
)

_SESSION_PK = OpenApiParameter("session_pk", OpenApiTypes.INT, OpenApiParameter.PATH, description="The date's id.")
_FAQ_PK = OpenApiParameter("faq_pk", OpenApiTypes.INT, OpenApiParameter.PATH, description="The FAQ row's id.")
_STATUS = OpenApiParameter(
    "status",
    OpenApiTypes.STR,
    OpenApiParameter.QUERY,
    required=False,
    enum=ClassOffering.Status.values,
    description="Only classes in this status.",
)
_CATEGORY = OpenApiParameter(
    "category",
    OpenApiTypes.STR,
    OpenApiParameter.QUERY,
    required=False,
    description="Only classes filed or also listed under this Class Type's slug.",
)

_CLASS_WRITE = inline_serializer(
    "ManagedClassWrite",
    {
        "title": serializers.CharField(required=False),
        "subtitle": serializers.CharField(required=False, allow_blank=True),
        "category": serializers.CharField(required=False, help_text="The Class Type's slug."),
        "also_listed_under": serializers.ListField(
            child=serializers.CharField(), required=False, help_text="More Class Type slugs it is listed under."
        ),
        "instructors": serializers.ListField(
            child=serializers.IntegerField(), required=False, help_text="Member ids, first one paid."
        ),
        "area": serializers.IntegerField(required=False, allow_null=True, help_text="A location id, or null."),
        "description": serializers.CharField(
            required=False, allow_blank=True, help_text="HTML, cleaned as the composer cleans it, or plain text."
        ),
        "prerequisites": serializers.CharField(required=False, allow_blank=True),
        "materials_included": serializers.CharField(required=False, allow_blank=True),
        "materials_to_bring": serializers.CharField(required=False, allow_blank=True),
        "safety_requirements": serializers.CharField(required=False, allow_blank=True),
        "age_minimum": serializers.IntegerField(required=False, allow_null=True),
        "age_guardian_note": serializers.CharField(required=False, allow_blank=True),
        "price_cents": serializers.IntegerField(required=False, help_text="Whole cents; at least 100."),
        "capacity": serializers.IntegerField(required=False),
        "minimum_signups": serializers.IntegerField(required=False, allow_null=True),
        "scheduling_model": serializers.ChoiceField(ClassOffering.SchedulingModel.choices, required=False),
        "scheduling_type": serializers.ChoiceField(ClassOffering.SchedulingType.choices, required=False),
        "flexible_note": serializers.CharField(required=False, allow_blank=True),
        "flexible_booking_text": serializers.CharField(required=False, allow_blank=True),
        "flexible_starts_on": serializers.DateField(required=False, allow_null=True),
        "flexible_ends_on": serializers.DateField(required=False, allow_null=True),
        "registration_cutoff_hours": serializers.IntegerField(
            required=False, allow_null=True, help_text="Hours before the first date sign-up closes; null never closes."
        ),
        "space_open": serializers.BooleanField(required=False),
        "space_note": serializers.CharField(required=False, allow_blank=True),
        "is_private": serializers.BooleanField(required=False),
        "private_for_name": serializers.CharField(required=False, allow_blank=True),
        "video_url": serializers.CharField(required=False, allow_blank=True),
        "search_title": serializers.CharField(required=False, allow_blank=True),
        "search_description": serializers.CharField(required=False, allow_blank=True),
    },
)
_SESSION_WRITE = inline_serializer(
    "ManagedSessionWrite",
    {"starts_at": serializers.DateTimeField(required=False), "ends_at": serializers.DateTimeField(required=False)},
)
_FAQ_WRITE = inline_serializer(
    "ManagedFaqWrite",
    {"question": serializers.CharField(required=False), "answer": serializers.CharField(required=False)},
)
_REORDER = inline_serializer(
    "ManagedReorder",
    {"ids": serializers.ListField(child=serializers.IntegerField(), help_text="Every row's id once, in order.")},
)
_QUESTION_WRITE = inline_serializer(
    "ManagedQuestionWrite",
    {
        "prompt": serializers.CharField(required=False),
        "question_type": serializers.ChoiceField(RegistrationQuestion.QuestionType.choices, required=False),
        "choices": serializers.ListField(child=serializers.CharField(), required=False),
        "is_required": serializers.BooleanField(required=False),
        "is_active": serializers.BooleanField(required=False),
        "sort_order": serializers.IntegerField(required=False),
        "mailchimp_tag": serializers.CharField(required=False, allow_blank=True),
    },
)

# Made-up example data for the docs page; no real class or person.
_CREATE_EXAMPLE = {
    "title": "Intro to Woodturning",
    "subtitle": "Turn your first bowl",
    "category": "woodworking",
    "instructors": [42],
    "area": 3,
    "description": "<p>Learn the lathe from mounting a blank to the last cut.</p>",
    "price_cents": 9500,
    "capacity": 6,
    "minimum_signups": 2,
    "registration_cutoff_hours": 48,
}
_CLASS_EXAMPLE = {
    "id": 101,
    "status": "draft",
    "slug": "intro-to-woodturning",
    "title": "Intro to Woodturning",
    "subtitle": "Turn your first bowl",
    "category": "woodworking",
    "also_listed_under": [],
    "instructors": [42],
    "area": 3,
    "description": "<p>Learn the lathe from mounting a blank to the last cut.</p>",
    "prerequisites": "",
    "materials_included": "A blank and the use of every tool.",
    "materials_to_bring": "Closed toe shoes.",
    "safety_requirements": "Safety glasses are provided.",
    "age_minimum": 16,
    "age_guardian_note": "",
    "price_cents": 9500,
    "capacity": 6,
    "minimum_signups": 2,
    "scheduling_model": "fixed",
    "scheduling_type": "single_session",
    "flexible_note": "",
    "flexible_booking_text": "",
    "flexible_starts_on": None,
    "flexible_ends_on": None,
    "registration_cutoff_hours": 48,
    "space_open": True,
    "space_note": "",
    "is_private": False,
    "private_for_name": "",
    "video_url": "",
    "search_title": "",
    "search_description": "",
    "sessions": [{"id": 501, "starts_at": "2027-01-16T10:00:00-08:00", "ends_at": "2027-01-16T13:00:00-08:00"}],
    "faqs": [{"id": 77, "question": "Can I bring a friend?", "answer": "Each person needs their own seat."}],
    "created_at": "2026-12-20T09:00:00-08:00",
    "updated_at": "2026-12-20T09:05:00-08:00",
}
_QUESTION_EXAMPLE = {
    "id": 9,
    "prompt": "How did you hear about us?",
    "question_type": "single_choice",
    "choices": ["A friend", "Instagram", "Walking by"],
    "is_required": False,
    "is_active": True,
    "sort_order": 0,
    "mailchimp_tag": "heard-from",
    "created_at": "2026-12-20T09:00:00-08:00",
}


def _class(example: dict[str, Any] = _CLASS_EXAMPLE) -> list[OpenApiExample]:
    return [OpenApiExample("A class", value=example, response_only=True)]


@extend_schema_view(
    list=operation(
        "List every class in every status, newest first.",
        ADMIN_TOKEN,
        "Drafts, classes in review, live, cancelled and archived. Paged 50 at a time.",
        parameters=[_STATUS, _CATEGORY],
        examples=[OpenApiExample("A class", value=[_CLASS_EXAMPLE], response_only=True)],
    ),
    retrieve=operation("Read one class in any status.", ADMIN_TOKEN, examples=_class()),
    create=operation(
        "Create a draft class.",
        ADMIN_TOKEN,
        f"{_COMPOSER} The composer requires `title`, `category`, `instructors` and `price_cents`. "
        "The class is saved as a draft with no dates and is not put on Eventbrite; add dates with "
        "`POST /api/v1/classes/manage/<id>/sessions/`.",
        request=_CLASS_WRITE,
        responses={201: ManagedClassSerializer},
        examples=[OpenApiExample("A new class", value=_CREATE_EXAMPLE, request_only=True), *_class()],
    ),
    partial_update=operation(
        "Change a class's fields.",
        ADMIN_TOKEN,
        f"{_COMPOSER} Fields left out keep their saved value. A live class whose registration has "
        "closed keeps its `minimum_signups`: sending a different one is a 400.",
        request=_CLASS_WRITE,
        examples=[OpenApiExample("A new price", value={"price_cents": 8500}, request_only=True), *_class()],
    ),
)
class ManagedClassViewSet(viewsets.GenericViewSet):
    """``/api/v1/classes/manage/``: every class, and its dates and FAQ, for an admin to write."""

    permission_classes: ClassVar = [IsFogAdmin]
    parser_classes: ClassVar = [JSONParser]
    serializer_class = ManagedClassSerializer
    lookup_value_regex = r"\d+"
    http_method_names: ClassVar = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self) -> ClassOfferingQuerySet:
        queryset = (
            ClassOffering.objects.select_related("category", "class_record")
            .prefetch_related("also_listed_under", "sessions", "faqs", "instructor_rows")
            .order_by("-created_at", "-pk")
        )
        if self.action != "list":
            return queryset
        params = self.request.query_params
        wanted = params.get("status", "").strip()
        if wanted:
            if wanted not in ClassOffering.Status.values:
                raise ValidationError(
                    {"status": [f"Unknown status {wanted!r}. Use one of: {', '.join(ClassOffering.Status.values)}."]}
                )
            queryset = queryset.filter(status=wanted)
        category = params.get("category", "").strip()
        if category:
            queryset = queryset.listed_under(slug=category)
        return queryset

    def _user(self) -> User:
        return cast("User", self.request.user)

    def _answer(self, pk: int, code: int = status.HTTP_200_OK) -> Response:
        """The class as saved now, read fresh."""
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data, status=code)

    def list(self, request: Request) -> Response:
        page = self.paginate_queryset(self.get_queryset()) or []
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def retrieve(self, request: Request, pk: str | None = None) -> Response:
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request: Request) -> Response:
        offering = authoring_api.create_class(self._user(), request.data)
        return self._answer(offering.pk, status.HTTP_201_CREATED)

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        offering = self.get_object()
        authoring_api.save_class(offering, self._user(), body=request.data)
        return self._answer(offering.pk)

    @operation(
        "Add a date to a class.",
        ADMIN_TOKEN,
        _NESTED,
        request=_SESSION_WRITE,
        responses={201: ManagedClassSerializer},
        examples=[
            OpenApiExample(
                "A date",
                value={"starts_at": "2027-01-16T10:00:00-08:00", "ends_at": "2027-01-16T13:00:00-08:00"},
                request_only=True,
            ),
            *_class(),
        ],
    )
    @action(detail=True, methods=["post"], url_path="sessions")
    def sessions(self, request: Request, pk: str | None = None) -> Response:
        offering = self.get_object()
        authoring_api.add_session(offering, self._user(), request.data)
        return self._answer(offering.pk, status.HTTP_201_CREATED)

    @operation(
        "Move one of a class's dates.",
        ADMIN_TOKEN,
        f"{_NESTED} Fields left out keep their saved value.",
        parameters=[_SESSION_PK],
        request=_SESSION_WRITE,
        responses=ManagedClassSerializer,
        examples=[OpenApiExample("A later end", value={"ends_at": "2027-01-16T14:00:00-08:00"}, request_only=True)],
    )
    @action(detail=True, methods=["patch"], url_path=r"sessions/(?P<session_pk>\d+)")
    def session(self, request: Request, pk: str | None = None, session_pk: str = "") -> Response:
        offering = self.get_object()
        get_object_or_404(offering.sessions, pk=session_pk)
        authoring_api.edit_session(offering, self._user(), int(session_pk), request.data)
        return self._answer(offering.pk)

    @operation(
        "Remove one of a class's dates.",
        ADMIN_TOKEN,
        f"{_COMPOSER} No body.",
        parameters=[_SESSION_PK],
        request=None,
        responses={204: None},
    )
    @session.mapping.delete
    def delete_session(self, request: Request, pk: str | None = None, session_pk: str = "") -> Response:
        offering = self.get_object()
        get_object_or_404(offering.sessions, pk=session_pk)
        authoring_api.delete_session(offering, self._user(), int(session_pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @operation(
        "Add a question and answer to a class's FAQ.",
        ADMIN_TOKEN,
        f"{_NESTED} The row goes at the end. A class with no rows of its own shows the standard "
        "questions; its first row replaces them.",
        request=_FAQ_WRITE,
        responses={201: ManagedClassSerializer},
        examples=[
            OpenApiExample(
                "A question",
                value={"question": "Can I bring a friend?", "answer": "Each person needs their own seat."},
                request_only=True,
            ),
            *_class(),
        ],
    )
    @action(detail=True, methods=["post"], url_path="faqs")
    def faqs(self, request: Request, pk: str | None = None) -> Response:
        offering = self.get_object()
        authoring_api.add_faq(offering, self._user(), request.data)
        return self._answer(offering.pk, status.HTTP_201_CREATED)

    @operation(
        "Change one of a class's FAQ rows.",
        ADMIN_TOKEN,
        f"{_NESTED} Fields left out keep their saved value.",
        parameters=[_FAQ_PK],
        request=_FAQ_WRITE,
        responses=ManagedClassSerializer,
        examples=[OpenApiExample("A new answer", value={"answer": "Yes, with a seat each."}, request_only=True)],
    )
    @action(detail=True, methods=["patch"], url_path=r"faqs/(?P<faq_pk>\d+)")
    def faq(self, request: Request, pk: str | None = None, faq_pk: str = "") -> Response:
        offering = self.get_object()
        get_object_or_404(authoring_api.own_faqs(offering), pk=faq_pk)
        authoring_api.edit_faq(offering, self._user(), int(faq_pk), request.data)
        return self._answer(offering.pk)

    @operation(
        "Remove one of a class's FAQ rows.",
        ADMIN_TOKEN,
        f"{_COMPOSER} No body. A class left with no rows shows the standard questions again.",
        parameters=[_FAQ_PK],
        request=None,
        responses={204: None},
    )
    @faq.mapping.delete
    def delete_faq(self, request: Request, pk: str | None = None, faq_pk: str = "") -> Response:
        offering = self.get_object()
        get_object_or_404(authoring_api.own_faqs(offering), pk=faq_pk)
        authoring_api.delete_faq(offering, self._user(), int(faq_pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @operation(
        "Put a class's FAQ rows in a new order.",
        ADMIN_TOKEN,
        "Send every FAQ row's id once, in the order the class page should show them.",
        request=_REORDER,
        responses=ManagedClassSerializer,
        examples=[OpenApiExample("Three rows", value={"ids": [79, 77, 78]}, request_only=True)],
    )
    @action(detail=True, methods=["post"], url_path="faqs/reorder")
    def reorder_faqs(self, request: Request, pk: str | None = None) -> Response:
        offering = self.get_object()
        authoring_api.renumber(authoring_api.own_faqs(offering), request.data)
        return self._answer(offering.pk)


@extend_schema_view(
    list=operation(
        "List the registration questions, in the order Register asks them.",
        ADMIN_TOKEN,
        "Every registrant on every class answers the active ones. Retired ones (`is_active` false) are listed too.",
        examples=[OpenApiExample("A question", value=[_QUESTION_EXAMPLE], response_only=True)],
    ),
    retrieve=operation(
        "Read one registration question.",
        ADMIN_TOKEN,
        examples=[OpenApiExample("A question", value=_QUESTION_EXAMPLE, response_only=True)],
    ),
    create=operation(
        "Add a registration question.",
        ADMIN_TOKEN,
        "Saved as the Registration Questions page saves one: a refusal is a 400 naming the field with the "
        "page's message. A Single choice question needs `choices`.",
        request=_QUESTION_WRITE,
        responses={201: ManagedQuestionSerializer},
        examples=[
            OpenApiExample(
                "A question",
                value={
                    "prompt": "How did you hear about us?",
                    "question_type": "single_choice",
                    "choices": ["A friend", "Instagram", "Walking by"],
                },
                request_only=True,
            ),
            OpenApiExample("A question", value=_QUESTION_EXAMPLE, response_only=True),
        ],
    ),
    partial_update=operation(
        "Change a registration question.",
        ADMIN_TOKEN,
        "Fields left out keep their saved value. To retire a question and keep its answers, send "
        "`is_active: false` rather than deleting it.",
        request=_QUESTION_WRITE,
        examples=[OpenApiExample("Retire it", value={"is_active": False}, request_only=True)],
    ),
    destroy=operation(
        "Delete a registration question.",
        ADMIN_TOKEN,
        "Deletes it as the Registration Questions page does. Retiring it (`is_active: false`) keeps its answers.",
    ),
)
class ManagedQuestionViewSet(viewsets.GenericViewSet):
    """``/api/v1/classes/manage/questions/``: the site wide registration questions, for an admin to write."""

    permission_classes: ClassVar = [IsFogAdmin]
    parser_classes: ClassVar = [JSONParser]
    serializer_class = ManagedQuestionSerializer
    queryset = RegistrationQuestion.objects.all()
    lookup_value_regex = r"\d+"
    http_method_names: ClassVar = ["get", "post", "patch", "delete", "head", "options"]

    def list(self, request: Request) -> Response:
        page = self.paginate_queryset(self.get_queryset()) or []
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def retrieve(self, request: Request, pk: str | None = None) -> Response:
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request: Request) -> Response:
        question = authoring_api.save_question(None, request.data)
        return Response(self.get_serializer(question).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        question = authoring_api.save_question(self.get_object(), request.data)
        return Response(self.get_serializer(question).data)

    def destroy(self, request: Request, pk: str | None = None) -> Response:
        self.get_object().delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @operation(
        "Put the registration questions in a new order.",
        ADMIN_TOKEN,
        "Send every question's id once, in the order Register should ask them.",
        request=_REORDER,
        responses=ManagedQuestionSerializer(many=True),
        examples=[OpenApiExample("Three questions", value={"ids": [11, 9, 10]}, request_only=True)],
    )
    @action(detail=False, methods=["post"], url_path="reorder")
    def reorder(self, request: Request) -> Response:
        authoring_api.renumber(RegistrationQuestion.objects.all(), request.data)
        return Response(self.get_serializer(RegistrationQuestion.objects.all(), many=True).data)
