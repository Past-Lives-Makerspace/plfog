"""BDD spec for Guild.classes_link — the virtual "[Guild] Classes" link.

The link is computed (never a stored GuildLink): its label reflects the current name and
its URL points at the public class catalog pre-filtered to this guild via ?guild=<slug>,
always root-relative: the guild page renders only on the members host (#1616).
"""

from __future__ import annotations

import pytest

from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db


def describe_Guild_classes_link():
    def it_labels_the_link_with_the_guild_name_plus_classes():
        guild = GuildFactory(name="Ceramics")
        assert guild.classes_link().label == "Ceramics Classes"

    def it_builds_a_root_relative_url():
        guild = GuildFactory(name="Woodshop", slug="woodshop")
        assert guild.classes_link().url == "/classes/?guild=woodshop"

    def it_reflects_a_renamed_guild():
        guild = GuildFactory(name="Old Name")
        assert guild.classes_link().label == "Old Name Classes"
        guild.name = "New Name"
        # Recomputed each call — no stored copy to drift.
        assert guild.classes_link().label == "New Name Classes"
