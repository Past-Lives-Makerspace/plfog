"""The Social Media tab's team side (#1457, part 3): Inbox, Content Calendar, the post page and Archive.

Who sees what:

- Inbox and every move on a post (schedule, reschedule, unschedule, decline, edit, boost, mark
  posted): Social Media Managers and admins (:func:`hub.view_as.social_manager_required`).
- Content Calendar: every active member too, read only (:func:`hub.view_as.social_calendar_access_required`).
  A member opens a calendar post's page (scheduled or posted), downloads its files and copies its
  caption, so they can print a post or a flyer; never a button that changes anything, and never a
  word about boosting. Inbox and Declined posts, and their files, stay the team's.
- Settings: Social Media Managers and admins. The rules posts are dated and boosted by, and the
  monthly boost budget, the one number the team changes there.
- Archive: the team and Archive Viewers (:func:`hub.view_as.social_archive_access_required`), who
  open and download posted posts only.

Each move is one model method (:class:`social.models.Submission`); a view parses the form, calls
it and lands back where the team member was, with a toast.
"""

from __future__ import annotations

import datetime
import tempfile
from collections import OrderedDict
from urllib.parse import urlencode
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from hub.view_as import (
    has_social_archive_access,
    has_social_calendar_access,
    has_social_manager_access,
    social_archive_access_required,
    social_calendar_access_required,
    social_manager_required,
    social_post_access_required,
)
from social import instagram_limits, meta, month_builds, uploads
from social.cards import cards_for
from social.class_calendar import tiles_between as class_calendar_tiles
from social.content_calendar import WEEKDAY_HEADERS, Month
from social.forms import (
    SquarePhotoForm,
    BoostForm,
    CaptionForm,
    DeclineChangeForm,
    MarkPostedForm,
    MonthlyBudgetForm,
    PostTimeForm,
    ScheduleForm,
)
from social.schedule import post_times, rules
from social.models import (
    Asset,
    ChangeRequestStatusError,
    MonthBuild,
    SocialSettings,
    Submission,
    SubmissionChange,
    SubmissionStatusError,
)
from social.tabs import social_tabs

if TYPE_CHECKING:
    from django.forms import Form
    from django.http import HttpRequest, HttpResponse

    from classes.models import ClassOffering
    from membership.models import Member


def _member(request: HttpRequest) -> Member:
    """The member pressing the button; a Social Media Manager always has one, and an admin's user is linked to one."""
    member: Member = request.user.member  # type: ignore[union-attr]
    return member


def _back(request: HttpRequest, default: str) -> HttpResponseRedirect:
    """Back to the posted ``next`` when it is a path on this site, else to ``default``."""
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return HttpResponseRedirect(next_url)
    return HttpResponseRedirect(default)


def _first_error(form: Form) -> str:
    """The form's first message, for the toast."""
    return str(next(iter(form.errors.values()))[0])


def _visible(request: HttpRequest) -> Any:
    """The posts this viewer may open and download from: every complete one for the team; the
    calendar's (scheduled and posted) for a member, plus their own at any stage, so My Submissions
    opens in the popup too; posted ones for an Archive Viewer. Anyone else's Inbox and Declined
    files stay the team's."""
    if has_social_manager_access(request):
        return Submission.objects.complete()
    own = Submission.objects.complete().filter(submitted_by=getattr(request.user, "member", None))
    if has_social_calendar_access(request):
        return Submission.objects.on_calendar() | own
    return Submission.objects.complete().filter(status=Submission.Status.POSTED) | own


@social_manager_required
def inbox(request: HttpRequest) -> HttpResponse:
    """The Inbox: every complete submission waiting for the team, newest first, each as its preview card.

    ``?show=declined`` lists the declined ones instead, each with Move to Inbox.
    """
    declined = request.GET.get("show") == "declined"
    submissions = Submission.objects.declined() if declined else Submission.objects.inbox()
    cards = cards_for(submissions.for_cards())
    return render(
        request,
        "social/inbox.html",
        {
            **social_tabs(request, "inbox"),
            "cards": [
                {
                    "card": card,
                    "caption_form": CaptionForm.for_submission(card.submission, prefix=f"caption-{card.submission.pk}"),
                    "boost_form": BoostForm.for_submission(card.submission),
                    "suggested_day": card.submission.suggested_day,
                    "build": None if declined else month_builds.status_of_post(card.submission),
                }
                for card in cards
            ],
            "change_requests": [] if declined else cards_for(Submission.objects.with_pending_change().for_cards()),
            "declined": declined,
            "declined_count": 0 if declined else Submission.objects.declined().count(),
            "today": timezone.localdate(),
            "max_characters": instagram_limits.MAX_CAPTION_CHARACTERS,
        },
    )


