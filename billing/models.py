"""Billing models — BillingSettings, Product, Tab, TabEntry, TabCharge, Credit."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, ClassVar, cast
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, DecimalField, Exists, F, Min, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Now
from django.utils import timezone

from core.validators import validate_image_size

from .exceptions import TabLimitExceededError, TabLockedError
from .fields import EncryptedCharField

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from django.contrib.auth.models import User

    from billing.stripe_utils import Account, ChargeSettlement
    from core.models import ActivityLine, SiteActivity
    from classes.models import Registration
    from membership.models import Equipment, EquipmentReservation, Guild, Member, OrientationBooking  # noqa: F401


_CENTS = Decimal("0.01")
_ZERO = Decimal("0.00")
_HUNDRED = Decimal("100")


def dollars_to_cents(amount: Decimal) -> int:
    """Decimal dollars as integer cents, half up: the boundary between a tab's dollars and credit's cents (#1490 part 7)."""
    return int((amount * _HUNDRED).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def cents_to_dollars(cents: int) -> Decimal:
    """Integer cents as Decimal dollars, the way a tab stores money (#1490 part 7)."""
    return (Decimal(cents) / _HUNDRED).quantize(_CENTS)


# ---------------------------------------------------------------------------
# BillingSettings (singleton, pk=1)
# ---------------------------------------------------------------------------


class BillingSettings(models.Model):
    """Site-wide billing configuration. Singleton — always pk=1."""

    class ChargeFrequency(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"
        MONTHLY = "monthly", "Monthly"
        OFF = "off", "Off"

    charge_frequency = models.CharField(
        max_length=20,
        choices=ChargeFrequency.choices,
        default=ChargeFrequency.MONTHLY,
        help_text="How often to run the billing cycle.",
    )
    charge_time = models.TimeField(
        default="23:00",
        help_text="Time of day to run billing (Pacific time).",
    )
    charge_day_of_week = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Day of week for WEEKLY billing (0=Monday .. 6=Sunday).",
    )
    charge_day_of_month = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Day of month for MONTHLY billing (1-28).",
    )
    default_tab_limit = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=Decimal("200.00"),
        help_text="Maximum tab balance before new entries are blocked.",
    )
    max_retry_attempts = models.PositiveSmallIntegerField(
        default=3,
        help_text="Number of times to retry a failed charge before locking the tab.",
    )
    retry_interval_hours = models.PositiveSmallIntegerField(
        default=24,
        help_text="Hours between retry attempts for failed charges.",
    )
    default_admin_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("20.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text=(
            "Site-wide default admin percentage on each charge (0-100). Overridden per-product "
            "on Product.admin_percent_override."
        ),
    )

    # ---- Reconciliation split percentages ----
    # How a paid orientation / class payment is divided among its recipients on the
    # Reconciliation tab. Each triad must sum to 100.00 — enforced in
    # ReconciliationSettingsForm.clean(), never in the model (validation lives in forms).
    orientation_orientator_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("70.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid orientation that goes to the orientor (0-100).",
    )
    orientation_guild_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid orientation that goes to the guild (0-100).",
    )
    orientation_pl_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid orientation that goes to Past Lives (0-100).",
    )
    class_instructor_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("70.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid class registration that goes to the instructor (0-100).",
    )
    class_guild_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("10.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid class registration that goes to the guild (0-100).",
    )
    class_pl_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("20.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid class registration that goes to Past Lives (0-100).",
    )
    # #749: a paid equipment reservation's split; the database defaults too, since the old
    # release saves BillingSettings without these columns while the migration lands.
    reservation_manager_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("70.00"),
        db_default=Decimal("70.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid equipment reservation that goes to the item's picked manager (0-100).",
    )
    reservation_guild_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
        db_default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid equipment reservation that goes to the item's guild (0-100).",
    )
    reservation_pl_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
        db_default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each paid equipment reservation that goes to Past Lives (0-100).",
    )
    # #979: a paid cubby rental's split, a pair: the guild's share goes to the payee the guild
    # picked (Guild.cubby_payee). Database defaults too, for the old release during the deploy.
    cubby_guild_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("85.00"),
        db_default=Decimal("85.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each cubby payment that goes to the guild's cubby payee (0-100).",
    )
    cubby_pl_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("15.00"),
        db_default=Decimal("15.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
        help_text="Percent of each cubby payment that Past Lives keeps (0-100).",
    )

    gift_certificates_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Sell gift certificates (#1490). Off by default; while off the buy pages and their Checkout answer 404. "
            "A Checkout already paid is still issued."
        ),
    )

    # ---- Stripe platform configuration ----
    # Credentials for the single Past Lives platform Stripe account. All charges
    # and SetupIntents run through these keys.
    connect_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Pay instructors and orientors through Stripe (#662). Off by default; while off nobody sees the "
            "Payouts tab or its nudges and no share is sent. Charges never read this switch."
        ),
    )
    payouts_on_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When payouts were first turned on. A share that fell due before it is never sent and stays owed "
            "at month end. Turning the switch off pauses sending; nothing is sent while it is off."
        ),
    )
    fine_payouts_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When payouts first covered fines (#1676). A fine's share that fell due before it may already have been paid "
            "outside the portal, so it is never sent and stays owed by hand. Empty on a site that never had one."
        ),
    )
    connect_client_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Unused: an OAuth leftover nothing reads (#702); payouts use account links. Kept so the release "
            "before #702 can still read the column; remove once PLM FOG closes."
        ),
    )
    connect_platform_publishable_key = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=("LIVE-mode Stripe publishable key (pk_live_…). Sent to the browser only while Testing Mode is off."),
    )
    connect_platform_secret_key = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=("LIVE-mode Stripe secret key (sk_live_…). Used only while Testing Mode is off. Encrypted at rest."),
    )
    connect_platform_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "LIVE-mode webhook signing secret for the global /billing/webhooks/stripe/ endpoint. Used only while "
            "Testing Mode is off. Encrypted at rest."
        ),
    )
    connect_accounts_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "LIVE-mode signing secret of the second webhook endpoint, the one Stripe scopes to Connected "
            "accounts (it delivers account.updated for instructor and orientor payouts). Same URL as the "
            "platform endpoint. Used only while Testing Mode is off. Encrypted at rest."
        ),
    )

    # ---- Piece sales (#1484) ----
    piece_sales_enabled = models.BooleanField(
        default=False,
        help_text=(
            "Let active members list pieces for sale on Sell Your Work (#1484). Off by default; while off the "
            "sidebar entry is gone and the pages refuse everyone."
        ),
    )

    # #1484 part 6: a piece sale's split, a pair. Past Lives takes its percent of the sale's net (the
    # price less Stripe's fee) and the artists split the rest; each sale freezes the Past Lives
    # percent (``sell.Sale.past_lives_percent``). Database defaults too, for the old release during the deploy.
    piece_artist_percent = models.PositiveSmallIntegerField(
        default=80,
        db_default=80,
        validators=[MaxValueValidator(100)],
        help_text="Whole percent of each piece sale's net (price less Stripe's fee) that goes to its artists (0-100).",
    )
    piece_pl_percent = models.PositiveSmallIntegerField(
        default=20,
        db_default=20,
        validators=[MaxValueValidator(100)],
        help_text="Whole percent of each piece sale's net (price less Stripe's fee) that Past Lives keeps (0-100).",
    )

    # ---- Stripe TEST-mode credential slot ----
    # A parallel set of credentials so the platform can flip between test and
    # live keys instantly without re-pasting anything. ``active_*`` accessors
    # branch on ``test_mode`` to pick the slot every read site uses.
    test_mode = models.BooleanField(
        default=True,
        help_text=(
            "Master mode switch. When on, all Stripe operations (charges, SetupIntents, webhooks) use the TEST key "
            "set below. Turn off to charge real cards using the LIVE key set. Toggle from the admin Payments "
            "dashboard → Stripe tab."
        ),
    )
    test_connect_client_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "Unused: an OAuth leftover nothing reads (#702); payouts use account links. Kept so the release "
            "before #702 can still read the column; remove once PLM FOG closes."
        ),
    )
    test_connect_platform_publishable_key = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="TEST-mode Stripe publishable key (pk_test_…). Sent to the browser only while Testing Mode is on.",
    )
    test_connect_platform_secret_key = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=("TEST-mode Stripe secret key (sk_test_…). Used only while Testing Mode is on. Encrypted at rest."),
    )
    test_connect_platform_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "TEST-mode webhook signing secret for /billing/webhooks/stripe/, from the TEST-mode webhook listener in "
            "the Stripe dashboard. Used only while Testing Mode is on. Encrypted at rest."
        ),
    )
    test_connect_accounts_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "TEST-mode signing secret of the Connected accounts webhook endpoint (account.updated for payouts). "
            "Used only while Testing Mode is on. Encrypted at rest."
        ),
    )

    # ---- Previous Stripe account (#702) ----
    # PLM FOG, the account plfog charged on before the switch. Only calls on an object
    # that already exists there (a refund, a refund list, a Checkout Session) and its
    # webhooks read these; nothing new is ever created on it. Remove this block, its
    # accessors and stripe_utils' "Previous account" block in one PR once PLM FOG closes.
    previous_secret_key = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "LIVE-mode secret key (sk_live_…) of the previous Stripe account. Refunds and lookups on payments made "
            "there use it while Testing Mode is off. Leave blank when there is no previous account. Encrypted at rest."
        ),
    )
    previous_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "LIVE-mode webhook signing secret of the previous Stripe account's endpoint. Leave blank when there is "
            "no previous account. Encrypted at rest."
        ),
    )
    test_previous_secret_key = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "TEST-mode secret key (sk_test_…) of the previous Stripe account. Used only while Testing Mode is on. "
            "Leave blank when there is no previous account. Encrypted at rest."
        ),
    )
    test_previous_webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "TEST-mode webhook signing secret of the previous Stripe account's endpoint. Used only while Testing "
            "Mode is on. Leave blank when there is no previous account. Encrypted at rest."
        ),
    )

    updated_at = models.DateTimeField(auto_now=True, help_text="Last time billing settings were changed.")

    # Field-name suffixes shared by the LIVE (``connect_*``) and TEST
    # (``test_connect_*``) credential slots — the single source of truth for
    # which credential fields each slot requires.
    _CREDENTIAL_SUFFIXES = (
        "platform_publishable_key",
        "platform_secret_key",
        "platform_webhook_secret",
        "accounts_webhook_secret",
    )

    class Meta:
        verbose_name = "Billing Settings"
        verbose_name_plural = "Billing Settings"
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="billing_settings_singleton"),
            models.CheckConstraint(
                condition=(Q(charge_frequency="weekly") | Q(charge_day_of_week__isnull=True)),
                name="billing_settings_day_of_week_only_weekly",
            ),
            models.CheckConstraint(
                condition=(Q(charge_frequency="monthly") | Q(charge_day_of_month__isnull=True)),
                name="billing_settings_day_of_month_only_monthly",
            ),
            models.CheckConstraint(
                condition=(Q(charge_day_of_week__isnull=True) | Q(charge_day_of_week__lte=6)),
                name="billing_settings_day_of_week_range",
            ),
            models.CheckConstraint(
                condition=(
                    Q(charge_day_of_month__isnull=True)
                    | (Q(charge_day_of_month__gte=1) & Q(charge_day_of_month__lte=28))
                ),
                name="billing_settings_day_of_month_range",
            ),
            models.CheckConstraint(
                condition=(Q(default_admin_percent__gte=0) & Q(default_admin_percent__lte=100)),
                name="billing_settings_default_admin_percent_range",
            ),
        ]

    def __str__(self) -> str:
        return "Billing Settings"

    @property
    def active_publishable_key(self) -> str:
        """The publishable key for the currently selected (test/live) mode."""
        return self.test_connect_platform_publishable_key if self.test_mode else self.connect_platform_publishable_key

    @property
    def active_secret_key(self) -> str:
        """The secret key for the currently selected (test/live) mode."""
        return self.test_connect_platform_secret_key if self.test_mode else self.connect_platform_secret_key

    @property
    def active_webhook_secret(self) -> str:
        """The webhook signing secret for the currently selected (test/live) mode."""
        return self.test_connect_platform_webhook_secret if self.test_mode else self.connect_platform_webhook_secret

    @property
    def active_accounts_webhook_secret(self) -> str:
        """The Connected accounts webhook signing secret for the currently selected (test/live) mode."""
        return self.test_connect_accounts_webhook_secret if self.test_mode else self.connect_accounts_webhook_secret

    # ---- Previous Stripe account (#702): remove with the previous_* fields ----

    def switch_to_new_account(
        self, *, publishable_key: str, secret_key: str, webhook_secret: str, accounts_webhook_secret: str
    ) -> None:
        """Make a new Stripe account the active one for the current mode; the current one becomes Previous account.

        In one transaction: the current mode's secret key and platform webhook secret
        overwrite that mode's previous fields, and the four new values become the
        active ones. The normal Stripe tab save never moves credentials; only this does.

        Raises:
            ValidationError: keyed by argument name, with nothing saved, when the secret
                key's prefix does not match the mode, when it is the current secret key,
                or when payouts are on and the Connected accounts webhook secret is blank.
        """
        slot = "test_" if self.test_mode else ""
        prefix = "sk_test_" if self.test_mode else "sk_live_"
        with transaction.atomic():
            locked = BillingSettings.objects.select_for_update().get(pk=self.pk)
            current_secret_key = getattr(locked, f"{slot}connect_platform_secret_key")
            if not secret_key.startswith(prefix):
                raise ValidationError({"secret_key": f"A {locked.mode_label} mode secret key starts with {prefix}."})
            if secret_key == current_secret_key:
                raise ValidationError(
                    {"secret_key": "This is the current account's secret key. Paste the new account's key."}
                )
            if locked.connect_enabled and not accounts_webhook_secret:
                raise ValidationError({"accounts_webhook_secret": "Required while payouts are on."})
            setattr(locked, f"{slot}previous_secret_key", current_secret_key)
            setattr(locked, f"{slot}previous_webhook_secret", getattr(locked, f"{slot}connect_platform_webhook_secret"))
            setattr(locked, f"{slot}connect_platform_publishable_key", publishable_key)
            setattr(locked, f"{slot}connect_platform_secret_key", secret_key)
            setattr(locked, f"{slot}connect_platform_webhook_secret", webhook_secret)
            setattr(locked, f"{slot}connect_accounts_webhook_secret", accounts_webhook_secret)
            locked.save()
        self.refresh_from_db()

    @property
    def active_previous_secret_key(self) -> str:
        """The previous Stripe account's secret key for the current mode (#702); blank when there is none."""
        return self.test_previous_secret_key if self.test_mode else self.previous_secret_key

    @property
    def active_previous_webhook_secret(self) -> str:
        """The previous Stripe account's webhook signing secret for the current mode (#702); blank when there is none."""
        return self.test_previous_webhook_secret if self.test_mode else self.previous_webhook_secret

    @property
    def mode_label(self) -> str:
        """Human-readable name of the current mode."""
        return "Test" if self.test_mode else "Live"

    def clean(self) -> None:
        """If payouts are on, the active mode's credential fields must be non-empty.

        Only the slot selected by ``test_mode`` is required — the inactive slot may be
        left blank or pre-filled so both key sets can live side by side.
        """
        super().clean()
        if not self.connect_enabled:
            return
        missing = []
        for suffix in self._CREDENTIAL_SUFFIXES:
            field_name = f"test_connect_{suffix}" if self.test_mode else f"connect_{suffix}"
            if not getattr(self, field_name):
                missing.append(field_name)
        if missing:
            raise ValidationError(
                {field: "Required when Stripe Connect is enabled in the current mode." for field in missing}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Force singleton by always using pk=1, and stamp ``payouts_on_since`` the first time payouts turn on."""
        self.pk = 1
        if self.connect_enabled and self.payouts_on_since is None:
            self.payouts_on_since = timezone.now()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = [*kwargs["update_fields"], "payouts_on_since"]
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> BillingSettings:
        """Load the singleton instance, creating it with defaults if needed."""
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def piece_sales_on(cls) -> bool:
        """Whether the Piece sales switch is on, in one query that never creates the row.

        Every hub page asks this for an active member (the Sell Your Work sidebar entry), so it reads
        the one column rather than :meth:`load`, whose ``get_or_create`` writes on a fresh database.
        No row yet means every field is at its default, and the switch defaults to off.
        """
        return bool(cls.objects.filter(pk=1).values_list("piece_sales_enabled", flat=True).first())

    def next_charge_at(self) -> datetime | None:
        """Return the next scheduled charge datetime in Pacific time.

        Mirrors the schedule logic in ``bill_tabs._is_billing_time``. Returns
        ``None`` when billing is turned off.
        """
        if self.charge_frequency == self.ChargeFrequency.OFF:
            return None

        now = timezone.localtime()
        charge_time = self.charge_time
        if isinstance(charge_time, str):
            from datetime import time as _time

            parts = charge_time.split(":")
            charge_time = _time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        today_at_time = now.replace(
            hour=charge_time.hour,
            minute=charge_time.minute,
            second=0,
            microsecond=0,
        )

        if self.charge_frequency == self.ChargeFrequency.DAILY:
            return today_at_time if today_at_time > now else today_at_time + timedelta(days=1)

        if self.charge_frequency == self.ChargeFrequency.WEEKLY:
            target_dow = self.charge_day_of_week if self.charge_day_of_week is not None else 0
            days_until = (target_dow - now.weekday()) % 7
            if days_until == 0 and today_at_time <= now:
                days_until = 7
            return today_at_time + timedelta(days=days_until)

        # MONTHLY
        target_dom = self.charge_day_of_month or 1
        candidate = today_at_time.replace(day=target_dom)
        if candidate > now:
            return candidate
        if candidate.month == 12:
            return candidate.replace(year=candidate.year + 1, month=1)
        return candidate.replace(month=candidate.month + 1)


# ---------------------------------------------------------------------------
# Product
# ---------------------------------------------------------------------------


class Product(models.Model):
    """A purchasable product offered by a guild."""

    name = models.CharField(
        max_length=255,
        help_text="Display name of the product.",
    )
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text="Price in USD. Must be positive.",
    )
    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.CASCADE,
        related_name="products",
        help_text="The guild that offers this product.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="User who created this product.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this product was created.")

    class Meta:
        verbose_name = "Product"
        verbose_name_plural = "Products"
        ordering = ["guild__name", "name"]
        constraints = [
            models.CheckConstraint(condition=Q(price__gt=0), name="product_price_positive"),
        ]

    def __str__(self) -> str:
        return self.name


# ---------------------------------------------------------------------------
# Tab
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TabChargePreview:
    """My Tab's next charge (#1490 part 7): the pending total, the credit that would come off, and what the card pays."""

    pending_cents: int
    offered_cents: int
    credit_cents: int

    @property
    def card_cents(self) -> int:
        """What the card pays: the pending total less the credit used."""
        return self.pending_cents - self.credit_cents

    @property
    def pending(self) -> str:
        return dollars_label(self.pending_cents)

    @property
    def offered(self) -> str:
        return dollars_label(self.offered_cents)

    @property
    def card(self) -> str:
        return dollars_label(self.card_cents)


class Tab(models.Model):
    """A member's billing tab — accumulates charges between billing runs."""

    member = models.OneToOneField(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="tab",
        help_text="The member this tab belongs to.",
    )
    stripe_customer_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Stripe Customer ID for this member.",
    )
    stripe_payment_method_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Default Stripe PaymentMethod ID on file.",
    )
    payment_method_last4 = models.CharField(
        max_length=4,
        blank=True,
        help_text="Last 4 digits of the payment method on file.",
    )
    payment_method_brand = models.CharField(
        max_length=20,
        blank=True,
        help_text="Card brand (e.g. visa, mastercard).",
    )
    tab_limit = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Per-member tab limit override. Null means use the default from BillingSettings.",
    )
    use_credit = models.BooleanField(
        default=True,
        db_default=True,
        help_text="Whether each tab charge takes the member's dollar credit before the card (#1490 part 7).",
    )
    is_locked = models.BooleanField(
        default=False,
        help_text="Locked tabs cannot accept new entries (usually due to failed payment).",
    )
    locked_reason = models.CharField(
        max_length=255,
        blank=True,
        help_text="Why this tab is locked.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this tab was created.")
    updated_at = models.DateTimeField(auto_now=True, help_text="Last time this tab was modified.")

    class Meta:
        verbose_name = "Tab"
        verbose_name_plural = "Tabs"

    def __str__(self) -> str:
        return f"Tab for {self.member}"

    @property
    def effective_tab_limit(self) -> Decimal:
        """Per-member override if set, otherwise the global default."""
        if self.tab_limit is not None:
            return self.tab_limit
        return BillingSettings.load().default_tab_limit

    @property
    def current_balance(self) -> Decimal:
        """Sum of all pending (uncharged, non-voided) entry amounts."""
        result = self.entries.filter(
            tab_charge__isnull=True,
            voided_at__isnull=True,
        ).aggregate(total=Coalesce(Sum("amount"), Value(Decimal("0.00")), output_field=DecimalField()))
        return result["total"]

    @property
    def has_payment_method(self) -> bool:
        return bool(self.stripe_payment_method_id)

    @property
    def can_add_entry(self) -> bool:
        """True if the tab is not locked AND a payment method is on file.

        A saved card is required because every charge now runs through the
        single platform Stripe account via an off-session PaymentIntent.
        """
        return not self.is_locked and self.has_payment_method

    def charge_preview(self) -> TabChargePreview:
        """What the next tab charge takes from credit and from the card, as ``bill_tabs`` would plan it now (#1490 part 7).

        ``offered_cents`` is what the member's credit would pay, shown on My Tab's credit line whether
        or not ``use_credit`` is ticked; the card pays the rest of what is actually used.
        """
        from billing.credit_spend import plan_spend

        pending = dollars_to_cents(self.current_balance)
        offered = plan_spend(pending, Credit.objects.dollar_balance(self.member)).credit_cents
        used = offered if self.use_credit else 0
        return TabChargePreview(pending_cents=pending, offered_cents=offered, credit_cents=used)

    @property
    def remaining_limit(self) -> Decimal:
        """How much more can be added before hitting the tab limit."""
        return self.effective_tab_limit - self.current_balance

    def _balance_with_room_for(self, amount: Decimal) -> Decimal:
        """The current balance, once ``amount`` more is known to fit. Call it on a row locked for update.

        Raises:
            TabLockedError: The tab takes no entries.
            TabLimitExceededError: ``amount`` would take the balance over the limit.
        """
        if self.is_locked:
            raise TabLockedError(f"Tab is locked: {self.locked_reason}")
        current = self.current_balance
        if current + amount > self.effective_tab_limit:
            raise TabLimitExceededError(
                f"Entry of ${amount} would exceed tab limit (balance: ${current}, limit: ${self.effective_tab_limit})."
            )
        return current

    @contextmanager
    def adding_together(self, total: Decimal) -> Iterator[None]:
        """Add several entries as one: every :meth:`add_entry` inside is kept, or none is (#1908).

        ``total``, what they add up to, is checked before the first one, because each entry can send
        its near the limit email at once and undoing the entry would not unsend it. The tab stays
        locked until the block ends, so nothing else can take the room in between.

        Raises:
            TabLockedError, TabLimitExceededError: Nothing was added.
        """
        with transaction.atomic():
            Tab.objects.select_for_update().get(pk=self.pk)._balance_with_room_for(total)
            yield

    def add_products(self, products: list[tuple[Product, int]], *, added_by: User) -> int:
        """Add a member's own cart, each product with its quantity, one entry per unit. All of it or none.

        Returns:
            How many entries were added.

        Raises:
            TabLockedError, TabLimitExceededError: Nothing was added.
        """
        with self.adding_together(sum((product.price * quantity for product, quantity in products), _ZERO)):
            for product, quantity in products:
                for _ in range(quantity):
                    self.add_entry(
                        description=product.name,
                        amount=product.price,
                        added_by=added_by,
                        is_self_service=True,
                        product=product,
                    )
        return sum(quantity for _product, quantity in products)

    def add_entry(
        self,
        *,
        description: str,
        amount: Decimal,
        added_by: User | None = None,
        is_self_service: bool = False,
        product: Product | None = None,
        splits: list[dict[str, Any]] | None = None,
    ) -> TabEntry:
        """Add a line item to this tab, snapshotting the revenue split.

        Args:
            splits: Required unless ``product`` is supplied. List of dicts:
                ``[{"recipient_type": "admin"|"guild", "guild": Guild|None, "percent": Decimal}]``.
                Must sum to 100. Pulled from ``product.splits`` when ``product``
                is given and ``splits`` is None.

        Raises:
            TabLockedError, TabLimitExceededError, ValueError: see body.
        """
        if splits is None and product is None:
            raise ValueError("Either product or splits must be supplied.")

        with transaction.atomic():
            locked_self = Tab.objects.select_for_update().get(pk=self.pk)
            current = locked_self._balance_with_room_for(amount)
            if splits is None:
                assert product is not None  # guarded at top of method
                splits = [
                    {"recipient_type": s.recipient_type, "guild": s.guild, "percent": s.percent}
                    for s in product.splits.all()
                ]
            entry = TabEntry.objects.create(
                tab=self,
                description=description,
                amount=amount,
                added_by=added_by,
                is_self_service=is_self_service,
                product=product,
            )
            entry.snapshot_splits(splits)
            from core.models import SiteActivity

            SiteActivity.log(SiteActivity.Kind.TAB_ENTRY_ADDED, actor=added_by, target=entry)

            self._dispatch_entry_notifications(
                entry=entry,
                added_by=added_by,
                is_self_service=is_self_service,
                description=description,
                amount=amount,
                current=current,
                locked_self=locked_self,
            )
            return entry

    def _dispatch_entry_notifications(
        self,
        *,
        entry: TabEntry,
        added_by: User | None,
        is_self_service: bool,
        description: str,
        amount: Decimal,
        current: Decimal,
        locked_self: Tab,
    ) -> None:
        """Dispatch the notifications for a newly added tab entry.

        Each event is keyed by the entry's pk in its dedupe ``period`` so every entry
        fires its own notification (the old ``dispatch`` had no dedupe) while a re-run
        of the same add is idempotent.
        """
        from core.events.emit import emit
        from core.features import is_on

        if not is_on("my_tab"):
            return

        # Both events resolve the TAB_MEMBER (the tab's own member) and are transactional
        # (money the member owes), so their EMAIL channel is FORCED — the bell row and the
        # email both go out, rendered from the DB-editable copy catalogue. The SiteActivity
        # row for the entry is logged by ``add_entry`` (the event's registry
        # ``activity_kind`` is None to avoid duplicating it).
        tab_url = self.absolute_tab_url
        if added_by is not None and not is_self_service and self.member.user is not None:
            emit(
                "tab_entry_added",
                actor=added_by,
                context={
                    "member": self.member,
                    "member_name": self.member.display_name,
                    "description": description,
                    "amount": f"${amount}",
                    "tab_url": tab_url,
                },
                url="/tab/",
                period=f"entry:{entry.pk}:added",
            )
        limit = locked_self.effective_tab_limit
        if self.member.user is not None and limit and (current + amount) / limit >= Decimal("0.80"):
            emit(
                "tab_approaching_limit",
                context={
                    "member": self.member,
                    "member_name": self.member.display_name,
                    "balance": f"${current + amount}",
                    "limit": f"${limit}",
                    "tab_url": tab_url,
                },
                url="/tab/",
                period=f"entry:{entry.pk}:limit",
            )

    @property
    def absolute_tab_url(self) -> str:
        """The member-site URL of the tab page, absolute so it works from an email."""
        return f"{settings.MEMBER_BASE_URL.rstrip('/')}/tab/"

    def lock(self, reason: str) -> None:
        """Lock the tab, preventing new entries."""
        self.is_locked = True
        self.locked_reason = reason
        self.save(update_fields=["is_locked", "locked_reason", "updated_at"])

    def unlock(self) -> None:
        """Unlock the tab, allowing new entries."""
        self.is_locked = False
        self.locked_reason = ""
        self.save(update_fields=["is_locked", "locked_reason", "updated_at"])

    def get_or_create_stripe_customer(self) -> str:
        """Return the Stripe Customer ID, creating one if it does not exist yet."""
        from billing import stripe_utils as _stripe_utils

        if not self.stripe_customer_id:
            self.stripe_customer_id = _stripe_utils.create_customer(
                email=self.member.primary_email,
                name=self.member.greeting_name,
                member_pk=self.member.pk,
            )
            self.save(update_fields=["stripe_customer_id"])
        return self.stripe_customer_id

    def set_payment_method(self, payment_method_id: str) -> None:
        """Attach a payment method to this tab's Stripe customer and persist the details."""
        from billing import stripe_utils as _stripe_utils

        if self.stripe_customer_id:
            _stripe_utils.attach_payment_method(
                customer_id=self.stripe_customer_id,
                payment_method_id=payment_method_id,
            )
        pm_details = _stripe_utils.retrieve_payment_method(payment_method_id=payment_method_id)
        self.stripe_payment_method_id = pm_details["id"]
        self.payment_method_last4 = pm_details["last4"]
        self.payment_method_brand = pm_details["brand"]
        self.save(
            update_fields=[
                "stripe_payment_method_id",
                "payment_method_last4",
                "payment_method_brand",
                "updated_at",
            ]
        )

    def clear_payment_method(self) -> None:
        """Detach the current payment method from Stripe and clear all payment fields."""
        from billing import stripe_utils as _stripe_utils

        if self.stripe_payment_method_id:
            _stripe_utils.detach_payment_method(payment_method_id=self.stripe_payment_method_id)
            self.stripe_payment_method_id = ""
            self.payment_method_last4 = ""
            self.payment_method_brand = ""
            self.save(
                update_fields=[
                    "stripe_payment_method_id",
                    "payment_method_last4",
                    "payment_method_brand",
                    "updated_at",
                ]
            )


