"""core.visit_source: where a visitor to the class pages came from, kept for their registration (Morlock, 2026-12-08)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory

from core.visit_source import SESSION_KEY, VisitSourceMiddleware, remember, stamp_visit_source


def _request(path: str = "/classes/picture-framing/", referrer: str = "", method: str = "get"):
    extra = {"HTTP_REFERER": referrer} if referrer else {}
    request = getattr(RequestFactory(), method)(path, **extra)
    SessionMiddleware(lambda r: HttpResponse()).process_request(request)
    return request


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
        }