@social_calendar_access_required
def content_calendar(request: HttpRequest) -> HttpResponse:
    """The Content Calendar: a month of scheduled posts, a thumbnail on each day, then the same posts as a list.

    Every member sees it; only the team gets the Boosted badges and can drag a post to another day.
    While the Meta keys are blank it says auto posting is off (#1545).
    """
    today = timezone.localdate()
    month = Month.parse(request.GET.get("month"), today)
    scheduled = Submission.objects.on_calendar_between(month.grid_first, month.grid_last).for_cards()
    cards = cards_for(scheduled)
    in_month = [card for card in cards if card.submission.scheduled_for.month == month.first.month]  # type: ignore[union-attr]
    # The day a phone's day panel opens on: today in this month, else the month's first day with a post, else the 1st.
    if today.year == month.first.year and today.month == month.first.month:
        selected_day = today
    else:
        post_days = [card.submission.scheduled_for for card in in_month if card.submission.scheduled_for]
        selected_day = min(post_days, default=month.first)
    return render(
        request,
        "social/calendar.html",
        {
            **social_tabs(request, "calendar"),
            "month": month,
            "headers": WEEKDAY_HEADERS,
            "days": month.days(cards, today),
            "listed": in_month,
            "selected_day": selected_day,
            "today": today,
            "this_month": Month.parse(None, today),
            "can_manage": has_social_manager_access(request),
            "budget": _budget(month.first) if has_social_manager_access(request) else None,
            "autopost_on": meta.is_configured() and SocialSettings.publishing_is_on(),
        },
    )


@social_calendar_access_required
def class_calendar(request: HttpRequest) -> HttpResponse:
    """The Class Calendar (Morlock, 2026-12-09): the Content Calendar's month grid with every public class
    session on the day it meets, then the month's sessions as a list.

    Read only for everyone who sees the Content Calendar. A day holds every class meeting on it.
    """
    today = timezone.localdate()
    month = Month.parse(request.GET.get("month"), today)
    tiles = class_calendar_tiles(month.grid_first, month.grid_last)
    in_month = [tile for tile in tiles if tile.day.month == month.first.month]
    if today.year == month.first.year and today.month == month.first.month:
        selected_day = today
    else:
        selected_day = min((tile.day for tile in in_month), default=month.first)
    return render(
        request,
        "social/class_calendar.html",
        {
            **social_tabs(request, "classes"),
            "month": month,
            "headers": WEEKDAY_HEADERS,
            "days": month.days(tiles, today, day_of=lambda tile: tile.day),
            "listed": in_month,
            "selected_day": selected_day,
            "today": today,
            "this_month": Month.parse(None, today),
        },
    )


@dataclass(frozen=True)
class Budget:
    """A month's boost spend on the calendar against the monthly budget, for the team."""

    spent_cents: int
    budget_cents: int

    @property
    def over(self) -> bool:
        return self.spent_cents > self.budget_cents

    @property
    def spent(self) -> str:
        return f"${self.spent_cents / 100:,.2f}"

    @property
    def budget(self) -> str:
        return f"${self.budget_cents / 100:,.2f}"

    @property
    def left(self) -> str:
        return f"${abs(self.budget_cents - self.spent_cents) / 100:,.2f}"


def _budget(first: datetime.date) -> Budget:
    """The month starting ``first``: what the calendar's boosts spend in it, and the budget."""
    return Budget(
        Submission.objects.boost_spend_in_month(first.year, first.month),
        SocialSettings.current().monthly_boost_budget_cents,
    )


