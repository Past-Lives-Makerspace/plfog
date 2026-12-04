"""End-to-end: Home's Set Your Tour Hours row (#1392), shown to a Tour Guide with no hours.

A member granted Tour Guide who has saved no tour hours sees Set Your Tour Hours under Needs
Attention; Set Your Hours opens My Hours at Every Week, and once hours exist the row is gone. Run
with ``pytest -m e2e`` on PostgreSQL. Set ``TOUR_HOURS_SHOTS=<folder>`` to keep the guidance shot
(``docs/GUIDANCE.md``) and the phone and light theme checks there; otherwise they go to a
temporary folder, so the spec still proves every shot can be taken.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import AdminCapability, Member
from tests.e2e.guidance import FRAMES, shoot
from tests.membership.factories import MembershipPlanFactory
from tests.tours.factories import TourHoursFactory

GUIDE_EMAIL = "tour-hours-guide@example.com"


def describe_set_your_tour_hours_on_home():
    def it_shows_the_row_until_the_guide_has_hours(live_server, page, login_via_code, tmp_path):
        shots = Path(os.environ.get("TOUR_HOURS_SHOTS") or tmp_path)
        MembershipPlanFactory()  # so the user signal provisions the member
        user = User.objects.create_user(username=GUIDE_EMAIL, email=GUIDE_EMAIL)
        member = user.member
        member.status = Member.Status.ACTIVE
        member.full_legal_name = "Wren Halloway"
        member.save(update_fields=["status", "full_legal_name"])
        member.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
        member.admin_capabilities.create(
            capability=AdminCapability.Capability.FULL_TOUR_GUIDE
        )  # offered to visitors (#1451)
        home = f"{live_server.url}{reverse('hub_home')}"

        login_via_code(GUIDE_EMAIL)
        page.set_viewport_size(FRAMES["desktop"])
        page.goto(home)
        group = page.locator("[data-needs-attention-tour-hours]")
        expect(group).to_be_visible()
        expect(group.get_by_role("link", name="Set Your Hours")).to_have_attribute(
            "href", f"{reverse('hours:my_hours')}#every-week"
        )
        group.scroll_into_view_if_needed()
        shoot(page, shots / "step-1.png", target="home.tour-hours")
        # The phone frame and the light theme, each loaded fresh at its own size, for the PR's checks.
        page.set_viewport_size(FRAMES["phone"])
        page.goto(home)
        group.scroll_into_view_if_needed()
        shoot(page, shots / "phone-dark.png", frame="phone")
        for name, frame in (("phone-light.png", "phone"), ("desktop-light.png", "desktop")):
            page.set_viewport_size(FRAMES[frame])
            page.goto(home)
            page.evaluate("() => window.__plSetTheme && window.__plSetTheme(true)")
            group.scroll_into_view_if_needed()
            page.screenshot(path=str(shots / name))

        page.set_viewport_size(FRAMES["desktop"])
        page.goto(home)
        group.get_by_role("link", name="Set Your Hours").click()
        expect(page).to_have_url(f"{live_server.url}{reverse('hours:my_hours')}#every-week")
        expect(page.locator("#every-week")).to_be_visible()

        TourHoursFactory(guide=member)
        page.goto(home)
        expect(page.locator("[data-needs-attention-tour-hours]")).to_have_count(0)
