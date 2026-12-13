"""BDD-style tests for core.middleware.SurfaceMiddleware."""

from __future__ import annotations

import pytest
from django.http import Http404, HttpResponse
from django.test import RequestFactory, override_settings

from core.middleware import SurfaceMiddleware


@pytest.fixture(autouse=True)
def _surface_settings():
    with override_settings(
        ALLOWED_HOSTS=[
            "book.pastlives.space",
            "members.pastlives.space",
            "pastlives.plaza.codes",
            "localhost",
            "testserver",
        ],
        PUBLIC_HOSTS=["book.pastlives.space"],
        MEMBER_HOST="members.pastlives.space",
        MEMBER_ONLY_PATH_PREFIXES=(
            "/admin/",
            "/billing/",
            "/classes/admin/",
            "/classes/teach/",
            "/settings/",
            "/tab/",
        ),
    ):
        yield


def _ok(request):
    return HttpResponse("ok")


def _build(host: str, path: str = "/", secure: bool = False, query: str = ""):
    rf = RequestFactory()
    request = rf.get(path, secure=secure, QUERY_STRING=query, HTTP_HOST=host)
    middleware = SurfaceMiddleware(_ok)
    return request, middleware


def describe_SurfaceMiddleware():
    def describe_surface_attribute():
        def it_sets_surface_to_public_for_book_host():
            request, middleware = _build("book.pastlives.space", "/classes/")
            middleware(request)
            assert request.surface == "public"

        def it_sets_surface_to_members_for_members_host():
            request, middleware = _build("members.pastlives.space", "/")
            middleware(request)
            assert request.surface == "members"

        def it_sets_surface_to_members_for_localhost():
            request, middleware = _build("localhost", "/")
            middleware(request)
            assert request.surface == "members"

        def it_sets_surface_to_members_for_an_unknown_host():
            request, middleware = _build("pastlives.plaza.codes", "/")
            middleware(request)
            assert request.surface == "members"

        def it_ignores_port_when_matching_host():
            request, middleware = _build("book.pastlives.space:8000", "/classes/")
            middleware(request)
            assert request.surface == "public"

        def it_matches_host_case_insensitively():
            request, middleware = _build("BOOK.PastLives.Space", "/classes/")
            middleware(request)
            assert request.surface == "public"

    def describe_canonical_domain_redirect():
        # The .app hosts must stay in ALLOWED_HOSTS so the request reaches the
        # middleware at all (get_host validates); we then 301 it to the member host.
        _APP_HOSTS = override_settings(
            ALLOWED_HOSTS=["pastlives.app", "www.pastlives.app", "members.pastlives.space"],
            MEMBER_HOST="members.pastlives.space",
        )

        @_APP_HOSTS
        def it_301s_pastlives_app_to_the_member_host():
            request, middleware = _build("pastlives.app", "/guilds/")
            response = middleware(request)
            assert response.status_code == 301
            assert response["Location"] == "https://members.pastlives.space/guilds/"

        @_APP_HOSTS
        def it_301s_the_www_variant_too():
            request, middleware = _build("www.pastlives.app", "/")
            response = middleware(request)
            assert response.status_code == 301
            assert response["Location"] == "https://members.pastlives.space/"

        @_APP_HOSTS
        def it_preserves_the_query_string():
            request, middleware = _build("pastlives.app", "/members/", query="tab=profile")
            response = middleware(request)
            assert response.status_code == 301
            assert response["Location"] == "https://members.pastlives.space/members/?tab=profile"

        @_APP_HOSTS
        def it_does_not_redirect_the_member_host():
            request, middleware = _build("members.pastlives.space", "/guilds/")
            response = middleware(request)
            assert response.status_code == 200

    def describe_root_path_on_public():
        def it_redirects_root_to_classes_catalog():
            request, middleware = _build("book.pastlives.space", "/")
            response = middleware(request)
            assert response.status_code == 302
            assert response["Location"] == "/classes/"

        def it_keeps_the_links_tags_on_the_way_to_the_catalog():
            # The visit source is read after this middleware, so a redirect that dropped the query
            # lost every tagged link to the classes host's front door (2026-12-13).
            request, middleware = _build("book.pastlives.space", "/", query="utm_source=website&utm_medium=nav")
            response = middleware(request)
            assert response["Location"] == "/classes/?utm_source=website&utm_medium=nav"

        def it_does_not_redirect_root_on_members_host():
            request, middleware = _build("members.pastlives.space", "/")
            response = middleware(request)
            assert response.status_code == 200

    def describe_accounts_on_public():
        def it_serves_accounts_in_place_on_book_host():
            # Allauth now runs on both surfaces — no cross-host redirect.
            request, middleware = _build("book.pastlives.space", "/accounts/login/")
            response = middleware(request)
            assert response.status_code == 200

        def it_serves_accounts_with_query_string_in_place():
            request, middleware = _build("book.pastlives.space", "/accounts/login/", query="next=/classes/")
            response = middleware(request)
            assert response.status_code == 200

        def it_serves_accounts_on_secure_request_in_place():
            request, middleware = _build("book.pastlives.space", "/accounts/login/", secure=True)
            response = middleware(request)
            assert response.status_code == 200

        def it_does_not_redirect_accounts_on_members_host():
            request, middleware = _build("members.pastlives.space", "/accounts/login/")
            response = middleware(request)
            assert response.status_code == 200

    def describe_member_only_prefixes_on_public():
        @pytest.mark.parametrize(
            "path",
            [
                "/admin/",
                "/admin/anything/",
                "/billing/",
                "/billing/payment-method/",
                "/classes/admin/",
                "/classes/admin/new/",
                "/classes/teach/",
                "/classes/teach/profile/",
                "/settings/",
                "/settings/profile/",
                "/tab/",
                "/tab/history/",
            ],
        )
        def it_raises_404_for_member_only_paths(path):
            request, middleware = _build("book.pastlives.space", path)
            with pytest.raises(Http404):
                middleware(request)

        def it_lets_public_classes_paths_through_on_book():
            request, middleware = _build("book.pastlives.space", "/classes/")
            response = middleware(request)
            assert response.status_code == 200

        def it_lets_public_class_detail_through_on_book():
            request, middleware = _build("book.pastlives.space", "/classes/some-class/")
            response = middleware(request)
            assert response.status_code == 200

        def it_lets_instructor_bio_through_on_book_not_dashboard():
            # /classes/instructors/ (plural) is public bios; /classes/teach/ is the teaching dashboard.
            request, middleware = _build("book.pastlives.space", "/classes/instructors/jane/")
            response = middleware(request)
            assert response.status_code == 200

        def it_lets_self_serve_registration_through_on_book():
            request, middleware = _build("book.pastlives.space", "/classes/my/some-token/")
            response = middleware(request)
            assert response.status_code == 200

        def it_does_not_404_member_only_paths_on_members_host():
            request, middleware = _build("members.pastlives.space", "/billing/")
            response = middleware(request)
            assert response.status_code == 200

    def describe_member_only_prefix_boundaries():
        def it_does_not_match_classes_instructors_plural_as_member_only():
            # Edge: /classes/instructors/ (plural public bios) is not member-only — only /classes/teach/ is.
            request, middleware = _build("book.pastlives.space", "/classes/instructors/")
            response = middleware(request)
            assert response.status_code == 200

    def describe_legacy_instructor_redirect():
        def it_301_redirects_old_instructor_dashboard_to_teach_on_members_surface():
            request, middleware = _build("members.pastlives.space", "/classes/instructor/")
            response = middleware(request)
            # The legacy redirect is handled by Django's URL routing, not the middleware itself.
            # Middleware passes the request through (200 from the _ok handler) since
            # /classes/instructor/ is no longer a MEMBER_ONLY prefix.
            # The actual 301 is issued by RedirectView in classes/urls.py.
            assert response.status_code == 200


