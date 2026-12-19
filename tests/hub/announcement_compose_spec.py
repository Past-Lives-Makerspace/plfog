"""The announcement compose wizard views (/announcements/compose/) — page, drafts, send, mention.

Covers: GET renders both phases, the layout's Back (to Email Members) and both Save draft buttons;
audience gating (admins see site-wide, leads see their guilds, plain members get bounced
Home); shared drafts (anyone who may address a draft's stored audience may resume, save over,
send or delete it; anyone else gets a 404 or a refusal, never the row); Save draft's upsert, its
HX-Replace-Url and toasts; the recipient-count HTMX endpoint; the direct test-send (never the
spine); send permission re-checks, the guild materialization and the landing on the Sent tab;
the Ready to Send modal's busy_submit lock and a repeated send going out once (#1038); delete as a
full-page POST from the Announcements page.
"""

from __future__ import annotations

import json
import types
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db.models.signals import post_save
from django.test import Client
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import dateformat, timezone
from factory.django import mute_signals

from django.test import RequestFactory

from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import ClassOffering, Registration
from core.models import EventDelivery, Notification
from hub.forms import AnnouncementComposeForm, discord_channel_choices, split_audience
from hub.views import _announcement_previews, _compose_count_for, _compose_editable_guilds, _compose_first_error
from membership.models import (
    ANNOUNCEMENT_RESEND_WINDOW,
    AdminCapability,
    AnnouncementDraft,
    GuildAnnouncement,
    Member,
)
from tests.membership.factories import (
    AnnouncementDraftFactory,
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

_seq = {"n": 0}


def _login_admin(client: Client, username: str = "admin") -> User:
    user = User.objects.create_superuser(username=username, email=f"{username}@x.com", password="p")
    client.login(username=username, password="p")
    return user


def _login_lead(client: Client, guild, username: str = "lead"):
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@x.com", password="p")
    member = user.member
    guild.guild_lead = member
    guild.save(update_fields=["guild_lead"])
    client.login(username=username, password="p")
    return user, member


def _login_plain(client: Client, username: str = "plain") -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@x.com", password="p")
    client.login(username=username, password="p")
    return user


def _trigger(response) -> dict:
    return json.loads(response["HX-Trigger"])


def _sent_tab() -> str:
    return f"{reverse('hub_announcements')}?tab=sent"


def _draft_gone_toast(response) -> None:
    toast = _trigger(response)["showToast"]
    assert toast == {
        "message": "This draft can no longer be edited. It may have been sent or deleted.",
        "type": "error",
    }


def _valid_send_data(**overrides) -> dict:
    data = {
        "audience": "site",
        "title": "Heads up",
        "body": "<p>Hello everyone.</p>",
        "discord_channel": "none",
        "mention": "none",
        "draft_pk": "",
    }
    data.update(overrides)
    return data


def _guild_member(guild, email: str) -> Member:
    """A guild member with a signed in account at ``email``, so a guild send reaches someone."""
    _seq["n"] += 1
    member = MemberFactory()
    with mute_signals(post_save):
        user = User.objects.create_user(username=f"gm_{_seq['n']}", email=email, last_login=timezone.now())
    member.user = user
    member.save(update_fields=["user"])
    GuildMembershipFactory(guild=guild, member=member)
    return member


def _delivered(mailoutbox: list) -> tuple[int, int]:
    """How many bell entries and emails exist right now: one send moves it, a repeat must not."""
    return Notification.objects.count(), len(mailoutbox)


def describe_hub_compose_page():
    def it_renders_the_single_screen_composer_for_an_admin(client: Client):
        _login_admin(client)
        response = client.get(reverse("hub_compose"))
        assert response.status_code == 200
        content = response.content.decode()
        # One flat screen: audience picker + message + the delivery options (email + push + discord).
        assert 'name="audience"' in content
        assert "Delivery" in content
        assert 'name="push_message"' in content
        assert "Push Preview" in content
        assert "Reaching" in content
        assert "Send a Push Notification test to me" in content
        # Each channel is its own bordered section.
        assert "pl-compose-channel" in content
        # No multi-step wizard nav / "Next" buttons any more.
        assert "Next: email" not in content
        assert "pl-wizard-nav" not in content
        # The send path is intact: one form posting to send, with a Send submit.
        assert f'action="{reverse("hub_compose_send")}"' in content
        assert "Send email" in content

    def it_renders_the_back_link_and_both_save_draft_buttons(client: Client):
        # Replaces it_hides_the_drafts_panel_and_the_save_draft_button: Save draft is back, in
        # both phases' action rows, and the dead drafts panel stays gone.
        _login_admin(client)
        content = client.get(reverse("hub_compose")).content.decode()
        back = f'<a href="{reverse("hub_announcements")}" class="pl-back" data-pl-back>'
        assert content.count(back) == 1
        assert content.count("data-compose-save-draft") == 2
        # Two on the Email side, one on the Poll side (#1142, data-compose-poll-save).
        assert (
            content.count(f'hx-post="{reverse("hub_compose_save_draft")}" hx-include="closest form" hx-swap="none"')
            == 3
        )
        assert content.count("data-compose-poll-save") == 1
        assert 'id="compose-drafts"' not in content

    def it_has_no_drafts_list_partial_left_for_anything_to_include(settings):
        from pathlib import Path

        from django.template import TemplateDoesNotExist
        from django.template.loader import get_template

        with pytest.raises(TemplateDoesNotExist):
            get_template("hub/partials/_compose_drafts_list.html")
        root = Path(settings.BASE_DIR)
        sources = [*(root / "templates").rglob("*.html"), root / "hub" / "views.py"]
        assert [str(path) for path in sources if "_compose_drafts_list" in path.read_text(encoding="utf-8")] == []

    def it_puts_save_draft_before_the_primary_in_each_action_row(client: Client):
        _login_admin(client)
        content = client.get(reverse("hub_compose")).content.decode()
        first_save = content.index("data-compose-save-draft")
        assert first_save < content.index('goPreview()" :disabled')
        second_save = content.index("data-compose-save-draft", first_save + 1)
        assert content.index('@click="phase = 1">&larr; Back</button>') < second_save
        # The Email side's Send (the Poll side's Send poll opens the same modal, #1142).
        assert second_save < content.index('@click="sendModalOpen = true" data-compose-send>')

    def it_shows_no_back_link_to_a_lock_only_instructor_with_nothing_saved(client: Client):
        _user, _member, offering = _instructor(
            client, username="lockonly", slug=False, status=ClassOffering.Status.DRAFT
        )
        content = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1").content.decode()
        assert f'<a href="{reverse("hub_home")}" class="pl-back" data-pl-back>' in content
        assert f'<a href="{reverse("hub_announcements")}" class="pl-back"' not in content

    def it_offers_the_site_option_to_an_admin(client: Client):
        _login_admin(client)
        content = client.get(reverse("hub_compose")).content.decode()
        assert 'value="site"' in content

    def it_hides_the_site_option_from_a_guild_lead(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(reverse("hub_compose")).content.decode()
        assert 'value="site"' not in content
        assert f'value="guild:{guild.pk}"' in content

    def it_bounces_a_plain_member_home(client: Client):
        _login_plain(client)
        response = client.get(reverse("hub_compose"))
        assert response.status_code == 302
        assert response.url == reverse("hub_home")

    def it_has_exactly_one_wizard_form_and_only_send_is_a_submit(client: Client):
        _login_admin(client)
        content = client.get(reverse("hub_compose")).content.decode()
        # One wizard form posting to send.
        assert content.count(f'action="{reverse("hub_compose_send")}"') == 1
        start = content.index(f'action="{reverse("hub_compose_send")}"')
        form_html = content[start : content.index("</form>", start)]
        # Send opens a confirm modal (the button is type=button), so no submit lives in the form.
        assert form_html.count('type="submit"') == 0

    def it_locks_the_ready_to_send_modal_through_busy_submit(client: Client):
        _login_admin(client)
        content = client.get(reverse("hub_compose")).content.decode()
        start = content.index(f'action="{reverse("hub_compose_send")}"')
        form_tag = content[content.rindex("<form", 0, start) : content.index(">", start) + 1]
        for marker in ("data-pl-busy-submit", 'data-pl-busy-label="Sending..."', 'hx-boost="false"', "novalidate"):
            assert marker in form_tag, form_tag
        form_html = content[start : content.index("</form>", start)]
        # The modal sits inside the form, so the component's lock reaches both of its buttons: the
        # first tap relabels Yes, send it and disables both; Cancel holds its label.
        assert form_html.count('class="pl-modal pl-modal--sm"') == 1
        assert (
            'data-pl-busy @click="$refs.wizardForm.requestSubmit()"><span x-show="!scheduling()">Yes, send it</span>'
            '<span x-show="scheduling()" x-cloak>Yes, schedule it</span></button>'
        ) in form_html
        assert 'data-pl-busy="hold" @click="sendModalOpen = false">Cancel</button>' in form_html
        assert content.count("window.plBusySubmitBound") == 2, "busy_submit.html should be included exactly once"

    def it_pre_scopes_from_the_audience_query_param(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(reverse("hub_compose") + f"?audience=guild:{guild.pk}").content.decode()
        # The pre-scoped option is selected.
        assert f'value="guild:{guild.pk}"' in content

    def it_resumes_a_draft_you_own(client: Client):
        admin = _login_admin(client)
        draft = AnnouncementDraft.objects.create(author=admin, body="<p>Resume this body</p>")
        content = client.get(reverse("hub_compose_resume", args=[draft.pk])).content.decode()
        assert "Resume this body" in content

    def it_lets_an_admin_resume_another_admins_draft(client: Client):
        # Replaces it_404s_resuming_another_users_draft: drafts are shared by audience.
        other = User.objects.create_superuser(username="other", email="other@x.com", password="p")
        draft = AnnouncementDraftFactory(author=other, body="<p>Shared draft body</p>")
        _login_admin(client)
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert response.status_code == 200
        assert f'name="draft_pk" value="{draft.pk}"' in response.content.decode()

    def it_404s_a_lead_resuming_another_guilds_draft(client: Client):
        own, other = GuildFactory(), GuildFactory()
        _login_lead(client, own)
        theirs = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=other)
        assert client.get(reverse("hub_compose_resume", args=[theirs.pk])).status_code == 404

    def it_sends_a_reload_of_a_queued_drafts_resume_url_to_its_record(client: Client):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin, queued=True)
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert response.status_code == 302
        assert response.url == reverse("hub_announcement_sent", args=[draft.pk])

    def it_sends_a_reload_of_an_already_sent_drafts_resume_url_to_its_record(client: Client):
        # Replaces it_404s_resuming_an_already_sent_draft: Save draft writes the resume URL into
        # the address bar, so a reload after the send must land on the record, not a 404.
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin, sent=True)
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert response.status_code == 302
        assert response.url == reverse("hub_announcement_sent", args=[draft.pk])
        assert client.get(response.url).status_code == 200

    def it_404s_a_lead_reloading_another_guilds_sent_announcement(client: Client):
        own, other = GuildFactory(), GuildFactory()
        _login_lead(client, own)
        theirs = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=other, sent=True)
        assert client.get(reverse("hub_compose_resume", args=[theirs.pk])).status_code == 404

    def it_404s_resuming_a_missing_draft(client: Client):
        _login_admin(client)
        assert client.get(reverse("hub_compose_resume", args=[999999])).status_code == 404


