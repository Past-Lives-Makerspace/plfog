from __future__ import annotations

from typing import ClassVar

from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from core.api_views import FeedbackRequestViewSet, SpotlightViewSet
from membership.api_views import (
    CommunityEventViewSet,
    GuildAnnouncementViewSet,
    GuildViewSet,
    MembershipPlanViewSet,
    MemberViewSet,
    WikiPageViewSet,
)
from tours.api_views import TourCreditViewSet


class SchemaView(SpectacularAPIView):
    """The OpenAPI schema, read only: GET and HEAD, any other method a 405."""

    http_method_names: ClassVar = ["get", "head"]


class DocsView(SpectacularSwaggerView):
    """The Swagger UI page. It renders HTML only, so an OPTIONS answer would be a 500: GET and HEAD only."""

    http_method_names: ClassVar = ["get", "head"]


router = DefaultRouter()
router.register("members", MemberViewSet, basename="member")
router.register("guilds", GuildViewSet, basename="guild")
router.register("events", CommunityEventViewSet, basename="event")
router.register("announcements", GuildAnnouncementViewSet, basename="announcement")
router.register("plans", MembershipPlanViewSet, basename="plan")
router.register("feedback", FeedbackRequestViewSet, basename="feedback")
router.register("spotlight", SpotlightViewSet, basename="spotlight")
router.register("wiki", WikiPageViewSet, basename="wiki")
router.register("tour-credits", TourCreditViewSet, basename="tour-credit")

urlpatterns = [
    # Public, before any token: the OpenAPI schema and the page that renders it (#1791).
    path("schema/", SchemaView.as_view(), name="api-schema"),
    path("docs/", DocsView.as_view(url_name="api-schema"), name="api-docs"),
    *router.urls,
]
