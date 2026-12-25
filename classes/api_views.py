"""The public classes API (#1756): ``/api/v1/classes/``, read by pastlives.space with no login.

The website draws its own class pages in the visitor's browser, so these answer with no token,
GET and HEAD only, with the cross origin headers and five minute public cache the homepage feed
(``classes/feed.py``) sends, for the same origins. No authentication class runs, so a stray or
stale token, or a portal session cookie, can neither refuse a read nor change what it returns.
The answers are built in :mod:`classes.public_api`.
"""

from __future__ import annotations

from typing import Any, ClassVar

from django.http import Http404
from django.utils.cache import patch_cache_control, patch_vary_headers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema_view
from rest_framework import viewsets
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

from api.schema import NO_AUTH, operation
from classes import public_api
from classes.feed import FEED_MAX_AGE, FEED_ORIGINS
from classes.models import ClassRecord
from classes.serializers import (
    ClassCardSerializer,
    ClassCategorySerializer,
    ClassDetailSerializer,
    ClassInstructorSerializer,
)

_PUBLIC = (
    "Public: no token, no login. Answers carry `Access-Control-Allow-Origin` for pastlives.space "
    "and its Squarespace editor preview, and may be cached for 5 minutes."
)

_SLUG = OpenApiParameter("slug", OpenApiTypes.STR, OpenApiParameter.PATH, description="The class's public slug.")
_CATEGORY = OpenApiParameter(
    "category",
    OpenApiTypes.STR,
    OpenApiParameter.QUERY,
    required=False,
    description="Only classes listed under this Class Type's slug (from `/api/v1/classes/categories/`).",
)

# Made-up example data for the docs page; no real class or person.
_PHOTO = {
    "url": "https://media.example.com/classes/intro-to-woodturning.jpg",
    "alt": "Intro to Woodturning",
    "position": "50% 40%",
}
_CARD = {
    "slug": "intro-to-woodturning",
    "title": "Intro to Woodturning",
    "subtitle": "Turn your first bowl",
    "url": "https://classes.pastlives.space/classes/intro-to-woodturning/",
    "image": _PHOTO,
    "category": {"name": "Woodworking", "slug": "woodworking"},
    "instructors": ["Sam Example"],
    "price_cents": 9500,
    "sale_price_cents": 9500,
    "has_price_options": False,
    "flexible": False,
    "flexible_window": "",
    "starts_at": "2027-01-16T10:00:00-08:00",
    "ends_at": "2027-01-16T13:00:00-08:00",
    "sessions": 1,
    "spots_left": 4,
    "sold_out": False,
    "open_runs": 2,
}
_DETAIL = {
    "slug": "intro-to-woodturning",
    "title": "Intro to Woodturning",
    "subtitle": "Turn your first bowl",
    "url": "https://classes.pastlives.space/classes/intro-to-woodturning/",
    "description_html": "<p>Learn the lathe from mounting a blank to the last cut.</p>",
    "image": _PHOTO,
    "gallery": [
        {
            "url": "https://media.example.com/classes/finished-bowls.jpg",
            "alt": "Finished bowls on a bench",
            "position": "50% 50%",
        }
    ],
    "category": {"name": "Woodworking", "slug": "woodworking"},
    "guild": {"name": "Example Wood Guild", "slug": "example-wood-guild", "about": "The wood shop's guild."},
    "instructors": [
        {
            "name": "Sam Example",
            "photo": "https://media.example.com/members/sam-example.jpg",
            "bio": "Has turned bowls for ten years.",
            "profile_url": "https://classes.pastlives.space/classes/instructors/sam-example/",
        }
    ],
    "prerequisites": "",
    "materials_included": "A blank and the use of every tool.",
    "materials_to_bring": "Closed toe shoes.",
    "safety_requirements": "Safety glasses are provided.",
    "age_minimum": 16,
    "age_note": "",
    "flexible": False,
    "flexible_booking": "",
    "flexible_note": "",
    "runs": [
        {
            "id": 101,
            "starts_at": "2027-01-16T10:00:00-08:00",
            "ends_at": "2027-01-16T13:00:00-08:00",
            "sessions": [{"starts_at": "2027-01-16T10:00:00-08:00", "ends_at": "2027-01-16T13:00:00-08:00"}],
            "series": False,
            "flexible": False,
            "flexible_window": "",
            "price_cents": 9500,
            "sale_price_cents": 7600,
            "price_options": [],
            "sale_label": "20% off",
            "capacity": 6,
            "people_per_signup": 1,
            "spots_left": 0,
            "sold_out": True,
            "waitlist_open": True,
            "registration_closes_at": "2027-01-15T10:00:00-08:00",
            "minimum_signups": 3,
            "register_url": "https://classes.pastlives.space/classes/intro-to-woodturning/register/101/?waitlist=1",
        }
    ],
}
_CATEGORY_ENTRY = {
    "name": "Woodworking",
    "slug": "woodworking",
    "url": "https://classes.pastlives.space/classes/category/woodworking/",
    "guild": {"name": "Example Wood Guild", "slug": "example-wood-guild", "about": "The wood shop's guild."},
    "image": {
        "url": "https://media.example.com/classes/categories/wood.jpg",
        "alt": "Woodworking",
        "position": "50% 50%",
    },
    "open_classes": 7,
}
_INSTRUCTOR = {
    "name": "Sam Example",
    "slug": "sam-example",
    "url": "https://classes.pastlives.space/classes/instructors/sam-example/",
    "photo": "https://media.example.com/members/sam-example.jpg",
    "bio": "Has turned bowls for ten years.",
    "classes": [
        {
            "slug": "intro-to-woodturning",
            "title": "Intro to Woodturning",
            "url": "https://classes.pastlives.space/classes/intro-to-woodturning/",
        }
    ],
}


