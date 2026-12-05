"""The Social Media tab's team gates in hub.view_as (#1457, part 3), each by the actual role.

Social Media Manager runs the tab; Social Archive Viewer opens the Archive alone; every active
member sees the Content Calendar; admins pass every gate. Names are factory strings no changelog
could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpResponse
from django.test import RequestFactory

from hub.view_as import (
    has_social_archive_access,
    has_social_calendar_access,
    has_social_manager_access,
    social_archive_access_required,
    social_calendar_access_required,
    social_manager_required,
    social_post_access_required,
)
from membership.models import AdminCapability, Member
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in

pytestmark = pytest.mark.django_db

Cap = AdminCapability.Capability


def _request(user: object, *, admin: bool = False) -> object:
    request = RequestFactory().get("/social-media/")
    request.user = user  # type: ignore[attr-defined]
    request.view_as = type("ViewAs", (), {"has_actual": lambda self, role: admin})()  # type: ignore[attr-defined]
    return request


def _user(*caps: str, **fields: object) -> User:
    member: Member = MemberFactory(full_legal_name="Hollis Drummaquin", **fields)
    for cap in caps:
        member.admin_capabilities.create(capability=cap)
    signed_in(member)
    member.refresh_from_db()
    assert member.user is not None
    return member.user


def _ok(request: object) -> HttpResponse:
    return HttpResponse("in")


def describe_the_checks():
    def it_admits_a_manager_to_everything_and_a_viewer_to_the_archive_only():
        manager, viewer = (
            _user(Cap.SOCIAL_MEDIA_MANAGER),
            _user(Cap.SOCIAL_ARCHIVE_VIEWER, status=Member.Status.INVITED),
        )
        assert has_social_manager_access(_request(manager)) and has_social_archive_access(_request(manager))
        assert has_social_calendar_access(_request(manager))
        assert not has_social_manager_access(_request(viewer)) and has_social_archive_access(_request(viewer))
        assert not has_social_calendar_access(_request(viewer))

    def it_gives_an_active_member_the_calendar_and_nothing_else():
        member = _user()
        assert has_social_calendar_access(_request(member))
        assert not has_social_manager_access(_request(member)) and not has_social_archive_access(_request(member))

    def it_passes_an_admin_by_the_actual_role_even_with_no_member():
        nobody = User.objects.create_user("unlinked_hollis", "unlinked_hollis@example.com", "pw")
        Member.objects.filter(user=nobody).delete()
        nobody = User.objects.get(pk=nobody.pk)
        assert has_social_manager_access(_request(nobody, admin=True))
        assert has_social_archive_access(_request(nobody, admin=True))
        assert not has_social_manager_access(_request(nobody)) and not has_social_archive_access(_request(nobody))
        assert not has_social_calendar_access(_request(nobody))

    def it_refuses_a_signed_out_visitor():
        assert not has_social_manager_access(_request(AnonymousUser()))


def describe_the_decorators():
    @pytest.mark.parametrize(
        ("decorator", "message"),
        [
            (social_manager_required, b"Social Media Manager permission"),
            (social_archive_access_required, b"Social Archive Viewer permission"),
            (social_calendar_access_required, b"The Content Calendar is for active members."),
            (social_post_access_required, b"Social Media posts are for active members."),
        ],
    )
    def it_403s_with_its_reason_and_lets_the_holder_in(decorator, message):
        outsider = _user(status=Member.Status.INVITED)
        refused = decorator(_ok)(_request(outsider))
        assert refused.status_code == 403 and message in refused.content
        manager = _user(Cap.SOCIAL_MEDIA_MANAGER)
        assert decorator(_ok)(_request(manager)).content == b"in"
