"""End-to-end: the Council Reminders page (#1737), adding a reminder in its modal and deleting it behind the confirm.

The Python suite renders the page and posts the forms; only a browser proves + Add Reminder opens the modal, the hint
works out the send date from the next meeting as the fields change, the "..." menu opens Delete's confirm, and the
boosted save lands back on the page with the new row. Every step waits on what the page shows, never on the URL
alone. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from core.models import CalendarFeed
from membership.models import CalendarEvent, CouncilReminder
from tests.membership.factories import MembershipPlanFactory

ADMIN_EMAIL = "council-reminders-admin@example.com"


def _meeting_day() -> date:
    return timezone.localdate() + timedelta(days=20)


def _seed_meeting() -> None:
    """A General Calendar Council Meeting twenty days out, as the Google sync writes one."""
    feed, _ = CalendarFeed.objects.get_or_create(
        name="General Calendar", defaults={"ical_url": "https://example.test/general.ics"}
    )
    start = timezone.make_aware(datetime.combine(_meeting_day(), time(18, 30)))
    CalendarEvent.objects.create(
        source=CalendarEvent.Source.GENERAL,
        feed=feed,
        uid=f"{uuid4().hex}@google.com",
        title="Guild Council Meeting",
        location="Common Area",
        start_dt=start,
        end_dt=start + timedelta(hours=1, minutes=30),
        fetched_at=timezone.now(),
    )


def _seed_schedule() -> None:
    """The three shipped reminders. An earlier live server spec's flush wipes the migration's rows, so seed them here."""
    for channel, days_before, at in (("email", 3, time(10)), ("discord", 3, time(10)), ("discord", 0, time(12))):
        CouncilReminder.objects.get_or_create(channel=channel, days_before=days_before, send_time=at)


def _sign_in_as_admin(login_via_code) -> None:
    # A plan must exist so the login signal auto-creates the admin's member.
    MembershipPlanFactory()
    login_via_code(ADMIN_EMAIL)
    user = get_user_model().objects.get(username=ADMIN_EMAIL)
    user.is_staff = True
    user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    user.member.fog_role = "admin"
    user.member.save(update_fields=["fog_role"])


def describe_the_council_reminders_page():
    def it_adds_a_reminder_in_the_modal_and_deletes_it_behind_the_confirm(live_server, page, login_via_code):
        _seed_meeting()
        _seed_schedule()
        _sign_in_as_admin(login_via_code)
        page.goto(f"{live_server.url}{reverse('hub_council_reminders')}")
        expect(page.locator("[data-council-reminder]")).to_have_count(3)
        expect(page.locator("[data-council-reminders-next]")).to_contain_text("Next meeting:")

        # + Add Reminder opens the modal; the hint names the date it would send for the next meeting.
        page.locator("[data-council-reminder-add]").click()
        form = page.locator('[data-council-reminder-form="council-reminder-add"]')
        expect(form).to_be_visible()
        form.locator("select[name=add-channel]").select_option("email")
        form.locator("input[name=add-days_before]").fill("7")
        form.locator("input[name=add-send_time]").fill("09:30")
        sends = _meeting_day() - timedelta(days=7)
        expect(form.locator("[data-council-reminder-hint]")).to_contain_text(
            f"this sends {sends:%A, %B} {sends.day} at 9:30 am."
        )
        form.locator("[data-council-reminder-save]").click()

        # The save lands back on the page with the new row.
        expect(page.locator("[data-council-reminder]")).to_have_count(4)
        added = CouncilReminder.objects.get(days_before=7)
        row = page.locator(f'[data-council-reminder="{added.pk}"]')
        expect(row.locator("[data-council-reminder-when]")).to_have_text("7 days before at 9:30 am")

        # Delete is in the row's "..." menu, behind the confirm.
        row.get_by_role("button", name="Actions for 7 days before at 9:30 am").click()
        row.locator("[data-council-reminder-delete]").click()
        modal = page.locator(".pl-modal-backdrop:visible")
        expect(modal).to_be_visible()
        modal.get_by_role("button", name="Delete Reminder").click()
        expect(page.locator("[data-council-reminder]")).to_have_count(3)
        assert not CouncilReminder.objects.filter(pk=added.pk).exists()
