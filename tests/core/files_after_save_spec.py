"""A replaced file leaves storage only once its row is written (#1821).

``core.files.delete_orphan_on_replace`` notes the old storage key from ``Model.save()``; the
``post_save`` receiver in ``core.signals`` deletes it after the write, through ``on_commit``.
A save the database refuses keeps the old file and the row still names it. Files go to the
throwaway MEDIA_ROOT the root conftest sets; every save here is a real one.
"""

from __future__ import annotations

import io
import logging
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from PIL import Image

from classes.factories import ClassOfferingFactory
from classes.models import ClassOffering
from membership.models import AnnouncementDraft, CommunityEvent, Guild, GuildAnnouncement
from tests.membership.factories import (
    AnnouncementDraftFactory,
    CommunityEventFactory,
    GuildFactory,
    MembershipPlanFactory,
)


def _upload(name: str, *, width: int = 40, height: int = 20) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "teal").save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


def _bannered(name: str = "Banner Guild") -> Guild:
    return GuildFactory(name=name, banner_image=_upload("banner.png"))


def _cropped_event() -> CommunityEvent:
    """An event with an 800 by 500 photo and a 400 by 225 box, so its cropped copy is cut."""
    return CommunityEventFactory(
        photo=_upload("flyer.png", width=800, height=500),
        hero_crop_x=100,
        hero_crop_y=50,
        hero_crop_w=400,
        hero_crop_h=225,
    )


def _refused(instance: object) -> None:
    """Save inside a savepoint the database refuses, as a failed request's save would be."""
    with pytest.raises(IntegrityError), transaction.atomic():
        instance.save()  # type: ignore[attr-defined]


def _guild_draft() -> AnnouncementDraft:
    MembershipPlanFactory()
    draft = AnnouncementDraftFactory(
        audience=AnnouncementDraft.Audience.GUILD,
        guild=GuildFactory(name="Zine Guild"),
        title="Call for zine pages",
        body="<p>Send us a page.</p>",
        discord_channel="none",
    )
    draft.image = _upload("zine-call.png")
    draft.save()
    return draft


@pytest.mark.django_db
def describe_a_save_the_database_refuses():
    def it_keeps_the_guild_banner_the_row_still_names():
        taken = GuildFactory(name="Taken Name")
        guild = _bannered()
        old = guild.banner_image.name

        guild.banner_image = _upload("new-banner.png")
        guild.name = taken.name  # the unique name refuses the write
        _refused(guild)

        assert default_storage.exists(old)
        assert Guild.objects.get(pk=guild.pk).banner_image.name == old

    def it_keeps_the_event_photo_and_its_cropped_copy():
        event = _cropped_event()
        old_photo, old_copy = event.photo.name, event.photo_cropped.name

        event.photo = _upload("next.png", width=800, height=500)
        event.ends_at = event.starts_at - timedelta(hours=1)  # ck_communityevent_end_after_start
        _refused(event)

        stored = CommunityEvent.objects.get(pk=event.pk)
        assert (stored.photo.name, stored.photo_cropped.name) == (old_photo, old_copy)
        assert default_storage.exists(old_photo)
        assert default_storage.exists(old_copy)

    def it_keeps_the_cropped_copy_when_only_the_box_moved():
        event = _cropped_event()
        old_copy = event.photo_cropped.name

        event.hero_crop_x, event.hero_crop_y, event.hero_crop_w, event.hero_crop_h = 0, 0, 300, 300
        event.ends_at = event.starts_at - timedelta(hours=1)
        _refused(event)

        assert CommunityEvent.objects.get(pk=event.pk).photo_cropped.name == old_copy
        assert default_storage.exists(old_copy)

    def it_deletes_nothing_when_the_next_save_leaves_the_file_unchanged(django_capture_on_commit_callbacks):
        taken = GuildFactory(name="Taken Name")
        guild = _bannered()
        old = guild.banner_image.name
        guild.banner_image = _upload("new-banner.png")
        guild.name = taken.name
        _refused(guild)

        guild.banner_image = old
        guild.name = "Banner Guild"
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            guild.save()

        assert callbacks == []
        assert default_storage.exists(old)
        assert Guild.objects.get(pk=guild.pk).banner_image.name == old


