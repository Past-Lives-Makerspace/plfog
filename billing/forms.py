"""Forms for billing admin operations and tab-item entry."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django import forms
from django.utils import timezone
from django.utils.text import get_text_list
from django.forms import BaseInlineFormSet, inlineformset_factory

from billing.models import BillingSettings, GiftCertificate, PaymentRefund, Product, ProductRevenueSplit
from core.forms import ReportPeriodForm
from core.reports import report_months
from membership.models import Guild, Member

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser

    from billing.exceptions import TabLimitExceededError, TabLockedError  # noqa: F401
    from billing.models import Tab, TabEntry

    UserLike = AbstractBaseUser | AnonymousUser | None


# Context values used by TabItemForm to select field set + editability.
CONTEXT_MEMBER_GUILD_PAGE = "member_guild_page"
CONTEXT_MEMBER_TAB_PAGE = "member_tab_page"
CONTEXT_ADMIN_DASHBOARD = "admin_dashboard"

VALID_CONTEXTS = {
    CONTEXT_MEMBER_GUILD_PAGE,
    CONTEXT_MEMBER_TAB_PAGE,
    CONTEXT_ADMIN_DASHBOARD,
}


class TabItemForm(forms.Form):
    """Unified tab-item entry form for admin and member contexts.

    Three contexts:
      * ``member_guild_page`` — guild is fixed; member picks a product (or
        enters custom description + amount for EYOP).  Splits for custom
        EYOP entries default to ``admin %`` from ``BillingSettings`` plus
        the rest to the page's guild.
      * ``member_tab_page`` — member adds an item from their tab page; must
        pick a product (splits come from the product).
      * ``admin_dashboard`` — staff adds an entry to a member's tab.  Either
        pick a product (splits come from the product) or post a
        ``CustomSplitFormSet`` alongside.
    """

    description = forms.CharField(
        max_length=500,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "What is this charge for?"}),
        label="Description",
    )
    amount = forms.DecimalField(
        max_digits=8,
        decimal_places=2,
        required=False,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"placeholder": "0.00", "step": "0.01"}),
        label="Amount ($)",
    )

    def __init__(
        self,
        *args: Any,
        context: str,
        user: "UserLike" = None,
        guild: Guild | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if context not in VALID_CONTEXTS:
            raise ValueError(f"Unknown TabItemForm context: {context}")
        self.context = context
        self.user = user
        self.fixed_guild = guild

        # Context-dependent fields
        if context == CONTEXT_ADMIN_DASHBOARD:
            self.fields["member"] = forms.ModelChoiceField(
                queryset=Member.objects.filter(status=Member.Status.ACTIVE),
                label="Member",
            )
            self.fields["product"] = forms.ModelChoiceField(
                queryset=Product.objects.select_related("guild"),
                required=False,
                empty_label="— Manual entry —",
                label="Product",
            )
            self.fields["guild"] = forms.ModelChoiceField(
                queryset=Guild.objects.filter(is_active=True).order_by("name"),
                required=False,
                empty_label="— Auto (from product) —",
                label="Guild",
            )
        elif context == CONTEXT_MEMBER_TAB_PAGE:
            self.fields["product"] = forms.ModelChoiceField(
                queryset=Product.objects.select_related("guild"),
                required=False,
                empty_label="— Manual entry (no product) —",
                label="Product",
            )
        elif (
            context == CONTEXT_MEMBER_GUILD_PAGE
        ):  # pragma: no branch — VALID_CONTEXTS guard makes other branch unreachable
            if guild is None:
                raise ValueError("member_guild_page context requires guild=<Guild>")
            self.fields["description"].required = True
            self.fields["amount"].required = True
            self.fields["quantity"] = forms.IntegerField(
                min_value=1,
                max_value=99,
                initial=1,
                required=True,
                widget=forms.NumberInput(attrs={"step": "1", "value": "1"}),
                label="Quantity",
            )

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        product = cleaned.get("product")
        self._fill_from_product(cleaned, product)
        return cleaned

    def _fill_from_product(self, cleaned: dict[str, Any], product: Product | None) -> None:
        if product is not None:
            cleaned["description"] = product.name
            cleaned["amount"] = product.price
            return
        if self.context == CONTEXT_MEMBER_GUILD_PAGE:
            return
        if not cleaned.get("description") or not cleaned.get("amount"):
            raise forms.ValidationError("Either select a product or enter a description and amount.")

    def save(
        self,
        *,
        tab: Tab,
        splits: list[dict[str, Any]] | None = None,
    ) -> TabEntry:
        """Create a TabEntry on ``tab`` using ``Tab.add_entry``.

        For product entries, splits come from the product (pass
        ``splits=None``). For custom entries, ``splits`` is required.
        """
        if not self.is_valid():
            raise RuntimeError("call form.is_valid() before save()")
        product = self.cleaned_data.get("product")
        if product is None and splits is None:
            raise ValueError("Custom entries (no product) require explicit splits.")
        return tab.add_entry(
            description=self.cleaned_data["description"],
            amount=self.cleaned_data["amount"],
            added_by=self.user,  # type: ignore[arg-type]  # views gate on @login_required
            is_self_service=(self.context != CONTEXT_ADMIN_DASHBOARD),
            product=product,
            splits=splits,
        )

    def apply_to_tab(
        self,
        tab: Tab,
        *,
        added_by: "UserLike",
        is_self_service: bool,
    ) -> TabEntry:
        """Back-compat wrapper used by the hub views.

        For ``member_guild_page`` custom entries, auto-constructs splits
        using ``BillingSettings.default_admin_percent`` on admin plus the
        remainder to the page's fixed guild.  Admin-context callers should
        prefer ``save()`` directly so they can attach a custom splits
        formset.
        """
        if not self.is_valid():
            raise RuntimeError("call form.is_valid() before apply_to_tab()")
        # Re-bind context-ish attrs the plan's save() uses
        self.user = added_by
        product = self.cleaned_data.get("product")
        splits: list[dict[str, Any]] | None = None
        if product is None:
            splits = self._default_custom_splits()
        return tab.add_entry(
            description=self.cleaned_data["description"],
            amount=self.cleaned_data["amount"],
            added_by=added_by,  # type: ignore[arg-type]  # views gate on @login_required
            is_self_service=is_self_service,
            product=product,
            splits=splits,
        )

    def _default_custom_splits(self) -> list[dict[str, Any]]:
        """Default splits for a custom entry when no explicit formset is posted.

        Only sensible for ``member_guild_page`` where a fixed guild is known.
        The admin dashboard path must always post an explicit splits formset.
        """
        if self.context != CONTEXT_MEMBER_GUILD_PAGE or self.fixed_guild is None:
            raise ValueError("Custom entries outside member_guild_page require explicit splits.")
        admin_percent: Decimal = BillingSettings.load().default_admin_percent
        guild_percent = Decimal("100") - admin_percent
        return [
            {
                "recipient_type": ProductRevenueSplit.RecipientType.ADMIN,
                "guild": None,
                "percent": admin_percent,
            },
            {
                "recipient_type": ProductRevenueSplit.RecipientType.GUILD,
                "guild": self.fixed_guild,
                "percent": guild_percent,
            },
        ]


class _SplitRowForm(forms.Form):
    """Single row of a non-model ``CustomSplitFormSet``."""

    recipient_type = forms.ChoiceField(choices=ProductRevenueSplit.RecipientType.choices)
    guild = forms.ModelChoiceField(queryset=Guild.objects.all(), required=False)
    percent = forms.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.01"),
        max_value=Decimal("100"),
    )


class _BaseCustomSplitFormSet(forms.BaseFormSet):
    """Validates sum=100, >=1 row, no duplicate guilds, recipient/guild rules.

    Intentionally parallel to ``_BaseProductSplitFormSet`` — same shape, but
    operates on a non-model ``BaseFormSet`` since custom-entry splits aren't
    backed by ``ProductRevenueSplit`` rows.
    """

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        active = [f.cleaned_data for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE", False)]
        if not active:  # pragma: no cover — defensive; validate_min=True raises before clean() runs
            raise forms.ValidationError("At least one split row is required.")
        total = sum((row["percent"] for row in active), Decimal("0"))
        if total != Decimal("100"):
            raise forms.ValidationError(f"Splits must sum to 100% — currently {total}%.")
        seen_admin = False
        seen_guilds: set[int] = set()
        for row in active:
            rtype = row["recipient_type"]
            guild = row.get("guild")
            if rtype == ProductRevenueSplit.RecipientType.ADMIN:
                if guild is not None:
                    raise forms.ValidationError("Admin rows must not select a guild.")
                if seen_admin:
                    raise forms.ValidationError("Only one Admin row is allowed.")
                seen_admin = True
            else:
                if guild is None:
                    raise forms.ValidationError("Guild rows must select a guild.")
                if guild.pk in seen_guilds:
                    raise forms.ValidationError(f"Guild '{guild.name}' appears more than once.")
                seen_guilds.add(guild.pk)

    def to_split_dicts(self) -> list[dict[str, Any]]:
        """Serialize active rows into the dict shape ``Tab.add_entry`` expects."""
        out: list[dict[str, Any]] = []
        for f in self.forms:
            if not f.cleaned_data or f.cleaned_data.get("DELETE"):
                continue
            out.append(
                {
                    "recipient_type": f.cleaned_data["recipient_type"],
                    "guild": f.cleaned_data.get("guild"),
                    "percent": f.cleaned_data["percent"],
                }
            )
        return out


CustomSplitFormSet = forms.formset_factory(
    _SplitRowForm,
    formset=_BaseCustomSplitFormSet,
    extra=0,
    min_num=1,
    validate_min=True,
    can_delete=True,
)


class VoidTabEntryForm(forms.Form):
    """Form for voiding a tab entry. Reason is required."""

    reason = forms.CharField(
        max_length=500,
        widget=forms.TextInput(attrs={"placeholder": "Reason for voiding"}),
        label="Void Reason",
    )


class BillingSettingsForm(forms.ModelForm):
    """Admin form for editing the BillingSettings singleton."""

    class Meta:
        model = BillingSettings
        fields = [
            "charge_frequency",
            "charge_time",
            "charge_day_of_week",
            "charge_day_of_month",
            "default_tab_limit",
            "default_admin_percent",
            "max_retry_attempts",
            "retry_interval_hours",
            "gift_certificates_enabled",
            "piece_sales_enabled",
        ]
        widgets = {
            "charge_frequency": forms.Select(),
            "charge_time": forms.TimeInput(attrs={"type": "time"}),
        }
        labels = {"default_admin_percent": "Past Lives % on custom guild items"}
        help_texts = {
            "default_admin_percent": (
                "When a member adds a custom item to their tab from a guild page, Past Lives keeps this share "
                "and the guild gets the rest."
            ),
        }

    def error_summary(self) -> str:
        """Each failing field's label and errors, for the one message the Settings tab shows after a refused save."""
        return "; ".join(
            f"{self[name].label if name in self.fields else 'Settings'}: {' '.join(map(str, errors))}"
            for name, errors in self.errors.items()
        )

    def clean_default_tab_limit(self) -> Decimal:
        value: Decimal = self.cleaned_data["default_tab_limit"]
        if value < Decimal("0.00"):
            raise forms.ValidationError("Tab limit must be zero or positive.")
        return value


