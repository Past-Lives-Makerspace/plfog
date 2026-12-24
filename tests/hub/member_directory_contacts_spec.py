"""Member directory: labeled contacts render only when flagged for the directory."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import Client
from django.urls import reverse

from membership.models import Member
from tests.membership.factories import MemberContactFactory, MemberFactory, MembershipPlanFactory


def _login(client: Client) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username="viewer", password="pw")
    member = user.member
    member.show_in_directory = True
    member.save(update_fields=["show_in_directory"])
    client.login(username="viewer", password="pw")
    return member


@pytest.mark.django_db
def describe_member_directory_contacts():
    def it_shows_a_contact_flagged_for_the_directory(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Connie Contact")
        MemberContactFactory(member=member, label="Instagram", value="@connie_makes", show_in_directory=True)

        resp = client.get(reverse("hub_member_directory"))
        content = resp.content.decode()

        assert "Instagram" in content
        assert "@connie_makes" in content

    def it_links_a_url_contact(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Wanda Web")
        MemberContactFactory(member=member, label="Website", value="https://wanda.example", show_in_directory=True)

        resp = client.get(reverse("hub_member_directory"))

        assert b'href="https://wanda.example"' in resp.content

    def it_renders_a_social_contact_with_its_platform_icon(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Sonia Social")
        MemberContactFactory(member=member, label="Instagram", value="https://instagram.example/sonia", kind="social")

        resp = client.get(reverse("hub_member_directory"))
        content = resp.content.decode()

        assert "pl-social-icon" in content
        assert 'href="https://instagram.example/sonia"' in content

    def it_renders_a_website_contact_in_the_website_group_with_the_link_icon(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Webb Site")
        MemberContactFactory(member=member, label="Portfolio", value="https://webb.example", kind="website")

        resp = client.get(reverse("hub_member_directory"))
        content = resp.content.decode()

        assert "pl-social-icon" in content
        assert 'href="https://webb.example"' in content

    def it_renders_an_other_contact_in_the_legacy_plain_style(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Otto Other")
        MemberContactFactory(member=member, label="Signal", value="@otto_signal", kind="other")

        resp = client.get(reverse("hub_member_directory"))
        content = resp.content.decode()

        assert "Signal" in content
        assert "@otto_signal" in content
        assert "pl-social-icon" not in content

    def it_links_an_instagram_handle_to_the_profile(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Dixie Junius")
        MemberContactFactory(member=member, label="Instagram", value="@Dixie_Junius_Art", kind="social")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert (
            '<a href="https://instagram.com/Dixie_Junius_Art" target="_blank" rel="noopener">@Dixie_Junius_Art</a>'
            in content
        )

    def it_shows_the_instagram_icon_for_an_ig_label(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Iggy Label")
        MemberContactFactory(member=member, label="IG", value="@iggy", kind="social")

        content = client.get(reverse("hub_member_directory")).content.decode()

        # The Instagram glyph is the only one with a 20x20 rounded rect.
        assert '<rect x="2" y="2" width="20" height="20" rx="5"/>' in content
        assert 'href="https://instagram.com/iggy"' in content

    def it_shows_a_friend_code_as_text_beside_the_nintendo_icon_and_name(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Gail Gamer")
        MemberContactFactory(member=member, label="switch", value="SW-1234-5678-9012", kind="social")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert (
            render_to_string("components/social_icon.html", {"platform": "nintendo", "name": "Nintendo"}).strip()
            in content
        )
        assert content.count('<span class="pl-social-name">Nintendo</span>') == 1
        assert "<span>SW-1234-5678-9012</span>" in content

    def it_prints_no_name_beside_an_instagram_icon(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Ina Gram")
        MemberContactFactory(member=member, label="Instagram", value="@ina", kind="social")

        assert "pl-social-name" not in client.get(reverse("hub_member_directory")).content.decode()

    def it_shows_the_platform_icon_on_a_website_contact_labelled_instagram(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Wendy Website")
        MemberContactFactory(member=member, label="Instagram", value="@wendy", kind="website")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert '<rect x="2" y="2" width="20" height="20" rx="5"/>' in content
        assert 'href="https://instagram.com/wendy"' in content

    def it_links_a_bare_domain_and_a_phone_contact(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Bare Domain")
        MemberContactFactory(member=member, label="Website", value="dixiejunius.com", kind="website")
        MemberContactFactory(member=member, label="Office phone", value="503.555.0123", kind="other")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert 'href="https://dixiejunius.com"' in content
        assert '<a href="tel:5035550123">503.555.0123</a>' in content

    def it_hides_a_contact_not_flagged_for_the_directory(client: Client):
        _login(client)
        member = MemberFactory(show_in_directory=True, full_legal_name="Hank Hidden")
        MemberContactFactory(member=member, label="PrivateSignal", value="hidden-value", show_in_directory=False)

        resp = client.get(reverse("hub_member_directory"))
        content = resp.content.decode()

        assert "PrivateSignal" not in content
        assert "hidden-value" not in content


@pytest.mark.django_db
def describe_the_phone_number():
    """A visible phone is a tel: link a phone taps to dial; the typed number stays as the text."""

    def it_links_the_digits_of_a_visible_phone(client: Client):
        _login(client)
        MemberFactory(show_in_directory=True, full_legal_name="Pat Phone", phone="(503) 555 0199")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert '<a href="tel:5035550199">(503) 555 0199</a>' in content

    def it_keeps_a_leading_plus_for_a_country_code(client: Client):
        _login(client)
        MemberFactory(show_in_directory=True, full_legal_name="Ingrid Intl", phone="+1 503.555.0199")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert '<a href="tel:+15035550199">+1 503.555.0199</a>' in content

    def it_shows_a_number_with_no_digits_as_plain_text(client: Client):
        _login(client)
        MemberFactory(show_in_directory=True, full_legal_name="Ask Me", phone="ask at the desk")

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert "<span>ask at the desk</span>" in content
        assert 'href="tel:' not in content

    def it_links_nothing_when_the_phone_is_hidden(client: Client):
        _login(client)
        MemberFactory(
            show_in_directory=True,
            full_legal_name="Hidden Hal",
            phone="(503) 555 0199",
            directory_visibility={"phone": False},
        )

        content = client.get(reverse("hub_member_directory")).content.decode()

        assert 'href="tel:' not in content
        assert "555 0199" not in content


def describe_social_icon_component():
    @pytest.mark.parametrize("platform", ["twitch", "battlenet", "xbox", "playstation", "steam", "nintendo"])
    def it_draws_a_gaming_platform_with_its_own_glyph(platform: str):
        icon = render_to_string("components/social_icon.html", {"platform": platform})
        assert icon.count("<svg") == 1
        assert icon != render_to_string("components/social_icon.html", {"platform": "link"})
