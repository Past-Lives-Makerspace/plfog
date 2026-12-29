from __future__ import annotations

from datetime import date
from decimal import Decimal

import factory
from django.contrib.auth import get_user_model

from billing.models import (
    BillingSettings,
    Fine,
    LateCancellationFee,
    PaymentRefund,
    Product,
    ProductRevenueSplit,
    StripeAccount,
    Tab,
    TabCharge,
    TabEntry,
    TabEntrySplit,
)
from tests.membership.factories import (
    EquipmentReservationFactory,
    GuildFactory,
    MemberFactory,
    OrientationBookingFactory,
)

User = get_user_model()


class UserFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = User

    username = factory.Sequence(lambda n: f"user{n}")
    email = factory.LazyAttribute(lambda o: f"{o.username}@example.com")


class BillingSettingsFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = BillingSettings
        django_get_or_create = ("pk",)

    pk = 1
    charge_frequency = BillingSettings.ChargeFrequency.MONTHLY
    default_tab_limit = Decimal("200.00")
    default_admin_percent = Decimal("20.00")


class ProductFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Product
        # ``with_default_splits`` only creates related rows; it never mutates the
        # Product, so factory-boy's extraneous post-hook save is not needed.
        skip_postgeneration_save = True

    name = factory.Sequence(lambda n: f"Product {n}")
    price = Decimal("10.00")
    guild = factory.SubFactory(GuildFactory)

    @factory.post_generation
    def with_default_splits(self, create, extracted, **kwargs):
        """Auto-attach 20% Admin / 80% owning-guild splits unless caller opts out."""
        if not create:
            return
        if extracted is False:
            return  # caller passed `with_default_splits=False`
        if self.splits.exists():
            return  # caller already added splits manually
        ProductRevenueSplit.objects.create(
            product=self,
            recipient_type=ProductRevenueSplit.RecipientType.ADMIN,
            guild=None,
            percent=Decimal("20"),
        )
        ProductRevenueSplit.objects.create(
            product=self,
            recipient_type=ProductRevenueSplit.RecipientType.GUILD,
            guild=self.guild,
            percent=Decimal("80"),
        )


class ProductRevenueSplitFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ProductRevenueSplit

    product = factory.SubFactory(ProductFactory, with_default_splits=False)
    recipient_type = ProductRevenueSplit.RecipientType.GUILD
    guild = factory.SubFactory(GuildFactory)
    percent = Decimal("100")


class TabFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Tab

    member = factory.SubFactory(MemberFactory)
    stripe_payment_method_id = "pm_test_1234"
    payment_method_last4 = "4242"
    payment_method_brand = "visa"


class TabEntryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TabEntry

    tab = factory.SubFactory(TabFactory)
    product = None
    description = factory.Faker("sentence", nb_words=4)
    amount = Decimal("25.00")
    entry_type = TabEntry.EntryType.MANUAL


class TabEntrySplitFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TabEntrySplit

    entry = factory.SubFactory(TabEntryFactory)
    recipient_type = TabEntrySplit.RecipientType.GUILD
    guild = factory.SubFactory(GuildFactory)
    percent = Decimal("100")
    amount = Decimal("10.00")


class TabChargeFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = TabCharge

    tab = factory.SubFactory(TabFactory)
    amount = Decimal("100.00")
    status = TabCharge.Status.PENDING


class PaymentRefundFactory(factory.django.DjangoModelFactory):
    """A refund ledger row, defaulting to the registration side (per the engine contract)."""

    class Meta:
        model = PaymentRefund

    registration = factory.SubFactory("classes.factories.RegistrationFactory")
    stripe_refund_id = factory.Sequence(lambda n: f"re_test_{n}")
    amount_cents = 2500
    status = PaymentRefund.Status.PENDING
    source = PaymentRefund.Source.IN_APP


class LateCancellationFeeFactory(factory.django.DjangoModelFactory):
    """An unpaid $15.00 fee on a cancelled orientation booking by default (#456).

    The member follows the source row, so a fee never points at someone else's booking.
    ``for_reservation=True`` puts it on a cancelled equipment reservation instead.
    """

    class Meta:
        model = LateCancellationFee

    class Params:
        for_reservation = factory.Trait(
            orientation_booking=None,
            reservation=factory.SubFactory(EquipmentReservationFactory, status="cancelled"),
        )

    orientation_booking = factory.SubFactory(OrientationBookingFactory, status="cancelled")
    reservation = None
    member = factory.LazyAttribute(
        lambda o: o.orientation_booking.member if o.orientation_booking is not None else o.reservation.member
    )
    amount_cents = 1500
    status = LateCancellationFee.Status.UNPAID


class StripeAccountFactory(factory.django.DjangoModelFactory):
    """A guild's own linked Stripe account (#1533): live keys and the portal configuration plfog made on it."""

    class Meta:
        model = StripeAccount

    guild = factory.SubFactory(GuildFactory)
    stripe_account_id = factory.Sequence(lambda n: f"acct_guild{n}")
    display_name = factory.LazyAttribute(lambda o: f"{o.guild.name} Studio")
    secret_key = factory.Sequence(lambda n: f"sk_live_guild{n}")
    webhook_secret = factory.Sequence(lambda n: f"whsec_guild{n}")
    portal_configuration_id = factory.Sequence(lambda n: f"bpc_guild{n}")


class FineFactory(factory.django.DjangoModelFactory):
    """An unsent $20 Tier 1 draft (#1676) with no split rows; ``billing.fines.save_draft`` writes those."""

    class Meta:
        model = Fine

    member = factory.SubFactory(MemberFactory)
    guild = factory.SubFactory(GuildFactory)
    issued_by = factory.SubFactory(MemberFactory)
    source_of_authority = factory.SelfAttribute("issued_by")
    incident_date = date(2026, 12, 1)
    description = "Left the table saw running and walked away."
    tier = Fine.Tier.NUISANCE
    amount = Decimal("20.00")