def _format_percent(total: Decimal) -> str:
    """Render a percent sum without scientific notation or trailing zeros (105.00 -> "105")."""
    return f"{total:.2f}".rstrip("0").rstrip(".")


class ReconciliationSettingsForm(forms.ModelForm):
    """Editable split percentages on BillingSettings — each triad, the cubby pair (#979) and the piece sale pair
    (#1484), must sum to 100.00."""

    _ORIENTATION = ["orientation_orientator_percent", "orientation_guild_percent", "orientation_pl_percent"]
    _CLASS = ["class_instructor_percent", "class_guild_percent", "class_pl_percent"]
    _RESERVATION = ["reservation_manager_percent", "reservation_guild_percent", "reservation_pl_percent"]
    _CUBBY = ["cubby_guild_percent", "cubby_pl_percent"]
    _PIECE = ["piece_artist_percent", "piece_pl_percent"]

    class Meta:
        model = BillingSettings
        fields = [
            "orientation_orientator_percent",
            "orientation_guild_percent",
            "orientation_pl_percent",
            "class_instructor_percent",
            "class_guild_percent",
            "class_pl_percent",
            "reservation_manager_percent",
            "reservation_guild_percent",
            "reservation_pl_percent",
            "cubby_guild_percent",
            "cubby_pl_percent",
            "piece_artist_percent",
            "piece_pl_percent",
        ]

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        self._check_triad(cleaned, self._ORIENTATION, "Orientation")
        self._check_triad(cleaned, self._CLASS, "Class")
        self._check_triad(cleaned, self._RESERVATION, "Reservation")
        self._check_triad(cleaned, self._CUBBY, "Cubby")
        self._check_triad(cleaned, self._PIECE, "Piece sale")
        return cleaned

    def _check_triad(self, cleaned: dict[str, Any], fields: list[str], label: str) -> None:
        raw = [cleaned.get(name) for name in fields]
        if any(value is None for value in raw):
            return  # a per-field bound error already fired
        values = [Decimal(str(value)) for value in raw]
        total = sum(values, Decimal("0"))
        if total != Decimal("100"):
            message = f"{label} percentages must add up to 100 (currently {_format_percent(total)})."
            for name in fields:
                self.add_error(name, message)


