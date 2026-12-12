"""The Social Media tab's team side (#1457, part 3): Inbox, Content Calendar, the post page, Archive,
every move on a post, downloads, Share, boosts, and a member's edits of their own submissions.

Who: a plain active member, a Social Media Manager, an Archive Viewer (a guest account, so the
Archive is all they reach), an admin and a guest. R2 signing is local; a zip's reads are stubbed.
Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime
import io
import json
import zipfile

import pytest
from botocore.response import StreamingBody
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, Member
from social import uploads
from social.forms import MemberEditForm
from social.models import Submission, SubmissionChange
from social.views import CHANGE_SENT_MESSAGE, POSTED_MESSAGE, SAVED_MESSAGE
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in
from tests.social.factories import AssetFactory, SubmissionFactory, make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
Cap = AdminCapability.Capability
LINK = "https://www.instagram.com/p/Wexlorbin/"
INBOX, CALENDAR, ARCHIVE = reverse("social:inbox"), reverse("social:calendar"), reverse("social:archive")


def _person(name: str, *caps: str, **fields: object) -> Member:
    member: Member = MemberFactory(full_legal_name=name, **fields)
    for cap in caps:
        member.admin_capabilities.create(capability=cap)
    return member


def _plain() -> Member:
    return _person("Quillon Marbeck")


def _manager() -> Member:
    return _person("Fenwick Sallowmere", Cap.SOCIAL_MEDIA_MANAGER)


def _viewer() -> Member:
    return _person("Ysolde Carrowmede", Cap.SOCIAL_ARCHIVE_VIEWER, status=Member.Status.INVITED)


def _admin() -> Member:
    return _person("Belisarius Wrenfold", fog_role=Member.FogRole.ADMIN)


def _guest() -> Member:
    return _person("Tamsin Oakhurst", status=Member.Status.INVITED)


def _future(days: int = 10) -> datetime.date:
    return timezone.localdate() + datetime.timedelta(days=days)


def _scheduled(**fields: object) -> Submission:
    return make_post(status=S.SCHEDULED, scheduled_for=_future(), **fields)


def _posted(**fields: object) -> Submission:
    defaults: dict[str, object] = {"scheduled_for": _future(), "posted_at": timezone.now(), "instagram_url": LINK}
    return make_post(status=S.POSTED, **{**defaults, **fields})


def _toasts(response: object) -> list[str]:
    """The toasts this response added (a client that never followed a redirect still holds older ones)."""
    storage = get_messages(response.wsgi_request)  # type: ignore[attr-defined]
    return [str(message) for message in storage._queued_messages]  # type: ignore[attr-defined]


def _post_url(post: Submission, name: str = "social:post") -> str:
    return reverse(name, kwargs={"pk": post.pk})


def describe_the_gates():
    @pytest.mark.parametrize("url", [INBOX, f"{INBOX}?show=declined"])
    def it_opens_the_inbox_to_managers_and_admins_only(r2, url):
        for who in (_manager(), _admin()):
            assert signed_in(who).get(url).status_code == 200
        for who in (_plain(), _viewer()):
            assert signed_in(who).get(url).status_code == 403

    def it_opens_the_calendar_to_every_active_member_and_the_team_but_not_a_guest(r2):
        for who in (_plain(), _manager(), _admin()):
            assert signed_in(who).get(CALENDAR).status_code == 200
        for who in (_guest(), _viewer()):
            assert signed_in(who).get(CALENDAR).status_code == 403

    def it_opens_the_archive_to_the_team_and_archive_viewers(r2):
        for who in (_manager(), _admin(), _viewer()):
            assert signed_in(who).get(ARCHIVE).status_code == 200
        assert signed_in(_plain()).get(ARCHIVE).status_code == 403

    def it_sends_anyone_signed_out_to_sign_in():
        assert Client().get(CALENDAR).status_code == 302

    def it_lets_each_open_only_the_posts_their_tab_shows(r2):
        inbox, declined, scheduled, posted = make_post(), make_post(status=S.DECLINED), _scheduled(), _posted()
        cases = {
            _manager(): {inbox: 200, declined: 200, scheduled: 200, posted: 200},
            _plain(): {inbox: 404, declined: 404, scheduled: 200, posted: 200},
            _viewer(): {inbox: 404, declined: 404, scheduled: 404, posted: 200},
            _guest(): {inbox: 403, declined: 403, scheduled: 403, posted: 403},
        }
        for who, expected in cases.items():
            client = signed_in(who)
            assert {post: client.get(_post_url(post)).status_code for post in expected} == expected

    @pytest.mark.parametrize(
        "name", ["schedule", "reschedule", "unschedule", "decline", "reopen", "caption", "posted", "boost"]
    )
    def it_refuses_every_move_to_a_plain_member_and_an_archive_viewer(name):
        post = _scheduled()
        for who in (_plain(), _viewer()):
            assert signed_in(who).post(_post_url(post, f"social:{name}")).status_code == 403
        assert Submission.objects.get(pk=post.pk).status == S.SCHEDULED

    def it_refuses_a_get_on_a_move():
        assert signed_in(_manager()).get(_post_url(make_post(), "social:decline")).status_code == 405


def describe_the_tabs():
    def it_shows_each_viewer_their_tabs(r2):
        expected = {
            _plain(): ["submit", "calendar", "classes"],
            _manager(): ["submit", "inbox", "calendar", "classes", "archive", "settings"],
            _admin(): ["submit", "inbox", "calendar", "classes", "archive", "settings"],
        }
        for who, tabs in expected.items():
            content = signed_in(who).get(CALENDAR).content.decode()
            keys = ("submit", "inbox", "calendar", "classes", "archive", "settings")
            shown = [tab for tab in keys if f'data-social-tab="{tab}"' in content]
            assert shown == tabs
            assert 'data-social-tab="calendar">Content Calendar</a>' in content
            assert 'aria-current="page" data-social-tab="calendar"' in content

    def it_gives_a_viewer_with_one_tab_no_row(r2):
        content = signed_in(_viewer()).get(ARCHIVE).content.decode()
        assert "data-social-tab" not in content
        assert '<h1 class="hub-page-title"' in content


def describe_inbox():
    def it_lists_complete_inbox_submissions_newest_first_with_who_and_a_card(r2):
        older = make_post(caption="Older Vexmoor post")
        newer = make_post(caption="Newer Vexmoor post #kiln")
        _scheduled()
        content = signed_in(_manager()).get(INBOX).content.decode()
        assert content.index(f'data-social-item="{newer.pk}"') < content.index(f'data-social-item="{older.pk}"')
        assert '<span class="pl-ig__link">#kiln</span>' in content
        assert f'data-social-card="{newer.pk}"' in content
        assert "X-Amz-Signature" in content and "r2.dev" not in content
        assert newer.submitted_by.display_name in content
        assert f'action="{_post_url(newer, "social:schedule")}"' in content
        assert 'name="boost_budget"' in content
        assert "Declined (0)" in content

    def it_says_so_when_empty_and_lists_declined_with_move_to_inbox(r2):
        client = signed_in(_manager())
        assert "data-social-empty" in client.get(INBOX).content.decode()
        declined = make_post(status=S.DECLINED)
        content = client.get(f"{INBOX}?show=declined").content.decode()
        assert f'action="{_post_url(declined, "social:reopen")}"' in content
        assert "data-social-inbox-link" in content

    def it_shows_change_requests_above_the_list(r2):
        post = _scheduled()
        post.edit_by_submitter(post.submitted_by, "Proposed Vexmoor", [], [post.assets.get().pk])
        content = signed_in(_manager()).get(INBOX).content.decode()
        assert f'data-social-change-request="{post.pk}"' in content


def describe_the_moves():
    def it_schedules_with_a_boost_and_lands_back_on_the_inbox():
        post, day = make_post(), _future(5)
        response = signed_in(_manager()).post(
            _post_url(post, "social:schedule"),
            {"day": day.isoformat(), "boost_budget": "25.50", "boost_starts_on": day, "boost_ends_on": day},
        )
        post.refresh_from_db()
        assert response.status_code == 302 and response["Location"] == INBOX
        assert (post.status, post.scheduled_for, post.boost_budget_cents) == (S.SCHEDULED, day, 2550)
        assert _toasts(response) == [f"Scheduled for {day:%A, %B} {day.day}. It's on the Content Calendar."]

    def it_warns_when_a_post_shares_its_day_and_refuses_a_third():
        day = _future(5)
        make_post(status=S.SCHEDULED, scheduled_for=day)
        second, third = make_post(), make_post()
        response = signed_in(_manager()).post(_post_url(second, "social:schedule"), {"day": day.isoformat()})
        assert any("shares" in toast and "won't compete" in toast for toast in _toasts(response))
        response = signed_in(_manager()).post(_post_url(third, "social:schedule"), {"day": day.isoformat()})
        third.refresh_from_db()
        assert third.status == S.INBOX
        assert any("already has two posts" in toast for toast in _toasts(response))

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"day": ""}, "Pick a day."),
            ({"day": "2001-01-01"}, "Pick today or a later day."),
            ({"day": "2099-01-01", "boost_starts_on": "2099-01-01"}, "both a first and a last day"),
            ({"day": "2099-01-01", "boost_starts_on": "2099-01-02", "boost_ends_on": "2099-01-01"}, "before its first"),
        ],
    )
    def it_refuses_a_bad_day_or_boost_and_changes_nothing(data, message):
        post = make_post()
        response = signed_in(_manager()).post(_post_url(post, "social:schedule"), data)
        assert message in _toasts(response)[0]
        assert Submission.objects.get(pk=post.pk).status == S.INBOX

    def it_tells_a_stale_page_what_happened():
        post = make_post(status=S.DECLINED)
        response = signed_in(_manager()).post(_post_url(post, "social:schedule"), {"day": _future().isoformat()})
        assert _toasts(response) == ["This post is declined now, so it can't be scheduled. Reload to see it."]

    def it_reschedules_back_to_next_or_the_post_page():
        post, day = _scheduled(), _future(20)
        client = signed_in(_manager())
        here = f"{CALENDAR}?month=2099-01"
        response = client.post(_post_url(post, "social:reschedule"), {"day": day.isoformat(), "next": here})
        assert response["Location"] == here
        assert Submission.objects.get(pk=post.pk).scheduled_for == day
        response = client.post(_post_url(post, "social:reschedule"), {"day": "", "next": "https://evil.example/"})
        assert response["Location"] == _post_url(post) and _toasts(response) == ["Pick a day."]

    def it_unschedules_declines_and_reopens():
        post = _scheduled()
        client = signed_in(_manager())
        assert client.post(_post_url(post, "social:unschedule"))["Location"] == INBOX
        assert client.post(_post_url(post, "social:decline"))["Location"] == INBOX
        assert Submission.objects.get(pk=post.pk).status == S.DECLINED
        assert client.post(_post_url(post, "social:reopen"))["Location"] == f"{INBOX}?show=declined"
        assert Submission.objects.get(pk=post.pk).status == S.INBOX

    def it_saves_a_caption_edit_or_says_what_instagram_refuses():
        post = make_post()
        client = signed_in(_admin())
        data = {"prefix": "caption-1", "caption-1-caption": "Team copy", "caption-1-instagram_handles": "@a.b, c.d"}
        response = client.post(_post_url(post, "social:caption"), {**data, "next": _post_url(post)})
        post.refresh_from_db()
        assert (post.caption, post.instagram_handles, response["Location"]) == (
            "Team copy",
            ["a.b", "c.d"],
            _post_url(post),
        )
        response = client.post(_post_url(post, "social:caption"), {**data, "caption-1-caption": "x" * 2201})
        assert "Instagram allows 2200" in _toasts(response)[0]

    def it_marks_posted_with_a_tick_and_no_link_and_untick_puts_it_back():
        """Morlock, 2026-12-05: Mark as Posted is a checkbox; nobody has to paste a link."""
        post = _scheduled()
        client = signed_in(_manager())
        response = client.post(_post_url(post, "social:posted"), {})
        post.refresh_from_db()
        assert (post.status, post.instagram_url) == (S.POSTED, "")
        assert post.posted_by.full_legal_name == "Fenwick Sallowmere"
        assert response["Location"] == _post_url(post)
        client.post(_post_url(post, "social:unposted"))
        post.refresh_from_db()
        assert (post.status, post.posted_at, post.posted_by) == (S.SCHEDULED, None, None)

    def it_still_refuses_a_link_that_isnt_instagram():
        post = _scheduled()
        client = signed_in(_manager())
        response = client.post(_post_url(post, "social:posted"), {"instagram_url": "https://example.com/x"})
        assert "Paste the link" in _toasts(response)[0]
        client.post(_post_url(post, "social:posted"), {"instagram_url": LINK})
        post.refresh_from_db()
        assert (post.status, post.instagram_url) == (S.POSTED, LINK)

    def it_shows_a_posted_checkbox_ticked_once_posted(r2):
        post = _scheduled()
        client = signed_in(_manager())
        content = client.get(_post_url(post)).content.decode()
        assert (
            "data-social-posted-check" in content and "checked" not in content.split("data-social-posted-check")[1][:80]
        )
        client.post(_post_url(post, "social:posted"), {})
        content = client.get(_post_url(post)).content.decode()
        assert f'action="{_post_url(post, "social:unposted")}"' in content

    def it_saves_and_clears_a_boost_or_refuses_a_broken_one():
        post = _scheduled()
        client = signed_in(_manager())
        client.post(_post_url(post, "social:boost"), {"boost_budget": "40"})
        assert Submission.objects.get(pk=post.pk).boost_budget_cents == 4000
        response = client.post(_post_url(post, "social:boost"), {"boost_ends_on": "2099-01-01"})
        assert "both a first and a last day" in _toasts(response)[0]
        client.post(_post_url(post, "social:boost"), {})
        assert Submission.objects.get(pk=post.pk).boost_budget_cents is None

    def it_404s_a_move_on_an_unfinished_upload():
        post = AssetFactory(submission=SubmissionFactory()).submission
        assert signed_in(_manager()).post(_post_url(post, "social:decline")).status_code == 404


def describe_content_calendar():
    def it_puts_scheduled_and_posted_posts_on_their_days_and_lists_the_month(r2):
        scheduled, posted = _scheduled(caption="Vexmoor scheduled"), _posted()
        month = scheduled.scheduled_for.strftime("%Y-%m")
        content = signed_in(_plain()).get(f"{CALENDAR}?month={month}").content.decode()
        assert f'data-social-day="{scheduled.scheduled_for:%Y-%m-%d}"' in content
        assert f'data-social-cal-post="{scheduled.pk}"' in content and f'data-social-cal-post="{posted.pk}"' in content
        assert "pl-social-thumb--posted" in content
        assert f'data-social-list-post="{scheduled.pk}"' in content
        assert f'data-social-month="{month}"' in content

    def it_says_so_for_an_empty_month_and_links_back_to_this_one(r2):
        content = signed_in(_manager()).get(f"{CALENDAR}?month=2099-07").content.decode()
        assert "Nothing is scheduled in July. Schedule posts from the Inbox." in content
        assert (
            "data-social-month-prev href" not in content and "?month=2099-06" in content and "?month=2099-08" in content
        )
        assert ">This Month</a>" in content

    def it_gives_the_team_drag_to_move_badges_and_the_late_ring(r2):
        late = make_post(status=S.SCHEDULED, scheduled_for=timezone.localdate() - datetime.timedelta(days=1))
        late.set_boost(5000, None, None)
        late.edit_by_submitter(late.submitted_by, "Proposed", [], [late.assets.get().pk])
        month = late.scheduled_for.strftime("%Y-%m")
        content = signed_in(_manager()).get(f"{CALENDAR}?month={month}").content.decode()
        assert "data-social-move" in content and 'draggable="true"' in content
        assert f'data-social-boosted="{late.pk}"' in content
        hover = content.split(f'data-social-hover="{late.pk}">')[1].split('<span class="pl-social-hover" ')[0]
        assert "Boosted $50" in hover and "Change requested" in hover
        assert f'data-social-change-badge="{late.pk}"' in content
        assert "pl-social-thumb--late" in content and "Not marked posted" in content


def describe_the_calendar_day_slots_and_hover_panel():
    """Morlock, 2026-12-04: each day is two half-width slots, and hovering a post shows its basic info."""

    def it_draws_two_slots_for_an_empty_day_and_one_beside_a_single_post(r2):
        post = _scheduled(caption="Glaze night\n\nBring an apron.")
        content = signed_in(_plain()).get(CALENDAR, {"month": post.scheduled_for.strftime("%Y-%m")}).content.decode()
        day = content.split(f'data-social-day="{post.scheduled_for:%Y-%m-%d}"')[1].split("data-social-day=")[0]
        assert day.count("data-social-slot") == 1 and day.count("pl-social-month__slot") == 1
        # A neighbour in the same rendered week: the grid always shows whole weeks, so it is on the page.
        step = -1 if post.scheduled_for.weekday() > 0 else 1
        other = post.scheduled_for + datetime.timedelta(days=step)
        empty = content.split(f'data-social-day="{other:%Y-%m-%d}"')[1].split("data-social-day=")[0]
        assert empty.count("pl-social-month__slot") == 2

    def it_fills_both_slots_with_two_posts_and_draws_no_empty_one(r2):
        day = _future()
        make_post(status=S.SCHEDULED, scheduled_for=day)
        make_post(status=S.SCHEDULED, scheduled_for=day)
        content = signed_in(_plain()).get(CALENDAR, {"month": day.strftime("%Y-%m")}).content.decode()
        cell = content.split(f'data-social-day="{day:%Y-%m-%d}"')[1].split("data-social-day=")[0]
        assert cell.count("data-social-slot") == 2 and "pl-social-month__slot" not in cell

    def it_shows_a_member_the_headline_day_and_status_but_no_boost(r2):
        post = _scheduled(caption="\nGlaze night\n\nBring an apron.")
        post.set_boost(5000, None, None)
        content = signed_in(_plain()).get(CALENDAR, {"month": post.scheduled_for.strftime("%Y-%m")}).content.decode()
        hover = content.split(f'data-social-hover="{post.pk}">')[1].split("</span>\n                </span>")[0]
        assert "Glaze night" in hover and "Scheduled · 1 slide" in hover
        assert "Boosted" not in hover and "From " not in hover

    def it_opens_the_weekend_panels_to_the_left(r2):
        saturday = _future()
        while saturday.weekday() != 5:
            saturday += datetime.timedelta(days=1)
        make_post(status=S.SCHEDULED, scheduled_for=saturday)
        content = signed_in(_plain()).get(CALENDAR, {"month": saturday.strftime("%Y-%m")}).content.decode()
        cell = content.split(f'data-social-day="{saturday:%Y-%m-%d}"')[1].split("data-social-day=")[0]
        assert "pl-social-month__posts--end" in cell


#: Markup only the team's pages carry: boosts, change requests and every control that changes a post.
TEAM_ONLY = (
    "Boosted",
    "pl-social-boost",
    "boost_budget",
    "boost_starts_on",
    "$50",
    "Change requested",
    "data-social-change",
    "data-social-move",
    'draggable="true"',
    "Mark as Posted",
    "Back to Inbox",
    "Remove from Calendar",
    "data-social-boost-line",
    "Edit Caption",
    "Not marked posted",
)


def describe_what_a_member_never_sees():
    def it_keeps_boosts_requests_and_controls_off_the_calendar_and_post_page(r2):
        mine = _plain()
        post = _scheduled(files=2, submitted_by=mine)
        post.set_boost(5000, post.scheduled_for, post.scheduled_for)
        post.edit_by_submitter(mine, "My pending Vexmoor words", [], list(post.assets.values_list("pk", flat=True)))
        late = make_post(status=S.SCHEDULED, scheduled_for=timezone.localdate() - datetime.timedelta(days=1))
        late.set_boost(5000, None, None)
        client = signed_in(mine)
        for url in (
            f"{CALENDAR}?month={post.scheduled_for:%Y-%m}",
            f"{CALENDAR}?month={late.scheduled_for:%Y-%m}",
            _post_url(post),
            _post_url(late),
        ):
            content = client.get(url).content.decode()
            assert [word for word in TEAM_ONLY if word in content] == [], url
            assert "My pending Vexmoor words" not in content


def describe_post_page():
    def it_gives_a_member_downloads_copy_caption_and_share_for_a_calendar_post(r2):
        post = _scheduled(files=2, caption="Print me", instagram_handles=["kiln.crew"])
        content = signed_in(_plain()).get(_post_url(post)).content.decode()
        for asset in post.assets.all():
            assert f'href="{reverse("social:download", kwargs={"pk": asset.pk})}"' in content
        assert 'hx-boost="false" data-pl-download data-social-download=' in content
        assert "data-social-copy-button" in content and "Print me\n\n@kiln.crew</textarea>" in content
        assert "x-data=\"plSocialShare('pl-social-share-config')\"" in content
        assert "data-social-share-button" in content and "data-social-share-desktop" in content
        assert "On your phone, Share posts it to Instagram with the caption copied." in content
        config = json.loads(
            content.split('id="pl-social-share-config" type="application/json">')[1].split("</script>")[0]
        )
        assert config["caption"] == "Print me\n\n@kiln.crew"
        assert [entry["name"] for entry in config["files"]] == ["01-IMG_0001.jpg", "02-IMG_0002.jpg"]
        assert config["files"][0]["url"] == reverse("social:download", kwargs={"pk": post.assets.first().pk})

    def it_gives_the_team_every_control_on_a_scheduled_post(r2):
        post = _scheduled(files=2)
        content = signed_in(_manager()).get(_post_url(post)).content.decode()
        for anchor in (
            "data-social-mark-posted",
            "data-social-reschedule",
            "data-social-unschedule",
            "data-social-boost",
        ):
            assert anchor in content
        assert "data-social-download-all" in content and "data-social-edit" in content

    def it_shows_who_posted_it_and_the_link_once_posted(r2):
        post = _posted(posted_by=_person("Corvina Ashdown"))
        content = signed_in(_viewer()).get(_post_url(post)).content.decode()
        assert "by Corvina Ashdown" in content and f'href="{LINK}"' in content
        assert "data-social-mark-posted" not in content and 'data-social-tab="archive"' not in content

    def it_offers_no_share_or_zip_for_an_inbox_post_or_a_single_file(r2):
        content = signed_in(_manager()).get(_post_url(make_post())).content.decode()
        assert "data-social-share" not in content and "data-social-download-all" not in content

    def it_shows_a_pending_change_beside_the_current_version_to_the_team(r2):
        post = _scheduled(files=2, caption="Current words")
        ids = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, "Proposed words", [], ids[::-1])
        content = signed_in(_manager()).get(_post_url(post)).content.decode()
        assert f'data-social-change="{change.pk}"' in content
        assert content.index("data-social-change-current") < content.index("data-social-change-proposed")
        assert "Current words" in content and "Proposed words" in content
        assert reverse("social:approve_change", kwargs={"pk": change.pk}) in content


def describe_downloads():
    def _asset_url(post: Submission) -> str:
        return reverse("social:download", kwargs={"pk": post.assets.first().pk})

    def it_redirects_a_member_to_a_short_lived_signed_download_for_calendar_posts(r2):
        client = signed_in(_plain())
        for post in (_scheduled(), _posted()):
            response = client.get(_asset_url(post))
            assert response.status_code == 302
            assert response["Location"].startswith("https://acct.r2.cloudflarestorage.com/plfog-social/")
            assert "response-content-disposition=attachment" in response["Location"]

    def it_keeps_inbox_and_declined_files_the_teams(r2):
        for post in (make_post(), make_post(status=S.DECLINED)):
            assert signed_in(_plain()).get(_asset_url(post)).status_code == 404
            assert signed_in(_viewer()).get(_asset_url(post)).status_code == 404
            assert signed_in(_manager()).get(_asset_url(post)).status_code == 302
        assert signed_in(_viewer()).get(_asset_url(_scheduled())).status_code == 404
        assert signed_in(_guest()).get(_asset_url(_posted())).status_code == 403

    def it_zips_a_calendar_post_for_a_member(stubbed):
        post = _scheduled(files=2)
        for asset in post.assets.all():
            stubbed.add_response(
                "get_object",
                {"Body": StreamingBody(io.BytesIO(b"jpeg"), 4)},
                {"Bucket": "plfog-social", "Key": asset.key},
            )
        response = signed_in(_plain()).get(_post_url(post, "social:download_all"))
        assert response["Content-Disposition"] == f'attachment; filename="past-lives-post-{post.pk}.zip"'
        archive = zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content)))
        assert archive.namelist() == ["01-IMG_0001.jpg", "02-IMG_0002.jpg"]

    def it_refuses_to_zip_a_post_too_big_or_not_theirs(r2):
        big = _scheduled(files=2)
        big.assets.update(size_bytes=uploads.MAX_ZIP_BYTES)
        client = signed_in(_plain())
        assert client.get(_post_url(big, "social:download_all")).status_code == 404
        assert client.get(_post_url(make_post(files=2), "social:download_all")).status_code == 404


def describe_archive():
    def it_groups_posted_posts_by_month_newest_first_with_who_and_the_link(r2):
        older = _posted(posted_at=timezone.make_aware(datetime.datetime(2030, 1, 5, 12)))
        newer = _posted(posted_at=timezone.make_aware(datetime.datetime(2030, 3, 5, 12)))
        older.posted_by = None
        older.save()
        content = signed_in(_viewer()).get(ARCHIVE).content.decode()
        assert content.index('data-social-archive-month="2030-03"') < content.index(
            'data-social-archive-month="2030-01"'
        )
        assert content.index(f'data-social-item="{newer.pk}"') < content.index(f'data-social-item="{older.pk}"')
        assert "a former member" in content and f'href="{LINK}"' in content
        assert "data-social-schedule" not in content

    def it_says_so_when_nothing_is_posted(r2):
        assert "data-social-empty" in signed_in(_manager()).get(ARCHIVE).content.decode()


def describe_change_decisions():
    def _requested() -> tuple[Submission, SubmissionChange]:
        post = _scheduled(files=2, caption="Before")
        ids = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, "After", [], ids[::-1])
        assert change is not None
        return post, change

    def it_approves_and_applies():
        post, change = _requested()
        response = signed_in(_manager()).post(reverse("social:approve_change", kwargs={"pk": change.pk}))
        assert response["Location"] == _post_url(post)
        assert Submission.objects.get(pk=post.pk).caption == "After"
        assert _toasts(response) == ["Change approved. The post now shows it."]

    def it_declines_with_a_note_and_applies_nothing():
        post, change = _requested()
        url = reverse("social:decline_change", kwargs={"pk": change.pk})
        response = signed_in(_manager()).post(url, {"note": "Keep the order."})
        change.refresh_from_db()
        assert (change.status, change.note) == (SubmissionChange.Status.DECLINED, "Keep the order.")
        assert Submission.objects.get(pk=post.pk).caption == "Before"
        assert _toasts(response) == ["Change declined. The post stays as it was."]

    def it_says_so_when_already_decided_or_the_note_is_too_long():
        post, change = _requested()
        client = signed_in(_manager())
        client.post(reverse("social:approve_change", kwargs={"pk": change.pk}))
        response = client.post(reverse("social:approve_change", kwargs={"pk": change.pk}))
        assert _toasts(response) == ["This change was already decided. Reload to see it."]
        response = client.post(reverse("social:decline_change", kwargs={"pk": change.pk}))
        assert _toasts(response) == ["This change was already decided. Reload to see it."]
        response = client.post(reverse("social:decline_change", kwargs={"pk": change.pk}), {"note": "x" * 501})
        assert "at most 500" in _toasts(response)[0]

    def it_refuses_a_member():
        _post, change = _requested()
        for name in ("social:approve_change", "social:decline_change"):
            assert signed_in(_plain()).post(reverse(name, kwargs={"pk": change.pk})).status_code == 403


def describe_my_submissions():
    def it_lists_only_the_members_own_with_where_each_stands(r2):
        me = _plain()
        inbox = make_post(submitted_by=me, caption="Mine in review")
        scheduled = _scheduled(submitted_by=me)
        posted = _posted(submitted_by=me)
        declined = make_post(submitted_by=me, status=S.DECLINED)
        scheduled.edit_by_submitter(me, "Waiting words", [], [scheduled.assets.get().pk])
        someone_else = make_post(caption="Not mine at all")
        content = signed_in(me).get(reverse("social:submit")).content.decode()
        assert 'id="my-submissions"' in content
        assert f'data-social-mine-row="{someone_else.pk}"' not in content and "Not mine at all" not in content
        assert '"inbox">In review' in content
        assert f'"scheduled">Scheduled for {scheduled.scheduled_for:%A, %b} {scheduled.scheduled_for.day}' in content
        assert '"posted">Posted' in content and '"declined">Declined' in content
        assert "Your change is waiting for approval" in content
        assert reverse("social:edit_mine", kwargs={"pk": inbox.pk}) in content
        assert reverse("social:edit_mine", kwargs={"pk": posted.pk}) not in content
        assert "Edit and Resubmit" in content and reverse("social:edit_mine", kwargs={"pk": declined.pk}) in content

    def it_shows_nothing_for_a_member_with_none(r2):
        assert "data-social-mine" not in signed_in(_plain()).get(reverse("social:submit")).content.decode()


def describe_edit_mine():
    def _edit(post: Submission) -> str:
        return reverse("social:edit_mine", kwargs={"pk": post.pk})

    def _ids(post: Submission) -> str:
        return ",".join(str(pk) for pk in post.assets.order_by("position").values_list("pk", flat=True))

    def it_404s_someone_elses_submission():
        post = make_post()
        assert signed_in(_plain()).get(_edit(post)).status_code == 404
        assert signed_in(_manager()).post(_edit(post), {"order": _ids(post)}).status_code == 404

    def it_shows_the_form_with_the_files_in_order(r2):
        me = _plain()
        post = make_post(files=2, submitted_by=me, caption="Mine", instagram_handles=["a.b"])
        content = signed_in(me).get(_edit(post)).content.decode()
        assert "data-social-edit-mine" in content and f'value="{_ids(post)}"' in content
        files = json.loads(content.split('id="pl-social-edit-files" type="application/json">')[1].split("</script>")[0])
        assert [entry["name"] for entry in files] == ["IMG_0001.jpg", "IMG_0002.jpg"]
        assert ">Save</button>" in content

    def it_saves_an_inbox_edit_at_once():
        me = _plain()
        post = make_post(files=2, submitted_by=me)
        last = post.assets.order_by("position").last().pk
        response = signed_in(me).post(_edit(post), {"caption": "Fixed", "instagram_handles": "", "order": str(last)})
        post.refresh_from_db()
        assert response["Location"] == f"{reverse('social:submit')}#my-submissions"
        assert post.caption == "Fixed" and list(post.assets.values_list("pk", flat=True)) == [last]
        assert _toasts(response) == [SAVED_MESSAGE]

    def it_resubmits_a_declined_one(r2):
        me = _plain()
        post = make_post(submitted_by=me, status=S.DECLINED)
        assert "data-social-edit-declined" in signed_in(me).get(_edit(post)).content.decode()
        signed_in(me).post(_edit(post), {"caption": "Again", "order": _ids(post)})
        assert Submission.objects.get(pk=post.pk).status == S.INBOX

    def it_sends_a_scheduled_edit_to_the_team_and_prefills_it_next_time(r2):
        me = _plain()
        post = _scheduled(submitted_by=me, caption="On the calendar")
        response = signed_in(me).post(_edit(post), {"caption": "Proposed", "order": _ids(post)})
        assert _toasts(response) == [CHANGE_SENT_MESSAGE]
        assert Submission.objects.get(pk=post.pk).caption == "On the calendar"
        content = signed_in(me).get(_edit(post)).content.decode()
        assert "data-social-edit-scheduled" in content and "Proposed</textarea>" in content

    def it_turns_a_posted_one_away(r2):
        me = _plain()
        post = _posted(submitted_by=me)
        for response in (signed_in(me).get(_edit(post)), signed_in(me).post(_edit(post), {"order": _ids(post)})):
            assert response["Location"] == reverse("social:submit")
            assert _toasts(response) == [POSTED_MESSAGE]

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"order": ""}, "Keep at least one photo or video."),
            ({"order": "1,x"}, "The files didn't come through."),
            ({"order": "99999"}, "The files didn't come through."),
            ({"caption": "#a " * 31, "order": "ids"}, "hashtags"),
        ],
    )
    def it_shows_what_to_fix_and_saves_nothing(r2, data, message):
        me = _plain()
        post = make_post(submitted_by=me, caption="Untouched")
        if data["order"] == "ids":
            data = {**data, "order": _ids(post)}
        response = signed_in(me).post(_edit(post), data)
        assert response.status_code == 200 and message in response.content.decode().replace("&#x27;", "'")
        assert Submission.objects.get(pk=post.pk).caption == "Untouched"

    def it_reports_a_post_that_went_out_while_the_page_was_open(r2, monkeypatch):
        me = _plain()
        post = make_post(submitted_by=me)
        ids = _ids(post)

        # The team posts it between the form checking out and the save: the real edit_by_submitter
        # reads the saved status under its row lock and refuses.
        real_is_valid = MemberEditForm.is_valid

        def valid_then_posted_meanwhile(form: MemberEditForm) -> bool:
            valid = real_is_valid(form)
            Submission.objects.filter(pk=post.pk).update(status=S.POSTED)
            return valid

        monkeypatch.setattr(MemberEditForm, "is_valid", valid_then_posted_meanwhile)
        response = signed_in(me).post(_edit(post), {"order": ids})
        assert response["Location"] == reverse("social:submit")
        [toast] = _toasts(response)
        assert toast.startswith("This post is posted now, so it can't be")


def describe_the_calendar_popup():
    def it_opens_a_post_without_the_page_around_it_and_sends_its_forms_back_to_the_calendar(r2):
        post = _scheduled()
        calendar = f"{CALENDAR}?month=2027-01"
        content = signed_in(_manager()).get(_post_url(post), {"popup": "1", "return": calendar}).content.decode()
        assert f'data-social-popup="{post.pk}"' in content
        assert "<html" not in content
        assert f'name="next" value="{calendar}"' in content
        assert content.count('name="next" value="/') == content.count(f'name="next" value="{calendar}"')

    def it_never_sends_a_form_off_the_site(r2):
        post = _scheduled()
        content = (
            signed_in(_manager())
            .get(_post_url(post), {"popup": "1", "return": "https://evil.example/"})
            .content.decode()
        )
        assert "evil.example" not in content
        assert f'name="next" value="{_post_url(post)}"' in content

    def it_keeps_the_full_page_for_a_plain_visit(r2):
        content = signed_in(_manager()).get(_post_url(_scheduled())).content.decode()
        assert "data-social-popup=" not in content and "<html" in content

    def it_marks_the_calendars_posts_to_open_in_the_popup(r2):
        _scheduled()
        content = signed_in(_plain()).get(CALENDAR, {"month": _future().strftime("%Y-%m")}).content.decode()
        assert "data-social-dialog" in content
        assert 'hx-boost="false" data-social-cal-open' in content
        assert "data-social-cal-time" in content


def describe_the_post_popup_everywhere():
    """Morlock, 2026-12-04: a click on a post in My Submissions or anywhere on the calendar opens the same popup."""

    def it_opens_a_members_own_post_in_review_in_the_popup(r2):
        me = _plain()
        mine = make_post(submitted_by=me, caption="Mine still in review")
        content = (
            signed_in(me).get(_post_url(mine), {"popup": "1", "return": reverse("social:submit")}).content.decode()
        )
        assert f'data-social-popup="{mine.pk}"' in content and "Mine still in review" in content

    def it_still_keeps_everyone_elses_inbox_and_declined_posts_from_a_member(r2):
        someone_elses = make_post(caption="Not yours")
        declined = make_post(status=S.DECLINED)
        for post in (someone_elses, declined):
            assert signed_in(_plain()).get(_post_url(post)).status_code == 404

    def it_shows_a_member_no_team_controls_on_their_own_post(r2):
        me = _plain()
        content = signed_in(me).get(_post_url(make_post(submitted_by=me)), {"popup": "1"}).content.decode()
        assert "Boost" not in content and "Decline" not in content

    def it_opens_my_submissions_rows_in_the_popup(r2):
        me = _plain()
        mine = make_post(submitted_by=me)
        content = signed_in(me).get(reverse("social:submit")).content.decode()
        assert "data-social-dialog" in content
        assert f'href="{_post_url(mine)}" hx-boost="false" data-social-cal-open data-social-mine-open' in content

    def it_opens_the_calendar_lists_picture_and_words_in_the_popup_too(r2):
        post = _scheduled()
        content = signed_in(_plain()).get(CALENDAR, {"month": post.scheduled_for.strftime("%Y-%m")}).content.decode()
        row = content.split(f'data-social-list-post="{post.pk}"')[1].split("</li>")[0]
        assert row.count("data-social-cal-open") == 3  # picture, words, Open


def describe_the_post_time():
    def it_shows_the_recommended_time_and_lets_a_manager_change_it(r2):
        post = _scheduled()
        client = signed_in(_manager())
        content = client.get(_post_url(post)).content.decode()
        assert "data-social-recommended" in content and "data-social-time" in content
        response = client.post(_post_url(post, "social:time"), {"at": "08:15", "next": CALENDAR})
        assert response.status_code == 302 and response.url == CALENDAR
        post.refresh_from_db()
        assert post.post_at == datetime.time(8, 15)
        assert "Posting at 8:15 AM." in _toasts(response)
        assert "Use Recommended" in client.get(_post_url(post)).content.decode()

    def it_goes_back_to_the_recommended_time_when_the_time_is_cleared(r2):
        post = _scheduled(post_at=datetime.time(8, 15))
        response = signed_in(_manager()).post(_post_url(post, "social:time"), {"at": ""})
        post.refresh_from_db()
        assert post.post_at is None
        assert "Posting at the recommended time." in _toasts(response)

    def it_refuses_a_time_that_is_not_one(r2):
        post = _scheduled()
        response = signed_in(_manager()).post(_post_url(post, "social:time"), {"at": "noonish"})
        post.refresh_from_db()
        assert post.post_at is None and "Pick a time." in _toasts(response)

    def it_gives_a_member_the_time_but_no_way_to_change_it(r2):
        post = _scheduled()
        content = signed_in(_plain()).get(_post_url(post)).content.decode()
        assert "data-social-recommended" in content and "data-social-time" not in content
        assert signed_in(_plain()).post(_post_url(post, "social:time"), {"at": "08:15"}).status_code == 403


def describe_the_phone_day_panel():
    """The phone calendar opens a day's panel (sel): today in this month, else the month's first post day, else the 1st."""

    def _opens_on(client, month: str) -> str:
        content = client.get(f"{CALENDAR}?month={month}").content.decode()
        return content.split("x-data=\"{ sel: '", 1)[1].split("'", 1)[0]

    def it_opens_on_today_in_this_month(r2):
        today = timezone.localdate()
        assert _opens_on(signed_in(_plain()), f"{today:%Y-%m}") == f"{today:%Y-%m-%d}"

    def it_opens_another_month_on_its_first_post_and_draws_a_panel_per_day(r2):
        later = (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)
        make_post(status=S.SCHEDULED, scheduled_for=later + datetime.timedelta(days=11))
        make_post(status=S.SCHEDULED, scheduled_for=later + datetime.timedelta(days=4))
        client = signed_in(_plain())
        assert _opens_on(client, f"{later:%Y-%m}") == f"{later + datetime.timedelta(days=4):%Y-%m-%d}"
        content = client.get(f"{CALENDAR}?month={later:%Y-%m}").content.decode()
        assert f'data-social-daysheet="{later + datetime.timedelta(days=4):%Y-%m-%d}"' in content

    def it_opens_an_empty_month_on_its_first_day(r2):
        later = (timezone.localdate().replace(day=1) + datetime.timedelta(days=100)).replace(day=1)
        assert _opens_on(signed_in(_plain()), f"{later:%Y-%m}") == f"{later:%Y-%m-%d}"


def describe_auto_posting():
    """#1545: what the calendar, the post page and the Archive say about the portal publishing posts."""

    def _on(settings) -> None:
        settings.META_SYSTEM_USER_TOKEN = "tok-Brindlecove"
        settings.META_IG_USER_ID = "17841400000000002"

    def it_says_auto_posting_is_off_while_the_meta_keys_are_blank(r2, settings):
        settings.META_SYSTEM_USER_TOKEN = ""
        content = signed_in(_plain()).get(CALENDAR).content.decode()
        assert 'data-social-autopost="off"' in content and "Auto posting is off." in content

    def it_says_posts_go_up_by_themselves_once_they_are_set(r2, settings):
        _on(settings)
        content = signed_in(_plain()).get(CALENDAR).content.decode()
        assert 'data-social-autopost="on"' in content and 'data-social-autopost="off"' not in content

    def it_shows_metas_reason_on_a_failed_posts_card(r2):
        post = _scheduled(publish_status=Submission.PublishStatus.FAILED, publish_error="Zentharic ratio refused.")
        content = signed_in(_plain()).get(f"{CALENDAR}?month={post.scheduled_for:%Y-%m}").content.decode()
        assert 'data-social-publish="failed">Didn&#x27;t post: Zentharic ratio refused.' in content
        assert 'data-social-list-publish="failed"' in content
        page = signed_in(_manager()).get(reverse("social:post", kwargs={"pk": post.pk})).content.decode()
        assert "Zentharic ratio refused." in page

    def it_tells_the_team_to_post_a_missed_one_by_hand(r2):
        post = _scheduled(publish_status=Submission.PublishStatus.MISSED)
        content = signed_in(_manager()).get(f"{CALENDAR}?month={post.scheduled_for:%Y-%m}").content.decode()
        assert 'data-social-publish="missed">Missed, post by hand' in content

    def it_shows_a_post_the_portal_published_as_posted_by_the_portal(r2):
        post = _posted(publish_status=Submission.PublishStatus.PUBLISHED, posted_by=None)
        content = signed_in(_viewer()).get(ARCHIVE).content.decode()
        assert "by <strong>the portal</strong>" in content and "a former member" not in content
        page = signed_in(_manager()).get(reverse("social:post", kwargs={"pk": post.pk})).content.decode()
        assert "data-social-by-portal" in page and "by the portal" in page

    def it_shows_a_post_found_on_instagram_as_posted_outside_the_portal(r2):
        post = _posted(publish_status=Submission.PublishStatus.ELSEWHERE, posted_by=None)
        content = signed_in(_viewer()).get(ARCHIVE).content.decode()
        assert "by <strong>someone outside the portal</strong>" in content and "a former member" not in content
        page = signed_in(_manager()).get(reverse("social:post", kwargs={"pk": post.pk})).content.decode()
        assert "data-social-elsewhere" in page and "Posted outside the portal" in page
        assert "a former member" not in page


