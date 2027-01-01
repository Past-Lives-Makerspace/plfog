"""Search finds every setting an admin changes (#1477 part 3), derived from the settings models themselves.

Each concrete field of a model in :data:`MODELS` is one setting, unless it is internal state: not editable, a
relation, a date or time stamp, or listed in :data:`NOT_INDEXED` with the reason. A setting lives where it is
edited. The portal forms that edit settings are :data:`EDITORS`, each with its page and tab; the first editor whose
form carries the field places it, and search rings the row around the field's widget (``id_<form field>``). A
field no portal form edits opens its Django admin change page, when the model admin's form shows it, and rings it
there the same way. A field edited nowhere is unplaced, which the completeness spec fails on.

The title is the portal form's label, else the field's verbose_name; the line under it is the first sentence of the
help_text (:data:`SUMMARIES` for the few that have none worth showing); the keywords are the model's plus any
synonyms in :data:`SYNONYMS`. Who may see an entry is :func:`core.search.settings_entries`'s: admins alone.

Django loads only inside the functions, and :func:`indexed_settings` is built once per process.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any

from core.guidance import PAGE_NAMES, TAB_NAMES, Guidance, _staffed_guild_pk

if TYPE_CHECKING:
    from django.db.models import Field, Model

    from membership.models import Member


def _newest_ledger_hub(member: Member) -> dict[str, Any]:
    """The newest HQ with a PL Ledger card: where the ledger's settings are edited. ``ValueError`` when none has one."""
    from hq.models import EventHub, HubCard

    slug = (
        EventHub.objects.filter(cards__kind=HubCard.Kind.LEDGER).order_by("-pk").values_list("slug", flat=True).first()
    )
    if slug is None:
        raise ValueError("No HQ has a PL Ledger")
    return {"slug": slug}


def _guild_welcome_emails_on() -> bool:
    """Guild Settings shows its Welcome Email tab only while the Manage Features switch is on."""
    from core.models import SiteConfiguration

    return SiteConfiguration.load().guild_welcome_email_enabled


def _late_cancel_fees_on() -> bool:
    """A guild's Orientations settings draw the late cancel fee only while Manage Features' late fees switch is on."""
    from core.models import SiteConfiguration

    return SiteConfiguration.load().late_cancel_fees_enabled


