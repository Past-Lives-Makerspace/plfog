"""Secret link tokens never reach Google Analytics (bugs: class registration tokens were sent to GA).

A token in a URL is a key: ``/classes/my/<token>/`` cancels a seat, ``/tour/b/<token>/`` moves a
tour. The GA snippet sends every page's address to Google, so each such route must be redacted
before it is sent. The redaction list is built from the URL routes themselves
(``core.analytics.ga_token_path_patterns``), so a new route with a token is covered the day it
lands, and this spec fails if one is neither redacted nor named public with a reason.
"""

from __future__ import annotations

import json
import re

import pytest
from django.test import Client

from core.analytics import GA_PUBLIC_TOKEN_ROUTES, GA_SECRET_QUERY_PARAMS, ga_token_path_patterns, token_routes
from core.models import SiteConfiguration


def _redact(path: str) -> str:
    """What the browser does with the patterns: the same regex, the same replacement."""
    for source in ga_token_path_patterns():
        path = re.sub(source, r"\1redacted", path, count=1)
    return path


def describe_ga_token_path_patterns():
    @pytest.mark.parametrize(
        ("path", "sent"),
        [
            ("/classes/my/k3y/", "/classes/my/redacted/"),
            ("/classes/my/k3y/pay/", "/classes/my/redacted/pay/"),
            ("/classes/my/k3y/cancel/", "/classes/my/redacted/cancel/"),
            ("/classes/stop-emails/k3y/", "/classes/stop-emails/redacted/"),
            ("/classes/share/k3y/", "/classes/share/redacted/"),
            ("/classes/review/k3y/preview/", "/classes/review/redacted/preview/"),
            ("/classes/gift-certificates/paid/k3y/", "/classes/gift-certificates/paid/redacted/"),
            ("/tour/b/k3y/reschedule/", "/tour/b/redacted/reschedule/"),
            ("/polls/ask/link/k3y/", "/polls/ask/link/redacted/"),
            ("/orientation/act/k3y/", "/orientation/act/redacted/"),
            ("/late-fees/return/k3y/", "/late-fees/return/redacted/"),
            ("/cubbies/checkout/k3y/cancelled/", "/cubbies/checkout/redacted/cancelled/"),
            ("/equipment/kiln/checkout/k3y/", "/equipment/kiln/checkout/redacted/"),
            ("/orientation/checkout/return/k3y/", "/orientation/checkout/return/redacted/"),
            ("/accounts/confirm-email/k3y/", "/accounts/confirm-email/redacted/"),
            ("/accounts/password/reset/key/1a-k3y/", "/accounts/password/reset/key/redacted/"),
        ],
    )
    def it_redacts_every_secret_link(path, sent):
        assert _redact(path) == sent

    @pytest.mark.parametrize("path", ["/classes/", "/classes/my-account/", "/p/piece1/", "/m/abc/"])
    def it_leaves_other_pages_alone(path):
        assert _redact(path) == path

    def it_covers_every_route_with_a_token_unless_it_is_named_public():
        for route in token_routes():
            if route in GA_PUBLIC_TOKEN_ROUTES:
                continue
            sample = "/" + route.replace("^", "").replace("$", "")
            # A secret parameter becomes "s3cret", any other one "x"; regex groups are allauth's routes.
            fill = lambda m: "s3cret" if m.group(1) in ("token", "code", "key") else "x"  # noqa: E731
            sample = re.sub(r"\(\?P<(\w+)>[^)]*\)", fill, sample)
            sample = re.sub(r"<(?:\w+:)?(\w+)>", fill, sample)
            assert "s3cret" not in _redact(sample), f"{route} sends its token to Google Analytics"

    def it_names_no_public_route_that_no_longer_exists():
        assert set(GA_PUBLIC_TOKEN_ROUTES) <= set(token_routes())


def describe_the_google_analytics_snippet():
    @pytest.fixture
    def page(db):
        config = SiteConfiguration.load()
        config.google_analytics_measurement_id = "G-TOKENS1"
        config.save()
        return Client().get("/accounts/login/").content.decode()

    def it_hands_the_browser_the_redaction_patterns(page):
        found = re.search(r'<script id="pl-ga-token-paths" type="application/json">(.*?)</script>', page)
        assert found is not None
        assert json.loads(found.group(1)) == ga_token_path_patterns()

    def it_strips_the_query_parameters_that_carry_a_token(page):
        assert {"reg", "waitlist_token", "session_id"} <= set(GA_SECRET_QUERY_PARAMS)
        assert f"var plSecretParams = {json.dumps(list(GA_SECRET_QUERY_PARAMS))};" in page
