"""Polls are one feature (#1764 part 1): email polls on a guild's Polls tab, Home and Past Polls; Send lands on the poll; a test send."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from membership.models import AnnouncementDraft, Guild, Member
from polls.models import (
    TEST_LINK_TOKEN,
    EmailPoll,
    EmailPollRow,
    GuildPolls,
    QuestionKind,
    ReminderLead,
    ResultsLevel,
    RowAction,
    RunLength,
    past_polls_page,
)
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MembershipPlanFactory,
)
from tests.polls.factories import poll_with, sent_email_poll

pytestmark = pytest.mark.django_db

GUILD = AnnouncementDraft.Audience.GUILD
SITE = AnnouncementDraft.Audience.SITE


def _login(client: Client, username: str, *, role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    member = user.member
    if member.fog_role != role:
        member.fog_role = role
        member.save(update_fields=["fog_role"])
        member.sync_user_permissions()
    client.force_login(user)
    return member


def _guild_poll(guild: Guild, title: str, *, days_ago: int = 0, **kwargs: object) -> EmailPoll:
    """A poll sent to ``guild``'s members ``days_ago`` days ago (a week long, so closed past 7)."""
    opened = timezone.now() - timedelta(days=days_ago, minutes=1)
    return sent_email_poll(now=opened, draft__audience=GUILD, draft__guild=guild, draft__title=title, **kwargs)


def _site_poll(title: str, *, days_ago: int = 0, **kwargs: object) -> EmailPoll:
    opened = timezone.now() - timedelta(days=days_ago, minutes=1)
    return sent_email_poll(now=opened, draft__audience=SITE, draft__title=title, **kwargs)


def _answer(poll: EmailPoll, member: Member) -> None:
    question = poll.questions.get()
    poll.answer(member=member, answers={question.pk: question.options.first().pk}, now=timezone.now())


def _row(poll: EmailPoll, member: Member | None, *, is_sender: bool = False) -> EmailPollRow:
    return EmailPollRow.for_poll(
        EmailPoll.objects.with_viewer(member).get(pk=poll.pk), member, timezone.now(), is_sender=is_sender
    )


def describe_the_querysets():
    def it_scopes_to_a_guild_and_to_everyone():
        guild = GuildFactory()
        here = _guild_poll(guild, "Zorblax here")
        _guild_poll(GuildFactory(), "Zorblax elsewhere")
        everyone = _site_poll("Zorblax everyone")

        assert list(EmailPoll.objects.for_guild(guild)) == [here]
        assert list(EmailPoll.objects.site_wide()) == [everyone]

    def it_puts_only_closed_guild_and_everyone_polls_on_past_polls():
        guild = GuildFactory()
        closed_guild = _guild_poll(guild, "Zorblax closed guild", days_ago=10)
        closed_site = _site_poll("Zorblax closed site", days_ago=10)
        _site_poll("Zorblax still open")
        sent_email_poll(now=timezone.now() - timedelta(days=10), draft__audience=AnnouncementDraft.Audience.LEADS)

        assert set(EmailPoll.objects.on_past_polls(timezone.now())) == {closed_guild, closed_site}

    def it_annotates_nothing_answered_for_no_viewer():
        poll = _site_poll("Zorblax nobody")

        row = EmailPoll.objects.with_viewer(None).get(pk=poll.pk)

        assert (row.answered, row.received, row.question_count) == (False, False, 1)


def describe_results_level_with_a_known_answer():
    def it_uses_the_answer_it_is_given_without_asking(client: Client):
        member = _login(client, "zorblaxknown")
        poll = _site_poll("Zorblax known")

        with CaptureQueriesContext(connection) as queries:
            level = poll.results_level(member, answered=True)

        assert level == ResultsLevel.FULL
        assert poll.results_level(member, answered=False) == ResultsLevel.NONE
        assert len(queries) == 0


