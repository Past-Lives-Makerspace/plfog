"""Reservations moved from ``/equipment/`` to ``/reservations/``: every old link still lands on its page."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from tests.membership.factories import EquipmentFactory

pytestmark = pytest.mark.django_db


def describe_the_new_address():
    def it_serves_reservations_and_an_item(client: Client):
        item = EquipmentFactory(name="Quiet Room")
        client.force_login(User.objects.create_user(username="reader", password="pw"))
        assert reverse("hub_equipment_index") == "/reservations/"
        assert client.get("/reservations/").status_code == 200
        assert client.get(f"/reservations/{item.slug}/").status_code == 200


def describe_an_old_link():
    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("/equipment/", "/reservations/"),
            ("/equipment/?view=bookings&messages=res-12", "/reservations/?view=bookings&messages=res-12"),
            ("/equipment/quiet-room/", "/reservations/quiet-room/"),
            ("/equipment/quiet-room/manage/?tab=access", "/reservations/quiet-room/manage/?tab=access"),
            ("/equipment/quiet-room/session/", "/reservations/quiet-room/session/"),
        ],
    )
    def it_moves_for_good_with_its_query_string(client: Client, old: str, new: str):
        response = client.get(old)
        assert (response.status_code, response["Location"]) == (301, new)

    def it_keeps_a_form_sent_from_a_page_loaded_before_the_move(client: Client):
        response = client.post("/equipment/quiet-room/reserve/", {"start": "x"})
        assert (response.status_code, response["Location"]) == (308, "/reservations/quiet-room/reserve/")

    def it_never_leaves_this_site(client: Client):
        assert client.get("/equipment///evil.example/")["Location"].startswith("/reservations/")


def describe_stripes_return_pages():
    @pytest.mark.parametrize("name", ["hub_equipment_checkout_return", "hub_equipment_checkout_cancelled"])
    def it_keeps_them_where_the_installed_app_leaves_them_to_the_browser(name: str):
        from core.app_links import is_excluded

        path = reverse(name, args=["quiet-room", "token"])
        assert path.startswith("/equipment/quiet-room/checkout/")
        assert is_excluded(path)