def describe_hub_compose_save_draft():
    def it_saves_a_new_draft_and_returns_a_toast(client: Client):
        admin = _login_admin(client)
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(body="<p>Draft body</p>"))
        assert response.status_code == 200
        # The title is the auto category (site → "Makerspace Announcement"), not a member subject.
        assert AnnouncementDraft.objects.filter(author=admin, title="Makerspace Announcement").exists()
        assert _trigger(response)["showToast"] == {"message": "Draft saved.", "type": "success"}

    def it_returns_only_the_draft_pk_and_the_image_field_out_of_band_and_replaces_the_url(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(body="<p>v1</p>"))
        draft = AnnouncementDraft.objects.get()
        content = response.content.decode().strip()
        pk_input = f'<input type="hidden" id="compose-draft-pk" name="draft_pk" value="{draft.pk}" hx-swap-oob="true">'
        assert content.startswith(pk_input)
        # The image field (#1064) comes back with the stored image, so the next save does not upload it again.
        assert content[len(pk_input) :].strip().startswith('<div id="compose-image"')
        assert content.count('hx-swap-oob="true"') == 2
        assert "compose-drafts" not in content
        assert response["HX-Replace-Url"] == reverse("hub_compose_resume", args=[draft.pk])

    def it_upserts_the_same_row_on_a_second_save(client: Client):
        admin = _login_admin(client)
        client.post(reverse("hub_compose_save_draft"), _valid_send_data(body="<p>v1</p>"))
        draft = AnnouncementDraft.objects.get(author=admin)
        second = client.post(
            reverse("hub_compose_save_draft"), _valid_send_data(body="<p>v2 body</p>", draft_pk=str(draft.pk))
        )
        assert AnnouncementDraft.objects.count() == 1
        draft.refresh_from_db()
        assert draft.body == "<p>v2 body</p>"
        assert second["HX-Replace-Url"] == reverse("hub_compose_resume", args=[draft.pk])

    def it_makes_the_second_admin_the_author_of_a_shared_draft(client: Client):
        first = User.objects.create_superuser(username="first", email="first@x.com", password="p")
        draft = AnnouncementDraftFactory(author=first)
        second = _login_admin(client, username="second")
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(draft_pk=str(draft.pk)))
        assert response.status_code == 200
        draft.refresh_from_db()
        assert draft.author == second

    @pytest.mark.parametrize("state", ["sent", "queued", "deleted"])
    def it_404s_with_a_toast_and_makes_no_row_for_a_draft_gone_since_it_was_opened(client: Client, state: str):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin)
        if state == "sent":
            AnnouncementDraft.objects.filter(pk=draft.pk).update(sent_at=timezone.now())
        elif state == "queued":
            AnnouncementDraft.objects.filter(pk=draft.pk).update(send_requested_at=timezone.now())
        else:
            draft.delete()
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(draft_pk=str(draft.pk)))
        assert response.status_code == 404
        _draft_gone_toast(response)
        assert AnnouncementDraft.objects.count() == (0 if state == "deleted" else 1)

    def it_refuses_a_lead_saving_over_another_guilds_draft_and_leaves_it(client: Client):
        own, other = GuildFactory(), GuildFactory()
        _login_lead(client, own)
        theirs = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=other, body="<p>Theirs</p>")
        posted_own = client.post(
            reverse("hub_compose_save_draft"), _valid_send_data(audience=f"guild:{own.pk}", draft_pk=str(theirs.pk))
        )
        posted_theirs = client.post(
            reverse("hub_compose_save_draft"), _valid_send_data(audience=f"guild:{other.pk}", draft_pk=str(theirs.pk))
        )
        assert posted_own.status_code == 404
        assert posted_theirs.status_code == 403
        theirs.refresh_from_db()
        assert (theirs.audience, theirs.guild, theirs.body) == ("guild", other, "<p>Theirs</p>")
        assert AnnouncementDraft.objects.count() == 1

    def it_refuses_a_lead_retargeting_an_admins_site_draft_to_their_guild(client: Client):
        """The stored audience check: the posted audience alone would let the lead take the row."""
        admin = User.objects.create_superuser(username="boss", email="boss@x.com", password="p")
        site = AnnouncementDraftFactory(author=admin, body="<p>Site wide</p>")
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(
            reverse("hub_compose_save_draft"), _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(site.pk))
        )
        assert response.status_code == 404
        site.refresh_from_db()
        assert (site.audience, site.guild, site.author, site.body) == ("site", None, admin, "<p>Site wide</p>")

    def it_returns_an_error_toast_and_no_row_on_an_invalid_channel(client: Client):
        admin = _login_admin(client)
        # #general-chat has no webhook configured in tests, so the form rejects the channel.
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(discord_channel="general"))
        assert response.status_code == 204
        assert not AnnouncementDraft.objects.filter(author=admin).exists()

    def it_403s_a_lead_saving_a_site_wide_draft(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(audience="site"))
        assert response.status_code == 403