@social_manager_required
def settings(request: HttpRequest) -> HttpResponse:
    """The Settings tab: the monthly boost budget, which a manager changes here, and every rule
    posts are dated and boosted by (``social.schedule``), shown from the numbers the calendar uses."""
    current = SocialSettings.current()
    if request.method == "POST":
        form = MonthlyBudgetForm(request.POST)
        if form.is_valid():
            current.set_monthly_boost_budget(form.cents, by=_member(request))
            messages.success(request, f"Monthly boost budget set to ${form.cents / 100:,.2f}.")
            return redirect("social:settings")
        messages.error(request, _first_error(form))
    else:
        cents = current.monthly_boost_budget_cents
        # Whole dollars show as 400, not 400.0; a budget with cents keeps them.
        form = MonthlyBudgetForm(initial={"monthly_budget": cents // 100 if cents % 100 == 0 else cents / 100})
    today = timezone.localdate()
    return render(
        request,
        "social/settings.html",
        {
            **social_tabs(request, "settings"),
            "form": form,
            "current": current,
            "this_month": _budget(today.replace(day=1)),
            "today": today,
            "rules": rules(),
            "post_times": post_times(),
        },
    )


@social_archive_access_required
def archive(request: HttpRequest) -> HttpResponse:
    """The Archive: everything posted, grouped by the month it was posted, newest first."""
    cards = cards_for(Submission.objects.complete().posted().for_cards())
    months: OrderedDict[datetime.date, list[Any]] = OrderedDict()
    for card in cards:
        posted = timezone.localtime(card.submission.posted_at).date()  # type: ignore[arg-type]
        months.setdefault(posted.replace(day=1), []).append(card)
    return render(
        request,
        "social/archive.html",
        {**social_tabs(request, "archive"), "months": list(months.items())},
    )


@social_post_access_required
def post(request: HttpRequest, pk: int) -> HttpResponse:
    """One post, built for the person sharing it by hand: its files to download in carousel order,
    Copy Caption, and for the team Reschedule, Unschedule, Boost and Mark as Posted.

    A member may open a post on the calendar (scheduled or posted) and their own at any stage, an
    Archive Viewer a posted one; any other is a 404 to them. Both download its files and copy its caption, so a member can print
    a post or a flyer; neither sees a control that changes anything, nor a word about boosting.
    """
    submission = get_object_or_404(_visible(request).for_cards(), pk=pk)
    [card] = cards_for([submission])
    total_bytes = sum(asset.size_bytes for asset in submission.assets.all())
    manager = has_social_manager_access(request)
    scheduled = submission.status == Submission.Status.SCHEDULED
    on_calendar = submission.status in (Submission.Status.SCHEDULED, Submission.Status.POSTED)
    if not on_calendar:
        tab = "inbox"
    elif submission.status == Submission.Status.POSTED and has_social_archive_access(request):
        tab = "archive"
    else:
        tab = "calendar"
    # ?popup=1 is the post popup, opened from the Content Calendar or My Submissions: the same post,
    # without the page around it, and every form sends you back to the page you opened it from (?return=).
    popup = request.GET.get("popup") == "1"
    return_to = request.GET.get("return", "")
    if not (popup and return_to and url_has_allowed_host_and_scheme(return_to, allowed_hosts={request.get_host()})):
        return_to = request.path
    return render(
        request,
        "social/post_popup.html" if popup else "social/post.html",
        {
            **social_tabs(request, tab),
            "popup": popup,
            "return_to": return_to,
            "time_form": (PostTimeForm(initial={"at": submission.post_time}) if manager and scheduled else None),
            "card": card,
            "share": _share_config(submission) if on_calendar else None,
            "submission": submission,
            "can_zip": 1 < len(card.slides) and total_bytes <= uploads.MAX_ZIP_BYTES,
            "can_manage": manager,
            "build": month_builds.status_of_post(submission) if manager else None,
            "boost_form": (
                BoostForm.for_submission(submission)
                if manager and submission.status != Submission.Status.DECLINED
                else None
            ),
            "schedule_form": ScheduleForm(initial={"day": submission.scheduled_for}) if manager and scheduled else None,
            "posted_form": (
                MarkPostedForm()
                if manager and submission.status in (Submission.Status.SCHEDULED, Submission.Status.POSTED)
                else None
            ),
            "caption_form": (
                CaptionForm.for_submission(submission, prefix="caption")
                if manager and submission.status in (Submission.Status.INBOX, Submission.Status.SCHEDULED)
                else None
            ),
            "change": _change_view(submission, card) if manager else None,
            "layout_url": (
                reverse("social:layout", kwargs={"pk": submission.pk}) if manager and submission.has_layout else None
            ),
            "decline_change_form": DeclineChangeForm() if manager else None,
            "today": timezone.localdate(),
        },
    )


def _change_view(submission: Submission, card: Any) -> dict[str, Any] | None:
    """The pending change beside the current version, for the team's side by side: the request and
    its proposed files in order (each with the card's signed link), or None with no pending change."""
    change = submission.pending_change
    if change is None:
        return None
    slides = {slide.asset.pk: slide for slide in card.slides}
    return {"request": change, "slides": [slides[asset.pk] for asset in change.proposed_assets]}


def _share_config(submission: Submission) -> dict[str, Any]:
    """What the post page's Share button reads (``static/js/social_share.js``): the caption it copies
    first, and each file in carousel order, fetched through the members-gated ``social:download``."""
    return {
        "caption": submission.caption_to_copy,
        "files": [
            {
                "url": reverse("social:download", kwargs={"pk": asset.pk}),
                "name": asset.download_name,
                "type": asset.content_type,
            }
            for asset in submission.assets.all()
        ],
    }


@social_post_access_required
def download(request: HttpRequest, pk: int) -> HttpResponse:
    """One file, as a download: a redirect to a fresh short-lived signed link that saves it under its carousel name."""
    asset = get_object_or_404(Asset.objects.filter(submission__in=_visible(request)), pk=pk)
    return redirect(uploads.view_url(asset, download=True))


@social_post_access_required
def download_all(request: HttpRequest, pk: int) -> FileResponse:
    """Every file of a post in one zip, in carousel order. 404 for a post too big to zip here (long videos)."""
    submission = get_object_or_404(_visible(request).prefetch_related("assets"), pk=pk)
    assets = list(submission.assets.all())
    if sum(asset.size_bytes for asset in assets) > uploads.MAX_ZIP_BYTES:
        raise Http404("Too big to zip; download the files one by one.")
    # On disk past 20 MB, so a carousel of large photos never sits in memory whole.
    spool = tempfile.SpooledTemporaryFile(max_size=20 * 1000 * 1000)  # noqa: SIM115 — FileResponse closes it
    uploads.write_zip(assets, spool)
    spool.seek(0)
    name = f"past-lives-post-{submission.pk}.zip"
    response = FileResponse(spool, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


def _move(
    request: HttpRequest, pk: int, default: str, act: Any, done: str, day: datetime.date | None = None
) -> HttpResponse:
    """Run one move on a submission and land back with a toast; a stale page gets the model's message.

    A move onto ``day`` that leaves the day shared adds a warning: one post a day is the aim.
    """
    submission = get_object_or_404(Submission.objects.complete(), pk=pk)
    try:
        with transaction.atomic():
            act(submission)
    except SubmissionStatusError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, done)
        if day is not None and Submission.posts_on(day).count() > 1:
            messages.warning(
                request,
                f"{day:%A, %B} {day.day} shares two posts. One a day is better; if they stay together, "
                "make sure they won't compete (not two boosted classes for the same crowd).",
            )
    return _back(request, default)


@require_POST
@social_manager_required
def schedule(request: HttpRequest, pk: int) -> HttpResponse:
    """Schedule an Inbox submission for a day, with an optional boost; it moves to the Content Calendar."""
    form, boost = ScheduleForm(request.POST), BoostForm(request.POST)
    for checked in (form, boost):
        if not checked.is_valid():
            messages.error(request, _first_error(checked))
            return _back(request, reverse("social:inbox"))
    day: datetime.date = form.cleaned_data["day"]

    def act(submission: Submission) -> None:
        submission.schedule(day, by=_member(request))
        submission.set_boost(
            boost.budget_cents, boost.cleaned_data["boost_starts_on"], boost.cleaned_data["boost_ends_on"]
        )

    return _move(
        request,
        pk,
        reverse("social:inbox"),
        act,
        f"Scheduled for {day:%A, %B} {day.day}. It's on the Content Calendar.",
        day,
    )


@require_POST
@social_manager_required
def boost(request: HttpRequest, pk: int) -> HttpResponse:
    """Set, change or clear a post's boost budget and schedule. Managers only; no member ever sees it."""
    form = BoostForm(request.POST)
    here = reverse("social:post", kwargs={"pk": pk})
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, here)
    return _move(
        request,
        pk,
        here,
        lambda submission: submission.set_boost(
            form.budget_cents, form.cleaned_data["boost_starts_on"], form.cleaned_data["boost_ends_on"]
        ),
        "Boost saved.",
    )


@require_POST
@social_manager_required
def reschedule(request: HttpRequest, pk: int) -> HttpResponse:
    """Move a scheduled post to another day: the post page's Move, or a drag on the Content Calendar (``next``)."""
    form = ScheduleForm(request.POST)
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, reverse("social:post", kwargs={"pk": pk}))
    day: datetime.date = form.cleaned_data["day"]
    return _move(
        request,
        pk,
        reverse("social:post", kwargs={"pk": pk}),
        lambda submission: submission.reschedule(day),
        f"Moved to {day:%A, %B} {day.day}.",
        day,
    )