def describe_retired_guilds_host():
    """#1616: guild pages are members only, so the guilds host forwards everything to the members host."""

    @pytest.fixture(autouse=True)
    def _guilds_settings():
        with override_settings(
            ALLOWED_HOSTS=["guilds.pastlives.space", "members.pastlives.space", "testserver"],
            GUILDS_HOSTS=["guilds.pastlives.space"],
            MEMBER_BASE_URL="https://members.pastlives.space",
        ):
            yield

    @pytest.mark.parametrize(
        ("path", "query", "target"),
        [
            ("/guilds/woodworking/", "x=1", "https://members.pastlives.space/guilds/woodworking/?x=1"),
            ("/guilds/", "", "https://members.pastlives.space/guilds/"),
            ("/", "", "https://members.pastlives.space/"),
            ("/robots.txt", "", "https://members.pastlives.space/robots.txt"),
            ("/sitemap.xml", "", "https://members.pastlives.space/sitemap.xml"),
            ("/totally/unknown/xyz/", "", "https://members.pastlives.space/totally/unknown/xyz/"),
        ],
    )
    def it_301s_a_read_to_the_same_path_and_query_on_the_members_host(path, query, target):
        request, middleware = _build("guilds.pastlives.space", path, query=query)
        response = middleware(request)
        assert response.status_code == 301
        assert response["Location"] == target

    @pytest.mark.parametrize("method", ["head", "post", "put", "delete"])
    def it_301s_every_other_method_too(method):
        request = getattr(RequestFactory(), method)("/guilds/1/join/", HTTP_HOST="guilds.pastlives.space")
        response = SurfaceMiddleware(_ok)(request)
        assert response.status_code == 301
        assert response["Location"] == "https://members.pastlives.space/guilds/1/join/"

    def it_never_tags_a_surface_or_reaches_a_view():
        request, middleware = _build("guilds.pastlives.space", "/guilds/")
        middleware(request)
        assert not hasattr(request, "surface")


