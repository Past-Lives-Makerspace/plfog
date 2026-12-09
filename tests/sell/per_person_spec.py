"""BDD specs for Sell Your Work turned on per person (#1557).

While the Piece sales switch is on, admins (by the actual role) and active members holding the Sell
Your Work permission get in, and nobody else; with it off nobody does. The sidebar entry and Search
follow the same gate, the co-artist picker offers only those members plus anyone already on the
piece, and revoking leaves the member's pieces up and buyable. Names are factory strings no
changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.search import GATES
from hub.context_processors import _sell_nav
from hub.view_as import has_piece_sales_access
from membership.models import AdminCapability, Member
from sell.forms import PieceForm
from sell.models import Piece
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in, user_of
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db

SELL = AdminCapability.Capability.SELL_YOUR_WORK
LIST = reverse("sell:pieces")
NEW = reverse("sell:new")
CLASSES = "classes.pastlives.space"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]


def _request(member: Member, *, admin: bool = False) -> object:
    """A request from ``member``'s user, with ``view_as`` answering the actual-role question as ``admin``."""
    request = RequestFactory().get("/")
    request.user = user_of(member)  # type: ignore[attr-defined]
    request.view_as = type("ViewAs", (), {"has_actual": lambda self, role: admin})()  # type: ignore[attr-defined]
    return request


def _admin() -> Member:
    """An admin by ``fog_role`` with no Sell Your Work grant, signed in through the real middleware."""
    member = MemberFactory(full_legal_name="Ottoline Brackwater", fog_role=Member.FogRole.ADMIN)
    user_of(member)
    member.refresh_from_db()
    member.sync_user_permissions()
    return member


def _fields(**overrides: object) -> dict[str, object]:
    """A complete Edit post, with ``overrides`` on top."""
    data: dict[str, object] = {
        "title": "Quillmoss Bowl",
        "description": "Thrown and trimmed.",
        "price": "30.00",
        "quantity": "1",
        "thank_you_line": "",
    }
    data.update(overrides)
    return data


def describe_who_gets_in():
    def it_lets_a_holder_in(piece_sales_on):
        client = signed_in(SellerFactory())
        assert client.get(LIST).status_code == 200
        assert client.get(NEW).status_code == 200

    def it_refuses_an_active_member_without_the_permission(piece_sales_on):
        client = signed_in(MemberFactory())
        assert client.get(LIST).status_code == 403
        assert client.get(NEW).status_code == 403

    def it_lets_an_admin_in_without_the_permission(piece_sales_on):
        assert signed_in(_admin()).get(LIST).status_code == 200

    def it_refuses_a_holder_who_is_not_active(piece_sales_on):
        assert not has_piece_sales_access(_request(SellerFactory(status=Member.Status.FORMER)))

    def it_lets_an_admin_in_whatever_their_member_status(piece_sales_on):
        assert has_piece_sales_access(_request(MemberFactory(status=Member.Status.FORMER), admin=True))

    def it_refuses_an_admin_account_with_no_member(piece_sales_on):
        user = User.objects.create_user("unlinked_brackwater", "unlinked_brackwater@example.com", "pw")
        Member.objects.filter(user=user).delete()
        request = RequestFactory().get("/")
        request.user = User.objects.get(pk=user.pk)
        request.view_as = type("ViewAs", (), {"has_actual": lambda self, role: True})()  # type: ignore[attr-defined]
        assert not has_piece_sales_access(request)

    def describe_when_piece_sales_is_off():
        def it_refuses_a_holder():
            response = signed_in(SellerFactory()).get(LIST)
            assert response.status_code == 403
            assert b"members it has been turned on for" in response.content

        def it_refuses_an_admin():
            assert signed_in(_admin()).get(LIST).status_code == 403
            assert not has_piece_sales_access(_request(MemberFactory(), admin=True))

        def it_never_reads_the_grant():
            request = _request(SellerFactory())
            with CaptureQueriesContext(connection) as queries:
                assert not has_piece_sales_access(request)
            assert not [q for q in queries.captured_queries if "membership_admincapability" in q["sql"]]


