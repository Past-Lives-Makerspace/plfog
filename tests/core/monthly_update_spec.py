"""BDD specs for the Monthly Update's draft, email and send (#1778): core/monthly_update.py."""

from __future__ import annotations

import datetime as dt
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from core import monthly_update
from core.email_prefs import StopLink, read_event_stop_token
from core.events.channels import Channel
from core.events.registry import MONTHLY_UPDATE, MONTHLY_UPDATE_READY
from core.models import EventDelivery, Notification, NotificationPreference
from core.monthly_update import (
    Kind,
    Line,
    MonthlyUpdate,
    Placement,
    draft_lines,
    entry_kinds,
    feedback_text,
    month_bounds,
    preview_tabs,
)
from membership.models import CommunityEvent, Member
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

BASE = settings.MEMBER_BASE_URL.rstrip("/")


def _row(
    slug: str, date: str, *, audiences: list[str], feature: str = "", guidance: str = "none", **extra: Any
) -> dict:
    """One unswept CHANGELOG row, as plfog.changelog composes it."""
    return {
        "date": date,
        "title": f"Title of {slug}",
        "changes": ["A bullet."],
        "slug": slug,
        "audiences": audiences,
        "feature": feature,
        "guidance": guidance,
        **extra,
    }


@pytest.fixture
def last_month() -> tuple[str, str]:
    """A date inside last month and one inside this month, in Portland."""
    start, end = month_bounds()
    return start.isoformat(), end.isoformat()


@pytest.fixture
def changelog(monkeypatch, last_month) -> list[dict]:
    """Last month's entries: a member feature with shots, an instructor feature with Open it, a guild
    staff fix whose page depends on the member, an admin feature, a members fix with no feature; and
    one entry from this month that is not last month's."""
    inside, after = last_month
    rows = [
        _row("this-month", after, audiences=["members"]),
        _row(
            "shots",
            inside,
            audiences=["members", "admins"],
            feature="guild.cubbies",
            guidance="shots",
            shots=[{"caption": "Press Cubbies.", "frame": "desktop"}, {"caption": "Pick one.", "frame": "desktop"}],
        ),
        _row("open", inside, audiences=["instructors"], feature="home.whats-new", guidance="link"),
        _row("guild-fix", inside, audiences=["guild-leads"], feature="guild.cubbies", guidance="link"),
        _row("admin-only", inside, audiences=["admins"], feature="home.admin", guidance="link"),
        _row("plain-fix", inside, audiences=["members"]),
    ]
    bumps = {"this-month": "minor", "shots": "minor", "open": "minor", "guild-fix": "patch", "admin-only": "minor"}
    bumps["plain-fix"] = "patch"
    monkeypatch.setattr("plfog.version.CHANGELOG", rows)
    monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: bumps)
    return rows


def _member_user(username: str) -> User:
    """An activated member: an account that has signed in, with its member row."""
    return User.objects.create_user(
        username=username, email=f"{username}@example.com", password="p", last_login=timezone.now()
    )


def _line(slug: str, tabs: set[str], placement: str = Placement.ALSO, **extra: Any) -> Line:
    fields = {
        "slug": slug,
        "kind": Kind.FIX if placement == Placement.FIXED else Kind.FEATURE,
        "text": f"Line {slug}.",
        "tabs": frozenset(tabs),
        "link_label": "",
        "link_url": "",
        "placement": placement,
    }
    fields.update(extra)
    return Line(**fields)


def _update(*lines: Line, coming_soon: str = "", feedback: str = "Tell us.") -> MonthlyUpdate:
    return MonthlyUpdate(
        subject="What's new",
        preheader="Pre",
        month="November 2026",
        lines=lines,
        coming_soon=coming_soon,
        feedback=feedback,
    )


def _html(message: Any) -> str:
    return next(body for body, mime in message.alternatives if mime == "text/html")


