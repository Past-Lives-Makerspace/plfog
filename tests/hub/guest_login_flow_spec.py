"""BDD spec for the ?next= sign in handoff from a guild page (#1616, once MUST-FIX #2).

Guild pages are members only: a signed out visitor is sent to sign in carrying the page as
``next``, and lands back on that exact guild page after the allauth email-code login, with
the hidden ``next`` wired on both the request-code and confirm-code forms.
"""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, override_settings

from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def describe_guest_login_flow():
    @pytest.fixture(autouse=True)
    def _mail_settings():
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            yield

    def it_sends_a_signed_out_visitor_to_sign_in_carrying_the_guild_page_as_next(client: Client):
        guild = GuildFactory(name="Join Guild")
        response = client.get(f"/guilds/{guild.slug}/")
        assert response.status_code == 302
        assert response["Location"] == f"/accounts/login/?next=/guilds/{guild.slug}/"

    def it_renders_a_hidden_next_on_the_login_form(client: Client):
        guild = GuildFactory(name="Join Guild")
        next_path = f"/guilds/{guild.slug}/"
        page = client.get(f"/accounts/login/?next={next_path}").content.decode()
        assert f'name="next" value="{next_path}"' in page

    def it_carries_next_through_both_steps_back_to_the_guild(client: Client):
        MembershipPlanFactory()
        user = User.objects.create_user(username="guest", email="guest@example.com")
        # The auto-provision signal already staged a primary EmailAddress; replace it
        # with a verified one so login-by-code finds the account.
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(user=user, email="guest@example.com", verified=True, primary=True)
        guild = GuildFactory(name="Join Guild")
        next_path = f"/guilds/{guild.slug}/"

        # Request a login code, carrying next → allauth redirects to the confirm page.
        mail.outbox.clear()
        resp = client.post(
            "/accounts/login/code/",
            {"email": "guest@example.com", "next": next_path},
        )
        assert resp.status_code == 302

        # The confirm page carries the hidden next too (belt-and-suspenders wiring).
        confirm_page = client.get(resp["Location"]).content.decode()
        assert f'name="next" value="{next_path}"' in confirm_page

        # Submit the emailed code with next → land back on the exact guild page.
        code = mail.outbox[-1].body.split("Past Lives Makerspace is:")[1].split()[0]
        done = client.post(
            "/accounts/login/code/confirm/",
            {"code": code, "next": next_path},
        )
        assert done.status_code == 302
        assert done["Location"] == next_path