@require_POST
@social_manager_required
def unschedule(request: HttpRequest, pk: int) -> HttpResponse:
    """Take a post off the Content Calendar, back to the Inbox."""
    return _move(request, pk, reverse("social:inbox"), Submission.unschedule, "Back in the Inbox.")


@require_POST
@social_manager_required
def decline(request: HttpRequest, pk: int) -> HttpResponse:
    """Set an Inbox submission aside. Nothing is deleted; it waits under Declined."""
    return _move(
        request,
        pk,
        reverse("social:inbox"),
        lambda submission: submission.decline(by=_member(request)),
        "Declined. It's kept under Declined if you change your mind.",
    )


@require_POST
@social_manager_required
def reopen(request: HttpRequest, pk: int) -> HttpResponse:
    """Move a declined submission back to the Inbox."""
    return _move(request, pk, f"{reverse('social:inbox')}?show=declined", Submission.reopen, "Moved back to the Inbox.")


@require_POST
@social_manager_required
def edit_caption(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the team's edit of the caption and the handles to tag, held to Instagram's limits."""
    prefix = request.POST.get("prefix", "caption")
    form = CaptionForm(request.POST, prefix=prefix)
    default = reverse("social:inbox")
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, default)
    return _move(
        request,
        pk,
        default,
        lambda submission: submission.edit_caption(
            form.cleaned_data["caption"], form.cleaned_data["instagram_handles"]
        ),
        "Caption saved.",
    )


def _layout_popup(request: HttpRequest) -> tuple[bool, str, bool]:
    """Edit Layout's popup parameters: in the popup, the page it returns to (this site's only, else ""), and
    whether a save goes back to that page itself (``done=return``, from an Inbox card, #1551) rather than
    to the post's popup."""
    params = request.POST if request.method == "POST" else request.GET
    popup = params.get("popup") == "1"
    return_to = params.get("return", "")
    if not (return_to and url_has_allowed_host_and_scheme(return_to, allowed_hosts={request.get_host()})):
        return_to = ""
    return popup, return_to, popup and bool(return_to) and params.get("done") == "return"


@social_manager_required
def layout(request: HttpRequest, pk: int) -> HttpResponse:
    """Edit Layout (Morlock, 2026-12-05): pick the class's best square photo and drag its square.

    The choice belongs to the class, so its post, its monthly catalog page and its flier all follow.
    Saving redraws this post at once and queues the rest; a post already on Instagram is not offered.

    From the Content Calendar it opens inside the post popup (``?popup=1``, and ``popup`` on the form,
    with ``return`` naming the calendar page): a mistake shows in the popup, and a save answers with the
    post's popup, redrawn, so the calendar never goes away. From an Inbox card (#1551) it opens in the same
    popup with ``done=return``, and a save answers 204 with ``X-Social-Go`` naming the Inbox, which the
    popup's script loads, toast and redrawn card included. On its
    own page it works with toasts.
    """
    from classes.models import ClassImage
    from social import class_posts
    from social.render import slides

    submission = get_object_or_404(
        Submission.objects.complete().filter(
            plan_kind=Submission.PlanKind.SINGLE, class_offering__isnull=False, plan_month__isnull=False
        ),
        pk=pk,
    )
    # The filter above rules out a missing run or month; the casts say so to the type checker.
    offering = cast("ClassOffering", submission.class_offering)
    popup, return_to, done_returns = _layout_popup(request)
    here = reverse("social:post", kwargs={"pk": pk})
    post_url = f"{here}?{urlencode({'popup': '1', 'return': return_to})}" if popup else here
    if submission.status == Submission.Status.POSTED:
        if not popup:
            messages.error(request, "This post is already on Instagram, so its layout can't change.")
        return redirect(post_url)
    record = offering.class_record
    gallery = record.square_photo_choices()
    form = SquarePhotoForm(request.POST or None, choices=[image.pk for image in gallery])
    error = ""
    if request.method == "POST":
        if not form.is_valid():
            error = _first_error(form)
        else:
            image = ClassImage.objects.get(pk=form.cleaned_data["photo"]) if form.cleaned_data["photo"] else None
            try:
                record.set_square_photo(
                    image, form.cleaned_data["x"], form.cleaned_data["y"], form.cleaned_data["size"]
                )
            except ValueError as problem:
                error = str(problem)
            else:
                class_posts.redraw_for_square(record.pk, submission.post_key)
                if not popup or done_returns:
                    messages.success(request, "Layout saved. The slides are redrawn.")
                if done_returns:
                    # The popup's script sends the browser there; a redirect would be followed by the background
                    # request itself, which would show the toast to nobody.
                    return HttpResponse(status=204, headers={"X-Social-Go": return_to})
                return redirect(post_url)
        if error and not popup:
            messages.error(request, error)
            error = ""
    banner_run = record.square_banner_run()
    photos = (
        [{"value": SquarePhotoForm.BANNER, "url": banner_run.image.url, "label": "Banner photo"}] if banner_run else []
    ) + [
        {"value": str(image.pk), "url": image.image.url, "label": image.alt_text or f"Gallery photo {n}"}
        for n, image in enumerate(gallery, start=1)
    ]
    # The framed slide beside the cropper reads as the real one: its dates, instructor and price lines.
    post = class_posts.post_for(submission)
    slide_facts = (
        [class_posts.when_line(post.runs), slides.taught_by(post.who), f"({post.cost})"] if post is not None else []
    )
    slide_title = post.title if post is not None else record.title
    box = record.square_box
    chosen = str(record.square_photo_id) if record.square_photo_id else SquarePhotoForm.BANNER
    # The photo the cropper opens on is in the page itself, so it shows before the script runs; a choice
    # whose photo is gone (no banner any more) opens on the first photo there is.
    chosen_url = next((p["url"] for p in photos if p["value"] == chosen), photos[0]["url"] if photos else "")
    return render(
        request,
        "social/post_layout_popup.html" if popup else "social/post_layout.html",
        {
            **social_tabs(request, "calendar"),
            "submission": submission,
            "record": record,
            "photos": photos,
            "chosen": chosen,
            "chosen_url": chosen_url,
            "slide_facts": slide_facts,
            "slide_title": slide_title,
            "done_returns": done_returns,
            "box": {"x": box[0], "y": box[1], "size": box[2]} if box else None,
            "popup": popup,
            "return_to": return_to,
            "post_url": post_url,
            "form_action": reverse("social:layout", kwargs={"pk": pk}),
            "error": error,
        },
    )


@require_POST
@social_manager_required
def set_time(request: HttpRequest, pk: int) -> HttpResponse:
    """Choose the time a scheduled post goes out; an empty time, or the recommended one, means recommended."""
    form = PostTimeForm(request.POST)
    here = reverse("social:post", kwargs={"pk": pk})
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, here)
    at: datetime.time | None = form.cleaned_data["at"]
    return _move(
        request,
        pk,
        here,
        lambda submission: submission.set_post_time(at),
        f"Posting at {at:%-I:%M %p}." if at else "Posting at the recommended time.",
    )