def describe_month_bounds():
    def it_is_last_calendar_month_in_portland():
        assert month_bounds(dt.date(2027, 1, 1)) == (dt.date(2026, 12, 1), dt.date(2027, 1, 1))
        assert month_bounds(dt.date(2026, 3, 31)) == (dt.date(2026, 2, 1), dt.date(2026, 3, 1))


def describe_entry_kinds():
    def it_reads_an_unswept_row_by_its_fragment_bump():
        rows = [{"slug": "a"}, {"slug": "b"}]
        assert entry_kinds(rows, {"a": "patch", "b": "major"}) == [Kind.FIX, Kind.FEATURE]

    def it_reads_a_swept_row_by_its_step_from_the_next_older_version():
        rows = [
            {"slug": "u"},
            {"version": "2.290.247"},
            {"version": "2.289.247"},
            {"version": "2.289.246"},
            {"version": "1.289.246"},
        ]
        kinds = entry_kinds(rows, {"u": "minor"})
        assert kinds == [Kind.FEATURE, Kind.FEATURE, Kind.FIX, Kind.FEATURE, Kind.FEATURE]

    def it_fails_loudly_on_an_unswept_row_with_no_fragment():
        with pytest.raises(KeyError):
            entry_kinds([{"slug": "gone"}], {})


def describe_fragment_bumps():
    def it_reads_the_member_facing_fragments_on_disk():
        from plfog.changelog import load_fragments
        from plfog.version import FRAGMENTS_PATH

        facing = [fragment for fragment in load_fragments(FRAGMENTS_PATH) if fragment.is_member_facing]
        assert monthly_update.fragment_bumps() == {fragment.slug: fragment.bump for fragment in facing}


def describe_draft_lines():
    def it_offers_last_months_entries_a_non_admin_can_use(changelog):
        assert [line.slug for line in draft_lines()] == ["shots", "open", "guild-fix", "plain-fix"]

    def it_puts_features_under_also_new_and_fixes_under_fixed_with_the_title_as_text(changelog):
        lines = {line.slug: line for line in draft_lines()}
        assert (lines["shots"].kind, lines["shots"].placement) == (Kind.FEATURE, Placement.ALSO)
        assert (lines["guild-fix"].kind, lines["guild-fix"].placement) == (Kind.FIX, Placement.FIXED)
        assert lines["open"].text == "Title of open"

    def it_keeps_only_the_tabs_below_for_admins(changelog):
        lines = {line.slug: line for line in draft_lines()}
        assert lines["shots"].tabs == frozenset({"members"})
        assert lines["guild-fix"].tabs == frozenset({"guild-staff"})

    def describe_links():
        def it_sends_an_entry_with_shots_to_its_walkthrough_on_whats_new(changelog):
            line = {line.slug: line for line in draft_lines()}["shots"]
            assert line.link_label == "See how it works"
            assert line.link_url == f"{BASE}{reverse('hub_whats_new')}?tab=members&feature=guild.cubbies"

        def it_opens_a_feature_that_lives_at_one_place_for_everyone(changelog):
            line = {line.slug: line for line in draft_lines()}["open"]
            assert line.link_label == "Open it"
            assert line.link_url.startswith(f"{BASE}{reverse('hub_home')}")

        def it_opens_a_per_member_feature_through_whats_new(changelog):
            line = {line.slug: line for line in draft_lines()}["guild-fix"]
            assert line.link_label == "Open it"
            assert line.link_url == f"{BASE}{reverse('hub_whats_new')}?tab=guild-staff&feature=guild.cubbies"

        def it_gives_a_line_with_no_feature_no_link(changelog):
            line = {line.slug: line for line in draft_lines()}["plain-fix"]
            assert (line.link_label, line.link_url) == ("", "")

        def it_opens_an_area_key_through_whats_new(monkeypatch, last_month):
            rows = [_row("area", last_month[0], audiences=["members"], feature="guild", guidance="link")]
            monkeypatch.setattr("plfog.version.CHANGELOG", rows)
            monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: {"area": "minor"})
            (line,) = draft_lines()
            assert line.link_url == f"{BASE}{reverse('hub_whats_new')}?tab=members&feature=guild"