def describe_hub_compose_send():
    def it_queues_a_site_announcement_and_lands_on_the_sent_tab(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_send"), _valid_send_data())
        assert response.status_code == 302
        assert response.url == _sent_tab()
        listing = client.get(response.url).content.decode()
        draft = AnnouncementDraft.objects.get()
        assert f'data-announcement-row="{draft.pk}" data-announcement-state="sending"' in listing

    def it_lands_a_guild_send_on_the_sent_tab(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}"))
        assert response.url == _sent_tab()

    def it_sends_a_fresh_guild_compose_posted_twice_once(client: Client, mailoutbox):
        guild = GuildFactory()
        _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        data = _valid_send_data(audience=f"guild:{guild.pk}", send_email="on")
        first = client.post(reverse("hub_compose_send"), data)
        assert first.status_code == 302
        client.get(first.url)  # renders the first send's message away
        sent_once = _delivered(mailoutbox)
        assert sent_once[1] >= 1, "the first send should have emailed the guild"
        second = client.post(reverse("hub_compose_send"), data)
        assert second.status_code == 302
        assert second.url == _sent_tab()
        assert [m.message for m in get_messages(second.wsgi_request)] == ["This announcement was already sent."]
        assert AnnouncementDraft.objects.count() == 1
        assert GuildAnnouncement.objects.count() == 1
        assert _delivered(mailoutbox) == sent_once
        assert client.get(second.url).content.decode().count('data-announcement-state="sent"') == 1

    def it_sends_once_when_the_same_compose_is_posted_while_the_first_send_is_running(
        client: Client, mailoutbox, monkeypatch
    ):
        guild = GuildFactory()
        _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        data = _valid_send_data(audience=f"guild:{guild.pk}", send_email="on")
        real_send = AnnouncementDraft.send
        repeats: list = []

        def send_with_a_repeat_mid_flight(self: AnnouncementDraft) -> tuple[int, int]:
            # The repeat lands while this row's fan-out is still to run: saved seconds ago, unsent, unqueued.
            repeats.append(client.post(reverse("hub_compose_send"), data))
            return real_send(self)

        monkeypatch.setattr(AnnouncementDraft, "send", send_with_a_repeat_mid_flight)
        first = client.post(reverse("hub_compose_send"), data)
        assert first.status_code == 302
        assert first.url == _sent_tab()
        [second] = repeats
        assert second.status_code == 302
        assert second.url == _sent_tab()
        assert "This announcement was already sent." in [m.message for m in get_messages(second.wsgi_request)]
        assert AnnouncementDraft.objects.count() == 1
        assert GuildAnnouncement.objects.count() == 1
        assert len(mailoutbox) == 1  # the one member, from the first send alone
        draft = AnnouncementDraft.objects.get()
        assert (draft.sent_at is not None, draft.send_requested_at, draft.send_attempts) == (True, None, 1)

    def it_sends_once_when_the_same_draft_is_posted_again_while_its_send_is_running(
        client: Client, mailoutbox, monkeypatch
    ):
        guild = GuildFactory()
        user, _member = _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        draft = AnnouncementDraftFactory(author=user, audience=AnnouncementDraft.Audience.GUILD, guild=guild)
        data = _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(draft.pk), send_email="on")
        real_send = AnnouncementDraft.send
        repeats: list = []

        def send_with_a_repeat_mid_flight(self: AnnouncementDraft) -> tuple[int, int]:
            # Save draft or a resume put the pk in the form, so the repeat carries draft_pk while the send runs.
            repeats.append(client.post(reverse("hub_compose_send"), data))
            return real_send(self)

        monkeypatch.setattr(AnnouncementDraft, "send", send_with_a_repeat_mid_flight)
        first = client.post(reverse("hub_compose_send"), data)
        assert first.status_code == 302
        assert first.url == _sent_tab()
        [second] = repeats
        assert second.status_code == 302
        assert second.url == _sent_tab()
        assert "This announcement was already sent." in [m.message for m in get_messages(second.wsgi_request)]
        assert AnnouncementDraft.objects.count() == 1
        assert GuildAnnouncement.objects.count() == 1
        assert len(mailoutbox) == 1  # the one member, from the first send alone
        draft.refresh_from_db()
        assert (draft.sent_at is not None, draft.send_requested_at, draft.send_attempts) == (True, None, 1)

    def it_sends_a_fresh_compose_that_only_matches_a_draft_someone_saved(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        data = _valid_send_data(audience=f"guild:{guild.pk}")
        assert client.post(reverse("hub_compose_save_draft"), data).status_code == 200
        response = client.post(reverse("hub_compose_send"), data)
        assert response.url == _sent_tab()
        states = sorted(AnnouncementDraft.objects.values_list("sent_at", flat=True), key=lambda s: s is not None)
        assert states[0] is None and states[1] is not None  # the saved draft stays a draft; the send went out

    def it_queues_a_fresh_site_compose_posted_twice_once(client: Client):
        _login_admin(client)
        first = client.post(reverse("hub_compose_send"), _valid_send_data())
        client.get(first.url)  # renders the first send's message away
        queued_at = AnnouncementDraft.objects.get().send_requested_at
        second = client.post(reverse("hub_compose_send"), _valid_send_data())
        assert second.status_code == 302
        assert second.url == _sent_tab()
        draft = AnnouncementDraft.objects.get()
        assert (draft.send_requested_at, draft.sent_at) == (queued_at, None)
        assert [m.message for m in get_messages(second.wsgi_request)] == [
            "Your email is sending in the background. "
            f"It reaches {draft.recipient_count()} recipient(s) within 15 minutes."
        ]

    def it_sends_again_once_the_resend_window_has_passed(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        data = _valid_send_data(audience=f"guild:{guild.pk}")
        client.post(reverse("hub_compose_send"), data)
        AnnouncementDraft.objects.update(created_at=timezone.now() - ANNOUNCEMENT_RESEND_WINDOW - timedelta(seconds=1))
        response = client.post(reverse("hub_compose_send"), data)
        assert response.url == _sent_tab()
        assert AnnouncementDraft.objects.filter(sent_at__isnull=False).count() == 2
        assert GuildAnnouncement.objects.count() == 2

    def it_treats_a_different_body_sender_or_target_as_its_own_send(client: Client):
        guild, other = GuildFactory(), GuildFactory()
        _login_lead(client, guild)
        client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}"))
        client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", body="<p>Other.</p>"))
        assert AnnouncementDraft.objects.filter(sent_at__isnull=False).count() == 2
        _login_admin(client)  # another sender, the same text
        client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}"))
        client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{other.pk}"))
        assert AnnouncementDraft.objects.filter(sent_at__isnull=False).count() == 4

    def it_treats_the_same_message_to_other_people_as_its_own_send(client: Client, mailoutbox):
        guild = GuildFactory()
        _login_lead(client, guild)
        a = _guild_member(guild, "a@example.com")
        b = _guild_member(guild, "b@example.com")
        to_a = _valid_send_data(audience=f"guild:{guild.pk}", send_email="on", recipients=[f"user:{a.user_id}"])
        to_b = _valid_send_data(audience=f"guild:{guild.pk}", send_email="on", recipients=[f"user:{b.user_id}"])
        first = client.post(reverse("hub_compose_send"), to_a)
        second = client.post(reverse("hub_compose_send"), to_b)
        assert (first.url, second.url) == (_sent_tab(), _sent_tab())
        assert AnnouncementDraft.objects.filter(sent_at__isnull=False).count() == 2
        assert GuildAnnouncement.objects.count() == 2
        assert sorted(addr for message in mailoutbox for addr in message.to) == ["a@example.com", "b@example.com"]

    def it_sends_a_resumed_draft_whose_earlier_send_died_mid_way(client: Client):
        guild = GuildFactory()
        user, _member = _login_lead(client, guild)
        # A worker killed mid-send leaves the attempt counted and the row unsent. Once the window has
        # passed the mark means nothing, and resuming the draft must still send it.
        stranded = AnnouncementDraftFactory(
            author=user, audience=AnnouncementDraft.Audience.GUILD, guild=guild, send_attempts=1
        )
        assert stranded.sending_in_request
        AnnouncementDraft.objects.filter(pk=stranded.pk).update(
            updated_at=timezone.now() - ANNOUNCEMENT_RESEND_WINDOW - timedelta(seconds=1)
        )
        stranded.refresh_from_db()
        assert not stranded.sending_in_request
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(stranded.pk))
        )
        assert response.status_code == 302
        assert response.url == _sent_tab()
        stranded.refresh_from_db()
        assert (stranded.sent_at is not None, stranded.send_attempts) == (True, 1)
        assert GuildAnnouncement.objects.count() == 1

    def it_sends_a_resumed_draft_posted_twice_once(client: Client, mailoutbox):
        guild = GuildFactory()
        user, _member = _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        draft = AnnouncementDraftFactory(author=user, audience=AnnouncementDraft.Audience.GUILD, guild=guild)
        data = _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(draft.pk), send_email="on")
        first = client.post(reverse("hub_compose_send"), data)
        assert first.url == _sent_tab()
        client.get(first.url)  # renders the first send's message away
        sent_once = _delivered(mailoutbox)
        assert sent_once[1] == 1, "the first send should have emailed the one member"
        second = client.post(reverse("hub_compose_send"), data)
        assert second.status_code == 302
        assert second.url == reverse("hub_announcements")
        assert [m.message for m in get_messages(second.wsgi_request)] == [
            "This draft can no longer be edited. It may have been sent or deleted."
        ]
        assert AnnouncementDraft.objects.count() == 1
        assert GuildAnnouncement.objects.count() == 1
        assert _delivered(mailoutbox) == sent_once

    def it_refuses_a_draft_that_can_no_longer_be_edited_and_saves_nothing(client: Client):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin, sent=True, body="<p>Already out</p>")
        response = client.post(reverse("hub_compose_send"), _valid_send_data(draft_pk=str(draft.pk)))
        assert response.status_code == 302
        assert response.url == reverse("hub_announcements")
        assert [m.message for m in get_messages(response.wsgi_request)] == [
            "This draft can no longer be edited. It may have been sent or deleted."
        ]
        draft.refresh_from_db()
        assert draft.body == "<p>Already out</p>"
        assert AnnouncementDraft.objects.count() == 1

    def it_refuses_a_lead_sending_an_admins_site_draft_as_their_guild(client: Client, mailoutbox):
        admin = User.objects.create_superuser(username="boss", email="boss@x.com", password="p")
        site = AnnouncementDraftFactory(author=admin, body="<p>Site wide</p>")
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(site.pk))
        )
        assert response.url == reverse("hub_announcements")
        site.refresh_from_db()
        assert (site.audience, site.author, site.sent_at, site.send_requested_at) == ("site", admin, None, None)
        assert not GuildAnnouncement.objects.exists()
        assert mailoutbox == []

    def it_refuses_a_lead_sending_another_guilds_draft_and_leaves_it(client: Client):
        own, other = GuildFactory(), GuildFactory()
        _login_lead(client, own)
        theirs = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=other)
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{own.pk}", draft_pk=str(theirs.pk))
        )
        assert response.url == reverse("hub_announcements")
        theirs.refresh_from_db()
        assert (theirs.guild, theirs.sent_at) == (other, None)

    def it_names_whoever_presses_send_as_the_sender(client: Client):
        first = User.objects.create_superuser(username="first", email="first@x.com", password="p")
        guild = GuildFactory()
        draft = AnnouncementDraftFactory(author=first, audience=AnnouncementDraft.Audience.GUILD, guild=guild)
        second = _login_admin(client, username="second")
        client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", draft_pk=str(draft.pk)))
        draft.refresh_from_db()
        assert draft.sent_at is not None
        assert draft.author == second
        assert GuildAnnouncement.objects.get().author == second

    def it_re_renders_on_a_blank_body(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(body="<p><br></p>"))
        assert response.status_code == 200
        assert b"Add a message before sending." in response.content

    def it_403s_a_lead_sending_site_wide(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(audience="site"))
        assert response.status_code == 403

    def it_403s_a_lead_sending_to_a_guild_they_do_not_edit(client: Client):
        own = GuildFactory(name="Own")
        other = GuildFactory(name="Other")
        _login_lead(client, own)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{other.pk}"))
        assert response.status_code == 403

    def it_lets_a_lead_send_to_their_own_guild_and_materializes_a_post(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}"))
        assert response.status_code == 302
        assert GuildAnnouncement.objects.filter(guild=guild, moderation_state="published").exists()
        # A guild send still goes out in the request; only site-wide sends are queued.
        draft = AnnouncementDraft.objects.get(guild=guild)
        assert draft.sent_at is not None
        assert draft.send_requested_at is None


