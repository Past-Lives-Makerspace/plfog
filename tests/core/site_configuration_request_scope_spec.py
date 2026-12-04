"""SiteConfiguration is read at most once per request, and a write in the request is seen by later reads (#1436)."""

from __future__ import annotations

import threading

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import SiteConfiguration, site_configuration_request_scope
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db


def _reads(captured: CaptureQueriesContext) -> int:
    """Queries that read the settings row itself (not a subquery that names its table)."""
    return sum(query["sql"].startswith('SELECT "core_siteconfiguration"') for query in captured.captured_queries)


def _member_client() -> Client:
    member = MemberFactory()
    provision_user_for_member(member)
    member.refresh_from_db()
    client = Client()
    client.force_login(member.user)
    return client


def describe_on_hub_home():
    def it_reads_the_settings_row_once():
        SiteConfiguration.load()
        client = _member_client()
        client.get(reverse("hub_home"))

        with CaptureQueriesContext(connection) as captured:
            response = client.get(reverse("hub_home"))

        assert response.status_code == 200
        assert _reads(captured) == 1

    def it_sees_a_change_made_between_two_requests_in_one_spec():
        client = _member_client()
        config = SiteConfiguration.load()
        config.registration_mode = SiteConfiguration.RegistrationMode.OPEN
        config.save()
        assert client.get(reverse("hub_home")).context["registration_is_open"] is True
        config.registration_mode = SiteConfiguration.RegistrationMode.INVITE_ONLY
        config.save()

        response = client.get(reverse("hub_home"))

        assert response.context["registration_is_open"] is False


def describe_inside_a_request_scope():
    def it_reads_once_and_hands_each_caller_its_own_copy():
        SiteConfiguration.load()
        with site_configuration_request_scope(), CaptureQueriesContext(connection) as captured:
            first = SiteConfiguration.load()
            second = SiteConfiguration.load()

        assert _reads(captured) == 1
        assert first is not second
        assert first.pk == second.pk == 1

    def it_keeps_an_unsaved_change_to_the_caller():
        with site_configuration_request_scope():
            config = SiteConfiguration.load()
            config.door_code = "9999"

            assert SiteConfiguration.load().door_code != "9999"

    def it_sees_a_save_made_earlier_in_the_request():
        with site_configuration_request_scope():
            config = SiteConfiguration.load()
            config.door_code = "4321"
            config.save()

            assert SiteConfiguration.load().door_code == "4321"

    def it_sees_a_bulk_update_made_earlier_in_the_request():
        with site_configuration_request_scope():
            SiteConfiguration.load()
            SiteConfiguration.objects.filter(pk=1).update(door_code="8765")

            assert SiteConfiguration.load().door_code == "8765"

    def it_reads_the_database_again_once_the_scope_closes():
        with site_configuration_request_scope():
            SiteConfiguration.load()
        SiteConfiguration.objects.filter(pk=1).update(door_code="1357")

        with CaptureQueriesContext(connection) as captured:
            assert SiteConfiguration.load().door_code == "1357"
            SiteConfiguration.load()

        assert _reads(captured) == 2


def describe_outside_a_request():
    def it_reads_the_database_every_time_for_tasks_and_commands():
        SiteConfiguration.load()

        with CaptureQueriesContext(connection) as captured:
            SiteConfiguration.load()
            SiteConfiguration.load()

        assert _reads(captured) == 2

    def it_never_shares_a_request_copy_with_another_thread():
        seen: list[dict[str, object] | None] = []

        def other_thread() -> None:
            from core.models import _REQUEST_SITE_CONFIGURATION

            seen.append(_REQUEST_SITE_CONFIGURATION.get())

        with site_configuration_request_scope():
            SiteConfiguration.load()
            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join()

        assert seen == [None]