class PublicClassesViewSet(viewsets.GenericViewSet):
    """Shared by every public classes endpoint: no auth, reads only, JSON, CORS and a public cache."""

    authentication_classes: ClassVar[list[type[BaseAuthentication]]] = []
    permission_classes: ClassVar = [AllowAny]
    renderer_classes: ClassVar = [JSONRenderer]
    http_method_names: ClassVar = ["get", "head"]

    def finalize_response(self, request: Request, response: Response, *args: Any, **kwargs: Any) -> Response:
        """Every answer, a 404 included, gets the feed's cache and its cross origin headers."""
        response = super().finalize_response(request, response, *args, **kwargs)
        patch_cache_control(response, public=True, max_age=FEED_MAX_AGE)
        origin = request.headers.get("Origin", "")
        if origin in FEED_ORIGINS:
            response["Access-Control-Allow-Origin"] = origin
        # The answer differs by Origin, so a shared cache must not hand one site's copy to another.
        patch_vary_headers(response, ["Origin"])
        return response

    def _paged(self, rows: list[Any], serializer: type[Any]) -> Response:
        page = self.paginate_queryset(rows)
        return self.get_paginated_response(serializer(page, many=True).data)


@extend_schema_view(
    list=operation(
        "List every class open for sign up.",
        NO_AUTH,
        f"{_PUBLIC}\n\nOne entry per class, at its soonest open run: dated classes soonest first, then "
        "book-any-time classes. Paged 50 at a time.",
        parameters=[_CATEGORY],
        responses=ClassCardSerializer(many=True),
        examples=[OpenApiExample("A class", value=[_CARD], response_only=True)],
    ),
    retrieve=operation(
        "Read one class with every run open for sign up.",
        NO_AUTH,
        f"{_PUBLIC}\n\nA class with no open run answers with an empty `runs`. A draft, private or "
        "retired class is a 404. Send each run's **Sign up** to its `register_url`.",
        parameters=[_SLUG],
        responses=ClassDetailSerializer,
        examples=[OpenApiExample("A class", value=_DETAIL, response_only=True)],
    ),
)
class PublicClassViewSet(PublicClassesViewSet):
    """``/api/v1/classes/``: the open classes, and one class by its slug."""

    lookup_field = "slug"
    lookup_value_regex = r"[-\w]+"

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        runs = public_api.open_runs()
        category = request.query_params.get("category", "").strip()
        if category:
            runs = runs.listed_under(slug=category)
        groups = self.paginate_queryset(public_api.runs_by_class(runs)) or []
        public_api.attach_spots([run for group in groups for run in group])
        cards = [public_api.class_card(request, group) for group in groups]
        return self.get_paginated_response(ClassCardSerializer(cards, many=True).data)

    def retrieve(self, request: Request, slug: str, *args: Any, **kwargs: Any) -> Response:
        record = ClassRecord.objects.filter(slug=slug).first()
        detail = None if record is None else public_api.class_detail(request, record)
        if detail is None:
            raise Http404("No public class has this slug.")
        return Response(ClassDetailSerializer(detail).data)


@extend_schema_view(
    list=operation(
        "List the Class Types, with how many classes are open in each.",
        NO_AUTH,
        _PUBLIC,
        responses=ClassCategorySerializer(many=True),
        examples=[OpenApiExample("A Class Type", value=[_CATEGORY_ENTRY], response_only=True)],
    ),
)
class PublicClassCategoryViewSet(PublicClassesViewSet):
    """``/api/v1/classes/categories/``: every Class Type the catalog shows."""

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._paged(public_api.categories(request), ClassCategorySerializer)


@extend_schema_view(
    list=operation(
        "List the instructors teaching a class open for sign up.",
        NO_AUTH,
        f"{_PUBLIC}\n\nOnly instructors with a public page, by name, as that page shows them.",
        responses=ClassInstructorSerializer(many=True),
        examples=[OpenApiExample("An instructor", value=[_INSTRUCTOR], response_only=True)],
    ),
)
class PublicClassInstructorViewSet(PublicClassesViewSet):
    """``/api/v1/classes/instructors/``: who teaches the open classes."""

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return self._paged(public_api.instructors(request), ClassInstructorSerializer)