def describe_EmailPollRow():
    def it_offers_answer_to_a_recipient_who_has_not_answered(client: Client):
        guild = GuildFactory()
        member = _login(client, "zorblaxrecipient")
        GuildMembershipFactory(guild=guild, member=member)
        poll = _guild_poll(guild, "Zorblax answer me")

        row = _row(poll, member)

        assert (row.is_open, row.action, row.shows_counts) == (True, RowAction.ANSWER, False)

    def it_offers_answer_to_anyone_on_a_poll_open_to_all(client: Client):
        member = _login(client, "zorblaxanyone")
        poll = _guild_poll(GuildFactory(), "Zorblax open to all")

        assert _row(poll, member).action == RowAction.ANSWER

    def it_offers_nothing_to_an_outsider_on_an_audience_only_poll(client: Client):
        member = _login(client, "zorblaxoutsider")
        poll = _guild_poll(GuildFactory(), "Zorblax members only")
        EmailPoll.objects.filter(pk=poll.pk).update(audience_only=True)

        assert _row(poll, member).action == RowAction.NONE

    def it_offers_results_once_answered(client: Client):
        guild = GuildFactory()
        member = _login(client, "zorblaxanswered")
        GuildMembershipFactory(guild=guild, member=member)
        poll = _guild_poll(guild, "Zorblax answered")
        _answer(poll, member)

        assert _row(poll, member).action == RowAction.RESULTS

    def it_offers_results_to_a_sender_with_the_counts(client: Client):
        member = _login(client, "zorblaxsender")
        poll = _guild_poll(GuildFactory(), "Zorblax sender", days_ago=10)

        row = _row(poll, member, is_sender=True)

        assert (row.is_open, row.action, row.shows_counts) == (False, RowAction.RESULTS, True)

    def it_offers_results_on_a_closed_poll_with_public_totals(client: Client):
        member = _login(client, "zorblaxpublic")
        poll = _site_poll("Zorblax public", days_ago=10)
        EmailPoll.objects.filter(pk=poll.pk).update(public_results=True)

        assert _row(poll, member).action == RowAction.RESULTS

    def it_offers_nothing_to_no_viewer():
        poll = _site_poll("Zorblax nobody")

        assert _row(poll, None).action == RowAction.NONE


def describe_GuildPolls_with_email_polls():
    def it_lists_open_polls_closing_soonest_first_then_past_ones_newest_first(client: Client):
        member = _login(client, "zorblaxtab")
        guild = GuildFactory()
        later = _guild_poll(guild, "Zorblax later")
        sooner = _guild_poll(guild, "Zorblax sooner", days_ago=3)
        old = _guild_poll(guild, "Zorblax old", days_ago=30)
        newer_past = _guild_poll(guild, "Zorblax newer past", days_ago=10)
        _guild_poll(GuildFactory(), "Zorblax not ours")

        tab = GuildPolls.load(guild, member, timezone.now())

        assert [row.poll for row in tab.email_open] == [sooner, later]
        assert [row.poll for row in tab.email_past] == [newer_past, old]
        assert bool(tab) is True
        assert not any(row.shows_counts for row in tab.email_open)

    def it_counts_answers_for_a_sender_in_the_same_query(client: Client):
        guild = GuildFactory()
        voter = _login(client, "zorblaxvoter")
        GuildMembershipFactory(guild=guild, member=voter)
        poll = _guild_poll(guild, "Zorblax counted")
        _answer(poll, voter)

        with CaptureQueriesContext(connection) as queries:
            tab = GuildPolls.load(guild, voter, timezone.now(), is_sender=True)

        row = tab.email_open[0]
        assert row.shows_counts is True
        assert (row.poll.answered_count, row.poll.sent_count) == (1, poll.recipients.count())
        assert len(queries) == 2

    def it_is_truthy_with_only_a_past_email_poll():
        guild = GuildFactory()
        _guild_poll(guild, "Zorblax only past", days_ago=10)

        assert bool(GuildPolls.load(guild, None, timezone.now())) is True