def describe_guild_page_only_send():
    """#1063: a guild send with Push, Email and Discord all off posts to the guild page and notifies nobody."""

    _PAGE_ONLY_LINE = "Posting to the guild page only. Nobody is notified."
    _PAGE_ONLY_CONFIRM = "This will post it to the top of the guild page right now. Nobody is notified."

    def it_carries_the_guild_page_wording_beside_the_send_wording(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}").content.decode()
        # The helper reads the same three switches as AnnouncementDraft.posts_to_guild_page_only.
        assert (
            "return this.audience.startsWith('guild') && !this.pushOn && !this.emailOn && !this.discordOn;"
        ) in content
        assert f'x-show="guildPageOnly()" x-cloak data-compose-guild-page-only>{_PAGE_ONLY_LINE}</p>' in content
        assert '<p class="pl-wizard-reach" x-show="!guildPageOnly()">' in content
        assert (
            '<span x-show="!guildPageOnly() &amp;&amp; !scheduling()">Send email</span><span x-show="scheduling()" x-cloak '
            'data-compose-schedule-label>Schedule email</span><span x-show="guildPageOnly()" x-cloak>Post to guild page</span>'
        ) in content
        # The confirm lines also read the Email | Poll picker (#1142): a poll has its own line.
        assert (
            f"x-show=\"kind === 'email' &amp;&amp; guildPageOnly()\" x-cloak data-compose-guild-page-only-confirm>{_PAGE_ONLY_CONFIRM}</p>"
            in content
        )
        assert (
            "x-show=\"kind === 'email' &amp;&amp; !guildPageOnly() &amp;&amp; !scheduling()\">This will send the email to"
        ) in content

    def it_posts_to_the_guild_page_and_tells_nobody(client: Client, mailoutbox):
        guild = GuildFactory()
        _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        body = "Zorbly glaze night moves to the back room."
        # No push_enabled, send_email or discord_enabled in the post: every switch is off.
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", body=f"<p>{body}</p>")
        )
        assert response.url == _sent_tab()
        assert [m.message for m in get_messages(response.wsgi_request)] == [
            "Posted to the guild page. Nobody was notified."
        ]
        post = GuildAnnouncement.objects.get()
        assert post.guild == guild
        assert Notification.objects.count() == 0
        assert mailoutbox == []
        assert not EventDelivery.objects.exists()
        assert body in client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert body in client.get(reverse("hub_guild_announcements", args=[guild.slug])).content.decode()

    def it_still_emails_and_rings_the_bell_with_email_on(client: Client, mailoutbox):
        guild = GuildFactory()
        _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", send_email="on")
        )
        assert [m.message for m in get_messages(response.wsgi_request)] == ["Email sent to 1 recipient(s)."]
        assert Notification.objects.count() == 1
        assert len(mailoutbox) == 1

    def it_still_rings_the_bell_with_only_push_on(client: Client, mailoutbox):
        guild = GuildFactory()
        _login_lead(client, guild)
        _guild_member(guild, "weaver@example.com")
        response = client.post(
            reverse("hub_compose_send"), _valid_send_data(audience=f"guild:{guild.pk}", push_enabled="on")
        )
        assert [m.message for m in get_messages(response.wsgi_request)] == ["Email sent to 1 recipient(s)."]
        assert Notification.objects.count() == 1
        assert mailoutbox == []


def describe_hub_compose_count():
    def it_pushes_the_count_and_returns_the_rescoped_picker(client: Client):
        _login_admin(client)
        response = client.get(reverse("hub_compose_count"), {"audience": "site"})
        assert response.status_code == 200
        assert "compose-count" in _trigger(response)
        assert b"compose-discord-picker" in response.content

    def it_403s_a_lead_asking_for_the_site_count(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.get(reverse("hub_compose_count"), {"audience": "site"})
        assert response.status_code == 403


def describe_hub_compose_test():
    def it_sends_a_test_to_the_author_only_and_never_the_spine(client: Client, mailoutbox):
        _login_admin(client, username="tester")
        response = client.post(reverse("hub_compose_test"), _valid_send_data())
        assert response.status_code == 204
        assert [m.to for m in mailoutbox] == [["tester@x.com"]]
        assert not EventDelivery.objects.exists()  # a test never touches the ledger

    def it_403s_a_plain_member(client: Client):
        _login_plain(client)
        assert client.post(reverse("hub_compose_test"), _valid_send_data()).status_code == 403


def describe_hub_compose_push_test():
    def it_403s_a_plain_member(client: Client):
        _login_plain(client)
        assert client.post(reverse("hub_compose_push_test")).status_code == 403

    def it_reports_when_no_devices_are_registered(client: Client):
        _login_admin(client, username="pusher")
        response = client.post(reverse("hub_compose_push_test"))
        assert response.status_code == 204
        assert "No push devices" in _trigger(response)["showToast"]["message"]

    def it_fires_a_test_at_the_authors_own_devices(client: Client, monkeypatch):
        from core import push_admin

        _login_admin(client, username="pusher")
        monkeypatch.setattr(
            push_admin, "send_test_push", lambda *a, **k: push_admin.TestSendResult(delivered=2, attempted=2)
        )
        response = client.post(reverse("hub_compose_push_test"))
        assert response.status_code == 204
        assert "2 device(s)" in _trigger(response)["showToast"]["message"]


def describe_hub_compose_delete_draft():
    def it_deletes_the_draft_and_returns_to_the_drafts_tab_with_a_message(client: Client):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin)
        response = client.post(reverse("hub_compose_delete_draft", args=[draft.pk]))
        assert response.status_code == 302
        assert response.url == reverse("hub_announcements")
        assert not AnnouncementDraft.objects.filter(pk=draft.pk).exists()
        assert [m.message for m in get_messages(response.wsgi_request)] == ["Draft deleted."]

    def it_lets_an_admin_delete_another_admins_draft(client: Client):
        # Replaces it_404s_deleting_another_users_draft: drafts are shared by audience.
        other = User.objects.create_superuser(username="other", email="other@x.com", password="p")
        draft = AnnouncementDraftFactory(author=other)
        _login_admin(client)
        assert client.post(reverse("hub_compose_delete_draft", args=[draft.pk])).status_code == 302
        assert not AnnouncementDraft.objects.filter(pk=draft.pk).exists()

    def it_404s_a_lead_deleting_another_guilds_draft_and_keeps_it(client: Client):
        own, other = GuildFactory(), GuildFactory()
        _login_lead(client, own)
        theirs = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=other)
        assert client.post(reverse("hub_compose_delete_draft", args=[theirs.pk])).status_code == 404
        assert AnnouncementDraft.objects.filter(pk=theirs.pk).exists()

    @pytest.mark.parametrize("trait", ["sent", "queued"])
    def it_404s_deleting_a_sent_or_queued_row_and_keeps_it(client: Client, trait: str):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin, **{trait: True})
        assert client.post(reverse("hub_compose_delete_draft", args=[draft.pk])).status_code == 404
        assert AnnouncementDraft.objects.filter(pk=draft.pk).exists()

    def it_sends_a_lock_only_instructor_home_after_their_last_draft_goes(client: Client):
        """They could open the page only because of this draft, so the page would refuse them."""
        user, _member, offering = _instructor(
            client, username="lastdraft", slug=False, status=ClassOffering.Status.DRAFT
        )
        draft = AnnouncementDraftFactory(
            author=user, audience=AnnouncementDraft.Audience.CLASS, class_offering=offering
        )
        response = client.post(reverse("hub_compose_delete_draft", args=[draft.pk]))
        assert response.status_code == 302
        assert response.url == reverse("hub_home")
        assert [m.message for m in get_messages(response.wsgi_request)] == ["Draft deleted."]
        assert not AnnouncementDraft.objects.filter(pk=draft.pk).exists()

    def it_keeps_a_lock_only_instructor_on_the_page_while_they_have_another_draft(client: Client):
        user, _member, offering = _instructor(
            client, username="twodrafts", slug=False, status=ClassOffering.Status.DRAFT
        )
        first, _second = (
            AnnouncementDraftFactory(author=user, audience=AnnouncementDraft.Audience.CLASS, class_offering=offering)
            for _ in range(2)
        )
        response = client.post(reverse("hub_compose_delete_draft", args=[first.pk]))
        assert response.url == reverse("hub_announcements")

    def it_answers_a_get_with_405(client: Client):
        admin = _login_admin(client)
        draft = AnnouncementDraftFactory(author=admin)
        assert client.get(reverse("hub_compose_delete_draft", args=[draft.pk])).status_code == 405
        assert AnnouncementDraft.objects.filter(pk=draft.pk).exists()

    def it_keeps_a_deleted_results_drafts_snapshot_and_its_stamp(client: Client):
        from tests.membership.factories import FundingSnapshotFactory

        _login_admin(client)
        snapshot = FundingSnapshotFactory(
            results={"votes_cast": 3, "results": [{"guild_name": "Metal", "funding": "100.00", "share_pct": 100.0}]}
        )
        made = snapshot.make_results_draft()
        client.post(reverse("hub_compose_delete_draft", args=[made.pk]))
        snapshot.refresh_from_db()
        assert snapshot.results_draft_created_at is not None
        assert snapshot.make_results_draft() is None
        assert not AnnouncementDraft.objects.exists()


