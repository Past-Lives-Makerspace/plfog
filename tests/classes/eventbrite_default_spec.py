"""BDD specs: a new class starts with Eventbrite on, the buyer paying its fee (Morlock, 2026-12-05).

"Yes on by default EB, with the visitor paying ... so that we bring home the same amount." A new
class's form arrives with Submit to Eventbrite ticked (still the instructor's agreement, which they
can untick), Eventbrite's fee added on top for the buyer, and Performing & Visual Arts > Craft
chosen, the browse list every listed class so far has used. A saved class keeps what it has.
"""

from __future__ import annotations

from typing import Any

import pytest

from classes.factories import ClassOfferingFactory
from classes.forms import ClassOfferingForm, TeachClassOfferingForm
from classes.models import ClassOffering
from core.integrations.eventbrite_choices import EventbriteCategory, EventbriteSubcategory
from core.models import SiteConfiguration

pytestmark = pytest.mark.django_db


@pytest.fixture
def eventbrite_on(settings: Any) -> None:
    settings.EVENTBRITE_PRIVATE_TOKEN = "token"
    settings.EVENTBRITE_ORGANIZATION_ID = "org"
    settings.EVENTBRITE_VENUE_ID = "venue"
    settings.EVENTBRITE_ORGANIZER_ID = "organizer-1"
    config = SiteConfiguration.load()
    config.eventbrite_sync_enabled = True
    config.save(update_fields=["eventbrite_sync_enabled"])


def describe_a_new_class():
    @pytest.mark.parametrize("form_class", [TeachClassOfferingForm, ClassOfferingForm])
    def it_starts_with_eventbrite_ticked_buyer_paying_and_craft_chosen(eventbrite_on: None, form_class: Any):
        form = form_class()

        assert form["eventbrite_enabled"].value() is True
        assert form["eventbrite_fee_payer"].value() == ClassOffering.EventbriteFeePayer.BUYER
        assert form["eventbrite_category"].value() == EventbriteCategory.PERFORMING_VISUAL_ARTS
        assert form["eventbrite_subcategory"].value() == EventbriteSubcategory.CRAFT_5007


def describe_a_saved_class():
    def it_keeps_eventbrite_off_when_it_was_saved_off(eventbrite_on: None):
        offering = ClassOfferingFactory(eventbrite_enabled=False, status=ClassOffering.Status.DRAFT)

        form = TeachClassOfferingForm(instance=offering)

        assert not form["eventbrite_enabled"].value()
        assert form["eventbrite_category"].value() in ("", None)
