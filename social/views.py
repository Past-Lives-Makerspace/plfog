"""Submit Content, the Social Media tab's page for members (#1457, part 2).

Three views, all behind :func:`hub.view_as.social_submit_access_required` (every active member,
and admins): the page, the start endpoint the page posts its JSON to, which records the
submission and returns a signed upload form per file, and the confirm endpoint the page posts
to once each file is in the bucket. The file itself never passes through here.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from hub.view_as import social_submit_access_required
from social import instagram_limits, uploads
from social.forms import SubmitContentForm
from social.models import Asset, Submission

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from membership.models import Member

#: Past Lives' Instagram account, named on the post preview.
INSTAGRAM_HANDLE = "pastlivesmakerspace"

#: The start endpoint's answer while the private bucket is not set (the page shows Submissions Open Soon).
CLOSED_MESSAGE = "Submissions open soon. Nothing was sent."

#: The confirm endpoint's answer when the bucket does not hold the file the browser said it sent.
NOT_ARRIVED_MESSAGE = "A file didn't finish uploading. Press Submit to send it again."


def _member(request: HttpRequest) -> Member:
    """The signed in member; the gate has already refused an account without one."""
    member: Member = request.user.member  # type: ignore[union-attr]
    return member


def _page_config() -> dict[str, Any]:
    """What the page's script reads: where to post, and Instagram's limits for the live counter."""
    from django.urls import reverse

    return {
        "startUrl": reverse("social:start"),
        "confirmUrl": reverse("social:confirm", kwargs={"pk": 0}),
        "maxCharacters": instagram_limits.MAX_CAPTION_CHARACTERS,
        "maxHashtags": instagram_limits.MAX_HASHTAGS,
        "maxMentions": instagram_limits.MAX_MENTIONS,
    }


@social_submit_access_required
def submit(request: HttpRequest) -> HttpResponse:
    """The Submit Content page, or Submissions Open Soon while the private bucket is not set."""
    return render(
        request,
        "social/submit.html",
        {
            "form": SubmitContentForm(),
            "storage_ready": uploads.is_configured(),
            "instagram_handle": INSTAGRAM_HANDLE,
            "config": _page_config(),
            "limits": {
                "files": instagram_limits.MAX_FILES_PER_POST,
                "characters": instagram_limits.MAX_CAPTION_CHARACTERS,
                "hashtags": instagram_limits.MAX_HASHTAGS,
                "mentions": instagram_limits.MAX_MENTIONS,
                "photo_mb": instagram_limits.MAX_RAW_PHOTO_BYTES // 1_000_000,
                "video_mb": instagram_limits.MAX_VIDEO_BYTES // 1_000_000,
                "video_min_seconds": instagram_limits.MIN_VIDEO_SECONDS,
                "video_max_minutes": instagram_limits.MAX_VIDEO_SECONDS // 60,
            },
            "accept": ",".join(sorted(instagram_limits.PHOTO_CONTENT_TYPES | instagram_limits.VIDEO_CONTENT_TYPES)),
        },
    )


@require_POST
@social_submit_access_required
def start(request: HttpRequest) -> HttpResponse:
    """Record a submission from the page's JSON and answer with a signed upload form per file.

    400 with a message for the member when the JSON is malformed or Instagram would refuse the
    post; 503 while the private bucket is not set, before anything is written.
    """
    if not uploads.is_configured():
        return JsonResponse({"error": CLOSED_MESSAGE}, status=503)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = None
    form = SubmitContentForm(data if isinstance(data, dict) else {})
    if not form.is_valid():
        return JsonResponse({"error": next(iter(form.errors.values()))[0]}, status=400)
    try:
        submission = Submission.start(
            member=_member(request),
            caption=form.cleaned_data["caption"],
            instagram_handles=form.cleaned_data["instagram_handles"],
            files=form.cleaned_data["chosen_files"],
        )
    except instagram_limits.InstagramLimitError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse({"submission": submission.pk, "uploads": submission.upload_forms()}, status=201)


@require_POST
@social_submit_access_required
def confirm(request: HttpRequest, pk: int) -> HttpResponse:
    """Check one file arrived in the bucket. Only the member who started the submission may; anyone else gets a 404."""
    asset = get_object_or_404(
        Asset.objects.select_related("submission"),
        pk=pk,
        submission__submitted_by=_member(request),
        submission__deleted_at__isnull=True,
    )
    try:
        asset.confirm_upload()
    except (uploads.UploadNotFound, uploads.UploadMismatch):
        return JsonResponse({"error": NOT_ARRIVED_MESSAGE}, status=400)
    except uploads.SocialStorageNotConfigured:
        return JsonResponse({"error": CLOSED_MESSAGE}, status=503)
    return JsonResponse({"complete": asset.submission.is_complete})
