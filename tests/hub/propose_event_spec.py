"""BDD specs for the member "Propose an event" flow: policy branches on create, the
owner-scoped edit/resubmit loop, the "Your proposed events" surface, and withdraw."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.models import SiteConfiguration
from membership.models import CommunityEvent
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory


def _member(username: str) -> User:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, password="pass")


def _set_policy(value: str) -> None:
    config = SiteConfiguration.load()
    config.member_event_policy = value
    config.save()


def _payload(**overrides: str) -> dict:
    data = {
        "title": "My Event",
        "starts_at": "2026-08-01T18:00",
        "ends_at": "2026-08-01T20:00",
        "location": "",
        "description": "",
        "recurrence": "none",
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
def describe_create():
    def it_redirects_an_anonymous_user_to_login(client: Client):
        resp = client.get(reverse("hub_propose_event"))
        assert resp.status_code == 302
        assert "login" in resp["Location"]

    def it_sends_a_member_to_host_a_class_when_the_policy_is_disabled(client: Client):
        _member("d1")
        _set_policy(SiteConfiguration.MemberEventPolicy.DISABLED)
        client.login(username="d1", password="pass")
        assert client.get(reverse("hub_propose_event"))["Location"] == reverse("classes:teach_overview")
        resp = client.post(reverse("hub_propose_event"), data=_payload(), follow=True)
        assert resp.redirect_chain[0][0] == reverse("classes:teach_overview")
        assert "Host a Class to get yours started" in resp.content.decode()
        assert not CommunityEvent.objects.exists()

    def it_still_lets_a_proposer_edit_their_pending_proposal_when_disabled(client: Client):
        # The old edit link lands on the Calendar's composer, which opens the author's own
        # open proposal whatever the policy says.
        user = _member("d2")
        event = CommunityEventFactory(
            community=True, submitted_by=user, moderation_state=CommunityEvent.ModerationState.PENDING
        )
        _set_policy(SiteConfiguration.MemberEventPolicy.DISABLED)
        client.login(username="d2", password="pass")
        resp = client.get(reverse("hub_propose_event_edit", args=[event.pk]), follow=True)
        assert resp.redirect_chain == [(reverse("hub_event_edit", args=[event.pk]), 302)]
        assert resp.status_code == 200

    def it_submits_for_review_under_the_approval_policy(client: Client):
        user = _member("a1")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="a1", password="pass")
        resp = client.post(reverse("hub_propose_event"), data=_payload(title="Approval Event"))
        assert resp.status_code == 302
        event = CommunityEvent.objects.get(title="Approval Event")
        assert event.moderation_state == CommunityEvent.ModerationState.PENDING
        assert event.submitted_by == user
        assert event.is_site_wide

    def it_renders_the_video_link_field(client: Client):
        _member("vidf1")
        _set_policy(SiteConfiguration.MemberEventPolicy.OPEN)
        client.login(username="vidf1", password="pass")
        resp = client.get(reverse("hub_propose_event"), follow=True)
        assert b"Video link" in resp.content

    def it_saves_a_video_url_on_the_proposal(client: Client):
        _member("vidf2")
        _set_policy(SiteConfiguration.MemberEventPolicy.OPEN)
        client.login(username="vidf2", password="pass")
        client.post(
            reverse("hub_propose_event"),
            data=_payload(title="Streamed Proposal", video_url="https://meet.google.com/x"),
        )
        event = CommunityEvent.objects.get(title="Streamed Proposal")
        assert event.video_url == "https://meet.google.com/x"

    def it_publishes_immediately_under_the_open_policy(client: Client):
        _member("o1")
        _set_policy(SiteConfiguration.MemberEventPolicy.OPEN)
        client.login(username="o1", password="pass")
        resp = client.post(reverse("hub_propose_event"), data=_payload(title="Open Event"))
        assert resp.status_code == 302
        event = CommunityEvent.objects.get(title="Open Event")
        assert event.moderation_state == CommunityEvent.ModerationState.PUBLISHED
        assert event.sync_state == CommunityEvent.SyncState.PENDING

    def it_keeps_a_guild_picked_by_a_plain_member_on_a_plain_event(client: Client):
        # A plain member is never asked what kind of member event this is, so their proposal
        # is always the general kind — the guild they picked is who is hosting, not a meeting
        # they have the standing to call (#505).
        _member("g1")
        guild = GuildFactory()
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g1", password="pass")
        resp = client.post(reverse("hub_propose_event"), data=_payload(title="Guild Event", guild=str(guild.pk)))
        assert resp.status_code == 302
        event = CommunityEvent.objects.get(title="Guild Event")
        assert event.event_type == CommunityEvent.EventType.COMMUNITY
        assert event.guild == guild

    def it_asks_a_plain_member_neither_question(client: Client):
        _member("g2")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g2", password="pass")
        resp = client.get(reverse("hub_propose_event"), follow=True)
        assert "google_calendar_target" not in resp.context["form"].fields
        assert "event_type" not in resp.context["form"].fields

    def it_posts_a_plain_members_proposal_to_the_public_calendar(client: Client):
        _member("g2b")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g2b", password="pass")
        client.post(reverse("hub_propose_event"), data=_payload(title="Members Choice"))
        event = CommunityEvent.objects.get(title="Members Choice")
        assert event.google_calendar_target == CommunityEvent.GoogleCalendarTarget.PUBLIC
        assert event.event_type == CommunityEvent.EventType.COMMUNITY

    def it_asks_a_guild_lead_both_questions(client: Client):
        user = _member("g3")
        GuildFactory(name="Metals", guild_lead=user.member)
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g3", password="pass")
        html = client.get(reverse("hub_propose_event"), follow=True).content.decode()
        assert "Who is it for?" in html
        assert "What kind of event is this?" in html

    def it_lets_a_guild_lead_propose_their_guilds_meeting(client: Client):
        user = _member("g4")
        guild = GuildFactory(name="Forge", guild_lead=user.member)
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g4", password="pass")
        client.post(
            reverse("hub_propose_event"),
            data=_payload(
                title="Forge Meeting",
                guild=str(guild.pk),
                google_calendar_target="member",
                event_type="guild_meeting",
            ),
        )
        assert CommunityEvent.objects.get(title="Forge Meeting").event_type == CommunityEvent.EventType.GUILD_MEETING

    def it_narrows_a_guild_leads_guild_picker_to_their_own_guilds(client: Client):
        # Assert the picker's own queryset: every guild's name also renders in the sidebar.
        user = _member("g5")
        mine = GuildFactory(name="Mine", guild_lead=user.member)
        GuildFactory(name="Someone Elses")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g5", password="pass")
        resp = client.get(reverse("hub_propose_event"), follow=True)
        assert list(resp.context["form"].fields["guild"].queryset) == [mine]

    def it_offers_a_plain_member_every_active_guild(client: Client):
        _member("g6")
        open_to_all = GuildFactory(name="Open To All")
        GuildFactory(name="Retired Guild", is_active=False)
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="g6", password="pass")
        resp = client.get(reverse("hub_propose_event"), follow=True)
        assert list(resp.context["form"].fields["guild"].queryset) == [open_to_all]

    def it_re_renders_with_errors_on_an_invalid_submission(client: Client):
        _member("inv1")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="inv1", password="pass")
        # End before start → form error, page re-renders (200), nothing created.
        resp = client.post(
            reverse("hub_propose_event"),
            data=_payload(title="Bad", starts_at="2026-08-01T20:00", ends_at="2026-08-01T18:00"),
        )
        assert resp.status_code == 200
        assert not CommunityEvent.objects.filter(title="Bad").exists()


@pytest.mark.django_db
def describe_the_old_edit_url():
    """``/events/propose/<pk>/edit/`` is in every changes-requested email already sent, so it
    keeps working as a redirect to the Calendar's composer, which decides who may open the row
    (see community_events_spec for the author, a stranger and a published proposal)."""

    def it_redirects_to_the_calendars_composer(client: Client):
        user = _member("e1")
        event = CommunityEventFactory(
            community=True,
            moderation_state=CommunityEvent.ModerationState.CHANGES_REQUESTED,
            submitted_by=user,
            review_notes="Please add a description.",
        )
        client.login(username="e1", password="pass")
        resp = client.get(reverse("hub_propose_event_edit", args=[event.pk]))
        assert resp.status_code == 302
        assert resp["Location"] == reverse("hub_event_edit", args=[event.pk])

    def it_lands_the_author_on_their_proposal_with_the_reviewers_note(client: Client):
        user = _member("e1b")
        event = CommunityEventFactory(
            community=True,
            moderation_state=CommunityEvent.ModerationState.CHANGES_REQUESTED,
            submitted_by=user,
            review_notes="Please add a description.",
        )
        client.login(username="e1b", password="pass")
        resp = client.get(reverse("hub_propose_event_edit", args=[event.pk]), follow=True)
        assert resp.status_code == 200
        # Anchored on the note card's markup, which no changelog entry can reproduce.
        assert (
            '<p class="pl-nudge__lead"><strong>A reviewer asked for changes:</strong> Please add a description.</p>'
            in resp.content.decode()
        )

    def it_leaves_who_may_open_the_row_to_the_composer(client: Client):
        _member("e2")
        other = _member("e2other")
        event = CommunityEventFactory(community=True, pending=True, submitted_by=other)
        client.login(username="e2", password="pass")
        assert client.get(reverse("hub_propose_event_edit", args=[event.pk]), follow=True).status_code == 403

    def it_points_the_your_proposed_events_edit_button_straight_at_the_composer(client: Client):
        user = _member("e3")
        event = CommunityEventFactory(community=True, pending=True, submitted_by=user, title="Mine To Fix")
        client.login(username="e3", password="pass")
        body = client.get(reverse("hub_community_calendar")).content.decode()
        assert f'href="{reverse("hub_event_edit", args=[event.pk])}" class="hub-btn hub-btn--sm">Edit</a>' in body
        assert reverse("hub_propose_event_edit", args=[event.pk]) not in body


@pytest.mark.django_db
def describe_my_proposals_surface():
    def it_shows_the_members_own_non_published_proposals_with_status(client: Client):
        user = _member("mp1")
        CommunityEventFactory(community=True, pending=True, submitted_by=user, title="Mine Pending")
        client.login(username="mp1", password="pass")
        resp = client.get(reverse("hub_community_calendar"))
        assert b"Mine Pending" in resp.content
        assert b"Pending review" in resp.content

    def it_does_not_show_another_members_proposals(client: Client):
        _member("mp2")
        other = _member("mp2other")
        CommunityEventFactory(community=True, pending=True, submitted_by=other, title="Someone Elses")
        client.login(username="mp2", password="pass")
        resp = client.get(reverse("hub_community_calendar"))
        assert b"Someone Elses" not in resp.content

    def it_shows_the_empty_state_when_a_posted_proposal_is_refused(client: Client):
        _member("mp3")
        _set_policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        client.login(username="mp3", password="pass")
        resp = client.post(reverse("hub_propose_event"), data=_payload(title=""))
        assert b"You haven't proposed any events yet." in resp.content


@pytest.mark.django_db
def describe_withdraw():
    def it_deletes_the_owners_pending_proposal(client: Client):
        user = _member("w1")
        event = CommunityEventFactory(community=True, pending=True, submitted_by=user)
        client.login(username="w1", password="pass")
        resp = client.post(reverse("hub_event_withdraw", args=[event.pk]))
        assert resp.status_code == 302
        assert not CommunityEvent.objects.filter(pk=event.pk).exists()

    def it_404s_a_non_owner(client: Client):
        _member("w2")
        other = _member("w2other")
        event = CommunityEventFactory(community=True, pending=True, submitted_by=other)
        client.login(username="w2", password="pass")
        assert client.post(reverse("hub_event_withdraw", args=[event.pk])).status_code == 404
        assert CommunityEvent.objects.filter(pk=event.pk).exists()

    def it_404s_on_a_published_event(client: Client):
        user = _member("w3")
        event = CommunityEventFactory(community=True, submitted_by=user)  # PUBLISHED
        client.login(username="w3", password="pass")
        assert client.post(reverse("hub_event_withdraw", args=[event.pk])).status_code == 404

    def it_rejects_a_get(client: Client):
        user = _member("w4")
        event = CommunityEventFactory(community=True, pending=True, submitted_by=user)
        client.login(username="w4", password="pass")
        assert client.get(reverse("hub_event_withdraw", args=[event.pk])).status_code == 405
