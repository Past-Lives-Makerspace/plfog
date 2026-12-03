"""BDD specs for the CommunityEvent Django admin: the Eventbrite link only (#832 part 2a)."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.admin.sites import site

from membership.admin import CommunityEventAdmin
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
