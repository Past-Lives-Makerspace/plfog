"""Admin configuration for core app — site settings."""

from __future__ import annotations

from typing import Any

from django import forms as dj_forms
from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django_tasks_db.admin import DBTaskResultAdmin as PackageTaskResultAdmin
from django_tasks_db.models import DBTaskResult
from unfold.admin import ModelAdmin

from .models import CalendarFeed, PortalTokenCall, SiteConfiguration


class _SiteConfigurationAdminForm(dj_forms.ModelForm):
    """Custom admin form: color pickers for the calendar colors."""

    class Meta:
        model = SiteConfiguration
        fields = "__all__"
        widgets = {
            "general_calendar_color": dj_forms.TextInput(
                attrs={"type": "color", "style": "width:56px;height:36px;padding:2px;cursor:pointer;"},
            ),
            "classes_calendar_color": dj_forms.TextInput(
                attrs={"type": "color", "style": "width:56px;height:36px;padding:2px;cursor:pointer;"},
            ),
        }


@admin.register(CalendarFeed)
class CalendarFeedAdmin(ModelAdmin):
    """Direct edit access to CalendarFeed rows.

    Admins normally manage these through Site Settings → Calendar tab; this admin
    is for convenience and read-only auditing of last-fetched timestamps.
    """

    list_display = ["name", "ical_url", "color", "last_fetched_at", "sort_order"]
    readonly_fields = ["last_fetched_at"]
    search_fields = ["name"]


@admin.register(SiteConfiguration)
class SiteConfigurationAdmin(ModelAdmin):
    """Admin for the singleton SiteConfiguration model."""

    form = _SiteConfigurationAdminForm
    list_display = ["__str__", "registration_mode"]
    readonly_fields = [
        "general_calendar_last_fetched_at",
        "classes_last_synced_at",
    ]
    fieldsets = [
        (
            "Brand",
            {
                "fields": [
                    "org_name",
                    "org_short_name",
                    "org_legal_name",
                    "org_logo",
                    "org_primary_color",
                    "org_support_email",
                    "org_website_url",
                    "google_play_url",
                    "app_store_url",
                ],
                "description": "Your organization's identity. These strings and this logo appear across the member hub, the public pages, and the privacy policy.",
            },
        ),
        (
            None,
            {
                "fields": ["registration_mode"],
                "description": "Global settings that control how the site behaves. Changes take effect immediately.",
            },
        ),
        (
            "General Calendar",
            {
                "fields": [("general_calendar_color", "general_calendar_last_fetched_at")],
                "description": "General makerspace events come from the Calendar Feeds list. Every feed syncs when you save.",
            },
        ),
        (
            "Classes on the Calendar",
            {
                "fields": [
                    "sync_classes_enabled",
                    ("classes_calendar_color", "classes_last_synced_at"),
                ],
                "description": "When enabled, upcoming classes from our catalog appear on the Calendar, each linking to its class page. Events refresh automatically every morning — there's nothing to sync by hand.",
            },
        ),
        (
            "Integrations",
            {
                "fields": [
                    "mailchimp_api_key",
                    "mailchimp_list_id",
                    "google_analytics_measurement_id",
                ],
                "description": (
                    "Third-party integrations that apply site-wide. MailChimp auto-subscribes new class "
                    "registrants; Google Analytics is injected on every page of FOG, including this "
                    "admin, so staff activity is measured too."
                ),
            },
        ),
    ]

    def has_module_permission(self, request: HttpRequest) -> bool:
        """Only FOG admins (superusers) can see site settings."""
        return request.user.is_superuser

    def has_view_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return request.user.is_superuser

    def has_change_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return request.user.is_superuser

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Prevent adding if the singleton already exists."""
        return request.user.is_superuser and not SiteConfiguration.objects.exists()

    def has_delete_permission(self, request: HttpRequest, obj: object = None) -> bool:
        """Never allow deleting the singleton."""
        return False

    def save_model(self, request: HttpRequest, obj: SiteConfiguration, form: Any, change: bool) -> None:
        """Sync every ``CalendarFeed`` at once on save, when there is one to sync."""
        super().save_model(request, obj, form, change)
        from hub.calendar_service import sync_general_calendar

        if CalendarFeed.objects.exists():
            try:
                count = sync_general_calendar()
            except Exception as exc:  # noqa: BLE001
                import urllib.error

                if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                    msg = (
                        "Calendar URL saved, but got a 404 — the calendar isn't publicly accessible. "
                        "In Google Calendar settings, either enable 'Make available to public' "
                        "or use the 'Secret address in iCal format' URL instead."
                    )
                else:
                    msg = f"General calendar sync failed: {type(exc).__name__}: {exc}"
                self.message_user(request, msg, messages.WARNING)
            else:
                self.message_user(request, f"General calendar synced: {count} event(s) imported.", messages.SUCCESS)

    def changelist_view(self, request: HttpRequest, extra_context: dict | None = None) -> HttpResponse:
        """Redirect the changelist straight to the singleton edit form."""
        from django.shortcuts import redirect

        config = SiteConfiguration.load()
        return redirect(f"/admin/core/siteconfiguration/{config.pk}/change/")


# The durable task queue's results (core/tasks.py), shown in the unfold theme. The package
# registers its own read only admin; this keeps its columns, filters and permissions and
# swaps the base class (so the list looks like every other) and lets superusers delete rows.
admin.site.unregister(DBTaskResult)


@admin.register(DBTaskResult)
class DBTaskResultAdmin(PackageTaskResultAdmin, ModelAdmin):
    """Failed, pending and finished background tasks; read only, except a superuser may delete.

    Deleting is how a person clears a task they have dealt with (one that will never run, or a
    failure already handled) without waiting for ``prune_task_results``.
    """

    def has_delete_permission(self, request: HttpRequest, obj: DBTaskResult | None = None) -> bool:
        return request.user.is_superuser


@admin.register(PortalTokenCall)
class PortalTokenCallAdmin(ModelAdmin):
    """What was done in the portal with an API token (#1899). Read only for everyone."""

    list_display = ["called_at", "user", "method", "path", "view_name", "status"]
    list_filter = ["method", "status"]
    list_select_related = ["user"]
    search_fields = ["path", "view_name"]
    date_hierarchy = "called_at"

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: PortalTokenCall | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: PortalTokenCall | None = None) -> bool:
        return False
