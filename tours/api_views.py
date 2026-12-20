"""The FOG API's ``/api/v1/tour-credits/`` (#1711): record a tour credit for a joiner no tour matched, for fog admins.

The same write as the Past tab's Someone from this tour joined: :func:`billing.tour_credits.credit_tour_by_admin`,
so the rules and the guide's notice hold unchanged. A refusal is a 400 naming the rule.
"""

from __future__ import annotations

from typing import ClassVar

from drf_spectacular.utils import extend_schema_view
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from api.permissions import IsFogAdmin
from api.schema import ADMIN_TOKEN, operation
from billing.models import TourCredit
from billing.tour_credits import TourCreditRefusedError, credit_tour_by_admin
from membership.models import Member
from tours.models import TourBooking


class TourCreditCreateSerializer(serializers.Serializer):
    """What a create posts: the attended tour (a booking pk) and the member who joined from it."""

    tour = serializers.PrimaryKeyRelatedField(queryset=TourBooking.objects.select_related("guide"))
    member = serializers.PrimaryKeyRelatedField(queryset=Member.objects.all())


class TourCreditSerializer(serializers.ModelSerializer):
    """A recorded credit, as the create answers it."""

    class Meta:
        model = TourCredit
        fields: ClassVar = [
            "id",
            "kind",
            "earner",
            "new_member",
            "tour",
            "amount_cents",
            "matched_by",
            "origin",
            "created_at",
        ]
        read_only_fields = fields


@extend_schema_view(
    create=operation(
        "Record a tour guide's credit for a member who joined from their tour.",
        ADMIN_TOKEN,
        "`tour` is the attended tour booking's id and `member` the member who joined. A rule that refuses it is a 400.",
        responses={201: TourCreditSerializer},
    ),
)
class TourCreditViewSet(viewsets.GenericViewSet):
    """``POST /api/v1/tour-credits/`` with ``{"tour": <booking pk>, "member": <member pk>}``: 201 and the credit."""

    permission_classes: ClassVar = [IsFogAdmin]
    serializer_class = TourCreditCreateSerializer
    queryset = TourCredit.objects.none()

    def create(self, request: Request) -> Response:
        """Record the tour's guide's $50 credit for the member joining, or a 400 naming the rule that refuses it."""
        given = TourCreditCreateSerializer(data=request.data)
        given.is_valid(raise_exception=True)
        try:
            credit = credit_tour_by_admin(given.validated_data["tour"], given.validated_data["member"])
        except TourCreditRefusedError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(TourCreditSerializer(credit).data, status=status.HTTP_201_CREATED)
