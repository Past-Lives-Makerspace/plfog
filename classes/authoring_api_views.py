"""Authoring classes through the API (#1793): ``/api/v1/classes/manage/``, admin tokens only.

A separate surface from the public read in :mod:`classes.api_views`: token or session auth (the
API's defaults), :class:`~api.permissions.IsFogAdmin` on every route, reads included, JSON bodies,
and none of the public read's cross origin headers or cache. Every write is an admin composer save,
built in :mod:`classes.authoring_api`. The lifecycle steps (#1794: submit, approve, publish, cancel,
unpublish, archive, restore, duplicate, delete) run the code the class screens' buttons run, from
:mod:`classes.lifecycle_actions` or the ``ClassOffering`` method itself, so each sends the same
emails and Eventbrite syncs as the portal. A step the class's state does not allow is a 409 with the
portal's message. The photos (#1795: ``hero/`` and ``images/``) run the composer's photo code in
:mod:`classes.class_images`; the two uploads are multipart, every other body JSON.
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
from rest_framework.parsers import BaseParser, JSONParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin
from api.schema import ADMIN_TOKEN, operation
from classes import authoring_api, class_images, lifecycle_actions
from classes.models import (
    MAX_GALLERY_IMAGES,
    ClassImage,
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
    ManagedHeroSerializer,
    ManagedHeroWriteSerializer,
    ManagedImageSerializer,
    ManagedImageUploadSerializer,
    ManagedImageWriteSerializer,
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
    "hero": {"image": None, "cropped": None, "hero_crop": None, "card_focus": None},
    "images": [],
    "created_at": "2026-12-20T09:00:00-08:00",
    "updated_at": "2026-12-20T09:05:00-08:00",
}
_HERO_EXAMPLE = {
    "image": "https://media.pastlives.space/classes/images/bowl.jpg",
    "cropped": "https://media.pastlives.space/classes/hero-crops/bowl-crop.jpg",
    "hero_crop": {"x": 0, "y": 120, "w": 1920, "h": 1080},
    "card_focus": {"x": 50, "y": 40},
}
_IMAGE_EXAMPLE = {
    "id": 31,
    "url": "https://media.pastlives.space/classes/images/lathe.jpg",
    "alt_text": "A bowl spinning on the lathe",
    "sort_order": 1,
    "focus": None,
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
_IMAGE_PK = OpenApiParameter("image_pk", OpenApiTypes.INT, OpenApiParameter.PATH, description="The photo's id.")
_PHOTOS = (
    "Checked, stored and cleaned up as the class composer's photo routes do: a file the composer refuses (none, "
    "too big, not an image) is a 400 under `image` with the composer's message. The photo is shrunk to the "
    "composer's size and turned upright as it is stored."
)
_MULTIPART = {"multipart/form-data": ManagedImageUploadSerializer}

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
    http_method_names: ClassVar = ["get", "post", "put", "patch", "delete", "head", "options"]
    #: The two routes that take a file, as multipart; every other body is JSON.
    UPLOADS: ClassVar = frozenset({"upload_hero", "add_image"})

    def get_parsers(self) -> list[BaseParser]:
        """Multipart for an upload, JSON for everything else.

        Read before DRF names ``self.action``, so the handler is looked up from the method; ``as_view``
        sets ``action_map`` and ``request`` first, as the schema generator does.
        """
        request = getattr(self, "request", None)
        method = (request.method or "").lower() if request is not None else ""
        if getattr(self, "action_map", {}).get(method) in self.UPLOADS:
            return [MultiPartParser()]
        return super().get_parsers()

    def get_queryset(self) -> ClassOfferingQuerySet:
        queryset = (
            ClassOffering.objects.select_related("category", "class_record")
            .prefetch_related("also_listed_under", "sessions", "faqs", "instructor_rows", "gallery_images")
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

    def _hero(self, pk: str | None) -> Response:
        return Response(ManagedHeroSerializer(self._offering(pk), context=self.get_serializer_context()).data)

    def _image(self, pk: str | None, image_pk: str) -> ClassImage:
        return get_object_or_404(ClassImage, pk=image_pk, class_offering_id=self._offering(pk).pk)

    @operation(
        "Upload a class's hero photo.",
        ADMIN_TOKEN,
        f"{_PHOTOS} Multipart, the file in `image`. It replaces the photo the class had, whose file is removed, "
        "and starts with no crop box: the class page shows the whole photo until one is set.",
        request=_MULTIPART,
        responses=ManagedHeroSerializer,
        examples=[
            OpenApiExample("The hero", value={**_HERO_EXAMPLE, "cropped": None, "hero_crop": None}, response_only=True)
        ],
    )
    @action(detail=True, methods=["put"], url_path="hero")
    def upload_hero(self, request: Request, pk: str | None = None) -> Response:
        authoring_api.upload_hero(self._offering(pk), request.FILES.get("image"))
        return self._hero(pk)

    @operation(
        "Set a hero photo's crop box and card focal point.",
        ADMIN_TOKEN,
        "Checked as the composer checks them. `hero_crop` is a box in the uploaded photo's pixels; the class "
        "page and the cards show a copy cut to it, made as the composer makes it, and the copy it replaces is "
        "removed. `card_focus` is where the catalog card centres the photo, each 0 to 100; null follows the "
        "banner. Fields left out keep their saved value.",
        request=ManagedHeroWriteSerializer,
        responses=ManagedHeroSerializer,
        examples=[
            OpenApiExample(
                "A box and a focus",
                value={"hero_crop": {"x": 0, "y": 120, "w": 1920, "h": 1080}, "card_focus": {"x": 50, "y": 40}},
                request_only=True,
            ),
            OpenApiExample("The hero", value=_HERO_EXAMPLE, response_only=True),
        ],
    )
    @upload_hero.mapping.patch
    def frame_hero(self, request: Request, pk: str | None = None) -> Response:
        authoring_api.frame_hero(self._offering(pk), request.data)
        return self._hero(pk)

    @operation(
        "Remove a class's hero photo.",
        ADMIN_TOKEN,
        "Its file, its crop box and its cropped copy go; the class's cards fall back to its Class Type's photo. "
        "A card focal point stays. No body.",
        request=None,
        responses={204: None},
    )
    @upload_hero.mapping.delete
    def remove_hero(self, request: Request, pk: str | None = None) -> Response:
        class_images.remove_hero(self._offering(pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @operation(
        "Add a photo to a class's gallery.",
        ADMIN_TOKEN,
        f"{_PHOTOS} Multipart, the file in `image`. It goes at the end. A class holds at most "
        f"{MAX_GALLERY_IMAGES} photos; one more is a 400 under `non_field_errors`. A class on Eventbrite "
        "has its listing's photos synced again.",
        request=_MULTIPART,
        responses={201: ManagedImageSerializer},
        examples=[
            OpenApiExample(
                "The photo", value={**_IMAGE_EXAMPLE, "alt_text": ""}, response_only=True, status_codes=["201"]
            )
        ],
    )
    @action(detail=True, methods=["post"], url_path="images")
    def add_image(self, request: Request, pk: str | None = None) -> Response:
        img = authoring_api.add_image(self._offering(pk), request.FILES.get("image"))
        context = self.get_serializer_context()
        return Response(ManagedImageSerializer(img, context=context).data, status=status.HTTP_201_CREATED)

    @operation(
        "Set a gallery photo's alt text and focal point.",
        ADMIN_TOKEN,
        "As the composer's alt text and Set focus save them. Alt text keeps its first 255 characters. `focus` "
        'is `{"x": 0 to 100, "y": 0 to 100}`, whole numbers, or `{"x": null, "y": null}` for the centre; '
        "anything else is a 400 with the composer's message. Fields left out keep their saved value.",
        parameters=[_IMAGE_PK],
        request=ManagedImageWriteSerializer,
        responses=ManagedImageSerializer,
        examples=[
            OpenApiExample(
                "Alt text and a focus",
                value={"alt_text": "A bowl spinning on the lathe", "focus": {"x": 30, "y": 60}},
                request_only=True,
            ),
            OpenApiExample("The photo", value={**_IMAGE_EXAMPLE, "focus": {"x": 30, "y": 60}}, response_only=True),
        ],
    )
    @action(detail=True, methods=["patch"], url_path=r"images/(?P<image_pk>\d+)")
    def image(self, request: Request, pk: str | None = None, image_pk: str = "") -> Response:
        img = self._image(pk, image_pk)
        authoring_api.change_image(img, request.data)
        return Response(ManagedImageSerializer(img, context=self.get_serializer_context()).data)

    @operation(
        "Remove a photo from a class's gallery.",
        ADMIN_TOKEN,
        "As the composer's delete: the file goes too unless another class still shows it (a copied class "
        "shares its source's photos). A class on Eventbrite has its listing's photos synced again. No body.",
        parameters=[_IMAGE_PK],
        request=None,
        responses={204: None},
    )
    @image.mapping.delete
    def delete_image(self, request: Request, pk: str | None = None, image_pk: str = "") -> Response:
        class_images.delete_gallery_image(self._image(pk, image_pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @operation(
        "Put a class's gallery in a new order.",
        ADMIN_TOKEN,
        "Send every photo's id once, in the order the class page should show them; the first is the cover. "
        "Numbered as the composer's drag numbers them. Answers with the gallery in its new order.",
        request=_REORDER,
        responses=ManagedImageSerializer(many=True),
        examples=[OpenApiExample("Three photos", value={"ids": [33, 31, 32]}, request_only=True)],
    )
    @action(detail=True, methods=["post"], url_path="images/reorder")
    def reorder_images(self, request: Request, pk: str | None = None) -> Response:
        offering = self._offering(pk)
        class_images.reorder_gallery(offering, authoring_api.reorder_ids(offering.gallery_images.all(), request.data))
        gallery = offering.gallery_images.all()
        return Response(ManagedImageSerializer(gallery, many=True, context=self.get_serializer_context()).data)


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
