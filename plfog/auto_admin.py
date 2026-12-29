"""
Auto-register all project models in Django admin with sensible defaults.

Import and call register_all_models() in your admin.py or AppConfig.ready():
    from plfog.auto_admin import register_all_models
    register_all_models()
"""

from django.apps import apps
from django.contrib import admin
from django.contrib.sites.models import Site
from django.db import models
from django.http import HttpRequest
from unfold.admin import ModelAdmin as UnfoldModelAdmin

# Models intentionally NOT registered in the Django admin. Guild was moved out
# of the admin in v1.6.0 — all guild editing happens on the public guild page
# at /guilds/<id>/ for authorized users (admin, or that guild's
# lead). See hub/views.py for the replacement views.
EXCLUDED_MODELS = {
    ("membership", "guild"),
    # Migration 0275's record of who held the retired Guild Officer role; only its reverse
    # reads it, so an edit here would change what a rollback restores (ADR 0004).
    ("membership", "retiredguildofficer"),
}


EXCLUDED_APPS = {
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "unfold",
    "unfold.contrib.forms",
    "allauth",
    "allauth.account",
    "django_extensions",
}


HIDDEN_MODELS = {Site}


def unregister_hidden_models():
    """Unregister third-party models we don't want visible in admin."""
    count = 0
    for model in HIDDEN_MODELS:
        if is_model_registered(model):
            admin.site.unregister(model)
            count += 1
    return count


def get_list_display_fields(model, max_fields=6):
    fields = []
    pk_field = None
    for field in model._meta.get_fields():
        if not field.concrete:
            continue
        if field.primary_key:
            pk_field = field.name
            continue
        if getattr(field, "auto_created", False):
            continue
        fields.append(field.name)
    result = []
    if pk_field:
        result.append(pk_field)
    result.extend(fields[: max_fields - len(result)])
    return tuple(result) if result else ("__str__",)


def get_search_fields(model):
    search_fields = []
    for field in model._meta.get_fields():
        if not field.concrete or getattr(field, "auto_created", False):
            continue
        if isinstance(field, (models.CharField, models.TextField)):
            if not getattr(field, "choices", None):
                search_fields.append(field.name)
    return tuple(search_fields)


def get_list_filter_fields(model):
    filter_fields = []
    for field in model._meta.get_fields():
        if not field.concrete or getattr(field, "auto_created", False) or field.primary_key:
            continue
        if getattr(field, "choices", None):
            filter_fields.append(field.name)
        elif isinstance(field, models.BooleanField):
            filter_fields.append(field.name)
        elif isinstance(field, (models.DateField, models.DateTimeField)):
            filter_fields.append(field.name)
        elif isinstance(field, models.ForeignKey):
            filter_fields.append(field.name)
    return tuple(filter_fields)


def create_model_admin(model):
    list_display = get_list_display_fields(model)
    search_fields = get_search_fields(model)
    list_filter = get_list_filter_fields(model)
    admin_attrs = {"list_display": list_display}
    if search_fields:
        admin_attrs["search_fields"] = search_fields
    if list_filter:
        admin_attrs["list_filter"] = list_filter
    return type(f"{model.__name__}AutoAdmin", (UnfoldModelAdmin,), admin_attrs)


def is_model_registered(model):
    return model in admin.site._registry


#: The app whose tables hold payments, so every model in it needs Financials (#1892), one added tomorrow included.
PAYMENTS_APP = "billing"

#: The payments app's models that hold no payment: its settings (superusers only already) and public prices.
OPEN_PAYMENTS_APP_MODELS = {("billing", "billingsettings"), ("billing", "product")}

#: Payments kept in other apps. A sale's artist rows name the sale, and a sale's own text is its amount.
PAYMENT_MODELS_ELSEWHERE = {("membership", "cubbypayment"), ("sell", "sale"), ("sell", "saleartist")}


def needs_financials(model: type[models.Model]) -> bool:
    """True when only a holder of Financials may open ``model`` in the Django admin (#1892)."""
    key = (model._meta.app_label, model._meta.model_name)
    if key[0] == PAYMENTS_APP:
        return key not in OPEN_PAYMENTS_APP_MODELS
    return key in PAYMENT_MODELS_ELSEWHERE


def _holds_financials(request: HttpRequest) -> bool:
    """:func:`membership.financials.is_holder`, read once per request: the index asks it for every model."""
    from membership import financials

    cache: dict[str, bool] = request.__dict__
    if "_holds_financials" not in cache:
        cache["_holds_financials"] = financials.is_holder(request.user)
    return cache["_holds_financials"]


class FinancialsOnlyAdmin(UnfoldModelAdmin):
    """Every permission a model admin answers, refused without Financials (#1892).

    The list, add, change, delete, history, actions, autocomplete, related popups, search and the index all ask
    these, so a direct URL answers 403 and nothing links to one. :func:`guard_payment_models` puts it in front of a
    model's own admin, whose answer still stands for a holder.
    """

    def has_module_permission(self, request: HttpRequest) -> bool:
        return _holds_financials(request) and super().has_module_permission(request)

    def has_view_permission(self, request: HttpRequest, obj: models.Model | None = None) -> bool:
        return _holds_financials(request) and super().has_view_permission(request, obj)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return _holds_financials(request) and super().has_add_permission(request)

    def has_change_permission(self, request: HttpRequest, obj: models.Model | None = None) -> bool:
        return _holds_financials(request) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: models.Model | None = None) -> bool:
        return _holds_financials(request) and super().has_delete_permission(request, obj)


def guard_payment_models() -> None:
    """Put :class:`FinancialsOnlyAdmin` on every registered model that :func:`needs_financials`, hand written or not."""
    for model, model_admin in list(admin.site._registry.items()):
        if needs_financials(model) and not isinstance(model_admin, FinancialsOnlyAdmin):
            admin_class = type(model_admin)
            guarded = type(admin_class.__name__, (FinancialsOnlyAdmin, admin_class), {"__module__": __name__})
            admin.site.unregister(model)
            admin.site.register(model, guarded)


def register_all_models():
    registered_count = 0
    skipped_count = 0
    for model in apps.get_models():
        app_config = apps.get_app_config(model._meta.app_label)
        key = (model._meta.app_label, model._meta.model_name)
        if (
            app_config.name in EXCLUDED_APPS
            or model._meta.abstract
            or is_model_registered(model)
            or key in EXCLUDED_MODELS
        ):
            skipped_count += 1
            continue
        admin.site.register(model, create_model_admin(model))
        registered_count += 1
    return registered_count, skipped_count
