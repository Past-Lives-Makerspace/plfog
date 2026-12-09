"""BDD specs for the Piece sales switch (#1484): off by default, on the Billing Settings tab, and the sidebar entry it governs."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing.models import BillingSettings
from hub.context_processors import _sell_nav
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in, user_of
from tests.sell.factories import SellerFactory

pytestmark = pytest.mark.django_db

SETTINGS = {
    "charge_frequency": "monthly",
    "charge_time": "23:00",
    "charge_day_of_week": "",
    "charge_day_of_month": "1",
    "default_tab_limit": "200.00",
    "default_admin_percent": "20.00",
    "max_retry_attempts": "3",
    "retry_interval_hours": "24",
}


def _admin(client: Client) -> None:
    User.objects.create_superuser(username="admin", password="pass", email="admin@example.com")
    client.login(username="admin", password="pass")


def describe_the_switch():
    def it_starts_off():
        assert BillingSettings._meta.get_field("piece_sales_enabled").default is False

    def it_lives_on_the_billing_settings_tab(client: Client):
        _admin(client)
        html = client.get("/billing/admin/dashboard/?tab=settings").content.decode()
        assert 'name="piece_sales_enabled"' in html
        assert "Piece sales" in html

    def it_is_turned_on_and_off_from_that_tab(client: Client):
        _admin(client)
        client.post(reverse("billing_admin_save_settings"), {**SETTINGS, "piece_sales_enabled": "on"})
        assert BillingSettings.piece_sales_on() is True
        client.post(reverse("billing_admin_save_settings"), SETTINGS)
        assert BillingSettings.piece_sales_on() is False


def describe_the_sidebar_entry():
    def it_shows_for_a_sell_your_work_holder_while_piece_sales_is_on(piece_sales_on):
        html = signed_in(SellerFactory()).get(reverse("hub_home")).content.decode()
        assert 'data-nav="sell"' in html
        assert f'href="{reverse("sell:pieces")}"' in html

    def it_is_gone_for_every_member_while_piece_sales_is_off():
        html = signed_in(MemberFactory()).get(reverse("hub_home")).content.decode()
        assert 'data-nav="sell"' not in html

    def it_is_gone_for_a_member_who_is_not_active(piece_sales_on):
        request = RequestFactory().get("/")
        request.user = user_of(MemberFactory(status=Member.Status.INVITED))
        assert _sell_nav(request) is None

    def it_lights_on_every_sell_page(piece_sales_on):
        html = signed_in(SellerFactory()).get(reverse("sell:new")).content.decode()
        assert 'class="hub-sidebar__link active" data-nav="sell"' in html

    def it_reads_the_switch_once_per_page(piece_sales_on):
        client = signed_in(SellerFactory())
        client.get(reverse("hub_home"))
        with CaptureQueriesContext(connection) as page:
            client.get(reverse("hub_home"))
        reads = [q["sql"] for q in page.captured_queries if '"piece_sales_enabled"' in q["sql"]]
        assert len(reads) == 1