@dataclass(frozen=True)
class Editor:
    """A portal form that edits settings, and where it is: a page, its tab, the URL's arguments.

    ``form`` is the form's dotted path. A ModelForm edits every field it has, or only those named: ``only`` for
    fields of the same name (one tab of a form that spans several), ``fields`` as (model field, form field) pairs
    for one the form names differently or a plain form's. ``when`` hides the editor's entries while its page does not draw it.
    ``ring_widget`` is ``False`` where the form sits in a modal and the page's own control carries the key;
    ``prefix`` is the one the view renders the form with.
    """

    form: str
    url_name: str
    query: dict[str, str] | None = None
    url_kwargs: Callable[[Member], dict[str, Any]] | None = None
    only: tuple[str, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()
    model: str = ""
    when: Callable[[], bool] | None = None
    ring_widget: bool = True
    prefix: str = ""

    def widget(self, form_field: str) -> str:
        """The id the page gives the field's widget: ``id_<field>``, or ``id_<prefix>-<field>`` for a prefixed form."""
        return f"id_{self.prefix}-{form_field}" if self.prefix else f"id_{form_field}"

    def form_fields(self) -> dict[str, tuple[str, Any]]:
        """``{model field: (form field, its form field object)}`` for every field this editor edits."""
        from django.utils.module_loading import import_string

        base_fields = import_string(self.form).base_fields
        names = self.only or (() if self.fields else tuple(base_fields))
        edited = {name: (name, base_fields[name]) for name in names}
        edited.update({name: (form_field, base_fields[form_field]) for name, form_field in self.fields})
        return edited

    def model_label(self) -> str:
        """The model this editor's form edits."""
        from django.utils.module_loading import import_string

        return self.model or import_string(self.form)._meta.model._meta.label


#: The settings models and the words that find any of their settings.
MODELS: dict[str, tuple[str, ...]] = {
    "core.SiteConfiguration": ("site settings", "configuration", "setting"),
    "billing.BillingSettings": ("billing", "payments", "stripe", "setting"),
    "classes.ClassSettings": ("classes", "class settings", "setting"),
    "membership.VotingSettings": ("voting", "election", "setting"),
    "membership.GuildOrientationSettings": ("orientation", "guild", "training", "setting"),
    "tours.FacilityTourSettings": ("tours", "visits", "tour settings", "setting"),
    "social.SocialSettings": ("social media", "boost", "setting"),
    "hq.LedgerSettings": ("hq", "ledger", "bar", "drinks", "setting"),
}

#: Settings models search leaves out, and why.
NOT_MODELS: dict[str, str] = {
    "tours.TourGuideSettings": "each tour guide's own choices, on their My Hours page",
}

#: The relations that are a choice an admin makes on a settings form; :func:`is_internal` leaves every other one out.
RELATION_SETTINGS: frozenset[str] = frozenset({"core.SiteConfiguration.reservation_approver_guild"})

#: Editable fields search leaves out, and why: state the site keeps, not a choice an admin makes.
NOT_INDEXED: dict[str, str] = {
    "core.SiteConfiguration.discord_role_message_id": "the id of the message the bot posted",
    "core.SiteConfiguration.discord_role_message_extra_ids": "the ids of the messages the bot posted",
    "core.SiteConfiguration.discord_info_message_id": "the id of the message the bot posted",
    "core.SiteConfiguration.discord_leadership_directory_message_ids": "the ids of the messages the bot posted",
    "core.SiteConfiguration.discord_leadership_directory_hash": "a hash of what the bot last posted",
    "billing.BillingSettings.connect_client_id": "unused, and no form edits it",
    "billing.BillingSettings.test_connect_client_id": "unused, and no form edits it",
    "tours.FacilityTourSettings.kiosk_key": "a secret the kiosk's Rotate button replaces",
    "tours.FacilityTourSettings.cancel_cutoff_hours": "unused since #1739, and no form edits it; dropped in a follow-up",
}

_SITE_SETTINGS = "hub.forms.SiteSettingsForm"
_DRINKS = (("ipa_cents", "ipa"), ("pils_cents", "pils"), ("wine_cents", "wine"), ("na_cents", "na"))

#: Every portal form that edits settings, in the order that places a field: Site Settings' tabs come first, and its
#: General tab, a loop over the rest of the form, after the tabs that name their fields.
EDITORS: tuple[Editor, ...] = (
    Editor(
        _SITE_SETTINGS,
        "hub_admin_site_settings",
        {"tab": "brand"},
        only=(
            "org_name",
            "org_short_name",
            "org_legal_name",
            "org_logo",
            "org_primary_color",
            "org_support_email",
            "org_website_url",
            "google_play_url",
            "app_store_url",
        ),
    ),
    Editor(
        _SITE_SETTINGS,
        "hub_admin_site_settings",
        {"tab": "calendar"},
        only=(
            "sync_classes_enabled",
            "classes_calendar_color",
            "member_event_policy",
            "member_google_calendar_id",
            "public_google_calendar_id",
            "google_calendar_sync_enabled",
            "discord_events_sync_enabled",
            "eventbrite_sync_enabled",
            "discord_calendar_channel_id",
            "discord_calendar_posts_enabled",
            "discord_classes_channel_id",
            "discord_classes_posts_enabled",
        ),
    ),
    Editor(
        _SITE_SETTINGS,
        "hub_admin_site_settings",
        {"tab": "discord"},
        only=(
            "discord_general_webhook_url",
            "discord_leadership_webhook_url",
            "discord_officers_webhook_url",
            "discord_reservations_webhook_url",
            "discord_activity_webhook_url",
            "discord_server_id",
            "discord_member_role_id",
            "discord_leadership_role_id",
            "discord_guild_officers_role_id",
            "discord_guild_leads_role_id",
            "discord_tour_guides_role_id",
            "discord_instructors_role_id",
            "discord_role_message_channel_id",
            "discord_info_channel_id",
            "discord_info_links_content",
            "discord_leadership_directory_channel_id",
        ),
    ),
    Editor(_SITE_SETTINGS, "hub_admin_site_settings", {"tab": "general"}),
    Editor("hub.forms.MemberAgreementSettingsForm", "hub_admin_member_agreement"),
    Editor("hub.forms.ManageFeaturesForm", "hub_admin_features"),
    Editor("hub.forms.ManageCmsForm", "hub_admin_cms"),
    Editor("hub.forms.SlideshowSettingsForm", "hub_admin_slideshow"),
    Editor("hub.spotlight_forms.SpotlightCrawlSpeedForm", "hub_admin_spotlight"),
    Editor(
        "hub.door_code.DoorCodeForm",
        "hub_home",
        {"tab": "mine"},  # an admin's Home opens on its Admin tab, which has no door code
        fields=(("door_code", "door_code"),),
        model="core.SiteConfiguration",
        ring_widget=False,
    ),
    Editor("billing.forms.BillingSettingsForm", "billing_admin_dashboard", {"tab": "settings"}),
    Editor("billing.forms.ReconciliationSettingsForm", "billing_admin_dashboard", {"tab": "settings"}),
    Editor("billing.forms.ConnectPlatformSettingsForm", "billing_admin_dashboard", {"tab": "stripe"}),
    Editor("classes.forms.ClassSettingsForm", "classes:admin_settings"),
    Editor("classes.forms.TeachingPageSettingsForm", "classes:admin_teaching_page_settings"),
    Editor("hub.forms.VotingSettingsForm", "hub_admin_voting_settings"),
    Editor(
        "hub.forms.GuildOrientationSettingsForm",
        "hub_guild_orientations",
        url_kwargs=_staffed_guild_pk,
        only=(
            "is_enabled",
            "allow_custom_requests",
            "show_going",
            "info",
            "is_closed",
            "closed_message",
            "booking_notice_hours",
        ),
    ),
    Editor(
        "hub.forms.GuildOrientationSettingsForm",
        "hub_guild_orientations",
        url_kwargs=_staffed_guild_pk,
        fields=(("late_cancel_fee_cents", "late_cancel_fee"),),
        when=_late_cancel_fees_on,
    ),
    Editor("hub.forms.GuildThankyouEmailForm", "hub_guild_orientations", url_kwargs=_staffed_guild_pk),
    Editor(
        "hub.forms.GuildWelcomeEmailForm",
        "hub_guild_edit",
        {"tab": "welcome_email"},
        url_kwargs=_staffed_guild_pk,
        when=_guild_welcome_emails_on,
    ),
    Editor("tours.forms.FacilityTourSettingsForm", "tours:settings"),
    Editor(
        "social.forms.MonthlyBudgetForm",
        "social:settings",
        fields=(("monthly_boost_budget_cents", "monthly_budget"),),
        model="social.SocialSettings",
    ),
    Editor(
        "hq.forms.LedgerApprovalForm",
        "hq:ledger",
        url_kwargs=_newest_ledger_hub,
        fields=(("approved_cents", "approved"), ("approved_note", "approved_note")),
        model="hq.LedgerSettings",
    ),
    Editor(
        "hq.forms.DrinkPricesForm",
        "hq:ledger",
        url_kwargs=_newest_ledger_hub,
        fields=(*_DRINKS, ("last_year_bar_cents", "last_year")),
        model="hq.LedgerSettings",
        prefix="prices",
    ),
)

#: The line for a setting whose help_text is missing or written for developers.
SUMMARIES: dict[str, str] = {
    "core.SiteConfiguration.door_code": "The code members see on their home page to open the front door.",
    "hq.LedgerSettings.ipa_cents": "What the bar charges for an IPA.",
    "hq.LedgerSettings.pils_cents": "What the bar charges for a Pilsner.",
    "hq.LedgerSettings.wine_cents": "What the bar charges for wine.",
    "hq.LedgerSettings.na_cents": "What the bar charges for an N/A drink.",
    "hq.LedgerSettings.last_year_bar_cents": "What the bar sold in 2025, the figure to beat.",
}

#: Other words someone might type for one setting.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "core.SiteConfiguration.door_code": ("keypad", "lock", "entry code", "front door"),
    "core.SiteConfiguration.registration_mode": ("invite only", "sign up", "open registration"),
    "core.SiteConfiguration.reservation_approver_guild": ("rooms", "reserve a room", "approved members"),
    "core.SiteConfiguration.spotlight_crawl_speed": ("ticker", "marquee", "scroll"),
    "classes.ClassSettings.waitlist_claim_window_hours": ("waitlist", "claim", "hold a spot"),
    "membership.GuildOrientationSettings.late_cancel_fee_cents": ("cancellation", "no show", "penalty"),
    "tours.FacilityTourSettings.min_notice_hours": ("lead time", "advance notice", "minimum notice"),
    "social.SocialSettings.monthly_boost_budget_cents": ("ads", "promote", "monthly budget"),
    "hq.LedgerSettings.ipa_cents": ("drink prices", "beer"),
    "hq.LedgerSettings.pils_cents": ("drink prices", "beer"),
    "hq.LedgerSettings.wine_cents": ("drink prices",),
    "hq.LedgerSettings.na_cents": ("drink prices", "soda"),
}

