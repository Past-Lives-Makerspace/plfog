"""The Council Meeting's notes (#1359): the officer only gate, add, edit and delete, kept off every guild page, and the
bell and email every officer gets when notes are posted."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, NotificationPreference
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership import council_notes
from membership.models import GuildMeetingNote, GuildMeetingNoteAttachment, Member
from tests.membership.factories import (
    GuildFactory,
    GuildMeetingNoteAttachmentFactory,
    GuildMeetingNoteFactory,
    GuildStaffMembershipFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

EVENT = "council.notes_posted"


def _user(username: str, **member_fields: Any) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    member = user.member
    for name, value in member_fields.items():
        setattr(member, name, value)
    if member_fields:
        member.save(update_fields=list(member_fields))
    member.sync_user_permissions()
    return user


def _lead(username: str, **fields: Any) -> User:
    user = _user(username, **fields)
    GuildFactory(guild_lead=user.member)
    return user


def _staffer(username: str) -> User:
    user = _user(username)
    GuildStaffMembershipFactory(member=user.member)
    return user


def _login(client: Client, user: User) -> None:
    client.login(username=user.username, password="pass")


def _payload(**fields: str) -> dict[str, str]:
    return {
        "meeting_date": "2026-11-19",
        "title": "November Council Meeting",
        "body": "- Vendor tables",
        "att-TOTAL_FORMS": "0",
        "att-INITIAL_FORMS": "0",
        "att-MIN_NUM_FORMS": "0",
        "att-MAX_NUM_FORMS": "1000",
        **fields,
    }


def _urls(note: GuildMeetingNote) -> list[str]:
    return [
        reverse("hub_council_notes"),
        reverse("hub_council_note_add"),
        reverse("hub_council_note_edit", args=[note.pk]),
        reverse("hub_council_note_delete", args=[note.pk]),
    ]


def describe_the_gate():
    @pytest.mark.parametrize("who", ["plain", "former_staffer", "signed_out"])
    def it_gives_a_non_officer_the_themed_404_on_every_url(client: Client, who: str):
        note = GuildMeetingNoteFactory(guild=None)
        if who == "plain":
            _login(client, _user("plain"))
        elif who == "former_staffer":
            user = _user("former", status=Member.Status.FORMER)
            GuildStaffMembershipFactory(member=user.member)
            _login(client, user)
        for url in _urls(note):
            response = client.get(url)
            if who == "former_staffer":
                # MemberLockoutMiddleware keeps a former member off the members site before any view runs.
                assert response.status_code == 302 and response["Location"].startswith("/accounts/locked/"), url
                continue
            assert response.status_code == 404, url
            assert "404.html" in [template.name for template in response.templates], url

    def it_refuses_a_crafted_post_from_a_plain_member_and_writes_nothing(client: Client):
        note = GuildMeetingNoteFactory(guild=None, title="Keep me zq")
        _login(client, _user("plain"))
        assert client.post(reverse("hub_council_note_add"), data=_payload()).status_code == 404
        assert (
            client.post(reverse("hub_council_note_edit", args=[note.pk]), data=_payload(title="Hacked")).status_code
            == 404
        )
        assert client.post(reverse("hub_council_note_delete", args=[note.pk])).status_code == 404
        assert list(GuildMeetingNote.objects.values_list("title", flat=True)) == ["Keep me zq"]

    def it_refuses_a_signed_out_post(client: Client):
        assert client.post(reverse("hub_council_note_add"), data=_payload()).status_code == 404
        assert not GuildMeetingNote.objects.exists()

    def it_lets_a_lead_a_staffer_and_an_admin_open_every_page(client: Client):
        note = GuildMeetingNoteFactory(guild=None)
        for user in (_lead("lead"), _staffer("staffer"), _user("boss", fog_role=Member.FogRole.ADMIN)):
            _login(client, user)
            for url in _urls(note)[:3]:
                assert client.get(url).status_code == 200, (user.username, url)
            assert client.get(_urls(note)[3]).status_code == 405

    def it_shows_an_admin_previewing_as_a_member_the_404_but_never_blocks_their_write(client: Client):
        admin = _user("boss", fog_role=Member.FogRole.ADMIN)
        _login(client, admin)
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        assert client.get(reverse("hub_council_notes")).status_code == 404
        response = client.post(reverse("hub_council_note_add"), data=_payload())
        assert response.status_code == 302 and GuildMeetingNote.objects.council().count() == 1

    def it_answers_a_guild_note_id_on_a_council_url_with_a_404(client: Client):
        guild_note = GuildMeetingNoteFactory()
        _login(client, _lead("lead"))
        assert client.get(reverse("hub_council_note_edit", args=[guild_note.pk])).status_code == 404
        assert client.post(reverse("hub_council_note_delete", args=[guild_note.pk])).status_code == 404
        assert GuildMeetingNote.objects.filter(pk=guild_note.pk).exists()


def describe_posting_editing_and_deleting():
    def it_lets_an_officer_add_a_note_with_a_file_and_a_link(client: Client, django_capture_on_commit_callbacks):
        lead = _lead("lead", preferred_name="Daisy")
        _login(client, lead)
        payload = _payload(
            **{
                "att-TOTAL_FORMS": "2",
                "att-0-label": "Slides",
                "att-0-url": "",
                "att-0-sort_order": "0",
                "att-1-label": "Budget sheet",
                "att-1-url": "https://docs.example.com/budget",
                "att-1-sort_order": "1",
            }
        )
        payload["att-0-file"] = SimpleUploadedFile("slides.pdf", b"%PDF-1.4 zq", content_type="application/pdf")
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("hub_council_note_add"), data=payload)
        assert response.status_code == 302 and response["Location"] == council_notes.home_path()
        note = GuildMeetingNote.objects.council().get()
        assert note.created_by == lead and note.title == "November Council Meeting" and note.guild is None
        attachments = list(note.attachments.all())
        assert [a.is_file for a in attachments] == [True, False]
        assert attachments[1].url == "https://docs.example.com/budget"

    def it_re_renders_an_invalid_note_and_saves_nothing(client: Client):
        _login(client, _lead("lead"))
        response = client.post(reverse("hub_council_note_add"), data=_payload(title=""))
        assert response.status_code == 200 and b"data-meeting-note-form" in response.content
        assert not GuildMeetingNote.objects.exists()

    def it_draws_the_add_page_as_the_council_s(client: Client):
        _login(client, _lead("lead"))
        html = client.get(reverse("hub_council_note_add")).content.decode()
        assert "Add Council Meeting Notes" in html and "data-council-lock" in html
        assert (
            f'href="{council_notes.home_path()}" class="hub-btn hub-btn--sm hub-btn--ghost" data-meeting-note-back'
            in html
        )

    def it_lets_any_officer_edit_a_note_another_officer_posted(client: Client, django_capture_on_commit_callbacks):
        poster = _lead("poster")
        note = GuildMeetingNoteFactory(guild=None, title="Before zq", created_by=poster)
        _login(client, _staffer("staffer"))
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("hub_council_note_edit", args=[note.pk]), data=_payload(title="After zq"))
        assert response.status_code == 302
        note.refresh_from_db()
        assert note.title == "After zq" and note.created_by == poster

    def it_lets_an_admin_delete_a_note_and_its_attachments(client: Client):
        note = GuildMeetingNoteFactory(guild=None)
        GuildMeetingNoteAttachmentFactory(note=note)
        _login(client, _user("boss", fog_role=Member.FogRole.ADMIN))
        response = client.post(reverse("hub_council_note_delete", args=[note.pk]))
        assert response.status_code == 302 and response["Location"] == council_notes.home_path()
        assert not GuildMeetingNote.objects.exists() and not GuildMeetingNoteAttachment.objects.exists()

    def it_puts_delete_behind_the_confirm_in_the_notes_menu(client: Client):
        note = GuildMeetingNoteFactory(guild=None)
        _login(client, _lead("lead"))
        html = client.get(reverse("hub_council_notes")).content.decode()
        assert f"$dispatch('open-confirm', 'council-note-delete-{note.pk}')" in html
        assert f'action="{reverse("hub_council_note_delete", args=[note.pk])}"' in html

    def it_lists_every_council_note_on_the_all_page(client: Client):
        notes = [GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 1, day)) for day in range(1, 6)]
        guild_note = GuildMeetingNoteFactory(title="Guild only zq")
        _login(client, _lead("lead"))
        html = client.get(reverse("hub_council_notes")).content.decode()
        assert all(f'data-council-note="{note.pk}"' in html for note in notes)
        assert f'data-council-note="{guild_note.pk}"' not in html

    def it_says_so_with_no_notes(client: Client):
        _login(client, _lead("lead"))
        assert b"data-council-notes-empty" in client.get(reverse("hub_council_notes")).content


def describe_kept_off_guild_pages():
    def it_never_shows_a_council_note_on_a_guild_page_or_its_editor(client: Client):
        lead = _lead("lead")
        guild = lead.member.led_guilds.get()
        council = GuildMeetingNoteFactory(guild=None, title="Council secret zq")
        GuildMeetingNoteFactory(guild=guild, title="Guild notes zq")
        _login(client, lead)
        for url in (
            reverse("hub_guild_detail", args=[guild.slug]) + "?tab=meetings",
            reverse("hub_guild_edit", args=[guild.pk]) + "?tab=meeting_notes",
        ):
            html = client.get(url).content.decode()
            assert "Guild notes zq" in html, url
            assert "Council secret zq" not in html, url
        assert list(guild.meeting_notes.all()) == list(GuildMeetingNote.objects.for_guild(guild))
        assert council not in guild.meeting_notes.all()

    def it_answers_a_council_note_id_on_every_guild_note_url_with_a_404(client: Client):
        lead = _lead("lead")
        guild = lead.member.led_guilds.get()
        council = GuildMeetingNoteFactory(guild=None)
        _login(client, lead)
        assert client.get(reverse("hub_guild_meeting_note_edit", args=[guild.pk, council.pk])).status_code == 404
        assert client.post(reverse("hub_guild_meeting_note_delete", args=[guild.pk, council.pk])).status_code == 404
        assert GuildMeetingNote.objects.filter(pk=council.pk).exists()

    def it_names_its_scope():
        assert str(GuildMeetingNoteFactory(guild=None, title="Nov", meeting_date=date(2026, 11, 19))) == (
            "Nov — Council (2026-11-19)"
        )
        assert GuildMeetingNoteFactory(guild=None).is_council


def describe_telling_officers():
    def _post(client: Client, user: User, django_capture_on_commit_callbacks: Any) -> GuildMeetingNote:
        _login(client, user)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("hub_council_note_add"), data=_payload())
        return GuildMeetingNote.objects.council().get()

    def it_gives_every_active_officer_a_bell_and_an_email(client: Client, django_capture_on_commit_callbacks):
        poster = _lead("poster", preferred_name="Daisy")
        staffer = _staffer("staffer")
        former = _user("former", status=Member.Status.FORMER)
        GuildStaffMembershipFactory(member=former.member)
        plain = _user("plain")
        _post(client, poster, django_capture_on_commit_callbacks)
        told = set(Notification.objects.filter(trigger=EVENT).values_list("user__username", flat=True))
        assert told == {"poster", "staffer"}
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "poster@example.com",
            "staffer@example.com",
        ]
        bell = Notification.objects.get(trigger=EVENT, user=staffer)
        assert bell.title == "Council Meeting notes: November Council Meeting"
        assert "Daisy posted notes from the November 19 Council Meeting." in bell.body
        message = next(m for m in mail.outbox if m.to == ["staffer@example.com"])
        assert message.subject.endswith("Council Meeting notes: November Council Meeting")
        assert "posted by Daisy" in message.body and council_notes.home_path() in message.body
        assert former.username not in told and plain.username not in told

    def it_respects_the_email_opt_out_and_keeps_the_bell(client: Client, django_capture_on_commit_callbacks):
        # The bell is always on for every event (core.events.preferences); the email and push have the switches.
        poster = _lead("poster")
        _staffer("noemail")
        no_email = User.objects.get(username="noemail")
        NotificationPreference.objects.create(user=no_email, event_key=EVENT, channel="email", enabled=False)
        _post(client, poster, django_capture_on_commit_callbacks)
        belled = set(Notification.objects.filter(trigger=EVENT).values_list("user__username", flat=True))
        emailed = {address for message in mail.outbox for address in message.to}
        assert "noemail" in belled and "noemail@example.com" not in emailed
        assert "poster@example.com" in emailed

    def it_sends_nothing_on_edit_or_delete(client: Client, django_capture_on_commit_callbacks):
        poster = _lead("poster")
        _staffer("staffer")
        note = GuildMeetingNoteFactory(guild=None)
        _login(client, poster)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("hub_council_note_edit", args=[note.pk]), data=_payload(title="Edited zq"))
            client.post(reverse("hub_council_note_delete", args=[note.pk]))
        assert mail.outbox == [] and not Notification.objects.filter(trigger=EVENT).exists()

    def it_sends_once_however_often_the_task_runs():
        _staffer("staffer")
        note = GuildMeetingNoteFactory(guild=None)
        council_notes.notify_posted.call(note.pk)
        council_notes.notify_posted.call(note.pk)
        assert Notification.objects.filter(trigger=EVENT).count() == 1 and len(mail.outbox) == 1

    def it_sends_nothing_for_a_note_deleted_before_the_task_ran():
        _staffer("staffer")
        note = GuildMeetingNoteFactory(guild=None)
        pk = note.pk
        note.delete()
        council_notes.notify_posted.call(pk)
        assert mail.outbox == [] and not Notification.objects.exists()

    def it_never_tells_anyone_about_a_guild_note():
        _staffer("staffer")
        council_notes.notify_posted.call(GuildMeetingNoteFactory().pk)
        assert mail.outbox == []

    def it_words_a_note_whose_poster_is_gone():
        staffer = _staffer("staffer")
        council_notes.notify_posted.call(GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 3, 4)).pk)
        bell = Notification.objects.get(trigger=EVENT, user=staffer)
        assert bell.body == "Notes from the March 4 Council Meeting are up."
        assert "posted by" not in mail.outbox[0].body


def describe_posted_by_name():
    def it_reads_the_members_greeting_name_else_the_account():
        member_user = _user("withmember", preferred_name="Wren")
        assert GuildMeetingNoteFactory(created_by=member_user).posted_by_name == "Wren"
        bare = User.objects.create_user(username="bare", first_name="Ada", last_name="Lovelace")
        Member.objects.filter(user=bare).delete()
        bare.refresh_from_db()
        assert (
            GuildMeetingNote.objects.get(pk=GuildMeetingNoteFactory(created_by=bare).pk).posted_by_name
            == "Ada Lovelace"
        )
        nameless = User.objects.create_user(username="nameless")
        Member.objects.filter(user=nameless).delete()
        assert (
            GuildMeetingNote.objects.get(pk=GuildMeetingNoteFactory(created_by=nameless).pk).posted_by_name
            == "nameless"
        )
        assert GuildMeetingNoteFactory(created_by=None).posted_by_name == ""