def describe_hub_compose_preview():
    def it_returns_the_branded_iframe_preview(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_preview"), _valid_send_data(body="<p>hi</p>"))
        assert response.status_code == 200
        assert b"<iframe" in response.content
        # The email leads with the auto category (site → "Makerspace Announcement").
        assert b"Makerspace Announcement" in response.content

    def it_403s_a_plain_member(client: Client):
        _login_plain(client)
        assert client.post(reverse("hub_compose_preview"), _valid_send_data()).status_code == 403

    def it_previews_only_up_to_the_rich_text_size_limit(client: Client):
        from core.html_sanitize import RICH_TEXT_MAX_CHARS

        _login_admin(client)
        body = "<p>STARTMARK" + "x" * RICH_TEXT_MAX_CHARS + "ENDMARK</p>"
        response = client.post(reverse("hub_compose_preview"), _valid_send_data(body=body))
        assert response.status_code == 200
        assert b"STARTMARK" in response.content
        assert b"ENDMARK" not in response.content

    def describe_the_guild_page_card():
        """#1103: a guild audience gets the guild page card out of band, built as the send builds the post."""

        _OOB = '<div id="compose-guild-preview" data-compose-guild-preview hx-swap-oob="true">'

        def it_returns_the_card_for_a_guild_page_only_post_and_sends_nothing(client: Client, mailoutbox):
            guild = GuildFactory()
            _login_lead(client, guild)
            _guild_member(guild, "weaver@example.com")
            body = "<p>Zorbly kiln night moves.</p><ul><li>Bring tongs</li><li>Bring gloves</li></ul>"
            data = _valid_send_data(audience=f"guild:{guild.pk}", subject="Zorbly Kiln Night", body=body)
            content = client.post(reverse("hub_compose_preview"), data).content.decode()
            card = content[content.index(_OOB) :]
            assert '<h3 class="pl-guild-announcement__title">Zorbly Kiln Night</h3>' in card
            today = dateformat.format(timezone.localtime(), "M j, Y")
            assert f">{today}</time>" in card
            assert "<li>Bring tongs</li>" in card
            assert not GuildAnnouncement.objects.exists()
            assert not AnnouncementDraft.objects.exists()
            assert not Notification.objects.exists()
            assert mailoutbox == []

        def it_returns_the_card_beside_the_email_when_email_is_on(client: Client):
            guild = GuildFactory()
            _login_lead(client, guild)
            data = _valid_send_data(audience=f"guild:{guild.pk}", send_email="on")
            content = client.post(reverse("hub_compose_preview"), data).content.decode()
            assert "<iframe" in content
            assert "data-guild-announcement=" in content[content.index(_OOB) :]

        @pytest.mark.parametrize("audience", ["site", "instructor"])
        def it_returns_no_card_for_an_audience_without_a_page(client: Client, audience: str):
            _login_admin(client)
            content = client.post(reverse("hub_compose_preview"), _valid_send_data(audience=audience)).content.decode()
            assert _OOB in content
            assert "data-guild-announcement=" not in content

        def it_shows_the_card_as_the_send_saves_the_post(client: Client):
            guild = GuildFactory()
            _login_lead(client, guild)
            data = _valid_send_data(audience=f"guild:{guild.pk}", body="<p>One</p><p>Two <b>bold</b></p>")
            preview = client.post(reverse("hub_compose_preview"), data).content.decode()
            client.post(reverse("hub_compose_send"), data)
            post = GuildAnnouncement.objects.get()
            rendered = render_to_string("hub/partials/_guild_announcement_card.html", {"announcement": post})
            body = rendered[rendered.index("data-announcement-body>") : rendered.index("</div>")]
            assert body in preview


def describe_the_guild_page_panel():
    """#1103: step 2 carries a Guild Page panel for guild audiences, refreshed on its own."""

    def it_offers_the_panel_with_its_own_refresh_on_a_guild_compose(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}").content.decode()
        assert "css/guild-announcements.css" in content
        assert (
            """<div class="pl-compose-channel" x-show="audience.startsWith('guild')" x-cloak data-compose-guild-page"""
            ' data-guidance-target="announcements.guild-page-preview">'
            '\n        <h3 class="pl-compose-channel__title">Guild Page</h3>'
        ) in content
        assert '<div id="compose-guild-preview" data-compose-guild-preview>' in content
        assert 'x-ref="refreshGuildPreview" data-compose-guild-refresh' in content
        # The page only flow refreshes from the guild panel, never needing the email panel's button.
        assert (
            "else if (this.audience.startsWith('guild') && $refs.refreshGuildPreview) "
            "{ $refs.refreshGuildPreview.click(); }"
        ) in content


def describe_announcement_previews_guild_card():
    """#1103: ``_announcement_previews`` dates the guild card when it went out, or today for a draft."""

    def it_dates_a_draft_today(client: Client):
        guild = GuildFactory()
        draft = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=guild)
        card = _announcement_previews(draft)["guild_announcement"]
        assert card.pk is None
        assert timezone.localtime(card.published_at).date() == timezone.localdate()
        assert card.published_at == _announcement_previews(draft)["guild_announcement"].published_at

    def it_dates_a_sent_row_when_it_went_out(client: Client):
        guild = GuildFactory()
        sent_at = timezone.now() - timedelta(days=9)
        draft = AnnouncementDraftFactory(audience=AnnouncementDraft.Audience.GUILD, guild=guild, sent_at=sent_at)
        assert _announcement_previews(draft)["guild_announcement"].published_at == sent_at

    def it_has_no_card_for_a_site_draft(client: Client):
        assert _announcement_previews(AnnouncementDraftFactory())["guild_announcement"] is None