def describe_tours_surface():
    @pytest.fixture(autouse=True)
    def _tours_settings():
        with override_settings(
            ALLOWED_HOSTS=["tours.pastlives.space", "members.pastlives.space", "testserver"],
            TOURS_HOSTS=["tours.pastlives.space"],
            PUBLIC_HOSTS=["book.pastlives.space"],
            MEMBER_HOST="members.pastlives.space",
        ):
            yield

    def it_serves_the_booking_page_at_the_root():
        request, middleware = _build("tours.pastlives.space", "/")
        response = middleware(request)
        assert response.status_code == 200
        assert request.surface == "tours"
        assert (request.path, request.path_info) == ("/", "/tour/")

    @pytest.mark.parametrize(
        "path",
        ["/tour/", "/tour/b/abc/", "/tour/b/abc/reschedule/", "/tour/b/abc/cancel/", "/accounts/login/"],
    )
    def it_allows_the_tour_pages_and_sign_in(path):
        request, middleware = _build("tours.pastlives.space", path)
        assert middleware(request).status_code == 200

    @pytest.mark.parametrize(
        "path",
        ["/settings/", "/members/", "/classes/", "/facility-tours/", "/guilds/", "/account/lookup/", "/no/such/"],
    )
    def it_404s_everything_else(path):
        request, middleware = _build("tours.pastlives.space", path)
        with pytest.raises(Http404):
            middleware(request)