# ---------------------------------------------------------------------------
# TabEntry
# ---------------------------------------------------------------------------


class TabEntryQuerySet(models.QuerySet):
    def pending(self) -> TabEntryQuerySet:
        """Entries not yet charged and not voided."""
        return self.filter(tab_charge__isnull=True, voided_at__isnull=True)

    def charged(self) -> TabEntryQuerySet:
        """Entries that have been included in a charge."""
        return self.filter(tab_charge__isnull=False)

    def voided(self) -> TabEntryQuerySet:
        """Entries that have been voided."""
        return self.filter(voided_at__isnull=False)


class TabEntry(models.Model):
    """A single line item on a member's tab."""

    class EntryType(models.TextChoices):
        MANUAL = "manual", "Manual"

    tab = models.ForeignKey(
        Tab,
        on_delete=models.CASCADE,
        related_name="entries",
        help_text="The tab this entry belongs to.",
    )
    tab_charge = models.ForeignKey(
        "TabCharge",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="entries",
        help_text="The charge this entry was billed in. Null means pending.",
    )
    product = models.ForeignKey(
        "Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tab_entries",
        help_text="The product this entry is for, if applicable.",
    )
    description = models.CharField(
        max_length=500,
        help_text="What this charge is for.",
    )
    amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text="Amount in USD. Must be positive.",
    )
    entry_type = models.CharField(
        max_length=20,
        choices=EntryType.choices,
        default=EntryType.MANUAL,
        help_text="Type of charge.",
    )
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tab_entries_added",
        help_text="User who added this entry.",
    )
    is_self_service = models.BooleanField(
        default=False,
        help_text="Whether the member added this themselves.",
    )
    voided_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this entry was voided. Null means active.",
    )
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tab_entries_voided",
        help_text="User who voided this entry.",
    )
    voided_reason = models.CharField(
        max_length=500,
        blank=True,
        help_text="Why this entry was voided.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this entry was created.")
    notes = models.TextField(blank=True, help_text="Internal notes about this entry.")

    objects = TabEntryQuerySet.as_manager()

    class Meta:
        verbose_name = "Tab Entry"
        verbose_name_plural = "Tab Entries"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="tab_entry_amount_positive"),
        ]

    def __str__(self) -> str:
        return f"{self.description} (${self.amount})"

    @property
    def is_pending(self) -> bool:
        return self.tab_charge is None and self.voided_at is None

    def void(self, *, user: User, reason: str) -> None:
        """Void this entry. Only allowed on pending entries.

        Raises:
            ValueError: If already voided or already charged.
        """
        if self.voided_at is not None:
            raise ValueError("Entry is already voided.")
        if self.tab_charge is not None:
            raise ValueError("Cannot void an entry that has already been charged.")
        self.voided_at = timezone.now()
        self.voided_by = user
        self.voided_reason = reason
        self.save(update_fields=["voided_at", "voided_by", "voided_reason"])

    def snapshot_splits(self, splits: list[dict[str, Any]]) -> list[TabEntrySplit]:
        """Freeze the revenue split for this entry into TabEntrySplit rows.

        Args:
            splits: List of dicts with keys: ``recipient_type`` (str: 'admin' or
                'guild'), ``guild`` (Guild instance or None), ``percent`` (Decimal).
                The percents must sum to exactly 100. The caller (form layer) is
                responsible for validating this before calling.

        Returns:
            The list of created TabEntrySplit instances.

        Rounding rule:
            Each row's amount is computed as
            ``quantize(self.amount * percent / 100, '0.01', ROUND_HALF_UP)``. The
            row with the largest percent absorbs the +/-1c remainder so the
            children sum exactly to ``self.amount``. Ties on largest percent are
            broken by input order — the first row in the list wins.

        Raises:
            AssertionError: If the inputs don't sum to exactly 100% or if the
                rounded splits cannot be reconciled to the entry total.
        """
        total_percent = sum((Decimal(str(s["percent"])) for s in splits), Decimal("0"))
        assert total_percent == _HUNDRED, f"splits must sum to 100, got {total_percent}"

        created: list[TabEntrySplit] = []
        raw_total = _ZERO
        largest_idx = 0
        largest_pct = Decimal("-1")
        for i, s in enumerate(splits):
            pct = Decimal(str(s["percent"]))
            amt = (self.amount * pct / _HUNDRED).quantize(_CENTS, rounding=ROUND_HALF_UP)
            raw_total += amt
            if pct > largest_pct:
                largest_pct = pct
                largest_idx = i
            created.append(
                TabEntrySplit.objects.create(
                    entry=self,
                    recipient_type=s["recipient_type"],
                    guild=s["guild"],
                    percent=pct,
                    amount=amt,
                )
            )

        drift = self.amount - raw_total
        if drift != _ZERO:
            # Adjust the largest-percent row by the drift (+/- 1c typically)
            adj_row = created[largest_idx]
            adj_row.amount = adj_row.amount + drift
            adj_row.save(update_fields=["amount"])

        final_total = sum((s.amount for s in created), _ZERO)
        assert final_total == self.amount, f"split sum {final_total} != entry {self.amount}"

        return created


# ---------------------------------------------------------------------------
# TabCharge
# ---------------------------------------------------------------------------


class TabChargeQuerySet(models.QuerySet):
    def succeeded(self) -> TabChargeQuerySet:
        return self.filter(status=TabCharge.Status.SUCCEEDED)

    def failed(self) -> TabChargeQuerySet:
        return self.filter(status=TabCharge.Status.FAILED)

    def needs_retry(self) -> TabChargeQuerySet:
        """Failed charges whose next_retry_at is in the past."""
        return self.filter(
            status=TabCharge.Status.FAILED,
            next_retry_at__isnull=False,
            next_retry_at__lte=timezone.now(),
        )


class TabCharge(models.Model):
    """A batched Stripe charge against a member's tab entries."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        PENDING_CHECKOUT = "pending_checkout", "Awaiting member checkout"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    tab = models.ForeignKey(
        Tab,
        on_delete=models.CASCADE,
        related_name="charges",
        help_text="The tab this charge belongs to.",
    )
    application_fee = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        editable=False,
        help_text="DEPRECATED — historical only, not written after v1.5.0.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        help_text="Current status of the charge.",
    )
    amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text="Total of the charge's entries in USD: the credit part plus the card part.",
    )
    credit_cents = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text="The part of the amount paid with the member's dollar credit, in cents (#1490 part 7); the card paid the rest.",
    )
    stripe_payment_intent_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Stripe PaymentIntent ID.",
    )
    stripe_charge_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Stripe Charge ID.",
    )
    stripe_receipt_url = models.URLField(
        blank=True,
        help_text="Link to Stripe-hosted receipt.",
    )
    stripe_checkout_session_id = models.CharField(
        max_length=255,
        blank=True,
        editable=False,
        help_text="DEPRECATED — historical only, not written after v1.5.0.",
    )
    stripe_checkout_url = models.URLField(
        blank=True,
        editable=False,
        help_text="DEPRECATED — historical only, not written after v1.5.0.",
    )
    failure_reason = models.TextField(
        blank=True,
        help_text="Error message from Stripe if the charge failed.",
    )
    retry_count = models.PositiveSmallIntegerField(
        default=0,
        help_text="Number of retry attempts so far.",
    )
    next_retry_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When to attempt the next retry.",
    )
    gave_up_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the retries ran out and the tab was locked (#1490 part 7). Any credit the charge took counts "
            "as spent from then in Reconciliation's Gift Credit card."
        ),
    )
    receipt_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the receipt email was sent.",
    )
    charged_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the charge was confirmed successful.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this charge record was created.")

    objects = TabChargeQuerySet.as_manager()

    class Meta:
        verbose_name = "Tab Charge"
        verbose_name_plural = "Tab Charges"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Charge ${self.amount} ({self.get_status_display()})"

    @property
    def is_retriable(self) -> bool:
        """True if this charge has failed and hasn't exhausted retries."""
        if self.status != self.Status.FAILED:
            return False
        settings = BillingSettings.load()
        return self.retry_count < settings.max_retry_attempts

    @property
    def entry_count(self) -> int:
        return self.entries.count()

    @property
    def amount_cents(self) -> int:
        """The charge's total in cents: the one place a tab's Decimal dollars become cents (#1490 part 7)."""
        return dollars_to_cents(self.amount)

    @property
    def card_cents(self) -> int:
        """What the card pays: the total less the credit part (#1490 part 7)."""
        return self.amount_cents - self.credit_cents

    def credit_cents_by_entry(self) -> dict[int, int]:
        """The credit part split across this charge's live entries by amount, keyed by entry pk (#1826).

        Each share is rounded half up and the largest entry absorbs the +/-1c remainder, as
        :meth:`TabEntry.snapshot_splits` does, so the shares sum exactly to ``credit_cents``. Reads
        ``self.entries.all()``, so a caller listing many charges prefetches them.
        """
        entries = [entry for entry in self.entries.all() if entry.voided_at is None]
        if not self.credit_cents or not entries:
            return {}
        total = sum(entry.amount for entry in entries)
        shares = {
            entry.pk: int((Decimal(self.credit_cents) * entry.amount / total).quantize(Decimal("1"), ROUND_HALF_UP))
            for entry in entries
        }
        largest = max(entries, key=lambda entry: entry.amount)
        shares[largest.pk] += self.credit_cents - sum(shares.values())
        return shares

    @property
    def credit_display(self) -> str:
        """The credit part as the receipt writes it: "$40.00"."""
        return dollars_label(self.credit_cents)

    @property
    def card_display(self) -> str:
        """The card part as the receipt writes it: "$25.50"."""
        return dollars_label(self.card_cents)

    def execute_stripe_charge(self, idempotency_key: str) -> bool:
        """Call Stripe for this charge via the single platform account. Returns True on success.

        On success: sets status=SUCCEEDED, stripe_payment_intent_id, stripe_charge_id,
        stripe_receipt_url, charged_at, and saves.
        On failure: sets status=FAILED, failure_reason, and saves.
        """
        from billing import stripe_utils as _stripe_utils

        tab = self.tab
        # The card part only: credit paid the rest when the charge was made (#1490 part 7).
        amount_cents = self.card_cents
        description = f"Past Lives Makerspace tab — {self.entry_count} items"
        metadata = {"tab_id": str(tab.pk), "charge_id": str(self.pk)}

        try:
            result = _stripe_utils.create_payment_intent(
                customer_id=tab.stripe_customer_id,
                payment_method_id=tab.stripe_payment_method_id,
                amount_cents=amount_cents,
                description=description,
                metadata=metadata,
                idempotency_key=idempotency_key,
            )
            self.stripe_payment_intent_id = result["id"]
            self.stripe_charge_id = result["charge_id"]
            self.stripe_receipt_url = result["receipt_url"]
            self.status = self.Status.SUCCEEDED
            self.charged_at = timezone.now()
            self.save(
                update_fields=[
                    "stripe_payment_intent_id",
                    "stripe_charge_id",
                    "stripe_receipt_url",
                    "status",
                    "charged_at",
                ]
            )
            return True
        except Exception:
            self.status = self.Status.FAILED
            self.failure_reason = "Stripe charge failed"
            self.save(update_fields=["status", "failure_reason"])
            return False


# ---------------------------------------------------------------------------
# Revenue splits — flexible N-recipient model (replaces SplitMode)
# ---------------------------------------------------------------------------


class ProductRevenueSplit(models.Model):
    """One recipient row in a Product's revenue split.

    A product's splits collectively must sum to 100% — enforced in
    ``ProductForm.clean()`` (cross-row, not portable as a DB constraint).
    """

    class RecipientType(models.TextChoices):
        ADMIN = "admin", "Admin"
        GUILD = "guild", "Guild"

    product = models.ForeignKey(
        "Product",
        on_delete=models.CASCADE,
        related_name="splits",
        help_text="The product this split row belongs to.",
    )
    recipient_type = models.CharField(
        max_length=10,
        choices=RecipientType.choices,
        help_text="Whether this row pays the admin or a specific guild.",
    )
    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="product_revenue_splits",
        help_text="The guild this row pays. Required for GUILD rows, must be NULL for ADMIN rows.",
    )
    percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Percentage of the product price this recipient receives. 0 < percent <= 100.",
    )

    class Meta:
        verbose_name = "Product Revenue Split"
        verbose_name_plural = "Product Revenue Splits"
        ordering = ["product_id", "recipient_type", "guild_id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(percent__gt=0) & Q(percent__lte=100),
                name="prodrevsplit_percent_range",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(recipient_type="guild") & Q(guild__isnull=False))
                    | (Q(recipient_type="admin") & Q(guild__isnull=True))
                ),
                name="prodrevsplit_recipient_guild_consistent",
            ),
            models.UniqueConstraint(
                fields=["product"],
                condition=Q(recipient_type="admin"),
                name="uq_prodrevsplit_admin_per_product",
            ),
            models.UniqueConstraint(
                fields=["product", "guild"],
                condition=Q(recipient_type="guild"),
                name="uq_prodrevsplit_guild_per_product",
            ),
        ]

    def __str__(self) -> str:
        if self.recipient_type == self.RecipientType.ADMIN:
            return f"Admin {self.percent}%"
        guild_name = self.guild.name if self.guild is not None else "Guild?"
        return f"{guild_name} {self.percent}%"


class TabEntrySplit(models.Model):
    """Frozen snapshot of one recipient's share of a TabEntry.

    Created in ``TabEntry.snapshot_splits()`` at entry-creation time. Reports
    SELECT directly from this table — never recomputed.
    """

    class RecipientType(models.TextChoices):
        ADMIN = "admin", "Admin"
        GUILD = "guild", "Guild"

    entry = models.ForeignKey(
        "TabEntry",
        on_delete=models.CASCADE,
        related_name="splits",
        help_text="The tab entry this split row belongs to.",
    )
    recipient_type = models.CharField(
        max_length=10,
        choices=RecipientType.choices,
        help_text="Whether this row paid the admin or a specific guild.",
    )
    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tab_entry_splits",
        help_text="The guild this row paid (snapshot). Required for GUILD rows, NULL for ADMIN rows.",
    )
    percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        help_text="Percentage of the entry amount paid to this recipient at snapshot time.",
    )
    amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text="Dollar amount paid to this recipient. Computed at snapshot time.",
    )

    class Meta:
        verbose_name = "Tab Entry Split"
        verbose_name_plural = "Tab Entry Splits"
        ordering = ["entry_id", "recipient_type", "guild_id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(percent__gt=0) & Q(percent__lte=100),
                name="tabentrysplit_percent_range",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(recipient_type="guild") & Q(guild__isnull=False))
                    | (Q(recipient_type="admin") & Q(guild__isnull=True))
                ),
                name="tabentrysplit_recipient_guild_consistent",
            ),
        ]

    def __str__(self) -> str:
        if self.recipient_type == self.RecipientType.ADMIN:
            recipient = "Admin"
        elif self.guild is not None:
            recipient = self.guild.name
        else:
            recipient = "Guild?"
        return f"{recipient} ${self.amount} ({self.percent}%)"


# ---------------------------------------------------------------------------
# PaymentRefund — the source-neutral refund ledger
# ---------------------------------------------------------------------------


class PaymentRefundQuerySet(models.QuerySet["PaymentRefund"]):
    """Query helpers for the refund ledger."""

    def succeeded(self) -> PaymentRefundQuerySet:
        """Refunds whose money actually moved."""
        return self.filter(status=PaymentRefund.Status.SUCCEEDED)

    def for_source(self, source: Any) -> PaymentRefundQuerySet:
        """Refunds belonging to one refundable source row (a Registration, an OrientationBooking, a LateCancellationFee,
        an EquipmentReservation, a piece's Sale or a Fine)."""
        from billing.refunds import source_field_name

        return self.filter(**{source_field_name(source): source})


#: The refundable sources a ``PaymentRefund`` row points at, one FK each.
_REFUND_SOURCES = ("registration", "orientation_booking", "late_fee", "reservation", "sale", "fine")


def _one_refund_source() -> Q:
    """Exactly one of the ``_REFUND_SOURCES`` FKs is set, the rest null."""
    condition = Q()
    for chosen in _REFUND_SOURCES:
        condition |= Q(**{f"{name}__isnull": name != chosen for name in _REFUND_SOURCES})
    return condition


class PaymentRefund(models.Model):
    """One row per refund — the audit ledger shared by every refundable source.

    A dedicated model rather than fields on the source because: (a) partial
    refunds mean multiple refunds per source row; (b) webhook reconciliation
    needs an idempotency anchor (``stripe_refund_id`` unique when set, so
    re-delivered events upsert rather than duplicate); (c) each refund carries
    its own actor, reason, attempt count, and failure state; (d) two source
    apps must share one ledger without either owning the other.

    Exactly one of ``registration`` / ``orientation_booking`` / ``late_fee`` / ``reservation`` / ``sale`` /
    ``fine`` is set (DB-enforced).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    class Source(models.TextChoices):
        IN_APP = "in_app", "Issued in app"
        STRIPE_DASHBOARD = "stripe_dashboard", "Issued in Stripe dashboard"

    class ShareDecision(models.TextChoices):
        """What happens to an instructor's or orientor's share already sent through Stripe (#662)."""

        NOT_APPLICABLE = "", "No share had been sent"
        TAKE_BACK = "take_back", "Take the share back from the payee"
        PL_COVERS = "pl_covers", "Past Lives covers it"
        NOT_ASKED = "not_asked", "Past Lives covers it (nobody was asked)"

    registration = models.ForeignKey(
        "classes.Registration",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for class-payment refunds. Exactly one source FK is set per row.",
    )
    orientation_booking = models.ForeignKey(
        "membership.OrientationBooking",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for orientation-payment refunds. Exactly one source FK is set per row.",
    )
    late_fee = models.ForeignKey(
        "billing.LateCancellationFee",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for late cancellation fee refunds (#456). Exactly one source FK is set per row.",
    )
    reservation = models.ForeignKey(
        "membership.EquipmentReservation",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for equipment reservation payment refunds (#749). Exactly one source FK is set per row.",
    )
    sale = models.ForeignKey(
        "sell.Sale",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for piece sale refunds (#1744). Exactly one source FK is set per row.",
    )
    fine = models.ForeignKey(
        "billing.Fine",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="refunds",
        help_text="Set for refunds of a paid fine (#1676). Exactly one source FK is set per row.",
    )
    stripe_refund_id = models.CharField(
        max_length=255,
        blank=True,
        db_index=True,
        help_text=(
            "Stripe re_… refund id. Blank only between row-create and Stripe responding; "
            "unique when set, which makes webhook upserts idempotent."
        ),
    )
    payment_intent_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The Stripe PaymentIntent this refund went to, for a class signup paid with two card charges (#1583). "
            "Blank means the source's own payment (refund_payment_intent_id)."
        ),
    )
    amount_cents = models.PositiveIntegerField(help_text="Amount of THIS refund, in cents.")
    credit_cents = models.PositiveIntegerField(
        default=0,
        help_text=(
            "The part of amount_cents given back as dollar credit, not to the card (#1490 part 4). "
            "It is back on the credit when the row is written, so only the rest goes to Stripe."
        ),
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        help_text="Refund lifecycle status. Card refunds usually succeed synchronously; refund.updated flips late failures.",
    )
    attempt = models.PositiveIntegerField(
        default=1,
        help_text="Attempt counter, bumped by Retry; feeds the fresh idempotency-key suffix.",
    )
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.IN_APP,
        help_text="Where the refund was initiated. Reconciled dashboard refunds get 'Issued in Stripe dashboard'.",
    )
    reason = models.TextField(
        blank=True, help_text="Optional internal note from the refund modal. The payer never sees this."
    )
    failure_reason = models.CharField(
        max_length=500, blank=True, help_text="Stripe's failure reason, for the admin to read."
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who issued the refund in app. Null for webhook-sourced/system refunds.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this refund row was created.")
    settled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Stamped on entering SUCCEEDED or FAILED. Also the 'side effects already fired' "
            "guard: the succeeded-transition effects run exactly once."
        ),
    )
    share_decision = models.CharField(
        max_length=20,
        choices=ShareDecision.choices,
        blank=True,
        default=ShareDecision.NOT_APPLICABLE,
        help_text=(
            "For a refund of a payment whose producer share was already sent through Stripe: the admin's "
            "required choice, or Not asked for a refund nobody could be asked about (Past Lives covers it)."
        ),
    )
    share_reversed_cents = models.PositiveIntegerField(
        default=0,
        help_text="How much of the sent shares Stripe took back from the payees for this refund (``share_reversals``).",
    )
    stripe_transfer_reversal_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "Set once the take back is done: the first Stripe transfer reversal (trr_...) that took a share back "
            "(every one is a ``ShareReversal``), or ``none`` when nothing was left to take."
        ),
    )
    share_reversal_error = models.TextField(
        blank=True,
        default="",
        help_text="Why Stripe refused the take back; Past Lives then covers the refund and the line is flagged.",
    )

    objects = PaymentRefundQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["registration", "status"], name="idx_refund_reg_status"),
            models.Index(fields=["orientation_booking", "status"], name="idx_refund_booking_status"),
            models.Index(fields=["late_fee", "status"], name="idx_refund_late_fee_status"),
            models.Index(fields=["reservation", "status"], name="idx_refund_reservation_status"),
            models.Index(fields=["sale", "status"], name="idx_refund_sale_status"),
            models.Index(fields=["fine", "status"], name="idx_refund_fine_status"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=_one_refund_source(),
                name="ck_refund_one_source",
            ),
            models.UniqueConstraint(
                fields=["stripe_refund_id"],
                condition=~Q(stripe_refund_id=""),
                name="uq_refund_stripe_id",
            ),
        ]

    def __str__(self) -> str:
        return f"${self.amount_cents / 100:.2f} refund for {self.source_object} ({self.get_status_display()})"

    @property
    def card_cents(self) -> int:
        """The part of this refund that goes back to the card through Stripe."""
        return self.amount_cents - self.credit_cents

    @property
    def source_object(self) -> Any:
        """Whichever source row this refund belongs to (Registration, OrientationBooking, LateCancellationFee,
        EquipmentReservation, a piece's Sale or a Fine)."""
        if self.registration_id is not None:
            return self.registration
        if self.orientation_booking_id is not None:
            return self.orientation_booking
        if self.reservation_id is not None:
            return self.reservation
        if self.sale_id is not None:
            return self.sale
        if self.fine_id is not None:
            return self.fine
        return self.late_fee

    @property
    def source_kind(self) -> str:
        """``"class"``, ``"orientation"``, ``"reservation"``, ``"piece"``, ``"fine"`` or ``"late_fee"``: the
        ledger's source vocabulary."""
        if self.registration_id is not None:
            return "class"
        if self.orientation_booking_id is not None:
            return "orientation"
        if self.reservation_id is not None:
            return "reservation"
        if self.sale_id is not None:
            return "piece"
        if self.fine_id is not None:
            return "fine"
        return "late_fee"