@require_POST
@social_manager_required
def mark_posted(request: HttpRequest, pk: int) -> HttpResponse:
    """Record that a scheduled post went out on Instagram (the Posted tick; a link is optional)."""
    form = MarkPostedForm(request.POST)
    here = reverse("social:post", kwargs={"pk": pk})
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, here)
    return _move(
        request,
        pk,
        here,
        lambda submission: submission.mark_posted(form.cleaned_data["instagram_url"], by=_member(request)),
        "Marked as posted. It's in the Archive.",
    )


@require_POST
@social_manager_required
def unmark_posted(request: HttpRequest, pk: int) -> HttpResponse:
    """Untick Posted: the post goes back to scheduled on its day."""
    return _move(
        request, pk, reverse("social:post", kwargs={"pk": pk}), Submission.unmark_posted, "No longer marked posted."
    )


@require_POST
@social_manager_required
def approve_change(request: HttpRequest, pk: int) -> HttpResponse:
    """Apply a submitter's change to the post on the calendar, or delete it when they asked for that."""
    change = get_object_or_404(SubmissionChange.objects.select_related("submission"), pk=pk)
    here = reverse("social:post", kwargs={"pk": change.submission_id})
    try:
        change.approve(by=_member(request))
    except (ChangeRequestStatusError, SubmissionStatusError) as error:
        messages.error(request, str(error))
    else:
        if change.asks_delete:
            messages.success(request, "Deleted. It's off the calendar.")
            # The post's own page is gone with it; a calendar the popup was opened from is still there.
            inbox_url = reverse("social:inbox")
            return redirect(inbox_url) if request.POST.get("next") == here else _back(request, inbox_url)
        messages.success(request, "Change approved. The post now shows it.")
    return _back(request, here)


