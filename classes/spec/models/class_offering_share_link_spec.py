"""BDD specs for a class preview's share link (#1433): Private or Anyone with the link, and Reset."""

from __future__ import annotations

import pytest
from django.urls import reverse

from classes.factories import ClassOfferingFactory
from classes.models import ClassOffering


def _shared() -> ClassOffering:
    offering = ClassOfferingFactory(status=ClassOffering.Status.DRAFT)
    offering.set_link_sharing(anyone_with_link=True)
    return offering


def describe_a_new_class():
    def it_starts_private_with_no_link(db):
        offering = ClassOfferingFactory()
        assert offering.share_token is None
        assert offering.is_shared_by_link is False
        assert offering.share_url == ""


def describe_set_link_sharing():
    def it_mints_a_random_token_when_switched_to_anyone(db):
        offering = _shared()
        offering.refresh_from_db()
        assert offering.is_shared_by_link is True
        assert len(offering.share_token) >= 40
        assert offering.share_token != str(offering.pk)

    def it_puts_the_token_in_an_absolute_link_without_the_class_number(db):
        offering = _shared()
        path = reverse("classes:class_shared_preview", kwargs={"token": offering.share_token})
        assert offering.share_url.startswith("http")
        assert offering.share_url.endswith(path)
        assert f"/{offering.pk}/" not in offering.share_url

    def it_clears_the_token_when_switched_to_private(db):
        offering = _shared()
        offering.set_link_sharing(anyone_with_link=False)
        offering.refresh_from_db()
        assert offering.share_token is None
        assert offering.share_url == ""

    def it_mints_a_new_token_when_switched_back_to_anyone(db):
        offering = _shared()
        old = offering.share_token
        offering.set_link_sharing(anyone_with_link=False)
        offering.set_link_sharing(anyone_with_link=True)
        offering.refresh_from_db()
        assert offering.share_token is not None
        assert offering.share_token != old

    def it_keeps_the_live_link_when_anyone_is_chosen_again(db):
        offering = _shared()
        live = offering.share_token
        offering.set_link_sharing(anyone_with_link=True)
        offering.refresh_from_db()
        assert offering.share_token == live

    def it_gives_every_class_its_own_token(db):
        assert _shared().share_token != _shared().share_token


def describe_reset_share_link():
    def it_swaps_the_token_for_a_new_one(db):
        offering = _shared()
        old = offering.share_token
        new = offering.reset_share_link()
        offering.refresh_from_db()
        assert offering.share_token == new
        assert new != old

    def it_refuses_while_private(db):
        offering = ClassOfferingFactory()
        with pytest.raises(ValueError, match="Private"):
            offering.reset_share_link()
        offering.refresh_from_db()
        assert offering.share_token is None


def describe_copies_start_private():
    def it_does_not_carry_the_link_into_a_duplicate(db):
        source = _shared()
        token = source.share_token
        copy = ClassOffering.objects.get(pk=source.pk).duplicate()
        assert copy.pk != source.pk
        assert copy.share_token is None
        source.refresh_from_db()
        assert source.share_token == token

    def it_does_not_carry_the_link_into_a_new_run(db):
        source = _shared()
        token = source.share_token
        run = ClassOffering.objects.get(pk=source.pk).duplicate_as_new_run()
        assert run.pk != source.pk
        assert run.share_token is None
        source.refresh_from_db()
        assert source.share_token == token