# ---------------------------------------------------------------------------
# TransactionAdjustment — per-transaction reconciliation override (Phase 2)
# ---------------------------------------------------------------------------


class TransactionAdjustmentQuerySet(models.QuerySet["TransactionAdjustment"]):
    """Query helpers for reconciliation adjustments."""

    def as_map(self) -> dict[tuple[str, int], TransactionAdjustment]:
        """One-query lookup keyed by ``(source_kind, source_pk)`` so the engine avoids N queries."""
        return {(adj.source_kind, adj.source_pk): adj for adj in self}


class TransactionAdjustment(models.Model):
    """An admin correction to a single transaction's reconciliation treatment.

    Either omits the transaction from the allocation entirely, or (class /
    orientation / reservation only) overrides its split percentages. Tab charges are omit-only
    — a tab charge spans many frozen ``TabEntrySplit`` rows, so re-splitting it
    from here is out of scope.
    """

    class SourceKind(models.TextChoices):
        TAB = "tab", "Tab"
        CLASS = "class", "Class"
        ORIENTATION = "orientation", "Orientation"
        RESERVATION = "reservation", "Reservation"
        CUBBY = "cubby", "Cubby"

    source_kind = models.CharField(
        max_length=20,
        choices=SourceKind.choices,
        help_text="Which payment stream the target transaction lives in.",
    )
    source_pk = models.PositiveIntegerField(
        help_text=(
            "PK of the TabCharge / Registration / OrientationBooking / EquipmentReservation / CubbyPayment "
            "being adjusted."
        ),
    )
    is_omitted = models.BooleanField(
        default=False,
        help_text="When on, the transaction is excluded from the allocation entirely.",
    )
    override_percents = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Null uses the configured split. Otherwise a per-recipient percent map "
            '(e.g. {"instructor": 60, "guild": 20, "pl": 20}) whose keys match the source '
            "kind. Tab charges stay null (omit-only)."
        ),
    )
    reason = models.TextField(
        blank=True,
        default="",
        help_text="Internal note on why this transaction was adjusted. Members never see it.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Who created or last edited this adjustment.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this adjustment was first created.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When this adjustment was last edited.")

    objects = TransactionAdjustmentQuerySet.as_manager()

    class Meta:
        verbose_name = "Transaction Adjustment"
        verbose_name_plural = "Transaction Adjustments"
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(fields=["source_kind", "source_pk"], name="uq_txnadj_source"),
        ]

    def __str__(self) -> str:
        state = "omitted" if self.is_omitted else "adjusted"
        return f"{self.get_source_kind_display()} #{self.source_pk} ({state})"


# ---------------------------------------------------------------------------
# ReconciliationSnapshot — a frozen month-end allocation record (Phase 3)
# ---------------------------------------------------------------------------


class SnapshotTooEarlyError(ValueError):
    """A snapshot asked for before its last day is over (#985): a share falling due later that day would be lost."""


class ReconciliationSnapshot(models.Model):
    """An immutable record of one month's reconciliation allocation.

    Deliberately simpler than ``FundingSnapshot``: taking one emits no event and
    touches no Airtable. It is a plain internal bookkeeping record of what was owed
    to whom for a closed month. The automatic month end one is emailed to the admins
    as the money report (#1830, ``billing.money_report``), once per month
    (:class:`MoneyReportSend`); one taken by hand sends nothing.
    """

    title = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional label, e.g. 'August 2026'.",
    )
    period_start = models.DateField(help_text="First day of the window this snapshot froze.")
    period_end = models.DateField(help_text="Last day of the window this snapshot froze.")
    results = models.JSONField(
        default=dict,
        help_text="The frozen allocation: per-recipient totals, each guild's voting figure, and the split % in force.",
    )
    grand_total_cents = models.PositiveIntegerField(
        default=0,
        help_text="Total net collected in the window, denormalized for the history list.",
    )
    is_auto = models.BooleanField(
        default=False,
        help_text="True when the month-end job took it; False for a manual take.",
    )
    taken_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Who took the snapshot. Null for the automated month-end job.",
    )
    taken_at = models.DateTimeField(auto_now_add=True, help_text="When this snapshot was taken (ordering key).")

    class Meta:
        verbose_name = "Reconciliation Snapshot"
        verbose_name_plural = "Reconciliation Snapshots"
        ordering = ["-taken_at"]

    def __str__(self) -> str:
        return f"Reconciliation {self.period_start:%b %Y} (${self.grand_total_cents / 100:,.2f})"

    @property
    def delete_url(self) -> str:
        """POST target for the confirm-delete modal on the history list."""
        from django.urls import reverse

        return reverse("billing_reconciliation_snapshot_delete", args=[self.pk])

    @classmethod
    def take(
        cls,
        *,
        period_start: Any,
        period_end: Any,
        title: str = "",
        is_auto: bool = False,
        actor: Any | None = None,
        replacing: ReconciliationSnapshot | None = None,
    ) -> ReconciliationSnapshot:
        """Freeze the reconciliation for ``[period_start, period_end]``.

        A create plus one ``SiteActivity`` audit row — no event, no Airtable, unlike
        ``FundingSnapshot.take()``. An automatic one (``is_auto``) enqueues the money report
        email once it commits (#1830, ``billing.money_report.send_money_report``). Refused until ``period_end`` is over in Pacific time
        (``SnapshotTooEarlyError``, #985). It also binds the payout split (#662): in the
        same transaction, every instructor, orientor and manager share in the window gets its
        ``Payout`` row first (``billing.payouts.freeze_split``), and the results are then read
        from those rows, so what the snapshot calls "Sent through Stripe" is what gets sent.
        ``replacing`` is the snapshot a :meth:`retake` is about to delete.
        """
        from core.models import SiteActivity

        from billing.payments_panel import PanelWindow
        from billing.payouts import freeze_split, mark_counted_owed
        from billing.reconciliation import FIRST_TAKEN_KEY, SPLIT_BY_DUE_KEY, build_reconciliation

        first_open_day = period_end + timedelta(days=1)
        if timezone.localdate() < first_open_day:
            raise SnapshotTooEarlyError(
                f"These dates end {period_end:%B} {period_end.day}, so the snapshot can be taken from "
                f"{first_open_day:%B} {first_open_day.day}, {first_open_day.year}. A share can still fall due "
                "before the last day is over."
            )
        window = PanelWindow(start=period_start, end=period_end)
        with transaction.atomic():
            snapshot = cls.objects.create(
                title=title.strip(),
                period_start=period_start,
                period_end=period_end,
                results={},
                grand_total_cents=0,
                is_auto=is_auto,
                taken_by=actor if (actor is not None and getattr(actor, "pk", None)) else None,
            )
            # Freeze the ledger first, then read the results from it (#985): a transfer still
            # failing is given up here and owed by hand, so the snapshot counts it in Owed now
            # rather than freezing it as Stripe retrying, which nobody would then pay.
            freeze_split(snapshot, window)
            result = build_reconciliation(window=window)
            snapshot.results = result.to_snapshot_dict()
            if replacing is not None and SPLIT_BY_DUE_KEY in replacing.results:  # an older one froze no due dates
                first_taken = replacing.results.get(FIRST_TAKEN_KEY, replacing.taken_at.isoformat())
                snapshot.results[FIRST_TAKEN_KEY] = first_taken
            snapshot.grand_total_cents = result.grand_total_cents
            snapshot.save(update_fields=["results", "grand_total_cents"])
            # Every share this snapshot counts in Owed now is owed in its dates only (#985).
            mark_counted_owed(snapshot, result, replacing=replacing)
        SiteActivity.log(SiteActivity.Kind.RECONCILIATION_SNAPSHOT_TAKEN, actor=actor, target=snapshot)
        if is_auto:
            from billing.money_report import send_money_report
            from core.tasks import enqueue_on_commit

            enqueue_on_commit(send_money_report, snapshot.pk)
        return snapshot

    @classmethod
    def latest_for(cls, *, period_start: Any, period_end: Any) -> ReconciliationSnapshot:
        """The snapshot that currently stands for a window: the newest one, as Reconciliation reads it.

        Raises:
            ValueError: No snapshot exists for that window.
        """
        snapshot = cls.objects.filter(period_start=period_start, period_end=period_end).order_by("-taken_at").first()
        if snapshot is None:
            raise ValueError(f"No reconciliation snapshot for {period_start} to {period_end}.")
        return snapshot

    def retake(self, *, actor: Any | None = None) -> ReconciliationSnapshot:
        """Freeze this window again from today's data, keeping this snapshot's guild voting cents (#983).

        The new snapshot is taken while this one still stands, so ``resolve_voting_allocation``
        reads its frozen voting figures rather than projecting fresh ones; this one is then
        deleted in the same transaction. Its title is kept. A share it counted as owed is tied to the new
        snapshot when that counts it too, owed or paid since, or the next open month would ask for it again
        (#1916); one the new snapshot leaves out is free to be owed there. The new one keeps when these dates
        were first frozen, which decides where a share paid since counts (``billing.payouts._owed_at``).

        Returns:
            The new snapshot.
        """
        with transaction.atomic():
            replacement = ReconciliationSnapshot.take(
                period_start=self.period_start,
                period_end=self.period_end,
                title=self.title,
                is_auto=False,
                actor=actor,
                replacing=self,
            )
            self.delete()
        return replacement


class MoneyReportSend(models.Model):
    """The monthly money report went out for one month (#1830): one row per month, never deleted with a snapshot.

    Claimed before the first copy is sent (:meth:`claim`), so a rerun of the job, a second enqueue, or an
    automatic snapshot deleted and taken again for the same month sends nothing more.
    """

    period_start = models.DateField(
        unique=True,
        help_text="First day of the month whose money report was emailed; unique, so each month sends once.",
    )
    claimed_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the report started going out, set before the first copy is sent.",
    )

    class Meta:
        verbose_name = "Money Report Send"
        verbose_name_plural = "Money Report Sends"

    def __str__(self) -> str:
        return f"Money report {self.period_start:%B %Y}"

    @classmethod
    def claim(cls, period_start: Any) -> bool:
        """True only for the one caller that recorded this month; every later caller gets False.

        A crash mid fan out leaves the rest unsent rather than sending anyone the report twice.
        """
        _row, created = cls.objects.get_or_create(period_start=period_start)
        return created


# ---------------------------------------------------------------------------
# LateCancellationFee — what a late self cancel costs, paid through Stripe (#456)
# ---------------------------------------------------------------------------


class LateCancellationFee(models.Model):
    """The fee a member owes for cancelling a confirmed orientation booking or an equipment
    reservation inside the notice window (#456, part 2).

    Money, so it lives with billing; the cancelled rows stay in membership and are reached
    through string foreign keys, the way :class:`PaymentRefund` reaches its sources. Exactly
    one of ``orientation_booking`` / ``reservation`` is set (DB-enforced), and each is a
    OneToOne: the database is the last word on "at most one fee per cancel", behind the
    ``get_or_create`` in :func:`billing.late_fees.charge_if_late`.

    Paid through a hosted Stripe Checkout tagged ``kind=late_cancel_fee``, never the tab.
    An unpaid fee is waived by the governing guild's staff, the governing equipment's
    managers or an admin (:func:`billing.late_fees.waive`); a paid one is refunded from the
    Payments dashboard through the shared refund engine (the ``RefundableSource`` surface
    below), which flips it to ``REFUNDED`` on a full refund.
    """

    class Status(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PAID = "paid", "Paid"
        WAIVED = "waived", "Waived"
        REFUNDED = "refunded", "Refunded"

    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.CASCADE,
        related_name="late_cancellation_fees",
        help_text="Who owes, or paid, the fee.",
    )
    orientation_booking = models.OneToOneField(
        "membership.OrientationBooking",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="late_fee",
        help_text="The cancelled orientation booking this fee is for. Exactly one source is set per row.",
    )
    reservation = models.OneToOneField(
        "membership.EquipmentReservation",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="late_fee",
        help_text="The cancelled equipment reservation this fee is for. Exactly one source is set per row.",
    )
    amount_cents = models.PositiveIntegerField(help_text="The fee in cents, frozen from the policy at cancel time.")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.UNPAID,
        help_text="Where the fee stands: unpaid, paid, waived or refunded.",
    )
    stripe_session_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The newest Stripe Checkout Session minted for this fee, if any.",
    )
    stripe_payment_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The Stripe PaymentIntent that paid the fee; blank until it is paid.",
    )
    checkout_attempts = models.PositiveSmallIntegerField(
        default=0,
        help_text="How many Checkout Sessions have been minted; part of each session's idempotency key.",
    )
    paid_at = models.DateTimeField(null=True, blank=True, help_text="When Stripe confirmed the payment.")
    waived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who waived the fee, when it was waived.",
    )
    waived_reason = models.CharField(max_length=300, blank=True, default="", help_text="Why the fee was waived.")
    waived_at = models.DateTimeField(null=True, blank=True, help_text="When the fee was waived.")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the late cancel created the fee.")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(orientation_booking__isnull=False, reservation__isnull=True)
                    | Q(orientation_booking__isnull=True, reservation__isnull=False)
                ),
                name="ck_latefee_one_source",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_status_display()} late cancellation fee, {self.amount_display}: {self.item_label}"

    @property
    def amount_display(self) -> str:
        """The fee in dollars with cents, e.g. "$15.00"."""
        return f"${Decimal(self.amount_cents) / 100:.2f}"

    @property
    def is_unpaid(self) -> bool:
        return self.status == self.Status.UNPAID

    @property
    def is_paid(self) -> bool:
        return self.status == self.Status.PAID

    @property
    def is_waived(self) -> bool:
        return self.status == self.Status.WAIVED

    @property
    def waived_by_name(self) -> str:
        """Who waived the fee, as staff name them: their staff label, else the account's name or email."""
        user = self.waived_by
        if user is None:
            return ""
        member = getattr(user, "member", None)
        if member is not None:
            return cast(str, member.staff_label)
        return user.get_full_name() or user.email

    @property
    def target(self) -> OrientationBooking | EquipmentReservation:
        """The cancelled booking or reservation; the constraint guarantees exactly one is set."""
        if self.orientation_booking_id is not None:
            return cast("OrientationBooking", self.orientation_booking)
        return cast("EquipmentReservation", self.reservation)

    @property
    def item_label(self) -> str:
        """What was cancelled, in member words: "Lathe orientation, Sat Sep 12" or "CNC Router reservation, Sat Sep 12"."""
        if self.orientation_booking_id is not None:
            booking = cast("OrientationBooking", self.orientation_booking)
            name = f"{booking.orientation_type.name} orientation"
            local = timezone.localtime(booking.slot.starts_at)
        else:
            reservation = cast("EquipmentReservation", self.reservation)
            name = f"{reservation.equipment.name} reservation"
            local = timezone.localtime(reservation.starts_at)
        return f"{name}, {local:%a %b} {local.day}"

    def owner_page_path(self) -> str:
        """The relative hub path of the page the fee belongs to: the guild page or the equipment page."""
        from django.urls import reverse

        if self.orientation_booking_id is not None:
            return cast("OrientationBooking", self.orientation_booking).orientation_type.owner_page_path()
        return reverse("hub_equipment_detail", args=[cast("EquipmentReservation", self.reservation).equipment.slug])

    # --- Refund engine surface (billing.refunds.RefundableSource) -----------

    @property
    def amount_refunded_cents(self) -> int:
        """Sum of succeeded refunds against this fee's payment.

        Iterates ``refunds.all()`` (not an aggregate) so a ``prefetch_related`` caller pays
        no extra query per row, like the orientation booking.
        """
        return sum(r.amount_cents for r in self.refunds.all() if r.status == PaymentRefund.Status.SUCCEEDED)

    @property
    def refundable_cents(self) -> int:
        """Cents still available to refund: the fee minus succeeded refunds.

        Only a paid fee can reach the engine (an unpaid or waived one has no
        ``stripe_payment_id``, which the engine refuses first), so the fee amount is the
        amount collected.
        """
        return self.amount_cents - self.amount_refunded_cents

    @property
    def refund_state(self) -> str:
        """``"none" | "partial" | "full" | "failed"``: the Payments panel's badge vocabulary.

        ``"failed"``: the latest refund attempt is FAILED and no succeeded refund has since
        covered that amount. Mirrors ``OrientationBooking.refund_state``.
        """
        refunds = list(self.refunds.all())  # newest first per PaymentRefund.Meta.ordering
        latest = refunds[0] if refunds else None
        if latest is not None and latest.status == PaymentRefund.Status.FAILED and self.refundable_cents > 0:
            return "failed"
        if self.amount_refunded_cents == 0:
            return "none"
        if self.refundable_cents == 0:
            return "full"
        return "partial"

    @property
    def refund_payment_intent_id(self) -> str:
        """The Stripe PaymentIntent id refunds are issued against (blank until the fee is paid)."""
        return self.stripe_payment_id

    def refund_receipt_context(self) -> dict[str, Any]:
        """The documented context keys the shared refund service reads (see the protocol).

        Both links point at the fee's own hub page: it shows the fee, its state and what it
        was for, and it is the page the cancellation and receipt emails already link.
        """
        from django.urls import reverse

        from billing.late_fees import pay_url

        member = self.member
        return {
            "item_title": f"Late cancellation fee: {self.item_label}",
            "recipient_email": member.primary_email,
            "recipient_name": member.display_name,
            "payer_name": member.staff_label,
            "member": member,
            "manage_url": pay_url(self),
            "in_app_url": reverse("hub_late_fee_detail", args=[self.pk]),
        }

    def on_fully_refunded(self, reason: str, actor: User | None) -> None:
        """Full-refund bookkeeping: the fee becomes REFUNDED and the activity feed says so.

        Lifts nothing: a fee that could be refunded was paid, and a paid fee never blocked
        a booking. A Retry that re-succeeds on a fee already REFUNDED runs this again and
        must not write a second activity row, hence the status guard.
        """
        from core.models import SiteActivity

        if self.status == self.Status.REFUNDED:
            return
        self.status = self.Status.REFUNDED
        self.save(update_fields=["status"])
        SiteActivity.log(
            SiteActivity.Kind.LATE_FEE_REFUNDED,
            actor=actor,
            target=self,
            payload={"item": self.item_label, "reason": reason},
        )

    def issue_refund(
        self, *, amount_cents: int | None = None, reason: str = "", actor: User | None = None
    ) -> PaymentRefund:
        """Send a real Stripe refund for this fee, full when ``amount_cents`` is ``None``.

        Thin delegate: the shared billing-side service owns locking, the Stripe call, the
        ledger row, the receipt email and the full-refund bookkeeping. See
        :func:`billing.refunds.issue_refund` for the exceptions.
        """
        from billing.refunds import issue_refund

        return issue_refund(self, amount_cents=amount_cents, reason=reason, actor=actor)


# ---------------------------------------------------------------------------
# PayoutAccount (#662): a payee's Stripe Express account
# ---------------------------------------------------------------------------


class PayoutAccountQuerySet(models.QuerySet["PayoutAccount"]):
    """Query helpers for payout accounts."""

    def in_active_mode(self) -> PayoutAccountQuerySet:
        """Accounts made under the Stripe mode ``BillingSettings.test_mode`` selects now.

        A test-mode ``acct_`` does not exist in live mode and the reverse, so the other mode's
        rows are kept (flipping back finds them again) but never shown or used.
        """
        return self.filter(livemode=not BillingSettings.load().test_mode)


class PayoutAccount(models.Model):
    """A payee's Stripe Express account: its ID and status, and nothing else (#662).

    Stripe's hosted signup collects the bank account, identity and tax details; no field for
    any of them exists here or anywhere in plfog. A payee is anyone who can teach classes,
    can run orientations or has an earning (``billing.payouts.is_payee``). Test and live mode
    accounts are different Stripe objects, so a member holds at most one row per mode.
    """

    class Status(models.TextChoices):
        NEEDS_INFO = "needs_info", "Stripe needs more info"
        ACTIVE = "active", "Payouts on"
        PAUSED = "paused", "Paused by Stripe"

    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.CASCADE,
        related_name="payout_accounts",
        help_text="The instructor or orientor this Stripe account pays.",
    )
    stripe_account_id = models.CharField(
        max_length=64,
        unique=True,
        help_text="The Stripe Express account (acct_...) that receives this member's shares.",
    )
    livemode = models.BooleanField(
        help_text="True for a live-mode Stripe account, False for one made while Testing Mode was on.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.NEEDS_INFO,
        help_text="Where the account stands with Stripe, from the account.updated webhook or the return from signup.",
    )
    active_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When Stripe first turned payouts on for this account. Only a share paid for after this goes "
            "through Stripe; one paid for earlier stays owed at month end."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the Stripe account was created.")
    updated_at = models.DateTimeField(auto_now=True, help_text="Last time the status was written.")

    objects = PayoutAccountQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["member", "livemode"], name="payout_account_one_per_mode"),
        ]

    def __str__(self) -> str:
        return f"{self.stripe_account_id} ({self.get_status_display()})"

    @property
    def is_connected(self) -> bool:
        """True once Stripe has the payee's details: payouts are on, or Stripe paused them after."""
        return self.status != self.Status.NEEDS_INFO

    @classmethod
    def for_member(cls, member: Member) -> PayoutAccount | None:
        """``member``'s account in the current Stripe mode, or None when they never started signup."""
        return cls.objects.in_active_mode().filter(member=member).first()

    @classmethod
    def open_for(cls, member: Member) -> PayoutAccount:
        """Return ``member``'s account in the current mode, creating the Stripe Express account first if needed.

        The create call carries an idempotency key per member and mode, so a double click (two
        requests racing past the lookup) gets the same ``acct_`` back from Stripe and the
        second insert resolves to the first row through ``get_or_create``.

        Raises:
            stripe.StripeError: Stripe refused to create the account.
        """
        from billing import stripe_utils

        existing = cls.for_member(member)
        if existing is not None:
            return existing
        livemode = not BillingSettings.load().test_mode
        account_id = stripe_utils.create_express_account(
            email=member.primary_email,
            member_pk=member.pk,
            idempotency_key=f"payout-account-{member.pk}-{'live' if livemode else 'test'}",
        )
        account, _created = cls.objects.get_or_create(
            member=member, livemode=livemode, defaults={"stripe_account_id": account_id}
        )
        return account

    @staticmethod
    def status_from_stripe(account: dict[str, Any]) -> PayoutAccount.Status:
        """Map a Stripe Account object to one of the three states the Payouts tab shows.

        Payouts on needs both ``payouts_enabled`` and an active ``transfers`` capability.
        Otherwise an account whose holder finished signup and that Stripe then disabled reads
        Paused; one still in signup, or under Stripe's first review
        (``requirements.pending_verification``), reads Needs info.
        """
        if account["payouts_enabled"] and account["capabilities"]["transfers"] == "active":
            return PayoutAccount.Status.ACTIVE
        disabled_reason = account["requirements"]["disabled_reason"]
        if account["details_submitted"] and disabled_reason and disabled_reason != "requirements.pending_verification":
            return PayoutAccount.Status.PAUSED
        return PayoutAccount.Status.NEEDS_INFO

    def apply_stripe_account(self, account: dict[str, Any]) -> None:
        """Write the status a Stripe Account object implies, saving only when it changed.

        The first move to Payouts on stamps ``active_since``; a later pause keeps it.
        """
        status = self.status_from_stripe(account)
        if status == self.status:
            return
        self.status = status
        fields = ["status", "updated_at"]
        if status == self.Status.ACTIVE and self.active_since is None:
            self.active_since = timezone.now()
            fields.append("active_since")
        self.save(update_fields=fields)

    def refresh_from_stripe(self) -> None:
        """Read the account back from Stripe and apply it: the return from signup does this."""
        from billing import stripe_utils

        self.apply_stripe_account(stripe_utils.retrieve_account(account_id=self.stripe_account_id))

    def onboarding_url(self, *, return_url: str) -> str:
        """A fresh Stripe-hosted signup link that returns to ``return_url`` (also its refresh URL)."""
        from billing import stripe_utils

        return stripe_utils.create_account_link(account_id=self.stripe_account_id, return_url=return_url)

    def dashboard_url(self) -> str:
        """A single use login link to the payee's Stripe Express dashboard."""
        from billing import stripe_utils

        return stripe_utils.create_login_link(account_id=self.stripe_account_id)


# ---------------------------------------------------------------------------
# Payout (#662): one instructor or orientor share, sent through Stripe or owed by hand
# ---------------------------------------------------------------------------

PAYOUT_RETRY_AFTER = timedelta(hours=24)
"""A transfer Stripe rejected is tried again on the first send run this long after the last try."""

PAYOUT_SEND_WINDOW = timedelta(days=3)
"""A share still unsent this long after it fell due (payouts off, Stripe unreachable) is owed by hand instead."""

PAYOUT_LOOKUP_UNREACHABLE = "Stripe could not be reached to check whether this share was already sent."
"""The failure reason (and the one alert) for a stale share whose transfer lookup keeps failing to connect."""


def _stripe_unanswered() -> tuple[type[Exception], ...]:
    """Stripe errors that are no answer at all (connection, timeout, 5xx, rate limit), as opposed to a refusal."""
    import stripe

    return (stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError)


@dataclass(frozen=True)
class TransferPart:
    """One transfer a share is sent in (#1490 part 5): a card part (``certificate_id`` None) or one certificate's.

    ``payment_intent_id`` names a class signup's second card charge (``Registration.balance_payment_id``,
    #1702) for the card part sent from it; blank for the first charge's card part and every credit part.
    """

    certificate_id: int | None
    cents: int
    payment_intent_id: str = ""

    @property
    def key(self) -> tuple[int | None, str]:
        """What tells the parts of one share apart: its certificate pk and its second charge, if any."""
        return (self.certificate_id, self.payment_intent_id)