@require_POST
@social_manager_required
def decline_change(request: HttpRequest, pk: int) -> HttpResponse:
    """Leave the post as it is, with an optional note for the submitter."""
    change = get_object_or_404(SubmissionChange.objects.select_related("submission"), pk=pk)
    here = reverse("social:post", kwargs={"pk": change.submission_id})
    form = DeclineChangeForm(request.POST)
    if not form.is_valid():
        messages.error(request, _first_error(form))
        return _back(request, here)
    try:
        change.decline(by=_member(request), note=form.cleaned_data["note"])
    except ChangeRequestStatusError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Change declined. The post stays as it was.")
    return _back(request, here)


# -- The Newsletter tab ---------------------------------------------------------------------------------


def _newsletter_month(request: HttpRequest) -> datetime.date:
    """``?month=2027-01``, else the month the next newsletter is for: next month once this one's is sent."""
    from social.models import Newsletter

    raw = request.GET.get("month", "")
    try:
        year, month = (int(part) for part in raw.split("-"))
        return datetime.date(year, month, 1)
    except ValueError:
        this = timezone.localdate().replace(day=1)
        sent = Newsletter.objects.filter(month=this, status=Newsletter.Status.SENT).exists()
        return (this + datetime.timedelta(days=32)).replace(day=1) if sent else this