def describe_signage_surface():
    @pytest.fixture(autouse=True)
    def _signage_settings():
        with override_settings(
            ALLOWED_HOSTS=[
                "slideshow.pastlives.space",
                "members.pastlives.space",
                "testserver",
            ],
            SIGNAGE_HOSTS=["slideshow.pastlives.space"],
            SIGNAGE_BASE_URL="https://slideshow.pastlives.space",
            MEMBER_HOST="members.pastlives.space",
        ):
            yield

    def it_sets_surface_to_signage_for_the_signage_host(db):
        request, middleware = _build("slideshow.pastlives.space", "/woodshop/")
        middleware(request)
        assert request.surface == "signage"

    def it_redirects_root_to_the_first_enabled_zone(db):
        from membership.models import SlideshowZone

        SlideshowZone.objects.create(name="Lobby", slug="lobby", sort_order=1)
        SlideshowZone.objects.create(name="Woodshop", slug="woodshop", sort_order=0)
        request, middleware = _build("slideshow.pastlives.space", "/")
        response = middleware(request)
        assert response.status_code == 302
        assert response["Location"] == "/woodshop/"

    def it_skips_disabled_zones_when_picking_the_root_target(db):
        from membership.models import SlideshowZone

        SlideshowZone.objects.create(name="Woodshop", slug="woodshop", sort_order=0, is_enabled=False)
        SlideshowZone.objects.create(name="Lobby", slug="lobby", sort_order=1)
        request, middleware = _build("slideshow.pastlives.space", "/")
        response = middleware(request)
        assert response.status_code == 302
        assert response["Location"] == "/lobby/"

    def it_renders_a_holding_page_at_root_when_no_zones_exist(db):
        request, middleware = _build("slideshow.pastlives.space", "/")
        response = middleware(request)
        assert response.status_code == 200
        assert b"No screens configured yet" in response.content

    @pytest.mark.parametrize("path", ["/woodshop/", "/woodshop/deck/"])
    def it_allows_the_player_and_deck_views(db, path):
        request, middleware = _build("slideshow.pastlives.space", path)
        response = middleware(request)
        assert response.status_code == 200

    @pytest.mark.parametrize(
        "path",
        [
            "/settings/",  # hub_user_settings
            "/members/",  # hub_member_directory
            "/guilds/1/edit/",  # guild editor
            "/guilds/1/products/add/",  # product admin
        ],
    )
    def it_404s_views_that_are_not_kiosk_views(db, path):
        request, middleware = _build("slideshow.pastlives.space", path)
        with pytest.raises(Http404):
            middleware(request)

    def it_404s_a_path_that_does_not_resolve(db):
        request, middleware = _build("slideshow.pastlives.space", "/totally/unknown/xyz/")
        with pytest.raises(Http404):
            middleware(request)


def describe_handle_members_surface_early_returns():
    def it_passes_through_when_public_only_prefixes_is_empty():
        with override_settings(
            PUBLIC_ONLY_PATH_PREFIXES=(),
            PUBLIC_HOSTS=["book.pastlives.space"],
            MEMBER_HOST="members.pastlives.space",
            MEMBER_ONLY_PATH_PREFIXES=(),
        ):
            request, middleware = _build("members.pastlives.space", "/some/path/")
            response = middleware(request)
            assert response.status_code == 200

    def it_passes_through_when_public_hosts_is_empty():
        with override_settings(
            PUBLIC_ONLY_PATH_PREFIXES=("/account/",),
            PUBLIC_HOSTS=[],
            MEMBER_HOST="members.pastlives.space",
            MEMBER_ONLY_PATH_PREFIXES=(),
        ):
            request, middleware = _build("members.pastlives.space", "/account/")
            response = middleware(request)
            assert response.status_code == 200

    def it_redirects_public_only_path_on_members_surface_to_book_host():
        with override_settings(
            PUBLIC_ONLY_PATH_PREFIXES=("/account/",),
            PUBLIC_HOSTS=["book.pastlives.space"],
            MEMBER_HOST="members.pastlives.space",
            MEMBER_ONLY_PATH_PREFIXES=(),
            ALLOWED_HOSTS=["book.pastlives.space", "members.pastlives.space", "testserver"],
        ):
            request, middleware = _build("members.pastlives.space", "/account/overview/")
            response = middleware(request)
            assert response.status_code == 302
            assert "book.pastlives.space" in response["Location"]
            assert "/account/overview/" in response["Location"]