class TransactionAdjustmentForm(forms.Form):
    """Per-transaction reconciliation override: omit the transaction or re-split it.

    Class, orientation and reservation transactions expose one percent field per recipient
    (the triad must sum to 100 unless omitted), and a cubby payment its pair (#979). Tab charges
    are omit-only.
    """

    _PERCENT_KEYS: dict[str, list[tuple[str, str]]] = {
        "class": [("instructor", "Instructor"), ("guild", "Guild"), ("pl", "Past Lives")],
        "orientation": [("orientator", "Orientor"), ("guild", "Guild"), ("pl", "Past Lives")],
        "reservation": [("manager", "Manager"), ("guild", "Guild"), ("pl", "Past Lives")],
        # The guild's share of a cubby payment is paid to the guild's cubby payee (#979).
        "cubby": [("cubby_payee", "Guild"), ("pl", "Past Lives")],
        "tab": [],
    }

    is_omitted = forms.BooleanField(required=False, label="Do not count this transaction")
    reason = forms.CharField(required=False, widget=forms.TextInput, label="Reason")

    def __init__(self, *args: Any, source_kind: str, source_pk: int, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if source_kind not in self._PERCENT_KEYS:
            raise ValueError(f"Unknown source_kind: {source_kind}")
        self.source_kind = source_kind
        self.source_pk = source_pk
        self.percent_keys = [key for key, _ in self._PERCENT_KEYS[source_kind]]
        for key, label in self._PERCENT_KEYS[source_kind]:
            self.fields[f"percent_{key}"] = forms.DecimalField(
                max_digits=5,
                decimal_places=2,
                min_value=Decimal("0"),
                max_value=Decimal("100"),
                required=False,
                label=f"{label} %",
            )
        self.fields["reason"].help_text = "Internal note. Members never see this."

    @property
    def percent_fields(self) -> list[Any]:
        """The bound percent fields for this source kind (empty for tab charges)."""
        return [self[f"percent_{key}"] for key in self.percent_keys]

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        if cleaned.get("is_omitted") or not self.percent_keys:
            return cleaned
        raw = [cleaned.get(f"percent_{key}") for key in self.percent_keys]
        count = "both" if len(raw) == 2 else "all three"
        if any(value is None for value in raw):
            raise forms.ValidationError(f"Enter {count} percentages.")
        if sum((Decimal(str(value)) for value in raw), Decimal("0")) != Decimal("100"):
            together = "The two" if len(raw) == 2 else "The three"
            raise forms.ValidationError(f"{together} percentages must add up to 100.")
        return cleaned

    def save(self, *, actor: Any) -> Any:
        from billing.models import TransactionAdjustment

        is_omitted = bool(self.cleaned_data["is_omitted"])
        override: dict[str, str] | None = None
        if not is_omitted and self.percent_keys:
            override = {key: str(self.cleaned_data[f"percent_{key}"]) for key in self.percent_keys}
        adjustment, _created = TransactionAdjustment.objects.update_or_create(
            source_kind=self.source_kind,
            source_pk=self.source_pk,
            defaults={
                "is_omitted": is_omitted,
                "override_percents": override,
                "reason": self.cleaned_data.get("reason", ""),
                "created_by": actor if getattr(actor, "pk", None) else None,
            },
        )
        return adjustment


class TakeSnapshotForm(ReportPeriodForm):
    """The Snapshots tab's Take Snapshot (#1897): the dates to freeze, a month that is over or a From and a To, and an
    optional title.

    The page posts only the choice in use, so a posted ``start`` or ``end``, even a blank one, means Dates. Whether a
    range is over yet is ``ReconciliationSnapshot.take``'s to refuse, with the day it can be taken from.
    """

    opens_on_last_month = True

    title = forms.CharField(
        required=False, max_length=255, label="Title (optional)", help_text="For example, December, corrected."
    )

    def __init__(self, data: Any = None) -> None:
        super().__init__(data, months=report_months(None, at_least=25)[1:])  # this month is not over
        self.fields["month"].error_messages["invalid_choice"] = "Pick a month that is over."

    @property
    def is_range(self) -> bool:
        return "start" in self.data or "end" in self.data

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        if not self.is_range and "month" not in self.errors and not cleaned["month"]:
            raise forms.ValidationError("Pick a month, or a From and a To date.")
        return cleaned

    @property
    def period(self) -> tuple[date, date]:
        """The first and last day to freeze, once the form is valid."""
        start, end = self.window
        return timezone.localdate(start), timezone.localdate(end) - timedelta(days=1)


class ConnectPlatformSettingsForm(forms.ModelForm):
    """Admin form for editing the platform Stripe credentials on BillingSettings.

    Lives separately from BillingSettingsForm so it can be POSTed independently
    from a dedicated card on the Settings tab. Which credentials payouts require
    is checked once, by ``BillingSettings.clean``, so each missing field is
    reported once.
    """

    class Meta:
        model = BillingSettings
        fields = [
            "connect_enabled",
            "test_mode",
            "connect_platform_publishable_key",
            "connect_platform_secret_key",
            "connect_platform_webhook_secret",
            "connect_accounts_webhook_secret",
            "test_connect_platform_publishable_key",
            "test_connect_platform_secret_key",
            "test_connect_platform_webhook_secret",
            "test_connect_accounts_webhook_secret",
            "previous_secret_key",
            "previous_webhook_secret",
            "test_previous_secret_key",
            "test_previous_webhook_secret",
        ]
        widgets = {
            "connect_platform_publishable_key": forms.TextInput(
                attrs={"placeholder": "pk_live_…", "autocomplete": "off"}
            ),
            "connect_platform_secret_key": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "sk_live_…", "autocomplete": "off"}
            ),
            "connect_platform_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
            "test_connect_platform_publishable_key": forms.TextInput(
                attrs={"placeholder": "pk_test_…", "autocomplete": "off"}
            ),
            "test_connect_platform_secret_key": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "sk_test_…", "autocomplete": "off"}
            ),
            "test_connect_platform_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
            "connect_accounts_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
            "test_connect_accounts_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
            "previous_secret_key": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "sk_live_…", "autocomplete": "off"}
            ),
            "previous_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
            "test_previous_secret_key": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "sk_test_…", "autocomplete": "off"}
            ),
            "test_previous_webhook_secret": forms.PasswordInput(
                render_value=True, attrs={"placeholder": "whsec_…", "autocomplete": "off"}
            ),
        }


