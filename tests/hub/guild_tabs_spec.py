"""Guild page tabs: Overview / Guild Calendar (calendar + classes + orientation) / Buyables."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from membership.models import CalendarEvent
from tests.membership.factories import GuildFactory, MembershipPlanFactory


def _member(username: str) -> User:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, password="pw")


@pytest.mark.django_db
def describe_guild_tabs():
    def it_shows_the_tabs(client: Client):
        _member("t1")
        client.login(username="t1", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b"section === 'overview'" in body
        assert b"section === 'schedule'" in body
        assert b"section === 'buyables'" in body
        # Calendar and Classes were merged into the single Schedule tab.
        assert b"section === 'calendar'" not in body
        assert b"section === 'classes'" not in body

    def it_puts_the_products_card_inside_the_buyables_tab(client: Client):
        _member("t4")
        client.login(username="t4", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        # The Products heading must live within the Buyables tab panel, i.e. it
        # is rendered after the panel opens — not loose below every tab.
        panel = b"section === 'buyables'"
        assert panel in body
        assert b">Products<" in body
        assert body.index(panel) < body.index(b">Products<")

    def it_hides_the_buyables_tab_when_tab_payments_disabled(client: Client):
        from tests.features import hide

        hide("my_tab")
        _member("t_off")
        client.login(username="t_off", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b"section === 'buyables'" not in body
        assert b">Products<" not in body
        # The other tabs still render.
        assert b"section === 'overview'" in body

    def it_loads_the_calendar_stylesheet(client: Client):
        # The pl-calendar-* grid styles live in calendar.css; without the link
        # the Calendar tab renders as an unstyled stack of day names.
        _member("t6")
        client.login(username="t6", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b"calendar.css" in body

    def it_does_not_emit_the_calendar_comment_as_text(client: Client):
        # Guards the multi-line {# #} bug: Django only matches single-line
        # comments, so a wrapped comment leaks into the rendered page.
        _member("t5")
        client.login(username="t5", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b"Self-contained, read-only guild calendar" not in body

    def it_shows_published_class_sessions_on_the_guild_calendar(client: Client):
        _member("t2")
        client.login(username="t2", password="pw")
        guild = GuildFactory()
        published = ClassOfferingFactory(
            category=CategoryFactory(guild=guild),
            status=ClassOffering.Status.PUBLISHED,
            title="Anvil Basics",
            slug="anvil-basics",
        )
        ClassSessionFactory(class_offering=published, starts_at=timezone.now() + timedelta(days=2))
        ClassOfferingFactory(
            category=CategoryFactory(guild=guild),
            status=ClassOffering.Status.DRAFT,
            title="Secret Draft",
            slug="secret-draft",
        )
        resp = client.get(reverse("hub_guild_detail", args=[guild.slug]))
        assert b"Anvil Basics" in resp.content
        assert b"Secret Draft" not in resp.content
        assert published.register_path.encode() in resp.content

    def it_scopes_the_calendar_to_this_guild(client: Client):
        _member("t3")
        client.login(username="t3", password="pw")
        now = timezone.now()
        when = now + timedelta(days=2)  # safely inside the rolling window in any local tz
        guild = GuildFactory()
        other = GuildFactory()
        CalendarEvent.objects.create(
            guild=guild,
            uid="g-1",
            title="Forge Open Studio",
            start_dt=when,
            end_dt=when + timedelta(hours=2),
            fetched_at=now,
        )
        CalendarEvent.objects.create(
            guild=other,
            uid="o-1",
            title="Other Guild Event",
            start_dt=when,
            end_dt=when + timedelta(hours=2),
            fetched_at=now,
        )
        resp = client.get(reverse("hub_guild_detail", args=[guild.slug]))
        assert b"Forge Open Studio" in resp.content
        assert b"Other Guild Event" not in resp.content

    def it_synthesizes_class_entries_for_the_guild_calendar_and_the_calendar_tab(client: Client):
        _member("t7")
        client.login(username="t7", password="pw")
        guild = GuildFactory()
        published = ClassOfferingFactory(
            category=CategoryFactory(guild=guild),
            status=ClassOffering.Status.PUBLISHED,
            title="Unique Forge Class",
            slug="unique-forge",
        )
        ClassSessionFactory(class_offering=published, starts_at=timezone.now() + timedelta(days=1))

        guild_resp = client.get(reverse("hub_guild_calendar_events", args=[guild.pk]))
        community_resp = client.get(reverse("hub_community_calendar_events"))

        assert guild_resp.status_code == 200
        assert b"Unique Forge Class" in guild_resp.content
        # Nav buttons point back at the guild-scoped endpoint, not the community one.
        assert reverse("hub_guild_calendar_events", args=[guild.pk]).encode() in guild_resp.content
        # The Calendar tab shows classes too (#512), built from the same sessions.
        assert b"Unique Forge Class" in community_resp.content

    def it_shows_booked_orientations_on_the_guild_calendar(client: Client):
        # Booked times only, as on the Calendar (#512 part 3); open times live on the Orientations tab.
        from membership.models import OrientationBooking
        from tests.membership.factories import (
            GuildOrientationSettingsFactory,
            OrientationBookingFactory,
            OrientationSlotFactory,
            OrientationTypeFactory,
        )

        _member("t8")
        client.login(username="t8", password="pw")
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        booked = OrientationSlotFactory(
            guild=guild,
            orientation_type=OrientationTypeFactory(guild=guild, name="Booked Press Time"),
            enabled_settings=False,
            starts_at=timezone.now() + timedelta(days=1),
        )
        OrientationBookingFactory(slot=booked, status=OrientationBooking.Status.CONFIRMED)
        OrientationSlotFactory(
            guild=guild,
            orientation_type=OrientationTypeFactory(guild=guild, name="Open Press Time"),
            enabled_settings=False,
            starts_at=timezone.now() + timedelta(days=1),
        )

        resp = client.get(reverse("hub_guild_calendar_events", args=[guild.pk]))

        assert resp.status_code == 200
        assert b"Booked Press Time" in resp.content
        assert b"Open Press Time" not in resp.content


_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.django_db
def describe_guild_gallery_tab():
    def it_shows_a_gallery_tab_and_panel_when_images_exist(client: Client):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from membership.models import GuildImage

        _member("g1")
        client.login(username="g1", password="pw")
        guild = GuildFactory()
        GuildImage.objects.create(guild=guild, image=SimpleUploadedFile("g.png", _PNG))
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        # The tab button and its own panel are both present.
        assert b">Gallery</button>" in body
        assert b"section === 'gallery'" in body
        # A photo opens the shared photo viewer (#1364), drawn once by hub/base.html; the old lightbox is gone.
        image = GuildImage.objects.get(guild=guild)
        assert f'data-photo-viewer="[&quot;{image.image.url}&quot;]" data-photo-index="0"'.encode() in body
        assert body.count(b"data-photo-viewer-box") == 1 and b"pl-guild-lightbox" not in body

    def it_omits_the_gallery_tab_and_panel_when_no_images(client: Client):
        _member("g2")
        client.login(username="g2", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b">Gallery</button>" not in body
        assert b"section === 'gallery'" not in body

    def it_does_not_render_the_gallery_inside_the_overview_panel(client: Client):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from membership.models import GuildImage

        _member("g3")
        client.login(username="g3", password="pw")
        guild = GuildFactory()
        GuildImage.objects.create(guild=guild, image=SimpleUploadedFile("g.png", _PNG))
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        # The Gallery heading now lives only in the gallery panel, which sits after the
        # overview panel closes — so the gallery section must come after the gallery x-show.
        assert body.index(b"section === 'gallery'") < body.index(b'pl-guild-section__h2">Gallery')


@pytest.mark.django_db
def describe_guild_wishlist_tab():
    def it_shows_the_wishlist_tab_and_panel_when_set(client: Client):
        _member("w1")
        client.login(username="w1", password="pw")
        guild = GuildFactory(wishlist="A pug mill would change our lives")
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b">Wishlist</button>" in body
        assert b"section === 'wishlist'" in body
        assert b"A pug mill would change our lives" in body

    def it_shows_a_donate_button_when_a_donate_url_is_set(client: Client):
        _member("w2")
        client.login(username="w2", password="pw")
        guild = GuildFactory(donate_url="https://example.com/give")
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b">Wishlist</button>" in body
        assert b'href="https://example.com/give"' in body
        assert b"Donate to" in body

    def it_omits_the_wishlist_tab_and_panel_when_empty(client: Client):
        _member("w3")
        client.login(username="w3", password="pw")
        guild = GuildFactory()
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content
        assert b">Wishlist</button>" not in body
        assert b"section === 'wishlist'" not in body
