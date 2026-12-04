"""factory-boy factories for the Social Media tab (#1457)."""

from __future__ import annotations

import uuid

import factory

from social.models import Asset, Submission
from tests.membership.factories import MemberFactory


class SubmissionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Submission

    submitted_by = factory.SubFactory(MemberFactory)
    caption = "Wheel night at Past Lives"


class AssetFactory(factory.django.DjangoModelFactory):
    """A 2 MB JPEG, first in its carousel, not yet uploaded."""

    class Meta:
        model = Asset

    submission = factory.SubFactory(SubmissionFactory)
    position = 0
    kind = Asset.Kind.PHOTO
    original_name = "IMG_0001.jpg"
    content_type = "image/jpeg"
    size_bytes = 2_000_000
    key = factory.LazyFunction(lambda: f"inbox/{uuid.uuid4().hex}.jpg")


def make_post(*, files: int = 1, **fields: object) -> Submission:
    """A complete submission (every file arrived) in carousel order, with ``fields`` set on it."""
    from django.utils import timezone

    submission: Submission = SubmissionFactory(**fields)
    for position in range(files):
        AssetFactory(
            submission=submission,
            position=position,
            original_name=f"IMG_{position + 1:04d}.jpg",
            uploaded_at=timezone.now(),
        )
    return submission
