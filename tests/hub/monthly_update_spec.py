"""BDD specs for the Monthly Update page, its email's stop page and its reminder job (#1778)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core import monthly_update
from core.email_prefs import make_event_stop_token
from core.events.channels import Channel
from core.events.registry import MONTHLY_UPDATE, MONTHLY_UPDATE_READY
from core.models import EventDelivery, NotificationPreference
from core.monthly_update import default_subject, month_bounds
from membership.models import Member
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

PAGE = "hub_email_members_release"


def _row(slug: str, date: str, audiences: list[str]) -> dict[str, Any]:
    return {
        "date": date,
        "title": f"Title of {slug}",
        "changes": ["A bullet."],
        "slug": slug,
        "audiences": audiences,
        "feature": "",
        "guidance": "none",
    }


@pytest.fixture
def changelog(monkeypatch) -> None:
    """Last month: two member features, an instructor feature, a members fix and an admin feature."""
    inside = month_bounds()[0].isoformat()
    rows = [
        _row("one", inside, ["members"]),
        _row("two", inside, ["members"]),
        _row("teach", inside, ["instructors"]),
        _row("fix", inside, ["members"]),
        _row("admin", inside, ["admins"]),
    ]
    bumps = {"one": "minor", "two": "minor", "teach": "minor", "fix": "patch", "admin": "minor"}
    monkeypatch.setattr("plfog.version.CHANGELOG", rows)
    monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: bumps)


@pytest.fixture
def people() -> dict[str, User]:
    MembershipPlanFactory()
    admin = User.objects.create_superuser(username="admin", email="admin@example.com", password="p")
    member = User.objects.create_user(
        username="plain", email="plain@example.com", password="p", last_login=timezone.now()
    )
    teacher = User.objects.create_user(
        username="teacher", email="teacher@example.com", password="p", last_login=timezone.now()
    )
    Member.objects.filter(user=teacher).update(instructor_slug="teacher")
    return {"admin": admin, "member": member, "teacher": teacher}


def _login(client: Client) -> None:
    client.login(username="admin", password="p")


def _data(action: str, **overrides: str) -> dict[str, str]:
    """A valid post: every line kept as drafted, features under Also New, previewed as a member."""
    data = {
        "action": action,
        "subject": "What's new",
        "preheader": "",
        "coming_soon": "",
        "feedback": "Tell us.",
        "preview_role": "members",
    }
    for slug in ("one", "two", "teach", "fix"):
        data[f"keep_{slug}"] = "on"
        data[f"text_{slug}"] = f"Line {slug}."
    for slug in ("one", "two", "teach"):
        data[f"place_{slug}"] = "also"
    data["place_fix"] = "fixed"
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not None}


def describe_the_page():
    def it_refuses_a_guild_lead(client, people, changelog):
        lead = User.objects.create_user(username="lead", email="lead@example.com", password="p")
        GuildFactory(guild_lead=lead.member)
        client.login(username="lead", password="p")
        assert client.get(reverse(PAGE)).status_code == 403

    def it_opens_last_months_lines_with_no_admin_line(client, people, changelog):
        _login(client)
        html = client.get(reverse(PAGE)).content.decode()
        for slug in ("one", "two", "teach", "fix"):
            assert f'data-monthly-line="{slug}"' in html
        assert 'data-monthly-line="admin"' not in html
        assert 'name="place_one"' in html and 'name="place_fix"' in html
        assert '<option value="fixed" selected>' in html and '<option value="also" selected>' in html
        assert f'value="{default_subject()}"' in html.replace("&#x27;", "'")

    def it_prefills_tell_us_what_you_think_with_the_next_roundtable(client, people, changelog):
        event = CommunityEventFactory(
            community=True, title="Member Portal Roundtable", starts_at=timezone.now() + timedelta(days=5)
        )
        _login(client)
        html = client.get(reverse(PAGE)).content.decode()
        assert "Come to the next Member Portal Roundtable on" in html
        assert reverse("hub_event_detail", args=[event.pk]) in html
        assert reverse("hub_beta_feedback") in html

    def it_says_so_when_last_month_has_no_line(client, people, monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: {})
        _login(client)
        assert "data-monthly-empty" in client.get(reverse(PAGE)).content.decode()

    def it_treats_a_post_without_an_action_as_a_fresh_draft(client, people, changelog):
        _login(client)
        response = client.post(reverse(PAGE), data={"subject": "x"})
        assert response.status_code == 200
        assert "data-monthly-error" not in response.content.decode()
        assert len(mail.outbox) == 0

    def describe_preview():
        def it_shows_the_email_as_a_member_gets_it_and_who_it_reaches(client, people, changelog):
            _login(client)
            response = client.post(reverse(PAGE), data=_data("announce_preview"))
            preview = response.context["release_preview"]
            assert "Line one." in preview["html"] and "Line teach." not in preview["html"]
            assert preview["count"] == 3  # the member, the instructor and the signed in admin
            assert preview["role"] == "Member"
            assert len(mail.outbox) == 0

        def it_shows_the_email_as_an_instructor_gets_it(client, people, changelog):
            _login(client)
            response = client.post(reverse(PAGE), data=_data("announce_preview", preview_role="instructors"))
            assert "Line teach." in response.context["release_preview"]["html"]

        def it_puts_a_feature_in_the_big_three_and_rewords_it(client, people, changelog):
            _login(client)
            data = _data("announce_preview", place_one="big", text_one="Members can now do a thing.")
            html = client.post(reverse(PAGE), data=data).context["release_preview"]["html"]
            assert "The Big Three" in html and "Members can now do a thing." in html

        def it_shows_a_walkthrough_picture_unless_switched_off(client, people, monkeypatch):
            inside = month_bounds()[0].isoformat()
            shot = {**_row("shot", inside, ["members"]), "feature": "guild.cubbies", "guidance": "shots"}
            shot["shots"] = [{"caption": "Press Cubbies.", "frame": "desktop"}]
            monkeypatch.setattr("plfog.version.CHANGELOG", [shot, _row("plain", inside, ["members"])])
            monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: {"shot": "minor", "plain": "minor"})
            _login(client)
            page = client.get(reverse(PAGE)).content.decode()
            assert 'name="picture_shot"' in page and 'name="picture_plain"' not in page
            data = {"action": "announce_preview", "subject": "S", "feedback": "F", "preview_role": "members"}
            data |= {
                "keep_shot": "on",
                "text_shot": "Members can now rent a cubby.",
                "place_shot": "big",
                "picture_shot": "on",
                "place_plain": "also",
            }
            html = client.post(reverse(PAGE), data=data).context["release_preview"]["html"]
            assert "guidance/shot/step-1.png" in html and 'alt="Press Cubbies."' in html
            del data["picture_shot"]
            html = client.post(reverse(PAGE), data=data).context["release_preview"]["html"]
            assert "guidance/shot/step-1.png" not in html

        def it_puts_join_the_roundtable_in_the_panel(client, people, changelog):
            event = CommunityEventFactory(
                community=True, title="Member Portal Roundtable", starts_at=timezone.now() + timedelta(days=5)
            )
            _login(client)
            html = client.post(reverse(PAGE), data=_data("announce_preview")).context["release_preview"]["html"]
            assert f'{reverse("hub_event_detail", args=[event.pk])}" style' in html and "Join the Roundtable" in html

        def it_moves_a_line_guessed_as_a_feature_to_fixed(client, people, changelog):
            _login(client)
            html = client.post(reverse(PAGE), data=_data("announce_preview", place_two="fixed")).context[
                "release_preview"
            ]["html"]
            fixed = html.split("data-monthly-fixed")[1]
            assert "Line two." in fixed and "Line one." not in fixed
            assert "Line two." not in html.split("data-monthly-also")[1].split("data-monthly-fixed")[0]

        def it_puts_a_line_guessed_as_a_fix_in_the_big_three(client, people, changelog):
            _login(client)
            html = client.post(reverse(PAGE), data=_data("announce_preview", place_fix="big")).context[
                "release_preview"
            ]["html"]
            assert "Line fix." in html.split("The Big Three")[1].split("data-monthly-also")[0]

        def it_leaves_out_a_dropped_line(client, people, changelog):
            _login(client)
            data = _data("announce_preview")
            del data["keep_two"]
            assert "Line two." not in client.post(reverse(PAGE), data=data).context["release_preview"]["html"]

        def it_says_a_role_no_kept_line_is_for_gets_nothing(client, people, changelog):
            _login(client)
            data = {key: value for key, value in _data("announce_preview").items() if key != "keep_teach"}
            data = {key: value for key, value in data.items() if not key.startswith("keep_")} | {"keep_teach": "on"}
            response = client.post(reverse(PAGE), data=data)
            assert response.context["release_preview"] is None
            assert "No kept line is for a member, so they get no email." in response.content.decode()

    def describe_refusals():
        def it_refuses_a_fourth_big_three_feature(client, people, changelog, monkeypatch):
            inside = month_bounds()[0].isoformat()
            monkeypatch.setattr(
                "plfog.version.CHANGELOG", [_row(slug, inside, ["members"]) for slug in ("a", "b", "c", "d")]
            )
            monkeypatch.setattr(monthly_update, "fragment_bumps", lambda: dict.fromkeys("abcd", "minor"))
            _login(client)
            data = {"action": "announce_preview", "subject": "S", "feedback": "F", "preview_role": "members"}
            for slug in "abcd":
                data.update({f"keep_{slug}": "on", f"text_{slug}": f"Feature {slug}.", f"place_{slug}": "big"})
            response = client.post(reverse(PAGE), data=data)
            html = response.content.decode().replace("&#x27;", "'").replace("&quot;", '"')
            assert response.context["release_preview"] is None
            assert "The Big Three holds 3 lines, and 4 are in it" in html
            assert "Move one back to Also New." in html

        def it_refuses_a_line_over_160_characters_and_names_it(client, people, changelog):
            _login(client)
            long_line = "Members can now " + "x" * 150
            response = client.post(reverse(PAGE), data=_data("announce_preview", text_two=long_line))
            assert response.context["release_preview"] is None
            errors = response.context["release_form"].errors["text_two"]
            assert errors == [f"“{long_line[:60]}…” is {len(long_line)} characters. Keep it to 160."]

        def it_refuses_a_kept_line_left_empty(client, people, changelog):
            _login(client)
            response = client.post(reverse(PAGE), data=_data("announce_preview", text_one="  "))
            assert response.context["release_form"].errors["text_one"] == ["Write this line, or turn Keep off."]

        def it_refuses_a_draft_with_every_line_dropped(client, people, changelog):
            _login(client)
            data = {key: value for key, value in _data("announce_preview").items() if not key.startswith("keep_")}
            response = client.post(reverse(PAGE), data=data)
            assert "Keep at least one line to send." in response.content.decode()

    def describe_send_test():
        def it_sends_the_chosen_roles_copy_to_the_admin_alone(client, people, changelog):
            _login(client)
            response = client.post(reverse(PAGE), data=_data("announce_test", preview_role="instructors"))
            assert response.status_code == 200
            (message,) = mail.outbox
            assert message.to == ["admin@example.com"]
            html = next(body for body, mime in message.alternatives if mime == "text/html")
            assert "Line teach." in html
            assert EventDelivery.objects.filter(event_key=MONTHLY_UPDATE).count() == 0

    def describe_send():
        def it_queues_the_send_and_each_member_gets_their_own_lines(
            client, people, changelog, django_capture_on_commit_callbacks
        ):
            _login(client)
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(reverse(PAGE), data=_data("announce_send"))
            assert response.status_code == 302
            assert response["Location"] == reverse("hub_announcements")
            by_address = {
                message.to[0]: next(body for body, mime in message.alternatives if mime == "text/html")
                for message in mail.outbox
            }
            assert set(by_address) == {"admin@example.com", "plain@example.com", "teacher@example.com"}
            assert "Line teach." not in by_address["plain@example.com"]
            assert "Line teach." in by_address["teacher@example.com"]
            follow = client.get(response["Location"]).content.decode()
            assert "Sending the Monthly Update to 3 members." in follow

        def it_sends_each_month_once_and_says_when_it_went_out(
            client, people, changelog, django_capture_on_commit_callbacks
        ):
            _login(client)
            with django_capture_on_commit_callbacks(execute=True):
                client.post(reverse(PAGE), data=_data("announce_send"))
            assert len(mail.outbox) == 3
            month = f"{month_bounds()[0]:%B}"
            page = client.get(reverse(PAGE)).content.decode().replace("&#x27;", "'")
            assert f"{month}'s update went out on " in page and " to 3 members." in page
            assert 'value="announce_send"' not in page
            preview = client.post(reverse(PAGE), data=_data("announce_preview")).content.decode()
            assert "data-monthly-sent" in preview and 'value="announce_send"' not in preview
            with django_capture_on_commit_callbacks(execute=True):
                again = client.post(reverse(PAGE), data=_data("announce_send"))
            assert again.status_code == 302
            assert len(mail.outbox) == 3
            assert f"{month}'s update went out on " in client.get(again["Location"]).content.decode().replace(
                "&#x27;", "'"
            )

        def it_offers_to_send_the_rest_after_a_send_that_stopped_part_way(
            client, people, changelog, django_capture_on_commit_callbacks
        ):
            _login(client)
            with django_capture_on_commit_callbacks(execute=True):
                client.post(reverse(PAGE), data=_data("announce_send"))
            EventDelivery.objects.filter(event_key=MONTHLY_UPDATE, target_ref=f"user:{people['teacher'].pk}").delete()
            mail.outbox.clear()
            preview = client.post(reverse(PAGE), data=_data("announce_preview"))
            html = preview.content.decode().replace("&#x27;", "'")
            assert preview.context["release_preview"]["missing"] == 1
            assert "data-monthly-sent" in html and "Send to the 1 Who Didn't Get It" in html
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(reverse(PAGE), data=_data("announce_send"))
            assert [message.to for message in mail.outbox] == [["teacher@example.com"]]
            follow = client.get(response["Location"]).content.decode().replace("&#x27;", "'")
            assert "Sending the Monthly Update to the 1 who didn't get it." in follow
            again = client.post(reverse(PAGE), data=_data("announce_preview")).content.decode()
            assert "data-monthly-send-rest" not in again

        def it_does_not_count_a_member_who_turned_it_off_as_owed(
            client, people, changelog, django_capture_on_commit_callbacks
        ):
            NotificationPreference.objects.create(
                user=people["member"], event_key=MONTHLY_UPDATE, channel=Channel.EMAIL.value, enabled=False
            )
            _login(client)
            with django_capture_on_commit_callbacks(execute=True):
                client.post(reverse(PAGE), data=_data("announce_send"))
            preview = client.post(reverse(PAGE), data=_data("announce_preview"))
            assert preview.context["release_preview"]["missing"] == 0
            assert "data-monthly-send-rest" not in preview.content.decode()

        def it_still_sends_the_next_month(client, people, changelog, django_capture_on_commit_callbacks):
            _login(client)
            with django_capture_on_commit_callbacks(execute=True):
                client.post(reverse(PAGE), data=_data("announce_send"))
            assert len(mail.outbox) == 3

            def next_month(today: object = None) -> str:
                return "monthly-update:2099-01"

            with (
                patch("core.monthly_update.send_period", next_month),
                patch("hub.monthly_update_views.send_period", next_month),
                django_capture_on_commit_callbacks(execute=True),
            ):
                client.post(reverse(PAGE), data=_data("announce_send"))
            assert len(mail.outbox) == 6


def describe_the_stop_page():
    @pytest.fixture
    def member() -> User:
        MembershipPlanFactory()
        return User.objects.create_user(
            username="quiet", email="quiet@example.com", password="p", last_login=timezone.now()
        )

    def _url(event_key: str = MONTHLY_UPDATE, email: str = "quiet@example.com") -> str:
        return reverse("hub_email_stop", args=[make_event_stop_token(event_key, email)])

    def it_only_asks_on_a_get_or_a_head(client, member):
        response = client.get(_url())
        assert response.status_code == 200
        assert "data-email-stop-confirm" in response.content.decode()
        assert "Monthly Member Portal update" in response.content.decode()
        assert client.head(_url()).status_code == 200
        assert not NotificationPreference.objects.filter(user=member).exists()

    def it_turns_off_the_row_on_a_post_with_no_sign_in_and_no_csrf_token(member):
        response = Client(enforce_csrf_checks=True).post(_url())
        assert response.status_code == 200
        assert "data-email-stopped" in response.content.decode()
        row = NotificationPreference.objects.get(user=member, event_key=MONTHLY_UPDATE)
        assert (row.channel, row.enabled) == (Channel.EMAIL.value, False)

    def it_is_a_404_for_a_link_this_site_did_not_sign(client, member):
        assert client.get(reverse("hub_email_stop", args=["forged"])).status_code == 404

    def it_is_a_404_for_an_address_with_no_account(client, member):
        assert client.get(_url(email="gone@example.com")).status_code == 404

    def it_is_a_404_for_an_event_no_longer_registered(client, member):
        assert client.post(_url(event_key="retired.event")).status_code == 404
        assert not NotificationPreference.objects.exists()


def describe_remind_monthly_update():
    @pytest.fixture
    def admin(changelog) -> User:
        MembershipPlanFactory()
        user = User.objects.create_user(
            username="boss", email="boss@example.com", password="p", last_login=timezone.now()
        )
        Member.objects.filter(user=user).update(fog_role=Member.FogRole.ADMIN)
        return user

    def it_sends_nothing_on_any_day_but_the_first(admin):
        with patch("django.utils.timezone.localdate", return_value=timezone.datetime(2027, 1, 2).date()):
            call_command("remind_monthly_update")
        assert len(mail.outbox) == 0

    def it_reminds_the_admins_on_the_first(admin):
        with patch("django.utils.timezone.localdate", return_value=timezone.datetime(2027, 1, 1).date()):
            call_command("remind_monthly_update")
        (message,) = mail.outbox
        assert message.subject == "The December Monthly Update is ready to send"
        assert EventDelivery.objects.filter(event_key=MONTHLY_UPDATE_READY).exists()

    def it_reminds_on_another_day_when_forced(admin):
        with patch("django.utils.timezone.localdate", return_value=timezone.datetime(2027, 1, 9).date()):
            call_command("remind_monthly_update", "--force")
        assert len(mail.outbox) == 1

    def it_is_a_monthly_job():
        from core.scheduled_jobs import JOBS_BY_KEY, Cadence

        job = JOBS_BY_KEY["remind_monthly_update"]
        assert (job.command, job.cadence) == ("remind_monthly_update", Cadence.MONTHLY)
