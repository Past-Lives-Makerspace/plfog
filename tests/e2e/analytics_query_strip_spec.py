"""End-to-end: search text never reaches Google Analytics, in a real browser.

``?q=`` carries free text on the admin changelist, the member directory, and the class
catalog, and that text is routinely a member's name or email address. The stripping runs
client-side (hx-boost builds URLs in the browser, so a server-rendered flag would only
protect the first page of a session), which means only a browser can prove it works.

These specs read ``window.dataLayer`` directly. The inline snippet queues its arguments
there synchronously, so the assertions hold whether or not gtag.js itself loads — which
matters, since the harness has no outbound network to Google. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from urllib.parse import urlparse

from django.urls import reverse

from core.models import SiteConfiguration

SEARCH_TERM = "member.private@example.com"


def _configure_ga() -> None:
    config = SiteConfiguration.load()
    config.google_analytics_measurement_id = "G-E2ESTRIP1"
    config.save()


def _page_locations(page) -> list[str]:
    """Every page_location queued into dataLayer, from config calls and page_view events."""
    return page.evaluate(
        """() => (window.dataLayer || [])
              .map(a => Array.from(a))
              .map(a => a.find(x => x && typeof x === 'object' && 'page_location' in x))
              .filter(Boolean)
              .map(o => o.page_location)"""
    )


def describe_analytics_query_stripping():
    def it_drops_the_search_term_from_the_catalog_page_location(live_server, page, settings):
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        _configure_ga()

        page.goto(f"{live_server.url}{reverse('classes:public_list')}?q={SEARCH_TERM}")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        for location in locations:
            assert SEARCH_TERM not in location
            assert "?" not in location

    def it_keeps_utm_campaign_parameters_intact(live_server, page, settings):
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        _configure_ga()

        page.goto(f"{live_server.url}{reverse('classes:public_list')}?utm_source=discord&utm_medium=post")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        # Campaign attribution must survive; only personal data is stripped.
        assert any("utm_source=discord" in location for location in locations)

    def it_drops_the_prefilled_email_from_the_login_code_page(live_server, page, settings):
        # FOG emails members a link to /accounts/login/code/?email=<their address>, and
        # invitees /accounts/signup/?email=<theirs>. Both pages render GA.
        _configure_ga()

        page.goto(f"{live_server.url}/accounts/login/code/?email={SEARCH_TERM}")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        for location in locations:
            assert SEARCH_TERM not in location

    def it_strips_only_the_personal_parameter_and_keeps_the_rest(live_server, page, settings):
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        _configure_ga()

        page.goto(f"{live_server.url}{reverse('classes:public_list')}?q={SEARCH_TERM}&utm_source=discord")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        # The search term goes, the campaign parameter stays. Dropping the whole query
        # string here would silently break attribution on any campaign link with a search.
        assert all(SEARCH_TERM not in location for location in locations)
        assert any("utm_source=discord" in location for location in locations)


def describe_registration_tokens():
    """A registration's self-serve token is a key to the seat: it must never reach GA."""

    def _registration():
        from classes.factories import ClassOfferingFactory, RegistrationFactory
        from classes.models import ClassOffering

        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        return RegistrationFactory(class_offering=offering, member=None)

    def it_redacts_the_token_in_the_my_registration_path(live_server, page, settings):
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        _configure_ga()
        token = _registration().self_serve_token

        page.goto(f"{live_server.url}{reverse('classes:my_registration', args=[token])}")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        assert all(token not in location for location in locations)
        assert any("/classes/my/redacted/" in location for location in locations)

    def it_strips_the_reg_parameter_from_the_class_page(live_server, page, settings):
        settings.PUBLIC_HOSTS = [urlparse(live_server.url).hostname]
        _configure_ga()
        token = _registration().self_serve_token

        page.goto(f"{live_server.url}{reverse('classes:public_list')}?reg={token}&utm_source=email")

        locations = _page_locations(page)
        assert locations, "expected at least one page_location queued into dataLayer"
        assert all(token not in location for location in locations)
        assert any("utm_source=email" in location for location in locations)