@dataclass(frozen=True)
class ReversiblePart:
    """One sent transfer of a share and what a refund can still take back from it (#1490 part 5).

    ``transfer`` is the credit part's row, or None for the card part (``Payout.stripe_transfer_id``).
    """

    transfer: PayoutTransfer | None
    stripe_transfer_id: str
    room_cents: int

    @property
    def is_card(self) -> bool:
        """True for a card part: the first charge's (no row) or a second charge's (a row with no certificate, #1702)."""
        return self.transfer is None or self.transfer.certificate_id is None


#: Every source a ``Payout`` can come from; exactly one is set on a row.
PAYOUT_SOURCE_FIELDS = (
    "registration",
    "orientation_booking",
    "reservation",
    "cubby_payment",
    "sale",
    "tour_credit",
    "fine",
)


def _exactly_one_payout_source() -> Q:
    """The check that a ``Payout`` row names exactly one of :data:`PAYOUT_SOURCE_FIELDS`."""
    condition = Q()
    for chosen in PAYOUT_SOURCE_FIELDS:
        condition |= Q(**{f"{name}__isnull": name != chosen for name in PAYOUT_SOURCE_FIELDS})
    return condition


class PayoutQuerySet(models.QuerySet["Payout"]):
    """Query helpers for the payout ledger."""

    def to_send(self, now: datetime) -> PayoutQuerySet:
        """Due rows waiting for a transfer (or a replay of a timed-out one), and failed ones whose retry is due.

        A PENDING row made by a snapshot before its share fell due waits here until ``due_at``.
        """
        return self.filter(
            Q(status=Payout.Status.PENDING, due_at__lte=now)
            | Q(status=Payout.Status.FAILED, attempted_at__lte=now - PAYOUT_RETRY_AFTER)
        )

    def stale(self, now: datetime) -> PayoutQuerySet:
        """PENDING rows more than ``PAYOUT_SEND_WINDOW`` past due, for any reason: they are given up.

        A tour or referral credit an admin chose to send (#1896) counts from the choice: it may have been due for weeks.
        """
        cutoff = now - PAYOUT_SEND_WINDOW
        return self.filter(
            Q(stripe_chosen_at__isnull=True, due_at__lt=cutoff) | Q(stripe_chosen_at__lt=cutoff),
            status=Payout.Status.PENDING,
        )

    def in_current_mode(self) -> PayoutQuerySet:
        """Rows never attempted, or attempted in the Stripe mode Testing Mode selects now.

        A live transfer is invisible to the test key and the reverse, so a row attempted in
        the other mode is neither looked up, sent nor given up until that mode is back.
        """
        return self.filter(Q(livemode__isnull=True) | Q(livemode=not BillingSettings.load().test_mode))

    def needs_attention(self) -> PayoutQuerySet:
        """What the Reconciliation tab flags: transfers Stripe rejected, still retrying or given up.

        A given up share the treasurer marked paid by hand (#1249) is settled, so it is not flagged.
        Nor is a row on an old class site signup (#1003): that share is Not owed, so nothing about it
        needs the treasurer.
        """
        from classes.models import Registration

        return self.filter(
            Q(status=Payout.Status.FAILED)
            | Q(
                status=Payout.Status.OWED_MANUALLY,
                owed_reason=Payout.OwedReason.TRANSFER_FAILED,
                paid_by_hand_at__isnull=True,
            )
            | Q(status=Payout.Status.PENDING, failure_reason=PAYOUT_LOOKUP_UNREACHABLE)
        ).exclude(registration__in=Registration.objects.pre_cms())


class Payout(models.Model):
    """One instructor, orientor, equipment manager or cubby payee share of one paid registration,
    orientation booking, equipment reservation or cubby invoice (#662, reservations #749, cubbies #979),
    a member's labor and parts on one paid fine (#1676), or one $50 tour or referral credit (#1311), which no payment is behind.

    Made by ``billing.payouts.run_payouts`` when the share falls due (48 hours after the first
    session or slot starts, or after payment if that came later). A share that goes through
    Stripe is PENDING until its transfer, then SENT; one that does not is OWED_MANUALLY with
    the reason. The amount is the reconciliation split (``billing.reconciliation.ShareSource``)
    at the moment it fell due. One row per earning, so a rerun can never send twice; the
    Stripe idempotency key is per row and attempt.

    A registration has one row per instructor (#780), all made together when its share falls
    due: those rows' payees, in pk order, are who splits its instructor share from then on, so
    editing the class's instructors later never moves money already recorded.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Transfer failed"
        OWED_MANUALLY = "owed_manually", "Owed at month end"
        TAKEN_BACK = "taken_back", "Taken back"
        NOTHING_DUE = "nothing_due", "Nothing left to send"

    class OwedReason(models.TextChoices):
        NOT_APPLICABLE = "", "Not owed by hand"
        NOT_CONNECTED = "not_connected", "Payouts were not on when this was paid for"
        NOT_THROUGH_STRIPE = "not_through_stripe", "Not paid through Stripe"
        TRANSFER_FAILED = "transfer_failed", "Stripe kept rejecting the transfer"
        AWAITING_CHOICE = "awaiting_choice", "Waiting for an admin to choose how it is paid"

    class PaidAs(models.TextChoices):
        """How a share owed by hand was settled once marked (#1774): cash paid out, or credit on a membership."""

        CASH = "cash", "Paid by hand"
        CREDIT = "credit", "Paid by credit"

    SETTLED_STATUSES = (Status.SENT, Status.TAKEN_BACK)
    """Statuses whose recorded ``due_at`` is final: the transfer happened (#985, ``is_settled``)."""

    registration = models.ForeignKey(
        "classes.Registration",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payouts",
        help_text=(
            "The class registration this share comes from (exactly one source is set). One row per "
            "instructor (#780): a class's instructors split its instructor share evenly."
        ),
    )
    orientation_booking = models.OneToOneField(
        "membership.OrientationBooking",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payout",
        help_text="The orientation booking this share comes from (exactly one source is set).",
    )
    reservation = models.OneToOneField(
        "membership.EquipmentReservation",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payout",
        help_text="The paid equipment reservation this share comes from (#749; exactly one source is set).",
    )
    cubby_payment = models.OneToOneField(
        "membership.CubbyPayment",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payout",
        help_text="The paid cubby invoice whose guild share this is (#979; exactly one source is set).",
    )
    sale = models.ForeignKey(
        "sell.Sale",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payouts",
        help_text=(
            "The piece sale this share comes from (#1484; exactly one source is set). One row per artist: the "
            "artists split their portion of the sale's net by the shares frozen on the sale."
        ),
    )
    tour_credit = models.OneToOneField(
        "billing.TourCredit",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payout",
        help_text=(
            "The $50 tour or referral credit this pays (#1311; exactly one source is set). No payment is behind it, "
            "so its transfer names no charge and comes from the platform's Stripe balance."
        ),
    )
    fine = models.ForeignKey(
        "billing.Fine",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payouts",
        help_text=(
            "The paid fine this share comes from (#1676; exactly one source is set). One row per payee: their labor and "
            "their parts together."
        ),
    )
    payee = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="payouts",
        help_text=(
            "The instructor, orientor, equipment manager, cubby payee, artist or tour credit earner who earned the "
            "share, or who did the work or bought the parts a fine charged for."
        ),
    )
    amount_cents = models.PositiveIntegerField(
        help_text="The share in cents: the reconciliation split when it fell due."
    )
    reversed_cents = models.PositiveIntegerField(
        default=0, help_text="How much of the sent share refunds took back from the payee (transfer reversals)."
    )
    due_at = models.DateTimeField(
        help_text="When the share fell due: 48 hours after the class or slot started, or after payment if later."
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING, help_text="Where the share stands."
    )
    owed_reason = models.CharField(
        max_length=20,
        choices=OwedReason.choices,
        blank=True,
        default=OwedReason.NOT_APPLICABLE,
        help_text="Why an owed share is paid by hand at month end instead of through Stripe.",
    )
    stripe_transfer_id = models.CharField(
        max_length=64, blank=True, default="", help_text="The Stripe transfer (tr_...) once sent."
    )
    failure_reason = models.TextField(
        blank=True, default="", help_text="Stripe's reason for the last rejected transfer."
    )
    attempt = models.PositiveSmallIntegerField(
        default=1, help_text="Transfer attempt number; part of the idempotency key."
    )
    attempted_at = models.DateTimeField(null=True, blank=True, help_text="When the last transfer was tried.")
    sent_at = models.DateTimeField(null=True, blank=True, help_text="When Stripe accepted the transfer.")
    livemode = models.BooleanField(
        null=True,
        blank=True,
        help_text=(
            "The Stripe mode of the last transfer attempt (True live, False test, empty never attempted). "
            "Only the mode Testing Mode selects can look up, send or give up the row."
        ),
    )
    counted_as_stripe_in = models.ForeignKey(
        "billing.ReconciliationSnapshot",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payouts_counted_as_stripe",
        help_text=(
            "The month-end snapshot that counted this share as Sent through Stripe, so the finance lead did not "
            "pay it. If Stripe then rejects it, it is owed by hand at once and flagged with this snapshot."
        ),
    )
    counted_owed_in = models.ForeignKey(
        "billing.ReconciliationSnapshot",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payouts_counted_owed",
        help_text=(
            "The month-end snapshot that counted this share in Owed now (#985). It is owed in that snapshot's "
            "dates only, so no later report asks for it again, even if its class moves."
        ),
    )
    owed_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When Stripe gave up on this share and it became owed by hand (#985). Owed now counts it in the "
            "dates this falls in, since the dates it fell due in may already be closed. Empty when a snapshot "
            "gave it up, which counts it in its own dates."
        ),
    )
    paid_by_hand_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the treasurer marked this owed share paid by hand outside the portal (#1249). Empty while it "
            "is still owed. Only an OWED_MANUALLY row is marked, so the send job never sends it."
        ),
    )
    paid_by_hand_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payouts_marked_paid_by_hand",
        help_text="The admin who marked this share paid by hand (#1249).",
    )
    paid_as = models.CharField(
        max_length=10,
        choices=PaidAs.choices,
        default=PaidAs.CASH,
        help_text=(
            "How the share was settled once ``paid_by_hand_at`` is set (#1774): cash paid by hand, or a tour or "
            "referral credit taken as credit on a membership, which no money left Past Lives for. Means nothing "
            "while the share is unmarked."
        ),
    )
    stripe_chosen_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When an admin last chose Send through Stripe for this tour or referral credit (#1896). Empty on one nobody "
            "chose to send, and on one sent before the choice existed. The send window and the retries count from here, "
            "not from when the credit fell due."
        ),
    )
    stripe_chosen_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payouts_chosen_for_stripe",
        help_text="The admin who last chose Send through Stripe for this credit (#1896).",
    )
    created_at = models.DateTimeField(
        auto_now_add=True, help_text="When this row was made: the share fell due, or a snapshot froze it."
    )

    objects = PayoutQuerySet.as_manager()

    @property
    def is_settled(self) -> bool:
        """True once the recorded ``due_at`` is final (#985): sent through Stripe, counted in a
        snapshot's Owed now, owed by hand after a give up, or paid by hand (#1249). Until then a
        moved class re-dates it."""
        return (
            self.status in self.SETTLED_STATUSES
            or self.counted_owed_in_id is not None
            or self.owed_since is not None
            or self.paid_by_hand_at is not None
        )

    @property
    def is_paid_by_hand(self) -> bool:
        """True once the treasurer marked this owed share paid by hand (#1249)."""
        return self.paid_by_hand_at is not None

    @property
    def is_paid_by_credit(self) -> bool:
        """True once an admin marked this owed tour or referral credit paid by credit (#1774)."""
        return self.is_paid_by_hand and self.paid_as == self.PaidAs.CREDIT

    def mark_paid_by_hand(
        self, *, by: Any, at: datetime, due_at: datetime, amount_cents: int, paid_as: str = PaidAs.CASH
    ) -> None:
        """Set this owed share paid by hand by ``by`` at ``at`` (#1249), as ``paid_as`` (#1774); the caller saves.

        ``billing.payouts.mark_paid_by_hand`` checks the share is in Owed now and saves a batch
        in one query. ``due_at`` is the share's current ``Earning.due_at``: it is recorded so a
        class moved later cannot re-date a share already paid. ``amount_cents`` is what Owed now asked for: a refund or
        a new split since the row was made may have changed it, so from here on the row's amount is what was handed
        over (#1897). Only an unpaid OWED_MANUALLY row is marked.

        Raises:
            ValueError: the row is not owed by hand, or is already marked paid, or ``paid_as`` is credit on a share
                that is not a tour or referral credit.
        """
        if self.status != self.Status.OWED_MANUALLY or self.is_paid_by_hand:
            raise ValueError(f"Payout {self.pk} is not an unpaid share owed by hand.")
        if paid_as == self.PaidAs.CREDIT and self.tour_credit_id is None:
            raise ValueError(f"Payout {self.pk} is not a tour or referral credit, so it cannot be paid by credit.")
        self.paid_by_hand_at = at
        self.paid_by_hand_by = by
        self.paid_as = paid_as
        self.due_at = due_at
        self.amount_cents = amount_cents

    def undo_paid_by_hand(self) -> None:
        """Put a share marked paid by hand, or paid by credit (#1774), back in Owed now (#1249).

        A tour or referral credit goes back in the Billing Administrators' 8 AM digest too (#1896).

        Raises:
            ValueError: the share is not marked paid by hand.
        """
        from billing.notifications import notify_admins_tour_credit_owed

        if not self.is_paid_by_hand:
            raise ValueError(f"Payout {self.pk} is not marked paid by hand.")
        self.paid_by_hand_at = None
        self.paid_by_hand_by = None
        self.paid_as = self.PaidAs.CASH
        self.save(update_fields=["paid_by_hand_at", "paid_by_hand_by", "paid_as"])
        if self.tour_credit_id is not None:
            notify_admins_tour_credit_owed(self, again=timezone.now())

    def choose_stripe(self, *, by: Any, at: datetime) -> None:
        """Hand this owed tour or referral credit to the send job (#1896); the caller holds the row lock and saves.

        One Stripe gave up on before starts a new attempt, and counts as tried, so ``send`` first looks for a transfer
        an earlier attempt may have made: it is never paid twice.

        Raises:
            ValueError: the row is not an unpaid tour or referral credit owed by hand.
        """
        if self.tour_credit_id is None or self.status != self.Status.OWED_MANUALLY or self.is_paid_by_hand:
            raise ValueError(f"Payout {self.pk} is not a tour or referral credit in Owed now.")
        if self.owed_reason == self.OwedReason.TRANSFER_FAILED:
            self.attempt += 1
            self.attempted_at = self.attempted_at or at
        self.status = self.Status.PENDING
        self.owed_reason = self.OwedReason.NOT_APPLICABLE
        self.failure_reason = ""
        self.livemode = None
        self.counted_as_stripe_in = None
        self.stripe_chosen_at = at
        self.stripe_chosen_by = by

    class Meta:
        ordering = ["-due_at"]
        constraints = [
            models.CheckConstraint(
                condition=_exactly_one_payout_source(),
                name="payout_exactly_one_source",
            ),
            models.UniqueConstraint(fields=["registration", "payee"], name="payout_reg_payee_once"),
            models.UniqueConstraint(fields=["sale", "payee"], name="payout_sale_payee_once"),
            models.UniqueConstraint(fields=["fine", "payee"], name="payout_fine_payee_once"),
        ]

    def __str__(self) -> str:
        return f"{self.payee} ${self.amount_cents / 100:.2f} ({self.get_status_display()})"

    @property
    def source(self) -> Any:
        """The registration, orientation booking, equipment reservation, cubby payment, piece sale or fine that paid for
        this share, or the tour credit it pays (#1311)."""
        if self.registration_id is not None:
            return self.registration
        if self.tour_credit_id is not None:
            return self.tour_credit
        if self.reservation_id is not None:
            return self.reservation
        if self.cubby_payment_id is not None:
            return self.cubby_payment
        if self.sale_id is not None:
            return self.sale
        if self.fine_id is not None:
            return self.fine
        return self.orientation_booking

    @property
    def source_kind(self) -> str:
        """``"class"``, ``"orientation"``, ``"reservation"``, ``"cubby"``, ``"piece"``, ``"tour_credit"`` or ``"fine"``:
        the reconciliation source vocabulary."""
        if self.registration_id is not None:
            return "class"
        if self.tour_credit_id is not None:
            return "tour_credit"
        if self.reservation_id is not None:
            return "reservation"
        if self.cubby_payment_id is not None:
            return "cubby"
        if self.sale_id is not None:
            return "piece"
        if self.fine_id is not None:
            return "fine"
        return "orientation"

    @property
    def paid_on(self) -> Any:
        """The date reconciliation files the payment under (its line date)."""
        if self.registration_id is not None:
            return cast("Any", self.registration).confirmed_at
        if self.reservation_id is not None:
            # A reservation's hold is made within its one hour checkout, so its creation stands in for paid at.
            return cast("Any", self.reservation).created_at
        if self.cubby_payment_id is not None:
            return cast("Any", self.cubby_payment).paid_at
        if self.sale_id is not None:
            return cast("Any", self.sale).sold_at
        if self.tour_credit_id is not None:
            # No payment: a credit is filed under when it was recorded (#1311).
            return cast("Any", self.tour_credit).created_at
        if self.fine_id is not None:
            return cast("Any", self.fine).paid_at
        # A bill's paid_at (#1111), else requested_at: OrientationBooking.money_at.
        return cast("Any", self.orientation_booking).money_at

    def send(self, *, retry: bool = False) -> None:
        """Transfer the share to the payee's Stripe account, linked to the original charge.

        First asks Stripe what it already sent for this share (#1920): a crash can roll back every trace of an
        earlier try, so the row alone never proves there was none. If Stripe cannot be asked, nothing is sent and
        the next run asks again.

        Records SENT with the transfer id, or, on a definite rejection, FAILED with Stripe's
        reason (and alerts the billing admins once per share). A connection error, timeout,
        rate limit or 5xx gives no definite answer, so the row stays PENDING on the same
        attempt, and the next run looks before it sends again. The idempotency key ``payout-<pk>-a<attempt>``
        covers a request still on its way when that lookup ran: Stripe replays it, or refuses the key if
        the amount has changed since (``_send_parts``). ``retry`` starts a fresh attempt, for one Stripe rejected.
        """
        import stripe

        try:
            landed = self._ask_stripe(self.amount_cents)
        except _stripe_unanswered():
            return
        except stripe.StripeError:
            self.alert_unsendable()  # a refusal (a rotated key, a revoked permission) will not fix itself
            return
        if self.status == self.Status.SENT:
            return
        if retry:
            self.attempt += 1
        self.attempted_at = timezone.now()
        self.livemode = not BillingSettings.load().test_mode
        self.save(update_fields=["attempt", "livemode"])
        account = PayoutAccount.for_member(self.payee)
        if account is None:
            self._fail("The payee has no payout account in the current Stripe mode.")
            return
        self._send_parts(landed, account.stripe_account_id)

    def transfer_parts(self) -> list[TransferPart]:
        """The transfers this share is sent in (#1490 part 5): the card parts first, then each certificate's, by pk.

        A class signup, a reservation (#1490 part 7) or a piece sale (part 8) paid partly or wholly with
        credit splits the share by how it was paid (``credit_spend.paid_parts``, the last part taking the
        rounding). A class signup paid with two card charges (#1702) splits its card part again, by what
        each charge still holds, the second (balance) charge first, newest first as its refunds (#1583);
        Stripe refuses a transfer larger than the charge it names. Anything else is one card part.
        """
        from billing.credit_spend import paid_parts
        from billing.reconciliation import split_by_weight

        if self.registration_id is not None:
            source: Any = self.registration
        elif self.reservation_id is not None:
            source = self.reservation
        else:
            source = self.sale
        if source is None:
            return [TransferPart(None, self.amount_cents)]
        source = cast("Any", source)
        paid = paid_parts(source)
        two_charges = self.registration_id is not None and bool(source.balance_payment_id)
        if not paid.has_credit and not two_charges:
            return [TransferPart(None, self.amount_cents)]
        weights: list[tuple[TransferPart, int]] = []
        if two_charges:
            for payment_intent_id, cents in source.card_charges_left():
                second = "" if payment_intent_id == source.stripe_payment_id else payment_intent_id
                weights.append((TransferPart(None, 0, second), cents))
        else:
            weights.append((TransferPart(None, 0), paid.card_cents))
        certificates = sorted(
            paid.credit_cents_by_certificate.items(), key=lambda item: (item[0] is None, item[0] or 0)
        )
        weights += [(TransferPart(certificate_id, 0), cents) for certificate_id, cents in certificates]
        weights = [(part, cents) for part, cents in weights if cents > 0]
        if not weights:
            return [TransferPart(None, self.amount_cents)]
        amounts = split_by_weight(self.amount_cents, [cents for _, cents in weights])
        return [
            TransferPart(part.certificate_id, cents, part.payment_intent_id)
            for (part, _), cents in zip(weights, amounts, strict=True)
            if cents > 0
        ]

    def landed_parts(self) -> dict[tuple[int | None, str], str]:
        """The parts Stripe already accepted, by ``TransferPart.key``, with their transfer ids."""
        landed: dict[tuple[int | None, str], str] = {
            (row.certificate_id, row.payment_intent_id): row.stripe_transfer_id for row in self.credit_transfers.all()
        }
        if self.stripe_transfer_id:
            landed[(None, "")] = self.stripe_transfer_id
        return landed

    def reversible_parts(self) -> list[ReversiblePart]:
        """Each sent transfer of this share, card parts first (a second charge's before the first's, newest first,
        #1702), then credit parts, with what a refund can still take back from each."""
        rows = list(self.credit_transfers.order_by("pk"))
        card_sent = self.amount_cents - sum(row.amount_cents for row in rows)
        card_reversed = self.reversed_cents - sum(row.reversed_cents for row in rows)
        first = (
            [ReversiblePart(None, self.stripe_transfer_id, card_sent - card_reversed)]
            if self.stripe_transfer_id
            else []
        )
        by_row = [ReversiblePart(row, row.stripe_transfer_id, row.amount_cents - row.reversed_cents) for row in rows]
        return [part for part in by_row if part.is_card] + first + [part for part in by_row if not part.is_card]

    def _send_parts(self, landed: dict[tuple[int | None, str], int], destination: str) -> None:
        """Send each part Stripe has not accepted yet, then record the share SENT (#1490 part 5).

        ``landed`` is what each part already sent, from Stripe; the rest never takes the share past what is owed now.
        Each part has its own idempotency key and metadata, and lands as soon as Stripe answers, so
        a retry sends only the rest. A credit part is sent from its certificate's charge, under the
        certificate's row lock, and only while the certificate's transfers stay within what it was
        paid (``GiftCertificate.transfer_room_cents``). No answer leaves the row PENDING on the same
        attempt; a refusal is FAILED, retried with only the missing parts.
        """
        import stripe

        unsure: tuple[type[Exception], ...] = (*_stripe_unanswered(), stripe.IdempotencyError)
        sent = dict(landed)
        # No savepoint around the loop: a part that landed stays recorded when a later one is refused, so a
        # retry never sends it again. Called inside ``_send_one``'s transaction, which the certificate lock needs.
        try:
            for part in self.transfer_parts():
                cents = min(part.cents, self.amount_cents - sum(sent.values()))
                if part.key in sent or cents <= 0:
                    continue
                part = replace(part, cents=cents)
                transfer_id, from_charge = self._transfer_part(part, destination)
                self._record_part(part, transfer_id, from_charge=from_charge)
                sent[part.key] = cents
        except unsure as exc:
            if isinstance(exc, stripe.IdempotencyError):
                # An earlier try used this key for another amount, and the lookup found no transfer from it. It may
                # still be on its way, so nothing more is sent now: the next run looks again, then uses a new key.
                self.attempt += 1
            self.status = self.Status.PENDING
            self.failure_reason = getattr(exc, "user_message", None) or str(exc)
            self.save(update_fields=["status", "failure_reason", "attempted_at", "attempt"])
            return
        except (stripe.StripeError, CertificateOverdrawnError) as exc:
            self._fail(getattr(exc, "user_message", None) or str(exc))
            return
        self.amount_cents = sum(sent.values())
        self.mark_sent(self.stripe_transfer_id)

    def _transfer_part(self, part: TransferPart, destination: str) -> tuple[str, bool]:
        """Send one part and return its transfer id and whether it named its charge. Stripe errors propagate.

        The card part, and a credit part its certificate's charge still has room for, go with that
        charge as ``source_transaction``; a card part from a signup's second charge (#1702) names that
        charge, with key ``payout-<pk>-b-a<attempt>`` and the charge in its metadata. A credit part whose charge is used up by earlier transfers
        that refunds since reversed goes from the platform balance instead, so a share is never
        stranded: Stripe's cap on a charge counts reversed transfers (inference from its docs).

        Raises:
            CertificateOverdrawnError: If the part would take its certificate's shares, less what refunds took
                back, past what it was paid.
        """
        from billing import stripe_utils

        if part.certificate_id is None and part.payment_intent_id:
            payment_intent_id = part.payment_intent_id
            key = f"payout-{self.pk}-b-a{self.attempt}"
            metadata = {"payout_pk": str(self.pk), "payment_intent": part.payment_intent_id}
            from_charge = True
        elif part.certificate_id is None:
            # A tour credit (#1311) has no charge behind it, so it is sent from the platform's available balance; a
            # short balance is a definite refusal (balance_insufficient), FAILED and retried like any other.
            from_charge = self.tour_credit_id is None
            payment_intent_id = self.source.stripe_payment_id if from_charge else ""
            key = f"payout-{self.pk}-a{self.attempt}"
            metadata = {"payout_pk": str(self.pk)}
        else:
            certificate = GiftCertificate.objects.select_for_update().get(pk=part.certificate_id)
            if part.cents > certificate.transfer_room_cents():
                raise CertificateOverdrawnError(
                    f"Gift certificate {certificate.pk} cannot pay ${part.cents / 100:.2f} more: its transfers "
                    f"would pass the ${certificate.amount_cents / 100:.2f} it was paid."
                )
            payment_intent_id = certificate.stripe_payment_id
            key = f"payout-{self.pk}-g{certificate.pk}-a{self.attempt}"
            metadata = {"payout_pk": str(self.pk), "certificate_pk": str(certificate.pk)}
            from_charge = part.cents <= certificate.charge_room_cents()
        charge_id = stripe_utils.charge_for_payment_intent(payment_intent_id=payment_intent_id) if from_charge else None
        transfer_id = stripe_utils.create_transfer(
            amount_cents=part.cents,
            destination=destination,
            source_transaction=charge_id,
            idempotency_key=key,
            metadata=metadata,
        )
        return transfer_id, from_charge

    def _record_part(self, part: TransferPart, transfer_id: str, *, from_charge: bool = True) -> None:
        """Keep a part Stripe accepted: the first charge's card part on this row, any other as its own ``PayoutTransfer``.

        A part found by lookup counts as sent from its charge, so the charge's room is never overstated.
        """
        if part.key == (None, ""):
            self.stripe_transfer_id = transfer_id
            self.save(update_fields=["stripe_transfer_id"])
            return
        PayoutTransfer.objects.create(
            payout=self,
            certificate_id=part.certificate_id,
            payment_intent_id=part.payment_intent_id,
            amount_cents=part.cents,
            stripe_transfer_id=transfer_id,
            from_charge=from_charge,
        )

    def _ask_stripe(self, owed_cents: int) -> dict[tuple[int | None, str], int]:
        """Record every transfer Stripe already made for this share (#1920); returns what each part sent, by its key.

        Asked before the share is sent, retried, given up or recorded as nothing due, whatever the row says. The row is
        SENT, at what Stripe sent and when, once every part landed or they come to the ``owed_cents`` owed now:
        a refund since is flagged as one after a payout (``mark_sent``). Stripe answers in full or raises, and
        nothing is written before it has.

        Raises:
            stripe.StripeError: Stripe could not be asked; nothing changed, and the caller sends and writes off nothing.
        """
        from billing import stripe_utils

        found = stripe_utils.find_payout_transfers(payout_pk=self.pk, created_after=self.created_at)
        parts = {part.key: part.cents for part in self.transfer_parts()}
        recorded = self.landed_parts()
        # What the row holds stands even if the lookup did not list it.
        landed = {(row.certificate_id, row.payment_intent_id): row.amount_cents for row in self.credit_transfers.all()}
        if self.stripe_transfer_id:
            landed[(None, "")] = parts.get((None, ""), 0)
        for transfer in found:
            if transfer.part not in recorded:
                part = TransferPart(transfer.certificate_pk, transfer.amount_cents, transfer.payment_intent_id)
                self._record_part(part, transfer.id)
                recorded[transfer.part] = transfer.id
            if recorded[transfer.part] == transfer.id:
                landed[transfer.part] = transfer.amount_cents
        if landed and (parts.keys() <= landed.keys() or sum(landed.values()) >= owed_cents):
            self.amount_cents = sum(landed.values())
            self.livemode = not BillingSettings.load().test_mode
            made = [transfer.sent_at for transfer in found if recorded[transfer.part] == transfer.id]
            self.mark_sent(self.stripe_transfer_id, max(made, default=None))
        return landed

    def _keep_retrying(self, reason: str) -> None:
        """A share part of which Stripe already sent is never owed by hand: it stays FAILED and Stripe retries the rest.

        Owing it by hand would ask the treasurer for the whole share when the payee already has part
        of it, so the send job keeps retrying the missing parts and the admins are alerted (once).
        """
        from billing.notifications import notify_admins_payout_failed

        self.status = self.Status.FAILED
        self.attempted_at = (
            self.attempted_at or timezone.now()
        )  # a cut off try left none (#1920); retries count from it
        self.failure_reason = (
            f"{reason} Part of this share was already sent, so Stripe keeps retrying the rest.".strip()
        )
        self.save(update_fields=["status", "failure_reason", "attempted_at"])
        notify_admins_payout_failed(self)

    def mark_sent(self, transfer_id: str, sent_at: datetime | None = None) -> None:
        """Record the share as sent with Stripe's transfer id, and flag any refund that landed while it was in flight.

        ``sent_at`` is when Stripe made a transfer found later (#1920); None is now.
        """
        self.status = self.Status.SENT
        self.stripe_transfer_id = transfer_id  # blank on a share credit paid in full (#1490 part 5)
        self.sent_at = sent_at or timezone.now()
        self.failure_reason = ""
        self.save(
            update_fields=[
                "status",
                "amount_cents",
                "livemode",
                "stripe_transfer_id",
                "sent_at",
                "failure_reason",
                "attempted_at",
            ]
        )
        from billing.payouts import flag_refunds_past_a_send

        flag_refunds_past_a_send(self)

    def _fail(self, reason: str) -> None:
        """Record a definite rejection and alert the billing admins (once per share).

        A share a snapshot already counted as Sent through Stripe is owed by hand at once
        instead of retrying: the finance lead did not pay it, and a later retry landing after
        they do would pay it twice. The alert and the Reconciliation row name the snapshot.
        """
        from billing.notifications import notify_admins_payout_failed

        if self.counted_as_stripe_in_id is not None:
            # No lookup needed: ``send`` asked Stripe under this same lock, and this attempt was refused outright.
            self.give_up(reason, lookup=False)
            return
        self.failure_reason = reason
        self.status = self.Status.FAILED
        self.save(update_fields=["status", "failure_reason", "attempted_at"])
        notify_admins_payout_failed(self)

    def alert_unsendable(self) -> None:
        """A waiting share Stripe refuses a lookup for, or a stale one it cannot be asked about: flag it and alert
        the admins, once.

        It stays PENDING (a transfer may have landed, so it cannot be owed by hand yet) and
        shows on the Reconciliation tab until a lookup gets an answer. A FAILED one is flagged already.
        """
        from billing.notifications import notify_admins_payout_failed

        if self.status != self.Status.PENDING or self.failure_reason == PAYOUT_LOOKUP_UNREACHABLE:
            return
        self.failure_reason = PAYOUT_LOOKUP_UNREACHABLE
        self.save(update_fields=["failure_reason"])
        notify_admins_payout_failed(self)

    def retry(self) -> None:
        """Try a rejected transfer again under a fresh attempt number (a new idempotency key)."""
        self.send(retry=True)

    def hold_unsent(self, due_at: datetime | None) -> None:
        """Hold back a share whose class moved later or has nothing left to pay (#993), unless it landed.

        First asks Stripe whether an earlier attempt landed after all: ``send`` runs inside the
        caller's row lock, so a crash rolls back ``attempted_at`` though the transfer may exist. If it
        landed, the row is SENT. Only a definite "no transfer" holds it back: ``due_at`` re-dates it to
        its class's new date, or None records NOTHING_DUE, the one way a row becomes that. A share part of which
        landed is never NOTHING_DUE: with nothing left to pay it is SENT at that part (#1920).

        Raises:
            stripe.StripeError: the lookup got no answer or was refused; nothing changed.
        """
        self._ask_stripe(0 if due_at is None else self.amount_cents)
        if self.status == self.Status.SENT:
            return
        if due_at is not None:
            self.due_at = due_at
            self.failure_reason = ""  # a lookup that could not reach Stripe flagged it; this one answered
            self.save(update_fields=["due_at", "failure_reason"])
            return
        self.status = self.Status.NOTHING_DUE
        self.save(update_fields=["status"])

    def give_up(self, reason: str = "", *, lookup: bool = True, by_snapshot: bool = False) -> bool:
        """Stop trying: the finance lead pays the share by hand, and it is never sent again.

        First asks Stripe whether an earlier attempt landed after all (``lookup``); if it did,
        the row is SENT instead and this returns False. Otherwise the row is OWED_MANUALLY,
        keeps ``reason`` as what went wrong, and the billing admins are alerted once (the alert
        and the Reconciliation row name the snapshot that counted it as Stripe, if one did).

        A lookup that gets no answer, or that Stripe refuses (a rotated key), stops the give up: the share may
        have been sent (#1920). ``lookup`` is False only for a caller that asked under this same lock.

        ``owed_since`` records when it became owed by hand, so Owed now counts it in the dates of
        the give up rather than in dates that may already be snapshotted (#985). A give up by a
        month-end snapshot (``by_snapshot``) leaves it empty: that snapshot counts it itself.

        Raises:
            stripe.StripeError: the lookup got no answer or was refused; nothing changed.
        """
        from billing.notifications import notify_admins_payout_failed

        # Look up even a row with no recorded attempt: ``send`` runs inside the caller's row lock,
        # so a crash during the transfer call rolls back ``attempted_at`` though the transfer may
        # have landed (#662, carried into part 3).
        if lookup:
            self._ask_stripe(self.amount_cents)
            if self.status == self.Status.SENT:
                return False
        if self.landed_parts():
            # Only a share sent in parts gets here (a card only share that landed is SENT already): #1490 part 5.
            self._keep_retrying(reason)
            return False
        self.status = self.Status.OWED_MANUALLY
        self.owed_reason = self.OwedReason.TRANSFER_FAILED
        self.owed_since = None if by_snapshot else timezone.now()
        if reason:
            self.failure_reason = reason
        self.save(update_fields=["status", "owed_reason", "failure_reason", "attempted_at", "owed_since"])
        notify_admins_payout_failed(self, owed=True)
        if self.tour_credit_id is not None:
            from billing.notifications import notify_admins_tour_credit_owed

            # And in the 8 AM digest until it is paid (#1311), again if an admin had chosen Stripe for it (#1896).
            notify_admins_tour_credit_owed(self, again=self.stripe_chosen_at)
        return True