@social_manager_required
def newsletter(request: HttpRequest) -> HttpResponse:
    """The Newsletter tab (Morlock, 2026-12-05): the month's class newsletter as it will arrive, drawn from the
    month's classes; Send Me a Test, then Send to the List once a test of this exact version went out. Build draws
    it, or the month's Instagram catalog, in the background (#1865)."""
    from social.models import Newsletter

    month = _newsletter_month(request)
    letter, _ = Newsletter.objects.get_or_create(month=month)
    months = [
        (month - datetime.timedelta(days=1)).replace(day=1),
        month,
        (month + datetime.timedelta(days=32)).replace(day=1),
    ]
    classes = month_builds.MonthClasses(month)
    catalog = month_builds.catalog_post(month)
    build = month_builds.newsletter_status(letter, classes)
    catalog_build = month_builds.catalog_status(catalog, classes)
    return render(
        request,
        "social/newsletter.html",
        {
            **social_tabs(request, "newsletter"),
            "letter": letter,
            "months": months,
            "build": build,
            "catalog": catalog,
            "catalog_build": catalog_build,
            "building": build.build.is_building or catalog_build.build.is_building,
        },
    )


def _to_newsletter(letter: Any) -> HttpResponse:
    return redirect(f"{reverse('social:newsletter')}?month={letter.month:%Y-%m}")


