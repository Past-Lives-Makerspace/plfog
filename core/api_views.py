"""The FOG API's ``/api/v1/feedback/`` (the Feedback inbox, #1220) and ``/api/v1/spotlight/`` (#1509), for a script or an agent."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.forms import BaseForm
from django.utils import timezone

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin
from core.forms import FeedbackApiCommentForm, FeedbackApiUpdateForm
from core.models import (
    Announcement,
    AnnouncementQuerySet,
    FeedbackRequest,
    FeedbackRequestError,
    FeedbackRequestQuerySet,
)
from core.serializers import FeedbackRequestSerializer, SpotlightSerializer
from hub.spotlight_forms import SpotlightApiForm

if TYPE_CHECKING:
    from django.contrib.auth.models import User

#: The ``?status=`` value for the inbox's Open view (:meth:`FeedbackRequestQuerySet.open`).
OPEN_FILTER = "open"


def _cleaned(form: BaseForm) -> dict[str, Any]:
    """The form's cleaned data, or a 400 carrying its errors by field."""
    if not form.is_valid():
        raise ValidationError({field: list(errors) for field, errors in form.errors.items()})
    return form.cleaned_data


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

    @action(detail=True, methods=["post"])
    def comment(self, request: Request, pk: str | None = None) -> Response:
        """Post a text comment on the request's thread as the caller; the sender is always told."""
        feedback_request = self.get_object()
        data = _cleaned(FeedbackApiCommentForm(request.data))
        feedback_request.add_comment(author=cast("User", request.user), body=data["body"], photos=[])
        return Response(self._fresh(feedback_request), status=status.HTTP_201_CREATED)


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