class TourCredit(models.Model):
    """$50 owed to a member because someone they toured or referred joined Past Lives (#1311).

    Money owed to the earner, never a balance to spend: not the :class:`Credit` ledger (#1490). One
    tour credit and one referral credit per new member at most, ever; a later cancellation leaves it.
    """

    #: Every credit is a fixed $50, never a share of a payment.
    AMOUNT_CENTS = 5000

    class Kind(models.TextChoices):
        TOUR = "tour", "Tour credit"
        REFERRAL = "referral", "Referral credit"

    class MatchedBy(models.TextChoices):
        """How the new member's tour was found."""

        EMAIL = "email", "Email"
        ACCOUNT = "account", "Account"
        NAME = "name", "Full name"
        PHONE = "phone", "Phone"
        ADMIN = "admin", "Picked by an admin"

    class Origin(models.TextChoices):
        JOINED = "joined", "Joined"
        BACKFILL = "backfill", "Backfill"
        ADMIN = "admin", "Added by an admin"

    kind = models.CharField(max_length=10, choices=Kind.choices, help_text="Tour credit or referral credit.")
    earner = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="tour_credits_earned",
        help_text="Who is owed the $50: the tour's guide, or the member the visitor named as referring them.",
    )
    new_member = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="tour_credits_given",
        help_text="The member whose joining earned this credit.",
    )
    tour = models.ForeignKey(
        "tours.TourBooking",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tour_credits",
        help_text="The attended tour the new member took. Blank only if that booking was later deleted.",
    )
    matched_by = models.CharField(
        max_length=10,
        choices=MatchedBy.choices,
        help_text="How the new member's tour was found: their email, their account, their full name or their phone, or an admin picked them (#1711).",
    )
    amount_cents = models.PositiveIntegerField(default=AMOUNT_CENTS, help_text="What is owed, in cents: always $50.")
    origin = models.CharField(
        max_length=10,
        choices=Origin.choices,
        help_text="Recorded when the member joined, by backfill_tour_credits for someone who joined before, or by an admin (#1711).",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the credit was recorded.")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["new_member", "kind"], name="tourcredit_one_per_kind"),
            models.CheckConstraint(condition=models.Q(amount_cents__gt=0), name="tourcredit_amount_positive"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} ${self.amount_cents / 100:.2f} to {self.earner} for {self.new_member}"

    @property
    def line_text(self) -> str:
        """What the credit is for, where it is listed (#1311): "Tour credit: toured Olivia V., joined Nov 30" or
        "Referral credit: referred Olivia V.". The join date is the member's, else when the credit was recorded."""
        name = self.new_member.short_name
        if self.kind == self.Kind.REFERRAL:
            return f"Referral credit: referred {name}"
        joined = self.new_member.join_date or timezone.localdate(self.created_at)
        return f"Tour credit: toured {name}, joined {joined:%b} {joined.day}"


class CertificateOverdrawnError(Exception):
    """A credit part would take its certificate's transfers past what the certificate was paid (#1490 part 5)."""


class ShareReversal(models.Model):
    """One sent share a refund took back from its payee: a Stripe transfer reversal (#780).

    A class with two instructors sent two shares, so one refund reverses two transfers. Each
    is recorded as it lands, so a retry after one landed and the other got no answer reverses
    only the other. ``PaymentRefund.share_reversed_cents`` is the sum of a refund's rows.
    """

    refund = models.ForeignKey(
        "billing.PaymentRefund",
        on_delete=models.PROTECT,
        related_name="share_reversals",
        help_text="The refund whose part of the share was taken back.",
    )
    payout = models.ForeignKey(
        Payout,
        on_delete=models.PROTECT,
        related_name="reversals",
        help_text="The sent share it was taken back from.",
    )
    transfer = models.ForeignKey(
        "billing.PayoutTransfer",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversals",
        help_text=(
            "The credit part's transfer it was taken back from (#1490 part 5); blank for the card part, "
            "Payout.stripe_transfer_id."
        ),
    )
    stripe_transfer_reversal_id = models.CharField(
        max_length=64, help_text="The Stripe transfer reversal (trr_...) that took it back."
    )
    amount_cents = models.PositiveIntegerField(help_text="How much of this share the refund took back, in cents.")
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the reversal was recorded.")

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["refund", "payout"], condition=Q(transfer__isnull=True), name="share_reversal_once"
            ),
            models.UniqueConstraint(
                fields=["refund", "transfer"], condition=Q(transfer__isnull=False), name="share_reversal_part_once"
            ),
        ]

    def __str__(self) -> str:
        return f"${self.amount_cents / 100:.2f} taken back from payout {self.payout_id} for refund {self.refund_id}"


# ---------------------------------------------------------------------------
# StripeFeeRecord and StripeFeeRefund (#984)
# ---------------------------------------------------------------------------

STRIPE_FEE_STUCK_AFTER_READS = 7
"""Failed daily reads after which a pending record counts as stuck, and the job alerts."""


def _readable_q(prefix: str, *, live: bool) -> Q:
    """Rows a run in live (or test) mode may read: a live run reads live and unknown rows, a test run test rows only.

    Unknown rows were found by the backfill, not a webhook, and payments are live in production;
    reading them with test keys would mark every real payment not found.
    """
    if live:
        return Q(**{f"{prefix}livemode": True}) | Q(**{f"{prefix}livemode__isnull": True})
    return Q(**{f"{prefix}livemode": False})


class PayoutTransfer(models.Model):
    """One credit part of a payee's share, sent from the gift certificate whose money paid it (#1490 part 5).

    Or, with no certificate, the card part sent from a class signup's second card charge
    (``Registration.balance_payment_id``, #1702): the first charge's part stays on
    ``Payout.stripe_transfer_id``. Exactly one of ``certificate`` and ``payment_intent_id`` is set.

    A class paid partly or wholly with credit pays its payees their full share: the card part goes
    from the class's own charge (``Payout.stripe_transfer_id``, as for any card payment) and each
    certificate's part from that certificate's charge, so a transfer never passes the charge it
    draws on. A row is written only once Stripe accepted its transfer, so the rows are the parts
    that landed; ``Payout.send`` sends the rest. A certificate's rows, less what refunds took back,
    never sum past its amount (``GiftCertificate.transfer_room_cents``, checked under the
    certificate's row lock), so credit a refund gave back can pay a share again.
    """

    payout = models.ForeignKey(
        Payout,
        on_delete=models.PROTECT,
        related_name="credit_transfers",
        help_text="The share this is one credit part of.",
    )
    certificate = models.ForeignKey(
        "billing.GiftCertificate",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payout_transfers",
        help_text="The gift certificate whose Stripe charge this part was sent from; blank on a second charge's part.",
    )
    payment_intent_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "The class signup's second card charge (balance_payment_id) this card part was sent from (#1702); "
            "blank on a certificate's part."
        ),
    )
    amount_cents = models.PositiveIntegerField(help_text="What this part sent, in cents.")
    stripe_transfer_id = models.CharField(max_length=64, help_text="The Stripe transfer (tr_...) that sent it.")
    reversed_cents = models.PositiveIntegerField(
        default=0, help_text="How much of this part refunds took back from the payee (transfer reversals)."
    )
    from_charge = models.BooleanField(
        default=True,
        help_text=(
            "True when sent with the certificate's charge as its source_transaction. False when the charge had "
            "no room left (Stripe caps a charge's transfers at its amount, reversals or not) and the part was "
            "sent from the platform balance, which the certificate's money reached long before."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When Stripe accepted the transfer.")

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["payout", "certificate"], name="payout_transfer_once"),
            models.UniqueConstraint(
                fields=["payout", "payment_intent_id"],
                condition=Q(certificate__isnull=True),
                name="payout_transfer_charge_once",
            ),
            models.CheckConstraint(
                condition=(Q(certificate__isnull=False) & Q(payment_intent_id=""))
                | (Q(certificate__isnull=True) & ~Q(payment_intent_id="")),
                name="payout_transfer_one_source",
            ),
        ]

    def __str__(self) -> str:
        source = f"certificate {self.certificate_id}" if self.certificate_id is not None else self.payment_intent_id
        return f"${self.amount_cents / 100:.2f} of payout {self.payout_id} from {source}"


class StripeFeeRecordQuerySet(models.QuerySet["StripeFeeRecord"]):
    """Filters over fee records."""

    def pending(self) -> StripeFeeRecordQuerySet:
        """Records still waiting on Stripe: never read, or sent back after a refund."""
        return self.filter(status=StripeFeeRecord.Status.PENDING)

    def stuck(self) -> StripeFeeRecordQuerySet:
        """Pending records whose reads have failed for a week of daily runs."""
        return self.pending().filter(attempts__gte=STRIPE_FEE_STUCK_AFTER_READS)

    def readable(self, *, live: bool) -> StripeFeeRecordQuerySet:
        """Records a run in this Stripe mode may read; see :func:`_readable_q`."""
        return self.filter(_readable_q("", live=live))

    def awaiting_payout(self, now: datetime) -> StripeFeeRecordQuerySet:
        """Recorded payments whose money is available but not yet matched to a Stripe payout."""
        return self.filter(
            status=StripeFeeRecord.Status.RECORDED,
            stripe_payout_id="",
            available_on__lte=now,
        ).exclude(stripe_balance_transaction_id="")

    def by_payment_intent(self, payment_intent_ids: list[str]) -> dict[str, StripeFeeRecord]:
        """The records for ``payment_intent_ids``, keyed by PaymentIntent id, in one query."""
        return {
            record.stripe_payment_intent_id: record
            for record in self.filter(stripe_payment_intent_id__in=payment_intent_ids)
        }


class StripeFeeRecord(models.Model):
    """What Stripe kept and paid out for one payment's charge (#984): its fee, its net and its payout.

    One row per paid PaymentIntent, the id every payment source already stores
    (``Registration.stripe_payment_id``, ``TabCharge.stripe_payment_intent_id`` and the
    orientation, reservation and late fee equivalents), so no payment model carries a fee
    column. Its refunds settle on their own balance transactions, often in a later payout, so
    each is a :class:`StripeFeeRefund` row with its own payout id; ``refunded_cents`` and
    ``refund_fee_cents`` here are their totals. Summing charge rows and refund rows by payout
    gives that payout's bank deposit (disputes aside).

    A webhook or the ``sync_stripe_fees`` job adds the row as pending; the job reads Stripe and
    records it, then stamps payouts. A Stripe outage only leaves the row pending: confirming
    the payment never waits on it. Only a recorded row's amounts are trusted; a pending one
    reads as unknown, never as a zero fee.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting on Stripe"
        RECORDED = "recorded", "Recorded"
        NOT_FOUND = "not_found", "Not on either Stripe account"

    class Account(models.TextChoices):
        ACTIVE = "active", "Current Stripe account"
        PREVIOUS = "previous", "Previous Stripe account"

    stripe_payment_intent_id = models.CharField(
        max_length=255,
        unique=True,
        help_text="The Stripe PaymentIntent this record is for; the id the payment's own row stores.",
    )
    livemode = models.BooleanField(
        null=True,
        blank=True,
        help_text="Whether the payment is a live (not test) Stripe payment, from its webhook; unknown when the backfill found it.",
    )
    stripe_charge_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The Stripe charge behind the PaymentIntent; blank until Stripe has been read.",
    )
    stripe_balance_transaction_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The charge's Stripe balance transaction, which carries the fee and names the payout.",
    )
    account = models.CharField(
        max_length=20,
        choices=Account.choices,
        blank=True,
        default="",
        help_text="Which Stripe account holds the payment; blank until Stripe has been read.",
    )
    amount_cents = models.IntegerField(
        null=True, blank=True, help_text="What Stripe charged, in cents; null until Stripe has been read."
    )
    fee_cents = models.IntegerField(
        null=True, blank=True, help_text="What Stripe kept as its fee on the charge, in cents; null means unknown."
    )
    net_cents = models.IntegerField(
        null=True, blank=True, help_text="The charge less Stripe's fee, in cents; null means unknown."
    )
    refunded_cents = models.PositiveIntegerField(
        default=0, help_text="The total of the payment's succeeded refunds, in cents."
    )
    refund_fee_cents = models.IntegerField(
        default=0,
        help_text="Stripe's fee change on those refunds, in cents; negative when Stripe gave part of its fee back.",
    )
    available_on = models.DateTimeField(
        null=True, blank=True, help_text="When Stripe makes the charge's money available for a payout."
    )
    stripe_payout_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The Stripe payout that carried the charge to the bank; blank until it is paid out.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        help_text="Whether Stripe has been read for this payment, or holds no such payment.",
    )
    attempts = models.PositiveSmallIntegerField(
        default=0, help_text="How many reads have failed or found nothing ready since the record was last pending."
    )
    last_error = models.CharField(
        max_length=500, blank=True, default="", help_text="Why the last read did not record the fee."
    )
    last_attempt_at = models.DateTimeField(null=True, blank=True, help_text="When Stripe was last read for it.")
    refresh_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a refund webhook last asked for a re-read, by the database clock; a read that started before it is not recorded.",
    )
    read_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the job last started reading Stripe for it, by the database clock, so one clock decides a race with a refund.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the record was added.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When the record last changed.")

    objects = StripeFeeRecordQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status"], name="stripefee_status_idx"),
            models.Index(fields=["stripe_balance_transaction_id"], name="stripefee_balance_txn_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    ~Q(status="recorded")
                    | Q(amount_cents__isnull=False, fee_cents__isnull=False, net_cents__isnull=False)
                ),
                name="ck_stripefee_recorded_amounts",
            ),
        ]

    def __str__(self) -> str:
        return f"Stripe fee record for {self.stripe_payment_intent_id} ({self.get_status_display()})"

    @property
    def fee_after_refunds_cents(self) -> int | None:
        """Everything Stripe kept on this payment, refunds included; None unless recorded."""
        if self.status != self.Status.RECORDED or self.fee_cents is None:
            return None
        return self.fee_cents + self.refund_fee_cents

    @property
    def net_after_refunds_cents(self) -> int | None:
        """What this payment left in the Stripe balance after fees and refunds; None unless recorded."""
        if self.status != self.Status.RECORDED or self.net_cents is None:
            return None
        return self.net_cents - self.refunded_cents - self.refund_fee_cents

    def start_read(self) -> None:
        """Stamp the database's clock before asking Stripe, so :meth:`record` can tell whether a refund overtook the read."""
        type(self).objects.filter(pk=self.pk).update(read_started_at=Now())

    def record(self, settlement: ChargeSettlement, *, now: datetime) -> bool:
        """Store what Stripe answered and mark the record recorded; returns False when the read went stale.

        Stale means no :meth:`start_read` stamp, or a refund webhook asked for a re-read at or
        after it; both stamps come from the database clock, so web and job clock skew cannot
        decide. A stale read writes nothing and the record stays pending for the next run.
        Only the fields this read owns are written, so a payout id another process stamped is
        never blanked. Refund rows are upserted by refund id, keeping their payout ids, and
        never deleted: a refund that failed after settling stays, marked failed, with its
        reversal's own balance transaction.
        """
        with transaction.atomic():
            written = (
                type(self)
                .objects.filter(pk=self.pk, read_started_at__isnull=False)
                .filter(Q(refresh_requested_at__isnull=True) | Q(refresh_requested_at__lt=F("read_started_at")))
                .update(
                    account=settlement.account,
                    stripe_charge_id=settlement.charge_id,
                    stripe_balance_transaction_id=settlement.balance_transaction_id,
                    amount_cents=settlement.amount_cents,
                    fee_cents=settlement.fee_cents,
                    net_cents=settlement.net_cents,
                    available_on=settlement.available_on,
                    refunded_cents=settlement.refunded_cents,
                    refund_fee_cents=settlement.refund_fee_cents,
                    status=self.Status.RECORDED,
                    attempts=0,
                    last_error="",
                    last_attempt_at=now,
                    updated_at=now,
                )
            )
            if not written:
                return False
            for refund in settlement.refunds:
                StripeFeeRefund.objects.update_or_create(
                    stripe_refund_id=refund.refund_id,
                    defaults={
                        "record": self,
                        "status": StripeFeeRefund.Status.FAILED if refund.failed else StripeFeeRefund.Status.SUCCEEDED,
                        "stripe_balance_transaction_id": refund.balance_transaction_id,
                        "amount_cents": refund.amount_cents,
                        "fee_cents": refund.fee_cents,
                        "net_cents": refund.net_cents,
                        "available_on": refund.available_on,
                        "failure_balance_transaction_id": refund.failure_balance_transaction_id,
                        "failure_amount_cents": refund.failure_amount_cents,
                        "failure_fee_cents": refund.failure_fee_cents,
                        "failure_net_cents": refund.failure_net_cents,
                        "failure_available_on": refund.failure_available_on,
                    },
                )
        self.refresh_from_db()
        return True

    def note_failed_read(self, reason: str, now: datetime) -> None:
        """Keep the record pending after a read that failed or found nothing ready, for a later retry."""
        self.attempts += 1
        self.last_error = reason[:500]
        self.last_attempt_at = now
        self.save(update_fields=["attempts", "last_error", "last_attempt_at", "updated_at"])

    def note_unreadable(self, reason: str, now: datetime) -> None:
        """Keep the record pending because no configured account can settle it; not a failure, so not counted."""
        self.last_error = reason[:500]
        self.last_attempt_at = now
        self.save(update_fields=["last_error", "last_attempt_at", "updated_at"])

    def mark_not_found(self, now: datetime) -> None:
        """Neither Stripe account holds this PaymentIntent: daily runs stop asking; --backfill asks again."""
        self.status = self.Status.NOT_FOUND
        self.last_error = "Neither Stripe account has this payment."
        self.last_attempt_at = now
        self.save(update_fields=["status", "last_error", "last_attempt_at", "updated_at"])

    @classmethod
    def add_pending(cls, payment_intent_id: str, *, livemode: bool | None = None) -> None:
        """Add a pending record for a paid PaymentIntent; an existing one only learns its mode if it had none."""
        cls.objects.get_or_create(stripe_payment_intent_id=payment_intent_id, defaults={"livemode": livemode})
        if livemode is not None:
            cls.objects.filter(stripe_payment_intent_id=payment_intent_id, livemode__isnull=True).update(
                livemode=livemode
            )

    @classmethod
    def refresh(cls, payment_intent_id: str) -> int:
        """Send a payment back to pending so its refunds are read again, whatever its state; returns rows changed.

        Stamping ``refresh_requested_at`` with the database clock makes a read already in flight
        go stale, so a refund landing mid-read is never lost. Payout ids stay: a refund never
        moves the charge.
        """
        return cls.objects.filter(stripe_payment_intent_id=payment_intent_id).update(
            status=cls.Status.PENDING, attempts=0, last_error="", refresh_requested_at=Now(), updated_at=Now()
        )


