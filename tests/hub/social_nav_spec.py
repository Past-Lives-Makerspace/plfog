"""The sidebar's Social Media entry (#1457, part 2): every active member and every admin, in its alphabetical place.

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import Client, RequestFactory
from django.urls import reverse

from hub.context_processors import _social_nav
from hub.view_as import has_social_submit_access
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in

pytestmark = pytest.mark.django_db

SUBMIT = reverse("social:submit")
ENTRY = 'data-nav="social"'


def _member(**kwargs: object) -> Member:
    member: Member = MemberFactory(full_legal_name="Brennick Vashti", **kwargs)
    return member


def _request(user: object, *, admin: bool = False, path: str = "/members/") -> object:
    request = RequestFactory().get(path)
    request.user = user  # type: ignore[attr-defined]
    request.view_as = type("ViewAs", (), {"has_actual": lambda self, role: admin})()  # type: ignore[attr-defined]
    return request


def _signed_in_member(**kwargs: object) -> Member:
    member = _member(**kwargs)
    signed_in(member)  # links a User
    member.refresh_from_db()
    return member


def describe_the_social_media_entry():
    def it_sits_between_reservations_and_spaces_for_a_member_and_an_admin():
        for member in (_member(), _member(fog_role=Member.FogRole.ADMIN)):
            content = signed_in(member).get(reverse("hub_member_directory")).content.decode()
            reservations = content.index(f'href="{reverse("hub_equipment_index")}"')
            assert reservations < content.index(ENTRY) < content.index(f'href="{reverse("hub_spaces")}"')
            assert f'href="{SUBMIT}" class="hub-sidebar__link " {ENTRY}' in content

    def it_shows_no_entry_to_a_guest_account():
        content = signed_in(_member(status=Member.Status.GUEST)).get(reverse("kiln:mine")).content.decode()
        assert ENTRY not in content

    def it_shows_no_entry_to_an_account_with_no_member():
        user = User.objects.create_superuser("unlinked_brennick", "unlinked_brennick@example.com", "pw")
        Member.objects.filter(user=user).delete()
        client = Client()
        client.force_login(user)
        assert ENTRY not in client.get(reverse("hub_member_directory")).content.decode()

    def describe_social_nav():
        def it_is_there_for_an_active_member_and_lights_on_social_media_paths():
            member = _signed_in_member()
            assert _social_nav(_request(member.user)) == {"url": SUBMIT, "active_class": ""}  # type: ignore[arg-type]
            lit = _social_nav(_request(member.user, path=SUBMIT))  # type: ignore[arg-type]
            assert lit == {"url": SUBMIT, "active_class": "active"}

        def it_is_absent_for_a_lapsed_member_and_a_signed_out_visitor():
            former = _signed_in_member(status=Member.Status.FORMER)
            assert _social_nav(_request(former.user)) is None  # type: ignore[arg-type]
            assert _social_nav(_request(AnonymousUser())) is None  # type: ignore[arg-type]

        def it_is_there_for_an_admin_whatever_their_member_status():
            former = _signed_in_member(status=Member.Status.FORMER)
            assert _social_nav(_request(former.user, admin=True)) == {"url": SUBMIT, "active_class": ""}  # type: ignore[arg-type]

    def describe_has_social_submit_access():
        def it_reads_the_actual_role_when_there_is_no_view_as():
            member = _signed_in_member()
            request = RequestFactory().get("/")
            request.user = member.user  # type: ignore[assignment]
            assert has_social_submit_access(request) is True
