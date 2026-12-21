"""The FOG API's ``/api/v1/feedback/`` (the Feedback inbox, #1220), ``/api/v1/spotlight/`` (#1509) and ``/api/v1/features/`` (#1815), for a script or an agent."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.forms import BaseForm
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema_view, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin
from api.schema import ADMIN_TOKEN, operation
from core import feature_access
from core.features import FEATURES, FEATURES_BY_KEY, FeatureState
from core.forms import FeedbackApiCommentForm, FeedbackApiUpdateForm
from core.models import (
    Announcement,
    AnnouncementQuerySet,
    FeedbackRequest,
    FeatureAccess,
    FeatureSwitch,
    FeedbackRequestError,
    FeedbackRequestQuerySet,
)
from core.serializers import FeatureSerializer, FeedbackRequestSerializer, SpotlightSerializer
from hub.spotlight_forms import SpotlightApiForm
from membership.models import Member

if TYPE_CHECKING:
    from django.contrib.auth.models import User

#: The ``?status=`` value for the inbox's Open view (:meth:`FeedbackRequestQuerySet.open`).
OPEN_FILTER = "open"


def _cleaned(form: BaseForm) -> dict[str, Any]:
    """The form's cleaned data, or a 400 carrying its errors by field."""
    if not form.is_valid():
        raise ValidationError({field: list(errors) for field, errors in form.errors.items()})
    return form.cleaned_data


@extend_schema_view(
    list=operation(
        "List feedback requests, newest first.",
        ADMIN_TOKEN,
        parameters=[
            OpenApiParameter(
                "status",
                enum=[OPEN_FILTER, *FeedbackRequest.Status.values],
                description="`open` for the inbox's Open view, or one status.",
            )
        ],
    ),
    retrieve=operation("Read one feedback request with its thread.", ADMIN_TOKEN, "Does not mark it seen."),
    partial_update=operation(
        "Change a feedback request's status, comment, GitHub link or assignee.",
        ADMIN_TOKEN,
        "Saved as the inbox page saves it, with its notifications. `assignee` is a user id, or null to unassign.",
        request=inline_serializer(
            "FeedbackUpdate",
            {
                "status": serializers.ChoiceField(FeedbackRequest.Status.choices, required=False),
                "comment": serializers.CharField(required=False, allow_blank=True),
                "github_issue_url": serializers.URLField(required=False, allow_blank=True),
                "assignee": serializers.IntegerField(required=False, allow_null=True),
            },
        ),
    ),
)
class FeedbackRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """``/api/v1/feedback/``: read and answer feedback requests, for fog admins only.

    Every write goes through the model's admin actions, so the inbox page's rules and
    notifications hold here unchanged: ``PATCH`` saves status, comment and GitHub link through
    :meth:`FeedbackRequest.apply_admin_update` and the assignee through :meth:`FeedbackRequest.assign`, and ``POST <pk>/comment/`` posts through
    :meth:`FeedbackRequest.add_comment`. A refusal from the model is a 400 with its message.
    Reading a request does not mark it seen, as opening it in the inbox does.
    """

    permission_classes: ClassVar = [IsFogAdmin]
    serializer_class = FeedbackRequestSerializer
    http_method_names: ClassVar = ["get", "patch", "post", "head", "options"]

    def get_queryset(self) -> FeedbackRequestQuerySet:
        """Newest first, with sender, assignee and thread loaded; ``?status=open`` or ``?status=<status>`` narrows it."""
        queryset = (
            FeedbackRequest.objects.select_related("user__member", "assignee__member")
            .with_thread()
            .order_by("-created_at")
        )
        wanted = self.request.query_params.get("status")
        if not wanted or self.action != "list":
            return queryset
        if wanted == OPEN_FILTER:
            return queryset.open()
        if wanted not in FeedbackRequest.Status.values:
            choices = ", ".join([OPEN_FILTER, *FeedbackRequest.Status.values])
            raise ValidationError({"status": f"Unknown status {wanted!r}. Use one of: {choices}."})
        return queryset.filter(status=wanted)

    def _fresh(self, feedback_request: FeedbackRequest) -> dict:
        """The request as saved now, thread included, in the read shape."""
        reloaded = self.get_queryset().get(pk=feedback_request.pk)
        return cast(dict, FeedbackRequestSerializer(reloaded, context=self.get_serializer_context()).data)

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        """Save any of ``status``, ``comment``, ``github_issue_url`` and ``assignee``, as the request page does.

        ``assignee`` (a user id, or null to unassign), only when sent, goes through :meth:`FeedbackRequest.assign`,
        so it emails exactly as the page's Assign does.
        """
        feedback_request = self.get_object()
        form = FeedbackApiUpdateForm(request.data, feedback_request=feedback_request)
        data = _cleaned(form)
        actor = cast("User", request.user)
        try:
            feedback_request.apply_admin_update(
                status=data["status"],
                comment=data["comment"],
                github_issue_url=data["github_issue_url"],
                actor=actor,
            )
        except FeedbackRequestError as refusal:
            raise ValidationError({"detail": str(refusal)}) from refusal
        if form.changes_assignee:
            feedback_request.assign(assignee=data["assignee"], actor=actor)
        return Response(self._fresh(feedback_request))

    @operation(
        "Comment on a feedback request's thread.",
        ADMIN_TOKEN,
        "Posted as the token's account; the sender is always told.",
        request=inline_serializer("FeedbackNewComment", {"body": serializers.CharField()}),
        responses={201: FeedbackRequestSerializer},
    )
    @action(detail=True, methods=["post"])
    def comment(self, request: Request, pk: str | None = None) -> Response:
        """Post a text comment on the request's thread as the caller; the sender is always told."""
        feedback_request = self.get_object()
        data = _cleaned(FeedbackApiCommentForm(request.data))
        feedback_request.add_comment(author=cast("User", request.user), body=data["body"], photos=[])
        return Response(self._fresh(feedback_request), status=status.HTTP_201_CREATED)


