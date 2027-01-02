"""Forms for the Classes app."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import BLANK_CHOICE_DASH, Q
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.forms.formsets import DELETION_FIELD_NAME
from django.template.defaultfilters import pluralize
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.text import slugify

from billing.credit_spend import STRIPE_MIN_CHARGE_CENTS, CreditSpend, plan_spend
from billing.exceptions import CreditChangedError, GiftCodeNotFoundError, GiftCodeTriesExceededError
from billing.forms import RefundShareDecisionForm
from billing.gift_certificates import CHECKOUT_MISS_MESSAGE, is_selling, lookup_code
from core.html_sanitize import clean_rich_body, clean_rich_html
from core.integrations.eventbrite import EVENTBRITE_RULES, ListingCheck, fee_breakdown
from core.widgets import PageContentEditorWidget, RichBodyEditorWidget, RichTextEditorWidget

from classes import checkout_visits, class_images, rooms
from classes.pricing import (
    CHOICE_PARAM,
    EVENTBRITE_REFUSAL,
    EVENTBRITE_REFUSAL_ON_COMPOSER,
    STANDARD_KEY,
    STANDARD_NAME,
    PriceChoice,
)
from classes.templatetags.classes_tags import cents_as_price
from classes.eventbrite_categories import SUBCATEGORY_PARENT, EventbriteSubcategory, subcategory_fits
from classes.models import (
    DEFAULT_CLASS_FAQS,
    DEFAULT_SALE_BANNER_TEXT,
    LOCKED_CLASS_FAQS,
    READINESS_MIN_DESCRIPTION_CHARS,
    Category,
    CheckoutCount,
    ClassFaq,
    ClassImage,
    ClassOffering,
    ClassPriceOption,
    ClassSession,
    ClassSettings,
    DiscountCode,
    InstructorResource,
    Registration,
    RegistrationAnswer,
    RegistrationGift,
    RegistrationQuestion,
    Waiver,
    _unique_slug,
    is_locked_class_faq,
)
from classes.marketing import asks_how_they_found_us
from classes.questions import active_questions, collect_answers, inject_fields
from classes.video_providers import validate_video_url
from membership.forms import (
    setup_location_field,
)
from membership.models import Location
from membership.services.room_clashes import ROOM_FREE, RoomCheck


def _assign_provisional_slug(offering: ClassOffering) -> None:
    """Give a not-yet-saved offering a unique title-based slug when it lacks one.

    The ``slug`` column is unique and NOT NULL, so a new offering must carry a
    valid slug before its first save — two blank slugs would collide on the
    unique constraint. Both create forms call this to stamp a provisional
    ``slugify(title)`` slug; the create view then calls
    :meth:`ClassOffering.finalize_recurring_slug` once the sessions are attached
    to upgrade it to the canonical date-stamped form. A no-op when the offering
    already has a slug, so it never re-slugs an existing offering on edit.
    """
    if offering.slug:
        return
    base = slugify(offering.title) or "class"
    offering.slug = _unique_slug(base, exclude_pk=offering.pk)


def _video_url_widget() -> forms.TextInput:
    """The composer's video link as a plain text control, never ``<input type="url">``.

    ``forms.URLField`` accepts a link typed without a scheme and normalises it
    (``assume_scheme="https"``), and :func:`validate_video_url` then takes
    ``youtube.com/watch?v=…`` exactly as it is handed over. Chromium's ``type="url"``
    refuses that same string in the browser. The composer's per step check reads the
    rendered control as its rule book (``static/js/composer_validation.js``), so a URL
    input would make Next block input the server accepts and normalises: the rendered
    DOM has to stay the single rule book. ``inputmode="url"`` keeps the URL keyboard on
    a phone without the constraint. A fresh widget per call, so two form classes never
    share one instance.
    """
    return forms.TextInput(attrs={"inputmode": "url"})


if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, User
    from django.db.models import QuerySet

    from django.utils.safestring import SafeString

    from billing.models import GiftCertificate
    from classes.models import ClassOfferingQuerySet, GuildMoveOptions, RegistrationQuerySet
    from membership.models import Guild, Member


MIN_PAID_PRICE_CENTS = 100  # Floor for every class ($1.00). There is no free option (#368 item 5).
PRICE_FLOOR_MESSAGE = "Classes cost at least $1.00."
PRICE_SCOPE_REQUIRED = "Choose which dates get the new price."
CLASS_LOCATION_HINT = (
    "The area of the building it meets in. Its guild page shows the area in use during class. Optional."
)
PRICE_HELP_TEXT = "In dollars, e.g. 80.00 for $80. Every class costs at least $1.00."
# Under the description box on both composers (#425): the readiness minimum, from the one constant
# the rule reads, so the hint can never name a number the checklist would then contradict.
DESCRIPTION_HELP_TEXT = f"At least {READINESS_MIN_DESCRIPTION_CHARS} characters. Say what students will learn and do."
# Under the Subtitle box on both composers and the live class edit page (#563).
SUBTITLE_HELP_TEXT = "Optional. A short line under the title, like Pick Your October Time."


class CentsAsDollarsField(forms.DecimalField):
    """Accepts dollar input, stores as cents. Model stays PositiveIntegerField."""

    def __init__(self, **kwargs) -> None:
        kwargs.setdefault("max_digits", 8)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("min_value", Decimal("0"))
        super().__init__(**kwargs)

    def prepare_value(self, value: int | str | None) -> Decimal | int | str | None:
        """Cents from the model render as dollars; anything else renders exactly as it came in.

        A bound field hands the raw POST string back through here on a failed save, and that
        string is already dollars: a typed "80" must re-render as 80, not as 0.8.
        """
        if isinstance(value, int):
            return Decimal(value) / 100
        return value

    def clean(self, value: str) -> int | None:
        dollars = super().clean(value)
        if dollars is None:
            return None
        return int((dollars * 100).to_integral_value())


class _HeroCropMixin:
    """Adds a hidden ``hero_crop`` JSON field bound to the four hero_crop_* ints.

    The Cropper.js glue in ``static/js/hero_cropper.js`` writes the crop box to
    this field as ``{"x": int, "y": int, "w": int, "h": int}`` (or an empty
    string when the user hasn't cropped). On ``save()``, the four pixel ints
    land on the model.
    """

    def add_hero_crop_field(self) -> None:
        instance = getattr(self, "instance", None)
        initial = ""
        if instance and instance.pk and instance.hero_crop_w and instance.hero_crop_h:
            initial = json.dumps(
                {
                    "x": instance.hero_crop_x or 0,
                    "y": instance.hero_crop_y or 0,
                    "w": instance.hero_crop_w,
                    "h": instance.hero_crop_h,
                }
            )
        self.fields["hero_crop"] = forms.CharField(  # type: ignore[attr-defined]
            required=False,
            initial=initial,
            widget=forms.HiddenInput(attrs={"data-hero-crop-input": ""}),
        )

    def clean_hero_crop(self):
        raw = (self.cleaned_data.get("hero_crop") or "").strip()  # type: ignore[attr-defined]
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            raise forms.ValidationError(class_images.CROP_MALFORMED) from None
        return class_images.hero_crop_box(data)

    def apply_hero_crop_to_instance(self, offering: ClassOffering) -> None:
        class_images.apply_hero_crop(offering, self.cleaned_data.get("hero_crop"))  # type: ignore[attr-defined]


ALSO_LISTED_UNDER_HELP_TEXT = (
    "For a class two guilds share. It also shows when people browse these Class Types. "
    "Its main Class Type's guild still reviews it."
)


class _AlsoListedUnderMixin:
    """The "Also listed under" Class Types beside Class Type (#1375): listing only, never ownership.

    Every Class Type but the main one is offered. Should the main Class Type change to one that is
    ticked, the save drops it from the extra listings, so a class is never listed twice under one.
    """

    def setup_also_listed_under_field(self) -> None:
        fields = cast(dict[str, forms.Field], getattr(self, "fields"))
        instance = getattr(self, "instance", None)
        main_id = instance.category_id if instance is not None and instance.pk else None
        fields["also_listed_under"] = forms.ModelMultipleChoiceField(
            queryset=Category.objects.exclude(pk=main_id) if main_id else Category.objects.all(),
            required=False,
            widget=forms.CheckboxSelectMultiple,
            label="Also listed under",
            help_text=ALSO_LISTED_UNDER_HELP_TEXT,
        )

    def clean_also_listed_under(self) -> list[Category]:
        cleaned = cast(dict[str, Any], getattr(self, "cleaned_data"))
        main = cleaned.get("category")  # absent when Class Type itself failed; its own error reports that
        return [category for category in cleaned["also_listed_under"] if category != main]


class _GuildTeachersMixin:
    """Refuses a Class Type whose guild has not approved the member filing the class (#1677).

    Shared by the instructor composer and the live class edit form, both of which carry the
    member saving as ``teaching_member``. The admin composer has no such check.
    """

    teaching_member: Member | None

    def clean_guild_teachers(self) -> None:
        """Add an error for each Class Type newly chosen under a guild that has not approved the member.

        Only a Class Type the class is newly put under counts (main or also listed), so saving a
        class without changing its Class Types is never refused. The rule is
        :meth:`membership.models.Guild.welcomes_teacher`; the admin composer has no such check.
        """
        cleaned = cast(dict[str, Any], getattr(self, "cleaned_data"))
        instance = cast(ClassOffering, getattr(self, "instance"))
        main = cleaned.get("category")
        if self.teaching_member is None or main is None:
            return
        before: set[int] = set()
        if instance.pk:
            before = {instance.category_id, *instance.also_listed_under.values_list("pk", flat=True)}
        chosen = [("category", main), *(("also_listed_under", c) for c in cleaned.get("also_listed_under", []))]
        for field, category in chosen:
            guild = category.guild
            if category.pk in before or guild is None or guild.welcomes_teacher(self.teaching_member):
                continue
            getattr(self, "add_error")(
                field,
                f"Only teachers approved by {guild.name} can file a class under {category.name}. "
                f"{guild.teacher_request_text}",
            )


class _CardFocusMixin:
    """Adds a hidden ``card_focus`` JSON field bound to ``card_focus_x`` / ``card_focus_y``.

    The card focus tool in ``static/js/card_focus.js`` writes ``{"x": int, "y": int}``
    (percentages, 0 to 100) on every slider move, and an empty string when the
    instructor chooses Match the Banner. Empty clears both columns to null, which the
    model reads as "follow the banner". Saves with the form, exactly like ``hero_crop``,
    so the Photos step has one save rule rather than two.
    """

    def add_card_focus_field(self) -> None:
        instance = getattr(self, "instance", None)
        initial = ""
        if instance and instance.pk and instance.card_focus_x is not None and instance.card_focus_y is not None:
            initial = json.dumps({"x": instance.card_focus_x, "y": instance.card_focus_y})
        self.fields["card_focus"] = forms.CharField(  # type: ignore[attr-defined]
            required=False,
            initial=initial,
            widget=forms.HiddenInput(attrs={"data-card-focus-input": ""}),
        )

    def clean_card_focus(self) -> dict[str, int] | None:
        raw = (self.cleaned_data.get("card_focus") or "").strip()  # type: ignore[attr-defined]
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            raise forms.ValidationError(class_images.FOCUS_MALFORMED) from None
        return class_images.card_focus_point(data)

    def apply_card_focus_to_instance(self, offering: ClassOffering) -> None:
        class_images.apply_card_focus(offering, self.cleaned_data.get("card_focus"))  # type: ignore[attr-defined]


# The gallery Set focus body check lives in core.images beside the other gallery helpers (the
# event gallery routes share it); re-exported here for the class routes and their specs.
from core.images import GALLERY_FOCUS_INVALID, parse_gallery_focus  # noqa: F401, E402


class _PricingRulesMixin:
    """The pricing rules both composer forms share, from either portal.

    Every class costs at least $1.00 (:data:`MIN_PAID_PRICE_CENTS`). There is no free
    option: a $0 total is something a discount reaches at registration, never a price an
    instructor or admin can set. ``price_cents`` is a required field, so a blank is refused
    by Django before this runs; this refuses anything typed under the floor, on the price
    field, in plain words. Django finds ``clean_<field>`` through the MRO.
    """

    def clean_price_cents(self) -> int:
        price: int = self.cleaned_data["price_cents"]  # type: ignore[attr-defined]
        if price < MIN_PAID_PRICE_CENTS:
            raise forms.ValidationError(PRICE_FLOOR_MESSAGE)
        return price


class _SaleMixin:
    """Declares sale_amount_cents as dollars and validates the Sale section.

    Enabling a sale needs a kind + the matching amount; percent must be 1–99; a
    fixed amount must be less than the price; a class with no price can't be put on
    sale; and a blank banner falls back to the catchy default (never blocks save).
    The declared CentsAsDollarsField shadows the model's integer-cents column, and
    clean_sale_fields() is invoked from clean().
    """

    sale_amount_too_deep = "The amount off must be less than the price."

    def clean_sale_fields(self) -> None:
        cleaned = self.cleaned_data  # type: ignore[attr-defined]
        if not cleaned.get("sale_enabled"):
            return
        # ERROR VISIBILITY: sale_enabled renders through toggle.html, which shows
        # NO field.errors — so an error attached to sale_enabled is silently
        # swallowed. Every error here targets a VISIBLE non-toggle field
        # (price_cents, sale_percent, sale_amount_cents); the edit templates also
        # render a non_field_errors block for any future cross-field case.
        price = cleaned.get("price_cents")
        if not price:  # None / "" / 0: a legacy $0 row has nothing to discount
            self.add_error("price_cents", "Set a price before putting this class on sale.")  # type: ignore[attr-defined]
            return
        self._validate_sale_amount(cleaned, price)
        self._validate_sale_stripe_floor(cleaned, price)
        if not (cleaned.get("sale_banner_text") or "").strip():
            cleaned["sale_banner_text"] = DEFAULT_SALE_BANNER_TEXT  # required-with-default

    def _validate_sale_amount(self, cleaned: dict, price: int) -> None:
        """Require the amount matching the chosen kind; percent 1–99, fixed < price."""
        if cleaned.get("sale_kind") == ClassOffering.SaleKind.PERCENT:
            pct = cleaned.get("sale_percent")
            if not pct:
                self.add_error("sale_percent", "Enter the percent off (1–99).")  # type: ignore[attr-defined]
            elif not (1 <= pct <= 99):
                self.add_error("sale_percent", "Percent off must be between 1 and 99.")  # type: ignore[attr-defined]
        else:  # FIXED
            amt = cleaned.get("sale_amount_cents")
            if not amt:
                self.add_error("sale_amount_cents", "Enter the dollar amount off.")  # type: ignore[attr-defined]
            elif amt >= price:
                self.add_error(  # type: ignore[attr-defined]
                    "sale_amount_cents", self.sale_amount_too_deep
                )

    def _validate_sale_stripe_floor(self, cleaned: dict, price: int) -> None:
        """Reject a sale landing in the 1–49¢ dead-zone — it can't be charged online
        and the buyer has no code to remove. Only meaningful once the amount fields
        are valid (guarded on no prior errors for those fields)."""
        if self.errors.get("sale_percent") or self.errors.get("sale_amount_cents"):  # type: ignore[attr-defined]
            return
        resulting = self._resulting_sale_price_cents(cleaned, price)
        if resulting is not None and 0 < resulting < STRIPE_MIN_CHARGE_CENTS:
            target = (
                "sale_percent" if cleaned.get("sale_kind") == ClassOffering.SaleKind.PERCENT else "sale_amount_cents"
            )
            self.add_error(  # type: ignore[attr-defined]
                target,
                "This sale would drop the price below the $0.50 minimum we can charge online.",
            )

    @staticmethod
    def _resulting_sale_price_cents(cleaned: dict, price: int) -> int | None:
        """The public (non-member) sale price these cleaned values would produce,
        or None when the matching amount is absent. Mirrors ClassOffering.sale_price_cents."""
        if cleaned.get("sale_kind") == ClassOffering.SaleKind.PERCENT:
            pct = cleaned.get("sale_percent")
            return int(price * (100 - pct) / 100) if pct else None
        amt = cleaned.get("sale_amount_cents")
        return max(0, price - amt) if amt else None


class _LiveSaleGuardMixin:
    """Refuses a price edit that would break a sale already stored on the class.

    The six ``sale_*`` fields live in the sale modal now, so the composer never sees them;
    without this, a class on a fixed $80 sale could be re-priced to $50 and sell for $0
    (or a 99% sale re-priced to $1.00 and land under Stripe's floor). The check re-runs
    :class:`_SaleMixin`'s amount and Stripe floor rules against the STORED sale and the
    NEW price, and refuses the price change rather than touching the sale: the sale is
    the instructor's decision, made on the manage page, and only that page ends it.
    """

    def clean_price_against_live_sale(self) -> None:
        instance = self.instance  # type: ignore[attr-defined]
        if not instance.pk or not instance.sale_is_active:
            return
        if self.errors.get("price_cents"):  # type: ignore[attr-defined]
            return  # the price is already refused for a reason of its own (blank, or under the floor)
        price: int = self.cleaned_data["price_cents"]  # type: ignore[attr-defined]
        savings = instance.sale_savings_display
        if instance.sale_goes_too_low(price):
            self.add_error(  # type: ignore[attr-defined]
                "price_cents",
                f"This class is on sale for {savings}. Turn the sale off or change it from the manage page "
                "before setting a price this low.",
            )


class _PriceScopeMixin:
    """Asks which dates a live class's new price is for (#1898).

    Each date of a class is its own run with its own price. ``price_scope`` exists only on a live class
    with other upcoming dates, and a save that changes the price must answer it: nothing is picked in
    advance, so nobody re-prices one date believing they re-priced the class.
    """

    ONE_DATE = "one"
    ALL_DATES = "all"

    def setup_price_scope_field(self, may_edit: ClassOfferingQuerySet) -> None:
        """Ask about the other upcoming dates in ``may_edit``, the classes whoever is saving may edit.

        One class's dates can have different instructors, and a price is what each of them is paid
        from, so an instructor re-prices only the dates they could open themselves.
        """
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        if instance.pk is None or instance.status != ClassOffering.Status.PUBLISHED:
            return
        upcoming = list(instance.other_upcoming_runs().prefetch_related("sessions"))
        editable = set(may_edit.filter(pk__in=[run.pk for run in upcoming]).values_list("pk", flat=True))
        #: Named under the Price box with what each costs, and the dates "all" means.
        self.price_dates = [run for run in upcoming if run.pk in editable]
        if self.price_dates:
            every = "All upcoming dates" if len(editable) == len(upcoming) else "All upcoming dates listed above"
            self.fields["price_scope"] = forms.ChoiceField(  # type: ignore[attr-defined]
                label="Which dates get this price?",
                choices=[(self.ONE_DATE, "Just this date"), (self.ALL_DATES, every)],
                widget=forms.RadioSelect,
                required=False,
                help_text="What people already paid stays the same.",
            )

    def clean_price_scope_answer(self) -> None:
        """A changed price needs the answer, and a price for every date must suit each one's sale."""
        data = self.cleaned_data  # type: ignore[attr-defined]
        # ``initial`` is the saved price: ``_post_clean`` has not run yet, but a refused form's instance changes.
        if "price_scope" not in data or data.get("price_cents") in (None, self.initial["price_cents"]):  # type: ignore[attr-defined]
            return
        if not data["price_scope"]:
            self.add_error("price_scope", PRICE_SCOPE_REQUIRED)  # type: ignore[attr-defined]
        elif data["price_scope"] == self.ALL_DATES:
            for run in self.price_dates:
                if run.sale_goes_too_low(data["price_cents"]):
                    self.add_error(  # type: ignore[attr-defined]
                        "price_scope",
                        f"The {run.short_dates} date is on sale for {run.sale_savings_display}. Turn that sale off "
                        "or change it before setting a price this low.",
                    )

    def _save_m2m(self) -> None:
        super()._save_m2m()  # type: ignore[misc]
        data = self.cleaned_data  # type: ignore[attr-defined]
        if data.get("price_scope") == self.ALL_DATES and data["price_cents"] != self.initial["price_cents"]:  # type: ignore[attr-defined]
            self.instance.carry_price_to(self.price_dates)  # type: ignore[attr-defined]


class _SchedulingTypeMixin:
    """Renders ``scheduling_type`` as a guided two-option radio choice.

    The model stores ``single_session`` / ``series_package``; here we swap the
    widget to radio buttons and relabel them in plain language so the create/edit
    form reads as a direct "one-off class vs multi-session series" decision rather
    than a bare dropdown. Templates iterate the radio to render the option cards.
    """

    def setup_scheduling_type_field(self) -> None:
        field = self.fields["scheduling_type"]  # type: ignore[attr-defined]
        field.widget = forms.RadioSelect()
        field.choices = [  # type: ignore[attr-defined]  # ChoiceField setter propagates to the new widget
            (ClassOffering.SchedulingType.SINGLE_SESSION, "Single class (one date)"),
            (ClassOffering.SchedulingType.SERIES_PACKAGE, "Multi-session series"),
        ]
        field.label = "How does this class run?"


FLEXIBLE_WINDOW_ORDER_MESSAGE = "The last day is before the first day."


def _window_day_widget() -> forms.DateInput:
    """One day picker of a flexible class's window: a date, never a time (FRONTEND.md rule 20).

    It wears the session scheduler's input class, which carries the rule 14 dark mode picker
    fix, and the scheduler's click handler, so the whole field opens the picker. The ISO
    format is what a native date input reads and writes.
    """
    return forms.DateInput(
        attrs={
            "type": "date",
            "class": "session-cal__input",
            "@click": "(() => { try { $el.showPicker() } catch (e) {} })()",
        },
        format="%Y-%m-%d",
    )


def _booking_text_widget() -> forms.Textarea:
    return forms.Textarea(attrs={"rows": 3})


def setup_flexible_booking_text(form: forms.ModelForm) -> None:
    """Label the booking text box and pre-fill it with the line the class page shows today.

    The instructor edits the page's own words, not a blank box with a placeholder to decode.
    The pre-fill is only shown, never stored on its own: :func:`clean_flexible_booking_text`
    stores blank when what comes back is still the standard line, so the page keeps building
    it live (a renamed instructor, a window added later). ``form.initial`` is read at render
    time, so setting it here, after the ModelForm has copied the instance in, is enough.

    The line the box was filled with rides along in a hidden field, so the compare on the way
    back is against what the instructor actually saw: an instructor renamed while the composer
    sat open (58 classes moved from "Billy" to his full name on 2026-09-30) still counts an
    untouched box as untouched, instead of freezing the old name as their own words.
    """
    field = form.fields["flexible_booking_text"]
    field.label = "How booking works"
    field.help_text = "Shown on the class page under Flexible Scheduling. Change it to say how students book with you."
    form.fields["flexible_booking_text_default"] = forms.CharField(required=False, widget=forms.HiddenInput())
    form.initial["flexible_booking_text_default"] = form.instance.default_flexible_booking_line
    if not form.instance.flexible_booking_text:
        form.initial["flexible_booking_text"] = form.instance.default_flexible_booking_line


def _folded(text: str) -> str:
    return " ".join(text.split())


def clean_flexible_booking_text(form: forms.ModelForm) -> str:
    """The posted text, or blank when it is still the standard line the box was pre-filled with.

    Untouched means equal to the line the box was rendered with (the hidden field) or to
    today's standard line, both with the spacing folded so a wrapped paste of the same words
    still counts; a kept text is stored as typed, line breaks included. The hidden field is
    read from the raw POST because Django cleans it after this field; a POST without it (an
    older page still open) falls back to today's line alone.
    """
    text: str = form.cleaned_data["flexible_booking_text"]
    rendered = form.data.get(form.add_prefix("flexible_booking_text_default"), "")
    untouched = {_folded(rendered), _folded(form.instance.default_flexible_booking_line)}
    return "" if _folded(text) in untouched else text


class _FlexibleWindowMixin:
    """The optional date window of a flexible class, on both composer forms.

    ``scheduling_model`` binds the composer's Alpine state so step 3 swaps the scheduler for
    the window as the select changes; the two day fields and the note take their member
    facing labels here. ``clean_flexible_window`` keeps the stored row honest: a last day
    never precedes the first, and a class saved as Fixed sessions carries no window at all,
    whatever the hidden block posted.
    """

    def setup_flexible_window_fields(self) -> None:
        fields = self.fields  # type: ignore[attr-defined]
        model = fields["scheduling_model"]
        model.widget.attrs["x-model"] = "schedulingModel"
        model.help_text = "Fixed sessions: you set the dates and times. Flexible: each student books a day with you."
        fields["flexible_starts_on"].label = "First day"
        fields["flexible_ends_on"].label = "Last day"
        note = fields["flexible_note"]
        note.label = "Note for students"
        # The model field's help text is developer wording; the page carries the sentence that says
        # what Flexible means, so the note is the instructor's extra.
        note.help_text = (
            "Optional. Hours you teach, what to bring to the first meeting, "
            "anything students should know before they book."
        )
        setup_flexible_booking_text(self)  # type: ignore[arg-type]

    def clean_flexible_booking_text(self) -> str:
        return clean_flexible_booking_text(self)  # type: ignore[arg-type]

    def clean_flexible_window(self) -> None:
        data = self.cleaned_data  # type: ignore[attr-defined]
        # ``.get``: a field that failed its own validation is absent from cleaned_data.
        if data.get("scheduling_model") == ClassOffering.SchedulingModel.FIXED:
            data["flexible_starts_on"] = None
            data["flexible_ends_on"] = None
            return
        starts_on, ends_on = data.get("flexible_starts_on"), data.get("flexible_ends_on")
        if starts_on is not None and ends_on is not None and ends_on < starts_on:
            self.add_error("flexible_ends_on", FLEXIBLE_WINDOW_ORDER_MESSAGE)  # type: ignore[attr-defined]


REGISTRATION_CUTOFF_DEFAULT_HOURS = 48
REGISTRATION_CUTOFF_MIN_HOURS = 1
REGISTRATION_CUTOFF_MAX_HOURS = 720
REGISTRATION_CUTOFF_REQUIRED_MESSAGE = "Enter how many hours before the class registration should close."


class _RegistrationCutoffMixin:
    """The registration cutoff on both composer forms and the live edit form: a toggle and an hours box.

    ``registration_cutoff_enabled`` is a form-only choice, posted by the "When registration closes"
    card's two radios (``templates/classes/_components/registration_close.html``, #1827), whose
    Alpine state shows the hours box only while it is on; the row stores just ``registration_cutoff_hours``,
    where null is "off". ``clean_registration_cutoff`` writes that null when the switch is off
    and refuses an empty box when it is on; the bounds live on the field as attributes so the
    browser refuses them first.
    """

    def setup_registration_cutoff_fields(self) -> None:
        """Add the switch and shape the hours box; the form's metaclass never collects a mixin's fields."""
        fields = self.fields  # type: ignore[attr-defined]
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        saved_hours = instance.registration_cutoff_hours
        fields["registration_cutoff_enabled"] = forms.BooleanField(
            required=False,
            initial=saved_hours is not None,
            label="Close registration before the class starts",
            help_text=(
                "Students cannot register once this many hours remain before the first session. "
                "Turn it off to take sign-ups right up to the start."
            ),
        )
        hours = fields["registration_cutoff_hours"]
        hours.label = "Hours before the first session"
        hours.help_text = ""
        hours.required = False
        hours.initial = saved_hours if saved_hours is not None else REGISTRATION_CUTOFF_DEFAULT_HOURS
        hours.validators = [
            MinValueValidator(REGISTRATION_CUTOFF_MIN_HOURS),
            MaxValueValidator(REGISTRATION_CUTOFF_MAX_HOURS),
        ]
        hours.widget.attrs.update(
            {
                "min": REGISTRATION_CUTOFF_MIN_HOURS,
                "max": REGISTRATION_CUTOFF_MAX_HOURS,
                "class": "pl-reg-close__num",
                "aria-label": "Hours before the first session",
                "x-model": "hours",
            }
        )

    def clean_registration_cutoff(self) -> None:
        data = self.cleaned_data  # type: ignore[attr-defined]
        # A flexible class has no start to count from, so it stores no cutoff, whatever the
        # hidden block posted (the mirror of ``clean_flexible_window``).
        flexible = data.get("scheduling_model") == ClassOffering.SchedulingModel.FLEXIBLE
        if flexible or not data.get("registration_cutoff_enabled"):
            data["registration_cutoff_hours"] = None
            return
        # ``in``: a box that failed its own bounds is absent from cleaned_data and already carries its error.
        if "registration_cutoff_hours" in data and data["registration_cutoff_hours"] is None:
            self.add_error("registration_cutoff_hours", REGISTRATION_CUTOFF_REQUIRED_MESSAGE)  # type: ignore[attr-defined]


#: What the Minimum signups box starts at on a new class.
NEW_CLASS_MINIMUM_SIGNUPS = 1
PEOPLE_PER_SIGNUP_HELP_TEXT = (
    "Usually 1. If one sign-up covers two people, put 2 and students read that each spot is for 2 people. "
    "Price, capacity and the minimum still count sign-ups, unless the class has price options."
)
MINIMUM_SIGNUPS_OVER_CAPACITY_MESSAGE = "The minimum cannot be more than the class's {capacity} seats."
MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE = (
    "A minimum needs the registration cutoff switched on: the class is decided when registration closes."
)
MINIMUM_SIGNUPS_CLOSE_WOULD_CANCEL_MESSAGE = (
    "{signed_up} and registration {closes}, so a minimum of {minimum} would cancel the class right away. "
    "Lower the minimum, or turn cancelling off."
)


def close_would_cancel_message(*, signed_up: int, minimum: int, already_closed: bool) -> str:
    """The refusal of a save that would cancel a live class right away (#1182, #1827).

    Args:
        signed_up: The class's confirmed signups.
        minimum: The minimum the save asks for.
        already_closed: Whether registration had closed before this save, else this save closes it.
    """
    people = "1 person is signed up" if signed_up == 1 else f"{signed_up} people are signed up"
    return MINIMUM_SIGNUPS_CLOSE_WOULD_CANCEL_MESSAGE.format(
        signed_up=people,
        closes="has closed" if already_closed else "closes on this save",
        minimum=minimum,
    )


class _PeoplePerSignupMixin:
    """How many people one sign-up covers, on both composers and the live edit form (#1842).

    Usually 1. Buyers read it at 2 or more (:attr:`ClassOffering.spot_people_note`); price,
    capacity, the minimum and payouts keep counting sign-ups. An emptied box means 1, and a post
    without the box (a page opened before the release) keeps the saved number.
    """

    def setup_people_per_signup_field(self) -> None:
        field = self.fields["people_per_signup"]  # type: ignore[attr-defined]
        field.required = False
        field.label = "People per sign-up"
        field.help_text = PEOPLE_PER_SIGNUP_HELP_TEXT
        field.widget.attrs["min"] = 1

    def clean_people_per_signup(self) -> int:
        people: int | None = self.cleaned_data["people_per_signup"]  # type: ignore[attr-defined]
        if people is not None:
            return people
        posted = self.add_prefix("people_per_signup") in self.data  # type: ignore[attr-defined]
        return 1 if posted else self.instance.people_per_signup  # type: ignore[attr-defined]


class PriceOptionRowForm(forms.Form):
    """One row of the Price Options editor (#1842): the same rules the class's own price follows."""

    name = forms.CharField(max_length=80, error_messages={"required": "Give this option a name."})
    price = CentsAsDollarsField(error_messages={"required": "Set a price."})
    people = forms.IntegerField(
        min_value=1,
        max_value=100,
        error_messages={
            "required": "Say how many people it covers.",
            "min_value": "An option covers at least 1 person.",
        },
    )
    included = forms.CharField(max_length=1000, required=False)

    def clean_price(self) -> int:
        price: int = self.cleaned_data["price"]
        if price < MIN_PAID_PRICE_CENTS:
            raise forms.ValidationError(PRICE_FLOOR_MESSAGE)
        return price


PRICE_OPTIONS_CHECK = "Check the price options."
PRICE_OPTIONS_UNREADABLE = "The price options did not come through. Reload the page and try again."


class _PriceOptionsMixin:
    """The Price Options editor on both composers and the live edit form (#1842 part 2).

    ``price_options`` is one hidden field holding the rows as JSON, written by the editor
    (``templates/classes/_components/price_options.html``): ``{"id", "name", "price", "people",
    "included", "removed"}``, ``id`` blank for a new one. A saved row left out is left alone, so a page
    opened before someone else added an option never takes it away; ``removed`` does. A post without the
    field (a page from before the release) changes nothing. The class's own price is the first option:
    its two texts are ordinary fields beside it.
    """

    #: Each posted row with its errors, for the editor to redraw what was typed.
    _option_rows: list[dict[str, Any]] | None = None

    def setup_price_options_field(self) -> None:
        fields = self.fields  # type: ignore[attr-defined]
        fields["price_options"] = forms.CharField(
            required=False,
            initial=json.dumps(self._saved_option_rows()),
            widget=forms.HiddenInput(attrs={":value": "payload"}),
        )
        name, included = fields["standard_option_name"], fields["standard_option_included"]
        name.label, name.help_text = "Name", ""
        name.widget.attrs["placeholder"] = STANDARD_NAME
        included.label, included.help_text = "What it includes", ""
        included.widget.attrs["rows"] = 2

    def _saved_option_rows(self) -> list[dict[str, Any]]:
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        if instance.pk is None:
            return []
        return [
            {
                "id": option.pk,
                "name": option.name,
                "price": f"{option.price_cents / 100:.2f}",
                "people": option.people,
                "included": option.included,
                "removed": False,
            }
            for option in instance.live_price_options
        ]

    def price_options_state(self) -> dict[str, Any]:
        """What the editor starts from: the rows as posted with their errors, else as saved."""
        rows = self._saved_option_rows() if self._option_rows is None else self._option_rows
        return {"rows": rows}

    def clean_price_options(self) -> list[dict[str, Any]] | None:
        """The rows to save, cents and all; None when the page posted no editor."""
        name = self.add_prefix("price_options")  # type: ignore[attr-defined]
        if name not in self.data:  # type: ignore[attr-defined]
            return None
        posted = self._posted_option_rows()
        ours = {row["id"] for row in self._saved_option_rows()}
        checked = []
        self._option_rows = []
        for row in posted:
            option_id = row.get("id") or None
            if option_id is not None and option_id not in ours:
                if row.get("removed"):
                    continue  # already off sale: someone else removed it first
                raise forms.ValidationError(PRICE_OPTIONS_UNREADABLE)
            removed = bool(row.get("removed"))
            form = PriceOptionRowForm(row)
            errors = {} if removed else {key: [str(e) for e in found] for key, found in form.errors.items()}
            typed = {key: str(row.get(key) or "") for key in ("name", "price", "people", "included")}
            self._option_rows.append({"id": option_id, **typed, "removed": removed, "errors": errors})
            if removed:
                if option_id is not None:
                    checked.append({"id": option_id, "removed": True})
            elif not errors:
                data = form.cleaned_data
                checked.append(
                    {
                        "id": option_id,
                        "removed": False,
                        "name": data["name"],
                        "price_cents": data["price"],
                        "people": data["people"],
                        "included": data["included"],
                    }
                )
        if any(row["errors"] for row in self._option_rows):
            raise forms.ValidationError(PRICE_OPTIONS_CHECK)
        return checked

    def _posted_option_rows(self) -> list[dict[str, Any]]:
        """The hidden field's JSON as rows, or a refusal when it is not what the editor writes."""
        try:
            rows = json.loads(self.cleaned_data["price_options"] or "[]")  # type: ignore[attr-defined]
        except ValueError:
            raise forms.ValidationError(PRICE_OPTIONS_UNREADABLE) from None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise forms.ValidationError(PRICE_OPTIONS_UNREADABLE)
        return rows

    def _refuse_option_row(self, index: int, field: str, message: str) -> None:
        """Put ``message`` under one row's field, and the short pointer on the editor once."""
        live = [row for row in self._option_rows or [] if not row["removed"]]
        live[index]["errors"].setdefault(field, []).append(message)
        if not self.has_error("price_options"):  # type: ignore[attr-defined]
            self.add_error("price_options", PRICE_OPTIONS_CHECK)  # type: ignore[attr-defined]

    def clean_price_options_rules(self) -> None:
        """The rules that read the rest of the form: a live sale, the class's capacity and Eventbrite.

        Runs last in ``clean``, after the Eventbrite switch has settled.
        """
        data = self.cleaned_data  # type: ignore[attr-defined]
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        if "price_options" not in data:
            return  # its own check already refused it
        posted = data["price_options"]
        if posted is None:
            offered = [{"price_cents": o.price_cents, "people": o.people} for o in self._saved_live_options()]
        else:
            kept = {row["id"] for row in posted}
            offered = [row for row in posted if not row["removed"]]
            # A saved option the page did not post stays on sale, so the class still has options.
            offered += [
                {"price_cents": o.price_cents, "people": o.people}
                for o in self._saved_live_options()
                if o.pk not in kept
            ]
        if not offered:
            return
        self._refuse_options_on_eventbrite(posted)
        if posted is None:
            return
        rows = [row for row in posted if not row["removed"]]
        for index, row in enumerate(rows):
            if instance.pk and instance.sale_goes_too_low(row["price_cents"]):
                self._refuse_option_row(
                    index, "price", f"Too low for the sale running now ({instance.sale_savings_display})."
                )
        self._refuse_options_over_capacity(rows)

    def _saved_live_options(self) -> list[ClassPriceOption]:
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        return instance.live_price_options if instance.pk else []

    def _refuse_options_on_eventbrite(self, posted: list[dict[str, Any]] | None) -> None:
        """A class sells options here or a ticket on Eventbrite, never both for now (#1842, Felix)."""
        data = self.cleaned_data  # type: ignore[attr-defined]
        if "eventbrite_enabled" in self.fields:  # type: ignore[attr-defined]
            if self.eventbrite_ticked:  # type: ignore[attr-defined]
                self.add_error("eventbrite_enabled", EVENTBRITE_REFUSAL_ON_COMPOSER)  # type: ignore[attr-defined]
            elif self.instance.pk and self.instance.eventbrite_listing_stands:  # type: ignore[attr-defined]
                if posted is not None:
                    self.add_error("price_options", EVENTBRITE_REFUSAL)  # type: ignore[attr-defined]
            else:
                data["eventbrite_enabled"] = False  # unticked, though keep_unagreed_opt_in left it on
        elif posted is not None and self.instance.pk and self.instance.on_eventbrite:  # type: ignore[attr-defined]
            self.add_error("price_options", EVENTBRITE_REFUSAL)  # type: ignore[attr-defined]

    def _refuse_options_over_capacity(self, rows: list[dict[str, Any]]) -> None:
        """With options, capacity counts people: every option must fit in the class, and so must everyone already in it."""
        data = self.cleaned_data  # type: ignore[attr-defined]
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        flexible = data.get("scheduling_model", instance.scheduling_model) == ClassOffering.SchedulingModel.FLEXIBLE
        capacity = data.get("capacity")
        if flexible or capacity is None:
            return
        holds = f"This class holds {capacity} {'person' if capacity == 1 else 'people'}."
        for index, row in enumerate(rows):
            if row["people"] > capacity:
                self._refuse_option_row(index, "people", holds)
        own = data.get("people_per_signup") or 1
        if own > capacity:
            self.add_error("people_per_signup", holds)  # type: ignore[attr-defined]
        elif instance.pk and not instance.has_price_options:
            # The first options turn signups into people, so whoever is in already must still fit.
            taken = instance.people_held_once_counted(own)
            if taken > capacity:
                self.add_error(  # type: ignore[attr-defined]
                    "capacity",
                    f"With price options, capacity counts people, and {taken} people already have a place. "
                    f"Set it to {taken} or more.",
                )

    def _save_m2m(self) -> None:
        super()._save_m2m()  # type: ignore[misc]
        rows = self.cleaned_data["price_options"]  # type: ignore[attr-defined]
        if rows:
            self.instance.save_price_options(rows)  # type: ignore[attr-defined]


class _MinimumSignupsMixin:
    """The minimum signups in the "When registration closes" card, on both composers and the live edit form (#1182, #1827).

    "Cancel the class if too few sign up" (``minimum_signups_enabled``, a form-only switch the
    server never reads) shows the box; switched off, the card disables the box so it posts nothing,
    which stores no minimum. A new class starts with it on at 1. Blank (or 0) stores no minimum. The box refuses
    a minimum over the capacity and one on a class with the registration cutoff off, each on the
    field, except the starting 1 left untouched on a cutoff off class, which stores none. Nothing
    locks once registration has closed (#1827): instructors, guild staff and admins change it at
    any time, and :meth:`accepts_registration_close` keeps a late change from cancelling the
    class. A flexible class stores none.
    """

    def setup_minimum_signups_field(self) -> None:
        """Shape the box and its switch; the card disables each while it is hidden, so neither posts."""
        fields = self.fields  # type: ignore[attr-defined]
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        fields["minimum_signups_enabled"] = forms.BooleanField(
            required=False,
            initial=instance.pk is None or bool(instance.minimum_signups),
            label="Cancel the class if too few sign up",
            help_text="Checked when registration closes. Everyone signed up is refunded in full.",
            widget=forms.CheckboxInput(attrs={"x-model": "cancel"}),
        )
        field = fields["minimum_signups"]
        field.label = "Minimum signups"
        field.help_text = (
            "The fewest signups this class needs to run. If fewer are signed up once registration closes, "
            "the class is cancelled and everyone is refunded. Leave blank for no minimum."
        )
        field.widget.attrs.update({"min": 0, "class": "pl-reg-close__num", "aria-label": "Minimum signups"})
        if instance.pk is None:
            # A new class starts at one signup, so a class nobody books calls itself off.
            self.initial["minimum_signups"] = NEW_CLASS_MINIMUM_SIGNUPS  # type: ignore[attr-defined]
        # A box the card hides is not posted: "keep open", or cancelling off, stores no minimum.
        fields["minimum_signups_enabled"].widget.attrs[":disabled"] = "!on"
        field.widget.attrs[":disabled"] = "!on || !cancel"

    def clean_minimum_signups_rules(self, *, capacity: int | None, cutoff_on: bool, flexible: bool) -> None:
        """Normalise and refuse the minimum against the class's capacity and cutoff.

        Args:
            capacity: The capacity it may not exceed, or None when the capacity box failed its own checks.
            cutoff_on: Whether the class closes registration before it starts.
            flexible: A flexible class stores no minimum.
        """
        data = self.cleaned_data  # type: ignore[attr-defined]
        if "minimum_signups" not in data:
            return
        if flexible or not data["minimum_signups"]:
            data["minimum_signups"] = None
            return
        minimum: int = data["minimum_signups"]
        if capacity is not None and minimum > capacity:
            self.add_error("minimum_signups", MINIMUM_SIGNUPS_OVER_CAPACITY_MESSAGE.format(capacity=capacity))  # type: ignore[attr-defined]
        elif not cutoff_on and self.instance.pk is None and "minimum_signups" not in self.changed_data:  # type: ignore[attr-defined]
            # A new class's untouched starting 1 on a class that takes signups to the start: no minimum.
            # A saved minimum is never dropped silently; it is refused below like a typed one.
            data["minimum_signups"] = None
        elif not cutoff_on:
            self.add_error("minimum_signups", MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE)  # type: ignore[attr-defined]

    def accepts_registration_close(self, session_formset: "BaseInlineFormSet[Any, Any, Any] | None") -> bool:
        """After ``is_valid``: refuse dates that would close a live class under its minimum right now (#1182).

        Raising the cutoff, moving the first session earlier, or raising the minimum after the
        close (#1827) can leave a closed class under its minimum, and the sweep would cancel it on
        its next run. The refusal sits on the hours box when the cutoff changed, else on the minimum. The class as posted is read from
        the form's instance, which ``is_valid`` filled: the live edit form (#1827) has no
        scheduling model field, and keeps the saved cutoff for the guild's staff.

        Args:
            session_formset: The posted, valid sessions; the earliest kept start is the new first
                session. None when the save leaves the dates alone, so the saved first session counts.

        Returns:
            True when the save may go ahead.
        """
        instance: ClassOffering = self.instance  # type: ignore[attr-defined]
        if instance.pk is None or instance.is_flexible:
            return True
        saved = ClassOffering.objects.get(pk=instance.pk)
        if session_formset is None:
            first_session_at = saved.earliest_session_at
        else:
            starts = [
                form.cleaned_data["starts_at"]
                for form in session_formset.forms
                if form.cleaned_data and not form.cleaned_data["DELETE"]
            ]
            first_session_at = min(starts) if starts else None
        minimum = instance.minimum_signups
        now = timezone.now()
        if not minimum or not saved.close_would_cancel_for_minimum(
            first_session_at=first_session_at,
            cutoff_hours=instance.registration_cutoff_hours,
            minimum=minimum,
            now=now,
        ):
            return True
        # Only a save that brings the cancel about is refused: a class already in that state (one
        # live only after its close, which the sweep leaves alone) keeps taking unrelated edits.
        if saved.close_would_cancel_for_minimum(
            first_session_at=saved.earliest_session_at,
            cutoff_hours=saved.registration_cutoff_hours,
            minimum=saved.minimum_signups,
            now=now,
        ):
            return True
        field = (
            "registration_cutoff_hours"
            if instance.registration_cutoff_hours != saved.registration_cutoff_hours
            else "minimum_signups"
        )
        message = close_would_cancel_message(
            signed_up=saved.confirmed_signup_count,
            minimum=minimum,
            already_closed=saved.minimum_signups_locked,
        )
        self.add_error(field, message)  # type: ignore[attr-defined]
        return False

    def clean_minimum_signups_on_composer(self) -> None:
        """The composer's check: capacity, cutoff and model as posted (after :meth:`clean_registration_cutoff`).

        A box missing from ``cleaned_data`` failed its own checks and already carries that error,
        so it neither counts as a capacity nor as the cutoff switched off.
        """
        data = self.cleaned_data  # type: ignore[attr-defined]
        self.clean_minimum_signups_rules(
            capacity=data["capacity"] if "capacity" in data else None,
            cutoff_on="registration_cutoff_hours" not in data or data["registration_cutoff_hours"] is not None,
            flexible="scheduling_model" in data and data["scheduling_model"] == ClassOffering.SchedulingModel.FLEXIBLE,
        )


class _RoomMixin:
    """A class in review or live keeps to dates its Location is free on (#1952, ``classes.rooms``)."""

    #: What is at the Location on the posted dates, for the panel under it; None until a post is checked.
    room_check: RoomCheck | None = None
    _room_claim: rooms.ClassRoomClaim

    def accepts_room(
        self, session_formset: "BaseInlineFormSet[Any, Any, Any] | None", *, going_live: bool = False
    ) -> bool:
        """After ``is_valid``: refuse a Location something else closes on a date this save newly takes.

        Args:
            session_formset: The posted, valid sessions; None when the save leaves the dates alone.
            going_live: The same request publishes the class, so a draft is held to it too.

        Returns:
            True when the save may go ahead.
        """
        self._room_claim = rooms.edit_claim(self.instance, session_formset, going_live=going_live)  # type: ignore[attr-defined]
        return not self.refuse_taken_room(self._room_claim.check())

    def refuse_taken_room(self, check: RoomCheck) -> bool:
        """Keep what the check found for the page's panel; True, with an error on the Location, when it refuses."""
        self.room_check = check
        if check.refuses:
            self.add_error("area", check.refusal)  # type: ignore[attr-defined]
        return check.refuses

    def taking_room(self) -> AbstractContextManager[RoomCheck]:
        """Run the save :meth:`accepts_room` passed, only if the dates are still free (``RoomTakenError`` if not)."""
        return self._room_claim.taking()


class ClassRoomForm(forms.Form):
    """The Location and dates a class form is showing, for the live clash check (#1952). Saves nothing.

    Read off the composer's own field names. The dates are read by plain forms, not the class's own
    formset, which would look each saved row up again.
    """

    scheduling_model = forms.ChoiceField(choices=ClassOffering.SchedulingModel.choices, required=False)

    def __init__(self, data: Any, *, offering: ClassOffering | None) -> None:
        super().__init__(data)
        self.offering = offering if offering is not None else ClassOffering()
        self.fields["area"] = forms.ModelChoiceField(
            queryset=Location.objects.offered(current_id=self.offering.area_id), required=False
        )
        # A page with no scheduler (the guild's staff on a live class) posts no dates and keeps the saved ones.
        self.dates = _PostedDatesFormSet(data, prefix="sessions") if "sessions-TOTAL_FORMS" in data else None

    def check(self) -> RoomCheck:
        """What is there on the dates shown: every date of a draft, and the changed ones of any other class."""
        if not self.is_valid() or (self.dates is not None and not self.dates.is_valid()):
            return ROOM_FREE
        offering = self.offering
        is_draft = offering.status == ClassOffering.Status.DRAFT
        offering.scheduling_model = self.cleaned_data["scheduling_model"] or offering.scheduling_model
        offering.area = self.cleaned_data["area"]
        return replace(rooms.edit_claim(offering, self.dates, going_live=is_draft), is_draft=is_draft).check()


class _PostedDateForm(forms.Form):
    """One date of the scheduler, as ``ClassSessionForm`` reads it."""

    starts_at = forms.DateTimeField()
    ends_at = forms.DateTimeField()


_PostedDatesFormSet = forms.formset_factory(_PostedDateForm, extra=0, can_delete=True)


class _RichDescriptionMixin:
    """The description is written in the rich-text editor and stored as its sanitized HTML.

    A description saved before the editor existed is plain text, and a client without the editor
    still posts plain text; :func:`core.html_sanitize.clean_rich_body` keeps that as typed and
    sanitizes only editor HTML, so the stored value is always one the page can render.
    """

    cleaned_data: dict[str, Any]

    def clean_description(self) -> str:
        return clean_rich_body(self.cleaned_data["description"])


_SUBCATEGORY_MISMATCH = "Pick a subcategory from the chosen Eventbrite category."


class _EventbriteSubcategorySelect(forms.Select):
    """The subcategory dropdown: each option is offered only under its parent category (#716).

    Every option carries Alpine bindings on ``ebCategory`` (set by the category dropdown, see
    :class:`_EventbriteCategoryMixin`), so the list narrows in the browser without a request.
    The blank option stays offered. The form refuses a mismatched pair whatever the browser sent.
    """

    def create_option(
        self,
        name: str,
        value: Any,
        label: Any,
        selected: bool,
        index: int,
        subindex: int | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        if value:
            elsewhere = f"ebCategory !== '{SUBCATEGORY_PARENT[str(value)]}'"
            option["attrs"].update({":disabled": elsewhere, ":hidden": elsewhere})
        return option


class _EventbriteCategoryMixin:
    """Eventbrite's category and subcategory (#716), on the composer and the published edit page.

    Both render through ``classes/_components/eventbrite_category_fields.html``, whose ``x-data``
    holds ``ebCategory``. Picking a category clears the subcategory, because no subcategory has two
    parents. A form whose Eventbrite opt in is gone drops these two with it.
    """

    fields: dict[str, forms.Field]
    cleaned_data: dict[str, Any]

    def setup_eventbrite_category_fields(self) -> None:
        self.fields["eventbrite_category"].widget.attrs.update(
            {"x-init": "ebCategory = $el.value", "@change": "ebCategory = $el.value; $refs.ebSubcategory.value = ''"}
        )
        self.fields["eventbrite_subcategory"].widget = _EventbriteSubcategorySelect(
            attrs={"x-ref": "ebSubcategory"}, choices=[*BLANK_CHOICE_DASH, *EventbriteSubcategory.choices]
        )

    def drop_eventbrite_category_fields(self) -> None:
        del self.fields["eventbrite_category"], self.fields["eventbrite_subcategory"]

    def check_eventbrite_category_pair(self) -> None:
        """Refuse a subcategory that is not a child of the chosen category (or comes with none)."""
        if "eventbrite_category" not in self.fields:
            return
        category = self.cleaned_data.get("eventbrite_category", "")
        subcategory = self.cleaned_data.get("eventbrite_subcategory", "")
        if not subcategory_fits(category, subcategory):
            self.add_error("eventbrite_subcategory", _SUBCATEGORY_MISMATCH)  # type: ignore[attr-defined]


_SUBMIT_LABEL = "Submit to Eventbrite"
_AGREEMENT_HELP = (
    "Ticking this is my agreement to keep the listing within Eventbrite's rules below. "
    "The class lists on Eventbrite when it goes live, with seats in step with this site."
)
# Ticked, the partial (classes/_components/eventbrite_rules.html) reveals the fee and category.
_SUBMIT_ALPINE = {"x-model": "ebOn"}


def eventbrite_fee_help(price: int) -> SafeString:
    """The fee choice's hint, worked at the class's own price (a new class shows $50), the rates in bold."""
    from classes.templatetags.classes_tags import cents_as_amount, cents_as_price

    fees = fee_breakdown(price)
    rates = format_html(
        "Eventbrite charges <strong>{} + {}</strong> per ticket, plus <strong>{}</strong> payment processing.",
        fees.service_rate,
        cents_as_price(fees.service_fixed_cents),
        fees.processing_rate,
    )
    if fees.is_free:
        return format_html("{} Free tickets carry no Eventbrite fee.", rates)
    included: str
    if fees.fee_exceeds_price:
        included = "the fee is more than the price, so the class gets nothing"
    else:
        included = format_html(
            "the buyer pays {} and the class gets about {}",
            cents_as_price(price),
            cents_as_amount(fees.class_gets_included_cents),
        )
    return format_html(
        "{} On a {} ticket that is about {}. Buyer pays it on top: the buyer pays about {} and the class gets {}. "
        "Included in my price: {}.",
        rates,
        cents_as_price(price),
        cents_as_amount(fees.fee_cents),
        cents_as_amount(fees.buyer_pays_on_top_cents),
        cents_as_price(price),
        included,
    )


# On the Eventbrite tab the Fees section above the select works both choices out in full.
_TAB_FEE_PAYER_HINT = "The Fees section above shows what each choice means."


class _EventbriteRulesMixin:
    """Eventbrite's selling rules (#725): Submit to Eventbrite, the agreement it records, and the check.

    Ticking Submit to Eventbrite is the agreement (its hint says so); a save with it ticked records
    who and when, once per class. The page checks the text as it is typed (``EventbriteListingCheckForm``). The listing check runs after validation, through
    :meth:`accepts_eventbrite_listing`, because it reads the posted FAQ rows, which live on their
    own formset. ``eventbrite_check`` holds the last check for the template: the saved class's on
    a fresh page, the posted text's after a save attempt.
    """

    fields: dict[str, forms.Field]
    instance: ClassOffering
    cleaned_data: dict[str, Any]
    initial: MutableMapping[str, Any]
    is_bound: bool
    eventbrite_rules_text = EVENTBRITE_RULES
    eventbrite_check: ListingCheck | None = None
    # A class switched on before the rules existed (class 675), with nobody's agreement: the box
    # shows unticked, an unticked save keeps the opt in as it was, and the sync waits (#725).
    eventbrite_awaiting_agreement = False
    eventbrite_ticked = False

    def setup_eventbrite_rules(self) -> None:
        """Name the opt in Submit to Eventbrite, say it is the agreement, and check a saved opted-in class."""
        switch = self.fields["eventbrite_enabled"]
        switch.label, switch.help_text = _SUBMIT_LABEL, _AGREEMENT_HELP
        switch.widget.attrs.update(_SUBMIT_ALPINE)
        if self.instance.eventbrite_enabled and self.instance.needs_eventbrite_agreement:
            self.eventbrite_awaiting_agreement = True
            self.initial["eventbrite_enabled"] = False  # ticked only by a real agreement
        elif not self.is_bound and self.instance.pk and self.instance.eventbrite_enabled:
            self.eventbrite_check = self.instance.eventbrite_listing_check()

    def keep_unagreed_opt_in(self) -> None:
        """Remember whether the box was ticked; leave an unagreed class's opt in as it was when it was not.

        Unticking on such a class is not a decision to end its listing, so nothing reaches the
        end and unpublish path; the class just does not sync until someone ticks and saves.
        """
        if "eventbrite_enabled" not in self.fields:
            return
        self.eventbrite_ticked = bool(self.cleaned_data["eventbrite_enabled"])
        if self.eventbrite_awaiting_agreement and not self.eventbrite_ticked:
            self.cleaned_data["eventbrite_enabled"] = True

    def accepts_eventbrite_listing(self, agreed_by: User, faq_formset: BaseClassFaqFormSet | None = None) -> bool:
        """After ``is_valid``: check a class with Eventbrite on against its rules, and record the agreement.

        Refuses with every problem on the switch, so the save does not happen; otherwise, the
        first time the class is saved with the switch on, records who agreed, for the form's
        save to write.

        Args:
            agreed_by: The user saving, recorded as agreeing when nobody has yet.
            faq_formset: The posted FAQ rows; omitted on a new class, which has none yet.

        Returns:
            True when the save may go ahead.
        """
        has_box = "eventbrite_enabled" in self.fields
        if has_box and not self.eventbrite_ticked:
            return True
        # A live class edits without the box (its Eventbrite lives on the class's own tab), but a
        # class that is on Eventbrite still may not save text that would get it taken down.
        if not has_box and not (self.instance.eventbrite_enabled and not self.instance.needs_eventbrite_agreement):
            return True
        faqs = faq_formset.posted_faqs() if faq_formset is not None else []
        self.eventbrite_check = check = self.instance.eventbrite_listing_check(faqs)
        if check.problems:
            where = "eventbrite_enabled" if has_box else None
            self.add_error(where, ValidationError(check.refusal_lines))  # type: ignore[attr-defined]
            return False
        if self.instance.needs_eventbrite_agreement:
            self.instance.agree_to_eventbrite_rules(agreed_by)
        return True


class EventbritePublishedSwitchForm(forms.Form):
    """The Eventbrite tab's Published on Eventbrite switch (#725): never posted; turning it off opens the confirm modal."""

    published = forms.BooleanField(
        required=False,
        initial=True,
        label="Published on Eventbrite",
        help_text="Buyers can find and book this class on Eventbrite.",
        widget=forms.CheckboxInput(attrs={"@click.prevent": "$dispatch('open-confirm', 'eventbrite-unpublish')"}),
    )


class EventbriteSubmitForm(_EventbriteCategoryMixin, forms.ModelForm):
    """The Eventbrite tab's settings (#725): who pays the fee and the category, posted with Submit or Save."""

    class Meta:
        model = ClassOffering
        fields = ["eventbrite_fee_payer", "eventbrite_category", "eventbrite_subcategory"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.setup_eventbrite_category_fields()
        # Optional so a post without it keeps the class's choice.
        self.fields["eventbrite_fee_payer"].required = False
        self.fields["eventbrite_fee_payer"].help_text = _TAB_FEE_PAYER_HINT

    def clean(self) -> dict:
        data = super().clean() or {}
        self.check_eventbrite_category_pair()
        if not self.cleaned_data.get("eventbrite_fee_payer"):
            self.cleaned_data["eventbrite_fee_payer"] = self.instance.eventbrite_fee_payer
        return data


class EventbriteListingCheckForm(forms.Form):
    """What the Eventbrite section posts as the class is typed (#725): the class's text, never saved.

    The section sends the whole page form, so a field the page does not carry (the live class
    edit page has no title box) is read from the saved class instead. The FAQ comes from the
    posted formset when the page has one, else from the saved rows; a new class has none.
    """

    title = forms.CharField(required=False)
    subtitle = forms.CharField(required=False)
    description = forms.CharField(required=False)

    def __init__(self, data: Mapping[str, Any], *, offering: ClassOffering | None) -> None:
        super().__init__(data)
        self.offering = offering

    def listing_check(self) -> ListingCheck:
        """The listing check over the posted text, falling back field by field to the saved class."""
        self.is_valid()  # every field is optional, so cleaning always succeeds
        offering = self.offering if self.offering is not None else ClassOffering()
        for name in ("title", "subtitle", "description"):
            if name in self.data:
                setattr(offering, name, self.cleaned_data[name])
        return offering.eventbrite_listing_check(self._faqs(offering))

    def _faqs(self, offering: ClassOffering) -> list[dict[str, str]]:
        if not offering.pk:
            return []
        if "faq-TOTAL_FORMS" not in self.data:
            return offering.own_faqs()
        formset = build_class_faq_formset(self.data, offering)
        formset.is_valid()  # cleans every row; a row the save would refuse is still checked
        return formset.posted_faqs()


class _EventbriteMixin(_EventbriteRulesMixin, _EventbriteCategoryMixin):
    """The Eventbrite fields (#652): the opt-in, who pays Eventbrite's fee, and the category (#716).

    The fee's help text works the example at the class's own price (a new class shows $50). A
    flexible class has no dates to list, so the opt-in is cleared whatever was posted. While the
    integration is off (site toggle or credentials), both fields leave the form, so nobody ticks
    a box that does nothing and a post cannot set them.
    """

    fields: dict[str, forms.Field]
    instance: ClassOffering
    cleaned_data: dict[str, Any]
    initial: MutableMapping[str, Any]

    def setup_eventbrite_fields(self) -> None:
        from core.integrations.eventbrite import EventbriteClient

        # Off while the integration is off, and on a live class, whose Eventbrite is its own tab (#725).
        if self.instance.status == ClassOffering.Status.PUBLISHED or not EventbriteClient.from_settings().enabled:
            del self.fields["eventbrite_enabled"], self.fields["eventbrite_fee_payer"]
            self.drop_eventbrite_category_fields()
            return
        self.setup_eventbrite_category_fields()
        self.setup_eventbrite_rules()
        if not self.is_bound and not self.instance.pk:
            # A new class starts on Eventbrite, the buyer paying its fee so the class takes home its full
            # price, filed under Craft (Morlock, 2026-12-05). Ticking is still the instructor's agreement
            # to the rules shown with it, and they can untick it; a saved class keeps what it has.
            from core.integrations.eventbrite_choices import EventbriteCategory, EventbriteSubcategory

            self.initial.setdefault("eventbrite_enabled", True)
            self.initial.setdefault("eventbrite_fee_payer", ClassOffering.EventbriteFeePayer.BUYER)
            self.initial.setdefault("eventbrite_category", EventbriteCategory.PERFORMING_VISUAL_ARTS)
            self.initial.setdefault("eventbrite_subcategory", EventbriteSubcategory.CRAFT_5007)
        # Optional so a post without it (an older client, the opt-in left off) keeps the default.
        self.fields["eventbrite_fee_payer"].required = False
        self.fields["eventbrite_fee_payer"].help_text = eventbrite_fee_help(self.instance.price_cents or 5000)

    def clean_eventbrite(self) -> None:
        if "eventbrite_enabled" not in self.fields:
            return
        self.check_eventbrite_category_pair()
        if not self.cleaned_data.get("eventbrite_fee_payer"):
            self.cleaned_data["eventbrite_fee_payer"] = ClassOffering.EventbriteFeePayer.BUYER
        self.keep_unagreed_opt_in()
        if self.cleaned_data.get("scheduling_model") == ClassOffering.SchedulingModel.FLEXIBLE:
            self.cleaned_data["eventbrite_enabled"] = False
            self.eventbrite_ticked = False


AT_LEAST_ONE_INSTRUCTOR = "A class needs at least one instructor."
INSTRUCTORS_HINT = "Anyone you add can edit this class, see who registered, and is named on the class page."


def no_teaching_access_message(member: Member) -> str:
    """The refusal for a member picked as an instructor who may not be one."""
    return f"{member.display_name} doesn't have teaching access yet."


class InstructorsField(forms.ModelMultipleChoiceField):
    """The class's instructors as the Basics step posts them: checked rows, in the order posted (#686).

    Any member validates here. Who may be ADDED is the form's rule (:meth:`_InstructorsMixin.clean_instructors`),
    because it depends on who is already on the class. ``clean`` returns a list rather than a queryset
    so the order the rows were posted in survives to :meth:`ClassOffering.set_instructors`.
    """

    def __init__(self, **kwargs: Any) -> None:
        from membership.models import Member

        super().__init__(
            queryset=Member.objects.all(),
            required=False,
            widget=forms.CheckboxSelectMultiple,
            label="Instructors",
            **kwargs,
        )

    def clean(self, value: Any) -> list[Member]:  # type: ignore[override]  # a list keeps the posted order
        # A blank entry is no row: an unchecked box posts nothing, so blanks only come from a POST
        # built by hand, and reading one as "member ''" would refuse the whole save for nothing.
        posted = [str(raw) for raw in value or [] if str(raw).strip()]
        chosen = {member.pk: member for member in super().clean(posted)}
        ordered: list[Member] = []
        for raw in posted:
            member = chosen[int(raw)]
            if member not in ordered:
                ordered.append(member)
        return ordered


class _InstructorsMixin:
    """The Instructors control (#686) both composer forms carry on the Basics step.

    ``instructors`` is the checked rows the page posts; ``add_instructor`` is the select that
    appends a row in the browser and posts nothing the server keeps. The rules:

    - A POST with no ``instructors`` key at all leaves the list alone: the control was not on
      the page (a partial POST, the light form of a live class). On a new class from the
      teaching composer the list is its author.
    - A list with nobody on it is refused: ``AT_LEAST_ONE_INSTRUCTOR``.
    - A member being ADDED must be active with teaching access. A member already on the class
      is kept whatever their access today, so a co-instructor who lost it never makes the class
      unsaveable; they leave when unticked.
    """

    fields: dict[str, forms.Field]
    instance: ClassOffering
    cleaned_data: dict[str, Any]
    is_bound: bool
    data: Any

    def setup_instructors_fields(self, *, author: Member | None, can_edit: bool = True) -> None:
        """Add both fields. ``author`` is who a new class starts with; ``None`` on an existing one.

        ``can_edit`` is whether this viewer may change the list (admins and the class's own
        instructors). When it is False neither field exists, so whatever a POST carries under
        ``instructors`` or ``add_instructor`` is ignored, the saved rows stay as they are, and the
        at-least-one rule does not run: the guild's staff can save a legacy class nobody is listed
        on without being refused over a control they do not have.
        """
        from membership.models import Member

        self.instructors_editable = can_edit
        self._instructors_author = author
        self._instructors_omitted = not can_edit or (self.is_bound and "instructors" not in self.data)
        self._current_instructors: list[Member] | None = None
        if not can_edit:
            return
        self.fields["instructors"] = InstructorsField(initial=[member.pk for member in self.current_instructors()])
        # Minus anyone already listed on the page (the posted rows after a refused save), so the
        # same person cannot be picked twice; the browser keeps that true as rows come and go.
        listed = [row["pk"] for row in self.instructor_rows]
        self.fields["add_instructor"] = forms.ModelChoiceField(
            queryset=Member.objects.active()
            .filter(instructor_oriented_at__isnull=False)
            .exclude(pk__in=listed)
            .order_by("full_legal_name"),
            required=False,
            label="Add an instructor",
            empty_label="Add an instructor…",
            help_text=INSTRUCTORS_HINT,
            widget=forms.Select(attrs={"@change": "add($event.target)"}),
        )

    def current_instructors(self) -> list[Member]:
        """The list as it stands: the saved rows, or on a new teaching class its author. One query, once."""
        if self._current_instructors is None:
            if self.instance.pk:
                self._current_instructors = self.instance.instructor_list
            else:
                self._current_instructors = [] if self._instructors_author is None else [self._instructors_author]
        return self._current_instructors

    def clean_instructors(self) -> list[Member]:
        from membership.models import Member

        members: list[Member] = (
            self.current_instructors() if self._instructors_omitted else self.cleaned_data["instructors"]
        )
        if not members:
            raise ValidationError(AT_LEAST_ONE_INSTRUCTOR)
        listed = {member.pk for member in self.current_instructors()}
        for member in members:
            if member.pk in listed:
                continue
            if member.status != Member.Status.ACTIVE or not member.can_create_classes:
                raise ValidationError(no_teaching_access_message(member))
        return members

    def clean_add_instructor(self) -> None:
        """The select is the browser's control; whatever it posts is dropped."""
        return None

    def save_instructors(self, offering: ClassOffering) -> None:
        """Write the cleaned list to the saved class; the payee follows its first row.

        Nothing is written for a viewer who may not change the list: the rows stay as saved.
        """
        if not self.instructors_editable:
            return
        offering.set_instructors(self.cleaned_data["instructors"])

    @property
    def instructor_rows(self) -> list[dict[str, Any]]:
        """What the Basics step lists: the posted rows after a refused save, else the current list."""
        from membership.models import Member

        if self.is_bound and not self._instructors_omitted:
            raw = self.data.getlist("instructors") if hasattr(self.data, "getlist") else self.data["instructors"]
            pks = [int(value) for value in raw if str(value).isdigit()]
            by_pk = {member.pk: member for member in Member.objects.filter(pk__in=pks)}
            members = [by_pk[pk] for pk in pks if pk in by_pk]
        else:
            members = self.current_instructors()
        return [{"pk": member.pk, "name": member.display_name} for member in members]

    @property
    def instructor_rows_json(self) -> str:
        """:attr:`instructor_rows` as the JSON the Basics step's Alpine list starts from."""
        return json.dumps(self.instructor_rows)


SEARCH_TITLE_HINT = (
    "Up to 60 characters. What Google and link previews show as the title. Leave blank to use the one shown."
)
SEARCH_DESCRIPTION_HINT = (
    "Up to 160 characters. The line under the title in Google and link previews. Leave blank to use the one shown."
)


class _SearchTextMixin:
    """Search title and Search description (#1261): the class's, edited from any of its runs' editors.

    They live on the class (:class:`ClassRecord`), not the run, so they are form fields of their own,
    shown with the class's saved text and the generated text as the placeholder. A POST without
    a field's key leaves that field as saved, so a page that does not carry them blanks nothing.
    """

    fields: dict[str, forms.Field]
    instance: ClassOffering
    cleaned_data: dict[str, Any]
    is_bound: bool
    data: Any
    _search_text_on_create: bool

    def setup_search_text_fields(self) -> None:
        """Add both fields, prefilled from the class this run belongs to (none on a new run)."""
        from classes.models import SEARCH_DESCRIPTION_LIMIT, SEARCH_TITLE_LIMIT

        record = self.instance.class_record if self.instance.class_record_id else None
        self._search_text_on_create = self.instance.pk is None
        generated_title = self.instance.seo_title if record is not None else ""
        generated_description = self.instance.seo_description if record is not None else ""
        self.fields["search_title"] = forms.CharField(
            label="Search title",
            max_length=SEARCH_TITLE_LIMIT,
            required=False,
            initial=record.search_title if record is not None else "",
            help_text=SEARCH_TITLE_HINT,
            widget=forms.TextInput(attrs={"placeholder": generated_title}),
            # The page posts back what it showed, so "changed" means changed on this page, not since.
            show_hidden_initial=True,
        )
        self.fields["search_description"] = forms.CharField(
            label="Search description",
            max_length=SEARCH_DESCRIPTION_LIMIT,
            required=False,
            initial=record.search_description if record is not None else "",
            help_text=SEARCH_DESCRIPTION_HINT,
            widget=forms.Textarea(attrs={"rows": 2, "placeholder": generated_description}),
            show_hidden_initial=True,
        )

    def save_search_text(self, offering: ClassOffering) -> None:
        """Write the fields this page changed to ``offering``'s class, which its save has just filed it under.

        A field is written only when its posted value differs from the value the page was rendered
        with (``show_hidden_initial``), so a field nobody touched never overwrites what another
        run's editor saved meanwhile, and clearing a shown value does clear it. A POST without a
        field's key writes nothing. On a new run, whose title may file it under an existing class,
        a field is written only while that class's field is blank: a new run can fill an empty
        field but never replace one already set.
        """
        from classes.models import ClassRecord

        changed = self.changed_data  # type: ignore[attr-defined]  # the form this mixes into has it
        record = ClassRecord.objects.get(pk=offering.class_record_id)
        edited = {
            name: self.cleaned_data[name]
            for name in ("search_title", "search_description")
            if name in self.data
            and name in changed
            and not (self._search_text_on_create and getattr(record, name).strip())
        }
        if edited:
            record.set_search_text(**edited)


class ClassOfferingForm(
    _AlsoListedUnderMixin,
    _SearchTextMixin,
    _InstructorsMixin,
    _EventbriteMixin,
    _RichDescriptionMixin,
    _HeroCropMixin,
    _CardFocusMixin,
    _PricingRulesMixin,
    _LiveSaleGuardMixin,
    _SchedulingTypeMixin,
    _FlexibleWindowMixin,
    _RegistrationCutoffMixin,
    _PriceScopeMixin,
    _PriceOptionsMixin,
    _PeoplePerSignupMixin,
    _MinimumSignupsMixin,
    _RoomMixin,
    forms.ModelForm,
):
    """The admin composer form. The six ``sale_*`` fields live on :class:`ClassSaleForm`."""

    price_cents = CentsAsDollarsField(label="Price", help_text=PRICE_HELP_TEXT)

    class Meta:
        model = ClassOffering
        fields = [
            "title",
            "subtitle",
            "category",
            "also_listed_under",
            "description",
            "prerequisites",
            "materials_included",
            "materials_to_bring",
            "safety_requirements",
            "age_minimum",
            "age_guardian_note",
            "price_cents",
            "capacity",
            "people_per_signup",
            "standard_option_name",
            "standard_option_included",
            "minimum_signups",
            "scheduling_model",
            "scheduling_type",
            "flexible_note",
            "flexible_booking_text",
            "flexible_starts_on",
            "flexible_ends_on",
            "registration_cutoff_hours",
            "eventbrite_enabled",
            "eventbrite_fee_payer",
            "eventbrite_category",
            "eventbrite_subcategory",
            "area",
            "space_open",
            "space_note",
            "is_private",
            "private_for_name",
            "image",
            "video_url",
        ]
        # Four rows, not the widget default of ten: the readiness minimum is 40 characters, so the
        # box only has to invite a short paragraph, and the live count sits right under it.
        widgets = {
            "video_url": _video_url_widget(),
            "description": RichBodyEditorWidget(attrs={"rows": 4}),
            "flexible_starts_on": _window_day_widget(),
            "flexible_ends_on": _window_day_widget(),
            "flexible_booking_text": _booking_text_widget(),
        }
        # The window's one hint sits under the pair on step 3, so neither day repeats it.
        help_texts = {
            "subtitle": SUBTITLE_HELP_TEXT,
            "description": DESCRIPTION_HELP_TEXT,
            "flexible_starts_on": "",
            "flexible_ends_on": "",
        }

    def __init__(self, *args, can_edit_instructors: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["category"].label = "Class Type"
        self.setup_also_listed_under_field()
        # An admin picks every instructor; a new class starts with nobody listed.
        self.setup_instructors_fields(author=None, can_edit=can_edit_instructors)
        self.setup_search_text_fields()
        self.add_hero_crop_field()
        self.add_card_focus_field()
        self.setup_scheduling_type_field()
        self.setup_flexible_window_fields()
        self.setup_registration_cutoff_fields()
        self.setup_people_per_signup_field()
        self.setup_price_scope_field(ClassOffering.objects.all())
        self.setup_price_options_field()
        self.setup_minimum_signups_field()
        self.setup_eventbrite_fields()
        setup_location_field(self, hint=CLASS_LOCATION_HINT)

    def clean_video_url(self) -> str:
        return validate_video_url(self.cleaned_data.get("video_url", ""))

    def clean(self) -> dict:
        data = super().clean() or {}
        self.clean_price_against_live_sale()
        self.clean_price_scope_answer()
        self.clean_flexible_window()
        self.clean_registration_cutoff()
        self.clean_minimum_signups_on_composer()
        self.clean_eventbrite()
        self.clean_price_options_rules()
        return data

    def save(self, commit: bool = True) -> ClassOffering:
        offering = super().save(commit=False)
        self.apply_hero_crop_to_instance(offering)
        self.apply_card_focus_to_instance(offering)
        _assign_provisional_slug(offering)
        if commit:
            offering.save()
            self.save_m2m()
            self.save_instructors(offering)
            self.save_search_text(offering)
        return offering


class TeachClassOfferingForm(
    _AlsoListedUnderMixin,
    _SearchTextMixin,
    _InstructorsMixin,
    _EventbriteMixin,
    _RichDescriptionMixin,
    _HeroCropMixin,
    _CardFocusMixin,
    _PricingRulesMixin,
    _LiveSaleGuardMixin,
    _SchedulingTypeMixin,
    _FlexibleWindowMixin,
    _RegistrationCutoffMixin,
    _PriceOptionsMixin,
    _PeoplePerSignupMixin,
    _MinimumSignupsMixin,
    _GuildTeachersMixin,
    _RoomMixin,
    forms.ModelForm,
):
    """Class form for teaching members — no `is_private`, slug auto-generated.

    The author starts a new class as its first instructor and may add others (#686). The six
    ``sale_*`` fields live on :class:`ClassSaleForm` (the Manage Class sale modal).
    """

    price_cents = CentsAsDollarsField(label="Price", help_text=PRICE_HELP_TEXT)

    class Meta:
        model = ClassOffering
        fields = [
            "title",
            "subtitle",
            "category",
            "also_listed_under",
            "description",
            "prerequisites",
            "materials_included",
            "materials_to_bring",
            "safety_requirements",
            "age_minimum",
            "age_guardian_note",
            "price_cents",
            "capacity",
            "people_per_signup",
            "standard_option_name",
            "standard_option_included",
            "minimum_signups",
            "scheduling_model",
            "scheduling_type",
            "flexible_note",
            "flexible_booking_text",
            "flexible_starts_on",
            "flexible_ends_on",
            "registration_cutoff_hours",
            "eventbrite_enabled",
            "eventbrite_fee_payer",
            "eventbrite_category",
            "eventbrite_subcategory",
            "area",
            "space_open",
            "space_note",
            "image",
            "video_url",
        ]
        # Four rows, not the widget default of ten: the readiness minimum is 40 characters, so the
        # box only has to invite a short paragraph, and the live count sits right under it.
        widgets = {
            "video_url": _video_url_widget(),
            "description": RichBodyEditorWidget(attrs={"rows": 4}),
            "flexible_starts_on": _window_day_widget(),
            "flexible_ends_on": _window_day_widget(),
            "flexible_booking_text": _booking_text_widget(),
        }
        # The window's one hint sits under the pair on step 3, so neither day repeats it.
        help_texts = {
            "subtitle": SUBTITLE_HELP_TEXT,
            "description": DESCRIPTION_HELP_TEXT,
            "flexible_starts_on": "",
            "flexible_ends_on": "",
        }

    def __init__(
        self, *args, teaching_member: "Member | None" = None, can_edit_instructors: bool = True, **kwargs
    ) -> None:
        self.teaching_member = teaching_member
        super().__init__(*args, **kwargs)
        # Who save() will list, named now, so the booking line box on a new class names the
        # instructor and not "your instructor" (#780: held in memory, never in the payee column).
        # A new class only: on a saved class nobody is listed on, the viewer (the guild's staff)
        # is not its instructor.
        if teaching_member is not None and not self.instance.pk:
            self.instance.pending_instructors = [teaching_member]
        self.fields["category"].label = "Class Type"
        self.setup_also_listed_under_field()
        # A new class starts with its author listed; an existing one lists its saved rows. The
        # guild's staff reach this form too: the view passes can_edit_instructors=False for them,
        # and the list is then neither shown nor written.
        self.setup_instructors_fields(
            author=None if self.instance.pk else teaching_member, can_edit=can_edit_instructors
        )
        self.setup_search_text_fields()
        self.add_hero_crop_field()
        self.add_card_focus_field()
        self.setup_scheduling_type_field()
        self.setup_flexible_window_fields()
        self.setup_registration_cutoff_fields()
        self.setup_people_per_signup_field()
        self.setup_price_options_field()
        self.setup_minimum_signups_field()
        self.setup_eventbrite_fields()
        setup_location_field(self, hint=CLASS_LOCATION_HINT)

    def clean_video_url(self) -> str:
        return validate_video_url(self.cleaned_data.get("video_url", ""))

    def clean(self) -> dict:
        data = super().clean() or {}
        self.clean_price_against_live_sale()
        self.clean_flexible_window()
        self.clean_registration_cutoff()
        self.clean_minimum_signups_on_composer()
        self.clean_eventbrite()
        self.clean_guild_teachers()
        self.clean_price_options_rules()
        return data

    def save(self, commit: bool = True) -> ClassOffering:
        offering = super().save(commit=False)
        self.apply_hero_crop_to_instance(offering)
        self.apply_card_focus_to_instance(offering)
        if self.teaching_member is not None and not offering.pk and not offering.created_by_id:
            # The author stays the author whoever is listed later (#686). They are listed by
            # save_instructors: a new class's list starts with them (#780: never via the payee column).
            offering.created_by = self.teaching_member
        _assign_provisional_slug(offering)
        if commit:
            offering.save()
            self.save_m2m()
            self.save_instructors(offering)
            self.save_search_text(offering)
        return offering


class ClassSaleForm(_SaleMixin, forms.ModelForm):
    """The Put This Class On Sale modal on the Manage Class page (teach and admin).

    Carries the five sale amount fields alone. ``sale_enabled`` is not a field: the modal's
    buttons carry it. Turning a sale on or saving its changes validates through
    :meth:`_SaleMixin.clean_sale_fields` unchanged (the Stripe floor and the no price check
    are the reason that validation exists), fed the price from the saved class since the
    modal has no price field of its own. Turning a sale off never goes
    through this form: :meth:`ClassOffering.turn_sale_off` skips validation on purpose.
    """

    sale_amount_cents = CentsAsDollarsField(
        required=False, label="Amount off ($)", help_text="Flat dollars off, e.g. 15.00 for $15 off."
    )

    class Meta:
        model = ClassOffering
        fields = ["sale_kind", "sale_percent", "sale_amount_cents", "sale_banner_text", "sale_allow_discount_codes"]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["sale_kind"].label = "How Much Off?"
        self.fields["sale_percent"].label = "Percent off"
        self.fields["sale_percent"].help_text = ""
        self.fields["sale_banner_text"].label = "Banner text"
        self.fields["sale_banner_text"].help_text = "Leave it blank to use the standard sale banner."
        self.fields["sale_allow_discount_codes"].label = "Allow discount codes on top"
        self.fields[
            "sale_allow_discount_codes"
        ].help_text = "Off by default, so a sale price cannot be stacked with another offer."

    def add_error(self, field: str | None, error: Any) -> None:
        """Route the mixin's ``price_cents`` errors to the form level: this form has no price field."""
        super().add_error(None if field == "price_cents" else field, error)

    def clean(self) -> dict:
        data = super().clean() or {}
        # The mixin reads the switch and the price from cleaned_data; the modal has neither
        # field, so they come from the class being edited. A sale works on every price option, so
        # its cheapest one decides how deep it may go (#1842).
        data["sale_enabled"] = True
        data["price_cents"] = self.instance.lowest_price_cents
        if self.instance.has_price_options:
            lowest = cents_as_price(self.instance.lowest_price_cents)
            self.sale_amount_too_deep = f"The amount off must be less than the lowest price option, {lowest}."
        self.clean_sale_fields()
        return data

    def save(self, commit: bool = True) -> ClassOffering:
        """Switch the sale on with these amounts; a committed save sends a listed class's new price to Eventbrite.

        The sale modal and ``PUT /api/v1/classes/manage/<id>/sale/`` (#1796) both save through here.
        """
        offering = super().save(commit=False)
        offering.sale_enabled = True
        if commit:
            offering.save()
            offering.mark_eventbrite_edit_saved()
        return offering


_DATE_PICKER_ATTRS = {"type": "date", "@click": "(() => { try { $el.showPicker() } catch (e) {} })()"}


class RegistrationDateRangeForm(forms.Form):
    """The class date range on Manage All Classes > Registrations (#911).

    Read from GET, so the page, its CSV export and its Payment Report link share one query
    string. ``start`` and ``end`` match Reconciliation's own parameter names, so the link
    passes them straight through. Both are optional; a To before the From, or a date that
    does not parse, is a field error and the range filters nothing.
    """

    start = forms.DateField(required=False, label="From", widget=forms.DateInput(attrs=_DATE_PICKER_ATTRS))
    end = forms.DateField(required=False, label="To", widget=forms.DateInput(attrs=_DATE_PICKER_ATTRS))

    def clean(self) -> dict:
        data = super().clean() or {}
        start = data.get("start")
        end = data.get("end")
        if start and end and end < start:
            self.add_error("end", "To is before From. Pick a later date.")
        return data

    def apply(self, registrations: QuerySet[Registration]) -> QuerySet[Registration]:
        """``registrations`` narrowed to the range, or untouched when the range has an error."""
        if not self.is_valid():
            return registrations
        rows = cast("RegistrationQuerySet", registrations)
        return rows.with_class_dates_in(self.cleaned_data["start"], self.cleaned_data["end"])

    def payment_report_window(self, today: date) -> tuple[date, date]:
        """The start and end the Payment Report opens Reconciliation on.

        The chosen range when it is valid. A missing From is the first of the To's month (or
        of this month), and a missing To is today, or the From when that is later. With no
        valid range at all it is Reconciliation's own default: this month through today.
        """
        start = self.cleaned_data["start"] if self.is_valid() else None
        end = self.cleaned_data["end"] if self.is_valid() else None
        if start is None:
            start = (end or today).replace(day=1)
        if end is None:
            end = max(today, start)
        return start, end


class ClassSessionForm(forms.ModelForm):
    class Meta:
        model = ClassSession
        fields = ["starts_at", "ends_at"]
        widgets = {
            "starts_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "ends_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
        }

    def clean(self) -> dict:
        data = super().clean() or {}
        starts_at = data.get("starts_at")
        ends_at = data.get("ends_at")
        if starts_at and ends_at and ends_at <= starts_at:
            raise forms.ValidationError("Session end time must be after start time.")
        return data


ClassSessionFormSet = inlineformset_factory(
    ClassOffering,
    ClassSession,
    form=ClassSessionForm,
    extra=1,
    can_delete=True,
)

LIVE_PAST_SESSION_MESSAGE = "A date that has already happened cannot be moved or removed."
LIVE_NO_SESSIONS_MESSAGE = "A live class needs at least one date. To take it down, use Cancel class."


class BaseLiveClassSessionFormSet(BaseInlineFormSet):
    """The sessions of a live class, as its own instructor edits them on the published edit page (#1186).

    The composer's scheduler posts the same ``sessions-*`` fields, so the rules a live class
    adds live here: a session that has already started keeps its date (moved or removed, it is
    refused), and a class that has dates keeps at least one, because a live class with none
    drops out of the catalog without a word to the people booked.
    """

    def clean(self) -> None:
        super().clean()
        if any(self.errors):
            return
        now = timezone.now()
        remaining = 0
        for form in self.forms:
            deleting = bool(form.cleaned_data.get(DELETION_FIELD_NAME))
            # ``form.instance`` already carries the posted value; the stored one is the initial.
            stored_start = form.initial.get("starts_at") if form.instance.pk else None
            if stored_start is not None and stored_start < now and (deleting or form.has_changed()):
                raise ValidationError(LIVE_PAST_SESSION_MESSAGE)
            if not deleting and form.cleaned_data.get("starts_at") is not None:
                remaining += 1
        # A class that went live with no dates may stay so; one that had dates keeps at least one.
        if remaining == 0 and self.initial_form_count():
            raise ValidationError(LIVE_NO_SESSIONS_MESSAGE)


LiveClassSessionFormSet = inlineformset_factory(
    ClassOffering,
    ClassSession,
    form=ClassSessionForm,
    formset=BaseLiveClassSessionFormSet,
    extra=0,
    can_delete=True,
)


class ClassImageForm(forms.ModelForm):
    class Meta:
        model = ClassImage
        fields = ["image", "alt_text", "sort_order"]
        widgets = {
            "alt_text": forms.TextInput(attrs={"placeholder": "Short description (optional)"}),
            "sort_order": forms.NumberInput(attrs={"min": 0, "step": 1, "style": "width:5rem"}),
        }


ClassImageFormSet = inlineformset_factory(
    ClassOffering,
    ClassImage,
    form=ClassImageForm,
    extra=3,
    can_delete=True,
)


LOCKED_FAQ_ERROR = "Past Lives already shows this question on every class. Delete this row or ask something else."


class ClassFaqForm(forms.ModelForm):
    """A single FAQ question/answer row on the class edit form."""

    class Meta:
        model = ClassFaq
        fields = ["question", "answer"]
        widgets = {
            "answer": forms.Textarea(attrs={"rows": 3}),
        }

    def clean_question(self) -> str:
        """Refuse a row asking a locked question, so its copy changes only in code (admins too)."""
        question: str = self.cleaned_data["question"]
        if is_locked_class_faq(question):
            raise forms.ValidationError(LOCKED_FAQ_ERROR)
        return question


class BaseClassFaqFormSet(BaseInlineFormSet):
    """The class FAQ formset: the class's own rows, never a locked one.

    A row asking a locked question is left out of the queryset, so it never renders as
    editable, and a successful save deletes any such row the class still holds (one saved
    by the previous release while a deploy was going out, say).

    A tab opened before the deploy can post a saved row this formset no longer holds: its
    id was deleted by migration 0086, or it is a locked row left out of the queryset.
    Django would build that row as an unsaved instance, fail its hidden id with an error
    nobody sees, and drop it from the save. Here such a "stale" row asking a locked question
    is dropped quietly (the locked copy shows on the page anyway), and any other stale row
    is saved as a new row, so a stale tab still saves what was typed in it.
    """

    def add_fields(self, form: forms.ModelForm, index: int | None) -> None:
        super().add_fields(form, index)
        if self._is_stale(form, index):
            # The posted id names no row this formset can save; carry it as plain text so
            # it cannot fail as an invalid choice under a hidden input.
            form.fields["id"] = forms.CharField(required=False, widget=forms.HiddenInput)

    def _is_stale(self, form: forms.ModelForm, index: int | None) -> bool:
        """A bound row posted as saved whose id this formset could not load."""
        return form.is_bound and index is not None and index < self.initial_form_count() and form.instance._state.adding

    def _stale_forms(self) -> list[forms.ModelForm]:
        return [form for i, form in enumerate(self.forms) if self._is_stale(form, i)]

    def _should_delete_form(self, form: forms.ModelForm) -> bool:
        """A row with Delete ticked (Django's own rule), or a stale row asking a locked question."""
        if form.cleaned_data.get(DELETION_FIELD_NAME, False):
            return True
        return form in self._stale_forms() and is_locked_class_faq(form["question"].value() or "")

    def save(self, commit: bool = True) -> list[ClassFaq]:
        """Save the rows, keep a stale row's text as a new row, and clear any locked row left behind."""
        saved: list[ClassFaq] = super().save(commit=commit)
        deleted = self.deleted_forms
        saved += [
            self.save_new(form, commit=commit)
            for form in self._stale_forms()
            if form not in deleted and form.has_changed()
        ]
        locked = [faq.pk for faq in self.instance.faqs.all() if is_locked_class_faq(faq.question)]
        ClassFaq.objects.filter(pk__in=locked).delete()
        return saved

    def posted_faqs(self) -> list[dict[str, str]]:
        """After ``is_valid``: the rows the save keeps, as ``question`` and ``answer``, for the Eventbrite check (#725).

        A row with a question or answer that failed cleaning is left out, valid formset or not.
        """
        return [
            {"question": form.cleaned_data["question"], "answer": form.cleaned_data["answer"]}
            for form in self.forms
            if {"question", "answer"} <= form.cleaned_data.keys() and not self._should_delete_form(form)
        ]

    @property
    def locked_faqs(self) -> list[dict]:
        """The ``LOCKED_CLASS_FAQS``, for the template to render without inputs."""
        return LOCKED_CLASS_FAQS


def build_class_faq_formset(data: Any, offering: ClassOffering) -> Any:
    """FAQ formset for the class edit form.

    The formset holds the class's own rows only (a row asking a locked question is left
    out). When the class has none yet, the unbound (GET) formset renders the site-wide
    ``DEFAULT_CLASS_FAQS`` as prefilled extra rows: the instructor's editable starting
    point. Saving materializes whatever rows come back as the class's own list (bound
    extra forms carry data against empty initial, so untouched defaults still save). The
    ``LOCKED_CLASS_FAQS`` are never rows; the editor shows them read only (``locked_faqs``)
    and a new or edited row asking one fails validation.
    """
    locked = [faq.pk for faq in offering.faqs.all() if is_locked_class_faq(faq.question)]
    own = offering.faqs.exclude(pk__in=locked)
    seed = data is None and not own.exists()
    formset_cls = inlineformset_factory(
        ClassOffering,
        ClassFaq,
        form=ClassFaqForm,
        formset=BaseClassFaqFormSet,
        extra=len(DEFAULT_CLASS_FAQS) if seed else 0,
        can_delete=True,
    )
    return formset_cls(
        data,
        instance=offering,
        prefix="faq",
        queryset=own,
        initial=[dict(faq) for faq in DEFAULT_CLASS_FAQS] if seed else None,
    )


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "slug", "sort_order", "hero_image"]


class TeachPublishedClassForm(
    _AlsoListedUnderMixin,
    _SearchTextMixin,
    _InstructorsMixin,
    _EventbriteRulesMixin,
    _RichDescriptionMixin,
    _HeroCropMixin,
    _PricingRulesMixin,
    _LiveSaleGuardMixin,
    _PriceScopeMixin,
    _PriceOptionsMixin,
    _PeoplePerSignupMixin,
    _MinimumSignupsMixin,
    _RegistrationCutoffMixin,
    _GuildTeachersMixin,
    _RoomMixin,
    forms.ModelForm,
):
    """What may be edited on a LIVE class without re-review.

    The title, class type, price, capacity, location and age minimum (#1067), the subtitle
    (#563), description, prep notes, materials, safety, guardian note, the flexible-scheduling
    note, the video, and the banner photo's crop box (the photo itself saves instantly through
    the hero upload route). The price runs the composer's rules: the $1.00 floor
    (:class:`_PricingRulesMixin`) and the live sale guard (:class:`_LiveSaleGuardMixin`), so a
    new price cannot break a sale already running; the sale itself is set, changed or ended
    from the manage page's sale modal (:class:`ClassSaleForm`).

    The class's own instructors also change its dates here (#1186): the sessions, through
    :data:`LiveClassSessionFormSet` which the view binds for them alone, and a flexible class's
    window, the two day fields this form keeps only for them (``can_edit_dates``). The guild's
    staff get neither, and a crafted POST carrying them is simply ignored: a ModelForm saves only
    its declared fields. On a dated class everyone here gets the composer's "When registration
    closes" card (#1827): the cutoff, the cancel switch and the minimum, at any time. The scheduling model and type stay
    as published. Capacity is dropped on a flexible class, which has no seat cap, as the
    composer hides it there, and cannot go below the seats already held.
    Eventbrite is the class's own tab (#725); a save of a class on Eventbrite still runs the
    listing check.

    The instructors list (#686) stays open after publish: a partner added changes nothing a
    registrant booked on, so the class's own instructors get the Basics step's Instructors
    control here too (``can_edit_instructors``), and the guild's staff save the list untouched.
    """

    price_cents = CentsAsDollarsField(label="Price", help_text=PRICE_HELP_TEXT)

    class Meta:
        model = ClassOffering
        # The template renders the facts above the loop by name; the rest render in this order,
        # the subtitle first because it belongs above the description.
        fields = [
            "title",
            "category",
            "also_listed_under",
            "price_cents",
            "capacity",
            "people_per_signup",
            "standard_option_name",
            "standard_option_included",
            "minimum_signups",
            "area",
            "space_open",
            "space_note",
            "subtitle",
            "description",
            "prerequisites",
            "materials_included",
            "materials_to_bring",
            "safety_requirements",
            "age_minimum",
            "age_guardian_note",
            "flexible_booking_text",
            "flexible_note",
            "video_url",
            "flexible_starts_on",
            "flexible_ends_on",
            "registration_cutoff_hours",
        ]
        widgets = {
            "video_url": _video_url_widget(),
            "description": RichBodyEditorWidget(attrs={"rows": 4}),
            "flexible_booking_text": _booking_text_widget(),
            "flexible_starts_on": _window_day_widget(),
            "flexible_ends_on": _window_day_widget(),
        }
        help_texts = {"subtitle": SUBTITLE_HELP_TEXT}

    def __init__(
        self,
        *args: Any,
        can_edit_instructors: bool = True,
        can_edit_dates: bool = False,
        teaching_member: Member | None = None,
        **kwargs: Any,
    ) -> None:
        self.teaching_member = teaching_member
        super().__init__(*args, **kwargs)
        self.fields["category"].label = "Class Type"
        self.setup_also_listed_under_field()
        setup_location_field(self, hint=CLASS_LOCATION_HINT)
        self.setup_people_per_signup_field()
        classes = ClassOffering.objects
        self.setup_price_scope_field(
            classes.none() if teaching_member is None else classes.editable_by(teaching_member)
        )
        self.setup_price_options_field()
        # The booking line exists only on a flexible class's page, and a flexible class has no
        # seat cap, so each class gets only the box that means something for it.
        if self.instance.is_flexible:
            setup_flexible_booking_text(self)
            del self.fields["capacity"]
            del self.fields["minimum_signups"]
        else:
            del self.fields["flexible_booking_text"]
        # The window is a flexible class's dates: its own instructors move it (#1186), nobody else.
        if self.instance.is_flexible and can_edit_dates:
            self.fields["flexible_starts_on"].label = "First day"
            self.fields["flexible_ends_on"].label = "Last day"
        else:
            del self.fields["flexible_starts_on"]
            del self.fields["flexible_ends_on"]
        # "When registration closes" counts back from a dated class's first session; its own
        # instructors and the guild's staff alike change it at any time (#1827).
        if self.instance.is_flexible:
            del self.fields["registration_cutoff_hours"]
        else:
            self.setup_registration_cutoff_fields()
            self.setup_minimum_signups_field()
        self.add_hero_crop_field()
        self.setup_instructors_fields(author=None, can_edit=can_edit_instructors)
        self.setup_search_text_fields()

    def clean_flexible_booking_text(self) -> str:
        return clean_flexible_booking_text(self)

    def clean_capacity(self) -> int:
        """A live class keeps at least one seat, and never fewer than the seats already held (#646, #1186).

        Held is :attr:`ClassOffering.active_registration_count`: confirmed, pending payment and
        waitlisted, so nobody already booked is pushed out by a smaller class. With price options it
        is the people they cover (#1842).
        """
        capacity: int = self.cleaned_data["capacity"]
        if capacity < 1:
            raise forms.ValidationError("A class needs at least 1 seat.")
        held = self.instance.registrations.seat_holding().places_total()
        if capacity < held:
            people = "1 person already holds a seat" if held == 1 else f"{held} people already hold a seat"
            raise forms.ValidationError(f"{people}, so capacity cannot go below {held}.")
        return capacity

    def clean_video_url(self) -> str:
        return validate_video_url(self.cleaned_data.get("video_url", ""))

    def clean(self) -> dict:
        data = super().clean() or {}
        self.clean_price_against_live_sale()
        self.clean_price_scope_answer()
        # The class's own instructors post the cutoff and the minimum together (#1827).
        if "registration_cutoff_hours" in self.fields:
            self.clean_registration_cutoff()
            self.clean_minimum_signups_rules(
                capacity=data["capacity"] if "capacity" in data else None,
                # A box that failed its own bounds is absent and carries its error; it is not the switch off.
                cutoff_on="registration_cutoff_hours" not in data or data["registration_cutoff_hours"] is not None,
                flexible=False,
            )
        starts_on, ends_on = data.get("flexible_starts_on"), data.get("flexible_ends_on")
        if starts_on is not None and ends_on is not None and ends_on < starts_on:
            self.add_error("flexible_ends_on", FLEXIBLE_WINDOW_ORDER_MESSAGE)
        self.clean_guild_teachers()
        self.clean_price_options_rules()
        return data

    def save(self, commit: bool = True) -> ClassOffering:
        offering = super().save(commit=False)
        self.apply_hero_crop_to_instance(offering)
        if commit:
            offering.save()
            self.save_m2m()
            self.save_instructors(offering)
            self.save_search_text(offering)
        return offering


class ClassCancelForm(forms.Form):
    """The Cancel class modal: one required reason, emailed to everyone registered."""

    reason = forms.CharField(
        max_length=300,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 3, "placeholder": "The instructor is unwell and we could not find a date."}
        ),
        label="Reason",
        help_text="Your reason is emailed to everyone registered.",
    )
    refund_paid = forms.BooleanField(
        required=False,
        initial=True,
        label="Refund all paid students",
        help_text="Each gets back what they paid. Refunds can take 5 to 10 days to show on their card.",
    )

    def clean_reason(self) -> str:
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise ValidationError("Please tell people why.")
        return reason


class ClassShareAccessForm(forms.Form):
    """The class preview banner's Access select (#1433): Private, or Anyone with the link."""

    PRIVATE = "private"
    LINK = "link"

    access = forms.ChoiceField(
        choices=[(PRIVATE, "Private (you and admins)"), (LINK, "Anyone with the link")],
        label="Access",
        help_text="Private: only you and admins see the preview. Anyone with the link: no login needed.",
    )

    def anyone_with_link(self) -> bool:
        """Whether the valid form chose Anyone with the link; call only after ``is_valid()``."""
        return self.cleaned_data["access"] == self.LINK


class ClassReviewDecisionForm(forms.Form):
    """Reviewer's decision form on the tokenized review page.

    Notes are required when the decision is changes_requested or denied so
    the instructor gets actionable feedback. They're optional on approve.
    """

    decision = forms.ChoiceField(
        choices=[
            ("approved", "Approve"),
            ("changes_requested", "Ask for changes"),
            ("denied", "Decline"),
        ],
        widget=forms.RadioSelect,
        label="Decision",
    )
    notes = forms.CharField(
        widget=forms.Textarea(
            attrs={"rows": 4, "placeholder": "Optional when you approve. Required when you ask for changes or decline."}
        ),
        required=False,
        label="Notes for the instructor",
        help_text="Optional when you approve. Required when you ask for changes or decline, "
        "so the instructor knows what to work on.",
    )

    def __init__(self, *args: Any, decisions: Sequence[str] | None = None, **kwargs: Any) -> None:
        """Offer only ``decisions`` when given: a guildless class's review narrows them (#1804,
        :meth:`ClassApproval.guildless_decisions_for`). ``None`` leaves the form as it always was."""
        super().__init__(*args, **kwargs)
        if decisions is not None:
            decision_field = cast(forms.ChoiceField, self.fields["decision"])
            offered = cast(list[tuple[str, str]], decision_field.choices)
            decision_field.choices = [c for c in offered if c[0] in decisions]

    def clean(self) -> dict:
        data = super().clean() or {}
        decision = data.get("decision")
        notes = (data.get("notes") or "").strip()
        if decision in ("changes_requested", "denied") and not notes:
            self.add_error("notes", "Please leave a note so the instructor knows what to change.")
        return data


class ClassGuildMoveForm(forms.Form):
    """The review page's Guild dropdown: which guild a pending class belongs to (#1804).

    Its options are :meth:`ClassOffering.guild_move_options` for the viewer, the class's own
    guild selected; ``NO_GUILD`` is offered to admins and Class Approvers only.
    """

    NO_GUILD = "none"

    guild = forms.ChoiceField(
        choices=[],
        label="Guild",
        help_text="The guild this class belongs to. Moving it asks that guild's lead to review it.",
    )

    def __init__(self, *args: Any, offering: ClassOffering, options: GuildMoveOptions, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.guilds_by_value = {str(guild.pk): guild for guild in options.guilds}
        choices = [(value, guild.name) for value, guild in self.guilds_by_value.items()]
        if options.allows_no_guild:
            choices.append((self.NO_GUILD, "No guild"))
        field = cast(forms.ChoiceField, self.fields["guild"])
        field.choices = choices
        field.initial = str(offering.category.guild_id) if offering.category.guild_id else self.NO_GUILD

    def chosen_guild(self) -> Guild | None:
        """The guild picked, or None for No guild. Call after ``is_valid()``."""
        value = self.cleaned_data["guild"]
        return None if value == self.NO_GUILD else self.guilds_by_value[value]


#: A code with no discount, refused by :class:`DiscountCodeForm`.
NO_DISCOUNT_MESSAGE = "Set either a percent OR a fixed-cents discount."
#: A code with a percent and a dollar amount, refused by :class:`DiscountCodeForm`: checkout reads only the percent.
BOTH_DISCOUNTS_MESSAGE = "Pick a percent or a dollar amount off, not both."


class DiscountCodeForm(forms.ModelForm):
    discount_fixed_cents = CentsAsDollarsField(
        required=False,
        label="Fixed discount ($)",
        help_text="Flat dollar amount off, e.g. 20.00 for $20 off.",
    )

    class Meta:
        model = DiscountCode
        fields = [
            "code",
            "description",
            "discount_pct",
            "discount_fixed_cents",
            "valid_from",
            "valid_until",
            "max_uses",
            "is_active",
            "members_only",
        ]
        labels = {
            "members_only": "Members only",
        }
        help_texts = {
            "max_uses": "Leaving the 'uses' field blank indicates unlimited uses.",
            "members_only": "Only signed in members with an active membership can use it.",
        }
        widgets: dict[str, forms.Widget] = {
            "code": forms.TextInput(
                attrs={
                    "style": "text-transform:uppercase;",
                    "oninput": "this.value = this.value.toUpperCase()",
                }
            ),
        }

    def __init__(
        self,
        *args,
        scoped_to: ClassOffering | None = None,
        created_by=None,
        offers_members_only: bool = False,
        **kwargs,
    ) -> None:
        """Optionally bind this code to a single class and an audit user.

        Passing ``scoped_to`` makes a class-scoped code: registrations for any
        other class won't honor it. Passing ``created_by`` records who made it
        (and lets that member manage their own codes). Every new code starts unapproved regardless
        of who creates it. The Members only switch (#1072) is the admin's: it is
        offered only with ``offers_members_only``, and left off the form a code
        keeps whatever it already has.
        """
        super().__init__(*args, **kwargs)
        if not offers_members_only:
            # A subclass that never lists the field has nothing to drop.
            self.fields.pop("members_only", None)
        self._scoped_to = scoped_to
        self._created_by = created_by

    def clean_discount_pct(self) -> int | None:
        """A percent is 1 to 100: zero takes nothing off and more than 100 is not a price.

        Every code's rule, the admin's (and the API's, #1796) as well as an instructor's: over 100 would
        take a price below nothing, and a zero percent is read before a dollar amount, so it would hide one.
        """
        pct = self.cleaned_data["discount_pct"]
        if pct is not None and not 1 <= pct <= 100:
            raise forms.ValidationError("Percent off must be from 1 to 100.")
        return pct

    def clean_code(self) -> str:
        """Uppercase the code and refuse one already taken, in any case (#1184).

        The model uppercases on save, so without this a lowercase spelling of a taken code
        passed the form's own uniqueness check and failed at the database.
        """
        code = self.cleaned_data["code"].strip().upper()
        if DiscountCode.objects.filter(code=code).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("That code is already taken. Pick another.")
        return code

    def clean(self) -> dict:
        """One discount: a percent or a dollar amount, never neither and never both.

        Both was refused only for instructors until #1796: ``DiscountCode.apply_to`` reads the percent
        first, so a dollar amount saved beside it was silently ignored at checkout.
        """
        data = super().clean() or {}
        if not data.get("discount_pct") and not data.get("discount_fixed_cents"):
            raise forms.ValidationError(NO_DISCOUNT_MESSAGE)
        if data.get("discount_pct") and data.get("discount_fixed_cents"):
            raise forms.ValidationError(BOTH_DISCOUNTS_MESSAGE)
        return data

    def save(self, commit: bool = True) -> DiscountCode:
        code = super().save(commit=False)
        if self._scoped_to is not None and not code.class_offering_id:
            code.class_offering = self._scoped_to
        if self._created_by is not None and not code.created_by_id:
            code.created_by = self._created_by
        if commit:
            code.save()
            self.save_m2m()
        return code


#: The Class picker's value for a code that works on every class the instructor teaches (#1184).
ALL_MY_CLASSES = "mine"

_CODE_DATE_ATTRS = {
    "type": "date",
    "class": "pl-code-form__date",
    "@click": "(() => { try { $el.showPicker() } catch (e) {} })()",
}


class InstructorDiscountCodeForm(DiscountCodeForm):
    """An instructor's own discount code, live the moment it is saved (#1184).

    The fields are the ticket's: Code, Class, Percent off or Dollar amount off, Starts, Ends
    and Uses. Class is required and offers only the classes ``teaching_member`` teaches that
    are still running, plus All my classes (the #764 instructor scope), so an instructor can
    never make a site wide code or one on someone else's class: any other value, blank
    included, is refused as an invalid choice. Members only stays the admin's and is not a
    field here, so a posted value is ignored. There is no percent cap, and a dollar amount
    may exceed the price; checkout's own floor still applies (:class:`RegistrationForm`).

    A new code is saved approved and active, and the Discount Code Administrators hear of
    it in the 8 AM digest (:meth:`DiscountCode.tell_staff_instructor_made`). An edit keeps
    the code's approval and Active switch as they are, so an admin's Active off stands; an
    edit that changes the discount, where it works or the uses limit is a digest line too
    (:meth:`DiscountCode.tell_staff_instructor_changed`). A personal code moved onto one class
    stops being the personal code, as :meth:`DiscountCode.reassign` rules.
    """

    applies_to = forms.ChoiceField(label="Class", help_text="Pick one class, or every class you teach.")

    class Meta(DiscountCodeForm.Meta):
        fields = ["code", "discount_pct", "discount_fixed_cents", "valid_from", "valid_until", "max_uses"]
        labels = {
            "code": "Code",
            "discount_pct": "Percent off",
            "valid_from": "Starts",
            "valid_until": "Ends",
            "max_uses": "Uses",
        }
        help_texts = {
            "code": "Letters and numbers, for example SPRING20.",
            "discount_pct": "From 1 to 100. Leave blank to take a dollar amount off instead.",
            "valid_from": "Leave blank to start now.",
            "valid_until": "Leave blank for no end date.",
            "max_uses": "Blank is unlimited.",
        }
        widgets: dict[str, forms.Widget] = {
            "code": forms.TextInput(
                attrs={"class": "pl-code-form__code", "oninput": "this.value = this.value.toUpperCase()"}
            ),
            "discount_pct": forms.NumberInput(attrs={"class": "pl-code-form__number", "min": 1, "max": 100}),
            "valid_from": forms.DateInput(format="%Y-%m-%d", attrs=_CODE_DATE_ATTRS),
            "valid_until": forms.DateInput(format="%Y-%m-%d", attrs=_CODE_DATE_ATTRS),
            "max_uses": forms.NumberInput(attrs={"class": "pl-code-form__number", "min": 1}),
        }

    field_order = [
        "code",
        "applies_to",
        "discount_pct",
        "discount_fixed_cents",
        "valid_from",
        "valid_until",
        "max_uses",
    ]

    def __init__(self, *args: Any, teaching_member: Member, initial_class: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, created_by=teaching_member.user, **kwargs)
        self._teaching_member = teaching_member
        fixed = self.fields["discount_fixed_cents"]
        fixed.label = "Dollar amount off"
        fixed.help_text = "For example 15.00 for $15 off. Leave blank to take a percent off instead."
        fixed.widget.attrs["class"] = "pl-code-form__number"
        current = self.instance.class_offering_id
        running = ClassOffering.objects.for_instructor(teaching_member).exclude(
            Q(status__in=[ClassOffering.Status.CANCELLED, ClassOffering.Status.ARCHIVED]) & ~Q(pk=current)
        )
        self._classes = {str(offering.pk): offering for offering in running.order_by("title")}
        choices = [("", "Pick a class"), (ALL_MY_CLASSES, "All my classes")]
        choices += [(pk, offering.title) for pk, offering in self._classes.items()]
        applies_to = cast(forms.ChoiceField, self.fields["applies_to"])
        applies_to.choices = choices
        #: The class the page was opened from (``?class=``), when the instructor teaches it.
        self.initial_offering: ClassOffering | None = self._classes.get(str(initial_class or ""))
        #: What a staff "changed" line watches (#1184): the discount, where it works and the uses limit.
        self._watched_before = self._watched(self.instance)
        if self.instance.pk is not None:
            if self.instance.instructor_id == teaching_member.pk:
                applies_to.initial = ALL_MY_CLASSES
            elif current is not None and str(current) in self._classes:
                applies_to.initial = str(current)
        elif self.initial_offering is not None:
            applies_to.initial = str(self.initial_offering.pk)

    def save(self, commit: bool = True) -> DiscountCode:
        """Aim the code where Class says, and make a new one live; ``commit=False`` is not supported.

        Raises:
            ValueError: When called with ``commit=False``; the digest line needs the saved code.
        """
        if not commit:
            raise ValueError("InstructorDiscountCodeForm saves in one step.")
        code: DiscountCode = super().save(commit=False)
        target = self.cleaned_data["applies_to"]
        if target == ALL_MY_CLASSES:
            code.class_offering, code.instructor = None, self._teaching_member
        else:
            code.class_offering, code.instructor = self._classes[target], None
        if code.is_personal and code.instructor_id is None:
            # Moved onto one class it is no longer their personal code, as reassign() rules;
            # a new personal code is made on their next visit.
            code.is_personal = False
        creating = code.pk is None
        if creating:
            code.is_approved = True
            code.is_active = True
        code.save()
        if creating:
            code.tell_staff_instructor_made(self._teaching_member)
        elif self._watched(code) != self._watched_before:
            code.tell_staff_instructor_changed(
                self._teaching_member, uses_changed=code.max_uses != self._watched_before[4]
            )
        return code

    @staticmethod
    def _watched(code: DiscountCode) -> tuple[int | None, int | None, int | None, int | None, int | None]:
        """The discount, scope and uses of ``code``: an edit changing any of these tells staff."""
        return (code.discount_pct, code.discount_fixed_cents, code.class_offering_id, code.instructor_id, code.max_uses)


def _reassign_class_label(offering: ClassOffering, current_pk: int | None) -> str:
    """One Re-assign class option (#818): title, then dates, then status, so two runs of one title differ.

    Reads the prefetched ``sessions`` (:meth:`ClassOfferingQuerySet.discount_code_targets`), so a
    long list costs no query per option. Dates are the next session still to come, else the first.
    """
    parts = [offering.title]
    if offering.is_flexible:
        parts.append("Flexible")
    else:
        sessions = sorted(offering.sessions.all(), key=lambda session: session.starts_at)
        now = timezone.now()
        upcoming = [session for session in sessions if session.starts_at >= now]
        if not sessions:
            parts.append("No dates yet")
        elif not upcoming:
            # Only the kept current class can be all in the past; say so rather than show an old date as next.
            parts.append(f"Ended {timezone.localtime(sessions[-1].starts_at).strftime('%a %b %-d')}")
        else:
            first = timezone.localtime(upcoming[0].starts_at).strftime("%a %b %-d")
            more = len(upcoming) - 1
            parts.append(f"{first} (and {more} more date{'s' if more != 1 else ''})" if more else first)
    if offering.status != ClassOffering.Status.PUBLISHED:
        parts.append(offering.get_status_display())
    label = " · ".join(parts)
    return f"{label} (current)" if offering.pk == current_pk else label


class _NamedOptionSelect(forms.Select):
    """A picker whose options also carry the bare name in ``data-name`` (#818).

    The visible label adds dates, status and "(current)"; the modal's live sentence reads
    ``data-name`` so it names the class or instructor alone, whatever the title contains.
    """

    def create_option(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        from membership.models import Member

        option = super().create_option(*args, **kwargs)
        instance = getattr(option["value"], "instance", None)
        if isinstance(instance, ClassOffering):
            option["attrs"]["data-name"] = instance.title
        elif isinstance(instance, Member):
            option["attrs"]["data-name"] = instance.staff_label
        return option


class DiscountCodeReassignForm(forms.Form):
    """The Re-assign modal (#764): where an existing code works, and nothing else about it.

    A plain form rather than a ModelForm: the answer is a derived choice over the code's two scope
    fields and the save is one model call, :meth:`DiscountCode.reassign`. ``code`` is the code
    being moved; its current scope is the initial answer, and its current class or instructor
    stays in the picker even once the class has started or the member teaches nothing
    (:meth:`ClassOfferingQuerySet.discount_code_targets`, :meth:`ClassOfferingQuerySet.teaching_members`).
    The widgets carry the Alpine bindings the modal body reads, so the template adds none.
    """

    scope = forms.ChoiceField(
        label="Where does this code work?",
        choices=DiscountCode.Scope.choices,
        widget=forms.RadioSelect(attrs={"x-model": "scope"}),
    )
    class_offering = forms.ModelChoiceField(
        label="Class",
        queryset=ClassOffering.objects.none(),
        required=False,
        empty_label="Pick a class",
        widget=_NamedOptionSelect(attrs={"x-model": "classPk", "x-ref": "classSelect"}),
    )
    # Annotated because the queryset is only known per code (set in __init__), so the field starts empty.
    instructor: "forms.ModelChoiceField[Member]" = forms.ModelChoiceField(
        label="Instructor",
        queryset=None,
        required=False,
        empty_label="Pick an instructor",
        widget=_NamedOptionSelect(attrs={"x-model": "instructorPk", "x-ref": "instructorSelect"}),
    )

    def __init__(self, *args: Any, code: DiscountCode, **kwargs: Any) -> None:
        kwargs.setdefault(
            "initial",
            {"scope": code.scope, "class_offering": code.class_offering_id, "instructor": code.instructor_id},
        )
        super().__init__(*args, **kwargs)
        self.code = code
        classes = cast(forms.ModelChoiceField, self.fields["class_offering"])
        classes.queryset = ClassOffering.objects.discount_code_targets(keep_pk=code.class_offering_id)
        # Django's documented way to relabel one field's options; mypy reads the method as fixed.
        classes.label_from_instance = lambda offering: _reassign_class_label(offering, code.class_offering_id)  # type: ignore[method-assign, assignment]
        teachers = cast(forms.ModelChoiceField, self.fields["instructor"])
        teachers.queryset = ClassOffering.objects.teaching_members(keep_pk=code.instructor_id)
        teachers.label_from_instance = lambda member: (  # type: ignore[method-assign, assignment]
            f"{member.staff_label} (current)" if member.pk == code.instructor_id else member.staff_label
        )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        # A field that failed its own validation is absent here, hence .get: nothing to cross check.
        scope = data.get("scope")
        if scope == DiscountCode.Scope.ONE_CLASS and data.get("class_offering") is None:
            self.add_error("class_offering", "Pick the class this code should work on.")
        if scope == DiscountCode.Scope.INSTRUCTOR and data.get("instructor") is None:
            self.add_error("instructor", "Pick the instructor whose classes this code should work on.")
        # The scope decides which target is kept; the other picker's value is noise from the modal.
        if scope != DiscountCode.Scope.ONE_CLASS:
            data["class_offering"] = None
        if scope != DiscountCode.Scope.INSTRUCTOR:
            data["instructor"] = None
        return data

    def save(self) -> DiscountCode:
        """Move the code; the form is valid, so the one target the scope needs is in ``cleaned_data``."""
        self.code.reassign(
            class_offering=self.cleaned_data["class_offering"], instructor=self.cleaned_data["instructor"]
        )
        return self.code


class RegistrationQuestionForm(forms.ModelForm):
    """Admin form for creating/editing global registration questions.

    The ``choices_json`` list is presented as a Textarea where each line
    is one option. Lines are converted to/from a JSON list on clean/init.
    """

    choices_text = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
        label="Choices (one per line)",
        help_text="Only used for Single Choice questions. Enter one option per line.",
    )

    class Meta:
        model = RegistrationQuestion
        fields = [
            "prompt",
            "question_type",
            "is_required",
            "is_active",
            "sort_order",
            "mailchimp_tag",
        ]
        help_texts = {
            "mailchimp_tag": (
                "Optional. For Yes/No and Single Choice questions, the newsletter tag prefix sent to Mailchimp "
                "when someone opts in. Leave blank to auto-name it from the question."
            ),
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.choices_json:
            self.fields["choices_text"].initial = "\n".join(self.instance.choices_json)

    def clean_choices_text(self) -> list[str]:
        raw = self.cleaned_data.get("choices_text", "")
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        return lines

    def clean(self) -> dict:
        data = super().clean() or {}
        qtype = data.get("question_type")
        choices = data.get("choices_text", [])
        if qtype == RegistrationQuestion.QuestionType.SINGLE_CHOICE and not choices:
            self.add_error("choices_text", "Single choice questions need at least one option.")
        return data

    def save(self, commit: bool = True) -> RegistrationQuestion:
        question = super().save(commit=False)
        question.choices_json = self.cleaned_data.get("choices_text", [])
        if commit:
            question.save()
        return question


#: What checkout says to anyone but an Active member who types a Members only code (#1072).
MEMBERS_ONLY_REFUSAL = "This code is for members. Sign in to use it."


#: The most seats one order takes, whatever the class has left (#1671).
SEAT_CAP = 10
SEAT_PREFIX = "seat"
SEAT_ME = "me"
SEAT_OTHER = "other"
SEAT_REQUIRED = {
    "first_name": "Enter their first name.",
    "last_name": "Enter their last name.",
    "email": "Enter their email, so we can send them the class.",
}
OPTION_HAS_ROOM = "{name} still has room, so there is no waitlist for it. Sign up for it from the class page."
PLACES_OFFERED = (
    "The spots left were offered to someone on the waitlist. Try again once their time to claim has passed."
)
CLAIM_NOT_THEIRS = "This link was sent to another email. Use that one, or sign up from the class page."
SEAT_REPEATED_EMAIL = "Each seat needs a different email"
SEAT_ALREADY_SEATED = "This email already has a seat in this class"
SEAT_ON_WAITLIST = "This email is on this class's waitlist"
SEAT_OWN_EMAIL = "That is your email. Choose Me for your own seat."
SEAT_ONE_ME = "Only one person can be you."
SEAT_ROWS_REFUSED = "Check the people under Who's Coming?"


def seats_left_refusal(spots: int) -> str:
    """What the page says when the class has fewer seats left than the order asks for (#1671)."""
    return (
        f"Only {spots} seat{'' if spots == 1 else 's'} {'is' if spots == 1 else 'are'} left. Lower the number of seats."
    )


def code_uses_refusal(code: DiscountCode, left: int, seats: int) -> str:
    """Refuse a discount code with fewer uses left than the order has seats, naming the uses left (#1671, Felix)."""
    uses = f"{left} use{'' if left == 1 else 's'}"
    return f"{code.code} has {uses} left and this order has {seats} seats. Choose {left} seats or remove the code."


class SeatForm(forms.Form):
    """One person in Who's Coming? (#1671): the buyer themselves (Me), or someone they are paying for.

    Me carries nothing of its own: the buyer's name, email, questions and waiver are the form above it.
    Someone else names the person, who gets their own registration and signs their own waiver from
    their confirmation email.
    """

    kind = forms.ChoiceField(
        choices=((SEAT_ME, "Me"), (SEAT_OTHER, "Someone else")), widget=forms.HiddenInput, required=False
    )
    first_name = forms.CharField(max_length=100, required=False, label="Their first name")
    last_name = forms.CharField(max_length=100, required=False, label="Their last name")
    email = forms.EmailField(required=False, label="Their email")
    # This is a gift (#1490 part 6, now one per Someone else row): the person gets the gift email and this note.
    is_gift = forms.BooleanField(required=False, label="This is a gift")
    message = forms.CharField(
        max_length=500, required=False, label="A note for them (optional)", widget=forms.Textarea(attrs={"rows": 3})
    )

    def __init__(self, *args: Any, offers_gift: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # A gift is offered only while the Gift certificates switch is on too; otherwise a posted box is ignored.
        self.offers_gift = offers_gift

    @property
    def gifting(self) -> bool:
        """Whether this validated row is someone else's seat given as a gift."""
        return (
            self.offers_gift and self.cleaned_data.get("kind") == SEAT_OTHER and bool(self.cleaned_data.get("is_gift"))
        )

    def clean_kind(self) -> str:
        """A row posted without its kind is someone else's: the page always sends one, so only a blank row lacks it."""
        return str(self.cleaned_data["kind"] or SEAT_OTHER)

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("kind") == SEAT_OTHER:
            for name, missing in SEAT_REQUIRED.items():
                # A malformed email is already refused by its own field, so it is not refused twice.
                if not data.get(name) and name not in self.errors:
                    self.add_error(name, missing)
        return data


class BaseSeatFormSet(forms.BaseFormSet):
    """Who's Coming?: one row per seat, at most one of them Me."""

    def get_form_kwargs(self, index: int | None) -> dict[str, Any]:
        """Every posted row is a seat: a blank one is validated like any other, never skipped as unchanged.

        Each row counts toward the order's seats, so an empty one left to pass would reach the order with
        no data at all.
        """
        return {**super().get_form_kwargs(index), "empty_permitted": False}

    def clean(self) -> None:
        if any(self.errors):
            return
        if sum(1 for form in self.forms if form.cleaned_data.get("kind") == SEAT_ME) > 1:
            raise forms.ValidationError(SEAT_ONE_ME)


SeatFormSet = forms.formset_factory(
    SeatForm,
    formset=BaseSeatFormSet,
    extra=0,
    min_num=1,
    validate_min=True,
    max_num=SEAT_CAP,
    validate_max=True,
    absolute_max=SEAT_CAP,
)


class RegistrationForm(forms.ModelForm):
    """Public registration form — collects registrant + waiver signatures.

    One price engine (:meth:`_price_cents`) serves the quote on the page and the charge at
    checkout: sale price, then the code. ``member`` is the buyer, defaulting to the signed in
    ``user``'s member; it decides one thing only, whether a Members only code works (#1072) and so
    whether MEMBER10 applies itself, never the email typed and never a member price (#557). The saved row links itself to the
    Member by email. On save, creates the Registration plus signed Waiver records.
    """

    discount_code = forms.CharField(
        max_length=40,
        required=False,
        label="Discount code (optional)",
        widget=forms.TextInput(
            attrs={
                "style": "text-transform:uppercase;",
                "oninput": "this.value = this.value.toUpperCase()",
            }
        ),
    )
    liability_signature = forms.CharField(
        max_length=255,
        label="Type your full name to sign the liability waiver",
    )
    model_release_signature = forms.CharField(
        max_length=255,
        required=False,
        label="Type your full name to sign the photo release",
    )
    accepts_liability = forms.BooleanField(
        label="I have read and agree to the liability waiver above.",
    )
    accepts_model_release = forms.BooleanField(
        required=False,
        label="I have read and agree to the photo release above.",
    )
    use_credit = forms.BooleanField(required=False, initial=True, label="Use my credit")
    credit_shown_cents = forms.IntegerField(required=False, min_value=0, widget=forms.HiddenInput)
    # The gift code the page applied and what it showed coming off the code (#1490 part 4c).
    gift_code = forms.CharField(max_length=40, required=False, widget=forms.HiddenInput)
    gift_shown_cents = forms.IntegerField(required=False, min_value=0, widget=forms.HiddenInput)

    class Meta:
        model = Registration
        fields = [
            "first_name",
            "last_name",
            "pronouns",
            "email",
            "phone",
            "prior_experience",
            "looking_for",
            "wants_newsletter",
            "create_account",
        ]
        widgets = {
            "prior_experience": forms.Textarea(attrs={"rows": 3}),
            "looking_for": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "wants_newsletter": (
                "Keep me in the loop — email me about future classes, events, and what's happening at Past Lives."
            ),
            "create_account": (
                "Create a Past Lives account so you can manage your bookings — "
                "no password, we'll email you a sign-in code."
            ),
        }

    def __init__(
        self,
        *args,
        offering: ClassOffering,
        settings_obj: ClassSettings,
        member: "Member | None" = None,
        client_ip: str = "",
        is_waitlist: bool = False,
        holds_seat: bool = False,
        user: "AbstractBaseUser | AnonymousUser | None" = None,
        custom_answers_initial: dict[int, str] | None = None,
        refresh_params: Mapping[str, str] | None = None,
        resuming: Registration | None = None,
        gift_rate_key: str = "",
        claim: Registration | None = None,
        offers_seats: bool = False,
        quote_seats: int = 1,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.offering = offering
        # The unfinished signup this submission goes back to, whose held credit is the member's to spend again.
        self.resuming = resuming
        self.is_waitlist = is_waitlist
        # This email already holds a seat in this class, so the class is not sold out
        # to THEM: the row making it full is their own. Set by the register view, which
        # resolves the existing signup before it builds the form.
        self.holds_seat = holds_seat
        self._setup_price_option(claim)
        # Who's Coming? (#1671): several seats in one checkout, while the Manage Features switch is on.
        # ``quote_seats`` is the seat count a price refresh carries; a submit counts its own rows.
        self.offers_seats = offers_seats
        self._quote_seats = max(1, min(quote_seats, self.seat_cap)) if offers_seats else 1
        self.offers_seat_gifts = offers_seats and is_selling()
        self.seats = (
            SeatFormSet(
                self.data if self.is_bound else None,
                prefix=SEAT_PREFIX,
                # The page starts with one Me row. A submit carries its own rows: given this initial too, a lone
                # Me row would read as unchanged and fail the formset's minimum of one.
                initial=None if self.is_bound else [{"kind": SEAT_ME}],
                form_kwargs={"offers_gift": self.offers_seat_gifts},
            )
            if offers_seats
            else None
        )
        self.settings_obj = settings_obj
        # The buyer, who decides whether a Members only code works (#1072): the member passed in,
        # else the signed in user's own. ``user.member`` raises an AttributeError subclass when
        # the account has no member, so ``getattr`` covers that and the anonymous user alike.
        if member is None and user is not None and user.is_authenticated:
            member = getattr(user, "member", None)
        self.member = member
        # Who a gift code miss counts against: the member, else the guest's address (#1490 part 4c).
        self._gift_rate_key = str(member.pk) if member is not None else f"ip:{gift_rate_key}"
        self.client_ip = client_ip
        # The page's own query (``waitlist``, ``waitlist_token``), kept on the refresh URL so the
        # re-rendered summary is the one this page shows: a claim link keeps its seat and a
        # voluntary waitlist page keeps its no-charge form.
        self._refresh_params = dict(refresh_params or {})
        self._validated_discount: DiscountCode | None = None
        self.auto_applied_discount: DiscountCode | None = None
        if not offering.requires_model_release:
            # Hide model release fields entirely when the class doesn't need them.
            self.fields.pop("model_release_signature")
            self.fields.pop("accepts_model_release")
        # Tracks whether we *asked*. A popped field can't bind, so without this the
        # saved row would read False and be indistinguishable from a deliberate
        # untick — see save().
        self._newsletter_opt_in_suppressed = False
        if self._user_already_opted_in(user):
            # Don't re-ask a user who already opted in during a prior session.
            self.fields.pop("wants_newsletter", None)
            self._newsletter_opt_in_suppressed = True
        if user is not None and user.is_authenticated:
            # Logged-in registrants already have an account — nothing to offer.
            self.fields.pop("create_account", None)
        else:
            # Anonymous registrants: offer the account, opt-in but default ON.
            self.fields["create_account"].required = False
            if not self.is_bound:
                self.fields["create_account"].initial = True
        self._drop_money_fields_not_offered()
        # A non-stacking sale can't be combined with discount codes — drop the
        # code box entirely so the buyer is told up-front on the page, never
        # rejected after submit.
        self.sale_blocks_codes = offering.sale_is_active and not offering.sale_allow_discount_codes
        if self.sale_blocks_codes:
            self.fields.pop("discount_code", None)
        self._custom_questions = list(active_questions())
        inject_fields(self, self._custom_questions, custom_answers_initial)
        if offers_seats:
            self._wire_me_only_fields()
        self._wire_price_refresh()
        # On the first GET render, pre-fill the discount field with the best auto-apply
        # code for this class and buyer (if one exists). A price refresh carries the box as
        # it stands, blank included, and that wins, so a code taken off stays off. Skipped
        # when there is no field to prefill: a non-stacking sale, or the waitlist.
        if not self.is_bound and "discount_code" in self.fields:
            applied = self._find_auto_apply_discount()
            if applied is not None:
                self.fields["discount_code"].initial = applied.code
                self.auto_applied_discount = applied

    # --- Price options (#1842 part 2) ------------------------------------------------------------

    def _setup_price_option(self, claim: Registration | None) -> None:
        """Ask which price option, on a class that has them; a claim keeps the one picked when joining the waitlist.

        ``claim`` is the submitter's own waitlist row: its agreed price is theirs alone (:meth:`clean` refuses
        any other address).

        The page starts on the option in the link, else the one an unfinished signup holds, else the
        first that still has room.
        """
        self.claim = claim
        self.claimed_choice = PriceChoice.agreed(claim) if claim is not None and claim.option_name else None
        self.price_choices = [] if self.claimed_choice is not None else self.offering.price_choices
        if not self.price_choices:
            return
        self.fields[CHOICE_PARAM] = forms.ChoiceField(
            choices=[(choice.key, choice.name) for choice in self.price_choices],
            error_messages={
                "required": "Pick an option.",
                "invalid_choice": "That option is no longer offered. Pick another.",
            },
        )

    @cached_property
    def _spots_for_them(self) -> int | None:
        """The places this person may take: what is open, and what their own unfinished signup already holds."""
        spots = self.offering.spots_remaining
        if spots is None or self.resuming is None:
            return spots
        return spots + self.resuming.places

    def has_room_for(self, choice: PriceChoice) -> bool:
        """Whether one of ``choice`` still fits; a waitlist signup takes no place, so every option does."""
        return self.is_waitlist or self._spots_for_them is None or choice.people <= self._spots_for_them

    @property
    def choice(self) -> PriceChoice | None:
        """The option this page is for, picked or as it stands; None on a class with one price."""
        if self.claimed_choice is not None:
            return self.claimed_choice
        if not self.price_choices:
            return None
        picked = str(self[CHOICE_PARAM].value() or "")
        by_key = {choice.key: choice for choice in self.price_choices}
        if picked in by_key and (self.is_bound or self.has_room_for(by_key[picked])):
            return by_key[picked]
        if self.resuming is not None:
            held = STANDARD_KEY if self.resuming.price_option_id is None else str(self.resuming.price_option_id)
            if held in by_key:
                return by_key[held]
        return next((choice for choice in self.price_choices if self.has_room_for(choice)), self.price_choices[0])

    def option_rows(self) -> list[dict[str, Any]]:
        """Each option as the picker draws it: whether it is the one picked and whether it still has room."""
        return [
            {"choice": option, "picked": option == self.choice, "open": self.has_room_for(option)}
            for option in self.price_choices
        ]

    @property
    def full_price_cents(self) -> int:
        """The price before any sale of what this page is for."""
        return self.offering.price_cents if self.choice is None else self.choice.price_cents

    @property
    def places_needed(self) -> int:
        """The class places this submission takes: the option's people for each seat."""
        return (1 if self.choice is None else self.choice.people) * self.seat_count

    def places_refusal(self, spots: int | None = None) -> str:
        """Why the option picked does not fit; ``spots`` when the caller has just counted them."""
        if self._places_offered:
            return PLACES_OFFERED
        left = max(0, (self.offering.spots_remaining if spots is None else spots) or 0)
        if left == 0 or self.choice is None:
            return "This class is sold out."
        only = f"Only {left} spot{pluralize(left)} {'is' if left == 1 else 'are'} left"
        if self.claimed_choice is not None:
            return f"{only} and your option needs {self.places_needed}. You keep your place on the waitlist."
        if self.seat_count > 1:
            return (
                f"{only} and this order needs {self.places_needed}. Lower the number of seats or pick another option."
            )
        return f"{only} and {self.choice.name} needs {self.places_needed}. Pick another option, or join the waitlist for it."

    def _clean_price_option(self, spots: int | None) -> None:
        """Refuse a claim's agreed price to any other address, and an option too big for the ``spots`` left.

        The waitlist is only for an option that does not fit: joining it keeps today's price until a spot opens.
        """
        if self.claim is not None and str(self.cleaned_data.get("email", "")).lower() != self.claim.email.lower():
            self.add_error("email", CLAIM_NOT_THEIRS)
        if self.holds_seat or spots is None or CHOICE_PARAM in self.errors:
            return
        if self.is_waitlist:
            option = cast(PriceChoice, self.choice)
            if option.people <= spots:
                raise forms.ValidationError(OPTION_HAS_ROOM.format(name=option.name))
            return
        if self.places_needed > spots:
            raise forms.ValidationError(self.places_refusal(spots), code=CheckoutCount.Reason.FULL)

    #: Set when the only places left were offered to other people waiting (:meth:`places_are_open`).
    _places_offered = False

    def places_are_open(self, registration: Registration | None) -> bool:
        """Whether the places this submission needs are open, read under the class row's lock (#1842).

        The lock lasts to the end of the caller's transaction, so a signup written inside it cannot share
        a place with another buyer's. ``registration`` is the row that would take them: places it already
        holds are its own, and any more must not have been offered to someone else waiting, unless it is
        claiming an offer of its own.
        """
        with transaction.atomic():
            offering = ClassOffering.objects.select_for_update().get(pk=self.offering.pk)
            spots = offering.spots_remaining
            if spots is None:
                return True
            held = registration.places if registration is not None and registration.consumes_seat else 0
            offered = 0
            if registration is not None and not registration.has_live_offer:
                offered = offering.outstanding_waitlist_claims()
        fits = self.places_needed <= spots + held
        self._places_offered = fits and self.places_needed > max(held, spots + held - offered)
        return fits and not self._places_offered

    def take_places(self, registration: Registration, *, status: str = "") -> bool:
        """Put the option picked on ``registration``, and ``status`` when given, if its places are open; saved at once.

        The row is locked first, then its class, the order the payment webhook takes them in. False too when the
        row has moved on since it was read (paid, claimed by a second click, or taken to a newer Checkout by another
        tab, whose page sells that tab's option). A smaller option offers what it frees to the waitlist. An unpaid signup's quote moves
        with its option, so staff who confirm it by hand ask for the right price.
        """
        with transaction.atomic():
            current = Registration.objects.select_for_update().get(pk=registration.pk)
            same = (current.status, current.stripe_session_id) == (registration.status, registration.stripe_session_id)
            if not same or not self.places_are_open(current):
                return False
            fields = ["status", *Registration.CHOICE_FIELDS]
            registration.take_choice(self.choice)
            if current.amount_paid_cents:
                registration.amount_paid_cents = self.compute_final_price_cents()
                fields.append("amount_paid_cents")
            registration.status = status or registration.status
            registration.save(update_fields=fields)
            registration.offer_freed_places(current)
        return True

    def _drop_money_fields_not_offered(self) -> None:
        """Drop the discount box on a waitlist signup, and Use my credit wherever there is no member's seat to pay."""
        if self.is_waitlist:
            # Waitlist signups don't transact money so the discount field is
            # noise on the form. Drop it so the registrant isn't confused.
            self.fields.pop("discount_code", None)
        if self.is_waitlist or self.member is None:
            # Credit is a signed in member's own and only pays for a seat (#1490 part 4).
            self.fields.pop("use_credit")
            self.fields.pop("credit_shown_cents")
        if self.is_waitlist or not is_selling():
            # A gift code pays for a seat, and only while the Gift certificates switch is on (#1490 part 4c).
            self.fields.pop("gift_code")
            self.fields.pop("gift_shown_cents")

    def _wire_price_refresh(self) -> None:
        """Re-fetch the price summary when the email or the code box changes.

        The quote is for those two as they stand, so each carries the same ``hx-get`` back
        to this page; the summary is swapped in and the button label out of band. A returning
        guest's saved answers ride the same refresh when the class asks questions: they can't
        pre-fill server-side until the email is known.
        """

        select_oob = "#reg-submit-text,#reg-pay-help"
        # The gift code's controls send no answers, so they never redraw the questions (#1490 part 4c).
        self.refresh_include = (
            "[name=email],[name=discount_code],[name=use_credit],[name=gift_code][form=reg-form],[name=seats]"
        )
        if self.price_choices:
            self.refresh_include += f",[name={CHOICE_PARAM}]"
        self.refresh_oob = select_oob
        if self._custom_questions:
            select_oob += ",#custom-questions-block"
        if self.order_question_fields:
            select_oob += ",#order-questions-block"
        url = self.offering.register_path
        if self._refresh_params:
            url += "?" + urlencode(self._refresh_params)
        # The gift code's toggle, Apply and Remove code refresh the same way (templates/classes/public/_gift_code.html).
        self.refresh_url = url
        # Remove Discount and Use My Discount say what the code box becomes, so they leave the box itself out
        # and redraw it with the summary (templates/classes/public/_member_discount.html).
        self.member_discount_include = self.refresh_include.replace("[name=discount_code],", "")
        # They send no answers either, so like the gift code's controls they never redraw the questions.
        self.member_discount_oob = f"{self.refresh_oob},#reg-discount-field"
        # One refresh at a time, the newest kept: an email blur and a gift code press must not swap out of order.
        self.refresh_sync = "closest .detail-body:replace"
        refresh_attrs = {
            "hx-get": url,
            "hx-trigger": "change",
            "hx-include": self.refresh_include,
            "hx-target": "#reg-price-summary",
            "hx-select": "#reg-price-summary",
            "hx-swap": "outerHTML",
            "hx-select-oob": select_oob,
            "hx-sync": self.refresh_sync,
        }
        for name in ("email", "discount_code", "use_credit"):
            if name in self.fields:
                self.fields[name].widget.attrs.update(refresh_attrs)
        if "use_credit" in self.fields:
            # The box sits in the price summary, outside the form it submits with.
            self.fields["use_credit"].widget.attrs.update(
                {"form": "reg-form", "class": "pl-credit-line__check", "aria-label": "Use my credit"}
            )

    @staticmethod
    def _user_already_opted_in(user: "AbstractBaseUser | AnonymousUser | None") -> bool:
        """True when a logged-in user has already opted into Mailchimp."""
        if user is None or not user.is_authenticated:
            return False
        profile = getattr(user, "profile", None)
        return profile is not None and profile.subscribed_to_mailchimp_at is not None

    def _find_auto_apply_discount(self) -> DiscountCode | None:
        """Pick the auto-apply code that yields the lowest final price for this class and buyer.

        The base is the price before any code, so the cheapest code is chosen against the
        price actually paid. Defers the choice to the DiscountCode manager; ``None`` when no
        qualifying auto-apply code exists, or when there is nothing to take it off.
        """
        base = self._price_cents(code=None)
        if base == 0:
            return None
        return DiscountCode.objects.best_auto_apply_for(self.offering, base, member=self.member)

    def _code_for(self, raw: str) -> DiscountCode | None:
        """The code spelled ``raw`` that this class honours, valid or not, else ``None``.

        A code works everywhere, on one class, or on every class one instructor teaches
        (:meth:`DiscountCodeQuerySet.honoured_on`); one aimed elsewhere is not recognized here.
        """
        return DiscountCode.objects.honoured_on(self.offering).filter(code=raw).first()

    def clean_discount_code(self) -> DiscountCode | None:
        raw = (self.cleaned_data.get("discount_code") or "").strip().upper()
        if not raw:
            return None
        code = self._code_for(raw)
        if code is None:
            raise forms.ValidationError("That discount code isn't recognized.")
        if not code.is_currently_valid():
            raise forms.ValidationError("That discount code isn't valid right now.")
        if not code.usable_by(self.member):
            raise forms.ValidationError(MEMBERS_ONLY_REFUSAL)
        self._validated_discount = code
        return code

    def clean(self) -> dict:
        data = super().clean() or {}
        # None is a flexible class: no seat cap, so it is never sold out (#545).
        spots = self.offering.spots_remaining
        if not self.is_waitlist and not self.holds_seat and spots is not None and spots <= 0:
            raise forms.ValidationError("This class is sold out.", code=CheckoutCount.Reason.FULL)
        if self.choice is not None:
            self._clean_price_option(spots)
        if self.seats is not None:
            if not self.seats.is_valid():
                raise forms.ValidationError(SEAT_ROWS_REFUSED, code=CheckoutCount.Reason.GUEST)
            if self.is_group_order:
                self._clean_group_order()
        # The buyer signs the photo release only for their own seat (#1671).
        if self.offering.requires_model_release and self.has_me and not data.get("accepts_model_release"):
            self.add_error("accepts_model_release", "Photo release acceptance is required for this class.")
        if not self.is_waitlist:
            # Stripe rejects USD charges under $0.50. Either drop to 0 (free) or be at/above the minimum.
            final_price = self.compute_final_price_cents() * self.seat_count
            if 0 < final_price < STRIPE_MIN_CHARGE_CENTS:
                raise forms.ValidationError(
                    "The total comes out to less than $0.50, which we can't charge online. "
                    "Please remove any discount code, or contact the studio if this looks wrong."
                )
            spend = self.credit_spend()
            if spend.member_cents != self.credit_shown or spend.code_cents != self.gift_shown:
                # A balance moved since the page was drawn (another tab spent the code or the credit).
                raise forms.ValidationError(str(CreditChangedError()), code=CheckoutCount.Reason.CHANGED)
        return data

    # --- Who's Coming? (#1671) -------------------------------------------------------------------

    @cached_property
    def seat_cap(self) -> int:
        """The most seats this page offers: the seats left, at most :data:`SEAT_CAP`; a class with no cap offers 10."""
        spots = self.offering.spots_remaining
        people = 1 if self.choice is None else self.choice.people
        return SEAT_CAP if spots is None else max(1, min(SEAT_CAP, spots // people))

    @cached_property
    def _posted_seat_total(self) -> int:
        """How many Who's Coming? rows the submit carried, read before validation; 0 when it carried none."""
        try:
            total = int(self.data.get(f"{SEAT_PREFIX}-TOTAL_FORMS", 0))
        except (TypeError, ValueError):
            return 0
        return max(0, min(total, SEAT_CAP))

    @cached_property
    def has_me(self) -> bool:
        """Whether one of the seats is the buyer's own: the page starts with one, and a submit says so in its rows.

        Read before validation, because it decides whether the buyer's waiver and questions are asked at all.
        """
        if self.seats is None or not self.is_bound:
            return True
        return any(self.data.get(f"{SEAT_PREFIX}-{index}-kind") == SEAT_ME for index in range(self._posted_seat_total))

    @property
    def seat_count(self) -> int:
        """The seats this page prices: the rows a submit carried, else the count a price refresh carried, else 1."""
        if self.seats is None:
            return 1
        if self.is_bound:
            return max(1, self._posted_seat_total)
        return self._quote_seats

    @property
    def is_group_order(self) -> bool:
        """Whether this submit is more than the buyer's own one seat: several seats, or a seat for someone else.

        One seat that is Me is today's signup and goes through today's path, resume and all.
        """
        return self.seats is not None and (self.seat_count > 1 or not self.has_me)

    @property
    def shows_payer_line(self) -> bool:
        """Whether Register says "Paying as <name>" in place of the payer's fields: a signed in member, all known.

        The fields still post, hidden. A member missing a name, or a redraw with an error on one, gets the fields.
        """
        names = ("first_name", "last_name", "email")
        return (
            self.seats is not None
            and self.member is not None
            and all(str(self[name].value() or "").strip() for name in names)
            and not any(name in self.errors for name in names)
        )

    def _wire_me_only_fields(self) -> None:
        """Ask the buyer's waiver and required questions only while a seat is Me: the page hides them otherwise.

        ``hasMe`` is the Who's Coming? component's (``templates/classes/public/_seats.html``), so a hidden
        field never blocks the browser's submit; a submit with no Me row does not require them either.
        "How did you hear about us?" is not among them: it is the order's, asked of every buyer, so a gift
        with no Me row is asked it too (registrations #684 and #688 never were).
        """
        names: list[str] = [name for name in ("liability_signature", "accepts_liability") if name in self.fields]
        names += [f"custom_q_{q.pk}" for q in self._attendee_questions if self.fields[f"custom_q_{q.pk}"].required]
        for name in names:
            self.fields[name].widget.attrs["x-bind:required"] = "hasMe"
            if self.is_bound and not self.has_me:
                self.fields[name].required = False

    def seats_state(self) -> dict[str, Any]:
        """Who's Coming? as the page renders it, for the component to start from: rows as typed, with their errors."""
        seats = cast("BaseSeatFormSet", self.seats)
        rows = []
        for seat in seats.forms:
            rows.append(
                {
                    # A bound row posted without its kind was read as someone else's; the page starts with Me.
                    "kind": str(seat["kind"].value() or (SEAT_OTHER if self.is_bound else SEAT_ME)),
                    **{name: str(seat[name].value() or "") for name in (*SEAT_REQUIRED, "message")},
                    "gift": self.offers_seat_gifts and bool(seat["is_gift"].value()),
                    "errors": {
                        name: [str(error) for error in seat.errors.get(name, [])]
                        for name in (*SEAT_REQUIRED, "message")
                    }
                    if self.is_bound
                    else {},
                }
            )
        spots = self.offering.spots_remaining
        return {
            "rows": rows,
            "cap": self.seat_cap,
            "spots": spots,
            "people": 1 if self.choice is None else self.choice.people,
            "gifts": self.offers_seat_gifts,
            "rowErrors": [str(error) for error in seats.non_form_errors()] if self.is_bound else [],
        }

    def _clean_group_order(self) -> None:
        """Refuse what an order of several seats cannot take: too few seats left, a repeated or seated email, a short code."""
        seats = cast("BaseSeatFormSet", self.seats)
        count = self.seat_count
        spots = self.offering.spots_remaining
        if self.choice is None and spots is not None and count > spots:
            raise forms.ValidationError(seats_left_refusal(max(spots, 0)), code=CheckoutCount.Reason.FULL)
        payer_email = str(self.cleaned_data.get("email") or "").lower()
        seen: set[str] = set()
        refused = False
        for seat in seats.forms:
            is_me = seat.cleaned_data["kind"] == SEAT_ME
            email = payer_email if is_me else str(seat.cleaned_data["email"]).lower()
            if not email:
                continue  # the buyer's own blank email is already refused by its field
            problem = self._seat_email_problem(email, is_me=is_me, payer_email=payer_email, seen=seen)
            seen.add(email)
            if problem and is_me:
                self.add_error("email", problem)
            elif problem:
                seat.add_error("email", problem)
                refused = True
        self._clean_code_uses(count)
        if refused:
            raise forms.ValidationError(SEAT_ROWS_REFUSED, code=CheckoutCount.Reason.GUEST)

    def _seat_email_problem(self, email: str, *, is_me: bool, payer_email: str, seen: set[str]) -> str:
        """Why one seat's email cannot take a seat in this order, or "" when it can."""
        if not is_me and email == payer_email and not self.has_me:
            return SEAT_OWN_EMAIL
        if email in seen:
            return SEAT_REPEATED_EMAIL
        live = self.offering.live_registration_for_email(email)
        if live is None:
            return ""
        return SEAT_ALREADY_SEATED if live.consumes_seat else SEAT_ON_WAITLIST

    def _clean_code_uses(self, count: int) -> None:
        """Refuse a discount code with fewer uses left than the order's seats, naming the uses left (Felix, Q1)."""
        code = self._validated_discount
        if code is None or code.max_uses is None:
            return
        left = max(0, code.max_uses - code.use_count)
        if count > left:
            self.add_error("discount_code", code_uses_refusal(code, left, count))

    def save_group_order(self, *, stamp: Callable[[Registration], None]) -> list[Registration]:
        """Write every seat of a validated group order, in the order the rows were typed, each PENDING (#1671).

        Me is this form's own row, saved as one seat always is, with the buyer's waiver and answers. Someone
        else is a row of their own, with the buyer on a :class:`RegistrationGift` as its payer, a gift when
        the row's box was ticked and a group seat otherwise: no waiver, which they sign themselves, and of
        the answers only the order's ("How did you hear about us?"); the rest they give themselves. Each row is saved on its own, so its seat change queues the
        Eventbrite quantity push once. ``stamp`` copies how this visit came here onto each unsaved row. Call
        inside a transaction.
        """
        order_ids = {q.pk for q in self._order_questions}
        order_answers = {qid: text for qid, text in self.custom_answers().items() if qid in order_ids}
        rows = []
        for seat in cast("BaseSeatFormSet", self.seats).forms:
            if seat.cleaned_data["kind"] == SEAT_ME:
                stamp(self.instance)
                rows.append(self.save())
                continue
            registration = Registration(
                class_offering=self.offering,
                first_name=seat.cleaned_data["first_name"],
                last_name=seat.cleaned_data["last_name"],
                email=seat.cleaned_data["email"],
                discount_code=self.validated_discount,
                amount_paid_cents=0,
            )
            if self.choice is not None:
                registration.take_choice(self.choice)
            stamp(registration)
            registration.save()
            gifting = cast("SeatForm", seat).gifting
            RegistrationGift.objects.create(
                registration=registration,
                kind=RegistrationGift.Kind.GIFT if gifting else RegistrationGift.Kind.GROUP_SEAT,
                message=seat.cleaned_data["message"] if gifting else "",
                buyer_first_name=self.cleaned_data["first_name"],
                buyer_last_name=self.cleaned_data["last_name"],
                buyer_email=self.cleaned_data["email"],
                buyer_phone=self.cleaned_data.get("phone", ""),
                buyer_member=self.member,
            )
            RegistrationAnswer.objects.bulk_create(
                RegistrationAnswer(registration=registration, question_id=qid, answer_text=text)
                for qid, text in order_answers.items()
            )
            rows.append(registration)
        return rows

    @cached_property
    def credit_balance_cents(self) -> int:
        """The signed in member's dollar credit, 0 when this form offers none (#1490 part 4).

        Counts what the signup being resumed already holds of it: the hold goes back before it is taken again.
        """
        from billing.models import Credit

        if "use_credit" not in self.fields:
            return 0
        member = cast("Member", self.member)
        held = Credit.objects.held_for(member, self.resuming) if self.resuming is not None else 0
        return Credit.objects.dollar_balance(member) + held

    @property
    def shows_credit_line(self) -> bool:
        """Whether the page draws Use my credit: a signed in member holding dollar credit, on a seat that costs money."""
        return self.credit_balance_cents > 0 and self.quoted_price_cents() > 0

    @property
    def credit_member(self) -> Member | None:
        """Whose credit this validated submission spends: the signed in member when Use my credit is ticked."""
        if "use_credit" in self.fields and self.cleaned_data["use_credit"]:
            return self.member
        return None

    @property
    def credit_shown(self) -> int:
        """The credit the submitted page showed coming off, in cents; 0 when it showed none."""
        if "credit_shown_cents" not in self.fields:
            return 0
        # ``get``: a tampered value fails its own field and is missing here; that error already refuses the form.
        return self.cleaned_data.get("credit_shown_cents") or 0

    def credit_spend(self) -> CreditSpend:
        """How this validated submission's price is paid, read without a lock; the hold re-reads it under one."""
        balance = self.credit_balance_cents if self.credit_member is not None else 0
        return plan_spend(self.compute_final_price_cents() * self.seat_count, balance, self.gift_code_balance_cents)

    def credit_quote(self) -> CreditSpend:
        """How the price on the page is paid, as the page stands: the code first, then Use my credit as rendered."""
        ticked = "use_credit" in self.fields and bool(self["use_credit"].value())
        balance = self.credit_balance_cents if ticked else 0
        return plan_spend(self.quoted_total_cents(), balance, self.gift_code_balance_cents)

    def quoted_total_cents(self) -> int:
        """The order's quote: the price a seat times the seats on the page (#1671); one seat is the price."""
        return self.quoted_price_cents() * self.seat_count

    @property
    def offers_gift_code(self) -> bool:
        """Whether the page draws Have a gift code?: the switch is on and the seat costs money (#1490 part 4c)."""
        return "gift_code" in self.fields and self.quoted_price_cents() > 0

    @property
    def shows_bill(self) -> bool:
        """Whether the price summary is the itemized bill: there is member credit or a gift code to take off."""
        return self.shows_credit_line or self.offers_gift_code

    @cached_property
    def _gift_lookup(self) -> tuple[GiftCertificate | None, str]:
        """The certificate the page's gift code names, or why there is none; one lookup, so one counted miss, per request."""
        if "gift_code" not in self.fields:
            return None, ""
        typed = str(self["gift_code"].value() or "").strip()
        if not typed:
            return None, ""
        try:
            return lookup_code(self._gift_rate_key, typed), ""
        except GiftCodeTriesExceededError as refusal:
            return None, str(refusal)
        except GiftCodeNotFoundError:
            return None, CHECKOUT_MISS_MESSAGE

    @cached_property
    def gift_code_balance_cents(self) -> int:
        """What the applied code holds for this signup, 0 with none: counting what the signup being resumed holds of it."""
        from billing.models import Credit

        certificate = self._gift_lookup[0]
        if certificate is None:
            return 0
        held = Credit.objects.code_held_for(certificate, self.resuming) if self.resuming is not None else 0
        return Credit.objects.code_balance(certificate) + held

    @property
    def gift_certificate(self) -> GiftCertificate | None:
        """The applied code's certificate while it still holds something to spend."""
        return self._gift_lookup[0] if self.gift_code_balance_cents > 0 else None

    @property
    def gift_code_error(self) -> str:
        """What the code field says under it: one message for any code that does not pay, a used up one included."""
        certificate, error = self._gift_lookup
        return CHECKOUT_MISS_MESSAGE if certificate is not None and self.gift_certificate is None else error

    @property
    def gift_shown(self) -> int:
        """The code's part the submitted page showed coming off, in cents; 0 when it showed none."""
        if "gift_shown_cents" not in self.fields:
            return 0
        # ``get``: a tampered value fails its own field and is missing here; that error already refuses the form.
        return self.cleaned_data.get("gift_shown_cents") or 0

    @property
    def validated_discount(self) -> DiscountCode | None:
        """The code this submission validated, if any.

        Public because the row is not always written by :meth:`save`: a signup resumed
        onto an existing registration re-stamps the code whose price it is charging.
        """
        return self._validated_discount

    def _price_cents(self, *, code: DiscountCode | None) -> int:
        """The one price engine: sale first, the code last, floor at zero.

        The quote on the page and the charge at checkout both come through here, so the
        number a registrant reads is the number Stripe is handed.
        """
        # The option picked when the class has them (#1842); each is price_cents when no sale runs.
        price = self.offering.sale_price_cents if self.choice is None else self.choice.sale_price_cents
        if code is not None and not self.sale_blocks_codes:  # coupon last, unless the sale blocks it
            price = code.apply_to(price)
        return max(0, price)

    def compute_final_price_cents(self) -> int:
        """What this validated submission is charged."""
        return self._price_cents(code=self._validated_discount)

    def _code_as_shown(self) -> DiscountCode | None:
        """The code box as the page renders it, looked up leniently: blank or unusable quotes no code."""
        if "discount_code" not in self.fields:
            return None
        raw = str(self["discount_code"].value() or "").strip().upper()
        code = self._code_for(raw) if raw else None
        if code is None or not code.is_currently_valid() or not code.usable_by(self.member):
            return None
        return code

    def quoted_price_cents(self) -> int:
        """The number on the summary and the button: what this page, as it stands, would charge.

        Reads the code box as it renders (the POST when bound, else the initial, which on
        first render is the auto-applied code). Never raises: a blank or unrecognised code
        quotes no code, which is what a submit with it would charge.
        """
        return self._price_cents(code=self._code_as_shown())

    def undiscounted_total_cents(self) -> int:
        """The order's quote with no code on it: what the buyer pays once the member discount is off."""
        return self._price_cents(code=None) * self.seat_count

    @cached_property
    def member_discount(self) -> DiscountCode | None:
        """The Members only code this page applies by itself, while it is on: the page says so and offers to remove it."""
        code = self._code_as_shown()
        if code is None or not (code.members_only and code.auto_apply):
            return None
        return code if self.quoted_total_cents() < self.undiscounted_total_cents() else None

    @property
    def member_discount_savings_cents(self) -> int:
        """What :attr:`member_discount` takes off the order."""
        return self.undiscounted_total_cents() - self.quoted_total_cents()

    @cached_property
    def removed_member_discount(self) -> DiscountCode | None:
        """The Members only code this buyer took off: the code box is there and empty, so the page offers it back."""
        if "discount_code" not in self.fields or str(self["discount_code"].value() or "").strip():
            return None
        code = self._find_auto_apply_discount()
        return code if code is not None and code.members_only else None

    def save(self, commit: bool = True) -> Registration:
        registration: Registration = super().save(commit=False)
        registration.class_offering = self.offering
        registration.discount_code = self.validated_discount
        if self.choice is not None:
            registration.take_choice(self.choice)
        if self._newsletter_opt_in_suppressed:
            # We hid the checkbox because this person already opted in, so the
            # unbound field left the flag False. Record the opt-in they actually
            # have: hiding the box means "don't ask again", never "unsubscribe".
            # Downstream (subscribe_registration, the admin detail page) can then
            # read one honest field instead of re-deriving what the form decided.
            registration.wants_newsletter = True
        registration.amount_paid_cents = 0  # set on payment success or, for a $0 total, on confirm
        if self.is_waitlist:
            # Create the row already on the waitlist so Registration.save logs
            # WAITLIST_JOINED at creation time rather than REGISTRATION_CREATED.
            registration.status = Registration.Status.WAITLISTED
        if commit:
            registration.save()
            self._create_waivers(registration)
            self._create_custom_answers(registration)
        return registration

    def custom_answers(self) -> dict[int, str]:
        """Non-empty answers to the custom questions, keyed by question id.

        Exposed so the view can remember them on the registrant's profile after
        a successful save without reaching into form internals.
        """
        return collect_answers(self, self._custom_questions)

    def _create_custom_answers(self, registration: Registration) -> None:
        rows = [
            RegistrationAnswer(registration=registration, question_id=qid, answer_text=text)
            for qid, text in self.custom_answers().items()
        ]
        if rows:
            RegistrationAnswer.objects.bulk_create(rows)

    @property
    def _order_questions(self) -> list[RegistrationQuestion]:
        """The questions about the order, not the person: asked of every buyer, answered once for every seat."""
        return [q for q in self._custom_questions if asks_how_they_found_us(q.prompt)]

    @property
    def _attendee_questions(self) -> list[RegistrationQuestion]:
        """The questions about the person attending, which only they can answer: the buyer's, on a Me seat."""
        return [q for q in self._custom_questions if not asks_how_they_found_us(q.prompt)]

    @property
    def custom_question_fields(self):
        """Iterable of bound BoundField objects for the dynamic custom questions.

        Lets templates render the custom questions as their own fieldset
        without iterating the entire form. With Who's Coming? on, these are the Me seat's alone and
        :attr:`order_question_fields` are drawn apart, outside the Me-only block.
        """
        questions = self._custom_questions if self.seats is None else self._attendee_questions
        return [self[f"custom_q_{q.pk}"] for q in questions]

    @property
    def order_question_fields(self) -> list[forms.BoundField]:
        """With Who's Coming? on, the questions every buyer answers whoever the seats are for; else none."""
        return [] if self.seats is None else [self[f"custom_q_{q.pk}"] for q in self._order_questions]

    def _create_waivers(self, registration: Registration) -> None:
        """The buyer's own signatures, on their own seat: nobody signs for anyone else (#1671)."""
        create_waivers(
            registration,
            settings_obj=self.settings_obj,
            cleaned_data=self.cleaned_data,
            client_ip=self.client_ip,
        )


class CheckoutCountForm(forms.Form):
    """What the register page reports about a visit (#1937): the part reached, and what the browser refused.

    The payment page and Signed up are the server's own to count, so neither is accepted here.
    """

    part = forms.ChoiceField(
        choices=[(part.value, part.label) for part in checkout_visits.BROWSER_PARTS],
        help_text="The part of the form the visitor used.",
    )
    reason = forms.MultipleChoiceField(
        choices=CheckoutCount.Reason.choices,
        required=False,
        help_text="Why the browser refused Next, with the part Pressed Next only.",
    )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("reason") and data.get("part") != CheckoutCount.Part.NEXT:
            raise forms.ValidationError("A reason comes with Pressed Next only.")
        return data


def create_waivers(
    registration: Registration,
    *,
    settings_obj: ClassSettings,
    cleaned_data: dict[str, Any],
    client_ip: str,
    signed_for: str = "",
) -> None:
    """Record the signed liability waiver, and the photo release when the class asks for one.

    The one place a Waiver row is written, so the site's registration form and the
    Eventbrite finish page (#652) record a signature identically: the text as shown, the
    typed name and the signer's IP. ``signed_for`` names the person taking the class when
    someone else signed for them: a gift's buyer did, until #1671, and a Restore copies it.
    """
    Waiver.objects.create(
        registration=registration,
        kind=Waiver.Kind.LIABILITY,
        waiver_text=settings_obj.liability_waiver_text,
        signature_text=cleaned_data["liability_signature"],
        signed_for=signed_for,
        ip_address=client_ip or None,
    )
    if registration.class_offering.requires_model_release:
        Waiver.objects.create(
            registration=registration,
            kind=Waiver.Kind.MODEL_RELEASE,
            waiver_text=settings_obj.model_release_waiver_text,
            signature_text=cleaned_data["model_release_signature"],
            signed_for=signed_for,
            ip_address=client_ip or None,
        )


class FinishRegistrationForm(forms.Form):
    """The Eventbrite buyer's finish page: the waivers, the site's questions and an account (#652).

    Eventbrite has already taken the name, email and payment, so this asks only what its
    checkout cannot: the same signatures and questions :class:`RegistrationForm` asks, saved
    the same way. ``offers_account`` comes from ``eventbrite_offers_account``; without it the
    account box is not shown. A Gift a Class seat (#1703) has no name yet, so ``asks_name`` adds
    first and last name, saved onto the registration with the waivers.
    """

    first_name = forms.CharField(max_length=100, label="First name")
    last_name = forms.CharField(max_length=100, label="Last name")
    liability_signature = forms.CharField(max_length=255, label="Type your full name to sign the liability waiver")
    accepts_liability = forms.BooleanField(label="I have read and agree to the liability waiver above.")
    model_release_signature = forms.CharField(
        max_length=255, required=False, label="Type your full name to sign the photo release"
    )
    accepts_model_release = forms.BooleanField(
        required=False, label="I have read and agree to the photo release above."
    )
    create_account = forms.BooleanField(
        required=False,
        initial=True,
        label="Create a Past Lives account so you can manage your bookings. No password, we'll email you a sign-in code.",
    )

    def __init__(
        self, *args: Any, offering: ClassOffering, offers_account: bool, asks_name: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.offering = offering
        self.asks_name = asks_name
        if not asks_name:
            self.fields.pop("first_name")
            self.fields.pop("last_name")
        if not offering.requires_model_release:
            self.fields.pop("model_release_signature")
            self.fields.pop("accepts_model_release")
        if not offers_account:
            self.fields.pop("create_account")
        self._custom_questions = list(active_questions())
        inject_fields(self, self._custom_questions)

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if self.offering.requires_model_release and not data.get("accepts_model_release"):
            self.add_error("accepts_model_release", "Photo release acceptance is required for this class.")
        return data

    @property
    def custom_question_fields(self) -> list[forms.BoundField]:
        """The question fields, for the shared questions block."""
        return [self[f"custom_q_{q.pk}"] for q in self._custom_questions]

    @property
    def wants_account(self) -> bool:
        """Whether the account box was offered and left ticked."""
        return bool(self.cleaned_data.get("create_account"))

    def save_to(self, registration: Registration, *, settings_obj: ClassSettings, client_ip: str) -> None:
        """Write the name (when asked), signatures and answers onto ``registration``, as :class:`RegistrationForm` does."""
        if self.asks_name:
            registration.first_name = self.cleaned_data["first_name"].strip()
            registration.last_name = self.cleaned_data["last_name"].strip()
            registration.save(update_fields=["first_name", "last_name"])
        create_waivers(registration, settings_obj=settings_obj, cleaned_data=self.cleaned_data, client_ip=client_ip)
        rows = [
            RegistrationAnswer(registration=registration, question_id=qid, answer_text=text)
            for qid, text in collect_answers(self, self._custom_questions).items()
        ]
        RegistrationAnswer.objects.bulk_create(rows)


class GiftClassChoiceField(forms.ModelChoiceField):
    """The Gift a Class picker: each class with its first date and the seats it has left (#1703)."""

    def __init__(self, *args: Any, names_instructors: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.names_instructors = names_instructors

    def label_from_instance(self, obj: ClassOffering) -> str:  # type: ignore[override]  # django-stubs types obj as Model
        """ "Wheel Throwing Basics · Sat, Dec 19 · 3 seats left", with the instructors after the date for an admin."""
        first = getattr(obj, "first_session_at", None)
        when = date_format(timezone.localtime(first), "D, M j") if first is not None else "Flexible dates"
        parts = [obj.title, when]
        if self.names_instructors and obj.staff_instructor_names:
            parts.append(obj.staff_instructor_names)
        if not obj.is_flexible:
            # The seats a gift may take: a seat offered to someone on the waitlist is theirs to claim.
            left = obj.capacity - obj.gift_seats_used - obj.gift_seats_claimed  # type: ignore[attr-defined]  # ClassOfferingQuerySet.giftable annotations
            parts.append(f"{left} seat{pluralize(left)} left")
        choices = obj.price_choices
        if choices:
            # A gift is the class's own price (#1842), so the picker says which seat the person gets.
            parts.append(f"{choices[0].name}, {choices[0].people_label.lower()}")
        return " · ".join(parts)


class GiftClassForm(forms.Form):
    """Gift a Class (#1703): one free seat, for one email, in one class the giver may gift.

    The picker is the gate: the giver's own classes that are open with a seat left, or every
    such class for an admin (``sees_every_class``). A POST naming any other class is refused as
    an invalid choice.
    """

    offering = GiftClassChoiceField(
        queryset=ClassOffering.objects.none(),
        names_instructors=False,
        label="Class",
        empty_label="Choose a class",
        error_messages={"invalid_choice": "Pick one of your classes with a seat open."},
    )
    email = forms.EmailField(label="Their email", max_length=254)

    def __init__(self, *args: Any, giver: Member, sees_every_class: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The rows' manager joins the member, so an admin's labels name each class's instructors with no query per class.
        classes = ClassOffering.objects.giftable().prefetch_related("instructor_rows", "price_options")
        if not sees_every_class:
            classes = classes.filter(instructors=giver)
        field = self.fields["offering"]
        assert isinstance(field, GiftClassChoiceField)
        field.queryset = classes
        field.names_instructors = sees_every_class
        self.fields["email"].widget.attrs.update({"autocomplete": "off", "placeholder": "name@example.com"})

    @property
    def has_classes(self) -> bool:
        """Whether the picker has any class to offer; the modal says so when it has none."""
        field = self.fields["offering"]
        assert isinstance(field, GiftClassChoiceField)
        return field.queryset.exists()  # type: ignore[union-attr]  # set in __init__

    def clean_email(self) -> str:
        """The address as typed, trimmed; the seat check ignores case (:meth:`ClassOffering.gift_seat`)."""
        return self.cleaned_data["email"].strip()


class ClassSettingsForm(forms.ModelForm):
    """The Waivers & Reminders page: the general class settings only.

    The Host a Class page's words moved to :class:`TeachingPageSettingsForm` and its
    own page, so this form is back to the fields the waivers page has always saved.
    """

    class Meta:
        model = ClassSettings
        fields = [
            "liability_waiver_text",
            "model_release_waiver_text",
            "reminder_hours_before",
            "confirmation_email_footer",
        ]
        widgets = {
            "liability_waiver_text": forms.Textarea(attrs={"rows": 10}),
            "model_release_waiver_text": forms.Textarea(attrs={"rows": 10}),
            "confirmation_email_footer": forms.Textarea(attrs={"rows": 3}),
        }


class TeachingPageSettingsForm(forms.ModelForm):
    """The Teaching Marketing Page: every word of the Host a Class page, plus the money split.

    The three prose sections use the rich editor (``PageContentEditorWidget``), so what an
    admin types is stored as sanitized HTML; an older Markdown value, or one typed into
    the raw textarea with no JS, passes through unchanged and still renders. The fields
    are declared in page order, which is the order the template walks them.
    """

    PERCENT_FIELDS = (
        "teach_page_split_instructor_pct",
        "teach_page_split_space_pct",
        "teach_page_split_guild_pct",
    )

    class Meta:
        model = ClassSettings
        fields = [
            "teach_page_title",
            "teach_page_lead",
            "teach_page_features",
            "teach_page_how_it_works",
            "teach_page_split_enabled",
            "teach_page_split_instructor_pct",
            "teach_page_split_space_pct",
            "teach_page_split_guild_pct",
            "teach_page_split_note",
            "teach_page_expectations",
            "teach_page_faq",
            "teach_page_cta_title",
            "teach_page_cta_line",
            "example_class",
        ]
        labels = {
            "teach_page_title": "Headline",
            "teach_page_lead": "Lead Paragraph",
            "teach_page_features": "The cards, one per line",
            "teach_page_how_it_works": "The steps",
            "teach_page_split_enabled": "Show the money section",
            "teach_page_split_instructor_pct": "You (the host)",
            "teach_page_split_space_pct": "Past Lives",
            "teach_page_split_guild_pct": "The guild",
            "teach_page_split_note": "Line under the split",
            "teach_page_expectations": "The list",
            "teach_page_faq": "The questions and their answers",
            "teach_page_cta_title": "Bottom Card Headline",
            "teach_page_cta_line": "Bottom Card Line",
            "example_class": "Example Class Page",
        }
        widgets = {
            "teach_page_lead": forms.Textarea(attrs={"rows": 4}),
            "teach_page_features": forms.Textarea(attrs={"rows": 8}),
            "teach_page_how_it_works": PageContentEditorWidget(markdown_profile="member"),
            "teach_page_split_instructor_pct": forms.NumberInput(attrs={"min": 0, "max": 100, "inputmode": "numeric"}),
            "teach_page_split_space_pct": forms.NumberInput(attrs={"min": 0, "max": 100, "inputmode": "numeric"}),
            "teach_page_split_guild_pct": forms.NumberInput(attrs={"min": 0, "max": 100, "inputmode": "numeric"}),
            "teach_page_split_note": forms.Textarea(attrs={"rows": 2}),
            "teach_page_expectations": PageContentEditorWidget(markdown_profile="member"),
            "teach_page_faq": PageContentEditorWidget(markdown_profile="member"),
            "teach_page_cta_line": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Only a published class can be the worked example: the page hides any other
        # pick, so offering drafts and archived classes here would be offering choices
        # that silently do nothing.
        example_field = self.fields["example_class"]
        assert isinstance(example_field, forms.ModelChoiceField)
        example_field.queryset = ClassOffering.objects.filter(status=ClassOffering.Status.PUBLISHED).order_by("title")
        # The model's MaxValueValidator only runs in _post_clean, after clean(); at field
        # level a share over 100 fails its own check first and stays out of cleaned_data,
        # so the sum rule never piles a second error on top of it.
        for name in self.PERCENT_FIELDS:
            self.fields[name].validators.append(MaxValueValidator(100))

    def _clean_prose(self, name: str) -> str:
        """Sanitize a rich editor save; pass Markdown (a no JS textarea) through unchanged."""
        from membership.markdown import sanitize_page_submission

        return sanitize_page_submission(self.cleaned_data[name] or "")

    def clean_teach_page_how_it_works(self) -> str:
        return self._clean_prose("teach_page_how_it_works")

    def clean_teach_page_expectations(self) -> str:
        return self._clean_prose("teach_page_expectations")

    def clean_teach_page_faq(self) -> str:
        return self._clean_prose("teach_page_faq")

    def clean(self) -> dict[str, Any]:
        """The three shares must add up to 100 while the money section is shown.

        A hidden section skips the check on purpose: an admin switching it off should
        not be blocked by stale numbers. A share that failed its own validation is
        absent from ``cleaned_data`` and already carries an error, so the sum is only
        checked when all three are present.
        """
        super().clean()
        cleaned = self.cleaned_data
        if cleaned["teach_page_split_enabled"] and all(name in cleaned for name in self.PERCENT_FIELDS):
            if sum(cleaned[name] for name in self.PERCENT_FIELDS) != 100:
                self.add_error("teach_page_split_instructor_pct", "The three shares have to add up to 100.")
        return cleaned


class InstructorResourceForm(forms.ModelForm):
    """One Instructor Resources row: a label and where it opens (the ``OrgLinkForm`` shape, no parent)."""

    class Meta:
        model = InstructorResource
        fields = ["label", "url", "sort_order"]
        labels = {"url": "URL"}
        widgets = {"sort_order": forms.HiddenInput()}

    def has_changed(self) -> bool:
        """A row added with "+ Add a link" and removed again before Save never changed anything.

        Remove drops the row from the page but TOTAL_FORMS still counts it, so Django builds
        the form with no posted keys at all. Its hidden ``sort_order`` then reads as changed
        (initial 0, nothing posted), which turns the missing row into two required errors the
        admin cannot dismiss. A new row that posted neither a label nor a URL is that row.
        """
        if self.instance._state.adding and not any(self.data.get(self.add_prefix(name)) for name in ("label", "url")):
            return False
        return super().has_changed()


class BaseInstructorResourceFormSet(forms.BaseModelFormSet):
    """The Instructor Resources editor: every row kept is numbered by its place on the page."""

    def save_in_page_order(self) -> None:
        """Save the rows, then number ``sort_order`` 0, 1, 2 down the page over the rows kept.

        ``save()`` writes only a form whose posted values changed and skips a cloned row
        left blank, so a row whose place moved (the row above it was deleted, or the rows
        were posted in a new order) is renumbered with an update of its own afterwards.
        """
        self.save()
        kept = [form.instance for form in self.forms if form not in self.deleted_forms and form.instance.pk]
        for index, resource in enumerate(kept):
            if resource.sort_order != index:
                resource.sort_order = index
                resource.save(update_fields=["sort_order"])


InstructorResourceFormSet = forms.modelformset_factory(
    InstructorResource,
    form=InstructorResourceForm,
    formset=BaseInstructorResourceFormSet,
    extra=0,
    can_delete=True,
)


class _AnyValueMultipleChoiceField(forms.MultipleChoiceField):
    """A multi-select that accepts any submitted value, leaving the judgement to the form.

    Mirrors ``hub.forms._RecipientChoiceField``. A stale or hand-crafted row id must be dropped
    quietly rather than raised as "Select a valid choice": the honest answer to a tampered POST
    is the intersection with what the sender actually owns, which the form then rules on itself.
    """

    def valid_value(self, value: str) -> bool:  # noqa: D102 - see class docstring
        return True


class RosterSelectionForm(forms.Form):
    """The ticked rows on the teaching portal's Registrations tab, on their way to the composer.

    Three things have to hold before a selection can be handed over, and each is a rejection the
    instructor can act on rather than a row quietly disappearing:

    1. The rows are this teaching member's to email. Anything else is dropped, never emailed.
    2. They all sit in ONE class — the composer scopes to a single class, so a cross-class
       selection cannot be expressed there at all.
    3. At least one is somebody the composer can actually reach
       (:attr:`Registration.can_receive_class_announcement`). A cancelled or unpaid student has
       no checkbox on the composer's roster, so handing over only those tokens would pre-check
       nothing — and an empty pre-selection means "everyone", which would arm one click to
       email the whole class. Reachable rows that were NOT ticked must never become checked.

    A selection that mixes reachable and unreachable rows goes through with the reachable ones,
    and :attr:`dropped_notice` names the rest so the instructor is told who is not going.
    """

    NOTHING_SELECTED = "Tick the students you want to email first."
    MIXED_CLASSES = "Pick students from one class at a time."
    ONLY_EMAIL_CONFIRMED = "You can only email confirmed students and people on the waitlist."
    NONE_REACHABLE = f"Those students can't be emailed from here. {ONLY_EMAIL_CONFIRMED}"

    registration_ids = _AnyValueMultipleChoiceField(required=False, label="Students")

    def __init__(self, *args: Any, teaching_member: "Member", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.teaching_member = teaching_member
        self.registrations: list[Registration] = []
        self.dropped: list[Registration] = []

    def clean(self) -> dict[str, Any]:
        cleaned: dict[str, Any] = super().clean() or {}
        # ``registration_ids`` cannot fail on its own (optional, and every value is accepted),
        # so it is always in cleaned_data by here.
        ids = [value for value in cleaned["registration_ids"] if value.isdigit()]
        selected = list(
            Registration.objects.filter(pk__in=ids, class_offering__instructors=self.teaching_member)
            .select_related("class_offering", "member__user")
            .order_by("pk")
        )
        if not selected:
            raise ValidationError(self.NOTHING_SELECTED)
        if len({registration.class_offering_id for registration in selected}) > 1:
            raise ValidationError(self.MIXED_CLASSES)

        emailable: list[Registration] = []
        dropped: list[Registration] = []
        for registration in selected:
            if registration.can_receive_class_announcement:
                emailable.append(registration)
            else:
                dropped.append(registration)
        if not emailable:
            raise ValidationError(self.NONE_REACHABLE)

        self.registrations = emailable
        self.dropped = dropped
        return cleaned

    @property
    def offering(self) -> ClassOffering:
        """The one class the selection belongs to. Only meaningful once the form has validated."""
        return self.registrations[0].class_offering

    @property
    def recipient_tokens(self) -> list[str]:
        """The composer's pre-checked recipient values for the selected students.

        Never empty for a valid form: an all-unreachable selection is rejected in
        :meth:`clean`, precisely so this cannot hand the composer nothing.
        """
        return Registration.announcement_recipient_tokens(self.registrations)

    @property
    def dropped_notice(self) -> str:
        """A heads-up naming the ticked students who are not going, or ``""`` when all are.

        Quietly dropping half a selection is the same defect as dropping all of it, just
        smaller: the instructor has to be told which rows the composer will not carry.
        """
        if not self.dropped:
            return ""
        names = ", ".join(registration.roster_name for registration in self.dropped)
        return f"Left out: {names}. {self.ONLY_EMAIL_CONFIRMED}"

    @property
    def needs_waitlist(self) -> bool:
        """True when a waitlisted student was ticked.

        The composer builds a class roster from confirmed registrants alone unless the waitlist is
        folded in, so without this those picks would quietly vanish from the checklist. Reads the
        surviving rows, not the raw selection: a dropped row must not widen the roster.
        """
        return any(r.status == Registration.Status.WAITLISTED for r in self.registrations)

    @property
    def error_message(self) -> str:
        """The one message to flash back on the Registrations tab.

        Every rejection this form makes is a whole-selection rejection raised in :meth:`clean`,
        so there is always exactly one non-field error to show.
        """
        return str(self.non_field_errors()[0])


class RegistrationRestoreForm(forms.Form):
    """The charge staff pick on a Restore when money was refunded or never paid (#1450).

    Blank when the payment stands and there is nothing to pick; the model decides whether a
    choice was needed.
    """

    charge = forms.TypedChoiceField(
        choices=[
            (Registration.RestoreCharge.PAYMENT_LINK.value, Registration.RestoreCharge.PAYMENT_LINK.label),
            (Registration.RestoreCharge.NO_CHARGE.value, Registration.RestoreCharge.NO_CHARGE.label),
        ],
        coerce=Registration.RestoreCharge,
        required=False,
        empty_value=None,
    )


class RegistrationMoveForm(forms.Form):
    """Pick a different class to reassign a registration to.

    The target queryset excludes the registration's current class, so a
    same-class move can't be selected (or POSTed) at all — no extra clean needed.
    The two audiences are deliberately asymmetric:

    - **Admins** (no ``instructor``) may pick any *published* ``upcoming()`` class,
      private ones included — parking a student in a private class is a real
      staff move, but parking one in a draft is not, because the student's class
      page would point at something that is not live. Admins may still overfill.
    - **Instructors** (``instructor=`` given) only see their own ``bookable()``
      classes — published, non-private, flexible or not yet started — so the
      moved student's class page link can never 404. A full class is rejected
      in ``clean_target`` for instructors only; admins keep the historical
      ability to overfill on purpose.

    The choices are materialized once at construction (a single query per form
    instance): Django's ``ModelChoiceIterator`` re-runs the queryset on every
    widget render, which would be an N+1 across the per-row roster modals.
    """

    target = forms.ModelChoiceField(
        queryset=ClassOffering.objects.none(),
        label="Move to class",
        empty_label="Choose a class…",
    )

    def __init__(
        self,
        *args: Any,
        current: "ClassOffering | None" = None,
        instructor: "Member | None" = None,
        moving: "Registration | None" = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._instructor = instructor
        self._moving = moving
        if instructor is not None:
            offerings = ClassOffering.objects.bookable().for_instructor(instructor)
        else:
            # Published only: private classes stay available to admins, drafts do not.
            offerings = ClassOffering.objects.upcoming().filter(status=ClassOffering.Status.PUBLISHED)
        if current is not None:
            offerings = offerings.exclude(pk=current.pk)
        offerings = offerings.order_by("title")
        field = cast(forms.ModelChoiceField, self.fields["target"])
        field.queryset = offerings  # POSTed pks still validate against the scoped queryset
        self._targets: list[ClassOffering] = list(offerings)  # the one query
        field.choices = [("", str(field.empty_label)), *((o.pk, field.label_from_instance(o)) for o in self._targets)]
        field.widget.attrs["style"] = (
            "padding:0.45rem 0.75rem; border:1px solid var(--hub-border); border-radius:6px; "
            "background:var(--hub-card-bg,#0c2236); color:var(--hub-text,#f4efdd); font-size:0.875rem;"
        )

    def clean_target(self) -> ClassOffering:
        """Instructor moves can't overfill the destination; admin moves can (see the class docstring).

        A flexible destination answers ``None`` for its spots: no cap, so never full (#545). A class
        that counts people needs a place for each person the student's signup covers (#1842).
        """
        target = cast(ClassOffering, self.cleaned_data["target"])
        spots = target.spots_remaining
        if self._instructor is None or spots is None:
            return target
        if spots <= 0:
            raise ValidationError("That class is full.")
        places = self._moving.places_in(target) if self._moving is not None else 1
        if places > spots:
            raise ValidationError(f"Their signup is for {places} people and that class has {spots} left.")
        return target

    @property
    def has_targets(self) -> bool:
        """Whether any class can be picked — drives the move modal's empty state. No query: choices are pre-materialized."""
        return bool(self._targets)

    @property
    def is_instructor_scoped(self) -> bool:
        """True when this form was built for an instructor (drives instructor-only modal copy)."""
        return self._instructor is not None

    def any_target_price_differs(self, amount_paid_cents: int) -> bool:
        """Whether any offered class's price differs from what the student paid — drives the modal's price note."""
        return any(offering.price_cents != amount_paid_cents for offering in self._targets)


class TeachWelcomeEmailForm(forms.ModelForm):
    """Edit a class's instructor-authored welcome email.

    Enabling the email requires a subject and a body, so an empty welcome email
    can never be switched on. Saving stamps ``welcome_email_updated_at``.
    """

    class Meta:
        model = ClassOffering
        fields = ["welcome_email_enabled", "welcome_email_subject", "welcome_email_body"]
        widgets = {
            "welcome_email_enabled": forms.CheckboxInput(attrs={"class": "hub-switch-input"}),
            "welcome_email_subject": forms.TextInput(
                attrs={
                    "placeholder": "Welcome to the class!",
                    "style": "width:100%; padding:0.45rem 0.75rem; border:1px solid var(--hub-border); "
                    "border-radius:6px; background:rgba(0,0,0,0.1); color:inherit; font-size:0.9rem;",
                }
            ),
            "welcome_email_body": RichTextEditorWidget(attrs={"rows": 12}),
        }
        labels = {
            "welcome_email_enabled": "Active",
            "welcome_email_subject": "Subject",
            "welcome_email_body": "Message",
        }

    def clean_welcome_email_body(self) -> str:
        return clean_rich_html(self.cleaned_data.get("welcome_email_body") or "")

    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        if cleaned.get("welcome_email_enabled"):
            if not (cleaned.get("welcome_email_subject") or "").strip():
                self.add_error("welcome_email_subject", "Add a subject before turning the welcome email on.")
            if not (cleaned.get("welcome_email_body") or "").strip():
                self.add_error("welcome_email_body", "Add a message before turning the welcome email on.")
        return cleaned

    def save(self, commit: bool = True) -> ClassOffering:
        self.instance.welcome_email_updated_at = timezone.now()
        return super().save(commit=commit)


class RefundSendBack(models.TextChoices):
    """Where the refund modal sends money back on a signup credit paid part of (#1490 part 4b)."""

    HOW_PAID = "how_paid", "How it was paid"
    CREDIT = "credit", "All as credit"


#: The one line under each Send it back choice.
REFUND_SEND_BACK_HINTS: dict[str, str] = {
    RefundSendBack.HOW_PAID: "Card back to the card, credit back to their credit.",
    RefundSendBack.CREDIT: "The whole amount goes to their credit on My Tab. Nothing goes to the card.",
}


class PaymentRefundForm(RefundShareDecisionForm):
    """Validates the refund modal — amount bounds live here, not in the view.

    ``amount`` is pre-filled with the full refundable remainder (full refund is
    the default; editing it down makes it partial). ``reason`` is an optional
    internal note stored on the ``PaymentRefund`` row — the payer never sees it.
    """

    amount = forms.DecimalField(max_digits=8, decimal_places=2)
    reason = forms.CharField(required=False, widget=forms.TextInput)

    def __init__(self, *args: Any, registration: Registration, may_choose_share: bool = True, **kwargs: Any) -> None:
        """Build the form; ``may_choose_share=False`` (an instructor without the Refunds permission) takes a sent share back unasked (#1613)."""
        self.registration = registration
        refundable = (Decimal(self.refund_cap_cents) / 100).quantize(Decimal("0.01"))
        kwargs.setdefault("initial", {})
        kwargs["initial"].setdefault("amount", refundable)
        super().__init__(*args, **kwargs)
        self.fields["amount"].label = "Amount"
        self.fields["amount"].help_text = f"Up to ${refundable:.2f}. Edit for a partial refund."
        self.fields["reason"].label = "Reason"
        self.fields["reason"].help_text = "Internal note. The payer never sees this."
        # Eventbrite refunds a whole ticket, so its form posts no amount.
        self.fields["amount"].required = not registration.is_eventbrite
        if registration.offers_all_as_credit:
            self.fields["send_back"] = forms.ChoiceField(
                choices=RefundSendBack.choices,
                initial=RefundSendBack.HOW_PAID,
                widget=forms.RadioSelect,
                label="Send it back",
            )
        self._add_share_decision(registration, may_choose_share=may_choose_share)  # #662, #1613

    def clean_amount(self) -> Decimal:
        refundable = Decimal(self.refund_cap_cents) / 100
        if self.registration.is_eventbrite:
            return refundable
        amount: Decimal = self.cleaned_data["amount"]
        if not Decimal("0.01") <= amount <= refundable:
            raise ValidationError(f"Enter an amount between $0.01 and ${refundable:.2f}.")
        return amount

    @property
    def refund_cap_cents(self) -> int:
        """The most this modal refunds: money paid by hand is left out on a signup that took payment (#1490 part 4b)."""
        registration = self.registration
        return registration.refundable_here_cents if registration.took_payment else registration.refundable_cents

    @property
    def amount_cents(self) -> int:
        """The validated refund amount in cents — what ``issue_refund`` takes."""
        return int(self.cleaned_data["amount"] * 100)

    @property
    def all_as_credit(self) -> bool:
        """True when the admin chose All as credit; a form that does not offer the choice never is."""
        return "send_back" in self.fields and self.cleaned_data["send_back"] == RefundSendBack.CREDIT