class NewStripeAccountForm(forms.Form):
    """The "Put new account credentials" modal on the Stripe tab (#702).

    Collects the new account's keys for the current mode; ``switch`` hands them to
    ``BillingSettings.switch_to_new_account``, which moves the current keys to Previous account.
    """

    publishable_key = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={"placeholder": "pk_…", "autocomplete": "off"}),
        help_text="The new account's publishable key for this mode.",
    )
    secret_key = forms.CharField(
        max_length=512,
        widget=forms.PasswordInput(attrs={"placeholder": "sk_…", "autocomplete": "off"}),
        help_text="The new account's secret key. Must match the current mode (sk_live_ or sk_test_).",
    )
    webhook_secret = forms.CharField(
        max_length=512,
        widget=forms.PasswordInput(attrs={"placeholder": "whsec_…", "autocomplete": "off"}),
        help_text="Signing secret of the new account's webhook endpoint pointed at this site.",
    )
    accounts_webhook_secret = forms.CharField(
        max_length=512,
        required=False,
        widget=forms.PasswordInput(attrs={"placeholder": "whsec_…", "autocomplete": "off"}),
        help_text="Signing secret of the new account's Connected accounts endpoint. Required while payouts are on.",
    )

    def switch(self, settings: BillingSettings) -> bool:
        """Switch ``settings`` to the new account; on a rejected key add the errors here and return False."""
        try:
            settings.switch_to_new_account(
                publishable_key=self.cleaned_data["publishable_key"],
                secret_key=self.cleaned_data["secret_key"],
                webhook_secret=self.cleaned_data["webhook_secret"],
                accounts_webhook_secret=self.cleaned_data["accounts_webhook_secret"],
            )
        except forms.ValidationError as exc:
            self.add_error(None, exc)
            return False
        return True


