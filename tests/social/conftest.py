"""Shared fixtures for the Social Media tab's specs (#1457). R2 is the one external service, always stubbed."""

from __future__ import annotations

import pytest
from botocore.stub import Stubber
from django.test import Client

from membership.models import Member
from membership.services.provisioning import provision_user_for_member
from social import uploads

#: Every setting the private bucket needs; a blank one keeps the tab dark.
R2 = {
    "SOCIAL_R2_BUCKET_NAME": "plfog-social",
    "R2_ACCOUNT_ID": "acct",
    "R2_ACCESS_KEY_ID": "key-id",
    "R2_SECRET_ACCESS_KEY": "secret",
}


@pytest.fixture
def r2(settings):
    """The private bucket set, as it will be in production once it is created."""
    for name, value in R2.items():
        setattr(settings, name, value)
    return settings


@pytest.fixture
def dark(settings):
    """The private bucket not set, as production is today."""
    settings.SOCIAL_R2_BUCKET_NAME = ""
    return settings


@pytest.fixture
def stubbed(r2, monkeypatch):
    """A real client on the stubbed wire, so no request leaves the test."""
    real = uploads.client()
    monkeypatch.setattr(uploads, "client", lambda: real)
    with Stubber(real) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def signed_in(member: Member) -> Client:
    """A test client signed in as ``member`` (a linked User is made if needed)."""
    if member.user is None:
        provision_user_for_member(member)
        member.refresh_from_db()
    client = Client()
    client.force_login(member.user)
    return client


@pytest.fixture(autouse=True)
def cadence_live(monkeypatch) -> None:
    """Class post filing by the cadence is on, as production is once ``refile_class_posts --apply`` has run
    (#1551). The specs of the gate itself put the real check back (``cadence_spec``)."""
    from social import class_posts

    monkeypatch.setattr(class_posts, "cadence_live", lambda: True)