class StripeFeeRefundQuerySet(models.QuerySet["StripeFeeRefund"]):
    """Filters over refund settlement rows."""

    def readable(self, *, live: bool) -> StripeFeeRefundQuerySet:
        """Refunds a run in this Stripe mode may match to payouts, by their payment's mode."""
        return self.filter(_readable_q("record__", live=live))

    def awaiting_payout(self, now: datetime) -> StripeFeeRefundQuerySet:
        """Refunds whose debit is due in a payout but not yet matched to one."""
        return self.filter(stripe_payout_id="", available_on__lte=now)

    def awaiting_failure_payout(self, now: datetime) -> StripeFeeRefundQuerySet:
        """Failed refunds whose reversal credit is due in a payout but not yet matched to one."""
        return self.filter(
            status=StripeFeeRefund.Status.FAILED, failure_payout_id="", failure_available_on__lte=now
        ).exclude(failure_balance_transaction_id="")


class StripeFeeRefund(models.Model):
    """One settled refund's own balance transaction (#984), so it lands in the payout that really carried it.

    Amounts are signed as Stripe's balance shows them: a refund takes money out, so
    ``amount_cents`` and ``net_cents`` are negative, and ``fee_cents`` is negative when Stripe
    gave part of its fee back. A refund that fails after settling keeps that debit, in the
    payout that took it, and adds its reversal's credit (the ``failure_*`` fields, positive)
    in whichever payout returned it, so every payout still sums to its deposit.
    """

    class Status(models.TextChoices):
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed after it settled"

    record = models.ForeignKey(
        StripeFeeRecord,
        on_delete=models.CASCADE,
        related_name="refunds",
        help_text="The payment this refund came out of.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.SUCCEEDED,
        help_text="Whether the refund stands, or failed after settling and Stripe credited the money back.",
    )
    stripe_refund_id = models.CharField(max_length=255, unique=True, help_text="The Stripe refund.")
    stripe_balance_transaction_id = models.CharField(
        max_length=255, help_text="The refund's Stripe balance transaction, which names its payout."
    )
    amount_cents = models.IntegerField(help_text="The refund's balance effect in cents; negative.")
    fee_cents = models.IntegerField(
        help_text="Stripe's fee change on the refund in cents; negative when fee came back."
    )
    net_cents = models.IntegerField(help_text="The refund's net balance effect in cents; negative.")
    available_on = models.DateTimeField(help_text="When the refund's balance effect is due in a payout.")
    stripe_payout_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The Stripe payout the refund was taken from; blank until it is paid out.",
    )
    failure_balance_transaction_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="A failed refund's reversal balance transaction, which names the payout that returned the money.",
    )
    failure_amount_cents = models.IntegerField(
        null=True, blank=True, help_text="The reversal's balance effect in cents; positive. Null unless failed."
    )
    failure_fee_cents = models.IntegerField(
        null=True, blank=True, help_text="Stripe's fee change on the reversal in cents. Null unless failed."
    )
    failure_net_cents = models.IntegerField(
        null=True, blank=True, help_text="The reversal's net balance effect in cents; positive. Null unless failed."
    )
    failure_available_on = models.DateTimeField(
        null=True, blank=True, help_text="When the reversal's credit is due in a payout. Null unless failed."
    )
    failure_payout_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The Stripe payout that returned the failed refund's money; blank until it is paid out.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the refund was first recorded.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When the refund row last changed.")

    objects = StripeFeeRefundQuerySet.as_manager()

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["stripe_balance_transaction_id"], name="stripefeeref_balance_txn_idx"),
            models.Index(fields=["failure_balance_transaction_id"], name="stripefeeref_failure_txn_idx"),
        ]

    def __str__(self) -> str:
        return f"Stripe refund settlement {self.stripe_refund_id}"


# ---------------------------------------------------------------------------
# Credit: one ledger for dollar credit and hours credit on one item (#1490, #787)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditHolder:
    """One line of the Who Has Credit list (#787): a member, their hours balance on the item, and the latest grant."""

    member: Member
    minutes: int
    note: str
    granted_at: datetime

    @property
    def hours_label(self) -> str:
        """The balance as a pill reads it: "2h"."""
        from membership.models import credit_hours_short

        return credit_hours_short(self.minutes)


def dollars_label(cents: int) -> str:
    """Cents as My Tab writes money: 4000 -> "$40.00", 123456 -> "$1,234.56"."""
    return f"${cents / 100:,.2f}"


def hours_label(minutes: int) -> str:
    """Hours credit in words (#1490 part 3): 120 -> "2 hrs", 90 -> "1.5 hrs", 60 -> "1 hr"."""
    return f"{minutes / 60:g} hr{'' if minutes == 60 else 's'}"


@dataclass(frozen=True)
class HoursBalance:
    """A member's hours credit on one item, above zero (#1490 part 3)."""

    equipment: Equipment
    minutes: int

    @property
    def label(self) -> str:
        """The balance in words: "1.5 hrs"."""
        return hours_label(self.minutes)


@dataclass(frozen=True)
class CreditSummary:
    """Everything a member holds (#1490 part 3): one dollar balance and an hours balance per item."""

    dollars_cents: int
    hours: list[HoursBalance]

    @property
    def has_any(self) -> bool:
        """Whether there is anything to show on Home: dollars or hours above zero."""
        return self.dollars_cents > 0 or bool(self.hours)

    @property
    def dollars(self) -> str:
        """The dollar balance: "$40.00"."""
        return dollars_label(self.dollars_cents)

    @property
    def dollars_whole(self) -> str:
        """The big number's dollars, as My Tab sets it large: "$40"."""
        return f"${self.dollars_cents // 100:,}"

    @property
    def dollars_cents_part(self) -> str:
        """The big number's cents, set small beside it: ".00"."""
        return f".{self.dollars_cents % 100:02d}"

    @property
    def pill(self) -> str:
        """The sidebar's short balance: "$40 credit", or "$40.50 credit" with cents."""
        whole, cents = divmod(self.dollars_cents, 100)
        return f"${whole:,} credit" if not cents else f"{self.dollars} credit"


@dataclass(frozen=True)
class CreditWords:
    """One credit line in plain words (#1490 part 3): the sentence, the giver's message, and what follows the date."""

    text: str
    quote: str = ""
    detail: str = ""


#: How many of the lines read name a partly refunded certificate: 0 means no :meth:`CreditQuerySet.refund_hidden` query.
_PARTLY_REFUNDED = Count("pk", filter=Q(certificate__reversed_cents__gt=0, certificate__frozen_at__isnull=True))


class CreditQuerySet(models.QuerySet["Credit"]):
    """The credit ledger's reads and its one automatic write, the restore (#787, #1490).

    Every read here is of one unit: an hours balance sums only hours lines on one item, so a
    balance never mixes dollars and minutes.
    """

    def hours(self) -> CreditQuerySet:
        """Only the hours lines."""
        return self.filter(unit=Credit.Unit.HOURS)

    def dollars(self) -> CreditQuerySet:
        """Only the dollar lines."""
        return self.filter(unit=Credit.Unit.DOLLARS)

    def spendable(self) -> CreditQuerySet:
        """Lines whose money may still be spent: every line but those naming a frozen certificate.

        A frozen certificate's payment went back (a dispute or a full refund), so nothing drawn
        from it counts on any balance again, even a line written after the freeze, such as a
        refund's give back or a released hold. A partly refunded one is capped by
        :meth:`refund_hidden` instead.
        """
        return self.filter(Q(certificate__isnull=True) | Q(certificate__frozen_at__isnull=True))

    def refund_hidden(
        self, certificate_ids: Iterable[int], *, held: Mapping[tuple[int, int | None], int] | None = None
    ) -> dict[tuple[int, int | None], int]:
        """Cents each owner's lines on a partly refunded certificate must not count, by ``(certificate, member)``.

        A partial refund freezes only what its certificate still holds; anything already spent or
        held by a checkout cannot be frozen. When that money comes back (a released hold, a refund
        given back as credit) the refund's unfrozen part, ``reversed_cents`` less every FROZEN line,
        is hidden from the owners again, the code first, then each redeemer oldest first, the
        order :meth:`GiftCertificate.freeze` takes it in. Reading, not writing, so no path that
        gives credit back can miss it. The balance reads call it only when a line they read names a
        partly refunded certificate, so an ordinary balance stays one query.

        ``held`` counts what unpaid checkouts hold, by the same key, as back with its owner.
        """
        held = held or {}
        reversed_by_pk = dict(
            GiftCertificate.objects.filter(
                pk__in=list(certificate_ids), reversed_cents__gt=0, frozen_at__isnull=True
            ).values_list("pk", "reversed_cents")
        )
        if not reversed_by_pk:
            return {}
        rows = (
            self.dollars()
            .filter(certificate_id__in=reversed_by_pk)
            .order_by()
            .values("certificate_id", "member_id")
            .annotate(
                cents=Sum("amount"),
                frozen=Coalesce(Sum("amount", filter=Q(kind=Credit.Kind.FROZEN)), 0),
                first=Min("pk"),
            )
        )
        by_certificate: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            by_certificate.setdefault(row["certificate_id"], []).append(dict(row))
        hidden: dict[tuple[int, int | None], int] = {}
        for pk, owners in by_certificate.items():
            owed = reversed_by_pk[pk] + sum(int(owner["frozen"]) for owner in owners)
            for owner in sorted(owners, key=lambda owner: (owner["member_id"] is not None, owner["first"])):
                has = int(owner["cents"]) + held.get((pk, owner["member_id"]), 0)
                part = min(max(0, has), max(0, owed))
                if part:
                    hidden[(pk, owner["member_id"])] = part
                owed -= part
        return hidden

    def dollar_balance(self, member: Member) -> int:
        """A member's dollar credit, in cents: the sum of their spendable dollar lines, 0 when none."""
        lines = self.dollars().spendable().filter(member=member)
        totals = lines.aggregate(total=Coalesce(Sum("amount"), 0), partly=_PARTLY_REFUNDED)
        if not totals["partly"]:
            return int(totals["total"])
        certificates = lines.filter(certificate__reversed_cents__gt=0).values_list("certificate_id", flat=True)
        hidden = self.refund_hidden(set(certificates))
        return int(totals["total"]) - sum(cents for (_, owner), cents in hidden.items() if owner == member.pk)

    def member_sources(self, member_id: int) -> list[tuple[int | None, int]]:
        """A member's dollar credit by the certificate whose money it is, oldest first (#1490 part 5).

        Each entry is ``(certificate pk, cents)`` for a certificate with credit left on the balance,
        oldest redeemed first, and credit with no certificate behind it (a card refunded as credit)
        last, so a spend draws on it only when nothing else is left. One query.
        """
        rows = (
            self.dollars()
            .spendable()
            .filter(member_id=member_id)
            .order_by()
            .values("certificate_id")
            .annotate(cents=Sum("amount"), first=Min("pk"), partly=_PARTLY_REFUNDED)
        )
        ordered = sorted(rows, key=lambda row: (row["certificate_id"] is None, row["first"]))
        hidden = self.refund_hidden(row["certificate_id"] for row in ordered if row["partly"])
        sources = [
            (row["certificate_id"], int(row["cents"]) - hidden.get((row["certificate_id"], member_id), 0))
            for row in ordered
        ]
        return [(certificate_id, cents) for certificate_id, cents in sources if cents > 0]

    def code_balance(self, certificate: GiftCertificate) -> int:
        """What a certificate's code still holds, in cents: its own lines, never a member's line that names it.

        0 once the certificate is frozen; less what a partial refund could not freeze (:meth:`refund_hidden`).
        """
        return self.code_balances([certificate.pk]).get(certificate.pk, 0)

    def code_balances(
        self, certificate_ids: Iterable[int], *, held: Mapping[tuple[int, int | None], int] | None = None
    ) -> dict[int, int]:
        """:meth:`code_balance` of many certificates at once, by pk; one no spendable line names is left out. One query.

        ``held`` (``reconciliation.unpaid_holds``) counts what checkouts not yet paid hold as still on the code.
        """
        held = held or {}
        rows = list(
            self.dollars()
            .spendable()
            .filter(certificate_id__in=list(certificate_ids), member__isnull=True)
            .order_by()
            .values("certificate_id")
            .annotate(cents=Sum("amount"), partly=_PARTLY_REFUNDED)
        )
        partly = [row["certificate_id"] for row in rows if row["partly"]]
        hidden = self.refund_hidden(partly, held=held) if partly else {}
        return {
            key[0]: int(row["cents"]) + held.get(key, 0) - hidden.get(key, 0)
            for row in rows
            for key in [(row["certificate_id"], None)]
        }

    def certificate_balance(
        self, certificate: GiftCertificate, *, held: Mapping[tuple[int, int | None], int] | None = None
    ) -> int:
        """What is left to spend of a certificate's money, in cents, whoever holds it: its code and every redeemer.

        The balances' own rules (:meth:`spendable`, :meth:`refund_hidden`): 0 once it is frozen, and less what a partial
        refund could not freeze. ``held`` (``reconciliation.unpaid_holds``) counts what checkouts not yet paid hold as
        still there.
        """
        if certificate.frozen_at is not None:
            return 0
        held = held or {}
        lines = self.dollars().filter(certificate=certificate)
        total = int(lines.aggregate(total=Coalesce(Sum("amount"), 0))["total"]) + sum(held.values())
        return total - sum(self.refund_hidden([certificate.pk], held=held).values())

    def hours_by_item(self, member: Member) -> list[HoursBalance]:
        """A member's hours credit above zero on each item, by item name. Two queries for any number of items."""
        from membership.models import Equipment

        rows = list(
            self.hours()
            .filter(member=member)
            .order_by()
            .values("equipment")
            .annotate(balance=Sum("amount"))
            .filter(balance__gt=0)
        )
        items = Equipment.objects.select_related("guild").in_bulk([row["equipment"] for row in rows])
        balances = [HoursBalance(equipment=items[row["equipment"]], minutes=row["balance"]) for row in rows]
        return sorted(balances, key=lambda balance: balance.equipment.name.casefold())

    def summary_for(self, member: Member) -> CreditSummary:
        """The dollar balance and the hours per item, for My Tab, Home and the sidebar: three queries."""
        return CreditSummary(dollars_cents=self.dollar_balance(member), hours=self.hours_by_item(member))

    def recent_for(self, member: Member, limit: int = 10) -> list[Credit]:
        """A member's newest credit lines, with what each one's words read, in one query."""
        related = ("certificate", "equipment__guild", "registration__class_offering", "reservation__equipment")
        return list(self.filter(member=member).select_related(*related)[:limit])

    def held_by(self, registration: Registration | EquipmentReservation | TabCharge) -> CreditQuerySet:
        """The dollar lines a class signup, a reservation or a tab charge spent (#1490 parts 4 and 7).

        A signup's or a reservation's hold while it waits for its card, its payment once paid.
        """
        from billing.credit_spend import source_field

        return self.dollars().filter(**{source_field(registration): registration}, kind=Credit.Kind.SPENT)

    def held_for(self, member: Member, registration: Registration) -> int:
        """Cents of ``member``'s credit one signup holds, 0 when none: theirs to spend again on that signup."""
        total = self.held_by(registration).filter(member=member).aggregate(total=Coalesce(Sum("amount"), 0))["total"]
        return -int(total)

    def code_held_for(self, certificate: GiftCertificate, registration: Registration) -> int:
        """Cents of a gift code one signup holds, 0 when none: the code's to spend again on that signup (#1490 part 4c)."""
        lines = self.held_by(registration).filter(certificate=certificate, member__isnull=True)
        return -int(lines.aggregate(total=Coalesce(Sum("amount"), 0))["total"])

    def balance_for(self, member: Member, equipment: Equipment) -> int:
        """A member's hours credit on one item, in minutes: the sum of their hours lines there, 0 when none."""
        total = (
            self.hours().filter(member=member, equipment=equipment).aggregate(total=Coalesce(Sum("amount"), 0))["total"]
        )
        return int(total)

    def holders(self, equipment: Equipment) -> list[CreditHolder]:
        """Everyone with an hours balance above zero on ``equipment``, by name, with their latest grant's note and date.

        Two queries for any number of holders: the grouped balances with the latest grant as
        subqueries, then the members in bulk.
        """
        from membership.models import Member

        lines = self.hours().filter(equipment=equipment)
        latest_grant = lines.filter(member=OuterRef("member"), kind__in=Credit.GRANT_KINDS).order_by(
            "-created_at", "-pk"
        )
        rows = list(
            lines.order_by()
            .values("member")
            .annotate(
                balance=Sum("amount"),
                latest_note=Subquery(latest_grant.values("note")[:1]),
                latest_at=Subquery(latest_grant.values("created_at")[:1]),
            )
            .filter(balance__gt=0)
        )
        members = Member.objects.in_bulk([row["member"] for row in rows])
        holders = [
            CreditHolder(
                member=members[row["member"]],
                minutes=row["balance"],
                note=row["latest_note"] or "",
                granted_at=row["latest_at"],
            )
            for row in rows
        ]
        return sorted(holders, key=lambda holder: holder.member.greeting_name.casefold())

    def credited_on(self, reservation: EquipmentReservation) -> int:
        """Minutes of a reservation's unused time already credited back (#787), 0 when none.

        A manager's Credit Unused Time and the member's End Early both count, so together they
        never pass the booking's length and either one stops a later cancel.
        """
        total = (
            self.hours()
            .filter(reservation=reservation, kind__in=Credit.UNUSED_KINDS)
            .aggregate(total=Coalesce(Sum("amount"), 0))["total"]
        )
        return int(total)

    def restore_for(self, reservation: EquipmentReservation) -> Credit | None:
        """Give back the hours credit a cancelled or declined booking spent (#787); None when it spent none.

        Called inside the cancel's or decline's transaction, after its conditional update won,
        so a booking restores exactly once.
        """
        if not reservation.credit_minutes:
            return None
        return self.create(
            unit=Credit.Unit.HOURS,
            equipment_id=reservation.equipment_id,
            member_id=reservation.member_id,
            amount=reservation.credit_minutes,
            kind=Credit.Kind.RESTORED,
            reservation=reservation,
        )