#: What a switch is also called.
SWITCH_WORDS = ("switch", "turn on", "turn off", "enable", "disable")


@dataclass(frozen=True)
class Setting:
    """One indexed setting: what search shows, where it opens and what the arrival rings.

    ``guidance`` places it as a feature is placed, so the viewer's URL resolves through What's New's resolver
    cache; ``widget`` is the id of the field's widget there, ``""`` when the page's own control carries ``key``.
    ``editor`` is ``None`` for a setting only the Django admin edits.
    """

    label: str
    key: str
    title: str
    where: str
    what: str
    keywords: tuple[str, ...]
    guidance: Guidance
    widget: str
    editor: Editor | None


def setting_key(model: type[Model], field: str) -> str:
    """The setting's key in the help key grammar: ``siteconfiguration.door-code``."""
    return f"{model._meta.model_name}.{field.replace('_', '-')}"


def is_internal(field: Field[Any, Any]) -> bool:
    """State the site keeps rather than a choice: the key, not editable, a date or time stamp, or a relation
    not in :data:`RELATION_SETTINGS`."""
    from django.db import models

    if field.is_relation and f"{field.model._meta.label}.{field.name}" not in RELATION_SETTINGS:
        return True
    return field.primary_key or not field.editable or isinstance(field, models.DateField)