#: What a Spotlight create or change sends (:class:`hub.spotlight_forms.SpotlightApiForm`).
_SPOTLIGHT_WRITE = inline_serializer(
    "SpotlightWrite",
    {
        "body": serializers.CharField(),
        "is_active": serializers.BooleanField(required=False),
        "show_from": serializers.DateTimeField(required=False, allow_null=True),
        "show_until": serializers.DateTimeField(required=False, allow_null=True),
        "position": serializers.IntegerField(required=False),
    },
)


@extend_schema_view(
    list=operation("List Spotlight messages in the admin's order, each with its status now.", ADMIN_TOKEN),
    retrieve=operation("Read one Spotlight message.", ADMIN_TOKEN),
    create=operation(
        "Add a Spotlight message.",
        ADMIN_TOKEN,
        "`body` keeps bold, italic and links, up to 160 visible characters.",
        request=_SPOTLIGHT_WRITE,
        responses={201: SpotlightSerializer},
    ),
    partial_update=operation(
        "Change a Spotlight message.",
        ADMIN_TOKEN,
        "Fields left out keep their saved value.",
        request=_SPOTLIGHT_WRITE,
    ),
    destroy=operation("Delete a Spotlight message.", ADMIN_TOKEN),
)
class SpotlightViewSet(viewsets.ModelViewSet):
    """``/api/v1/spotlight/``: list, add, edit and delete Spotlight messages, for fog admins only (#1509).

    Listed in the admin's order (:meth:`AnnouncementQuerySet.in_order`), each with its status now.
    ``POST`` and ``PATCH`` go through :class:`hub.spotlight_forms.SpotlightApiForm`, the admin
    page's rules, and a refusal is a 400 naming the field. Nothing is sent: a Spotlight is shown.
    """

    permission_classes: ClassVar = [IsFogAdmin]
    serializer_class = SpotlightSerializer
    http_method_names: ClassVar = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self) -> AnnouncementQuerySet:
        return Announcement.objects.in_order()

    def get_serializer_context(self) -> dict[str, Any]:
        """Every row's status is read at one moment."""
        return {**super().get_serializer_context(), "now": timezone.now()}

    def _saved(self, form: SpotlightApiForm, request: Request, code: int) -> Response:
        """Save a valid form as the caller and answer with the row in the read shape."""
        _cleaned(form)
        announcement = form.save_by(cast("User", request.user))
        return Response(self.get_serializer(announcement).data, status=code)

    def create(self, request: Request) -> Response:
        """Add one: ``body`` (required), ``is_active``, ``show_from``, ``show_until``, ``position``."""
        return self._saved(SpotlightApiForm(request.data), request, status.HTTP_201_CREATED)

    def partial_update(self, request: Request, pk: str | None = None) -> Response:
        """Change any of the fields ``create`` takes; the ones left out keep their saved value."""
        form = SpotlightApiForm(request.data, instance=self.get_object())
        return self._saved(form, request, status.HTTP_200_OK)


class FeatureStateWriteSerializer(serializers.Serializer):
    """What a state change sends: the state, and the Coming soon message when it changes."""

    state = serializers.ChoiceField(FeatureState.choices)
    message = serializers.CharField(max_length=200, allow_blank=True, required=False)


class ChosenPersonWriteSerializer(serializers.Serializer):
    """Who to add: an active member, the same people the Manage Features search offers."""

    member = serializers.PrimaryKeyRelatedField(queryset=Member.objects.active().without_hidden())


#: A remove that names a member who is not on the feature's list.
NOT_CHOSEN = "That member is not one of this feature's chosen people."