class Credit(models.Model):
    """One line of a member's credit ledger: dollars, or hours on one piece of equipment (#1490, #787).

    Append only. Every line has a unit: DOLLARS (``amount`` in cents, good anywhere money is
    taken, no item) or HOURS (``amount`` in minutes on the half hour grid, good on its one
    ``equipment``). A balance is the sum of one member's lines of one unit (and, for hours,
    one item); the database refuses a line that breaks the unit's shape or records nothing.

    Hours lines are #787's: a manager gives them (GRANTED, or UNUSED from a reservation that
    ran short), takes them back to zero (TAKEN_BACK), a booking spends them (SPENT, negative,
    linked to the booking), a cancel or decline of that booking gives them back (RESTORED),
    and End Early or Stop Session credits the time left (ENDED_EARLY). Hours credit is never
    money: it never touches ``amount_paid_cents``, a refund, a reconciliation line or a
    payout. The one deletion is an unpaid hold's: its SPENT line cascades with the hold, since
    the hold never happened.
    """

    class Unit(models.TextChoices):
        DOLLARS = "dollars", "Dollars"
        HOURS = "hours", "Hours"

    class Kind(models.TextChoices):
        GRANTED = "granted", "Given by a manager"
        UNUSED = "unused", "Unused time credited"
        TAKEN_BACK = "taken_back", "Taken back"
        SPENT = "spent", "Spent"
        RESTORED = "restored", "Given back by a cancel"
        ENDED_EARLY = "ended_early", "Ended early"
        BOUGHT = "bought", "Gift certificate bought"
        IMPORTED = "imported", "Gift certificate imported"
        REDEEMED = "redeemed", "Gift certificate redeemed"
        REFUNDED = "refunded", "Refunded as credit"
        FROZEN = "frozen", "Gift certificate payment reversed"

    #: The kinds that add hours credit on purpose; Who Has Credit shows the newest one's note and date.
    GRANT_KINDS: ClassVar[tuple[str, ...]] = (Kind.GRANTED, Kind.UNUSED, Kind.ENDED_EARLY)
    #: A booking's unused time given back as credit: by a manager, or by the member ending early.
    UNUSED_KINDS: ClassVar[tuple[str, ...]] = (Kind.UNUSED, Kind.ENDED_EARLY)
    #: The most one hours grant may give: 100 hours.
    MAX_GRANT_MINUTES: ClassVar[int] = 6000
    #: The longest note a grant carries.
    NOTE_MAX_LENGTH: ClassVar[int] = 140

    unit = models.CharField(
        max_length=10,
        choices=Unit.choices,
        help_text="What the amount counts: dollars (in cents) or hours on one item (in minutes).",
    )
    amount = models.IntegerField(
        help_text=(
            "Signed cents for a dollar line, signed minutes on the half hour grid for an hours line: "
            "positive adds to the balance, negative takes from it."
        )
    )
    equipment = models.ForeignKey(
        "membership.Equipment",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        help_text="The item an hours line is good on; blank on a dollar line, which is good anywhere.",
    )
    member = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        help_text="Whose credit this is; blank on a line a gift certificate's code holds.",
    )
    certificate = models.ForeignKey(
        "billing.GiftCertificate",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="credits",
        help_text=(
            "The gift certificate whose money this dollar line is: with no member, its code holds the line until "
            "someone redeems it; with a member, the certificate it was redeemed from or, on a spend or a give back, "
            "drawn from (#1490 part 5). Blank on a member's credit with no certificate behind it."
        ),
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, help_text="What this line records.")
    reservation = models.ForeignKey(
        "membership.EquipmentReservation",
        null=True,
        blank=True,
        # CASCADE on purpose: _delete_hold's delete of an unpaid hold (the only reservation delete) takes its SPENT row, restoring the credit.
        on_delete=models.CASCADE,
        related_name="credits",
        help_text="The booking that spent or gave back this credit, or whose unused time it is; blank for a plain grant.",
    )
    registration = models.ForeignKey(
        "classes.Registration",
        null=True,
        blank=True,
        # CASCADE on purpose: the only Registration delete is a checkout Stripe refused, whose hold never happened.
        on_delete=models.CASCADE,
        related_name="credits",
        help_text="The class signup this dollar credit paid for (#1490 part 4); blank for anything else.",
    )
    tab_charge = models.ForeignKey(
        "billing.TabCharge",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="credits",
        help_text="The tab charge this dollar credit paid for (#1490 part 7); blank for anything else.",
    )
    sale = models.ForeignKey(
        "sell.Sale",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="credits",
        help_text="The piece sale a gift code's dollar credit paid for (#1490 part 8); blank for anything else.",
    )
    granted_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The manager who gave or took back this credit; blank for a spend or a restore.",
    )
    note = models.CharField(
        max_length=140, blank=True, default="", help_text="The manager's optional note, shown on Who Has Credit."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When this line was written.")

    objects = CreditQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=~Q(amount=0), name="ck_credit_nonzero"),
            models.CheckConstraint(
                condition=(Q(unit="dollars", equipment__isnull=True) | Q(unit="hours", equipment__isnull=False)),
                name="ck_credit_unit_item",
            ),
            # An owner: a member, or a certificate's code. A certificate on a member's line names the code it was
            # redeemed from, so a certificate only ever rides a dollar line.
            models.CheckConstraint(
                condition=(
                    Q(member__isnull=False, certificate__isnull=True) | Q(certificate__isnull=False, unit="dollars")
                ),
                name="ck_credit_one_owner",
            ),
        ]
        indexes = [
            models.Index(fields=["equipment", "member"], name="idx_credit_item_member"),
        ]

    def __str__(self) -> str:
        sign = "+" if self.amount > 0 else "-"
        if self.equipment is None:
            where, amount = "Dollars", f"{sign}${abs(self.amount) / 100:.2f}"
        else:
            where, amount = self.equipment.name, f"{sign}{abs(self.amount)} min"
        owner = self.member.display_name if self.member is not None else f"code of certificate {self.certificate_id}"
        return f"{where}: {owner} {amount} ({self.get_kind_display()})"

    @property
    def is_hours(self) -> bool:
        """Whether this is an hours line."""
        return self.unit == Credit.Unit.HOURS

    @property
    def amount_label(self) -> str:
        """The signed amount as My Tab's history shows it: "+$50.00", "−$25.00", "+1.5 hrs"."""
        sign = "+" if self.amount > 0 else "−"
        size = hours_label(abs(self.amount)) if self.is_hours else dollars_label(abs(self.amount))
        return f"{sign}{size}"

    @property
    def words(self) -> CreditWords:
        """This member line in plain words for My Tab's Recent Credit (#1490 part 3).

        Reads ``certificate``, ``registration.class_offering``, ``reservation.equipment`` and
        ``equipment.guild``, so a list comes from :meth:`CreditQuerySet.recent_for`.
        """
        if not self.is_hours:
            certificate = self.certificate
            registration = self.registration
            if registration is not None and self.kind in _CLASS_WORDS:
                return CreditWords(text=_CLASS_WORDS[self.kind].format(title=registration.class_offering.title))
            if self.reservation_id is not None and self.kind in _BOOKING_WORDS:
                item = cast("EquipmentReservation", self.reservation).equipment.name
                return CreditWords(text=_BOOKING_WORDS[self.kind].format(item=item))
            if self.tab_charge_id is not None and self.kind in _TAB_WORDS:
                return CreditWords(text=_TAB_WORDS[self.kind])
            if self.kind == Credit.Kind.REDEEMED and certificate is not None:
                return CreditWords(
                    text=f"{certificate.from_name} sent you a gift certificate",
                    quote=certificate.message,
                    detail=f"code {certificate.code}",
                )
            return CreditWords(text=self.get_kind_display())
        equipment = cast("Equipment", self.equipment)
        giver = f"The {equipment.guild.name}" if equipment.guild is not None else "A manager"
        text = _HOURS_WORDS[self.kind].format(giver=giver, hours=hours_label(abs(self.amount)), item=equipment.name)
        return CreditWords(text=f"{text}: {self.note}" if self.note else text)

    @property
    def size_label(self) -> str:
        """The unsigned amount in words: "$50.00" or "2 hrs"."""
        return hours_label(abs(self.amount)) if self.is_hours else dollars_label(abs(self.amount))

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line for a credit row (#1490 part 3): to whom and, for hours, how many and on what.

        "Credit given: 2 hrs on the ShopBot CNC to Robin Vale" with the manager's note, and "Gift
        certificate redeemed: added to Robin Vale's credit". Never the code or a dollar amount (#1892).
        """
        return self._activity_line(activity, cast("Member", self.member).staff_label)

    def describe_activity_log(self, activity: SiteActivity) -> ActivityLine:
        """:meth:`describe_activity` for the Discord activity log: the member by preferred name only (#1330)."""
        return self._activity_line(activity, cast("Member", self.member).activity_log_name)

    def _activity_line(self, activity: SiteActivity, member_name: str) -> ActivityLine:
        """The line for a credit row, naming the member as ``member_name``."""
        from core.models import ActivityLine, SiteActivity

        if activity.kind == SiteActivity.Kind.GIFT_CERTIFICATE_REDEEMED:
            subject = f"added to {member_name}'s credit"
        else:
            subject = f"{self.size_label} on the {cast('Equipment', self.equipment).name} to {member_name}"
        return ActivityLine(headline=f"{activity.get_kind_display()}: {subject}", note=self.note)

    @property
    def activity_url(self) -> str:
        """Where a credit row's activity log link goes: the item's Manage, Reservations tab (Give Credit and
        Who Has Credit) for hours, the member's admin page for dollars."""
        from django.urls import reverse

        if self.is_hours:
            return f"{reverse('hub_equipment_manage', args=[cast('Equipment', self.equipment).slug])}?tab=reservations"
        return reverse("hub_admin_member_edit", args=[self.member_id])


#: A class signup's dollar lines in plain words: spent on it, or given back by its refund (#1490 part 4).
_CLASS_WORDS: dict[str, str] = {
    Credit.Kind.SPENT: "Used on {title}",
    Credit.Kind.RESTORED: "Back from {title}",
    Credit.Kind.REFUNDED: "Refunded from {title} as credit",
}


#: A reservation's dollar lines in plain words (#1490 part 7).
_BOOKING_WORDS: dict[str, str] = {
    Credit.Kind.SPENT: "Used on your {item} booking",
    Credit.Kind.RESTORED: "Back from your {item} booking",
    Credit.Kind.REFUNDED: "Refunded from your {item} booking as credit",
}


#: A tab charge's dollar line in plain words (#1490 part 7).
_TAB_WORDS: dict[str, str] = {
    Credit.Kind.SPENT: "Used on your tab",
}


#: Each hours kind in plain words; a manager's note follows after a colon.
_HOURS_WORDS: dict[str, str] = {
    Credit.Kind.GRANTED: "{giver} gave you {hours} on the {item}",
    Credit.Kind.UNUSED: "Time you did not use on the {item}, given back as credit",
    Credit.Kind.TAKEN_BACK: "Your hours on the {item} were taken back",
    Credit.Kind.SPENT: "Used on your {item} booking",
    Credit.Kind.RESTORED: "Back from your {item} booking, which did not go ahead",
    Credit.Kind.ENDED_EARLY: "Back from your {item} booking: you finished {hours} early",
}


# ---------------------------------------------------------------------------
# Gift certificates: dollar credit anyone can buy for someone (#1490 part 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CertificateFreeze:
    """What :meth:`GiftCertificate.freeze` took out of reach, in cents.

    ``frozen_cents`` by this call, ``frozen_before_cents`` by earlier ones, and ``spent_cents``
    the certificate's money already spent or held by a checkout, which no freeze can reach.
    """

    frozen_cents: int
    frozen_before_cents: int
    spent_cents: int

    @property
    def frozen_total_cents(self) -> int:
        """Everything frozen on the certificate so far."""
        return self.frozen_cents + self.frozen_before_cents


class GiftCertificate(models.Model):
    """A gift certificate: an amount someone paid for, a recipient, and once paid, a code (#1490).

    Made pending (no code, no ``issued_at``) when the buyer presses Pay, one row per Checkout.
    The paid Checkout issues it once (:func:`billing.gift_certificates.mark_issued`): a unique,
    unguessable code and a BOUGHT dollar line in the credit ledger owned by the certificate, so
    the code holds its balance before anyone redeems it. A pending row whose Checkout was
    abandoned stays pending and holds nothing. Certificates never expire and carry no fees.

    One bought on Gift Up, the gift card shop before the portal's (#1931), is imported already issued
    (:meth:`add_imported`): its own code, whatever it still held, and no Stripe charge.
    """

    class Source(models.TextChoices):
        PORTAL = "portal", "Portal"
        GIFT_UP = "gift_up", "Gift Up"

    #: The preset amounts on the buy page, in whole dollars (Felix, 2026-12-06).
    PRESET_DOLLARS: ClassVar[tuple[int, ...]] = (25, 50, 100, 150)
    #: The amount the page selects first.
    DEFAULT_DOLLARS: ClassVar[int] = 50
    #: The custom amount's range, in whole dollars.
    MIN_DOLLARS: ClassVar[int] = 10
    MAX_DOLLARS: ClassVar[int] = 500
    #: The longest message the buyer may write.
    MESSAGE_MAX_LENGTH: ClassVar[int] = 300
    #: The letters a code is drawn from: no 0, O, 1, I or L, so it reads aloud and types without doubt.
    CODE_ALPHABET: ClassVar[str] = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

    source = models.CharField(
        max_length=10,
        choices=Source.choices,
        default=Source.PORTAL,
        db_default="portal",
        help_text="Where it was bought: here, through Stripe, or on Gift Up and imported (#1931).",
    )
    amount_cents = models.PositiveIntegerField(
        help_text="What the code is worth, in cents: what the buyer paid here, or what a Gift Up code held when imported."
    )
    recipient_name = models.CharField(max_length=100, help_text="Who the certificate is for.")
    recipient_email = models.EmailField(help_text="Where the code is sent once the payment lands.")
    message = models.CharField(
        max_length=300, blank=True, default="", help_text="The buyer's optional note, shown on the certificate."
    )
    from_name = models.CharField(max_length=60, help_text="How the buyer's name shows on the certificate.")
    buyer_name = models.CharField(max_length=100, help_text="The buyer's name, for the receipt.")
    buyer_email = models.EmailField(help_text="Where the receipt is sent.")
    buyer = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="gift_certificates_bought",
        help_text="The member who bought it while signed in; blank for a buyer with no account.",
    )
    code = models.CharField(
        max_length=40,
        blank=True,
        default="",
        help_text=(
            "The code the recipient redeems, like PL-7KQM-3VXA, or a Gift Up code as gift_certificates.normalize_code "
            "reads it; blank until the payment lands."
        ),
    )
    stripe_session_id = models.CharField(
        max_length=255, blank=True, default="", help_text="The Stripe Checkout Session that pays for it."
    )
    stripe_payment_id = models.CharField(
        max_length=255, blank=True, default="", help_text="The PaymentIntent that paid for it; blank until paid."
    )
    issued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the payment landed and the code was made, or a Gift Up code was imported; blank while pending.",
    )
    frozen_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When a dispute or a full refund of its payment froze it: nothing it or its redeemer holds can be "
            "spent again. Blank while it can be spent."
        ),
    )
    reversed_cents = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Cents of its payment refunded so far by partial refunds: what it and its redeemers may never spend."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the buyer pressed Pay.")

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["code"], condition=~Q(code=""), name="uq_giftcert_code"),
            models.CheckConstraint(
                condition=Q(source="gift_up", amount_cents__gt=0)
                | Q(source="portal", amount_cents__gte=1000, amount_cents__lte=50000),
                name="ck_giftcert_amount",
            ),
            # A code exactly when issued: a pending certificate holds nothing anyone could type.
            models.CheckConstraint(
                condition=Q(issued_at__isnull=True, code="") | (Q(issued_at__isnull=False) & ~Q(code="")),
                name="ck_giftcert_code_issued",
            ),
        ]

    def __str__(self) -> str:
        state = self.code or "pending"
        return f"{self.amount_display} gift certificate for {self.recipient_name} ({state})"

    @property
    def amount_display(self) -> str:
        """The amount as the page and emails write it: "$50", or "$50.25" with cents."""
        return self.amount_words(self.amount_cents)

    @staticmethod
    def amount_words(amount_cents: int) -> str:
        """``amount_cents`` as the page and emails write it: "$50", or "$50.25" with cents."""
        dollars, cents = divmod(amount_cents, 100)
        return f"${dollars}" if not cents else f"${dollars}.{cents:02d}"

    @property
    def sender_name(self) -> str:
        """Who the email says sent it, or "" when nobody else did: no name, or bought on Gift Up for themself (#1932)."""
        for_themself = self.is_imported and self.from_name == self.recipient_name
        return "" if for_themself else self.from_name.strip()

    @property
    def recipient_first_name(self) -> str:
        """The recipient's first name, as the certificate addresses them: "For Sam"."""
        return self.recipient_name.split()[0] if self.recipient_name.split() else self.recipient_name

    def transfer_room_cents(self) -> int:
        """What payee shares may still be paid from this certificate's money (#1490 part 5), in cents.

        Its amount less every credit part sent from it, less what refunds took back from those
        parts: a refund gives the credit back to the certificate and reverses the share, so the
        credit can pay a share again. Read under the certificate's row lock before a send.
        """
        totals = self.payout_transfers.aggregate(
            sent=Coalesce(Sum("amount_cents"), 0), reversed=Coalesce(Sum("reversed_cents"), 0)
        )
        return self.amount_cents - int(totals["sent"]) + int(totals["reversed"])

    def charge_room_cents(self) -> int:
        """What Stripe still lets transfers name this certificate's charge as ``source_transaction`` for.

        Stripe caps the sum of a charge's transfers at the charge's amount and its docs never say a
        reversal frees any of it (inference), so every part sent from the charge counts, reversed or not.
        """
        sent = self.payout_transfers.filter(from_charge=True).aggregate(total=Coalesce(Sum("amount_cents"), 0))
        return self.amount_cents - int(sent["total"])

    @property
    def is_issued(self) -> bool:
        """Whether the payment landed and the code exists."""
        return self.issued_at is not None

    @property
    def is_imported(self) -> bool:
        """Whether it was bought on Gift Up (#1931): no Stripe charge of Past Lives' is behind its money."""
        return self.source == GiftCertificate.Source.GIFT_UP

    @property
    def refunded_cents(self) -> int:
        """What of its payment went back, for the Payments tab (#1826): all of it once a dispute or full refund froze it."""
        return self.amount_cents if self.frozen_at is not None else self.reversed_cents

    @property
    def buyer_first_name(self) -> str:
        """The buyer's first name, for a line that names who bought it without their full name."""
        return self.buyer_name.split()[0] if self.buyer_name.split() else self.buyer_name

    @property
    def activity_log_name(self) -> str:
        """Who the Discord activity log names for a purchase with no signed in buyer: their first name (#1330)."""
        return self.buyer_first_name

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line for a purchase (#1490 part 3): "Gift certificate bought for Sam Okafor".

        The buyer is named beside it: the member when signed in, else the name they typed. Never the code or the amount (#1892).
        """
        from core.models import ActivityLine

        return ActivityLine(
            headline=f"{activity.get_kind_display()} for {self.recipient_name}",
            actor_name=self.buyer_name,
        )

    def describe_activity_log(self, activity: SiteActivity) -> ActivityLine:
        """:meth:`describe_activity` for the Discord activity log: first names only (#1330)."""
        from core.models import ActivityLine

        return ActivityLine(headline=f"{activity.get_kind_display()} for {self.recipient_first_name}")

    @property
    def activity_url(self) -> str:
        """The Payments dashboard, where the money lives, for the activity log's link."""
        from django.urls import reverse

        return reverse("billing_admin_dashboard")

    def log_bought(self) -> None:
        """Write the purchase's Activity Feed row, which also posts it to the activity log (#1490 part 3).

        Called once, by the paid transition, so a repeated webhook writes nothing more.
        """
        from core.models import SiteActivity

        actor = self.buyer.user if self.buyer is not None else None
        SiteActivity.log(SiteActivity.Kind.GIFT_CERTIFICATE_BOUGHT, actor=actor, target=self)

    @classmethod
    def new_code(cls) -> str:
        """A fresh random code no certificate holds yet: ``PL-`` and two groups of four (31^8 choices)."""
        import secrets

        while True:
            body = "".join(secrets.choice(cls.CODE_ALPHABET) for _ in range(8))
            code = f"PL-{body[:4]}-{body[4:]}"
            if not cls.objects.filter(code=code).exists():
                return code

    def issue(self, *, payment_intent: str, session_id: str) -> None:
        """Make the code and the code's BOUGHT dollar line: the one "paid" transition.

        Called under the row lock by :func:`billing.gift_certificates.mark_issued`, only on a
        pending certificate, so it runs once.
        """
        self.code = self.new_code()
        self.issued_at = timezone.now()
        self.stripe_payment_id = payment_intent
        if session_id:
            self.stripe_session_id = session_id
        self.save(update_fields=["code", "issued_at", "stripe_payment_id", "stripe_session_id"])
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=self.amount_cents,
            certificate=self,
            kind=Credit.Kind.BOUGHT,
        )

    def add_imported(self) -> None:
        """Save this unsaved Gift Up certificate, issued now, with the line its code holds (#1931).

        Dated the day it is imported, so no month already closed changes. Its line is IMPORTED, never BOUGHT:
        nothing was sold here. Sends nothing and writes no activity.
        """
        self.issued_at = timezone.now()
        self.save(force_insert=True)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=self.amount_cents, certificate=self, kind=Credit.Kind.IMPORTED
        )

    def freeze(self, cents: int | None) -> CertificateFreeze:
        """Take ``cents`` of this certificate's money out of reach, or all of it when None: its payment went back.

        A dispute or a full refund freezes all of it and stamps ``frozen_at``, which
        :meth:`CreditQuerySet.spendable` reads, so even credit a later refund gives back stays
        unspendable. A partial refund freezes only the refunded cents not frozen before, and records
        the refunded total on ``reversed_cents`` so what it could not freeze stays hidden. Each
        part is a negative FROZEN line on its owner, the code first, then each redeemer oldest
        first, so the ledger stays append only and every balance stays the sum of its lines.
        What was spent before (or is held by a checkout) cannot be frozen; the result says how
        much. Call under this row's lock and its redeemers' (``gift_certificates.reverse_payment``).
        """
        lines = Credit.objects.dollars().filter(certificate=self)
        code_left = int(lines.filter(member__isnull=True).aggregate(total=Coalesce(Sum("amount"), 0))["total"])
        members = (
            lines.filter(member__isnull=False)
            .order_by()
            .values("member_id")
            .annotate(cents=Sum("amount"), first=Min("pk"))
            .order_by("first")
        )
        owners: list[tuple[int | None, int]] = [(None, code_left)]
        owners += [(row["member_id"], int(row["cents"])) for row in members]
        spent = -int(
            lines.filter(kind__in=(Credit.Kind.SPENT, Credit.Kind.RESTORED)).aggregate(
                total=Coalesce(Sum("amount"), 0)
            )["total"]
        )
        before = -int(lines.filter(kind=Credit.Kind.FROZEN).aggregate(total=Coalesce(Sum("amount"), 0))["total"])
        left = None if cents is None else max(0, cents - before)
        frozen = []
        for member_id, held in owners:
            part = held if left is None else min(held, left)
            if part <= 0:
                continue
            frozen.append(
                Credit(
                    unit=Credit.Unit.DOLLARS,
                    amount=-part,
                    member_id=member_id,
                    certificate=self,
                    kind=Credit.Kind.FROZEN,
                )
            )
            if left is not None:
                left -= part
        Credit.objects.bulk_create(frozen)
        if cents is None and self.frozen_at is None:
            self.frozen_at = timezone.now()
            self.save(update_fields=["frozen_at"])
        elif cents is not None and cents > self.reversed_cents:
            # What this freeze could not take stays owed: CreditQuerySet.refund_hidden hides it if credit comes back.
            self.reversed_cents = cents
            self.save(update_fields=["reversed_cents"])
        frozen_cents = -sum(line.amount for line in frozen)
        return CertificateFreeze(frozen_cents=frozen_cents, frozen_before_cents=before, spent_cents=spent)

    def redeem_to(self, member: Member) -> Credit:
        """Move everything the code still holds into ``member``'s dollar credit: the one redeem transition (#1490 part 3).

        Two lines: the whole balance off the code, and the same onto the member, naming the
        code. Called under this row's lock by :func:`billing.gift_certificates.redeem`, so two
        redeems of one code cannot both read a balance; the second finds nothing.

        Returns:
            The member's new line.

        Raises:
            GiftCodeUsedError: If the code holds nothing any more.
        """
        from .exceptions import GiftCodeUsedError

        balance = Credit.objects.code_balance(self)
        if balance <= 0:
            raise GiftCodeUsedError
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-balance, certificate=self, kind=Credit.Kind.REDEEMED)
        return Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=balance, member=member, certificate=self, kind=Credit.Kind.REDEEMED
        )


class GiftCertificateResend(models.Model):
    """One time staff sent a certificate's email again (#1932): who, when, and to what address.

    Made by :func:`billing.gift_certificates.resend` under the certificate's row lock. ``press`` is the opened
    modal's own id: the same address from it twice is one resend, a corrected one or a modal opened again is another.
    ``outcome`` is what then happened to the email, written by its task.
    """

    class Outcome(models.TextChoices):
        WAITING = "waiting", "Waiting to go out"
        SENT = "sent", "Sent"
        REFUSED = "refused", "Refused by the email service"
        NOTHING_LEFT = "nothing_left", "Not sent, the code was used or stopped working first"
        CORRECTED = "corrected", "Not sent, the address was corrected first"

    certificate = models.ForeignKey(
        GiftCertificate, on_delete=models.CASCADE, related_name="resends", help_text="The certificate sent again."
    )
    sent_to = models.EmailField(help_text="The address it was sent to, saved on the certificate at the same time.")
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who pressed Send; blank once their account is deleted.",
    )
    press = models.UUIDField(help_text="The id of the modal it was sent from, so a double press sends once.")
    outcome = models.CharField(
        max_length=12,
        choices=Outcome.choices,
        default=Outcome.WAITING,
        help_text="What happened to the email, written once its task has run.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When they pressed Send.")

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return f"Gift certificate {self.certificate_id} to {self.sent_to} ({self.get_outcome_display()})"

    @property
    def went_wrong(self) -> bool:
        """True when its task ran and the email did not go out."""
        return self.outcome not in (self.Outcome.WAITING, self.Outcome.SENT)


# ---------------------------------------------------------------------------
# A guild's own Stripe account (#1533)
# ---------------------------------------------------------------------------


class StripeAccountQuerySet(models.QuerySet["StripeAccount"]):
    """Guild Stripe account reads."""

    def linked(self) -> StripeAccountQuerySet:
        """Accounts still linked: not removed."""
        return self.filter(removed_at__isnull=True)


class LinkedStripeAccountManager(models.Manager["StripeAccount"]):
    """``StripeAccount.objects``: linked accounts only. ``all_objects`` sees removed ones too."""

    def get_queryset(self) -> StripeAccountQuerySet:
        return StripeAccountQuerySet(self.model, using=self._db).linked()


class StripeAccount(models.Model):
    """A guild's own Stripe account, where its cubby rentals can be charged instead of Past Lives' (#1533).

    One linked row per guild (``uq_stripeaccount_linked_guild``). Its secret key and webhook secret
    are encrypted like the platform's, :meth:`account` is the credentials ``billing.stripe_utils``
    talks to it with, and a :class:`membership.models.CubbyRental` on it keeps its FK for life, so
    every Stripe call that rental makes goes here. Removing an account blanks its secrets and stamps
    ``removed_at``; the row stays, so a rental that ended on it still says where its money went. Live
    mode only: there is no test slot.
    """

    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.PROTECT,
        related_name="stripe_accounts",
        help_text="The guild whose account this is.",
    )
    stripe_account_id = models.CharField(
        max_length=64, help_text="The account Stripe answered for the key (acct_...), read when it was linked."
    )
    display_name = models.CharField(
        max_length=255, blank=True, default="", help_text="The account's business name on Stripe, else its id."
    )
    secret_key = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text="LIVE-mode secret key (sk_live_...). Encrypted at rest; blank once the account is removed.",
    )
    webhook_secret = EncryptedCharField(
        max_length=512,
        blank=True,
        default="",
        help_text=(
            "Signing secret of this account's webhook endpoint pointed at /billing/webhooks/stripe/. "
            "Encrypted at rest; blank once the account is removed."
        ),
    )
    portal_configuration_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "The Billing Portal configuration (bpc_...) made on this account when it was linked, so a rental's "
            "Manage Payment needs no dashboard step."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the account was linked.")
    removed_at = models.DateTimeField(
        null=True, blank=True, help_text="When an admin removed it; its secrets are blank from then on."
    )

    objects = LinkedStripeAccountManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["guild"], condition=Q(removed_at__isnull=True), name="uq_stripeaccount_linked_guild"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.guild.name}: {self.display_name or self.stripe_account_id}"

    @property
    def is_removed(self) -> bool:
        """Whether an admin removed it, which blanked its secrets."""
        return self.removed_at is not None

    @property
    def has_live_rentals(self) -> bool:
        """Whether a rental still bills on it, which is what refuses Remove."""
        return self.rentals.live().exists()

    @classmethod
    def link(cls, guild: Guild, *, secret_key: str, webhook_secret: str) -> StripeAccount:
        """Link ``guild``'s own account (#1533): verify the key with Stripe, make its Billing Portal configuration, save.

        Live mode only, so the key must be ``sk_live_``. The key is verified before anything is saved
        (:func:`billing.stripe_utils.verify_platform_credentials`), and the portal configuration is made on
        the account so a rental's Manage Payment needs no dashboard step. The webhook secret is stored as
        pasted; the admin then points that account's webhook endpoint at ``/billing/webhooks/stripe/``.

        Raises:
            ValidationError: Keyed by field: a key that is not ``sk_live_``, a guild with an account linked
                already, or a key Stripe rejects. Nothing is saved.
            stripe.StripeError: Stripe could not answer; the caller words it. Nothing is saved.
        """
        import stripe

        from billing import stripe_utils

        if not secret_key.startswith("sk_live_"):
            raise ValidationError(
                {"secret_key": "A guild's account is live mode only, so its secret key starts with sk_live_."}
            )
        if cls.objects.filter(guild=guild).exists():
            raise ValidationError({"secret_key": f"{guild.name} already has a linked Stripe account. Remove it first."})
        try:
            verified = stripe_utils.verify_platform_credentials(secret_key)
        except stripe.AuthenticationError as exc:
            raise ValidationError(
                {"secret_key": "Stripe rejected this key. Check it is the account's live secret key."}
            ) from exc
        probe = stripe_utils.Account(key="guild:linking", secret_key=secret_key)
        configuration_id = stripe_utils.create_portal_configuration(account=probe)
        return cls.objects.create(
            guild=guild,
            stripe_account_id=verified["stripe_account_id"],
            display_name=verified["display_name"],
            secret_key=secret_key,
            webhook_secret=webhook_secret,
            portal_configuration_id=configuration_id,
        )

    def remove(self) -> None:
        """Unlink (#1533): blank the secrets, stamp ``removed_at`` and point new rentals back at Past Lives.

        Refused while a rental still bills on it, since every call that rental makes needs the key. The
        row stays for the rentals that ended on it. A second remove changes nothing more.

        Raises:
            ValidationError: A live rental is still on it.
        """
        from membership.models import Guild

        with transaction.atomic():
            locked = StripeAccount.all_objects.select_for_update().get(pk=self.pk)
            if locked.rentals.live().exists():
                raise ValidationError("Rentals still bill on this account. End them first, or wait until they end.")
            if locked.removed_at is None:
                locked.secret_key = ""
                locked.webhook_secret = ""
                locked.removed_at = timezone.now()
                locked.save(update_fields=["secret_key", "webhook_secret", "removed_at"])
            Guild.objects.filter(pk=locked.guild_id, cubby_charge_account=Guild.CubbyChargeAccount.GUILD).update(
                cubby_charge_account=Guild.CubbyChargeAccount.PAST_LIVES
            )
        self.refresh_from_db()

    def account(self) -> Account:
        """The credentials ``billing.stripe_utils`` talks to this account with.

        Raises:
            ImproperlyConfigured: The account was removed, so it has no key any more.
        """
        from billing.stripe_utils import Account

        if self.is_removed or not self.secret_key:
            raise ImproperlyConfigured(f"Stripe account {self.pk} was removed and has no key.")
        return Account(
            key=f"guild:{self.pk}",
            secret_key=self.secret_key,
            webhook_secret=self.webhook_secret,
            portal_configuration_id=self.portal_configuration_id,
            stripe_account_pk=self.pk,
        )