def describe_the_polls_tab():
    """#1764 AC3: the guild's email polls on its Polls tab."""

    def it_shows_the_lead_each_poll_with_its_state_count_and_button(client: Client):
        lead = _login(client, "zorblaxtablead")
        guild = GuildFactory(guild_lead=lead)
        open_poll = _guild_poll(guild, "Zorblax open one")
        past_poll = _guild_poll(guild, "Zorblax past one", days_ago=10)
        poll_with(
            "Laser",
            "Lathe",
            question="Zorblax old one?",
            guild=guild,
            opens_at=timezone.now() - timedelta(days=20),
            closes_at=timezone.now() - timedelta(days=13),
        )

        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        tab = html.split("data-guild-polls-tab", 1)[1]
        opened, past = tab.split("data-guild-past-polls", 1)

        assert "Zorblax open one" in opened and "data-guild-email-polls-open" in opened
        assert f'data-email-poll-row="{open_poll.pk}"' in opened
        assert f"0 of {open_poll.recipients.count()} answered" in opened
        assert 'data-email-poll-action="answer"' in opened
        assert "Zorblax past one" in past and "Closed" in past
        assert past.index("Zorblax past one") < past.index("Zorblax old one?")
        assert f'href="{past_poll.answer_path}"' in past

    def it_offers_a_member_answer_without_the_count(client: Client):
        guild = GuildFactory()
        member = _login(client, "zorblaxtabmember")
        GuildMembershipFactory(guild=guild, member=member)
        _guild_poll(guild, "Zorblax for you")

        html = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        tab = html.split("data-guild-polls-tab", 1)[1]

        assert 'data-guild-tab="polls"' in html
        assert 'data-email-poll-action="answer"' in tab
        assert "data-email-poll-count" not in tab
        assert "data-guild-new-poll" not in tab


def describe_home():
    """#1764 AC2 and AC4: Home's Poll block for an email poll to Everyone, and an admin's New Poll."""

    def it_shows_a_member_the_open_poll_with_answer(client: Client):
        _login(client, "zorblaxhome")
        poll = _site_poll("Zorblax home poll")
        _guild_poll(GuildFactory(), "Zorblax guild only")

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()
        block = html.split('data-block="poll"', 1)[1]

        assert f'data-poll-home="email-{poll.pk}"' in html
        assert f'data-home-email-poll="{poll.pk}"' in block
        assert "1 question · Closes" in block
        assert (
            f'href="{poll.answer_path}" class="pl-btn pl-btn--primary pl-btn--sm" data-home-email-poll-action="answer"'
            in block
        )
        assert "Zorblax guild only" not in html
        assert "data-home-new-poll" not in html

    def it_starts_folded_with_view_results_once_answered(client: Client):
        member = _login(client, "zorblaxhomeanswered")
        poll = _site_poll("Zorblax answered home")
        _answer(poll, member)

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

        assert f'data-poll-home="email-{poll.pk}" data-poll-answered' in html
        assert 'data-home-email-poll-action="results"' in html

    def it_keeps_an_old_poll_still_open_in_the_block(client: Client):
        _login(client, "zorblaxhomeold")
        old = poll_with("Laser", "Lathe", question="Zorblax old open?")
        _site_poll("Zorblax new open")

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

        assert f'data-poll-home="{old.pk}"' in html
        assert "data-home-email-poll=" not in html

    def it_shows_a_member_nothing_with_no_poll_open(client: Client):
        _login(client, "zorblaxhomenone")

        assert 'data-block="poll"' not in client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

    def it_gives_an_admin_new_poll_beside_an_open_poll(client: Client):
        _login(client, "zorblaxhomeadmin", role=Member.FogRole.ADMIN)
        _site_poll("Zorblax admin sees")

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

        assert (
            f'href="{reverse("hub_compose")}?audience=site&amp;kind=poll" class="pl-btn pl-btn--secondary pl-btn--sm pl-poll-home__new" data-home-new-poll'
            in html
        )
        assert "data-home-poll-empty" not in html

    def it_gives_an_admin_a_slim_block_with_no_poll_open(client: Client):
        _login(client, "zorblaxhomeadminnone", role=Member.FogRole.ADMIN)

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

        assert "data-home-poll-empty" in html
        assert "No poll is open. A poll to everyone shows here while it runs." in html
        assert "data-home-new-poll" in html


