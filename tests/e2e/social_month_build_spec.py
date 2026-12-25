"""The Newsletter tab reloads itself once a build is done, in a real browser (#1865). Run with ``pytest -m e2e``."""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from membership.models import AdminCapability, Member
from social.models import MonthBuild
from tests.membership.factories import MembershipPlanFactory

EMAIL = "social-build@example.com"


@pytest.fixture
def manager(login_via_code) -> Member:
    MembershipPlanFactory()
    login_via_code(EMAIL)
    member = Member.objects.get(user=get_user_model().objects.get(username=EMAIL))
    member.guided_tours_enabled = False
    member.save(update_fields=["guided_tours_enabled"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def describe_a_build_in_the_background():
    def it_shows_building_then_reloads_with_how_it_went(page, live_server, manager, settings):
        # The database queue with no worker: the build waits until this spec ends it.
        settings.TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
        month = (timezone.localdate().replace(day=1) + datetime.timedelta(days=40)).replace(day=1)
        starts_at = timezone.make_aware(datetime.datetime(month.year, month.month, 10, 18))
        offering: Any = ClassOfferingFactory(title="Glimmerwick Torchcraft")
        ClassSessionFactory(
            class_offering=offering, starts_at=starts_at, ends_at=starts_at + datetime.timedelta(hours=2)
        )
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)

        page.goto(f"{live_server.url}{reverse('social:newsletter')}?month={month:%Y-%m}")
        page.get_by_role("button", name="Build Catalog").click()

        catalog = page.locator("[data-social-catalog]")
        expect(catalog).to_contain_text("Building now")
        expect(catalog.locator("[data-social-build]")).to_be_disabled()

        MonthBuild.objects.get(kind="catalog").finish(error="Shorten the longest class names.")

        expect(catalog).to_contain_text("The last build failed. Shorten the longest class names.", timeout=20_000)
        expect(catalog.get_by_role("button", name="Build Catalog")).to_be_enabled()
