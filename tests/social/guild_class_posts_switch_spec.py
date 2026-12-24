"""A guild with its class posts switched off gets no new ones (#1868); everyone else's carry on."""

from __future__ import annotations

from typing import Any

import pytest

from classes.factories import CategoryFactory
from classes.models import ClassOffering
from membership.models import Guild
from social import class_posts, uploads
from social.models import Submission
from social.tasks import refresh_class_posts, refresh_every_class
from tests.membership.factories import GuildFactory
from tests.social.cadence_spec import _ahead, _Bucket, _posts, _run

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def bucket(r2, monkeypatch) -> None:
    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)


def _class_of(guild: Guild | None, **fields: Any) -> ClassOffering:
    return _run([_ahead(40)], category=CategoryFactory(guild=guild), **fields)


def _refresh(offering: ClassOffering) -> None:
    """What a save of the class queues, then the daily refresh of every class."""
    refresh_class_posts.call(offering.class_record_id)
    refresh_every_class()


def it_makes_no_new_post_while_the_switch_is_off_and_makes_it_once_back_on():
    guild = GuildFactory(makes_class_posts=False)
    offering = _class_of(guild)
    _refresh(offering)
    assert not _posts(offering).exists()

    Guild.objects.filter(pk=guild.pk).update(makes_class_posts=True)
    _refresh(offering)
    assert _posts(offering).count() == 1


@pytest.mark.parametrize("status", [Submission.Status.INBOX, Submission.Status.SCHEDULED])
def it_leaves_a_post_already_made_in_place_and_following_its_class(status):
    guild = GuildFactory()
    offering = _class_of(guild)
    _refresh(offering)
    _posts(offering).update(status=status, scheduled_for=_ahead(30))
    Guild.objects.filter(pk=guild.pk).update(makes_class_posts=False)
    ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)

    _refresh(offering)

    [post] = _posts(offering)
    assert post.status == status and "$99" in post.caption


def it_still_posts_for_another_guild_no_guild_and_a_class_only_also_listed_under_it():
    off = GuildFactory(makes_class_posts=False)
    shared = _class_of(GuildFactory(), title="Lanternfold Wheel")
    shared.also_listed_under.add(CategoryFactory(guild=off))
    alone = _class_of(None, title="Pebblecrest Glazing")

    for offering in (shared, alone):
        _refresh(offering)
        assert _posts(offering).count() == 1


def it_says_why_in_the_refresh_log():
    offering = _class_of(GuildFactory(makes_class_posts=False))
    [key] = class_posts.keys_for(offering.class_record_id)
    assert class_posts.file_post(offering.class_record_id, key) == "its guild has class posts switched off, not filed"