def describe_Line():
    def it_names_who_gets_it_and_its_kind():
        line = _line("x", {"guild-staff", "members"})
        assert line.who == "For Members, For Guild Staff"
        assert line.kind_label == "Feature"

    def it_round_trips_through_json():
        line = _line("x", {"instructors"}, link_label="Open it", link_url="https://x/")
        assert Line.from_json(line.as_json()) == line


def describe_feedback_text():
    def it_names_only_feedback_with_no_upcoming_roundtable():
        text = feedback_text()
        assert "Roundtable" not in text
        assert text == (
            f"Anyone can send us feedback any time from [Feedback]({BASE}{reverse('hub_beta_feedback')}) "
            "at the bottom left of the portal."
        )

    def it_names_the_next_published_roundtable_with_its_date_and_link():
        later = CommunityEventFactory(
            community=True, title="Member Portal Roundtable", starts_at=timezone.now() + timedelta(days=40)
        )
        soon = CommunityEventFactory(
            community=True, title="Member Portal Roundtable", starts_at=timezone.now() + timedelta(days=9)
        )
        CommunityEventFactory(
            community=True, title="Member Portal Roundtable", starts_at=timezone.now() - timedelta(days=2)
        )
        CommunityEventFactory(
            community=True,
            title="Member Portal Roundtable",
            starts_at=timezone.now() + timedelta(days=3),
            moderation_state=CommunityEvent.ModerationState.DRAFT,
        )
        text = feedback_text()
        when = timezone.localtime(soon.starts_at)
        assert text.startswith(f"Come to the next Member Portal Roundtable on [{when:%A, %B} {when.day} at ")
        assert f"]({BASE}{reverse('hub_event_detail', args=[soon.pk])})." in text
        assert reverse("hub_event_detail", args=[later.pk]) not in text
        assert text.split("\n\n")[1].startswith("Anyone can send us feedback")


