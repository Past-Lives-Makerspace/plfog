"""Authoring classes through the API (#1793): ``/api/v1/classes/manage/``, admin tokens only.

A separate surface from the public read in :mod:`classes.api_views`: token or session auth (the
API's defaults), :class:`~api.permissions.IsFogAdmin` on every route, reads included, JSON bodies,
and none of the public read's cross origin headers or cache. Every write is an admin composer save,
built in :mod:`classes.authoring_api`. The lifecycle steps (#1794: submit, approve, publish, cancel,
unpublish, archive, restore, duplicate, delete) run the code the class screens' buttons run, from
:mod:`classes.lifecycle_actions` or the ``ClassOffering`` method itself, so each sends the same
emails and Eventbrite syncs as the portal. A step the class's state does not allow is a 409 with the
portal's message.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import ProtectedError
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
from classes import authoring_api, lifecycle_actions
from classes.models import (
    ClassNotReadyError,
    ClassOffering,
    ClassOfferingQuerySet,
    LifecycleRefused,
    ReadinessItem,
    RegistrationQuestion,
)
from classes.serializers import (
    ManagedCancelledClassSerializer,
    ManagedCancelSerializer,
    ManagedClassSerializer,
    ManagedClassWriteSerializer,
    ManagedFaqWriteSerializer,
    ManagedQuestionSerializer,
    ManagedQuestionWriteSerializer,
    ManagedReorderSerializer,
    ManagedSessionWriteSerializer,
)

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

_CLASS_WRITE = ManagedClassWriteSerializer
_SESSION_WRITE = ManagedSessionWriteSerializer
_FAQ_WRITE = ManagedFaqWriteSerializer
_REORDER = ManagedReorderSerializer
_QUESTION_WRITE = ManagedQuestionWriteSerializer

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
    # A new class's slug is its title and the day it was made, as the composer stamps it.
    "slug": "intro-to-woodturning-2026-12-20",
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


_CONFLICT = inline_serializer(
    "ManagedClassStepRefused",
    {
        "detail": serializers.CharField(help_text="Why, in the words the portal shows."),
        "readiness": serializers.ListField(
            child=inline_serializer(
                "ManagedReadinessItem",
                {"label": serializers.CharField(), "hint": serializers.CharField()},
            ),
            required=False,
            help_text="When the class is not ready: each checklist item it still owes.",
        ),
    },
)
_NOT_READY_EXAMPLE = OpenApiExample(
    "Not ready",
    value={
        "detail": "Not ready to submit: Add at least one date.",
        "readiness": [{"label": "Dates", "hint": "Add at least one date."}],
    },
    response_only=True,
    status_codes=["409"],
)
_NEW_DRAFT_EXAMPLE = OpenApiExample(
    "The new draft",
    value={**_CLASS_EXAMPLE, "id": 102, "slug": "intro-to-woodturning-copy", "sessions": []},
    response_only=True,
    status_codes=["201"],
)
_STEP_DETAIL = (
    "Runs what the portal's button runs, with the same emails and Eventbrite sync. No body. Answers with "
    "the class as it now stands. When the class's status does not allow it, a 409 with the portal's message."
)


def _step(summary: str, detail: str, **kwargs: Any) -> Callable[[Any], Any]:
    """The schema of one lifecycle step: the class back, or a 409 saying why not."""
    kwargs.setdefault("request", None)
    kwargs.setdefault("responses", {200: ManagedClassSerializer, 409: _CONFLICT})
    kwargs["examples"] = [*_class(), *kwargs.get("examples", [])]
    return operation(summary, ADMIN_TOKEN, f"{_STEP_DETAIL} {detail}".strip(), **kwargs)


def _refused(detail: str, items: list[ReadinessItem] | None = None) -> Response:
    """A 409 naming why, with the checklist items still owed when the class is not ready."""
    body: dict[str, Any] = {"detail": detail}
    if items is not None:
        body["readiness"] = [{"label": item.label, "hint": item.hint} for item in items if not item.ok]
    return Response(body, status=status.HTTP_409_CONFLICT)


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
    destroy=operation(
        "Delete a class for good.",
        ADMIN_TOKEN,
        "As the portal's Delete: only a class that has never had a registration, cancelled ones included. "
        "One with registrations is a 409; archive it instead. A class on Eventbrite has its listing ended "
        "first, and when Eventbrite will not end it the class is kept and the answer is a 409 with the reason.",
        responses={204: None, 409: _CONFLICT},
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

    def _offering(self, pk: str | None) -> ClassOffering:
        """The class as the class screens load it: a plain row, no prefetched rows a step could go stale on."""
        return get_object_or_404(ClassOffering, pk=pk)

    def _take(self, pk: str | None, step: Callable[[ClassOffering, User], object]) -> Response:
        """Run one lifecycle step on the class: the class as it now stands, or a 409 with the portal's reason."""
        offering = self._offering(pk)
        try:
            step(offering, self._user())
        except ClassNotReadyError as exc:
            return _refused(exc.messages[0], exc.items)
        except DjangoValidationError as exc:
            # Approve's readiness refusal carries no checklist of its own; read it.
            return _refused(exc.messages[0], offering.readiness())
        except LifecycleRefused as exc:
            return _refused(str(exc))
        return self._answer(offering.pk)

    def destroy(self, request: Request, pk: str | None = None) -> Response:
        try:
            lifecycle_actions.delete(self._offering(pk), remedy="Archive it instead.")
        except LifecycleRefused as exc:
            return _refused(str(exc))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @_step(
        "Submit a draft class for review.",
        "The class goes to its one reviewer: the guild lead when its Class Type's guild has one, else the "
        "admins, who are emailed. A class that is not ready is a 409 listing each item it still owes.",
        examples=[_NOT_READY_EXAMPLE],
    )
    @action(detail=True, methods=["post"], url_path="submit")
    def submit(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lifecycle_actions.submit)

    @_step(
        "Approve a class in review, which publishes it.",
        "An admin's approval, as the Approve button gives it: the class goes live, an open guild lead "
        "review closes as approved, the instructors are emailed that their class is live and the class "
        "goes to Eventbrite when it is on it.",
    )
    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lifecycle_actions.approve)

    @_step(
        "Publish a draft class with no review.",
        "The admin composer's Publish: the class goes live and to Eventbrite when it is on it; nobody is "
        "emailed. Only a draft publishes this way; a class in review is approved instead.",
        examples=[_NOT_READY_EXAMPLE],
    )
    @action(detail=True, methods=["post"], url_path="publish")
    def publish(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lifecycle_actions.publish_draft)

    @operation(
        "Cancel a live class, telling everyone registered.",
        ADMIN_TOKEN,
        "The Cancel class box: everyone registered is emailed the `reason` and every member gets the "
        "notice. `refund_paid` is required, with no default. True queues a full refund for each site "
        "signup paid by card or credit; an Eventbrite ticket or money paid by hand is left to the "
        "refunders. False leaves every refund to the refunders. Either way the refunders are told what is "
        "left, and the answer's `refunds` says how many were refunded and how many were left. True needs "
        "refund authority, as on the page: an admin whose membership is active, a superuser, a Refunds "
        "holder or the class's instructor; anyone else is a 403 and nothing is cancelled. The Eventbrite "
        "listing ends. A blank reason or a missing `refund_paid` is a 400 and cancels nothing; a class "
        "that is not live or has already happened is a 409.",
        request=ManagedCancelSerializer,
        responses={200: ManagedCancelledClassSerializer, 409: _CONFLICT},
        examples=[
            OpenApiExample(
                "A reason",
                value={"reason": "The instructor is unwell and we could not find a date.", "refund_paid": True},
                request_only=True,
            ),
            OpenApiExample(
                "Cancelled",
                value={**_CLASS_EXAMPLE, "status": "cancelled", "refunds": {"refunded": 4, "left_for_refunders": 1}},
                response_only=True,
            ),
        ],
    )
    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request: Request, pk: str | None = None) -> Response:
        offering = self._offering(pk)
        try:
            cancelled = authoring_api.cancel_class(offering, self._user(), request.data)
        except LifecycleRefused as exc:
            return _refused(str(exc))
        context = {
            **self.get_serializer_context(),
            "refunds": {"refunded": cancelled.refunds_queued, "left_for_refunders": cancelled.left_for_refunders},
        }
        return Response(ManagedCancelledClassSerializer(self.get_queryset().get(pk=offering.pk), context=context).data)

    @_step(
        "Take a live class back to draft.",
        "Quiet: registrations stand and nobody is emailed. The class leaves the catalog and Eventbrite, "
        "and needs review again to go live.",
    )
    @action(detail=True, methods=["post"], url_path="unpublish")
    def unpublish(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lambda offering, user: offering.unpublish(actor=user))

    @_step(
        "Archive a class.",
        "It leaves every list, the catalog and Eventbrite; nobody is told and registrations stay. An "
        "upcoming class with active registrations is a 409: cancel it instead.",
    )
    @action(detail=True, methods=["post"], url_path="archive")
    def archive(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lambda offering, user: offering.archive())

    @_step("Restore an archived class as a draft.", "It needs review again before it goes live.")
    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request: Request, pk: str | None = None) -> Response:
        return self._take(pk, lambda offering, user: offering.restore())

    @operation(
        "Copy a class into a new draft class.",
        ADMIN_TOKEN,
        'The portal\'s Duplicate, from any status: a separate class titled with " (copy)", with the '
        "instructors, photos and FAQ, and no dates. No body. Answers with the copy.",
        request=None,
        responses={201: ManagedClassSerializer},
        examples=[_NEW_DRAFT_EXAMPLE],
    )
    @action(detail=True, methods=["post"], url_path="duplicate")
    def duplicate(self, request: Request, pk: str | None = None) -> Response:
        return self._answer(self._offering(pk).duplicate().pk, status.HTTP_201_CREATED)

    @operation(
        "Add another run of a class on new dates.",
        ADMIN_TOKEN,
        "The portal's Run it again, from any status: a draft with the same title, listed on the same "
        "class card, with everything but the dates. Add its dates, then submit or publish it. No body. "
        "Answers with the new run.",
        request=None,
        responses={201: ManagedClassSerializer},
        examples=[_NEW_DRAFT_EXAMPLE],
    )
    @action(detail=True, methods=["post"], url_path="duplicate-as-new-run")
    def duplicate_as_new_run(self, request: Request, pk: str | None = None) -> Response:
        return self._answer(self._offering(pk).duplicate_as_new_run().pk, status.HTTP_201_CREATED)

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
        "Only a question nobody has answered yet can be deleted. One with answers is a 409: retire it with "
        "`is_active: false` instead, which keeps its answers and stops Register asking it.",
        responses={204: None, 409: inline_serializer("ManagedQuestionInUse", {"detail": serializers.CharField()})},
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
        try:
            self.get_object().delete()
        except ProtectedError:
            # Its answers are kept (RegistrationAnswer.question is PROTECT), so only an unanswered one goes.
            return Response({"detail": authoring_api.QUESTION_HAS_ANSWERS}, status=status.HTTP_409_CONFLICT)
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
