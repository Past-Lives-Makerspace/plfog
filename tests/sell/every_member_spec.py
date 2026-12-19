"""BDD specs for Sell Your Work open to every active member (#1752, replacing the per-person grant of #1557).

While the Piece sales switch is on, admins (by the actual role) and every active member get in, and
nobody else; with it off nobody does. The sidebar entry, Search, the walkthrough and the co-artist
picker follow the same gate. The Sell Your Work permission is gone, and migration 0328 deletes its
grants. Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.search import GATES
from core.tours import TOURS
from hub.context_processors import _sell_nav
from hub.view_as import has_piece_sales_access
from membership.models import AdminCapability, Member, SetupPermission
from sell.forms import PieceForm
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in, user_of
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

LIST = reverse("sell:pieces")
NEW = reverse("sell:new")
CLASSES = "classes.pastlives.space"
OLD_GRANT = "sell_your_work"

_migration = import_module("membership.migrations.0328_sell_your_work_for_everyone")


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
    """An admin by ``fog_role``, signed in through the real middleware."""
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
    def it_lets_any_active_member_in_with_no_permission(piece_sales_on):
        member = MemberFactory()
        assert not member.admin_capabilities.exists()
        client = signed_in(member)
        assert client.get(LIST).status_code == 200
        assert client.get(NEW).status_code == 200

    def it_lets_an_admin_in(piece_sales_on):
        assert signed_in(_admin()).get(LIST).status_code == 200

    def it_refuses_a_member_who_is_not_active(piece_sales_on):
        for status in (Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.INVITED):
            assert not has_piece_sales_access(_request(MemberFactory(status=status)))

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
        def it_refuses_an_active_member():
            response = signed_in(MemberFactory()).get(LIST)
            assert response.status_code == 403
            assert b"for active members, while piece sales are on" in response.content

        def it_refuses_an_admin():
            assert signed_in(_admin()).get(LIST).status_code == 403
            assert not has_piece_sales_access(_request(MemberFactory(), admin=True))

        def it_never_reads_a_grant():
            request = _request(MemberFactory())
            with CaptureQueriesContext(connection) as queries:
                assert not has_piece_sales_access(request)
            assert not [q for q in queries.captured_queries if "membership_admincapability" in q["sql"]]


def describe_the_sidebar_search_and_walkthrough():
    def it_shows_the_sidebar_entry_and_search_to_any_active_member_and_an_admin(piece_sales_on):
        for member, admin in ((MemberFactory(), False), (MemberFactory(status=Member.Status.FORMER), True)):
            request = _request(member, admin=admin)
            assert _sell_nav(request) == {"url": LIST, "active_class": ""}
            assert GATES["piece-sales"](request) is True

    def it_draws_the_sidebar_entry_for_an_ordinary_member(piece_sales_on):
        html = signed_in(MemberFactory()).get(reverse("hub_home")).content.decode()
        assert 'data-nav="sell"' in html

    def it_hides_both_from_a_member_who_is_not_active(piece_sales_on):
        request = _request(MemberFactory(status=Member.Status.FORMER))
        assert _sell_nav(request) is None
        assert GATES["piece-sales"](request) is False

    def it_offers_the_walkthrough_to_any_active_member_while_piece_sales_is_on(piece_sales_on):
        audience = TOURS["sell-your-work"].audience
        assert audience(MemberFactory())
        assert not audience(MemberFactory(status=Member.Status.FORMER))

    def it_offers_the_walkthrough_to_a_superuser_whatever_their_status(piece_sales_on):
        member = MemberFactory(status=Member.Status.FORMER)
        user = user_of(member)
        User.objects.filter(pk=user.pk).update(is_superuser=True)
        member.refresh_from_db()
        assert TOURS["sell-your-work"].audience(member)

    def it_offers_the_walkthrough_to_nobody_while_piece_sales_is_off():
        assert not TOURS["sell-your-work"].audience(MemberFactory(fog_role=Member.FogRole.ADMIN))


def describe_the_co_artist_picker():
    def it_offers_every_active_member_and_admins(piece_sales_on):
        creator = MemberFactory()
        plain = MemberFactory(full_legal_name="Bramwell Oakhurst")
        admin = MemberFactory(full_legal_name="Ottoline Brackwater", fog_role=Member.FogRole.ADMIN)
        lapsed = MemberFactory(full_legal_name="Linnet Farrowdale", status=Member.Status.FORMER)
        hidden = MemberFactory(full_legal_name="Quentin Example", hide_from_directory=True)
        offered = set(PieceForm(artist=creator).fields["co_artists"].queryset)  # type: ignore[attr-defined]
        assert {plain, admin} <= offered
        assert lapsed not in offered and hidden not in offered and creator not in offered

    def it_lists_an_ordinary_member_on_new_piece(piece_sales_on):
        plain = MemberFactory(full_legal_name="Bramwell Oakhurst")
        html = signed_in(MemberFactory()).get(NEW).content.decode()
        assert f'value="{plain.pk}"' in html

    def it_refuses_a_crafted_post_naming_a_member_who_is_not_active(piece_sales_on):
        creator = MemberFactory()
        piece = PieceFactory(created_by=creator)
        lapsed = MemberFactory(full_legal_name="Linnet Farrowdale", status=Member.Status.FORMER)
        response = signed_in(creator).post(
            reverse("sell:edit", kwargs={"pk": piece.pk}), _fields(co_artists=[lapsed.pk])
        )
        assert response.status_code == 200
        assert [row.member for row in piece.shares] == [creator]

    def it_keeps_a_co_artist_already_on_the_piece_after_they_stop_being_active(piece_sales_on):
        creator, partner = MemberFactory(), MemberFactory(full_legal_name="Tamsin Holloway")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        Member.objects.filter(pk=partner.pk).update(status=Member.Status.FORMER)
        response = signed_in(creator).post(
            reverse("sell:edit", kwargs={"pk": piece.pk}), _fields(co_artists=[partner.pk])
        )
        assert response.status_code == 302
        assert [row.member for row in piece.shares] == [creator, partner]


def describe_piece_sellers():
    def it_lists_each_active_member_and_admin_once_and_no_hidden_account():
        active = MemberFactory()
        lapsed_admin = MemberFactory(fog_role=Member.FogRole.ADMIN, status=Member.Status.FORMER)
        MemberFactory(status=Member.Status.FORMER)
        MemberFactory(hide_from_directory=True)
        assert list(Member.objects.piece_sellers().order_by("pk")) == [active, lapsed_admin]


def describe_the_permission_is_gone():
    def it_is_no_capability_and_no_setup_permission():
        assert OLD_GRANT not in AdminCapability.Capability.values
        assert OLD_GRANT not in SetupPermission.values

    def it_draws_no_toggle_on_the_permissions_tab():
        html = signed_in(_admin()).get(reverse("hub_admin_member_edit", args=[MemberFactory().pk])).content.decode()
        assert 'name="cap_sell_your_work"' not in html


def describe_migration_0328():
    def it_deletes_every_sell_your_work_grant_and_leaves_other_permissions():
        holder = MemberFactory()
        AdminCapability.objects.create(member=holder, capability=OLD_GRANT)
        AdminCapability.objects.create(member=holder, capability=AdminCapability.Capability.WEBMASTER)
        _migration.drop_sell_your_work_grants(apps, None)
        assert list(holder.admin_capabilities.values_list("capability", flat=True)) == ["webmaster"]

    def it_reverses_by_granting_it_to_each_active_artist_once():
        artist = MemberFactory()
        PieceFactory(created_by=artist)
        PieceFactory(created_by=artist)
        lapsed = MemberFactory(status=Member.Status.FORMER)
        PieceFactory(created_by=lapsed)
        MemberFactory()
        _migration.regrant_sellers(apps, None)
        _migration.regrant_sellers(apps, None)
        held = AdminCapability.objects.filter(capability=OLD_GRANT)
        assert list(held.values_list("member", flat=True)) == [artist.pk]


def describe_pieces_on_sale():
    def it_keeps_a_lapsed_members_piece_buyable(piece_sales_on):
        seller = MemberFactory()
        piece = PieceFactory(created_by=seller)
        Member.objects.filter(pk=seller.pk).update(status=Member.Status.FORMER)
        html = Client().get(f"/p/{piece.uuid}/", HTTP_HOST=CLASSES, secure=True).content.decode()
        assert "Yes, buy it</button>" in html