def describe_compose_edge_cases():
    def it_403s_an_unrecognized_audience_value(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(audience="bogus"))
        assert response.status_code == 403

    def it_toasts_the_first_field_error_for_a_non_title_problem(client: Client):
        admin = _login_admin(client)
        response = client.post(reverse("hub_compose_save_draft"), _valid_send_data(discord_channel="bogus"))
        assert response.status_code == 204
        assert _trigger(response)["showToast"]["type"] == "error"
        assert not AnnouncementDraft.objects.filter(author=admin).exists()

    def it_re_renders_send_on_an_invalid_form(client: Client):
        _login_admin(client)
        response = client.post(reverse("hub_compose_send"), _valid_send_data(discord_channel="bogus"))
        assert response.status_code == 200

    def it_sends_a_resumed_draft_by_pk(client: Client):
        from django.core.management import call_command

        admin = _login_admin(client)
        draft = AnnouncementDraft.objects.create(author=admin, title="Resume then send", body="<p>hi</p>")
        response = client.post(reverse("hub_compose_send"), _valid_send_data(title="R", draft_pk=str(draft.pk)))
        assert response.status_code == 302
        draft.refresh_from_db()
        # A site send is queued on the request and sent by the background job.
        assert draft.sent_at is None
        assert draft.send_requested_at is not None
        call_command("send_queued_announcements")
        draft.refresh_from_db()
        assert draft.sent_at is not None
        assert draft.send_requested_at is None

    def it_error_toasts_a_test_when_the_author_has_no_email(client: Client):
        MembershipPlanFactory()
        guild = GuildFactory()
        user, member = _login_lead(client, guild, username="noemail")
        user.email = ""
        user.save(update_fields=["email"])
        response = client.post(reverse("hub_compose_test"), _valid_send_data(audience=f"guild:{guild.pk}"))
        assert response.status_code == 204
        assert _trigger(response)["showToast"]["type"] == "error"

    def it_counts_a_guild_audience(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        response = client.get(reverse("hub_compose_count"), {"audience": f"guild:{guild.pk}"})
        assert response.status_code == 200
        assert _trigger(response)["compose-count"]["count"] == 0

    def it_resumes_a_guild_scoped_draft(client: Client):
        guild = GuildFactory()
        user, member = _login_lead(client, guild)
        draft = AnnouncementDraft.objects.create(
            author=user, audience=AnnouncementDraft.Audience.GUILD, guild=guild, title="Guild draft"
        )
        content = client.get(reverse("hub_compose_resume", args=[draft.pk])).content.decode()
        assert f'value="guild:{guild.pk}"' in content


def describe_AnnouncementComposeForm():
    def it_splits_the_audience_value():
        guild = GuildFactory()
        assert split_audience("site") == ("site", None, None)
        assert split_audience(f"guild:{guild.pk}") == ("guild", guild, None)
        assert split_audience("guild:abc") == ("guild", None, None)
        assert split_audience("bogus") == ("", None, None)

    def it_scopes_the_channel_choices_by_audience():
        assert ("guild", "Our Guild Channel") in discord_channel_choices("guild")
        assert all(value != "guild" for value, _ in discord_channel_choices("site"))
        # The shared #guild-officers channel is offered to both guild and site-wide audiences.
        assert ("officers", "#guild-officers") in discord_channel_choices("guild")
        assert ("officers", "#guild-officers") in discord_channel_choices("site")

    def it_rejects_an_unconfigured_guild_channel():
        guild = GuildFactory()  # no webhook configured
        form = AnnouncementComposeForm(
            {"audience": f"guild:{guild.pk}", "title": "T", "body": "<p>x</p>", "discord_channel": "guild"},
            is_admin=True,
            editable_guilds=[guild],
        )
        assert not form.is_valid()
        assert "discord_channel" in form.errors

    def it_defaults_a_blank_channel_to_none():
        form = AnnouncementComposeForm(
            {"audience": "site", "title": "T", "body": "<p>x</p>"}, is_admin=True, editable_guilds=[]
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["discord_channel"] == "none"

    def it_rejects_an_empty_audience():
        form = AnnouncementComposeForm(
            {"title": "T", "body": "<p>x</p>", "audience": ""}, is_admin=True, editable_guilds=[]
        )
        assert not form.is_valid()

    def it_flags_a_guild_audience_whose_guild_vanished():
        guild = GuildFactory()
        data = {"audience": f"guild:{guild.pk}", "title": "T", "body": "<p>x</p>", "discord_channel": "none"}
        form = AnnouncementComposeForm(data, is_admin=True, editable_guilds=[guild])
        guild.delete()  # gone between render and submit
        assert not form.is_valid()
        assert "audience" in form.errors

    def it_splits_a_class_audience_value():
        offering = ClassOfferingFactory()
        assert split_audience(f"class:{offering.pk}") == ("class", None, offering)
        assert split_audience("class:abc") == ("class", None, None)

    def it_offers_a_class_audience_for_each_taught_class():
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[], editable_classes=[offering])
        values = [value for value, _label in form._flat_audience_choices]
        assert f"class:{offering.pk}" in values

    def it_cleans_a_class_audience_into_the_class_offering():
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        form = AnnouncementComposeForm(
            {"audience": f"class:{offering.pk}", "title": "T", "body": "<p>x</p>"}, editable_classes=[offering]
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["class_offering"] == offering

    def it_flags_a_class_audience_whose_class_vanished():
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        data = {"audience": f"class:{offering.pk}", "title": "T", "body": "<p>x</p>"}
        form = AnnouncementComposeForm(data, editable_classes=[offering])
        offering.delete()  # gone between render and submit
        assert not form.is_valid()
        assert "audience" in form.errors

    def it_offers_no_discord_channel_for_a_class_audience():
        assert discord_channel_choices("class") == []

    def it_defaults_a_guild_with_discord_roles_to_pinging_its_role():
        guild = GuildFactory(name="Ceramics", discord_role_ids=["123"])
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        labels = dict(form.fields["mention"].choices)
        assert labels[AnnouncementDraft.Mention.ROLE.value] == "@Ceramics"
        assert form.fields["mention"].initial == AnnouncementDraft.Mention.ROLE.value

    def it_omits_the_role_ping_and_defaults_to_no_ping_without_configured_roles():
        # Regression for issue #271: the old @everyone default plus a shared channel
        # fallback pinged the whole makerspace from a webhook less guild.
        guild = GuildFactory(name="Roleless", discord_role_ids=[])
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        values = [value for value, _label in form.fields["mention"].choices]
        assert AnnouncementDraft.Mention.ROLE.value not in values
        assert form.fields["mention"].initial == AnnouncementDraft.Mention.NONE.value

    def it_defaults_a_webhook_less_guild_to_not_posting_even_with_shared_channels():
        # Regression for issue #271: the default fell through to site wide #general-chat.
        from core.models import SiteConfiguration

        config = SiteConfiguration.load()
        config.discord_general_webhook_url = "https://discord.com/api/webhooks/9/x"
        config.save()
        guild = GuildFactory(discord_webhook_url="")
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        assert form.fields["discord_channel"].initial == "none"

    def it_defaults_a_guild_with_its_own_webhook_to_its_own_channel():
        guild = GuildFactory(discord_webhook_url="https://discord.com/api/webhooks/9/x")
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        assert form.fields["discord_channel"].initial == "guild"

    def it_labels_the_guild_channel_with_its_real_name_when_synced():
        guild = GuildFactory(discord_channel_name="#glass", discord_webhook_url="https://d/hook")
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        labels = dict(form.fields["discord_channel"].choices)
        assert labels.get("guild") == "#glass"
        assert "Our Guild Channel" not in labels.values()

    def it_falls_back_to_a_generic_channel_label_before_a_sync():
        guild = GuildFactory(discord_channel_name="", discord_webhook_url="https://d/hook")
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        labels = dict(form.fields["discord_channel"].choices)
        assert labels.get("guild") == "your guild's channel"

    def it_defaults_the_three_channel_toggles_on():
        guild = GuildFactory()
        form = AnnouncementComposeForm(is_admin=False, editable_guilds=[guild])
        assert form.fields["push_enabled"].initial is True
        assert form.fields["send_email"].initial is True
        assert form.fields["discord_enabled"].initial is True

    def it_accepts_an_optional_push_message():
        form = AnnouncementComposeForm(
            {"audience": "site", "title": "T", "body": "<p>x</p>", "push_message": "Snow day. Closed."},
            is_admin=True,
            editable_guilds=[],
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["push_message"] == "Snow day. Closed."

    def it_rejects_a_push_message_past_the_cap():
        form = AnnouncementComposeForm(
            {"audience": "site", "title": "T", "body": "<p>x</p>", "push_message": "x" * 181},
            is_admin=True,
            editable_guilds=[],
        )
        assert not form.is_valid()
        assert "push_message" in form.errors


def describe_compose_helpers():
    def it_returns_no_guilds_for_a_non_admin_without_a_member():
        request = RequestFactory().get("/")
        assert list(_compose_editable_guilds(request, None)) == []

    def it_counts_zero_for_a_guild_audience_with_no_guild():
        assert _compose_count_for("guild", None) == 0

    def it_counts_the_site_audience_via_the_model():
        assert _compose_count_for("site", None) == 0  # no activated members seeded

    def it_counts_zero_for_a_class_audience_with_no_class():
        assert _compose_count_for("class", None, None) == 0

    def it_falls_back_when_no_field_specific_error_is_present():
        assert (
            _compose_first_error(types.SimpleNamespace(errors={"x": []})) == "Fix the highlighted fields before saving."
        )


def _instructor(
    client: Client,
    username: str = "instr",
    *,
    slug: bool = True,
    status: str = ClassOffering.Status.PUBLISHED,
):
    """Log in a member who teaches one class (PUBLISHED by default); returns (user, member, offering).

    ``slug=False`` makes a *teaching-only* instructor — no public instructor profile
    (``instructor_slug`` unset), which is the shape that used to bounce off the composer gate.

    ``instructor_oriented_at`` is what this helper's own docstring has always claimed and never
    set. It is the single source of truth for ``Member.can_create_classes``, so without it this
    fixture built a member merely *named* on a class rather than one who teaches it, and the nine
    specs below passed only because ``hub.views._can_announce_to_class`` compared
    ``instructor_id`` on its own. Since #371 item 1 that gate delegates to
    ``classes.access.class_access``, whose instructor leg has always required the grant as well,
    so the two now agree and the fixture has to mean what it says.

    Setting it changes none of these specs' subjects. ``slug=False`` is still slugless, which is
    the shape they were written for — ``_can_compose`` reads ``instructor_slug`` and the taught
    published classes, never this field — and the DRAFT-class specs still reach the gate through
    the lock alone, because the instructor leg is status-independent. The population this
    removes from the file, a named instructor who was never granted teaching, is pinned
    explicitly instead in ``classes/spec/views/send_email_affordance_spec.py`` so the coverage is
    moved rather than deleted.
    """
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@x.com", password="p")
    member = user.member
    member.instructor_oriented_at = timezone.now()
    if slug:
        member.instructor_slug = username
    member.save(update_fields=["instructor_oriented_at", "instructor_slug"])
    offering = ClassOfferingFactory(instructor=member, status=status)
    client.login(username=username, password="p")
    return user, member, offering


def describe_class_audience_views():
    def it_lets_an_instructor_open_the_composer(client: Client):
        _instructor(client)
        assert client.get(reverse("hub_compose")).status_code == 200

    def it_offers_the_instructors_class_as_an_audience(client: Client):
        _user, _member, offering = _instructor(client)
        content = client.get(reverse("hub_compose")).content.decode()
        assert f'value="class:{offering.pk}"' in content

    def it_sends_a_class_announcement_to_the_confirmed_roster(client: Client):
        _user, _member, offering = _instructor(client)
        student = MemberFactory()
        with mute_signals(post_save):
            student_user = User.objects.create_user(username="stu", email="stu@x.com", last_login=timezone.now())
        student.user = student_user
        student.save(update_fields=["user"])
        RegistrationFactory(class_offering=offering, member=student, status=Registration.Status.CONFIRMED)

        resp = client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(
                audience=f"class:{offering.pk}", title="Moved", body="<p>Thursday now.</p>", discord_channel=""
            ),
        )
        assert resp.status_code == 302
        assert Notification.objects.filter(user=student_user, trigger="class_announcement").exists()
        # A class send still goes out in the request; only site-wide sends are queued.
        draft = AnnouncementDraft.objects.get(class_offering=offering)
        assert draft.sent_at is not None
        assert draft.send_requested_at is None

    def it_forbids_sending_to_a_class_you_do_not_teach(client: Client):
        _instructor(client, username="teacher")
        other = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)  # a different instructor's class
        resp = client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(audience=f"class:{other.pk}", title="Nope", body="<p>x</p>", discord_channel=""),
        )
        assert resp.status_code == 403

    def it_stores_the_push_message_on_send(client: Client):
        _user, _member, offering = _instructor(client)
        client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(
                audience=f"class:{offering.pk}",
                title="T",
                body="<p>x</p>",
                discord_channel="",
                push_message="Thu 6pm, same room.",
            ),
        )
        draft = AnnouncementDraft.objects.latest("created_at")
        assert draft.push_message == "Thu 6pm, same room."

    def it_shows_the_waitlist_toggle_and_email_only_note_for_a_class(client: Client):
        _user, _member, offering = _instructor(client)
        RegistrationFactory(
            class_offering=offering, member=None, email="guest@x.com", status=Registration.Status.CONFIRMED
        )
        content = client.get(reverse("hub_compose"), {"audience": f"class:{offering.pk}"}).content.decode()
        assert "Also include the waitlist" in content
        assert "no app account" in content  # the email-only note
        assert "guest@x.com" in content

    def it_emails_a_guest_registrant_who_has_no_account(client: Client, mailoutbox):
        _user, _member, offering = _instructor(client)
        RegistrationFactory(
            class_offering=offering, member=None, email="guest@x.com", status=Registration.Status.CONFIRMED
        )
        resp = client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(
                audience=f"class:{offering.pk}", title="T", body="<p>hi</p>", discord_channel="", send_email="on"
            ),
        )
        assert resp.status_code == 302
        assert "guest@x.com" in {addr for message in mailoutbox for addr in message.to}

    def it_includes_the_waitlist_on_send_when_the_toggle_is_on(client: Client, mailoutbox):
        _user, _member, offering = _instructor(client)
        RegistrationFactory(
            class_offering=offering, member=None, email="wait@x.com", status=Registration.Status.WAITLISTED
        )
        client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(
                audience=f"class:{offering.pk}",
                title="T",
                body="<p>hi</p>",
                discord_channel="",
                send_email="on",
                include_waitlist="on",
            ),
        )
        assert "wait@x.com" in {addr for message in mailoutbox for addr in message.to}

    def it_rescopes_the_live_count_when_the_waitlist_is_included(client: Client):
        _user, _member, offering = _instructor(client)
        RegistrationFactory(class_offering=offering, member=None, email="c@x.com", status=Registration.Status.CONFIRMED)
        RegistrationFactory(
            class_offering=offering, member=None, email="w@x.com", status=Registration.Status.WAITLISTED
        )
        base = client.get(reverse("hub_compose_count"), {"audience": f"class:{offering.pk}"})
        assert json.loads(base["HX-Trigger"])["compose-count"]["count"] == 1
        widened = client.get(
            reverse("hub_compose_count"), {"audience": f"class:{offering.pk}", "include_waitlist": "on"}
        )
        assert json.loads(widened["HX-Trigger"])["compose-count"]["count"] == 2


def describe_locked_composer():
    def it_locks_the_audience_to_a_class_and_hides_the_picker(client: Client):
        _user, _member, offering = _instructor(client)
        content = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1").content.decode()
        assert "Sending to:" in content
        assert offering.title in content
        assert "Who is this for?" not in content  # the picker is replaced by the locked banner
        assert 'name="audience"' in content  # still submitted, as a hidden input

    def it_locks_the_audience_to_a_guild_for_a_lead(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}&lock=1").content.decode()
        assert "Sending to:" in content
        assert guild.name in content
        assert "Who is this for?" not in content

    def it_leaves_the_picker_when_not_locked(client: Client):
        _user, _member, offering = _instructor(client)
        content = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}").content.decode()
        assert "Who is this for?" in content
        assert "Sending to:" not in content


