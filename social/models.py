"""The Social Media tab's content library (#1457).

A :class:`Submission` is one thing a member wants posted: the files and the copy that go
with them. Its :class:`Asset` rows are the files, in carousel order, each uploaded by the
browser straight to the private social bucket (:mod:`social.uploads`), so a large video never
passes through the web process. This is the bronze layer of the tab: raw material as it
arrived. The Library, Posts and Archive build on it in later parts.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.db import models, transaction
from django.utils import timezone

from social import instagram_limits

if TYPE_CHECKING:
    from membership.models import Member


@dataclass(frozen=True)
class FileSpec:
    """One file a member is about to upload, as the browser describes it before sending it."""

    name: str
    content_type: str
    size_bytes: int
    #: A video's length, read by the browser; ``None`` for a photo.
    duration_seconds: float | None = None


class SubmissionManager(models.Manager["Submission"]):
    """Submissions not deleted. ``Submission.all_objects`` includes the deleted ones."""

    def get_queryset(self) -> models.QuerySet[Submission]:
        return super().get_queryset().filter(deleted_at__isnull=True)


class Submission(models.Model):
    """One thing a member sent in to be posted: files plus the copy for them."""

    class Status(models.TextChoices):
        INBOX = "inbox", "Inbox"
        LIBRARY = "library", "Library"

    submitted_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        related_name="social_submissions",
        help_text="The member who sent it in. Kept null if they are deleted, so the content survives.",
    )
    caption = models.TextField(blank=True, help_text="The post copy, as the member wrote it.")
    instagram_handles = models.JSONField(
        default=list,
        blank=True,
        help_text="Instagram handles to tag, without the @.",
    )
    class_offering = models.ForeignKey(
        "classes.ClassOffering",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_submissions",
        help_text="The class this content is about, if any.",
    )
    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_submissions",
        help_text="The guild this content is about, if any.",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.INBOX,
        help_text="Inbox is raw and unreviewed; Library is approved and ready to use.",
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When it was submitted.")
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when deleted. Deleted submissions are hidden but kept, so a delete can be undone.",
    )

    objects = SubmissionManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["status", "-created_at"],
                condition=models.Q(deleted_at__isnull=True),
                name="social_sub_live_status",
            ),
        ]

    def __str__(self) -> str:
        who = self.submitted_by.display_name if self.submitted_by else "a former member"
        return f"Submission {self.pk} from {who}"

    @classmethod
    def start(
        cls,
        *,
        member: Member,
        caption: str,
        instagram_handles: list[str],
        files: list[FileSpec],
    ) -> Submission:
        """Record a submission and its files before the browser uploads them.

        Every limit is checked before anything is written, so a refused submission leaves no rows.

        Raises:
            InstagramLimitError: Something Instagram would refuse; the message is for the member.
        """
        instagram_limits.check_file_count(len(files))
        instagram_limits.check_caption(caption, instagram_handles)
        kinds = [Asset.kind_for(spec) for spec in files]
        with transaction.atomic():
            submission = cls.objects.create(submitted_by=member, caption=caption, instagram_handles=instagram_handles)
            Asset.objects.bulk_create(
                Asset.for_spec(submission, position, spec, kind)
                for position, (spec, kind) in enumerate(zip(files, kinds, strict=True))
            )
        return submission

    def delete_softly(self) -> None:
        """Hide the submission and keep it, so a delete can be undone."""
        self.deleted_at = timezone.now()
        self.save(update_fields=["deleted_at"])

    def restore(self) -> None:
        """Undo :meth:`delete_softly`."""
        self.deleted_at = None
        self.save(update_fields=["deleted_at"])

    @property
    def is_complete(self) -> bool:
        """True once every file has arrived in the bucket."""
        return not self.assets.filter(uploaded_at__isnull=True).exists()

    def upload_forms(self) -> list[dict[str, Any]]:
        """One signed upload form per file, in carousel order, for the browser to post each file to.

        Returns:
            ``[{"asset": pk, "url": ..., "fields": {...}}, ...]``.

        Raises:
            SocialStorageNotConfigured: The private bucket or an R2 key is blank.
        """
        from social import uploads

        return [{"asset": asset.pk, **uploads.presign(asset)} for asset in self.assets.all()]

    def log_if_complete(self) -> None:
        """Record the submission in the site activity feed once its last file has arrived, and only once.

        The row is locked so two files confirmed at the same moment cannot both write it.
        """
        from django.contrib.contenttypes.models import ContentType

        from core.models import SiteActivity

        with transaction.atomic():
            Submission.objects.select_for_update().filter(pk=self.pk).first()
            if not self.is_complete:
                return
            logged = SiteActivity.objects.filter(
                kind=SiteActivity.Kind.SOCIAL_SUBMITTED,
                target_ct=ContentType.objects.get_for_model(Submission),
                target_id=self.pk,
            ).exists()
            if logged:
                return
            member = self.submitted_by
            SiteActivity.log(
                SiteActivity.Kind.SOCIAL_SUBMITTED,
                actor=member.user if member is not None else None,
                target=self,
                payload={"files": self.assets.count()},
            )


class Asset(models.Model):
    """One file of a submission, at its place in the carousel."""

    class Kind(models.TextChoices):
        PHOTO = "photo", "Photo"
        VIDEO = "video", "Video"

    submission = models.ForeignKey(
        Submission,
        on_delete=models.CASCADE,
        related_name="assets",
        help_text="The submission this file belongs to.",
    )
    position = models.PositiveSmallIntegerField(help_text="Its place in the carousel, from 0.")
    kind = models.CharField(max_length=5, choices=Kind.choices, help_text="Photo or video.")
    original_name = models.CharField(max_length=255, help_text="The file's name on the member's device.")
    content_type = models.CharField(max_length=50, help_text="The file type the browser declared.")
    size_bytes = models.PositiveBigIntegerField(help_text="The size the browser declared, in bytes.")
    duration_seconds = models.FloatField(
        null=True,
        blank=True,
        help_text="A video's length in seconds, as the browser read it. Blank for a photo.",
    )
    key = models.CharField(
        max_length=200,
        unique=True,
        help_text="Where the file lives in the private social bucket. Random, so it cannot be guessed.",
    )
    uploaded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the bucket confirmed the file arrived. Blank while it is still uploading.",
    )

    class Meta:
        ordering = ["submission", "position"]
        constraints = [
            models.UniqueConstraint(fields=["submission", "position"], name="social_asset_one_per_slot"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.position + 1} of submission {self.submission_id}"

    @staticmethod
    def kind_for(spec: FileSpec) -> Asset.Kind:
        """Decide photo or video from the declared type, and check it against Instagram's limits.

        Raises:
            InstagramLimitError: A file type, size or length Instagram would refuse.
        """
        if spec.content_type in instagram_limits.VIDEO_CONTENT_TYPES:
            if spec.duration_seconds is None:
                raise instagram_limits.InstagramLimitError(
                    f"Couldn't read how long '{spec.name}' is. Try a different video."
                )
            instagram_limits.check_video(spec.content_type, spec.size_bytes, spec.duration_seconds)
            return Asset.Kind.VIDEO
        instagram_limits.check_photo(spec.content_type, spec.size_bytes)
        return Asset.Kind.PHOTO

    @classmethod
    def for_spec(cls, submission: Submission, position: int, spec: FileSpec, kind: Asset.Kind) -> Asset:
        """An unsaved asset for one declared file, with a fresh random key in the inbox."""
        extension = spec.name.rsplit(".", 1)[-1].lower() if "." in spec.name else "bin"
        return cls(
            submission=submission,
            position=position,
            kind=kind,
            original_name=spec.name[:255],
            content_type=spec.content_type,
            size_bytes=spec.size_bytes,
            duration_seconds=spec.duration_seconds,
            key=f"inbox/{uuid.uuid4().hex}.{extension[:8]}",
        )

    def confirm_upload(self) -> None:
        """Mark this file uploaded once the bucket shows it arrived, then log the submission if it was the last.

        A file already confirmed is not checked again, so a retried confirm is harmless.

        Raises:
            UploadNotFound: Nothing is at the asset's key.
            UploadMismatch: The stored size differs from the declared size.
            SocialStorageNotConfigured: The private bucket or an R2 key is blank.
        """
        from social import uploads

        if self.uploaded_at is None:
            uploads.confirm(self)
        self.submission.log_if_complete()

    @property
    def max_bytes(self) -> int:
        """The most the bucket will accept for this file, enforced in the signed upload."""
        if self.kind == Asset.Kind.VIDEO:
            return instagram_limits.MAX_VIDEO_BYTES
        return instagram_limits.MAX_RAW_PHOTO_BYTES
