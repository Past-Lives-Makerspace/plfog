"""BDD specs for ``billing.StripeAccount`` (#1533): a guild's own Stripe account as a record.

The credentials ``stripe_utils`` builds from it, the linked only default manager, one linked row per
guild, and what a removed account refuses. Linking and removing from the Pricing card are part 2.
Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import pytest
from unittest.mock import patch

import stripe
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from billing import stripe_utils
from billing.models import StripeAccount
from tests.billing.factories import StripeAccountFactory
from tests.membership.factories import CubbyRentalFactory, GuildFactory

pytestmark = pytest.mark.django_db


def describe_StripeAccount():
    def it_builds_the_credentials_stripe_utils_talks_with():
        row = StripeAccountFactory(
            secret_key="sk_live_glass", webhook_secret="whsec_glass", portal_configuration_id="bpc_g"
        )
        account = row.account()
        assert account == stripe_utils.Account(
            key=f"guild:{row.pk}",
            secret_key="sk_live_glass",
            webhook_secret="whsec_glass",
            portal_configuration_id="bpc_g",
            stripe_account_pk=row.pk,
        )
        assert account.is_guild
        assert not stripe_utils.Account(key="platform", secret_key="sk_live_pl").is_guild

    def it_keeps_its_secrets_encrypted_at_rest():
        from django.db import connection

        row = StripeAccountFactory(secret_key="sk_live_hidden", webhook_secret="whsec_hidden")
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT secret_key, webhook_secret FROM {StripeAccount._meta.db_table} WHERE id = %s", [row.pk]
            )
            stored = cursor.fetchone()
        assert "sk_live_hidden" not in stored[0] and "whsec_hidden" not in stored[1]
        assert StripeAccount.objects.get(pk=row.pk).secret_key == "sk_live_hidden"

    def it_hides_a_removed_account_from_objects_but_not_from_all_objects():
        row = StripeAccountFactory(removed_at=timezone.now(), secret_key="", webhook_secret="")
        assert row.is_removed
        assert list(StripeAccount.objects.all()) == []
        assert list(StripeAccount.all_objects.all()) == [row]

    @pytest.mark.parametrize("fields", [{"removed_at": timezone.now()}, {"secret_key": ""}])
    def it_refuses_credentials_once_removed_or_without_a_key(fields):
        row = StripeAccountFactory(**fields)
        with pytest.raises(ImproperlyConfigured, match="removed"):
            row.account()

    def it_allows_one_linked_account_per_guild_and_a_new_one_after_a_removal():
        guild = GuildFactory(name="Glasswright Guild")
        first = StripeAccountFactory(guild=guild)
        with pytest.raises(IntegrityError), transaction.atomic():
            StripeAccountFactory(guild=guild)
        StripeAccount.objects.filter(pk=first.pk).update(removed_at=timezone.now())
        second = StripeAccountFactory(guild=guild)
        assert list(StripeAccount.objects.filter(guild=guild)) == [second]
        assert StripeAccount.all_objects.filter(guild=guild).count() == 2

    def it_names_the_guild_and_the_account():
        row = StripeAccountFactory(guild=GuildFactory(name="Glasswright Guild"), display_name="Glasswright Studio")
        assert str(row) == "Glasswright Guild: Glasswright Studio"
        row.display_name = ""
        row.stripe_account_id = "acct_glass"
        assert str(row) == "Glasswright Guild: acct_glass"


_VERIFIED = {"stripe_account_id": "acct_kiln", "display_name": "Kiln Studio", "charges_enabled": True, "country": "US"}


def describe_link():
    @patch("billing.stripe_utils.create_portal_configuration", return_value="bpc_kiln")
    @patch("billing.stripe_utils.verify_platform_credentials", return_value=_VERIFIED)
    def it_verifies_the_key_makes_the_portal_configuration_and_saves(mock_verify, mock_portal):
        guild = GuildFactory(name="Kilnhollow Guild")
        row = StripeAccount.link(guild, secret_key="sk_live_kiln", webhook_secret="whsec_kiln")
        assert (row.guild, row.stripe_account_id, row.display_name, row.portal_configuration_id) == (
            guild,
            "acct_kiln",
            "Kiln Studio",
            "bpc_kiln",
        )
        assert (row.secret_key, row.webhook_secret) == ("sk_live_kiln", "whsec_kiln")
        mock_verify.assert_called_once_with("sk_live_kiln")
        assert mock_portal.call_args.kwargs["account"].secret_key == "sk_live_kiln"

    @patch("billing.stripe_utils.verify_platform_credentials")
    def it_refuses_a_test_key_and_a_second_account_before_asking_stripe(mock_verify):
        guild = GuildFactory(name="Kilnhollow Guild")
        with pytest.raises(ValidationError, match="sk_live_"):
            StripeAccount.link(guild, secret_key="sk_test_kiln", webhook_secret="whsec_kiln")
        StripeAccountFactory(guild=guild)
        with pytest.raises(ValidationError, match="already has a linked Stripe account"):
            StripeAccount.link(guild, secret_key="sk_live_kiln", webhook_secret="whsec_kiln")
        mock_verify.assert_not_called()

    @patch("billing.stripe_utils.create_portal_configuration")
    @patch(
        "billing.stripe_utils.verify_platform_credentials",
        side_effect=stripe.AuthenticationError("bad key"),
    )
    def it_saves_nothing_when_stripe_rejects_the_key(mock_verify, mock_portal):
        with pytest.raises(ValidationError, match="Stripe rejected this key"):
            StripeAccount.link(GuildFactory(), secret_key="sk_live_bad", webhook_secret="whsec_kiln")
        mock_portal.assert_not_called()
        assert not StripeAccount.all_objects.exists()


def describe_remove():
    def it_blanks_the_secrets_keeps_the_row_and_points_new_rentals_back_at_past_lives():
        row = StripeAccountFactory()
        guild = row.guild
        guild.cubby_charge_account = guild.CubbyChargeAccount.GUILD
        guild.save(update_fields=["cubby_charge_account"])
        CubbyRentalFactory(stripe_account=row, status="ended")
        assert not row.has_live_rentals
        row.remove()
        row.remove()  # a second remove changes nothing more
        assert (row.secret_key, row.webhook_secret, row.is_removed) == ("", "", True)
        guild.refresh_from_db()
        assert guild.cubby_charge_account == guild.CubbyChargeAccount.PAST_LIVES
        assert guild.linked_stripe_account() is None

    def it_is_refused_while_a_rental_still_bills_on_it():
        row = StripeAccountFactory()
        CubbyRentalFactory(stripe_account=row)
        assert row.has_live_rentals
        with pytest.raises(ValidationError, match="Rentals still bill on this account"):
            row.remove()
        row.refresh_from_db()
        assert not row.is_removed and row.secret_key