# ---------------------------------------------------------------------------
# Fines (#1676)
# ---------------------------------------------------------------------------


def _fine_photo_path(instance: Fine, filename: str) -> str:
    """A key nobody can guess, holding nothing about the fine: the media bucket itself is public."""
    return f"fines/{uuid4().hex}{uuid4().hex}.jpg"


@dataclass(frozen=True)
class OwedRefund:
    """A fine's refund Stripe refused, and how much of it the member is still owed (:attr:`Fine.failed_refunds`)."""

    refund: PaymentRefund
    cents: int


class FineQuerySet(models.QuerySet["Fine"]):
    """Queries over the fines."""

    def not_void(self) -> FineQuerySet:
        """Fines that count: neither voided by a decision nor cancelled by whoever sent them."""
        return self.exclude(Q(decision=Fine.Decision.VOID) | Q(status=Fine.Status.CANCELLED))

    def for_incident(self, fine: Fine) -> FineQuerySet:
        """Every fine that counts toward ``fine``'s incident, itself included when saved: same member, guild and day."""
        same = self.not_void().filter(member_id=fine.member_id, incident_date=fine.incident_date)
        return same.filter(guild__isnull=True) if fine.guild_id is None else same.filter(guild_id=fine.guild_id)

    def awaiting_invoice(self, now: datetime) -> FineQuerySet:
        """Fines whose invoice is due at ``now`` and has not gone out; :meth:`Fine.awaits_invoice` for one row."""
        uncontested = Q(status=Fine.Status.SENT, contest_deadline__lte=now)
        # Work still under way holds it, and work done for all of it leaves nothing to bill.
        work = FineRecompense.objects.filter(fine=OuterRef("pk")).filter(
            Q(outcome="") | Q(outcome=FineRecompense.Outcome.DONE, covers__isnull=True)
        )
        return (
            self.not_void()
            .filter(uncontested | Q(status=Fine.Status.DECIDED), invoiced_at__isnull=True)
            .exclude(Exists(work))
        )

    def unpaid(self) -> FineQuerySet:
        """Fines whose invoice went out and nobody has paid; :attr:`Fine.is_payable` for one row.

        One held for repair is not among them: holding it takes its invoice back.
        """
        return self.not_void().filter(invoiced_at__isnull=False, paid_at__isnull=True)


class Fine(models.Model):
    """A fine under the Fines & Remediation Charges Policy v1.0.0 (#1676): what happened, what it costs, where it stands.

    Every rule lives in :mod:`billing.fines`: the amounts and splits, who may do what, and each move
    between states. A row starts as a draft its issuer may still edit; the notice email freezes it.
    ``sent_at`` is set only once that email went out, in the same transaction, so a fine whose notice
    failed is still unsent and stands against nobody. ``amount`` always equals the sum of its
    :class:`FineSplit` lines.

    ``invoiced_at`` works the same way for the invoice. The member pays through Stripe Checkout, never the
    tab or credit; ``paid_cents`` is what Stripe took, so what a later reduction or void sends back is
    ``paid_cents`` less what is still owed (the ``RefundableSource`` surface below).

    Its source of authority may let the member work it off (:class:`FineRecompense`). That holds the fine and
    blanks ``invoiced_at``, so nothing can be paid; what is left once the work is marked gets a new invoice.
    """

    class Tier(models.IntegerChoices):
        NUISANCE = 1, "Tier 1: Nuisance"
        LABOR = 2, "Tier 2: Labor"
        DAMAGE = 3, "Tier 3: Negligent damage"
        NAMED = 4, "Tier 4: Named fine"

    class Named(models.TextChoices):
        """The policy's Appendix A. Prices and splits are ``billing.fines.NAMED_FINES``."""

        SAWSTOP = "sawstop", "SawStop activation"
        DUMPSTER = "dumpster", "Dumpster misuse"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        AWAITING_APPROVAL = "awaiting_approval", "Awaiting approval"
        APPROVED = "approved", "Approved, not sent"
        SENT = "sent", "Sent"
        CONTESTED = "contested", "Contested"
        DECIDED = "decided", "Decided"
        CANCELLED = "cancelled", "Cancelled"

    class Decision(models.TextChoices):
        UPHOLD = "uphold", "Upheld"
        REDUCE = "reduce", "Reduced"
        VOID = "void", "Voided"

    UNSENT_STATUSES: ClassVar[tuple[str, ...]] = (Status.DRAFT, Status.AWAITING_APPROVAL, Status.APPROVED)
    #: The policy's 30 days unresolved, counted from the invoice: admins are told, and the register says so.
    UNPAID_FLAG_AFTER: ClassVar[timedelta] = timedelta(days=30)

    form_key = models.UUIDField(
        default=uuid4,
        unique=True,
        editable=False,
        help_text="Drawn with the empty form, so the same form posted twice makes one fine.",
    )
    member = models.ForeignKey(
        "membership.Member", on_delete=models.PROTECT, related_name="fines", help_text="Who is fined."
    )
    guild = models.ForeignKey(
        "membership.Guild",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines",
        help_text="The guild it is against. Blank when no guild space was involved.",
    )
    issued_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="fines_issued",
        help_text="The officer or admin who wrote it.",
    )
    source_of_authority = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="fines_authorized",
        help_text="The policy's source of authority: whose call the fine is, who may not be who wrote it.",
    )
    incident_date = models.DateField(
        help_text="The day it happened. Fines for one member, guild and day are one incident."
    )
    description = models.TextField(help_text="What happened, as the notice tells the member.")
    photo = models.ImageField(
        upload_to=_fine_photo_path,
        blank=True,
        validators=[validate_image_size],
        help_text="An optional photo, shown only through hub_fine_photo to people who may see the fine.",
    )
    tier = models.PositiveSmallIntegerField(choices=Tier.choices, help_text="The policy's tier.")
    named_fine = models.CharField(
        max_length=20, choices=Named.choices, blank=True, default="", help_text="Which named fine, for Tier 4 only."
    )
    labor_hours = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True, help_text="Hours of labor (Tier 2, and Tier 3 if any)."
    )
    labor_payee = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines_labored",
        help_text="Who did the work, or the SawStop replacement, and is owed the labor share.",
    )
    parts_cost = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="What the parts cost (Tier 3). Blank on a draft until the receipt is in.",
    )
    parts_payee = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines_supplied",
        help_text="Who paid for the parts and is owed them back.",
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=_ZERO,
        help_text=(
            "What the fine comes to, in dollars, after any reduction or part worked off. "
            "A voided, cancelled or wholly worked off fine keeps it and owes nothing."
        ),
    )
    original_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="The amount on the notice, frozen when it was sent. A reduction lowers amount, never this.",
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT, help_text="Where the fine stands."
    )
    approved_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines_approved",
        help_text="The admin who approved sending it, when it needed approval.",
    )
    approved_at = models.DateTimeField(null=True, blank=True, help_text="When it was approved.")
    sent_at = models.DateTimeField(
        null=True, blank=True, help_text="When the notice went out. Blank means the fine does not stand."
    )
    contest_deadline = models.DateTimeField(
        null=True, blank=True, help_text="48 hours after sent_at. From this moment on the fine can't be contested."
    )
    contest_text = models.TextField(blank=True, default="", help_text="Why the member contests it, in their words.")
    contested_at = models.DateTimeField(null=True, blank=True, help_text="When the member contested it.")
    decision = models.CharField(
        max_length=10,
        choices=Decision.choices,
        blank=True,
        default="",
        help_text="What was decided on a contested fine.",
    )
    decision_note = models.TextField(blank=True, default="", help_text="Why, as the member reads it.")
    decided_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines_decided",
        help_text="Who decided it.",
    )
    decided_at = models.DateTimeField(null=True, blank=True, help_text="When it was decided.")
    cancelled_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fines_cancelled",
        help_text="Who cancelled it after it was sent: its writer, or an admin.",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True, help_text="When it was cancelled.")
    invoiced_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the invoice email went out. Blank means it can't be paid yet, or is held for repair.",
    )
    unpaid_flagged_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When admins were told, once, that it was still unpaid 30 days after its invoice.",
    )
    stripe_session_id = models.CharField(
        max_length=255, blank=True, default="", help_text="The newest Stripe Checkout Session opened to pay it, if any."
    )
    stripe_payment_id = models.CharField(
        max_length=255, blank=True, default="", help_text="The Stripe PaymentIntent that paid it; blank until paid."
    )
    paid_at = models.DateTimeField(null=True, blank=True, help_text="When Stripe confirmed the payment.")
    paid_cents = models.PositiveIntegerField(
        default=0, help_text="What Stripe took, in cents, before any refund. A later reduction never changes it."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the fine was first saved.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When the row last changed.")

    objects = FineQuerySet.as_manager()

    # Whether the email about the move just made went out; set by billing.fines on the row it returns, never stored.
    told: bool = False
    # What that move did with the member's money, set the same way: cents sent back, whether Stripe refused to, and
    # what the receipt says of a payment it recorded.
    sent_back: int = 0
    refund_refused: bool = False
    paid_line: str = ""

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["member", "guild", "incident_date"], name="fine_incident_idx"),
            models.Index(fields=["member", "sent_at"], name="fine_member_sent_idx"),
        ]
        constraints = [
            # A fine with no send time does not stand, so no status past the notice exists without one.
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=("draft", "awaiting_approval", "approved"),
                        sent_at__isnull=True,
                        contest_deadline__isnull=True,
                        original_amount__isnull=True,
                    )
                    | (
                        ~Q(status__in=("draft", "awaiting_approval", "approved"))
                        & Q(
                            sent_at__isnull=False,
                            contest_deadline__isnull=False,
                            original_amount__gt=0,
                            amount__gt=0,
                        )
                    )
                ),
                name="ck_fine_sent_is_stamped",
            ),
            models.CheckConstraint(
                condition=(Q(tier=4) & ~Q(named_fine="")) | (~Q(tier=4) & Q(named_fine="")),
                name="ck_fine_named_is_tier_4",
            ),
            models.CheckConstraint(
                condition=Q(guild__isnull=False) | Q(tier=1) | Q(named_fine="dumpster"),
                name="ck_fine_without_guild",
            ),
            models.CheckConstraint(
                condition=(
                    Q(decision="", decided_at__isnull=True, decided_by__isnull=True)
                    | (~Q(decision="") & Q(decided_at__isnull=False, decided_by__isnull=False))
                ),
                name="ck_fine_decision_is_signed",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="cancelled", cancelled_at__isnull=False, cancelled_by__isnull=False)
                    | (~Q(status="cancelled") & Q(cancelled_at__isnull=True, cancelled_by__isnull=True))
                ),
                name="ck_fine_cancel_is_signed",
            ),
            # Only a fine that stands is invoiced: never one still contested, or cancelled.
            models.CheckConstraint(
                condition=Q(invoiced_at__isnull=True) | Q(status__in=("sent", "decided")),
                name="ck_fine_invoiced_stands",
            ),
            models.CheckConstraint(
                condition=(
                    Q(paid_at__isnull=True, paid_cents=0, stripe_payment_id="")
                    | (Q(paid_at__isnull=False, paid_cents__gt=0, invoiced_at__isnull=False) & ~Q(stripe_payment_id=""))
                ),
                name="ck_fine_paid_is_stamped",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_status_display()} fine, {self.amount_display}: {self.member.staff_label}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Downscale a fresh photo and strip its location data; a replaced one leaves storage."""
        from core.files import delete_orphan_on_replace
        from core.images import normalize_field_if_uploaded

        delete_orphan_on_replace(self, "photo")
        normalize_field_if_uploaded(self, "photo", max_long_edge=1600)
        super().save(*args, **kwargs)

    @property
    def is_unsent(self) -> bool:
        return self.status in self.UNSENT_STATUSES

    @property
    def is_void(self) -> bool:
        return self.decision == self.Decision.VOID

    @property
    def is_cancelled(self) -> bool:
        return self.status == self.Status.CANCELLED

    @property
    def is_reduced(self) -> bool:
        return self.decision == self.Decision.REDUCE

    @property
    def came_down(self) -> bool:
        """Whether it is less than its notice said: reduced, or part of it worked off."""
        return self.original_amount is not None and self.amount < self.original_amount

    @property
    def amount_display(self) -> str:
        """What is owed, e.g. "$1,250.00"."""
        return f"${self.amount:,.2f}"

    @property
    def original_amount_display(self) -> str:
        """The amount on the notice; blank before it is sent."""
        return "" if self.original_amount is None else f"${self.original_amount:,.2f}"

    @property
    def tier_label(self) -> str:
        """The tier as a person reads it, naming the named fine: "Tier 4: SawStop activation"."""
        if self.named_fine:
            return f"Tier {self.tier}: {self.get_named_fine_display()}"
        return self.get_tier_display()

    @property
    def guild_label(self) -> str:
        return "No guild space involved" if self.guild is None else self.guild.name

    @property
    def outcome_label(self) -> str:
        """Where it stands in a word or two: the work agreed on, the decision once there is one, else the status."""
        if self.is_held and self.status != self.Status.CONTESTED:
            return f"On hold for {cast(FineRecompense, self.recompense).kind_words}"
        if self.is_worked_off:
            return f"Settled by {cast(FineRecompense, self.recompense).kind_words}"
        return self.get_decision_display() if self.decision else self.get_status_display()

    def contest_open(self, now: datetime | None = None) -> bool:
        """Whether the member may contest at ``now``: sent, and strictly before the deadline, held for repair or not.

        At exactly 48 hours the window is closed, so a contest and the billing of an uncontested fine,
        which starts at the deadline, can never both be allowed at one moment. One worked off is over.
        """
        return (
            self.status == self.Status.SENT
            and self.contest_deadline is not None
            and (now or timezone.now()) < self.contest_deadline
            and not self.is_worked_off
        )

    # --- The invoice and its payment ----------------------------------------

    def stands(self, now: datetime | None = None) -> bool:
        """Whether the member owes it at ``now``: nobody contested it in time, or it was upheld or reduced."""
        if self.status == self.Status.DECIDED or self.invoiced_at is not None:
            return not self.is_void
        return (
            self.status == self.Status.SENT
            and self.contest_deadline is not None
            and (now or timezone.now()) >= self.contest_deadline
        )

    def awaits_invoice(self, now: datetime | None = None) -> bool:
        """Whether its invoice is due at ``now`` and has not gone out: it stands, and no agreed work holds or settled it."""
        return self.invoiced_at is None and self.stands(now) and not self.is_held and not self.is_worked_off

    @property
    def is_paid(self) -> bool:
        return self.paid_at is not None

    @property
    def can_change(self) -> bool:
        """Whether it stands and so may still be reduced or voided: invoiced or not, held or not, paid or not.

        That is from the moment its 48 hours end uncontested, or once it was upheld or reduced. Work done for all of
        it ends it.
        """
        return self.stands() and not self.is_worked_off

    @property
    def is_payable(self) -> bool:
        """Whether the member can pay it now: invoiced, not paid, not voided."""
        return self.invoiced_at is not None and not self.is_void and not self.is_paid

    @property
    def payment_label(self) -> str:
        """Unpaid, Paid or Refunded once it is invoiced; "" before that, and for a voided one, which reads Voided."""
        if self.is_void:
            return ""
        if self.is_paid:
            return "Refunded" if self.refund_state == "full" else "Paid"
        if self.is_overdue:
            return "Unpaid over 30 days"
        return "Unpaid" if self.is_payable else ""

    @property
    def shows_decision_apart(self) -> bool:
        """Whether its label says something other than the decision, so the register adds the decision under it."""
        return (self.payment_label or self.outcome_label) != self.get_decision_display()

    @property
    def is_overdue(self) -> bool:
        """Whether it is unpaid 30 days after its invoice. It flags the fine and does nothing else."""
        return self.is_payable and timezone.now() - cast(datetime, self.invoiced_at) >= self.UNPAID_FLAG_AFTER

    # --- Work instead of paying ---------------------------------------------

    @property
    def recompense(self) -> FineRecompense | None:
        """The newest work agreed on for it, still under way or marked. Iterates ``recompenses.all()``, for a prefetch."""
        return next(iter(self.recompenses.all()), None)

    @property
    def is_held(self) -> bool:
        """Whether agreed work holds it: no invoice goes out and it can't be paid until that work is marked."""
        if self.is_void or self.is_cancelled or self.is_paid:
            return False
        return self.recompense is not None and self.recompense.is_open

    @property
    def is_worked_off(self) -> bool:
        """Whether work done covered all that was left of it, so nothing is owed, not even by a payment that still landed."""
        work = self.recompense
        return work is not None and work.outcome == work.Outcome.DONE and work.covers is None

    @property
    def paid_display(self) -> str:
        return f"${cents_to_dollars(self.paid_cents):,.2f}"

    @property
    def owed_cents(self) -> int:
        """What the fine comes to as it stands: its amount, or nothing once voided, cancelled or worked off."""
        return 0 if self.is_void or self.is_cancelled or self.is_worked_off else dollars_to_cents(self.amount)

    @property
    def due_back_cents(self) -> int:
        """What the member is owed back now: paid, less what the fine comes to, less every refund that went or is going."""
        sent = sum(r.amount_cents for r in self.refunds.all() if r.status != PaymentRefund.Status.FAILED)
        return max(0, self.paid_cents - self.owed_cents - sent)

    # --- Refund engine surface (billing.refunds.RefundableSource) -----------

    @property
    def refund_payment_intent_id(self) -> str:
        return self.stripe_payment_id

    @property
    def amount_refunded_cents(self) -> int:
        """Sum of succeeded refunds. Iterates ``refunds.all()`` so a prefetching caller pays no query per row."""
        return sum(r.amount_cents for r in self.refunds.all() if r.status == PaymentRefund.Status.SUCCEEDED)

    @property
    def refundable_cents(self) -> int:
        return self.paid_cents - self.amount_refunded_cents

    @property
    def failed_refunds(self) -> list[OwedRefund]:
        """The refunds Stripe refused, newest first, each with what is still owed of it and Retry would send.

        Together never more than :attr:`due_back_cents`: once the money went back another way, a refund made in
        the Stripe dashboard say, a refused one is owed less, or nothing and is not listed.
        """
        left = self.due_back_cents
        found: list[OwedRefund] = []
        for refund in self.refunds.all():
            if refund.status == PaymentRefund.Status.FAILED and left:
                found.append(OwedRefund(refund, min(refund.amount_cents, left)))
                left -= found[-1].cents
        return found

    @property
    def refund_state(self) -> str:
        """``"none" | "partial" | "full" | "failed"``: the Payments panel's badge vocabulary."""
        if self.failed_refunds:
            return "failed"
        if self.amount_refunded_cents == 0:
            return "none"
        return "partial" if self.refundable_cents > 0 else "full"

    @property
    def item_label(self) -> str:
        """What was paid for, on Stripe's page, the receipts and the ledger: "Fine, Tier 2: Labor, Wood Shop"."""
        return ", ".join(["Fine", self.tier_label, *([] if self.guild is None else [self.guild.name])])

    def refund_receipt_context(self) -> dict[str, Any]:
        """The documented context keys the shared refund service reads (see the protocol)."""
        from django.urls import reverse

        from billing.fines import fine_url

        return {
            "item_title": self.item_label,
            "recipient_email": self.member.primary_email,
            "recipient_name": self.member.display_name,
            "payer_name": self.member.staff_label,
            "member": self.member,
            "manage_url": fine_url(self),
            "in_app_url": reverse("hub_fine", args=[self.pk]),
        }

    def on_fully_refunded(self, reason: str, actor: User | None) -> None:
        """Nothing to flip: whether a fine was refunded is read off its refund rows (:attr:`refund_state`)."""


class FineSplit(models.Model):
    """One line of who a fine's money goes to (#1676). A fine's lines always sum to its amount.

    Rewritten while the fine is unsent; frozen by the notice, and changed after that only by a reduction or by
    work that took part of the fine off.
    """

    class RecipientType(models.TextChoices):
        ADMIN = "admin", "Admin"
        GUILD = "guild", "Guild"
        MEMBER = "member", "Member"

    class Reason(models.TextChoices):
        """Why this recipient is paid; a member's LABOR and PARTS lines are what their payout pays."""

        SHARE = "share", "Share"
        LABOR = "labor", "Labor"
        PARTS = "parts", "Parts at cost"

    fine = models.ForeignKey(Fine, on_delete=models.CASCADE, related_name="splits", help_text="The fine being split.")
    recipient_type = models.CharField(max_length=10, choices=RecipientType.choices, help_text="Who this line pays.")
    reason = models.CharField(max_length=10, choices=Reason.choices, help_text="What it pays them for.")
    guild = models.ForeignKey(
        "membership.Guild",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fine_splits",
        help_text="The guild paid, for a guild line only.",
    )
    member = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fine_splits",
        help_text="The member paid, for a member line only. Blank on a draft that does not name them yet.",
    )
    label = models.CharField(max_length=60, help_text='What the line is, e.g. "Blade".')
    amount = models.DecimalField(max_digits=10, decimal_places=2, help_text="Dollars this recipient gets.")
    position = models.PositiveSmallIntegerField(default=0, help_text="Order on the fine's page, lowest first.")

    class Meta:
        ordering = ["fine_id", "position"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gte=0), name="ck_finesplit_not_negative"),
            models.CheckConstraint(
                condition=(
                    Q(recipient_type="admin", guild__isnull=True, member__isnull=True)
                    | Q(recipient_type="guild", guild__isnull=False, member__isnull=True)
                    | Q(recipient_type="member", guild__isnull=True)
                ),
                name="ck_finesplit_recipient",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.label}: {self.recipient_name} {self.amount_display}"

    @property
    def recipient_name(self) -> str:
        if self.guild is not None:
            return self.guild.name
        if self.member is not None:
            return cast(str, self.member.finance_name)
        return "Admin" if self.recipient_type == self.RecipientType.ADMIN else "Not named yet"

    @property
    def amount_display(self) -> str:
        return f"${self.amount:,.2f}"


class FineRecompense(models.Model):
    """Work a fine's source of authority agreed the member may do instead of paying it, all or part (#1676).

    Written and marked by :func:`billing.fines.hold` and :func:`billing.fines.mark_work`, under the fine's row lock.
    While the newest one is unmarked the fine is held (:attr:`Fine.is_held`). Rows are kept, so a fine shows what
    was agreed before.
    """

    class Kind(models.TextChoices):
        REPAIR = "repair", "Repair or undo the damage"
        OTHER = "other", "Other work for the guild or the community"

    class Outcome(models.TextChoices):
        DONE = "done", "Done"
        NOT_ACCEPTED = "not_accepted", "Not good enough"

    fine = models.ForeignKey(
        Fine, on_delete=models.CASCADE, related_name="recompenses", help_text="The fine it is done instead of paying."
    )
    kind = models.CharField(max_length=10, choices=Kind.choices, help_text="A repair, or other work.")
    covers = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Dollars that come off the fine when it is done. Blank means all that is left of the fine.",
    )
    due_on = models.DateField(help_text="The day it should be done by. Passing it changes nothing by itself.")
    note = models.TextField(help_text="What the member agreed to do, as they read it.")
    approved_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="fine_recompenses_approved",
        help_text="Who approved it: the source of authority, or an admin when they can't be reached.",
    )
    approved_at = models.DateTimeField(help_text="When it was approved, and the fine went on hold.")
    outcome = models.CharField(
        max_length=15,
        choices=Outcome.choices,
        blank=True,
        default="",
        help_text="How it was marked. Blank while it is under way.",
    )
    marked_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="fine_recompenses_marked",
        help_text="Who marked it.",
    )
    marked_at = models.DateTimeField(null=True, blank=True, help_text="When it was marked.")
    overdue_told_at = models.DateTimeField(
        null=True, blank=True, help_text="When whoever marks it was told, once, that its due date had passed."
    )

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(fields=["fine"], condition=Q(outcome=""), name="uq_finerecompense_one_open"),
            models.CheckConstraint(condition=Q(covers__isnull=True) | Q(covers__gt=0), name="ck_finerecompense_covers"),
            models.CheckConstraint(
                condition=(
                    Q(outcome="", marked_at__isnull=True, marked_by__isnull=True)
                    | (~Q(outcome="") & Q(marked_at__isnull=False, marked_by__isnull=False))
                ),
                name="ck_finerecompense_marked_signed",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}, {self.get_outcome_display() or 'under way'}: fine {self.fine_id}"

    @property
    def is_open(self) -> bool:
        return not self.outcome

    @property
    def is_done(self) -> bool:
        return self.outcome == self.Outcome.DONE

    @property
    def kind_words(self) -> str:
        """The kind inside a sentence or a label: "repair" or "other work"."""
        return "repair" if self.kind == self.Kind.REPAIR else "other work"

    @property
    def covers_display(self) -> str:
        """What it takes off the fine: "$20.00", or "" when it covers all of it."""
        return "" if self.covers is None else f"${self.covers:,.2f}"