def describe_remove():
    """Taking a post off the calendar, or out of the Inbox, is one visible button and a confirm (#1551, AC6)."""

    def it_shows_remove_from_calendar_outside_any_fold_with_a_confirm_that_unschedules(r2):
        post = _scheduled()
        content = signed_in(_manager()).get(_post_url(post)).content.decode()
        button = content.index("data-social-unschedule")
        assert "<details" not in content[content.rindex("</details>") : button]
        assert "Remove from Calendar</button>" in content
        assert "open-confirm', 'pl-social-remove'" in content
        assert f'action="{_post_url(post, "social:unschedule")}"' in content
        assert 'name="next" value="' + _post_url(post) + '"' in content

    def it_keeps_the_confirm_inside_the_popup_and_sends_you_back_to_the_calendar(r2):
        post = _scheduled()
        back = f"{CALENDAR}?month={post.scheduled_for:%Y-%m}"
        content = signed_in(_manager()).get(_post_url(post), {"popup": "1", "return": back}).content.decode()
        assert "x-teleport" not in content and "Remove from the Calendar?" in content
        assert f'name="next" value="{back}"' in content
        page = signed_in(_manager()).get(_post_url(post)).content.decode()
        assert '<template x-teleport="body">' in page

    def it_unschedules_back_to_the_inbox(r2):
        post = _scheduled()
        response = signed_in(_manager()).post(_post_url(post, "social:unschedule"), {"next": CALENDAR})
        post.refresh_from_db()
        assert response.url == CALENDAR and post.status == S.INBOX

    def it_offers_remove_with_a_confirm_on_an_inbox_card_and_declines(r2):
        post = make_post()
        content = signed_in(_manager()).get(INBOX).content.decode()
        card = content.split(f'data-social-item="{post.pk}"')[1].split("</article>")[0]
        assert f"open-confirm', 'pl-social-remove-{post.pk}'" in card and ">Remove</button>" in card
        assert "Decline</button>" not in card
        assert f'action="{_post_url(post, "social:decline")}"' in content and "Remove This Post?" in content
        response = signed_in(_manager()).post(_post_url(post, "social:decline"))
        post.refresh_from_db()
        assert response.status_code == 302 and post.status == S.DECLINED

    def it_offers_no_remove_on_an_inbox_or_posted_post_page(r2):
        for post in (make_post(), _posted()):
            assert "Remove from Calendar" not in signed_in(_manager()).get(_post_url(post)).content.decode()