def _summary(label: str, *help_texts: Any) -> str:
    """The first sentence of the first help text, tags stripped; :data:`SUMMARIES` wins."""
    from django.utils.html import strip_tags

    if label in SUMMARIES:
        return SUMMARIES[label]
    text = next((" ".join(strip_tags(str(found)).split()) for found in help_texts if found), "")
    return re.split(r"(?<=[.!?])\s+(?=[A-Z])", text, maxsplit=1)[0]


def admin_fields(model: type[Model]) -> frozenset[str]:
    """The fields the model admin's change form lets an admin edit: its fieldsets, else every editable field."""
    from django.contrib import admin
    from django.contrib.admin.utils import flatten_fieldsets

    model_admin = admin.site._registry[model]  # plfog.auto_admin registers every model
    if model_admin.fieldsets:
        shown = set(flatten_fieldsets(model_admin.fieldsets))
    else:
        shown = {field.name for field in model._meta.concrete_fields if field.editable and not field.auto_created}
    return frozenset(shown - set(model_admin.readonly_fields) - set(model_admin.exclude or ()))


def _first_pk(model: type[Model]) -> Callable[[Member], dict[str, Any]]:
    """The resolver for the model's change page: its first row. ``ValueError`` while it has none."""

    def resolve(member: Member) -> dict[str, Any]:
        pk = model._default_manager.order_by("pk").values_list("pk", flat=True).first()
        if pk is None:
            raise ValueError(f"No {model._meta.label} yet")
        return {"object_id": pk}

    return resolve