def describe_past_polls():
    """#1764 AC4: closed email polls alongside the old ones, by when they closed."""

    def it_lists_both_kinds_latest_close_first(client: Client):
        member = _login(client, "zorblaxpast")
        guild = GuildFactory(name="Zorblax Guild")
        newest = _guild_poll(guild, "Zorblax newest", days_ago=8)
        old = poll_with(
            "A",
            "B",
            question="Zorblax middle?",
            opens_at=timezone.now() - timedelta(days=20),
            closes_at=timezone.now() - timedelta(days=12),
        )
        oldest = _site_poll("Zorblax oldest", days_ago=30)

        page, entries = past_polls_page(member, timezone.now(), None, 10, guilds=Guild.objects.all())

        assert [entry.row.poll if entry.row else entry.card.poll for entry in entries] == [newest, old, oldest]
        assert page.paginator.count == 3
        html = client.get(reverse("polls:index")).content.decode()
        assert html.index("Zorblax newest") < html.index("Zorblax middle?") < html.index("Zorblax oldest")
        assert "data-email-poll-guild>Zorblax Guild<" in html
        assert "1 question" in html

    def it_pages_the_mix_ten_at_a_time(client: Client):
        member = _login(client, "zorblaxpages")
        for days in range(8, 20):
            _site_poll(f"Zorblax page {days}", days_ago=days)

        page, entries = past_polls_page(member, timezone.now(), "2", 10, guilds=Guild.objects.all())

        assert page.number == 2
        assert len(entries) == 2


def describe_a_hidden_guilds_polls():
    """A hidden guild (is_active off) is private to admins and its lead and staff (can_view_guild), so are its polls."""

    def _hidden_guild_with_closed_polls() -> Guild:
        guild = GuildFactory(name="Zorblax Hidden Guild", is_active=False)
        _guild_poll(guild, "Zorblax hidden email poll", days_ago=10)
        poll_with(
            "A",
            "B",
            question="Zorblax hidden old poll?",
            guild=guild,
            opens_at=timezone.now() - timedelta(days=20),
            closes_at=timezone.now() - timedelta(days=13),
        )
        _site_poll("Zorblax everyone past", days_ago=10)
        return guild

    def it_keeps_them_off_past_polls_for_a_member(client: Client):
        _hidden_guild_with_closed_polls()
        _login(client, "zorblaxhiddenmember")

        html = client.get(reverse("polls:index")).content.decode()

        assert "Zorblax everyone past" in html
        assert "Zorblax hidden email poll" not in html
        assert "Zorblax hidden old poll?" not in html
        assert "Zorblax Hidden Guild" not in html

    def it_shows_them_on_past_polls_to_the_guilds_staff(client: Client):
        guild = _hidden_guild_with_closed_polls()
        staff = _login(client, "zorblaxhiddenstaff")
        GuildStaffMembershipFactory(guild=guild, member=staff)

        html = client.get(reverse("polls:index")).content.decode()

        assert "Zorblax hidden email poll" in html
        assert "Zorblax hidden old poll?" in html

    def it_shows_them_on_past_polls_to_an_admin(client: Client):
        _hidden_guild_with_closed_polls()
        _login(client, "zorblaxhiddenadmin", role=Member.FogRole.ADMIN)

        html = client.get(reverse("polls:index")).content.decode()

        assert "Zorblax hidden email poll" in html
        assert "Zorblax hidden old poll?" in html

    def it_keeps_the_page_to_a_fixed_number_of_queries(client: Client):
        _hidden_guild_with_closed_polls()
        member = _login(client, "zorblaxhiddencount")
        request = type("Request", (), {"user": member.user, "view_as": None})()
        from membership.permissions import sidebar_guilds

        with CaptureQueriesContext(connection) as few:
            past_polls_page(member, timezone.now(), None, 10, guilds=sidebar_guilds(request))
        for days in range(30, 36):
            _site_poll(f"Zorblax more {days}", days_ago=days)
        with CaptureQueriesContext(connection) as more:
            past_polls_page(member, timezone.now(), None, 10, guilds=sidebar_guilds(request))

        assert len(more) == len(few)

    def it_keeps_them_off_the_guild_page_for_a_member(client: Client):
        guild = GuildFactory(name="Zorblax Hidden Open", is_active=False)
        _guild_poll(guild, "Zorblax hidden open poll")
        _login(client, "zorblaxhiddenvisitor")

        response = client.get(reverse("hub_guild_detail", args=[guild.slug]))

        assert response.status_code == 404
        assert "Zorblax hidden open poll" not in response.content.decode()

    def it_never_puts_a_guild_poll_on_home(client: Client):
        guild = GuildFactory(name="Zorblax Hidden Home", is_active=False)
        _guild_poll(guild, "Zorblax hidden home poll")
        _login(client, "zorblaxhiddenhome")

        html = client.get(f"{reverse('hub_home')}?tab=mine").content.decode()

        assert "Zorblax hidden home poll" not in html