def describe_post_facts():
    """The expanded post view says each fact once, as a plain labelled line, never a pill (#1551, AC9)."""

    def _side(content: str) -> str:
        return content.split('class="pl-social-post__side"')[1]

    def it_lists_status_when_boost_and_from_once_each_for_the_team(r2):
        post = _scheduled(files=2, submitted_by=_person("Halvard Ostrember"))
        post.set_boost(5000, post.scheduled_for, post.scheduled_for)
        side = _side(signed_in(_manager()).get(_post_url(post)).content.decode())
        for label in ("Status", "When", "Boost", "From"):
            assert side.count(f"<dt>{label}</dt>") == 1, label
        assert side.count(f"{post.scheduled_for:%A, %B} {post.scheduled_for.day}") == 1
        assert side.count("$50") == 1 and side.count("Halvard Ostrember") == 1
        assert side.count("(recommended)") == 1

    def it_draws_no_pills_no_folded_manage_panel_and_one_place_to_download(r2):
        post = _scheduled(files=2)
        post.set_boost(5000, post.scheduled_for, post.scheduled_for)
        content = signed_in(_manager()).get(_post_url(post)).content.decode()
        for gone in ("pl-social-chip", "pl-social-head", "data-social-manage", "Change Time, Day", "Back to Inbox"):
            assert gone not in content, gone
        assert content.count("data-social-download-all") == 1
        downloads = content.split("data-social-downloads")[1].split("</details>")[0]
        assert "data-social-download-all" in downloads
        assert "Download the files in order" not in content

    def it_opens_when_and_boost_forms_from_their_own_lines(r2):
        post = _scheduled()
        side = _side(signed_in(_manager()).get(_post_url(post)).content.decode())
        assert "data-social-change-when" in side and "data-social-change-boost" in side
        assert side.index("data-social-change-when") < side.index("data-social-time") < side.index("data-social-boost")

    def it_says_who_posted_it_on_the_status_line_once(r2):
        post = _posted(publish_status=Submission.PublishStatus.PUBLISHED)
        side = _side(signed_in(_manager()).get(_post_url(post)).content.decode())
        assert side.count("by the portal") == 1 and "data-social-by-portal" in side
        assert side.count("Posted by") == 1

    def it_says_why_the_slides_did_not_draw_to_the_team_only(r2):
        reason = "Glimmerwick is too long for its line on the catalog cover."
        post = _scheduled(render_error=reason)
        team = signed_in(_manager()).get(_post_url(post)).content.decode()
        assert "data-social-render-error" in team and reason in team
        member = signed_in(_plain()).get(_post_url(post))
        assert member.status_code == 200
        page = member.content.decode()
        assert "data-social-render-error" not in page and reason not in page
        assert "Not posting until its slides redraw" in page
        calendar = signed_in(_plain()).get(CALENDAR, {"month": post.scheduled_for.strftime("%Y-%m")}).content.decode()
        assert reason not in calendar
        waiting = make_post(render_error=reason)
        inbox = signed_in(_manager()).get(INBOX).content.decode()
        assert reason in inbox.split(f'data-social-item="{waiting.pk}"')[1].split("</article>")[0]