def _where(url_name: str, query: dict[str, str] | None) -> str:
    """Where a portal setting lives, as a feature's ``where`` reads: "Admin Tools › Site Settings › Calendar"."""
    place = PAGE_NAMES[url_name]
    return f"{place} › {' › '.join(TAB_NAMES[value] for value in query.values())}" if query else place


@cache
def placements() -> dict[str, tuple[Editor, str, Any]]:
    """``{model field label: (editor, form field, form field object)}``: the first editor of each portal setting."""
    placed: dict[str, tuple[Editor, str, Any]] = {}
    for editor in EDITORS:
        model = editor.model_label()
        for name, (form_field, found) in editor.form_fields().items():
            placed.setdefault(f"{model}.{name}", (editor, form_field, found))
    return placed


def candidates() -> list[tuple[type[Model], Field[Any, Any]]]:
    """Every field of every settings model that is a choice someone makes, :data:`NOT_INDEXED` included."""
    from django.apps import apps

    return [
        (model, field)
        for model in map(apps.get_model, MODELS)
        for field in model._meta.concrete_fields
        if not is_internal(field)
    ]


@cache
def indexed_settings() -> tuple[Setting, ...]:
    """Every setting search lists, placed on its portal page or its Django admin change page, in model order."""
    from django.db import models
    from django.utils.text import capfirst

    found = []
    resolvers: dict[str, Callable[[Member], dict[str, Any]]] = {}
    for model, field in candidates():
        label = f"{model._meta.label}.{field.name}"
        # Left out, or edited nowhere (which the completeness spec names).
        if label in NOT_INDEXED or (label not in placements() and field.name not in admin_fields(model)):
            continue
        key = setting_key(model, field.name)
        keywords = (*MODELS[model._meta.label], *SYNONYMS.get(label, ()))
        if isinstance(field, models.BooleanField):
            keywords = (*keywords, *SWITCH_WORDS)
        if label in placements():
            editor, form_field, form_object = placements()[label]
            guidance = Guidance(
                key=key,
                title=str(form_object.label or capfirst(field.verbose_name)),
                url_name=editor.url_name,
                steps=(),
                audiences=("admins",),
                url_kwargs=editor.url_kwargs,
                query=editor.query,
            )
            where = _where(editor.url_name, editor.query)
            widget = editor.widget(form_field) if editor.ring_widget else ""
            what = _summary(label, form_object.help_text, field.help_text)
        else:
            editor = None
            resolver = resolvers.setdefault(model._meta.label, _first_pk(model))
            guidance = Guidance(
                key=key,
                title=str(capfirst(field.verbose_name)),
                url_name=f"admin:{model._meta.app_label}_{model._meta.model_name}_change",
                steps=(),
                audiences=("admins",),
                url_kwargs=resolver,
            )
            where = f"Django Admin › {str(model._meta.verbose_name).title()}"
            widget = f"id_{field.name}"
            what = _summary(label, field.help_text)
        found.append(Setting(label, key, guidance.title, where, what, keywords, guidance, widget, editor))
    return tuple(found)
