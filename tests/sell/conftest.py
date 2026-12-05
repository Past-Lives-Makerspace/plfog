"""Shared fixtures for Sell Your Work's specs (#1484)."""

from __future__ import annotations

import io

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from PIL import Image

from billing.models import BillingSettings
from membership.models import Member
from membership.services.provisioning import provision_user_for_member


@pytest.fixture
def piece_sales_on(db: None) -> None:
    """The Piece sales switch on, as an admin turns it on from the Billing Settings tab."""
    BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})


def photo(name: str = "IMG_0001.jpg", color: tuple[int, int, int] = (200, 50, 50)) -> SimpleUploadedFile:
    """A small real JPEG, as a phone's upload arrives once the browser has posted it."""
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


def user_of(member: Member) -> User:
    """``member``'s User, made and linked if they have none yet."""
    if member.user is None:
        provision_user_for_member(member)
        member.refresh_from_db()
    assert member.user is not None
    return member.user


def signed_in(member: Member) -> Client:
    """A test client signed in as ``member``."""
    client = Client()
    client.force_login(user_of(member))
    return client


def no_member_client() -> Client:
    """Signed in as an account with no member record."""
    user = User.objects.create_user("unlinked_quillon", "unlinked_quillon@example.com", "pw")
    Member.objects.filter(user=user).delete()
    client = Client()
    client.force_login(user)
    return client
