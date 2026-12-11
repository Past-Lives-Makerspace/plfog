"""BDD specs for the Sell Your Work walkthrough (#1579): its stops, who gets it, and where it starts from."""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.urls import reverse

from core.guidance import GUIDANCE
from core.tours import TOURS, _piece_seller, _tour_payload, entry_url_for, tour_offer_context
from core.whats_new import Entry, tour_url
from membership.models import AdminCapability, Member
from plfog.version import CHANGELOG
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in, user_of
from tests.sell.factories import SellerFactory

pytestmark = pytest.mark.django_db

TOUR = TOURS["sell-your-work"]
TOUR_URL = f"{reverse('sell:pieces')}?tour=sell-your-work"
_KEY = re.compile(r'^\[data-help-key="([^"]+)"\]$')


def _key(target: str | None) -> str:
    match = _KEY.match(target or "")
    assert match, target
    return match.group(1)


def _request(member: Member, url: str = TOUR_URL):
    request = RequestFactory().get(url)
    request.user = user_of(member)
    return request


def describe_the_sell_your_work_tour():
    def it_starts_on_the_pieces_page_from_a_tour_link():
        assert entry_url_for(TOUR, SellerFactory()) == TOUR_URL

    def it_is_never_offered_on_its_own():
        assert TOUR.auto_offer is False

    def it_walks_from_the_pieces_page_to_new_piece_in_order(piece_sales_on):
        steps = _tour_payload(TOUR, SellerFactory(), autostart=True)["steps"]
        assert [(_key(step["target"]), step["page_path"]) for step in steps] == [
            ("sell.new-piece", reverse("sell:pieces")),
            ("sell.photos", reverse("sell:new")),
            ("sell.details", reverse("sell:new")),
            ("sell.price", reverse("sell:new")),
            ("sell.co-artists", reverse("sell:new")),
            ("sell.save", reverse("sell:new")),
        ]
        assert steps[1]["navigate"] == reverse("sell:new")

    def it_names_the_take_home_line_on_the_price_stop():
        [price] = [step for step in TOUR.steps if _key(step.target) == "sell.price"]
        assert "the shelf price shoppers pay and your share" in price.body

    def it_names_the_label_and_the_sales_on_the_save_stop():
        save = TOUR.steps[-1]
        assert _key(save.target) == "sell.save"
        assert "label from the ... menu" in save.body
        assert "each sale shows under the piece" in save.body

    def it_writes_every_stop_without_dashes():
        for step in TOUR.steps:
            assert "-" not in step.body and "—" not in step.body and "–" not in step.body, step.body

    def it_finds_every_stop_on_the_pages_a_seller_with_no_pieces_sees(piece_sales_on):
        seller = SellerFactory()
        client = signed_in(seller)
        pages = {
            path: client.get(path).content.decode()
            for path in {step["page_path"] for step in _tour_payload(TOUR, seller, autostart=True)["steps"]}
        }
        assert "data-sell-empty" in pages[reverse("sell:pieces")]
        for step in _tour_payload(TOUR, seller, autostart=True)["steps"]:
            assert f'data-help-key="{_key(step["target"])}"' in pages[step["page_path"]], step["title"]


def describe_who_gets_it():
    def it_admits_an_active_holder_while_piece_sales_is_on(piece_sales_on):
        assert _piece_seller(SellerFactory()) is True

    def it_admits_an_admin_while_piece_sales_is_on(piece_sales_on):
        assert _piece_seller(MemberFactory(fog_role=Member.FogRole.ADMIN)) is True

    def it_admits_a_superuser_while_piece_sales_is_on(piece_sales_on):
        member = MemberFactory()
        User.objects.filter(pk=user_of(member).pk).update(is_superuser=True)
        member.refresh_from_db()
        assert _piece_seller(member) is True

    def it_refuses_a_holder_and_an_admin_while_piece_sales_is_off():
        assert _piece_seller(SellerFactory()) is False
        assert _piece_seller(MemberFactory(fog_role=Member.FogRole.ADMIN)) is False

    def it_refuses_a_member_without_the_permission(piece_sales_on):
        assert _piece_seller(MemberFactory()) is False

    def it_refuses_a_holder_who_is_not_active(piece_sales_on):
        assert _piece_seller(SellerFactory(status=Member.Status.INVITED)) is False
        assert _piece_seller(MemberFactory(fog_role=Member.FogRole.ADMIN, status=Member.Status.INVITED)) is False

    def it_starts_for_a_holder_on_the_tour_link(piece_sales_on):
        response = signed_in(SellerFactory()).get(TOUR_URL)
        assert response.status_code == 200
        assert response.context["tour_autostart"] is True
        assert response.context["tour_json"]["key"] == "sell-your-work"

    def it_shows_a_holder_the_page_without_a_tour_when_there_is_no_link(piece_sales_on):
        response = signed_in(SellerFactory()).get(reverse("sell:pieces"))
        assert response.status_code == 200
        assert response.context["tour_json"] is None

    def it_ignores_the_tour_link_for_anyone_else(piece_sales_on):
        member = MemberFactory()
        assert tour_offer_context(_request(member), "sell-your-work")["tour"] is None
        assert signed_in(member).get(TOUR_URL).status_code == 403


def describe_where_it_starts():
    def it_is_named_by_the_sell_your_work_guidance():
        assert GUIDANCE["sell.your-work"].tour == "sell-your-work"

    def it_is_offered_on_whats_new_to_a_seller_only(piece_sales_on):
        [raw] = [entry for entry in CHANGELOG if entry.get("feature") == "sell.your-work"]
        entry = Entry.from_changelog(raw)
        assert entry.guidance == "tour"
        assert tour_url(entry, SellerFactory()) == TOUR_URL
        assert tour_url(entry, MemberFactory()) == ""

    def it_is_on_the_grant_emails_take_the_walkthrough_button():
        pages = AdminCapability.GUIDES[AdminCapability.Capability.SELL_YOUR_WORK].pages
        assert [(page.label, f"{reverse(page.url_name)}{page.query}") for page in pages] == [
            ("Sell Your Work", reverse("sell:pieces")),
            ("Take the Walkthrough", TOUR_URL),
        ]