@require_POST
@social_manager_required
def build_month(request: HttpRequest, kind: str, year: int, month: int) -> HttpResponse:
    """Queue a build of the month's newsletter or catalog (#1865). A full month takes longer to draw than a request
    may last, so the page shows it building, then how it went."""
    from social.models import Newsletter

    first = _month_or_404(year, month)
    if kind not in MonthBuild.Kind.values:
        raise Http404("Only a newsletter or a catalog is built.")
    label = f"{first:%B} {MonthBuild.Kind(kind).label.lower()}"
    if MonthBuild.request(kind, first):
        messages.success(request, f"Building the {label}. It takes a minute or two.")
    elif kind == MonthBuild.Kind.NEWSLETTER and Newsletter.is_being_sent(first):
        messages.error(request, f"The {label} is being sent, so it can't be rebuilt.")
    else:
        messages.info(request, f"The {label} is already being built.")
    return _back(request, f"{reverse('social:newsletter')}?month={first:%Y-%m}")


def _month_or_404(year: int, month: int) -> datetime.date:
    """The first of the month a URL names; 404 for one that is not a month."""
    try:
        return datetime.date(year, month, 1)
    except ValueError as error:
        raise Http404("No such month.") from error


@social_manager_required
def build_progress(request: HttpRequest, year: int, month: int) -> HttpResponse:
    """What the Newsletter tab asks while the month is building: an empty answer until neither build is left,
    then one that tells htmx to reload the page."""
    builds = MonthBuild.objects.filter(month=_month_or_404(year, month))
    response = HttpResponse(status=204)
    if not any(build.is_building for build in builds):
        response["HX-Refresh"] = "true"
    return response


def _wait_for_build(request: HttpRequest, letter: Any) -> bool:
    """True, with a message, while ``letter`` is being rebuilt: what is on the page is about to be replaced."""
    build = MonthBuild.objects.filter(kind=MonthBuild.Kind.NEWSLETTER, month=letter.month).first()
    if build is None or not build.is_building:
        return False
    messages.error(request, "This newsletter is being rebuilt. Wait for it to finish, then look it over.")
    return True


@require_POST
@social_manager_required
def newsletter_test(request: HttpRequest, pk: int) -> HttpResponse:
    """Send this version to the person asking, through Mailchimp, so they read it on their own phone."""
    from social.models import Newsletter
    from social.newsletter import NewsletterError, send_test

    letter = get_object_or_404(Newsletter, pk=pk)
    if _wait_for_build(request, letter):
        return _to_newsletter(letter)
    member = _member(request)
    try:
        send_test(letter, member)
    except NewsletterError as exc:
        messages.error(request, str(exc))
    else:
        address = member.user.email if member.user is not None else "you"
        messages.success(
            request, f"Test sent to {address}. Read it on your phone, in dark mode too, before you send it."
        )
    return _to_newsletter(letter)


@require_POST
@social_manager_required
def newsletter_send(request: HttpRequest, pk: int) -> HttpResponse:
    """Send the tested version to the whole Mailchimp list. Refused unless a test of exactly it went out."""
    from social.models import Newsletter
    from social.newsletter import NewsletterError, send

    letter = get_object_or_404(Newsletter, pk=pk)
    if _wait_for_build(request, letter):
        return _to_newsletter(letter)
    try:
        send(letter, _member(request))
    except NewsletterError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"The {letter.month:%B} newsletter is on its way to the list.")
    return _to_newsletter(letter)


@require_POST
@social_manager_required
def newsletter_check(request: HttpRequest, pk: int) -> HttpResponse:
    """Ask Mailchimp whether a newsletter left Sending went out (#1867)."""
    from social.models import Newsletter
    from social.newsletter import NewsletterError, check

    letter = get_object_or_404(Newsletter, pk=pk)
    try:
        check(letter)
    except NewsletterError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Mailchimp has it. The {letter.month:%B} newsletter is marked sent.")
    return _to_newsletter(letter)