class ProductForm(forms.ModelForm):
    """Product fields only — splits are handled by ProductRevenueSplitFormSet."""

    class Meta:
        model = Product
        fields = ["name", "price", "guild"]


class _BaseProductSplitFormSet(BaseInlineFormSet):
    """Validates: >=1 active row, sum=100, no duplicates, recipient_type/guild rules."""

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return  # let per-form errors surface first

        active_rows = [f.cleaned_data for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE", False)]
        if not active_rows:  # pragma: no cover — defensive; validate_min=True raises before clean() runs
            raise forms.ValidationError("At least one revenue split row is required.")

        self._check_total(active_rows)
        self._check_recipient_rules(active_rows)

    @staticmethod
    def _check_total(active_rows: list[dict[str, Any]]) -> None:
        total = sum((row["percent"] for row in active_rows), Decimal("0"))
        if total != Decimal("100"):
            raise forms.ValidationError(f"Revenue splits must sum to 100% — currently {total}%.")

    @staticmethod
    def _check_recipient_rules(active_rows: list[dict[str, Any]]) -> None:
        seen_admin = False
        seen_guilds: set[int] = set()
        for row in active_rows:
            rtype = row["recipient_type"]
            guild = row.get("guild")
            if rtype == ProductRevenueSplit.RecipientType.ADMIN:
                if guild is not None:  # pragma: no cover — model CheckConstraint catches this per-row before clean()
                    raise forms.ValidationError("Admin rows must not select a guild.")
                if seen_admin:
                    raise forms.ValidationError("Only one Admin row is allowed per product.")
                seen_admin = True
            elif rtype == ProductRevenueSplit.RecipientType.GUILD:
                if guild is None:  # pragma: no cover — model CheckConstraint catches this per-row before clean()
                    raise forms.ValidationError("Guild rows must select a guild.")
                if guild.pk in seen_guilds:
                    raise forms.ValidationError(
                        f"Guild '{guild.name}' appears more than once. Each guild may only appear in one split row."
                    )
                seen_guilds.add(guild.pk)


ProductRevenueSplitFormSet: Any = inlineformset_factory(
    Product,
    ProductRevenueSplit,
    formset=_BaseProductSplitFormSet,
    fields=["recipient_type", "guild", "percent"],
    extra=0,
    can_delete=True,
    min_num=1,
    validate_min=True,
)


def build_product_split_formset(
    *,
    data: Any = None,
    instance: Product | None = None,
    prefix: str = "splits",
) -> BaseInlineFormSet:
    """Convenience constructor used by views and tests so the prefix is consistent."""
    return ProductRevenueSplitFormSet(data=data, instance=instance, prefix=prefix)


class RefundShareDecisionForm(forms.Form):
    """Base for the refund modals: the required share choice when the payment's share was already sent (#662).

    When the instructor's or orientor's share of the payment already went out through
    Stripe, the admin must pick: take it back from the payee (a transfer reversal for the
    refunded part) or Past Lives covers it. Otherwise the field does not exist.
    """

    def _add_share_decision(self, source: Any, *, may_choose_share: bool = True) -> None:
        """Add the share choice when a share was sent; ``may_choose_share=False`` takes it back unasked (#1613).

        A class's instructor refunding without the Refunds permission never sees Past Lives
        covers it: no field is added, :attr:`chosen_share_decision` answers Take it back,
        and :attr:`share_taken_back_note` tells them so.
        """
        from billing.payouts import sent_payouts_for

        # Every sent share of the payment: one, or each of a class's instructors (#780). One choice covers them all.
        self.sent_payouts = sent_payouts_for(source)
        self.share_taken_back_note = ""
        if not self.sent_payouts:
            return
        if not may_choose_share:
            payees = get_text_list([payout.payee.finance_name for payout in self.sent_payouts], "and")
            self.share_taken_back_note = (
                f"{payees} already got their share of this payment, so the same part of it is taken back. "
                "If it was already paid out, it comes off the next payment."
            )
            return
        if len(self.sent_payouts) == 1:
            payout = self.sent_payouts[0]
            payee = payout.payee.finance_name
            sent_on = timezone.localtime(payout.sent_at)
            remaining = (payout.amount_cents - payout.reversed_cents) / 100
            take_back = (
                f"Take it back from {payee}. Reversed from their Stripe account; if they've already been "
                "paid out, it comes off their next payment."
            )
            covers = f"Past Lives covers it. {payee} keeps their share."
            label = f"{payee}'s share was already sent (${remaining:.2f} on {sent_on:%b} {sent_on.day})"
        else:
            payees = get_text_list([payout.payee.finance_name for payout in self.sent_payouts], "and")
            remaining = sum(payout.amount_cents - payout.reversed_cents for payout in self.sent_payouts) / 100
            take_back = (
                f"Take it back from {payees}. Reversed from their Stripe accounts; if they've already been "
                "paid out, it comes off their next payments."
            )
            covers = f"Past Lives covers it. {payees} keep their shares."
            label = f"The shares of {payees} were already sent (${remaining:.2f} in all)"
        self.fields["share_decision"] = forms.ChoiceField(
            choices=[
                (PaymentRefund.ShareDecision.TAKE_BACK, take_back),
                (PaymentRefund.ShareDecision.PL_COVERS, covers),
            ],
            widget=forms.RadioSelect,
            label=label,
            help_text="Pick one. A partial refund takes back the same part of the share.",
            error_messages={"required": "Choose whether to take the share back or have Past Lives cover it."},
        )

    @property
    def sent_payout(self) -> bool:
        """True when a share of the payment was already sent, so the form asks the share choice (the templates' test)."""
        return bool(self.sent_payouts)

    @property
    def asks_share_decision(self) -> bool:
        """True when the form carries the share choice: a share was sent and this refunder may choose."""
        return "share_decision" in self.fields

    @property
    def chosen_share_decision(self) -> str:
        """The validated choice; Take it back when the refunder may not choose; Not applicable when none was sent."""
        if "share_decision" not in self.fields:
            if self.sent_payouts:
                return PaymentRefund.ShareDecision.TAKE_BACK
            return PaymentRefund.ShareDecision.NOT_APPLICABLE
        return str(self.cleaned_data["share_decision"])


class OrientationRefundForm(RefundShareDecisionForm):
    """Validates the orientation refund modal — amount bounds live here, not in the view.

    Mirrors ``classes.forms.PaymentRefundForm`` against the booking's refundable
    remainder: ``amount`` pre-fills with the full remainder (full refund is the
    default), ``reason`` is an internal note the payer never sees.
    """

    amount = forms.DecimalField(max_digits=8, decimal_places=2)
    reason = forms.CharField(required=False, widget=forms.TextInput)

    def __init__(self, *args: Any, booking: Any, **kwargs: Any) -> None:
        self.booking = booking
        refundable = (Decimal(booking.refundable_cents) / 100).quantize(Decimal("0.01"))
        kwargs.setdefault("initial", {})
        kwargs["initial"].setdefault("amount", refundable)
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = "Amount"
        self.fields["amount"].help_text = f"Up to ${refundable:.2f}. Edit for a partial refund."
        self.fields["reason"].label = "Reason"
        self.fields["reason"].help_text = "Internal note. The payer never sees this."
        self._add_share_decision(booking)

    def clean_amount(self) -> Decimal:
        amount: Decimal = self.cleaned_data["amount"]
        refundable = Decimal(self.booking.refundable_cents) / 100
        if not Decimal("0.01") <= amount <= refundable:
            raise forms.ValidationError(f"Enter an amount between $0.01 and ${refundable:.2f}.")
        return amount

    @property
    def amount_cents(self) -> int:
        """The validated refund amount in cents — what ``issue_refund`` takes."""
        return int(self.cleaned_data["amount"] * 100)


class ReservationRefundForm(OrientationRefundForm):
    """Validates the equipment reservation refund modal (#749): the orientation form against the reservation.

    A paid reservation earns its picked manager a share, so the share choice applies once
    that share was sent, exactly as for an orientation.
    """

    def __init__(self, *args: Any, reservation: Any, **kwargs: Any) -> None:
        super().__init__(*args, booking=reservation, **kwargs)
        self.reservation = reservation


class LateFeeRefundForm(forms.Form):
    """Validates the late fee refund modal (#456, part 3); amount bounds live here, not in the view.

    Mirrors :class:`OrientationRefundForm` against the fee's refundable remainder:
    ``amount`` pre-fills with the full remainder (full refund is the default), ``reason``
    is an internal note the payer never sees.
    """

    amount = forms.DecimalField(max_digits=8, decimal_places=2)
    reason = forms.CharField(required=False, widget=forms.TextInput)

    def __init__(self, *args: Any, fee: Any, **kwargs: Any) -> None:
        self.fee = fee
        refundable = (Decimal(fee.refundable_cents) / 100).quantize(Decimal("0.01"))
        kwargs.setdefault("initial", {})
        kwargs["initial"].setdefault("amount", refundable)
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = "Amount"
        self.fields["amount"].help_text = f"Up to ${refundable:.2f}. Edit for a partial refund."
        self.fields["reason"].label = "Reason"
        self.fields["reason"].help_text = "Internal note. The payer never sees this."

    def clean_amount(self) -> Decimal:
        amount: Decimal = self.cleaned_data["amount"]
        refundable = Decimal(self.fee.refundable_cents) / 100
        if not Decimal("0.01") <= amount <= refundable:
            raise forms.ValidationError(f"Enter an amount between $0.01 and ${refundable:.2f}.")
        return amount

    @property
    def amount_cents(self) -> int:
        """The validated refund amount in cents, what ``issue_refund`` takes."""
        return int(self.cleaned_data["amount"] * 100)


class LateFeeWaiveForm(forms.Form):
    """The Waive modal (#456, part 3): one required reason, kept on the fee for the record.

    The prefix is the fee's own, so the equipment manage tab can render one modal per fee
    without two fields sharing an id; the view builds the bound form the same way.
    """

    reason = forms.CharField(max_length=300, widget=forms.TextInput)

    def __init__(self, *args: Any, fee: Any, **kwargs: Any) -> None:
        kwargs.setdefault("prefix", f"waive-{fee.pk}")
        super().__init__(*args, **kwargs)
        self.fields["reason"].label = "Reason"
        self.fields[
            "reason"
        ].help_text = "Kept with the fee for the record. The member is told the fee was waived, not why."


class GiftCertificateForm(forms.Form):
    """Buy a Gift Certificate (#1490 part 2): how much, who it is for, and, on the public site, who is buying.

    ``amount`` is a preset in whole dollars or ``other``, which reads ``other_amount`` (whole
    dollars, from ``GiftCertificate.MIN_DOLLARS`` to ``MAX_DOLLARS``). A signed in member's
    page passes ``public=False`` and the buyer's name and email come from their membership.
    """

    OTHER = "other"

    amount = forms.ChoiceField(
        choices=[(str(d), f"${d}") for d in GiftCertificate.PRESET_DOLLARS] + [(OTHER, "Other")],
        initial=str(GiftCertificate.DEFAULT_DOLLARS),
        widget=forms.RadioSelect,
    )
    other_amount = forms.IntegerField(required=False, label="Amount in dollars")
    recipient_name = forms.CharField(max_length=100, label="Their name")
    recipient_email = forms.EmailField(label="Their email", help_text="We send the code here as soon as you pay.")
    message = forms.CharField(
        max_length=GiftCertificate.MESSAGE_MAX_LENGTH,
        required=False,
        label="A message (optional)",
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    from_name = forms.CharField(max_length=60, label="From", help_text="How your name shows on the certificate.")
    buyer_name = forms.CharField(max_length=100, label="Your name")
    buyer_email = forms.EmailField(label="Your email")

    def __init__(self, *args: Any, public: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The certificate beside the form follows these as they are typed (Alpine, the page's x-data).
        for name, model in (("recipient_name", "name"), ("from_name", "from"), ("message", "message")):
            self.fields[name].widget.attrs["x-model"] = model
        if not public:
            del self.fields["buyer_name"]
            del self.fields["buyer_email"]

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        choice = cleaned.get("amount")
        if choice == self.OTHER:
            dollars = cleaned.get("other_amount")
            low, high = GiftCertificate.MIN_DOLLARS, GiftCertificate.MAX_DOLLARS
            if dollars is None or not low <= dollars <= high:
                self.add_error("other_amount", f"Pick an amount from ${low} to ${high}.")
            else:
                cleaned["amount_cents"] = dollars * 100
        elif choice:
            cleaned["amount_cents"] = int(choice) * 100
        return cleaned


class ResendCertificateForm(forms.Form):
    """Resend Email on a gift certificate (#1932): the address to send it to. Never shows the code.

    ``press`` is this opened modal's own id, so pressing Send twice sends once.
    """

    recipient_email = forms.EmailField(
        max_length=254,
        label="Send It To",
        help_text="Check it with them first. Whoever opens the email can use the gift.",
        widget=forms.EmailInput(attrs={"autocomplete": "off"}),
    )
    press = forms.UUIDField(widget=forms.HiddenInput)


class RedeemCodeForm(forms.Form):
    """Redeem a Code on My Tab (#1490 part 3).

    The first press checks the code and shows what it holds; the page then posts the code it
    showed as ``shown``, so the second press redeems only the code the member saw.
    """

    code = forms.CharField(
        label="Gift certificate code",
        max_length=40,
        help_text="It is in the email they sent you. Capitals and dashes do not matter.",
        widget=forms.TextInput(
            attrs={
                "class": "pl-credit-code",
                "autocomplete": "off",
                "spellcheck": "false",
                "autocapitalize": "characters",
            }
        ),
    )
    shown = forms.CharField(required=False, max_length=40, widget=forms.HiddenInput)

    @property
    def confirms_shown_code(self) -> bool:
        """Whether this press adds the code the modal just showed, rather than checking a new one."""
        from billing.gift_certificates import normalize_code

        shown = self.cleaned_data["shown"]
        return bool(shown) and normalize_code(shown) == normalize_code(self.cleaned_data["code"])