def describe_teaching_instructor_gate():
    def it_admits_a_slugless_teaching_instructor_to_the_locked_composer(client: Client):
        # The bug: is_instructor is the public-profile flag, so a real teacher without a slug
        # bounced to Home. The class page's button URL must land on the composer.
        _user, _member, offering = _instructor(client, username="noslug", slug=False)
        response = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1")
        assert response.status_code == 200
        content = response.content.decode()
        assert "Sending to:" in content
        assert f"Registrants of {offering.title}" in content

    def it_admits_a_slugless_teaching_instructor_to_the_open_composer(client: Client):
        # The broadened general gate: teaching a published class qualifies on its own, and the
        # class shows up as an audience option.
        _user, _member, offering = _instructor(client, username="noslug2", slug=False)
        response = client.get(reverse("hub_compose"))
        assert response.status_code == 200
        assert f'value="class:{offering.pk}"' in response.content.decode()

    def it_frames_the_locked_class_composer_as_emailing_the_registrants(client: Client):
        _user, _member, offering = _instructor(client)
        content = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1").content.decode()
        assert f"Email the registrants of {offering.title}" in content
        assert "This goes to everyone registered for this class." in content

    def it_keeps_the_announce_framing_for_a_locked_guild(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}&lock=1").content.decode()
        assert f"Email the members of {guild.name}" in content
        assert "This goes to everyone registered for this class." not in content

    def it_admits_the_instructor_of_an_unpublished_class_via_the_lock(client: Client):
        # A pending class's instructor legitimately emails early registrants before publish.
        _user, _member, offering = _instructor(
            client, username="draftteach", slug=False, status=ClassOffering.Status.DRAFT
        )
        response = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1")
        assert response.status_code == 200
        assert f"Email the registrants of {offering.title}" in response.content.decode()

    def it_sends_to_the_instructors_own_unpublished_class(client: Client):
        _user, _member, offering = _instructor(
            client, username="draftsend", slug=False, status=ClassOffering.Status.DRAFT
        )
        student = MemberFactory()
        with mute_signals(post_save):
            student_user = User.objects.create_user(username="stu3", email="stu3@x.com", last_login=timezone.now())
        student.user = student_user
        student.save(update_fields=["user"])
        RegistrationFactory(class_offering=offering, member=student, status=Registration.Status.CONFIRMED)
        response = client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(
                audience=f"class:{offering.pk}", title="Early note", body="<p>See you soon.</p>", discord_channel=""
            ),
        )
        assert response.status_code == 302
        assert Notification.objects.filter(user=student_user, trigger="class_announcement").exists()

    def it_still_bounces_a_plain_member_from_a_locked_class_they_do_not_teach(client: Client):
        _login_plain(client)
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        response = client.get(f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1")
        assert response.status_code == 302
        assert response.url == reverse("hub_home")

    def it_resumes_a_lock_only_teachers_own_draft(client: Client):
        # Saved from the locked composer; the resume URL carries no ?audience, so the gate
        # must judge the draft's own class audience instead of bouncing Home.
        user, _member, offering = _instructor(
            client, username="draftresume", slug=False, status=ClassOffering.Status.DRAFT
        )
        save = client.post(
            reverse("hub_compose_save_draft"),
            _valid_send_data(audience=f"class:{offering.pk}", body="<p>Early note draft</p>", discord_channel=""),
        )
        assert save.status_code == 200
        draft = AnnouncementDraft.objects.get(author=user)
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert "Early note draft" in content
        assert f'value="class:{offering.pk}"' in content  # the draft's class is a valid audience choice

    def it_admits_a_lock_only_teacher_to_the_push_test(client: Client):
        # The push-test button posts the whole form, so the audience travels with it and the
        # audience-aware gate admits the lock-only teacher (204 with a toast, never a 403).
        _user, _member, offering = _instructor(
            client, username="pushlock", slug=False, status=ClassOffering.Status.DRAFT
        )
        response = client.post(reverse("hub_compose_push_test"), {"audience": f"class:{offering.pk}"})
        assert response.status_code == 204

    def it_still_bounces_a_plain_member_from_a_locked_guild(client: Client):
        # A non-class pre-scope never admits on its own — only the general gate applies.
        _login_plain(client, username="plain2")
        guild = GuildFactory()
        response = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}&lock=1")
        assert response.status_code == 302
        assert response.url == reverse("hub_home")


def describe_send_announcement_entry_points():
    def it_shows_a_send_email_button_on_the_teach_class_page(client: Client):
        # The teach portal's own gate (instructor_oriented_at) used to be set by hand right here,
        # and nowhere else in this file. _instructor now sets it for everyone, which is what its
        # docstring always claimed; this spec needed it first because teach_class_detail reaches
        # class_access, which the composer gate now reaches too.
        _user, _member, offering = _instructor(client, username="teachbtn")
        content = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()
        assert "</svg>Send Email</a>" in content
        assert "</svg>Email Members</a>" not in content
        assert f"audience=class:{offering.pk}" in content

    def it_shows_an_email_members_button_to_guild_editors(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert "</svg>Email Members</a>" in content
        assert f"audience=guild:{guild.pk}" in content

    def it_shows_a_send_email_button_on_the_class_page(client: Client):
        # There is one per-class screen now, and its header carries the "Send Email" button
        # for whoever may use it. (The old admin path is a 302 onto this one.)
        _login_admin(client)
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        content = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()
        assert "</svg>Send Email</a>" in content
        assert "</svg>Email Members</a>" not in content
        assert f"audience=class:{offering.pk}" in content

    def it_lets_an_admin_send_to_a_class_they_do_not_teach_when_locked(client: Client):
        # The class page's button opens the locked composer; an admin who isn't the instructor must
        # still be able to send (the pre-scoped class becomes a valid audience choice).
        _login_admin(client)
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)  # taught by someone else
        student = MemberFactory()
        with mute_signals(post_save):
            student_user = User.objects.create_user(username="stu2", email="stu2@x.com", last_login=timezone.now())
        student.user = student_user
        student.save(update_fields=["user"])
        RegistrationFactory(class_offering=offering, member=student, status=Registration.Status.CONFIRMED)

        resp = client.post(
            reverse("hub_compose_send"),
            data=_valid_send_data(audience=f"class:{offering.pk}", title="Hi", body="<p>x</p>", discord_channel=""),
        )
        assert resp.status_code == 302
        assert Notification.objects.filter(user=student_user, trigger="class_announcement").exists()


