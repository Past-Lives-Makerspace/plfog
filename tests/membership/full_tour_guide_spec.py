"""Full Tour Guide always comes with Limited Tour Guide (#1451), whichever way it is granted or revoked."""

from __future__ import annotations

import pytest

from membership.models import AdminCapability
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

LIMITED = AdminCapability.Capability.TOUR_GUIDE
FULL = AdminCapability.Capability.FULL_TOUR_GUIDE


def _held(member) -> set[str]:
    return set(member.admin_capabilities.values_list("capability", flat=True))


def describe_with_implied():
    def it_adds_limited_to_a_set_naming_full_and_leaves_any_other_set_alone():
        assert AdminCapability.with_implied({FULL}) == {FULL, LIMITED}
        assert AdminCapability.with_implied({LIMITED}) == {LIMITED}
        assert AdminCapability.with_implied(set()) == set()


def describe_sync_admin_capabilities():
    def it_grants_limited_with_full():
        member = MemberFactory()
        member.sync_admin_capabilities([FULL])
        assert _held(member) == {LIMITED, FULL}

    def it_keeps_limited_while_full_stays():
        member = MemberFactory()
        member.sync_admin_capabilities([FULL])
        member.sync_admin_capabilities([FULL])
        assert _held(member) == {LIMITED, FULL}

    def it_takes_full_alone_when_only_full_is_unticked():
        member = MemberFactory()
        member.sync_admin_capabilities([FULL])
        member.sync_admin_capabilities([LIMITED])
        assert _held(member) == {LIMITED}


def describe_set_admin_capability():
    def it_grants_limited_first_when_full_is_turned_on():
        member = MemberFactory()
        member.set_admin_capability(FULL, True)
        assert _held(member) == {LIMITED, FULL}

    def it_revokes_full_too_when_limited_is_turned_off():
        member = MemberFactory()
        member.set_admin_capability(FULL, True)
        member.set_admin_capability(LIMITED, False)
        assert _held(member) == set()

    def it_leaves_limited_when_full_alone_is_turned_off():
        member = MemberFactory()
        member.set_admin_capability(FULL, True)
        member.set_admin_capability(FULL, False)
        assert _held(member) == {LIMITED}
