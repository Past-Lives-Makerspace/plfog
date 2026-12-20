from __future__ import annotations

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
    path("schema/", SpectacularAPIView.as_view(), name="api-schema"),
    path("docs/", SpectacularSwaggerView.as_view(url_name="api-schema"), name="api-docs"),
    *router.urls,
]