def describe_the_sidebar_and_search():
    def it_shows_both_to_a_holder_and_an_admin(piece_sales_on):
        for member, admin in ((SellerFactory(), False), (MemberFactory(), True)):
            request = _request(member, admin=admin)
            assert _sell_nav(request) == {"url": LIST, "active_class": ""}
            assert GATES["piece-sales"](request) is True

    def it_hides_both_from_an_active_member_without_the_permission(piece_sales_on):
        request = _request(MemberFactory())
        assert _sell_nav(request) is None
        assert GATES["piece-sales"](request) is False

    def it_draws_no_sidebar_entry_on_a_page_for_a_member_without_the_permission(piece_sales_on):
        html = signed_in(MemberFactory()).get(reverse("hub_home")).content.decode()
        assert 'data-nav="sell"' not in html


def describe_revoking():
    def it_takes_away_access_and_leaves_their_pieces_up_and_buyable(piece_sales_on):
        seller = SellerFactory()
        piece = PieceFactory(created_by=seller)
        client = signed_in(seller)
        assert client.get(LIST).status_code == 200
        seller.admin_capabilities.filter(capability=SELL).delete()
        assert client.get(LIST).status_code == 403
        assert Piece.objects.filter(pk=piece.pk, is_hidden=False).exists()
        html = Client().get(f"/p/{piece.uuid}/", HTTP_HOST=CLASSES, secure=True).content.decode()
        assert "Yes, buy it</button>" in html


def describe_the_co_artist_picker():
    def it_offers_active_holders_and_admins_only(piece_sales_on):
        creator = SellerFactory()
        holder = SellerFactory(full_legal_name="Tamsin Holloway")
        admin = MemberFactory(full_legal_name="Ottoline Brackwater", fog_role=Member.FogRole.ADMIN)
        plain = MemberFactory(full_legal_name="Bramwell Oakhurst")
        lapsed = SellerFactory(full_legal_name="Linnet Farrowdale", status=Member.Status.FORMER)
        offered = set(PieceForm(artist=creator).fields["co_artists"].queryset)  # type: ignore[attr-defined]
        assert offered == {holder, admin}
        assert plain not in offered and lapsed not in offered and creator not in offered

    def it_lists_only_them_on_new_piece(piece_sales_on):
        creator = SellerFactory()
        holder = SellerFactory(full_legal_name="Tamsin Holloway")
        plain = MemberFactory(full_legal_name="Bramwell Oakhurst")
        html = signed_in(creator).get(NEW).content.decode()
        assert f'value="{holder.pk}"' in html
        assert f'value="{plain.pk}"' not in html

    def it_refuses_a_crafted_post_naming_anyone_else(piece_sales_on):
        creator = SellerFactory()
        piece = PieceFactory(created_by=creator)
        plain = MemberFactory(full_legal_name="Bramwell Oakhurst")
        response = signed_in(creator).post(
            reverse("sell:edit", kwargs={"pk": piece.pk}), _fields(co_artists=[plain.pk])
        )
        assert response.status_code == 200
        assert [row.member for row in piece.shares] == [creator]

    def it_keeps_a_co_artist_already_on_the_piece_after_their_permission_is_revoked(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory(full_legal_name="Tamsin Holloway")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        partner.admin_capabilities.filter(capability=SELL).delete()
        response = signed_in(creator).post(
            reverse("sell:edit", kwargs={"pk": piece.pk}), _fields(co_artists=[partner.pk])
        )
        assert response.status_code == 302
        assert [row.member for row in piece.shares] == [creator, partner]


def describe_piece_sellers():
    def it_lists_each_admin_and_active_holder_once():
        holder = SellerFactory()
        admin_holder = SellerFactory(fog_role=Member.FogRole.ADMIN, status=Member.Status.FORMER)
        MemberFactory()
        SellerFactory(status=Member.Status.FORMER)
        assert list(Member.objects.piece_sellers().order_by("pk")) == [holder, admin_holder]