def describe_sending_lands_on_the_poll():
    """#1764 AC5: Send poll lands on the poll's own page, not the Sent tab."""

    def _post(client: Client, audience: str) -> object:
        data = {
            "kind": "poll",
            "audience": audience,
            "discord_channel": "none",
            "mention": "none",
            "draft_pk": "",
            "body": "",
            "poll-title": "Zorblax Landing",
            "poll-intro": "",
            "poll-run_days": str(RunLength.ONE_WEEK),
            "poll-send_email": "on",
            "poll-remind_days_before": str(ReminderLead.ONE_DAY),
            "question-TOTAL_FORMS": "1",
            "question-INITIAL_FORMS": "0",
            "question-MIN_NUM_FORMS": "0",
            "question-MAX_NUM_FORMS": "10",
            "question-0-text": "Which zorblax?",
            "question-0-kind": QuestionKind.PICK_ONE,
            "question-0-option_1": "Zorwood",
            "question-0-option_2": "Zormetal",
        }
        return client.post(reverse("hub_compose_send"), data)

    def it_lands_a_guild_poll_on_its_page(client: Client):
        lead = _login(client, "zorblaxlander")
        guild = GuildFactory(guild_lead=lead)

        response = _post(client, f"guild:{guild.pk}")

        poll = EmailPoll.objects.get()
        assert response.status_code == 302
        assert response.url == poll.answer_path

    def it_lands_a_poll_to_everyone_on_its_page(client: Client):
        _login(client, "zorblaxsitelander", role=Member.FogRole.ADMIN)

        response = _post(client, "site")

        assert response.url == EmailPoll.objects.get().answer_path


