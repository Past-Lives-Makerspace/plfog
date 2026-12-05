"""BDD-style tests for core.context_processors."""

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from core.context_processors import (
    app_version,
    brand,
    feature_flags,
    google_analytics,
    guidance_show,
    registration_mode,
    surface,
    theme,
    tour_runtime,
)
from core.models import SiteConfiguration, TourState
from membership.models import Member
from plfog.version import VERSION

pytestmark = pytest.mark.django_db


def describe_registration_mode():
    def it_returns_true_when_open():
        config = SiteConfiguration.load()
        config.registration_mode = SiteConfiguration.RegistrationMode.OPEN
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = registration_mode(request)
        assert result == {"registration_is_open": True}

    def it_returns_false_when_invite_only():
        config = SiteConfiguration.load()
        config.registration_mode = SiteConfiguration.RegistrationMode.INVITE_ONLY
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = registration_mode(request)
        assert result == {"registration_is_open": False}

    def it_defaults_to_invite_only():
        rf = RequestFactory()
        request = rf.get("/")
        result = registration_mode(request)
        assert result == {"registration_is_open": False}


def describe_app_version():
    def it_returns_version_string():
        rf = RequestFactory()
        request = rf.get("/")
        result = app_version(request)
        assert result["app_version"] == VERSION

    def it_leaves_the_changelog_to_its_own_view():
        # Since #1436 pages carry an empty changelog container and the entries load from changelog_pages.
        rf = RequestFactory()
        request = rf.get("/")
        result = app_version(request)
        assert "changelog" not in result


def describe_feature_flags():
    def it_defaults_both_switches_on_with_the_note():
        rf = RequestFactory()
        request = rf.get("/")
        result = feature_flags(request)
        assert result["class_registration_enabled"] is True
        assert result["guild_welcome_email_enabled"] is True
        assert result["late_cancel_fees_enabled"] is False
        assert result["spotlight_crawl_speed"] == 25
        assert result["features"]["my_tab"].is_on
        # Ships in today's behaviour: the features that were live stay live; the wiki keeps the
        # off state it has always shipped with (core/migrations/0087). Holiday Bizarre's switch is
        # retired (core/migrations/0119): its entry follows who has a card, not a switch.
        assert [key for key, view in result["features"].items() if not view.is_on] == ["wiki"]
        assert (
            result["class_registration_disabled_note"]
            == SiteConfiguration._meta.get_field("class_registration_disabled_note").default
        )

    def it_reflects_toggled_values():
        config = SiteConfiguration.load()
        config.class_registration_enabled = False
        config.class_registration_disabled_note = "Call the studio."
        config.help_page_enabled = False
        config.instructor_discount_codes_enabled = True
        config.guild_welcome_email_enabled = False
        config.late_cancel_fees_enabled = True
        config.spotlight_crawl_speed = 55
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = feature_flags(request)
        features = result.pop("features")
        assert result == {
            "class_registration_enabled": False,
            "class_registration_disabled_note": "Call the studio.",
            "help_page_enabled": False,
            "instructor_discount_codes_enabled": True,
            "guild_welcome_email_enabled": False,
            "late_cancel_fees_enabled": True,
            "spotlight_crawl_speed": 55,
        }
        # The three-state features travel in their own key, every one of them present. Compared
        # against the registry rather than a hand-written list: the point of core.features is
        # that adding a feature is one entry and nothing else, and a literal here made that
        # false — it went stale the first time the list grew, which is how it was found.
        #
        # Keys and shape only. NOT state: on a fresh database wiki migrates to hidden, because
        # the wiki_enabled boolean it inherits shipped default=False. Production reads on. The
        # per-feature states are specced in tests/hub/nav_feature_flags_spec.py.
        from core.features import FEATURES, FeatureView

        assert sorted(features) == sorted(f.key for f in FEATURES)
        assert all(isinstance(features[f.key], FeatureView) for f in FEATURES)


