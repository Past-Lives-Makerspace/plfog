"""Submit Content, the Social Media tab's page for members (#1457, part 2), with My Submissions (part 3).

Every view is behind :func:`hub.view_as.social_submit_access_required` (every active member,
and admins): the page, the start endpoint the page posts its JSON to, which records the
submission and returns a signed upload form per file, and the confirm endpoint the page posts
to once each file is in the bucket. The file itself never passes through here.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from hub.view_as import social_submit_access_required
from social import instagram_limits, uploads
from social.cards import PostCard, cards_for
from social.forms import MemberEditForm, SubmitContentForm
from social.models import Asset, FileOrderError, Submission, SubmissionStatusError
from social.tabs import social_tabs

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from membership.models import Member

#: The start endpoint's answer while the private bucket is not set (the page shows Submissions Open Soon).
CLOSED_MESSAGE = "Submissions open soon. Nothing was sent."

#: A member opening the edit page of a post already on Instagram.
POSTED_MESSAGE = "That post is already on Instagram, so it can't be edited."

#: A member's edit saved straight away (in the Inbox, or a declined one sent back to it).
SAVED_MESSAGE = "Saved. It's with the social media team."

#: A member's edit of a scheduled post, waiting for the team.
CHANGE_SENT_MESSAGE = "Sent to the social media team. The calendar keeps the current version until they approve it."

#: A member's delete that took the post away at once (in the Inbox, or a declined one).
DELETED_MESSAGE = "Deleted. It won't be posted."

#: A member's delete of a scheduled post, waiting for the team.
DELETE_SENT_MESSAGE = "Sent to the social media team. The post stays on the calendar until they approve deleting it."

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
            **social_tabs(request, "submit"),
            "mine": _my_submissions(_member(request)),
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


#: How many of a member's own submissions My Submissions lists, newest first.
MY_SUBMISSIONS_SHOWN = 30


def _my_submissions(member: Member) -> list[PostCard]:
    """The member's own complete submissions, newest first, as cards (their own files, signed)."""
    mine = Submission.objects.complete().filter(submitted_by=member).order_by("-created_at").for_cards()
    return cards_for(mine[:MY_SUBMISSIONS_SHOWN])


@social_submit_access_required
def edit_mine(request: HttpRequest, pk: int) -> HttpResponse:
    """A member's edit of their own submission: caption, handles, carousel order and removing files.

    Anyone else's submission is a 404. In the Inbox the edit applies at once; a declined one goes
    back to the Inbox; a scheduled one becomes a change request the team approves or declines, and
    the Content Calendar keeps the current version until then. A posted one is already on Instagram
    and cannot be edited.
    """
    member = _member(request)
    submission = get_object_or_404(
        Submission.objects.complete().filter(submitted_by=member).prefetch_related("assets"), pk=pk
    )
    if submission.status == Submission.Status.POSTED:
        messages.error(request, POSTED_MESSAGE)
        return redirect("social:submit")
    if request.method == "POST":
        form = MemberEditForm(request.POST)
        if form.is_valid():
            try:
                change = submission.edit_by_submitter(
                    member,
                    form.cleaned_data["caption"],
                    form.cleaned_data["instagram_handles"],
                    form.cleaned_data["order"],
                )
            except (instagram_limits.InstagramLimitError, FileOrderError) as error:
                form.add_error(None, str(error))
            except SubmissionStatusError as error:
                messages.error(request, str(error))
                return redirect("social:submit")
            else:
                messages.success(request, CHANGE_SENT_MESSAGE if change is not None else SAVED_MESSAGE)
                return redirect(f"{reverse('social:submit')}#my-submissions")
    else:
        form = _edit_form_for(submission)
    [card] = cards_for([submission])
    order = [int(part) for part in str(form["order"].value() or "").split(",") if part.isdigit()]
    slides = {slide.asset.pk: slide for slide in card.slides}
    return render(
        request,
        "social/edit_mine.html",
        {
            **social_tabs(request, "submit"),
            "form": form,
            "submission": submission,
            "files": [
                {"id": pk, "name": slides[pk].asset.original_name, "url": slides[pk].url, "video": slides[pk].is_video}
                for pk in order
                if pk in slides
            ],
        },
    )


@require_POST
@social_submit_access_required
def delete_mine(request: HttpRequest, pk: int) -> HttpResponse:
    """A member's delete of their own submission (``Submission.delete_by_submitter``). Anyone else's is a 404."""
    member = _member(request)
    submission = get_object_or_404(Submission.objects.complete().filter(submitted_by=member), pk=pk)
    try:
        change = submission.delete_by_submitter(member)
    except SubmissionStatusError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, DELETE_SENT_MESSAGE if change is not None else DELETED_MESSAGE)
    return redirect(f"{reverse('social:submit')}#my-submissions")


def _edit_form_for(submission: Submission) -> MemberEditForm:
    """The edit form filled with what the member last wrote: their pending change, if there is one."""
    change = submission.pending_change
    source = change if change is not None else submission
    order = change.asset_order if change is not None else [asset.pk for asset in submission.assets.all()]
    return MemberEditForm(
        initial={
            "caption": source.caption,
            "instagram_handles": " ".join(source.instagram_handles),
            "order": ",".join(str(pk) for pk in order),
        }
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