def describe_the_test_send():
    """#1764 AC7: Send a test to me emails the live poll email; its link answers nothing."""

    URL = reverse("hub_compose_poll_test")

    def _data(**overrides: str) -> dict:
        data = {
            "kind": "poll",
            "audience": "site",
            "poll-title": "Zorblax Tested",
            "poll-intro": "A zorblax note.",
            "poll-run_days": str(RunLength.ONE_WEEK),
            "question-TOTAL_FORMS": "1",
            "question-INITIAL_FORMS": "0",
            "question-MIN_NUM_FORMS": "0",
            "question-MAX_NUM_FORMS": "10",
            "question-0-text": "Which zorblax?",
            "question-0-kind": QuestionKind.PICK_ONE,
            "question-0-option_1": "Zorwood",
            "question-0-option_2": "Zormetal",
        }
        data.update(overrides)
        return data

    def _toast(response: object) -> dict:
        return json.loads(response["HX-Trigger"])["showToast"]  # type: ignore[index]

    def it_emails_the_sender_the_live_email_and_saves_nothing(client: Client):
        _login(client, "zorblaxtester", role=Member.FogRole.ADMIN)

        response = client.post(URL, _data(), HTTP_HX_REQUEST="true")

        assert response.status_code == 204
        assert _toast(response)["message"] == "Test sent to zorblaxtester@example.com. Its link answers nothing."
        assert [message.to for message in mail.outbox] == [["zorblaxtester@example.com"]]
        sent = mail.outbox[0]
        assert sent.subject == "Poll: Zorblax Tested"
        assert reverse("polls:email_poll_link", args=[TEST_LINK_TOKEN]) in sent.body
        assert "A zorblax note." in sent.body
        assert not EmailPoll.objects.exists()
        assert not AnnouncementDraft.objects.exists()

    def it_says_why_a_poll_that_would_not_save_sends_nothing(client: Client):
        _login(client, "zorblaxbadtest", role=Member.FogRole.ADMIN)

        response = client.post(URL, _data(**{"poll-title": ""}))

        assert _toast(response) == {"message": "Give the poll a title.", "type": "error"}
        assert mail.outbox == []

    def it_needs_an_email_address(client: Client):
        member = _login(client, "zorblaxnoaddress", role=Member.FogRole.ADMIN)
        User.objects.filter(pk=member.user_id).update(email="")

        response = client.post(URL, _data())

        assert _toast(response)["type"] == "error"
        assert mail.outbox == []

    def it_refuses_someone_who_may_not_compose(client: Client):
        _login(client, "zorblaxnocompose")

        client.post(URL, _data())

        assert mail.outbox == []

    def it_answers_nothing_from_the_test_link(client: Client):
        response = client.get(reverse("polls:email_poll_link", args=[TEST_LINK_TOKEN]))

        assert response.status_code == 200
        html = response.content.decode()
        assert "data-email-poll-test-link" in html
        assert "This was a test. The real email's link answers the poll." in html


def describe_the_composer():
    """#1764 AC7 and AC8, and the heading: the Poll side in plain words, with Send a test to me."""

    def it_reads_new_poll_on_poll_and_email_members_on_email(client: Client):
        _login(client, "zorblaxheading", role=Member.FogRole.ADMIN)

        poll_html = client.get(f"{reverse('hub_compose')}?kind=poll").content.decode()
        email_html = client.get(reverse("hub_compose")).content.decode()

        assert "<title>New Poll" in poll_html
        assert "<span x-show=\"kind === 'poll'\" data-compose-poll-heading>New Poll</span>" in poll_html
        assert "<span x-show=\"kind === 'poll'\" x-cloak data-compose-poll-heading>New Poll</span>" in email_html
        assert "<title>Email Members" in email_html
        assert "$dispatch('compose-kind', $event.target.value)" in email_html

    def it_says_the_switches_in_plain_words_with_a_one_line_hint_and_a_test_button(client: Client):
        _login(client, "zorblaxcopy", role=Member.FogRole.ADMIN)

        html = client.get(f"{reverse('hub_compose')}?kind=poll").content.decode()

        for label in (
            "Email everyone a link when it opens",
            "Remind anyone who hasn't answered",
            "Only the people I send it to can answer",
            "Let any member see the totals",
        ):
            assert f'<div class="pl-toggle-label">{label}' in html
        assert "data-compose-write-in-hint>People who pick this type their own answer.</p>" in html
        assert (
            f'data-compose-poll-test data-guidance-target="announcements.poll-test"\n          hx-post="{reverse("hub_compose_poll_test")}"'
            in html
        )


def describe_guild_settings():
    """#1764 AC9: Email Your Members first on the Email Members tab, above the mailing list."""

    def it_puts_email_your_members_above_the_mailing_list(client: Client):
        lead = _login(client, "zorblaxsettings")
        guild = GuildFactory(guild_lead=lead)

        html = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        tab = html.split("x-show=\"section === 'announcements'\"", 1)[1]

        assert tab.index("data-guild-email-card") < tab.index('id="mailing-list"')