def describe_brand():
    def it_returns_the_past_lives_defaults():
        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result == {
            "brand_name": "Past Lives Makerspace",
            "brand_short_name": "Past Lives",
            "brand_legal_name": "Past Lives Makerspace LLC",
            "brand_logo_url": "",
            "brand_primary_color": "#092E4C",
            "brand_support_email": "info@pastlives.space",
            "brand_website_url": "https://pastlives.space",
            "brand_website_display": "pastlives.space",
            "brand_google_play_url": "https://play.google.com/store/apps/details?id=app.pastlives.hub",
            "brand_app_store_url": "https://apps.apple.com/us/app/past-lives-makerspace/id6796557084",
        }

    def it_reflects_an_edited_app_store_url():
        # #467: a listing change is a settings change, no deploy.
        config = SiteConfiguration.load()
        config.app_store_url = "https://apps.apple.com/app/id1234567890"
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        assert brand(request)["brand_app_store_url"] == "https://apps.apple.com/app/id1234567890"

    def it_reflects_an_edited_org_name():
        config = SiteConfiguration.load()
        config.org_name = "Fletcher Test Space"
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_name"] == "Fletcher Test Space"

    def it_falls_back_to_the_full_name_for_a_blank_short_name():
        config = SiteConfiguration.load()
        config.org_name = "Fletcher Test Space"
        config.org_short_name = ""
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_short_name"] == "Fletcher Test Space"

    def it_falls_back_to_the_full_name_for_a_blank_legal_name():
        config = SiteConfiguration.load()
        config.org_name = "Fletcher Test Space"
        config.org_legal_name = ""
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_legal_name"] == "Fletcher Test Space"

    def it_returns_an_empty_logo_url_when_nothing_is_uploaded():
        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_logo_url"] == ""

    def it_returns_the_stored_logo_url_when_one_is_uploaded():
        from django.core.files.uploadedfile import SimpleUploadedFile

        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        config = SiteConfiguration.load()
        config.org_logo = SimpleUploadedFile("logo.png", png, content_type="image/png")
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_logo_url"] == config.org_logo.url

    def it_strips_a_trailing_slash_from_the_website_url():
        config = SiteConfiguration.load()
        config.org_website_url = "https://fletcher.test/"
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_website_url"] == "https://fletcher.test"

    def it_reduces_the_website_url_to_its_host_for_display():
        config = SiteConfiguration.load()
        config.org_website_url = "https://fletcher.test/some/path"
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_website_display"] == "fletcher.test"

    def it_falls_back_to_the_raw_value_when_the_website_has_no_host():
        config = SiteConfiguration.load()
        config.org_website_url = ""
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = brand(request)
        assert result["brand_website_display"] == ""


def describe_google_analytics():
    def it_returns_empty_when_id_not_configured():
        rf = RequestFactory()
        request = rf.get("/")
        result = google_analytics(request)
        assert result == {"google_analytics_measurement_id": ""}

    def it_returns_measurement_id_when_configured():
        config = SiteConfiguration.load()
        config.google_analytics_measurement_id = "G-TEST123"
        config.save()

        rf = RequestFactory()
        request = rf.get("/")
        result = google_analytics(request)
        assert result == {"google_analytics_measurement_id": "G-TEST123"}

    def it_returns_measurement_id_on_admin_paths_too():
        # FOG is measured end to end, staff back-office activity included. There is
        # deliberately no path exclusion here.
        config = SiteConfiguration.load()
        config.google_analytics_measurement_id = "G-TEST123"
        config.save()

        rf = RequestFactory()
        request = rf.get("/admin/")
        result = google_analytics(request)
        assert result == {"google_analytics_measurement_id": "G-TEST123"}