def describe_the_class_is_full_note():
    """A class post whose every run is full says it won't post, wherever its card shows (#1551 AC10)."""

    def _full_class_post(**fields: object) -> Submission:
        from classes.factories import ClassOfferingFactory, ClassSessionFactory
        from classes.models import ClassOffering

        day = _future(20)
        start = timezone.make_aware(datetime.datetime.combine(day, datetime.time(18)))
        offering = ClassOfferingFactory(capacity=2)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED, capacity=0)
        return make_post(
            plan_kind=Submission.PlanKind.SINGLE,
            class_record=offering.class_record,
            plan_key=f"every14:{day.isoformat()}",
            plan_first_starts_on=day,
            plan_last_starts_on=day,
            **fields,
        )

    NOTE = "Not posting: the class is full"

    def it_shows_on_the_calendar_and_the_post_page(r2):
        post = _full_class_post(status=S.SCHEDULED, scheduled_for=_future(5))
        calendar = signed_in(_plain()).get(CALENDAR, {"month": post.scheduled_for.strftime("%Y-%m")}).content.decode()
        assert calendar.count(NOTE) == 3  # the info panel, the phone day panel and the month's list
        assert NOTE in signed_in(_manager()).get(_post_url(post)).content.decode()

    def it_shows_on_an_inbox_card(r2):
        post = _full_class_post()
        inbox = signed_in(_manager()).get(INBOX).content.decode()
        card = inbox.split(f'data-social-item="{post.pk}"')[1].split("</article>")[0]
        assert f"data-social-not-posting>{NOTE}" in card

    def it_gives_way_to_a_publishing_note_and_leaves_a_posted_one_quiet(r2):
        failing = _full_class_post(
            status=S.SCHEDULED, scheduled_for=_future(5), publish_status="failed", publish_error="Glimmer refused"
        )
        page = signed_in(_manager()).get(_post_url(failing)).content.decode()
        assert "post: Glimmer refused" in page and NOTE not in page
        Submission.objects.filter(pk=failing.pk).update(
            status=S.POSTED, publish_status="published", posted_at=timezone.now()
        )
        assert NOTE not in signed_in(_manager()).get(_post_url(failing)).content.decode()
