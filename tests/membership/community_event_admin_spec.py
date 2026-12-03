"""BDD specs for the CommunityEvent Django admin: the Eventbrite link only (#832 part 2a)."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.admin.sites import site

from classes.factories import ClassOfferingFactory
from membership.admin import CommunityEventAdmin, CommunityEventAdminForm
from membership.models import CommunityEvent
from tests.membership.factories import CommunityEventFactory

pytestmark = pytest.mark.django_db


def describe_CommunityEventAdmin():
    def it_is_registered_with_only_the_eventbrite_id_editable():
        admin = site._registry[CommunityEvent]

        assert isinstance(admin, CommunityEventAdmin)
        assert "eventbrite_event_id" in admin.fields
        assert "eventbrite_event_id" not in admin.readonly_fields

    def it_never_adds_or_deletes_an_event(rf: Any):
        admin = CommunityEventAdmin(CommunityEvent, site)
        request = rf.get("/")

        assert admin.has_add_permission(request) is False
        assert admin.has_delete_permission(request, CommunityEventFactory(community=True)) is False

    def it_saves_the_eventbrite_id_and_nothing_else(rf: Any):
        event = CommunityEventFactory(community=True, title="Winter Market")
        stale = CommunityEvent.objects.get(pk=event.pk)
        CommunityEvent.objects.filter(pk=event.pk).update(discord_event_id="d-1")
        stale.eventbrite_event_id = "2004404169829"
        stale.title = "Not saved"

        CommunityEventAdmin(CommunityEvent, site).save_model(rf.post("/"), stale, form=None, change=True)

        event.refresh_from_db()
        assert (event.eventbrite_event_id, event.title, event.discord_event_id) == (
            "2004404169829",
            "Winter Market",
            "d-1",
        )


def describe_CommunityEventAdminForm():
    def _form(event: CommunityEvent, value: str) -> CommunityEventAdminForm:
        return CommunityEventAdminForm(data={"eventbrite_event_id": value}, instance=event)

    def it_saves_a_free_id_trimmed():
        event = CommunityEventFactory(community=True)
        form = _form(event, " 2004404169829 ")

        assert form.is_valid(), form.errors
        assert form.cleaned_data["eventbrite_event_id"] == "2004404169829"

    def it_accepts_a_blank_id_to_unlink():
        CommunityEventFactory(community=True, eventbrite_event_id="")
        event = CommunityEventFactory(community=True, eventbrite_event_id="ev-1")

        assert _form(event, "").is_valid()

    def it_keeps_the_events_own_id():
        event = CommunityEventFactory(community=True, eventbrite_event_id="ev-1")

        assert _form(event, "ev-1").is_valid()

    def it_refuses_an_id_another_event_uses():
        CommunityEventFactory(community=True, eventbrite_event_id="ev-1")
        form = _form(CommunityEventFactory(community=True), "ev-1")

        assert not form.is_valid()
        assert form.errors["eventbrite_event_id"] == ["Another calendar event already uses this Eventbrite event id."]

    def it_refuses_an_id_a_class_uses():
        ClassOfferingFactory(eventbrite_event_id="ev-1")
        form = _form(CommunityEventFactory(community=True), "ev-1")

        assert not form.is_valid()
        assert form.errors["eventbrite_event_id"] == ["A class already uses this Eventbrite event id."]

    def it_is_the_admins_form():
        assert CommunityEventAdmin.form is CommunityEventAdminForm