def describe_surface():
    def it_reports_public_when_request_surface_is_public(settings):
        rf = RequestFactory()
        request = rf.get("/")
        request.surface = "public"
        result = surface(request)
        assert result == {
            "surface": "public",
            "is_public_surface": True,
            "is_guilds_surface": False,
            "is_guest_surface": True,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": False,
            "is_tours_surface": False,
            "guilds_page_base": "hub/base.html",
            "signage_page_base": "hub/base.html",
            "parent_template": "classes/base_public.html",
        }

    def it_reports_guilds_when_request_surface_is_guilds(settings):
        rf = RequestFactory()
        request = rf.get("/")
        request.surface = "guilds"
        result = surface(request)
        assert result == {
            "surface": "guilds",
            "is_public_surface": False,
            "is_guilds_surface": True,
            "is_guest_surface": True,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": False,
            "is_tours_surface": False,
            "guilds_page_base": "guilds/base_public.html",
            "signage_page_base": "hub/base.html",
            "parent_template": "guilds/base_public.html",
        }

    def it_reports_members_when_request_surface_is_members(settings):
        rf = RequestFactory()
        request = rf.get("/")
        request.surface = "members"
        result = surface(request)
        assert result == {
            "surface": "members",
            "is_public_surface": False,
            "is_guilds_surface": False,
            "is_guest_surface": False,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": False,
            "is_tours_surface": False,
            "guilds_page_base": "hub/base.html",
            "signage_page_base": "hub/base.html",
            "parent_template": "base.html",
        }

    def it_reports_signage_when_request_surface_is_signage(settings):
        rf = RequestFactory()
        request = rf.get("/")
        request.surface = "signage"
        result = surface(request)
        assert result == {
            "surface": "signage",
            "is_public_surface": False,
            "is_guilds_surface": False,
            "is_guest_surface": False,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": True,
            "is_tours_surface": False,
            "guilds_page_base": "hub/base.html",
            "signage_page_base": "signage/base.html",
            "parent_template": "base.html",
        }

    def it_reports_tours_when_request_surface_is_tours(settings):
        rf = RequestFactory()
        request = rf.get("/")
        request.surface = "tours"
        result = surface(request)
        assert result == {
            "surface": "tours",
            "is_public_surface": False,
            "is_guilds_surface": False,
            "is_guest_surface": True,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": False,
            "is_tours_surface": True,
            "guilds_page_base": "hub/base.html",
            "signage_page_base": "hub/base.html",
            "parent_template": "tours/public/base.html",
        }

    def it_defaults_to_members_when_attribute_missing(settings):
        # If the middleware did not run (e.g. a unit test bypassing it), the
        # context processor should default to the safer chrome.
        rf = RequestFactory()
        request = rf.get("/")
        result = surface(request)
        assert result == {
            "surface": "members",
            "is_public_surface": False,
            "is_guilds_surface": False,
            "is_guest_surface": False,
            "MEMBER_HOST": settings.MEMBER_HOST,
            "MEMBER_BASE_URL": settings.MEMBER_BASE_URL,
            "BOOK_BASE_URL": settings.BOOK_BASE_URL,
            "GUILDS_BASE_URL": settings.GUILDS_BASE_URL,
            "SIGNAGE_BASE_URL": settings.SIGNAGE_BASE_URL,
            "TOURS_BASE_URL": settings.TOURS_BASE_URL,
            "is_signage_surface": False,
            "is_tours_surface": False,
            "guilds_page_base": "hub/base.html",
            "signage_page_base": "hub/base.html",
            "parent_template": "base.html",
        }


def describe_theme():
    def it_exposes_empty_domain_by_default(settings):
        # Default (local dev): host-only cookie, no domain attribute.
        settings.THEME_COOKIE_DOMAIN = ""
        rf = RequestFactory()
        request = rf.get("/")
        assert theme(request) == {"theme_cookie_domain": ""}

    def it_exposes_the_configured_parent_domain(settings):
        # A parent domain such as .pastlives.space shares the theme cookie, and so
        # the choice, across the hub and guilds surfaces.
        settings.THEME_COOKIE_DOMAIN = ".pastlives.space"
        rf = RequestFactory()
        request = rf.get("/")
        assert theme(request) == {"theme_cookie_domain": ".pastlives.space"}


