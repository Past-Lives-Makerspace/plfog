"""core.visit_source: where a visitor to the class pages came from, kept for their registration (Morlock, 2026-12-08)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import signing
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from core.visit_source import (
    COOKIE_MAX_AGE,
    COOKIE_NAME,
    COOKIE_SALT,
    SESSION_KEY,
    VisitSourceMiddleware,
    remember,
    stamp_visit_source,
)


def _request(path: str = "/classes/picture-framing/", referrer: str = "", method: str = "get", host: str = ""):
    extra = {"HTTP_REFERER": referrer} if referrer else {}
    if host:
        extra["HTTP_HOST"] = host
    request = getattr(RequestFactory(), method)(path, **extra)
    SessionMiddleware(lambda r: HttpResponse()).process_request(request)
    return request


def _cookie(value: dict) -> str:
    return signing.dumps(value, salt=COOKIE_SALT, compress=True)


def _stored(response: HttpResponse) -> dict:
    return signing.loads(response.cookies[COOKIE_NAME].value, salt=COOKIE_SALT)


def describe_remember():
    def it_keeps_the_links_utm_labels():
        request = _request("/classes/x/?utm_source=craigslist&utm_medium=classified&utm_campaign=dec-catalog")
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "craigslist",
            "medium": "classified",
            "campaign": "dec-catalog",
            "site": "",
        }

    def it_lets_a_later_tagged_link_replace_an_earlier_one():
        request = _request("/classes/x/?utm_source=instagram")
        remember(request)
        request.GET = _request("/classes/x/?utm_source=newsletter").GET
        remember(request)
        assert request.session[SESSION_KEY]["source"] == "newsletter"

    def it_keeps_the_sending_sites_name_only_when_the_link_is_untagged():
        request = _request(referrer="https://www.google.com/search?q=embroidery+class+portland")
        remember(request)
        assert request.session[SESSION_KEY] == {"source": "", "medium": "", "campaign": "", "site": "google.com"}

    def it_keeps_the_first_outside_site_of_a_visit():
        request = _request(referrer="https://reddit.com/r/portland")
        remember(request)
        request.META["HTTP_REFERER"] = "https://google.com/"
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "reddit.com"

    @pytest.mark.parametrize(
        "referrer",
        [
            "https://checkout.stripe.com/c/pay/cs_1",
            "https://members.pastlives.space/x",
            "https://classes.pastlives.space/classes/",
            "http://testserver/classes/",
        ],
    )
    def it_never_counts_the_portal_or_stripe_as_a_source(referrer):
        request = _request(referrer=referrer)
        remember(request)
        assert SESSION_KEY not in request.session

    @pytest.mark.parametrize("referrer", ["https://pastlives.space/classes", "https://www.pastlives.space/"])
    def it_keeps_an_untagged_link_on_the_public_website_as_a_source(referrer):
        # The Squarespace site sends people here; dropping it as "ours" left two Wheel Throwing
        # sign-ups on 2026-12-13 with no source at all.
        request = _request(referrer=referrer)
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "pastlives.space"

    def it_remembers_nothing_without_a_tag_or_a_sender():
        request = _request()
        remember(request)
        assert SESSION_KEY not in request.session

    def it_counts_an_untagged_landing_on_someones_booking_page_as_a_shared_link():
        # 2026-12-13: a second Block Printing buyer's first page was the first buyer's own
        # /classes/my/<token>/ page, sent over by text, and the sign-up recorded nothing.
        request = _request("/classes/my/token-sent-by-text/")
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "booking-link",
            "medium": "shared",
            "campaign": "",
            "site": "",
        }

    def it_keeps_an_earlier_source_when_the_booker_opens_their_own_booking_page():
        request = _request(referrer="https://www.google.com/")
        remember(request)
        request.path = "/classes/my/abc/"
        request.META.pop("HTTP_REFERER")
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "google.com"

    def it_prefers_a_real_sender_over_the_shared_link_guess():
        request = _request("/classes/my/abc/", referrer="https://www.facebook.com/")
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "facebook.com"
        assert request.session[SESSION_KEY]["source"] == ""

    def it_does_not_treat_the_booking_list_or_a_class_page_as_a_shared_link():
        for path in ("/classes/my/", "/classes/mystery-box/", "/classes/x/my/abc/"):
            request = _request(path)
            remember(request)
            assert SESSION_KEY not in request.session, path

    def it_cuts_an_overlong_label_to_fit_its_field():
        request = _request("/classes/x/?utm_source=" + "a" * 300)
        remember(request)
        assert len(request.session[SESSION_KEY]["source"]) == 100


def describe_the_first_landing_carried_from_pastlives_space():
    # Registration #665 (2026-12-13): the website tags its own links (utm_source=website), and that tag
    # replaced where the person really came from. pastlives.space keeps the visitor's first landing
    # and adds it to every link into the portal as pl_site / pl_source / pl_medium / pl_campaign.

    def it_keeps_the_sending_site_as_the_source_and_the_website_link_as_the_way_in():
        request = _request("/classes/x/?utm_source=website&utm_medium=homepage&pl_site=www.Google.com")
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "",
            "medium": "",
            "campaign": "",
            "site": "google.com",
            "via": "website · homepage",
        }

    def it_keeps_the_tags_they_first_landed_with():
        request = _request(
            "/classes/x/?utm_source=website&utm_medium=classes-page"
            "&pl_source=instagram&pl_medium=paid&pl_campaign=wheel-101&pl_site=instagram.com"
        )
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "instagram",
            "medium": "paid",
            "campaign": "wheel-101",
            "site": "",
            "via": "website · classes-page",
        }

    def it_names_the_website_as_the_way_in_when_its_link_was_untagged():
        request = _request("/classes/x/?pl_site=duckduckgo.com", referrer="https://www.pastlives.space/classes")
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "duckduckgo.com"
        assert request.session[SESSION_KEY]["via"] == "website"

    @pytest.mark.parametrize("site", ["pastlives.space", "www.pastlives.space", "classes.pastlives.space", ""])
    def it_ignores_a_first_landing_that_is_pastlives_itself(site):
        request = _request(f"/classes/x/?utm_source=website&utm_medium=homepage&pl_site={site}")
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "website",
            "medium": "homepage",
            "campaign": "",
            "site": "",
        }

    def it_keeps_the_host_only_from_a_full_address():
        request = _request("/classes/x/?pl_site=https://www.google.com/search?q=wheel+throwing")
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "google.com"

    def it_cuts_an_overlong_carried_label_to_fit_its_field():
        request = _request("/classes/x/?pl_source=" + "a" * 300 + "&utm_source=website&utm_medium=" + "b" * 300)
        remember(request)
        assert len(request.session[SESSION_KEY]["source"]) == 100
        assert len(request.session[SESSION_KEY]["via"]) <= 100


def describe_the_middleware():
    def _run(request):
        VisitSourceMiddleware(lambda r: HttpResponse())(request)
        return request

    def it_remembers_on_a_class_page_load():
        assert SESSION_KEY in _run(_request("/classes/x/?utm_source=instagram")).session

    def it_remembers_on_the_front_door_whose_redirect_drops_the_tags():
        # classes.pastlives.space/ 302s to /classes/ without the query, so the tags are read here.
        assert (
            _run(_request("/?utm_source=website&utm_medium=classes-page")).session[SESSION_KEY]["source"] == "website"
        )

    def it_remembers_a_shared_booking_link_on_page_load():
        assert _run(_request("/classes/my/abc123/")).session[SESSION_KEY]["source"] == "booking-link"

    def it_leaves_other_pages_and_form_posts_alone():
        assert SESSION_KEY not in _run(_request("/members/?utm_source=instagram")).session
        assert SESSION_KEY not in _run(_request("/classes/x/?utm_source=instagram", method="post")).session


def describe_stamp_visit_source_with_a_way_in():
    def it_copies_the_way_in_onto_the_registration():
        request = _request("/classes/x/?utm_source=website&utm_medium=homepage&pl_site=google.com")
        remember(request)
        registration = SimpleNamespace()
        stamp_visit_source(request, registration)
        assert (registration.came_from_site, registration.came_via) == ("google.com", "website · homepage")


def describe_stamp_visit_source():
    def it_copies_what_was_remembered_onto_the_registration():
        request = _request("/classes/x/?utm_source=instagram&utm_medium=social")
        remember(request)
        registration = SimpleNamespace()
        stamp_visit_source(request, registration)
        assert (registration.came_from_source, registration.came_from_medium, registration.came_from_site) == (
            "instagram",
            "social",
            "",
        )

    def it_leaves_every_field_blank_when_nothing_was_remembered():
        registration = SimpleNamespace()
        stamp_visit_source(_request(), registration)
        assert vars(registration) == {
            "came_from_source": "",
            "came_from_medium": "",
            "came_from_campaign": "",
            "came_from_site": "",
            "came_via": "",
            "first_source": "",
            "first_medium": "",
            "first_campaign": "",
            "first_site": "",
            "click_id_kind": "",
        }


def describe_the_pl_src_cookie():
    """Registrations lost their source outside one browser session (2026-12-29): the session lasts two weeks,
    stays on one host, and is gone when the visitor clears it. A signed 90-day cookie keeps the first and the
    latest touch beside it."""

    def _run(request):
        return VisitSourceMiddleware(lambda r: HttpResponse())(request)

    def it_is_set_signed_for_90_days_secure_lax_and_http_only():
        with override_settings(SESSION_COOKIE_SECURE=True, ATTRIBUTION_COOKIE_DOMAIN=None):
            response = _run(_request("/classes/x/?utm_source=instagram&utm_medium=paid"))
        morsel = response.cookies[COOKIE_NAME]
        assert COOKIE_MAX_AGE == 60 * 60 * 24 * 90
        assert morsel["max-age"] == COOKIE_MAX_AGE
        assert (morsel["secure"], morsel["httponly"], morsel["samesite"]) == (True, True, "Lax")
        assert morsel["domain"] == ""
        assert _stored(response)["last"]["source"] == "instagram"

    def it_is_shared_across_pastlives_space_when_the_setting_names_it():
        with override_settings(ATTRIBUTION_COOKIE_DOMAIN=".pastlives.space", ALLOWED_HOSTS=["*"]):
            response = _run(_request("/classes/x/?utm_source=instagram", host="classes.pastlives.space"))
        assert response.cookies[COOKIE_NAME]["domain"] == ".pastlives.space"

    def it_stays_host_only_on_a_host_outside_that_domain():
        # A browser drops a cookie whose domain does not cover the host, so the onrender.com address keeps its own.
        with override_settings(ATTRIBUTION_COOKIE_DOMAIN=".pastlives.space", ALLOWED_HOSTS=["*"]):
            response = _run(_request("/classes/x/?utm_source=instagram", host="plfog.onrender.com"))
        assert response.cookies[COOKIE_NAME]["domain"] == ""

    def it_keeps_the_first_touch_while_the_last_one_moves():
        first = _run(_request("/classes/x/?utm_source=instagram&utm_medium=paid&utm_campaign=wheel"))
        request = _request("/classes/x/?utm_source=newsletter&utm_medium=email&utm_campaign=jan-catalog")
        request.COOKIES[COOKIE_NAME] = first.cookies[COOKIE_NAME].value
        stored = _stored(_run(request))
        assert (stored["first"]["source"], stored["first"]["campaign"]) == ("instagram", "wheel")
        assert (stored["last"]["source"], stored["last"]["campaign"]) == ("newsletter", "jan-catalog")

    def it_writes_nothing_when_the_visit_says_nothing():
        assert COOKIE_NAME not in _run(_request()).cookies

    def it_leaves_an_unchanged_cookie_alone():
        touch = {"source": "instagram", "medium": "", "campaign": "", "site": ""}
        request = _request("/classes/x/?utm_source=instagram")
        request.COOKIES[COOKIE_NAME] = _cookie({"first": touch, "last": touch})
        assert COOKIE_NAME not in _run(request).cookies

    def it_keeps_the_cookies_source_over_a_later_untagged_site_or_a_shared_link_guess():
        touch = {"source": "instagram", "medium": "paid", "campaign": "", "site": ""}
        for request in (_request(referrer="https://www.google.com/"), _request("/classes/my/abc/")):
            request.COOKIES[COOKIE_NAME] = _cookie({"first": touch, "last": touch})
            remember(request)
            assert SESSION_KEY not in request.session

    @pytest.mark.parametrize(
        "value",
        # Fixed ids: a signed value carries a timestamp, so as an id it differs between xdist workers that import
        # this module a second apart, and xdist refuses to run a suite whose workers collected different names.
        [
            pytest.param("garbled", id="garbled"),
            pytest.param(signing.dumps({"first": {}, "last": {}}, salt="another-salt"), id="another-salt"),
            pytest.param(_cookie(["not", "a", "dict"]), id="not-a-dict"),
            pytest.param(_cookie({"last": {"source": 7}}), id="not-a-string"),
            pytest.param(_cookie({"last": "instagram"}), id="touch-not-a-dict"),
        ],
    )
    def it_ignores_a_tampered_or_garbled_cookie(value):
        request = _request("/classes/x/?utm_source=nextdoor")
        request.COOKIES[COOKIE_NAME] = value
        stored = _stored(_run(request))
        assert stored["first"]["source"] == stored["last"]["source"] == "nextdoor"
        registration = SimpleNamespace()
        bare = _request()
        bare.COOKIES[COOKIE_NAME] = value
        stamp_visit_source(bare, registration)
        assert registration.came_from_source == registration.first_source == ""


def describe_click_ids():
    """Meta and Google add a click ID to an ad's link (fbclid, gclid); an untagged boost recorded nothing."""

    def it_reads_an_untagged_meta_click_as_facebook_paid_or_social():
        request = _request("/classes/x/?fbclid=IwAR0abc")
        remember(request)
        assert request.session[SESSION_KEY] == {
            "source": "facebook",
            "medium": "paid_or_social",
            "campaign": "",
            "site": "",
            "click": "meta",
        }

    def it_reads_it_as_instagram_when_instagram_sent_them():
        request = _request("/classes/x/?fbclid=PAZXh0bgNhZW0", referrer="https://l.instagram.com/")
        remember(request)
        assert request.session[SESSION_KEY]["source"] == "instagram"

    def it_reads_a_google_ads_click_as_google_cpc():
        request = _request("/classes/x/?gclid=Cj0KCQ")
        remember(request)
        assert (request.session[SESSION_KEY]["source"], request.session[SESSION_KEY]["medium"]) == ("google", "cpc")
        assert request.session[SESSION_KEY]["click"] == "google"

    def it_lets_the_links_own_tags_win_and_notes_the_click_kind():
        request = _request("/classes/x/?utm_source=instagram&utm_medium=paid&fbclid=IwAR0abc")
        remember(request)
        assert request.session[SESSION_KEY]["source"] == "instagram"
        assert request.session[SESSION_KEY]["medium"] == "paid"
        assert request.session[SESSION_KEY]["click"] == "meta"

    def it_notes_the_click_kind_on_a_first_landing_carried_from_the_website():
        request = _request("/classes/x/?utm_source=website&pl_site=facebook.com&fbclid=IwAR0abc")
        remember(request)
        assert request.session[SESSION_KEY]["site"] == "facebook.com"
        assert request.session[SESSION_KEY]["click"] == "meta"

    def it_never_keeps_the_raw_click_id():
        request = _request("/classes/x/?fbclid=IwAR0-secret-click-id")
        response = VisitSourceMiddleware(lambda r: HttpResponse())(request)
        assert "IwAR0-secret-click-id" not in str(request.session[SESSION_KEY])
        assert "IwAR0-secret-click-id" not in str(_stored(response))


def describe_stamp_visit_source_from_the_cookie():
    def it_falls_back_to_the_cookie_when_the_session_is_fresh():
        first = {"source": "instagram", "medium": "paid", "campaign": "wheel", "site": ""}
        last = {"source": "facebook", "medium": "paid_or_social", "campaign": "", "site": "", "click": "meta"}
        request = _request(method="post")
        request.COOKIES[COOKIE_NAME] = _cookie({"first": first, "last": last})
        registration = SimpleNamespace()
        stamp_visit_source(request, registration)
        assert (registration.came_from_source, registration.came_from_medium, registration.click_id_kind) == (
            "facebook",
            "paid_or_social",
            "meta",
        )
        assert (registration.first_source, registration.first_medium, registration.first_campaign) == (
            "instagram",
            "paid",
            "wheel",
        )

    def it_takes_the_first_touch_from_the_session_when_there_is_no_cookie():
        request = _request("/classes/x/?utm_source=craigslist")
        remember(request)
        registration = SimpleNamespace()
        stamp_visit_source(request, registration)
        assert (registration.first_source, registration.first_site) == ("craigslist", "")
