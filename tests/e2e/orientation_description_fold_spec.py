"""End-to-end: an orientation card's long description folds with Read More, a short one does not (#1675).

On the guild page's Orientations tab, a long description starts folded to about seven lines
with Read More; clicking it shows the whole text and the button reads Show Less. A short
description shows no button. ``CAPTURE_1675_DIR=<dir>`` also saves dark and light pictures of
the folded and the open card, desktop and phone, and the fragment's two guidance shots. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from membership.models import Member
from tests.e2e.guidance import shoot
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationTypeFactory,
)

MEMBER_EMAIL = "orientation-fold-member@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1675_DIR")
LONG = "\n".join(
    [
        "Learn to cut, shape and polish stones on the cabbing machines.",
        "We start with safety: eye protection, water flow, and how to keep fingers clear of the wheels.",
        "Then each person dops a stone and works it through the grits, from 80 to 14,000.",
        "Bring closed toe shoes and clothes that can get wet and muddy.",
        "Long hair must be tied back, and no loose sleeves or dangling jewelry.",
        "Stones are provided for this session; you keep the cabochon you make.",
        "After the orientation you may book the machines on your own during open hours.",
        "Please arrive ten minutes early so we can start on time.",
        "If you need to cancel, do it at least a day ahead so someone on the waitlist can come.",
    ]
)
SHORT = "Bring closed toe shoes."


def _member(email: str) -> Member:
    user = User.objects.create_user(username=email, email=email)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.preferred_name = "Robin"
    member.full_legal_name = "Robin Tester"
    member.save(update_fields=["status", "preferred_name", "full_legal_name"])
    return member


def _shoot(page, target, name: str) -> None:
    for theme in ("dark", "light"):
        page.evaluate(
            "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light') : document.documentElement.removeAttribute('data-theme')",
            theme,
        )
        page.wait_for_timeout(400)
        target.screenshot(path=str(Path(CAPTURE_DIR or ".") / f"1675-{name}-{theme}.png"))
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")


def _capture(page, url: str, pk: int) -> None:
    """Save dark and light pictures of the card folded and open, desktop and phone, when CAPTURE_1675_DIR is set.

    Each frame loads the page at its own size, so the phone picture starts with the sidebar closed.
    """
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    # The fragment's guidance shots at the standard frame: Read More ringed, then the open card.
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(url)
    more = page.locator(f"#orientation-type-{pk} [data-orientation-more]")
    more.wait_for(state="visible")
    page.locator(f"#orientation-type-{pk}").evaluate("el => el.scrollIntoView({block: 'center'})")
    shoot(page, Path(CAPTURE_DIR) / "1675-guidance" / "step-1.png", target="orientations.read-more")
    more.click()
    page.wait_for_function("el => el.getAttribute('aria-expanded') === 'true'", arg=more.element_handle())
    page.locator(f"#orientation-type-{pk}").evaluate("el => el.scrollIntoView({block: 'center'})")
    shoot(page, Path(CAPTURE_DIR) / "1675-guidance" / "step-2.png", target="orientations.read-more")
    for frame, size in (("desktop", {"width": 1280, "height": 800}), ("phone", {"width": 390, "height": 844})):
        page.set_viewport_size(size)
        page.goto(url)
        card = page.locator(f"#orientation-type-{pk}")
        more = card.locator("[data-orientation-more]")
        more.wait_for(state="visible")
        _shoot(page, card, f"folded-{frame}")
        more.click()
        page.wait_for_function("el => el.getAttribute('aria-expanded') === 'true'", arg=more.element_handle())
        _shoot(page, card, f"open-{frame}")


def describe_orientation_description_fold():
    def it_folds_a_long_description_and_opens_it_with_read_more(live_server, page, login_via_code):
        MembershipPlanFactory()
        _member(MEMBER_EMAIL)
        guild = GuildFactory(name="Lapidary Guild")
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        long_type = OrientationTypeFactory(guild=guild, name="Lapidary Beginner Orientation", description=LONG)
        short_type = OrientationTypeFactory(guild=guild, name="Saw Refresher", description=SHORT)
        login_via_code(MEMBER_EMAIL)

        url = f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations"
        page.goto(url)
        long_card = page.locator(f"#orientation-type-{long_type.pk}")
        short_card = page.locator(f"#orientation-type-{short_type.pk}")
        more = long_card.locator("[data-orientation-more]")
        body = long_card.locator("[data-orientation-description]")

        more.wait_for(state="visible")
        assert more.inner_text() == "Read More"
        assert more.get_attribute("aria-expanded") == "false"
        folded = body.evaluate("el => el.clientHeight")
        assert body.evaluate("el => el.scrollHeight") > folded

        more.click()
        page.wait_for_function("el => el.getAttribute('aria-expanded') === 'true'", arg=more.element_handle())
        assert more.inner_text() == "Show Less"
        assert body.evaluate("el => el.clientHeight") > folded
        assert "so someone on the waitlist can come." in body.inner_text()

        more.click()
        page.wait_for_function("el => el.getAttribute('aria-expanded') === 'false'", arg=more.element_handle())
        assert more.inner_text() == "Read More"

        assert short_card.locator("[data-orientation-more]").count() == 0
        assert "Bring closed toe shoes." in short_card.inner_text()

        _capture(page, url, long_type.pk)
