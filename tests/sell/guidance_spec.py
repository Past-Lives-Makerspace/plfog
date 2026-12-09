"""BDD specs for Sell Your Work's guidance key and its search gate (#1484)."""

from __future__ import annotations

import pytest
from django.test import RequestFactory
from django.urls import reverse

from core.guidance import GUIDANCE, url_for
from core.search import GATES
from tests.membership.factories import MemberFactory
from tests.sell.conftest import user_of
from tests.sell.factories import SellerFactory

pytestmark = pytest.mark.django_db


def describe_sell_your_work_guidance():
    def it_points_at_the_sell_your_work_page():
        guidance = GUIDANCE["sell.your-work"]
        assert guidance.title == "Sell Your Work"
        assert url_for("sell.your-work", MemberFactory()) == reverse("sell:pieces")
        assert guidance.where == "Sell Your Work"

    def it_lists_in_search_only_while_the_page_would_open():
        member = MemberFactory()
        request = RequestFactory().get("/")
        request.user = user_of(member)
        gate = GATES[GUIDANCE["sell.your-work"].requires]
        assert gate(request) is False

    def it_lists_in_search_for_a_sell_your_work_holder_once_piece_sales_is_on(piece_sales_on):
        member = SellerFactory()
        request = RequestFactory().get("/")
        request.user = user_of(member)
        assert GATES["piece-sales"](request) is True
