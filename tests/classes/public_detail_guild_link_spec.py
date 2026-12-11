"""BDD specs for the guild card on the public class detail page.

Guild pages are members only (#1616), so the class page keeps its "Supported by" card but
links to no guild page, on any host.
"""

from __future__ import annotations

import pytest
from django.test import Client, override_settings

from classes.factories import CategoryFactory, ClassOfferingFactory
from classes.models import ClassOffering
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

ON_CLASS_SITE = dict(
    ALLOWED_HOSTS=["classes.pastlives.space", "testserver"],
    PUBLIC_HOSTS=["classes.pastlives.space"],
)


def describe_guild_card():
    @override_settings(**ON_CLASS_SITE)
    def it_names_the_guild_and_links_to_no_guild_page(client: Client):
        guild = GuildFactory(name="Glass Guild", slug="glass-guild")
        offering = ClassOfferingFactory(
            category=CategoryFactory(name="Glass", guild=guild), status=ClassOffering.Status.PUBLISHED
        )

        response = client.get(f"/classes/{offering.slug}/", HTTP_HOST="classes.pastlives.space")

        assert response.status_code == 200
        body = response.content.decode()
        assert "Supported by the Glass Guild" in body
        assert "cp-detail__guild-link" not in body
        assert "About Our Guilds" not in body
        assert "guilds.pastlives.space" not in body
        assert "/guilds/glass-guild/" not in body
