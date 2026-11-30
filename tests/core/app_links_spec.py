"""BDD specs for Android App Links and iOS Universal Links (#1242)."""

import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client, override_settings
from django.urls import reverse

from core import app_links

MEMBER_HOST = "members.pastlives.space"
PLAY_KEY = ":".join(["AB"] * 32)
UPLOAD_KEY = ":".join(["0F"] * 32)
LINK_TARGET_JAVA = Path(settings.BASE_DIR) / "mobile/android/app/src/main/java/app/pastlives/hub/LinkTarget.java"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _members_host() -> Iterator[None]:
    with override_settings(ALLOWED_HOSTS=[MEMBER_HOST, "testserver"], MEMBER_HOST=MEMBER_HOST):
        yield


def _get(client: Client, name: str):
    return client.get(reverse(name), HTTP_HOST=MEMBER_HOST, secure=True)


def describe_assetlinks_json():
    @override_settings(ANDROID_APP_LINK_SHA256="")
    def it_serves_an_empty_list_while_no_fingerprint_is_set(client: Client):
        response = _get(client, "assetlinks_json")

        assert response.status_code == 200
        assert json.loads(response.content) == []

    @override_settings(ANDROID_APP_LINK_SHA256=f" {PLAY_KEY.lower()} , {UPLOAD_KEY},")
    def it_names_the_package_and_every_fingerprint_upper_cased(client: Client):
        response = _get(client, "assetlinks_json")

        assert json.loads(response.content) == [
            {
                "relation": ["delegate_permission/common.handle_all_urls"],
                "target": {
                    "namespace": "android_app",
                    "package_name": "app.pastlives.hub",
                    "sha256_cert_fingerprints": [PLAY_KEY, UPLOAD_KEY],
                },
            }
        ]

    @override_settings(ANDROID_APP_LINK_SHA256=f"AB:CD,{PLAY_KEY}")
    def it_leaves_out_a_malformed_fingerprint_and_logs_it(client: Client, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.ERROR, logger="core.app_links"):
            response = _get(client, "assetlinks_json")

        assert json.loads(response.content)[0]["target"]["sha256_cert_fingerprints"] == [PLAY_KEY]
        assert "'AB:CD' is not a SHA-256 fingerprint" in caplog.text

    @override_settings(ANDROID_APP_LINK_SHA256="not-a-key")
    def it_serves_an_empty_list_when_no_entry_is_well_formed(client: Client):
        assert json.loads(_get(client, "assetlinks_json").content) == []

    def it_is_json_at_the_exact_path_with_no_login_and_no_redirect(client: Client):
        response = client.get("/.well-known/assetlinks.json", HTTP_HOST=MEMBER_HOST, secure=True)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json"

    def it_answers_head_and_refuses_post(client: Client):
        assert client.head(reverse("assetlinks_json"), HTTP_HOST=MEMBER_HOST, secure=True).status_code == 200
        assert client.post(reverse("assetlinks_json"), HTTP_HOST=MEMBER_HOST, secure=True).status_code == 405


def describe_apple_app_site_association():
    def it_is_json_at_the_extensionless_path_with_no_login_and_no_redirect(client: Client):
        response = client.get("/.well-known/apple-app-site-association", HTTP_HOST=MEMBER_HOST, secure=True)

        assert response.status_code == 200
        assert response["Content-Type"] == "application/json"

    def it_gives_the_app_every_path_but_the_excluded_ones(client: Client):
        details = json.loads(_get(client, "apple_app_site_association").content)["applinks"]["details"]

        assert len(details) == 1
        assert details[0]["appIDs"] == ["75P94ZF85M.app.pastlives.hub"]
        components = details[0]["components"]
        # Apple reads components in order and the first match decides, so the catch all goes last.
        assert components[-1] == {"/": "*"}
        assert components[:-1] == [{"/": pattern, "exclude": True} for pattern in app_links.EXCLUDED_PATHS]


def describe_is_excluded():
    @pytest.mark.parametrize(
        ("name", "kwargs"),
        [
            ("account_login", {}),
            ("account_request_login_code", {}),
            ("relay_issue", {}),
            ("relay_accept", {}),
            ("oauth2_provider:authorize", {}),
            ("hub_discord_connect", {}),
            ("hub_discord_callback", {}),
            ("hub_discord_link_callback", {}),
            ("discord_interactions", {}),
            ("tours:google_connect", {}),
            ("tours:google_callback", {}),
            ("billing_stripe_webhook", {}),
            ("billing_payouts_return", {}),
            ("hub_cubby_checkout_return", {"token": "t"}),
            ("hub_cubby_checkout_cancelled", {"token": "t"}),
            ("hub_orientation_checkout_return", {"token": "t"}),
            ("hub_orientation_checkout_cancelled", {"token": "t"}),
            ("hub_orientation_bill_return", {"token": "t"}),
            ("hub_orientation_bill_checkout_cancelled", {"token": "t"}),
            ("hub_late_fee_return", {"token": "t"}),
            ("hub_late_fee_checkout_cancelled", {"token": "t"}),
            ("hub_equipment_checkout_return", {"slug": "kiln", "token": "t"}),
            ("hub_equipment_checkout_cancelled", {"slug": "kiln", "token": "t"}),
            ("classes:register_success", {"class_slug": "wheel", "pk": 1}),
            ("classes:register_cancelled", {"class_slug": "wheel", "pk": 1}),
            ("classes:register_success_old", {"slug": "wheel"}),
            ("classes:register_cancelled_old", {"slug": "wheel"}),
            ("assetlinks_json", {}),
        ],
    )
    def it_keeps_routes_that_must_finish_in_their_browser_out_of_the_app(name: str, kwargs: dict[str, object]):
        assert app_links.is_excluded(reverse(name, kwargs=kwargs))

    @pytest.mark.parametrize(
        "path", ["/", "/home/", "/guilds/13/donate-flyer/", "/classes/wheel/", "/classes/wheel/register/1/"]
    )
    def it_opens_member_pages_in_the_app(path: str):
        assert not app_links.is_excluded(path)


def describe_android_copy_of_the_exclusions():
    def it_matches_the_list_the_association_file_serves():
        source = LINK_TARGET_JAVA.read_text()
        block = re.search(r"EXCLUDED_PATHS = \{(.*?)\};", source, re.DOTALL)

        assert block is not None
        assert tuple(re.findall(r'"([^"]*)"', block.group(1))) == app_links.EXCLUDED_PATHS