def describe_notification_badge():
    def it_counts_unread_for_authenticated_user(client):
        from django.contrib.auth.models import User
        from django.test import RequestFactory

        from core.context_processors import notification_badge
        from core.models import Notification

        user = User.objects.create_user(username="b", email="b@example.com")
        Notification.objects.create(user=user, trigger="x", title="t", body="b")
        request = RequestFactory().get("/")
        request.user = user
        assert notification_badge(request)["unread_notification_count"] == 1

    def it_returns_zero_for_anonymous_user():
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        from core.context_processors import notification_badge

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        assert notification_badge(request)["unread_notification_count"] == 0


def _tour_member(name, **fields):
    user = User.objects.create_user(username=name, email=f"{name}@example.com")
    member = Member.objects.get(user=user)  # auto-provisioned by ensure_user_has_member
    fields.setdefault("welcome_dismissed_at", timezone.now())
    for key, value in fields.items():
        setattr(member, key, value)
    member.save()
    return member


def _tour_request(path, user, *, method="GET", with_resolver=True):
    factory = RequestFactory()
    request = factory.get(path) if method == "GET" else factory.post(path)
    request.user = user
    if with_resolver:
        request.resolver_match = resolve(path.split("?")[0])
    return request


def _show_request(path, user):
    """A ``?show=`` arrival as the middleware hands it on: with the viewer's View As."""
    from hub.view_as import ViewAs, compute_actual_roles

    request = _tour_request(path, user)
    request.view_as = ViewAs(actual=compute_actual_roles(user), picked=None)
    return request