@pytest.mark.django_db
def describe_a_successful_replace():
    def it_deletes_the_old_file_after_the_commit_not_before(django_capture_on_commit_callbacks):
        guild = _bannered()
        old = guild.banner_image.name

        with django_capture_on_commit_callbacks(execute=True):
            guild.banner_image = _upload("new-banner.png")
            guild.save()
            assert default_storage.exists(old)

        assert not default_storage.exists(old)
        assert default_storage.exists(Guild.objects.get(pk=guild.pk).banner_image.name)

    def it_keeps_the_old_file_when_the_transaction_rolls_back(django_capture_on_commit_callbacks):
        guild = _bannered()
        old = guild.banner_image.name

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with transaction.atomic():
                guild.banner_image = _upload("new-banner.png")
                guild.save()
                transaction.set_rollback(True)

        assert callbacks == []
        assert default_storage.exists(old)
        assert Guild.objects.get(pk=guild.pk).banner_image.name == old

    def it_deletes_when_update_fields_names_the_file(django_capture_on_commit_callbacks):
        guild = _bannered()
        old = guild.banner_image.name

        with django_capture_on_commit_callbacks(execute=True):
            guild.banner_image = _upload("new-banner.png")
            guild.save(update_fields=["banner_image"])

        assert not default_storage.exists(old)

    def it_deletes_nothing_when_update_fields_leaves_the_file_out(django_capture_on_commit_callbacks):
        guild = _bannered()
        old = guild.banner_image.name

        with django_capture_on_commit_callbacks(execute=True):
            guild.banner_image = None
            guild.name = "Renamed Guild"
            guild.save(update_fields=["name"])

        assert default_storage.exists(old)
        assert Guild.objects.get(pk=guild.pk).banner_image.name == old

    def it_keeps_a_file_a_copied_row_still_shares(django_capture_on_commit_callbacks):
        guild = _bannered()
        shared = guild.banner_image.name
        copy = GuildFactory(name="Copied Guild")
        Guild.objects.filter(pk=copy.pk).update(banner_image=shared)

        with django_capture_on_commit_callbacks(execute=True):
            guild.banner_image = _upload("new-banner.png")
            guild.save()

        assert default_storage.exists(shared)

    def it_deletes_the_event_photo_and_its_replaced_cropped_copy(django_capture_on_commit_callbacks):
        event = _cropped_event()
        old_photo, old_copy = event.photo.name, event.photo_cropped.name

        with django_capture_on_commit_callbacks(execute=True):
            event.photo = _upload("next.png", width=800, height=500)
            event.save()

        assert not default_storage.exists(old_photo)
        assert not default_storage.exists(old_copy)


@pytest.mark.django_db(transaction=True)
def describe_with_no_transaction_open():
    """Requests are not atomic, so in production the delete runs right after the write."""

    def it_deletes_the_old_file_as_soon_as_the_row_is_written():
        guild = _bannered()
        old = guild.banner_image.name

        guild.banner_image = _upload("new-banner.png")
        guild.save()

        assert not default_storage.exists(old)

    def it_keeps_the_old_banner_when_the_database_refuses_the_save():
        # No savepoint here: a delete scheduled before the write would run at once and be caught.
        taken = GuildFactory(name="Taken Name")
        guild = _bannered()
        old = guild.banner_image.name

        guild.banner_image = _upload("new-banner.png")
        guild.name = taken.name
        with pytest.raises(IntegrityError):
            guild.save()

        assert default_storage.exists(old)
        assert Guild.objects.get(pk=guild.pk).banner_image.name == old

    def it_logs_a_storage_error_and_the_save_still_succeeds(monkeypatch, caplog):
        guild = _bannered()
        old = guild.banner_image.name

        def refuse(storage: FileSystemStorage, name: str) -> None:
            raise OSError("bucket unreachable")

        monkeypatch.setattr(FileSystemStorage, "delete", refuse)
        guild.banner_image = _upload("new-banner.png")
        with caplog.at_level(logging.ERROR, logger="django.db.backends.base"):
            guild.save()

        assert Guild.objects.get(pk=guild.pk).banner_image.name != old
        assert "bucket unreachable" in caplog.text


@pytest.mark.django_db
def describe_the_announcement_draft_image():
    def it_keeps_the_old_image_when_the_database_refuses_the_save():
        draft = _guild_draft()
        old = draft.image.name

        draft.image = _upload("second.png")
        draft.guild = None  # a guild audience needs its guild
        _refused(draft)

        assert default_storage.exists(old)
        assert AnnouncementDraft.objects.get(pk=draft.pk).image.name == old

    def it_removes_the_replaced_image_after_the_write(django_capture_on_commit_callbacks):
        draft = _guild_draft()
        old = draft.image.name

        with django_capture_on_commit_callbacks(execute=True):
            draft.image = _upload("second.png")
            draft.save()
            assert default_storage.exists(old)

        assert not default_storage.exists(old)

    def it_keeps_an_image_a_guild_post_still_shows(django_capture_on_commit_callbacks):
        draft = _guild_draft()
        shared = draft.image.name
        GuildAnnouncement.objects.create(guild=draft.guild, title=draft.title, body="x", image=shared)

        with django_capture_on_commit_callbacks(execute=True):
            draft.image = _upload("replacement.png")
            draft.save()

        assert default_storage.exists(shared)


@pytest.mark.django_db
def describe_a_class_save_refused_before_the_write():
    def it_keeps_the_banner_when_the_new_title_is_another_classes(django_capture_on_commit_callbacks):
        taken = ClassOfferingFactory(title="Wheel Throwing 101", slug="wheel-throwing")
        run = ClassOfferingFactory(title="Hand Building", slug="hand-building", category=taken.category)
        old = run.image.name

        run.image = _upload("new-banner.png")
        run.title = "wheel throwing 101"
        # Executed, so a delete scheduled before the refusal would run and be caught.
        with django_capture_on_commit_callbacks(execute=True), pytest.raises(ValidationError):
            run.save()

        assert default_storage.exists(old)
        assert ClassOffering.objects.get(pk=run.pk).image.name == old