def describe_MonthlyUpdate():
    def describe_render():
        def it_gives_each_role_only_its_lines_in_their_sections():
            update = _update(
                _line("big", {"members"}, Placement.BIG, link_label="See how", link_url="https://x/how"),
                _line("teach", {"instructors"}),
                _line("fix", {"members"}, Placement.FIXED),
            )
            html, text = update.render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            assert "Line big." in html and "Line fix." in html
            assert "Line teach." not in html and "Line teach." not in text
            assert "The Big Three" in html and "Fixed" in html and "Also New" not in html
            assert 'href="https://x/how"' in html and "See how: https://x/how" in text
            instructor_html, _text = update.render(preview_tabs("instructors"), StopLink.for_event(MONTHLY_UPDATE))
            assert "Line teach." in instructor_html

        def it_leaves_out_an_empty_coming_soon_and_shows_a_filled_one():
            empty_html, empty_text = _update(_line("a", {"members"})).render(
                preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE)
            )
            assert "Coming Soon" not in empty_html and "COMING SOON" not in empty_text
            html, text = _update(_line("a", {"members"}), coming_soon="Tool booking\r\n\r\nKiln photos").render(
                preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE)
            )
            assert "Coming Soon" in html and "Tool booking" in html and "Kiln photos" in text

        def it_splits_tell_us_what_you_think_into_paragraphs_and_links_its_words():
            update = _update(
                _line("a", {"members"}),
                feedback="Come <b>on</b> by [Friday at 6 PM](https://x/events/1/).\r\n\r\nSend [Feedback](https://x/feedback/).",
            )
            html, text = update.render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            style = "color: #EEB44B; font-weight: 700; text-decoration: underline;"
            assert f'by <a href="https://x/events/1/" style="{style}">Friday at 6 PM</a>.' in html
            assert f'Send <a href="https://x/feedback/" style="{style}">Feedback</a>.</p>' in html
            assert ">https://x/" not in html and "[Feedback]" not in html
            assert "Come &lt;b&gt;on&lt;/b&gt; by" in html and "<b>on</b>" not in html
            assert (
                "Come <b>on</b> by Friday at 6 PM (https://x/events/1/).\n\nSend Feedback (https://x/feedback/)."
                in text
            )

        def it_carries_the_month_the_footer_stop_link_and_no_version_numbers(changelog):
            stop_link = StopLink.for_event(MONTHLY_UPDATE)
            html, text = _update(_line("a", {"members"})).render(preview_tabs("members"), stop_link)
            assert "November 2026" in html and "Here's what's new with the Member Portal this month!" in html
            assert (
                f'href="{stop_link.url}"' in html
                and f"Unsubscribe from monthly Member Portal updates: {stop_link.url}" in text
            )
            from plfog.version import VERSION

            assert VERSION not in html and "v2." not in html

        def it_numbers_the_big_three_in_clay_blue_and_green():
            update = _update(*(_line(slug, {"members"}, Placement.BIG) for slug in ("a", "b", "c")))
            html, text = update.render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            for color in ("#c4532f", "#2f6fb0", "#1f7a52"):
                assert f"border-top: 4px solid {color}" in html
            assert html.index("Line a.") < html.index("Line b.") < html.index("Line c.")
            assert "1. Line a.\n" in text and "3. Line c.\n" in text

        def it_shows_a_highlights_picture_only_when_switched_on():
            shown = _line(
                "a",
                {"members"},
                Placement.BIG,
                picture_url="https://x/step-1.png",
                picture_alt="Press it.",
                show_picture=True,
            )
            html, _text = _update(shown).render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            assert 'src="https://x/step-1.png"' in html and 'alt="Press it."' in html
            hidden = _line("a", {"members"}, Placement.BIG, picture_url="https://x/step-1.png", show_picture=False)
            html, _text = _update(hidden).render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            assert "data-monthly-picture" not in html

        def it_keeps_also_new_text_only_even_with_a_picture():
            line = _line("a", {"members"}, picture_url="https://x/step-1.png", show_picture=True)
            html, _text = _update(line).render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            assert "data-monthly-picture" not in html and "data-monthly-also" in html

        def it_offers_join_the_roundtable_only_with_one_upcoming():
            html, _text = _update(_line("a", {"members"})).render(
                preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE)
            )
            assert "data-monthly-roundtable" not in html
            assert f'href="{BASE}{reverse("hub_beta_feedback")}"' in html and "Send feedback</a>" in html
            update = MonthlyUpdate.from_json(
                {**_update(_line("a", {"members"})).as_json(), "roundtable_url": "https://x/e/"}
            )
            html, _text = update.render(preview_tabs("members"), StopLink.for_event(MONTHLY_UPDATE))
            assert 'href="https://x/e/"' in html and "Join the Roundtable</a>" in html

        def it_is_none_for_a_role_no_line_is_for():
            assert (
                _update(_line("a", {"guild-staff"})).render(
                    preview_tabs("instructors"), StopLink.for_event(MONTHLY_UPDATE)
                )
                is None
            )

    def it_round_trips_through_json():
        update = _update(_line("a", {"members"}, picture_url="https://x/p.png", show_picture=True), coming_soon="Soon")
        assert MonthlyUpdate.from_json(update.as_json()) == update

    def describe_send():
        @pytest.fixture
        def people() -> dict[str, User]:
            MembershipPlanFactory()
            member = _member_user("plain")
            teacher = _member_user("teacher")
            Member.objects.filter(user=teacher).update(instructor_slug="teacher")
            lead = _member_user("lead")
            GuildFactory(guild_lead=lead.member)
            User.objects.create_user(username="never", email="never@example.com", password="p")
            return {"member": member, "teacher": teacher, "lead": lead}

        def it_counts_only_members_whose_roles_match_a_line(people):
            assert _update(_line("t", {"instructors"})).audience_count() == 1
            assert _update(_line("m", {"members"})).audience_count() == 3

        def it_emails_each_member_only_the_lines_for_their_roles(people):
            update = _update(_line("m", {"members"}), _line("t", {"instructors"}), _line("g", {"guild-staff"}))
            reached = update.send("monthly-update:1")
            assert reached == 3
            by_address = {message.to[0]: _html(message) for message in mail.outbox}
            assert set(by_address) == {"plain@example.com", "teacher@example.com", "lead@example.com"}
            assert "Line m." in by_address["plain@example.com"] and "Line t." not in by_address["plain@example.com"]
            assert "Line t." in by_address["teacher@example.com"] and "Line g." not in by_address["teacher@example.com"]
            assert "Line g." in by_address["lead@example.com"] and "Line t." not in by_address["lead@example.com"]

        def it_sends_nothing_to_a_member_whose_roles_match_no_line(people):
            assert _update(_line("t", {"instructors"})).send("monthly-update:2") == 1
            assert [message.to for message in mail.outbox] == [["teacher@example.com"]]

        def it_skips_a_member_who_turned_the_row_off(people):
            NotificationPreference.objects.create(
                user=people["member"], event_key=MONTHLY_UPDATE, channel=Channel.EMAIL.value, enabled=False
            )
            _update(_line("m", {"members"})).send("monthly-update:3")
            assert "plain@example.com" not in {message.to[0] for message in mail.outbox}

        def it_signs_each_footer_and_one_click_header_for_its_own_address(people):
            _update(_line("t", {"instructors"})).send("monthly-update:4")
            (message,) = mail.outbox
            header = message.extra_headers["List-Unsubscribe"].strip("<>")
            token = header.rsplit("/email/stop/", 1)[1].strip("/")
            assert read_event_stop_token(token) == (MONTHLY_UPDATE, "teacher@example.com")
            assert header in _html(message) and header in message.body
            assert message.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

        def it_delivers_nothing_twice_for_the_same_press(people):
            update = _update(_line("m", {"members"}))
            update.send("monthly-update:5")
            update.send("monthly-update:5")
            assert len(mail.outbox) == 3
            assert EventDelivery.objects.filter(event_key=MONTHLY_UPDATE).count() == 3

        def it_runs_as_a_task_from_json(people, django_capture_on_commit_callbacks):
            from core.tasks import enqueue_on_commit

            with django_capture_on_commit_callbacks(execute=True):
                enqueue_on_commit(
                    monthly_update.send_monthly_update,
                    _update(_line("t", {"instructors"})).as_json(),
                    "monthly-update:6",
                )
            assert [message.to for message in mail.outbox] == [["teacher@example.com"]]


def describe_remind_admins():
    @pytest.fixture
    def admin() -> User:
        MembershipPlanFactory()
        user = _member_user("boss")
        Member.objects.filter(user=user).update(fog_role=Member.FogRole.ADMIN)
        return user

    def it_tells_every_admin_in_the_bell_and_by_email_once_a_month(admin, changelog):
        today = timezone.localdate()
        monthly_update.remind_admins(today)
        monthly_update.remind_admins(today)
        (message,) = mail.outbox
        start, _end = month_bounds(today)
        assert message.to == ["boss@example.com"]
        assert message.subject == f"The {start:%B} Monthly Update is ready to send"
        assert f"{BASE}{reverse('hub_email_members_release')}" in _html(message)
        assert "4 changes from" in message.body
        assert Notification.objects.filter(user=admin, trigger=MONTHLY_UPDATE_READY).count() == 1

    def it_says_one_change_in_the_singular(admin, monkeypatch, last_month):
        monkeypatch.setattr("plfog.version.CHANGELOG", [_row("only", last_month[0], audiences=["members"])])
        monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: {"only": "minor"})
        monthly_update.remind_admins()
        assert "1 change from" in mail.outbox[0].body and " is drafted." in mail.outbox[0].body
