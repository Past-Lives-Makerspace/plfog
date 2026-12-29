from __future__ import annotations

from typing import ClassVar

from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from classes.api_views import PublicClassCategoryViewSet, PublicClassInstructorViewSet, PublicClassViewSet
from classes.authoring_api_views import (
    ManagedCategoryViewSet,
    ManagedClassViewSet,
    ManagedDiscountCodeViewSet,
    ManagedQuestionViewSet,
)
from core.api_views import FeatureViewSet, FeedbackRequestViewSet, PortalActionViewSet, SpotlightViewSet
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
router.register("features", FeatureViewSet, basename="feature")
router.register("actions", PortalActionViewSet, basename="action")
router.register("wiki", WikiPageViewSet, basename="wiki")
router.register("tour-credits", TourCreditViewSet, basename="tour-credit")
# Authoring classes, admin tokens only (#1793), before the public classes read: its class route
# would otherwise read "manage" as a class's slug. Questions, Class Types and discount codes (#1796)
# first; a class's id is digits only.
router.register("classes/manage/questions", ManagedQuestionViewSet, basename="class-question")
router.register("classes/manage/categories", ManagedCategoryViewSet, basename="managed-category")
router.register("classes/manage/discount-codes", ManagedDiscountCodeViewSet, basename="managed-discount-code")
router.register("classes/manage", ManagedClassViewSet, basename="managed-class")
# The public classes read pastlives.space draws its class pages from, no token (#1756). Categories
# and instructors first: the class route would otherwise read their names as a class's slug.
router.register("classes/categories", PublicClassCategoryViewSet, basename="class-category")
router.register("classes/instructors", PublicClassInstructorViewSet, basename="class-instructor")
router.register("classes", PublicClassViewSet, basename="class")

urlpatterns = [
    # Public, before any token: the OpenAPI schema and the page that renders it (#1791).
    path("schema/", SchemaView.as_view(), name="api-schema"),
    path("docs/", DocsView.as_view(url_name="api-schema"), name="api-docs"),
    *router.urls,
]
