"""The Financials fixture the specs about amounts share (#1892)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from membership.models import AdminCapability, Member

if TYPE_CHECKING:
    from django.contrib.auth.models import User


def give_financials(user: User) -> User:
    """``user``, whose member now holds Financials, written past the grant rule as a fixture may be."""
    member = Member.objects.get(user=user)
    member.admin_capabilities.get_or_create(capability=AdminCapability.Capability.FINANCIALS)
    return user
