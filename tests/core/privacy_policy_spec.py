"""BDD specs for the public privacy policy page."""

import re

import pytest
from django.test import Client
from django.urls import reverse


@pytest.mark.django_db
def describe_privacy_policy():
    def it_is_reachable_without_login(client: Client):
        response = client.get(reverse("privacy_policy"))

        assert response.status_code == 200

    def it_renders_the_policy_template(client: Client):
        response = client.get(reverse("privacy_policy"))

        assert "core/privacy_policy.html" in [t.name for t in response.templates]

    def it_shows_the_contact_email(client: Client):
        response = client.get(reverse("privacy_policy"))

        assert b"info@pastlives.space" in response.content

    def it_discloses_the_third_party_processors(client: Client):
        response = client.get(reverse("privacy_policy"))

        for needle in (b"Stripe", b"Mailchimp", b"Google Analytics", b"Discord"):
            assert needle in response.content

    def it_states_the_google_limited_use_terms_google_verification_requires(client: Client):
        response = client.get(reverse("privacy_policy"))

        assert b"Google Calendar for Tour Guides" in response.content
        assert b"https://developers.google.com/terms/api-services-user-data-policy" in response.content
        assert b"including the Limited Use requirements" in response.content

    def it_rejects_non_get_methods(client: Client):
        response = client.post(reverse("privacy_policy"))

        assert response.status_code == 405

    def describe_advertising():
        def it_has_its_own_section(client: Client):
            body = client.get(reverse("privacy_policy")).content.decode()

            assert '<h2 id="advertising">Advertising</h2>' in body

        def it_says_contact_details_are_shared_only_in_hashed_form(client: Client):
            body = client.get(reverse("privacy_policy")).content.decode()

            assert (
                "We may share the email address, name and ZIP code you gave us with these platforms "
                "in hashed (scrambled) form."
            ) in body
            assert "Meta says it deletes the hashed data after matching." in body

        def it_says_phone_numbers_and_payment_details_are_not_shared(client: Client):
            body = client.get(reverse("privacy_policy")).content.decode()

            assert "We do not share your phone number or payment details for advertising." in body

        def it_names_the_address_to_opt_out_at(client: Client):
            body = client.get(reverse("privacy_policy")).content.decode()

            assert 'email <a href="mailto:info@pastlives.space">info@pastlives.space</a> and we will exclude it' in body

        def it_links_metas_policy_and_the_industry_opt_out(client: Client):
            body = client.get(reverse("privacy_policy")).content.decode()

            assert '<a href="https://www.facebook.com/privacy/policy">Meta\'s Privacy Policy</a>' in body
            assert '<a href="https://optout.aboutads.info">optout.aboutads.info</a>' in body

    def it_says_sharing_includes_advertising_platforms(client: Client):
        html = client.get(reverse("privacy_policy")).content.decode()
        text = " ".join(re.sub(r"<[^>]+>", "", html).split())

        assert (
            "We share it only with the service providers that help us run the app, and with advertising "
            "platforms as described under Advertising, and only as needed:"
        ) in text

    def it_points_the_meta_provider_entry_at_the_advertising_section(client: Client):
        body = client.get(reverse("privacy_policy")).content.decode()

        assert '<a href="#advertising">Advertising</a>' in body
        assert "with no names, emails or phone numbers" not in body