def describe_admin_tools_sidebar_link():
    def it_shows_the_admin_tools_tab_to_an_admin(client: Client):
        _login_admin(client)
        content = client.get(reverse("hub_member_directory")).content.decode()
        assert reverse("hub_admin_tools") in content

    def it_shows_the_admin_tools_tab_to_a_guild_lead(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(reverse("hub_member_directory")).content.decode()
        assert reverse("hub_admin_tools") in content

    def it_shows_the_admin_tools_tab_to_an_instructor(client: Client):
        _instructor(client)
        content = client.get(reverse("hub_member_directory")).content.decode()
        assert reverse("hub_admin_tools") in content

    def it_shows_the_admin_tools_tab_to_a_slugless_teaching_instructor(client: Client):
        # Teaching a published class counts, with or without the public profile flag.
        _instructor(client, username="noslugtools", slug=False)
        content = client.get(reverse("hub_member_directory")).content.decode()
        assert reverse("hub_admin_tools") in content

    def it_hides_the_admin_tools_tab_from_a_plain_member(client: Client):
        _login_plain(client)
        content = client.get(reverse("hub_member_directory")).content.decode()
        assert reverse("hub_admin_tools") not in content


def describe_admin_tools_page():
    def it_shows_every_tool_to_a_webmaster_admin(client: Client):
        user = _login_admin(client)
        user.member.admin_capabilities.create(capability=AdminCapability.Capability.WEBMASTER)  # type: ignore[attr-defined]
        content = client.get(reverse("hub_admin_tools")).content.decode()
        # Email Members sits in a guild's section and in Classes since #1291, not in Admin.
        assert "data-tool-email-members" not in content
        assert f'href="{reverse("hub_orientations")}?view=bookings"' in content
        assert reverse("hub_admin_members") in content
        assert reverse("hub_push_test") in content

    def it_shows_announcements_and_orientations_to_a_guild_lead(client: Client):
        guild = GuildFactory()
        _login_lead(client, guild)
        content = client.get(reverse("hub_admin_tools")).content.decode()
        assert (
            f'<a class="hub-card pl-tool-card" href="{reverse("hub_announcements")}" data-tool-email-members '
            in content
        )
        assert f'href="{reverse("hub_orientations")}?view=bookings"' in content
        assert reverse("hub_admin_members") not in content  # admin-only card
        assert reverse("hub_push_test") not in content

    def it_shows_only_announcements_to_a_pure_instructor(client: Client):
        _instructor(client)
        content = client.get(reverse("hub_admin_tools")).content.decode()
        assert (
            f'<a class="hub-card pl-tool-card" href="{reverse("hub_announcements")}" data-tool-email-members '
            in content
        )
        assert f'href="{reverse("hub_orientations")}?view=bookings"' not in content  # lead/staff only
        assert reverse("hub_push_test") not in content  # admin-only

    def it_redirects_a_plain_member_home(client: Client):
        _login_plain(client)
        resp = client.get(reverse("hub_admin_tools"))
        assert resp.status_code == 302
        assert resp.url == reverse("hub_home")

    def describe_quickstart_guide_cards():
        """The two Quickstart tiles were removed from Admin Tools.

        This block used to pin their per-role gating: an admin saw both, a guild lead
        saw only the guild-lead guide, an instructor only the instructor guide. The
        tiles are gone, so the coverage is inverted rather than deleted — no role gets
        a Quickstart link on this page any more. The guides themselves stay published
        in the Help Center, which tests/hub/admin_tools_spec.py pins.
        """

        _QUICKSTART_HREFS = (
            "/help/running-a-guild/guild-lead-quickstart/",
            "/help/teaching/instructor-quickstart/",
        )

        def it_shows_neither_quickstart_to_an_admin(client: Client):
            _login_admin(client)
            content = client.get(reverse("hub_admin_tools")).content.decode()
            assert not [href for href in _QUICKSTART_HREFS if href in content]

        def it_shows_neither_quickstart_to_a_guild_lead(client: Client):
            guild = GuildFactory()
            _login_lead(client, guild)
            content = client.get(reverse("hub_admin_tools")).content.decode()
            assert not [href for href in _QUICKSTART_HREFS if href in content]

        def it_shows_neither_quickstart_to_a_pure_instructor(client: Client):
            _instructor(client)
            content = client.get(reverse("hub_admin_tools")).content.decode()
            assert not [href for href in _QUICKSTART_HREFS if href in content]


def _checked(form) -> list[str]:
    """The recipient values the checklist will render as checked.

    Read through the bound field, not ``fields["recipients"].initial``: a pre-selection lands in
    the FORM's initial and the field-level default is only the fallback, so reading the field
    alone would report None on exactly the path under test.
    """
    return form["recipients"].value()


def describe_hub_compose_roster_handoff():
    """``?recipients=`` narrows the checklist — the teaching portal's roster hand-off (§4a)."""

    def _class_with_registrant(email: str = "guest@example.com", **kwargs):
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        registration = RegistrationFactory(
            class_offering=offering, email=email, status=Registration.Status.CONFIRMED, **kwargs
        )
        return offering, registration

    def _compose(client: Client, offering, query: str = ""):
        url = f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1{query}"
        return client.get(url)

    def it_checks_only_the_handed_over_recipients(client: Client):
        _login_admin(client)
        offering, _first = _class_with_registrant("one@example.com")
        RegistrationFactory(class_offering=offering, email="two@example.com", status=Registration.Status.CONFIRMED)
        response = _compose(client, offering, "&recipients=custom:one@example.com")
        assert _checked(response.context["form"]) == ["custom:one@example.com"]

    def it_leaves_the_whole_roster_checked_without_the_param(client: Client):
        _login_admin(client)
        offering, _reg = _class_with_registrant("one@example.com")
        response = _compose(client, offering)
        assert _checked(response.context["form"]) == ["custom:one@example.com"]

    def it_ignores_a_token_that_is_not_on_the_roster(client: Client):
        """A hand-crafted ?recipients= must not pre-check somebody who never registered."""
        _login_admin(client)
        offering, _reg = _class_with_registrant("one@example.com")
        response = _compose(
            client, offering, "&recipients=custom:one@example.com&recipients=custom:stranger@example.com"
        )
        assert _checked(response.context["form"]) == ["custom:one@example.com"]

    def it_falls_back_to_the_whole_roster_when_no_token_survives(client: Client):
        """An empty checklist would read as "send to nobody" while the send path means everyone."""
        _login_admin(client)
        offering, _reg = _class_with_registrant("one@example.com")
        response = _compose(client, offering, "&recipients=user:999999")
        assert _checked(response.context["form"]) == ["custom:one@example.com"]

    def it_folds_in_the_waitlist_when_asked(client: Client):
        _login_admin(client)
        offering, _confirmed = _class_with_registrant("one@example.com")
        RegistrationFactory(class_offering=offering, email="waiting@example.com", status=Registration.Status.WAITLISTED)
        response = _compose(client, offering, "&recipients=custom:waiting@example.com&include_waitlist=1")
        form = response.context["form"]
        assert form.waitlist_included is True
        assert _checked(form) == ["custom:waiting@example.com"]

    def it_cannot_reach_a_waitlisted_student_without_that_flag(client: Client):
        """Which is exactly why the hand-off sets include_waitlist alongside the tokens."""
        _login_admin(client)
        offering, _confirmed = _class_with_registrant("one@example.com")
        RegistrationFactory(class_offering=offering, email="waiting@example.com", status=Registration.Status.WAITLISTED)
        response = _compose(client, offering, "&recipients=custom:waiting@example.com")
        assert _checked(response.context["form"]) == ["custom:one@example.com"]

    def it_ignores_recipients_with_no_audience_to_scope_them(client: Client):
        _login_admin(client)
        response = client.get(f"{reverse('hub_compose')}?recipients=custom:one@example.com")
        assert response.status_code == 200
        assert "recipients" not in response.context["form"].initial

    def it_bounces_an_unauthorized_reader_without_building_a_roster(client: Client):
        """The pre-selection reads a class roster, so it runs AFTER the permission gate."""
        MembershipPlanFactory()
        User.objects.create_user(username="nosy", password="p")
        client.login(username="nosy", password="p")
        offering, _reg = _class_with_registrant("one@example.com")
        response = client.get(
            f"{reverse('hub_compose')}?audience=class:{offering.pk}&lock=1&recipients=custom:one@example.com"
        )
        assert response.status_code == 302
        assert response.url == reverse("hub_home")

    def it_leaves_a_resumed_drafts_own_selection_alone(client: Client):
        """A draft may hold an off-roster member added via "add anyone" — never filter that."""
        admin = _login_admin(client)
        offering, _reg = _class_with_registrant("one@example.com")
        draft = AnnouncementDraft.objects.create(
            author=admin,
            audience=AnnouncementDraft.Audience.CLASS,
            class_offering=offering,
            recipient_selection={"users": [admin.pk], "custom": []},
        )
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert response.context["form"].initial["recipients"] == [f"user:{admin.pk}"]


def describe_site_members_who_never_logged_in():
    """Everyone means members who have logged in; the toggle widens a site send to the rest."""

    def _never_logged_in(username: str = "never") -> User:
        # create_user provisions an ACTIVE member whose account has never logged in.
        MembershipPlanFactory()
        return User.objects.create_user(username=username, email=f"{username}@x.com", password="p")

    def _toggle_input(content: str) -> str:
        import re

        match = re.search(r'<input[^>]*name="include_never_logged_in"[^>]*>', content)
        assert match
        return match.group(0)

    def _is_checked(tag: str) -> bool:
        # The attribute itself, not the word: the toggle's x-on:change reads $event.target.checked.
        import re

        return re.search(r"\schecked(?=[\s>/])", tag) is not None

    def it_shows_both_counts_and_the_toggle_off_to_an_admin(client: Client):
        _login_admin(client)
        _never_logged_in()
        response = client.get(reverse("hub_compose"))
        logged_in = _compose_count_for("site", None)
        assert response.context["site_reach"] == {
            "logged_in": logged_in,
            "never_logged_in": 1,
            "everyone": logged_in + 1,
        }
        content = response.content.decode()
        assert "data-compose-site-recipients" in content
        assert f"Everyone means the {logged_in} active member" in content
        assert "1 more has never logged in." in content
        assert "Also include members who haven" in content
        assert not _is_checked(_toggle_input(content))
        assert response.context["initial_recipient_count"] == logged_in

    def it_switches_the_count_in_the_browser_without_refreshing_the_discord_picker(client: Client):
        # The count refresh re-renders the Discord picker, which would drop the sender's channel.
        _login_admin(client)
        toggle = _toggle_input(client.get(reverse("hub_compose")).content.decode())
        assert "hx-get" not in toggle
        assert 'x-on:change="recipientCount = siteCount()"' in toggle

    def it_skips_the_site_counts_for_an_admin_locked_to_a_guild(client: Client):
        _login_admin(client)
        guild = GuildFactory()
        response = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}&lock=1")
        assert response.context["site_reach"] is None
        assert "data-compose-site-recipients" not in response.content.decode()

    def it_counts_the_guild_for_an_admin_who_starts_on_a_guild(client: Client):
        _login_admin(client)
        guild = GuildFactory()
        response = client.get(f"{reverse('hub_compose')}?audience=guild:{guild.pk}")
        assert response.context["site_reach"] is not None  # they can still switch to everyone
        assert response.context["initial_recipient_count"] == _compose_count_for("guild", guild)

    def it_hides_the_site_recipients_section_from_a_guild_lead(client: Client):
        _login_lead(client, GuildFactory())
        response = client.get(reverse("hub_compose"))
        assert response.context["site_reach"] is None
        assert "data-compose-site-recipients" not in response.content.decode()

    def it_counts_the_widened_site_audience_when_the_audience_changes_with_the_toggle_on(client: Client):
        _login_admin(client)
        _never_logged_in()
        url = reverse("hub_compose_count")
        base = _trigger(client.get(url, {"audience": "site"}))["compose-count"]["count"]
        widened = _trigger(client.get(url, {"audience": "site", "include_never_logged_in": "on"}))
        assert widened["compose-count"]["count"] == base + 1

    def it_queues_a_site_send_with_the_toggle_on(client: Client):
        _login_admin(client)
        client.post(reverse("hub_compose_send"), data=_valid_send_data(include_never_logged_in="on", send_email="on"))
        draft = AnnouncementDraft.objects.get()
        assert draft.send_requested_at is not None
        assert draft.include_never_logged_in is True

    def it_drops_the_toggle_for_a_guild_audience(client: Client):
        _login_admin(client)
        guild = GuildFactory()
        client.post(
            reverse("hub_compose_save_draft"),
            data=_valid_send_data(audience=f"guild:{guild.pk}", include_never_logged_in="on"),
        )
        assert AnnouncementDraft.objects.get().include_never_logged_in is False

    def it_resumes_a_draft_with_the_toggle_on_and_the_widened_count(client: Client):
        _login_admin(client)
        _never_logged_in()
        draft = AnnouncementDraftFactory(audience="site", include_never_logged_in=True)
        response = client.get(reverse("hub_compose_resume", args=[draft.pk]))
        assert _is_checked(_toggle_input(response.content.decode()))
        assert response.context["initial_recipient_count"] == _compose_count_for(
            "site", None, include_never_logged_in=True
        )