def _feature_rows(keys: Iterable[str]) -> list[dict[str, Any]]:
    """Each of ``keys``'s features in registry order, with its state and chosen people, in two queries."""
    wanted = set(keys)
    switches = {row.feature_key: row for row in FeatureSwitch.objects.filter(feature_key__in=wanted)}
    people: dict[str, list[FeatureAccess]] = defaultdict(list)
    for access in FeatureAccess.objects.filter(feature_key__in=wanted).select_related("member"):
        people[access.feature_key].append(access)
    rows = []
    for feature in FEATURES:
        if feature.key not in wanted:
            continue
        switch = switches.get(feature.key)
        rows.append(
            {
                "key": feature.key,
                "name": feature.name,
                "state": switch.state if switch is not None else FeatureState.ON,
                "message": switch.message if switch is not None else "",
                "people": people[feature.key],
            }
        )
    return rows


@extend_schema_view(
    list=operation(
        "List every feature with its state and chosen people.",
        ADMIN_TOKEN,
        "In Manage Features' order. `state` is `on`, `soon` (Coming soon), `hidden` or `chosen` "
        "(Admins and chosen people). `people` is kept in every state, and counts only in `chosen`.",
    ),
    retrieve=operation("Read one feature's state and chosen people.", ADMIN_TOKEN),
    partial_update=operation(
        "Set a feature's state.",
        ADMIN_TOKEN,
        "Saved as Manage Features saves it, as the token's account. `message` is the Coming soon hover text; "
        "left out, it keeps its saved value. The chosen people are kept whatever the state.",
        request=FeatureStateWriteSerializer,
    ),
)
class FeatureViewSet(viewsets.GenericViewSet):
    """``/api/v1/features/``: each feature's state and chosen people, for fog admins only (#1815).

    Every write goes through :mod:`core.feature_access`, the code Manage Features uses, so the
    token's account is recorded as the admin who changed the state or the people. A key not in the
    registry is a 404.
    """

    permission_classes: ClassVar = [IsFogAdmin]
    serializer_class = FeatureSerializer
    queryset = FeatureSwitch.objects.none()
    lookup_field = "feature_key"
    lookup_url_kwarg = "key"
    http_method_names: ClassVar = ["get", "patch", "post", "delete", "head", "options"]

    def _key(self) -> str:
        key = self.kwargs["key"]
        if key not in FEATURES_BY_KEY:
            raise NotFound("No such feature.")
        return cast(str, key)

    def _one(self, key: str) -> dict[str, Any]:
        return cast(dict, FeatureSerializer(_feature_rows([key])[0]).data)

    def list(self, request: Request) -> Response:
        """Every registry feature, paged like every other list."""
        page = self.paginate_queryset(_feature_rows(FEATURES_BY_KEY))
        return self.get_paginated_response(FeatureSerializer(page, many=True).data)

    def retrieve(self, request: Request, key: str) -> Response:
        """One feature, or a 404 for a key the registry does not have."""
        return Response(self._one(self._key()))

    def partial_update(self, request: Request, key: str) -> Response:
        """Set ``state`` (required) and, when sent, ``message``, stamping the caller as the admin who changed it."""
        feature_key = self._key()
        given = FeatureStateWriteSerializer(data=request.data)
        given.is_valid(raise_exception=True)
        feature_access.set_state(
            feature_key,
            given.validated_data["state"],
            by=cast("User", request.user),
            message=given.validated_data.get("message"),
        )
        return Response(self._one(feature_key))

    @operation(
        "Add a chosen person to a feature.",
        ADMIN_TOKEN,
        "`member` is an active member's id. Answers `201` with the feature, or `200` when they were already chosen. "
        "They have the feature while it is in the `chosen` state.",
        request=ChosenPersonWriteSerializer,
        responses={201: FeatureSerializer, 200: FeatureSerializer},
    )
    @action(detail=True, methods=["post"])
    def people(self, request: Request, key: str) -> Response:
        """Add ``member`` to the feature's chosen people as the caller."""
        feature_key = self._key()
        given = ChosenPersonWriteSerializer(data=request.data)
        given.is_valid(raise_exception=True)
        member = given.validated_data["member"]
        already = FeatureAccess.objects.filter(feature_key=feature_key, member=member).exists()
        feature_access.grant(feature_key, member, by=cast("User", request.user))
        code = status.HTTP_200_OK if already else status.HTTP_201_CREATED
        return Response(self._one(feature_key), status=code)

    @operation(
        "Remove a chosen person from a feature.",
        ADMIN_TOKEN,
        "They lose the feature on their next request. A member who is not chosen for it is a `404`.",
        parameters=[OpenApiParameter("member", int, OpenApiParameter.PATH, description="The member's id.")],
        responses={204: None},
    )
    @action(detail=True, methods=["delete"], url_path=r"people/(?P<member>[0-9]+)")
    def remove_person(self, request: Request, key: str, member: str) -> Response:
        """Take ``member`` off the feature's chosen people as the caller."""
        feature_key = self._key()
        chosen = get_object_or_404(Member, pk=int(member))
        if not feature_access.revoke(feature_key, chosen, by=cast("User", request.user)):
            raise NotFound(NOT_CHOSEN)
        return Response(status=status.HTTP_204_NO_CONTENT)