def describe_guidance_show():
    """``?show=<key>`` (#1051): the entry a page rings on arrival, or None."""

    _ENTRY = {
        "date": "2026-10-31",
        "title": "Open buttons say where they go",
        "changes": ["Open What's New lands on the button.", "A second bullet."],
        "slug": "1051-open-it-destination",
        "audiences": ["members"],
        "feature": "home.whats-new",
        "guidance": "link",
        "target": "home.whats-new-button",
    }

    def it_names_the_entry_for_a_signed_in_get(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [_ENTRY])
        member = _tour_member("gs-member")
        request = _show_request(f"{reverse('hub_home')}?show=home.whats-new-button", member.user)
        assert guidance_show(request) == {
            "guidance_show": {
                "target": "home.whats-new-button",
                "title": "Open buttons say where they go",
                "body": "Open What's New lands on the button.",
            }
        }

    def it_is_none_without_the_param_for_a_key_no_entry_names_or_outside_the_grammar(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [_ENTRY])
        member = _tour_member("gs-none")
        for query in ("", "?show=home.door-chip", "?show=Whats+New", "?show=home.whats-new-button.x"):
            request = _tour_request(f"{reverse('hub_home')}{query}", member.user)
            assert guidance_show(request) == {"guidance_show": None}, query

    def it_falls_back_to_the_feature_naming_the_key_for_a_search_arrival(monkeypatch):
        # Top bar search (#1477) opens any feature with ?show=<its target>, named by no entry.
        from core.guidance import GUIDANCE

        monkeypatch.setattr("plfog.version.CHANGELOG", [_ENTRY])
        member = _tour_member("gs-search")
        request = _show_request(f"{reverse('hub_user_settings')}?tab=profile&show=account.name-shown", member.user)
        assert guidance_show(request) == {
            "guidance_show": {
                "target": "account.name-shown",
                "title": "Your Profile",
                "body": GUIDANCE["account.profile"].what,
            }
        }

    def it_is_none_for_a_member_on_an_admin_features_key(monkeypatch):
        # A member typing ?show=<an admin control> learns nothing about the admin feature (#1477).
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        member = _tour_member("gs-member-admin-key")
        request = _show_request(f"{reverse('hub_home')}?show=admin.discord-role-ids", member.user)
        assert guidance_show(request) == {"guidance_show": None}

    def it_rings_an_admin_features_key_for_an_admin(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        admin = _tour_member("gs-admin", fog_role=Member.FogRole.ADMIN)
        request = _show_request(f"{reverse('hub_home')}?show=admin.discord-role-ids", admin.user)
        assert guidance_show(request)["guidance_show"]["title"] == "Discord Settings"

    def it_is_none_for_a_whats_new_entry_outside_the_viewers_audiences(monkeypatch):
        monkeypatch.setattr(
            "plfog.version.CHANGELOG", [{**_ENTRY, "audiences": ["admins"], "target": "home.door-code-x"}]
        )
        member = _tour_member("gs-member-admin-entry")
        request = _show_request(f"{reverse('hub_home')}?show=home.door-code-x", member.user)
        assert guidance_show(request) == {"guidance_show": None}

    def it_is_none_for_an_anonymous_visitor_a_post_or_a_request_with_no_user(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [_ENTRY])
        path = f"{reverse('hub_home')}?show=home.whats-new-button"
        assert guidance_show(_tour_request(path, AnonymousUser()))["guidance_show"] is None
        member = _tour_member("gs-post")
        assert guidance_show(_tour_request(path, member.user, method="POST"))["guidance_show"] is None
        bare = RequestFactory().get(path)  # a themed 404 renders before auth has run
        assert guidance_show(bare)["guidance_show"] is None


def describe_tour_runtime():
    def it_returns_empty_for_an_anonymous_visitor():
        request = _tour_request(reverse("hub_home"), AnonymousUser())
        ctx = tour_runtime(request)
        assert ctx["tour_json"] is None
        assert ctx["show_tour_offer"] is False

    def it_returns_empty_for_a_user_without_a_member():
        user = User.objects.create_user(username="tr-nomember", email="tr-nomember@example.com")
        Member.objects.filter(user=user).delete()
        assert tour_runtime(_tour_request(reverse("hub_home"), user))["tour_json"] is None

    def it_offers_on_an_entry_page_and_writes_the_offered_row():
        member = _tour_member("tr-entry")
        ctx = tour_runtime(_tour_request(reverse("hub_home"), member.user))
        assert ctx["show_tour_offer"] is True
        assert ctx["tour_json"]["key"] == "member-welcome"
        assert TourState.objects.status_for(member.user, "member-welcome") == TourState.Status.OFFERED

    def it_returns_empty_on_a_non_entry_page_without_a_tour_param():
        member = _tour_member("tr-nonentry")
        assert tour_runtime(_tour_request(reverse("hub_help"), member.user))["tour_json"] is None

    def it_autostarts_and_clamps_the_resume_step_on_any_page_without_writing_a_row():
        member = _tour_member("tr-resume")
        request = _tour_request(f"{reverse('hub_help')}?tour=member-welcome&step=99", member.user)
        ctx = tour_runtime(request)
        assert ctx["tour_autostart"] is True
        assert ctx["tour_json"]["resume_step"] == len(ctx["tour_json"]["steps"]) - 1
        assert TourState.objects.count() == 0

    def it_defaults_the_resume_step_to_zero_for_a_non_integer():
        member = _tour_member("tr-badstep")
        request = _tour_request(f"{reverse('hub_home')}?tour=member-welcome&step=abc", member.user)
        assert tour_runtime(request)["tour_json"]["resume_step"] == 0

    def it_ignores_a_foreign_tour_param_but_still_offers_the_entry_tour():
        member = _tour_member("tr-foreign")  # not a guild lead
        request = _tour_request(f"{reverse('hub_home')}?tour=guild-lead", member.user)
        ctx = tour_runtime(request)
        assert ctx["tour_autostart"] is False
        assert ctx["tour_json"]["key"] == "member-welcome"
        assert ctx["show_tour_offer"] is True

    def it_returns_empty_on_a_non_get_request():
        member = _tour_member("tr-post")
        request = _tour_request(reverse("hub_home"), member.user, method="POST")
        assert tour_runtime(request)["tour_json"] is None
        assert TourState.objects.count() == 0

    def it_handles_a_request_without_a_resolver_match():
        member = _tour_member("tr-noresolve")
        request = _tour_request("/anything/", member.user, with_resolver=False)
        assert tour_runtime(request)["tour_json"] is None
