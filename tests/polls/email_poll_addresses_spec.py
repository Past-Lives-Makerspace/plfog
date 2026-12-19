"""Mailing list addresses answer a guild's poll (#1764 part 2, AC10 and AC11)."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core import mail
from django.core.signing import dumps
from django.db import IntegrityError, connection, transaction
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals

from membership.models import AnnouncementDraft, Guild, GuildMailingListOptOut, Member
from polls.models import (
    BAD_LINK,
    DIFFERENT_GROUP,
    POLL_CLOSED,
    AnswerRefusedError,
    BadPollLinkError,
    EmailPoll,
    EmailPollPage,
    MAILING_LIST_GUEST,
    EmailPollRecipient,
    EmailPollResponse,
    QuestionKind,
    QuestionSpec,
    send_due_poll_reminders,
)
from tests.membership.factories import (
    AnnouncementDraftFactory,
    GuildFactory,
    GuildMailingListEmailFactory,
    GuildMembershipFactory,
    MemberFactory,
)
from tests.polls.factories import sent_email_poll

pytestmark = pytest.mark.django_db

WHEN = QuestionSpec("Which Zorblax night?", QuestionKind.PICK_ONE, ("Monday", "Tuesday"), write_in="Another night")
NOTES = QuestionSpec("Anything else?", QuestionKind.OPEN)
LIST_ADDRESS = "friend-zorblax@example.com"
_seq = {"n": 0}


def _member(guild: Guild | None = None, *, email: str = "") -> Member:
    _seq["n"] += 1
    member = MemberFactory(full_legal_name=f"Zorblax Member {_seq['n']}")
    with mute_signals(post_save):
        user = User.objects.create_user(
            username=f"zma_{_seq['n']}", email=email or f"zma{_seq['n']}@example.com", last_login=timezone.now()
        )
    member.user = user
    member.save(update_fields=["user"])
    if guild is not None:
        GuildMembershipFactory(guild=guild, member=member)
    return member


def _guild_with_list(*addresses: str) -> Guild:
    guild = GuildFactory()
    for address in addresses or (LIST_ADDRESS,):
        GuildMailingListEmailFactory(guild=guild, email=address)
    return guild


def _poll(guild: Guild, *, opened=None, audience=AnnouncementDraft.Audience.GUILD, **draft_fields) -> EmailPoll:
    draft = AnnouncementDraftFactory(
        kind=AnnouncementDraft.Kind.POLL, audience=audience, guild=guild, title="Zorblax Night", **draft_fields
    )
    return sent_email_poll(WHEN, NOTES, now=opened or timezone.now(), draft=draft)


def _answers(poll: EmailPoll, pick: str = "Monday", note: str = "") -> dict:
    when, notes = poll.questions.order_by("position")
    return {when.pk: [when.options.get(text=pick).pk], notes.pk: note}


def _close(poll: EmailPoll) -> None:
    now = timezone.now()
    EmailPoll.objects.filter(pk=poll.pk).update(opens_at=now - timedelta(days=2), closes_at=now - timedelta(minutes=1))


def describe_who_it_is_sent_to():
    def it_records_each_list_address_lower_cased_beside_the_members():
        guild = _guild_with_list("Friend-Zorblax@Example.com", "other-zorblax@example.com")
        member = _member(guild)

        poll = _poll(guild)

        assert set(poll.recipients.filter(member__isnull=False).values_list("member_id", flat=True)) == {member.pk}
        assert sorted(poll.recipients.filter(member__isnull=True).values_list("email", flat=True)) == [
            "friend-zorblax@example.com",
            "other-zorblax@example.com",
        ]

    def it_leaves_out_an_address_a_member_recipient_already_uses():
        guild = _guild_with_list(LIST_ADDRESS)
        _member(guild, email="Friend-Zorblax@example.com")

        poll = _poll(guild)

        assert not poll.recipients.filter(member__isnull=True).exists()

    def it_keeps_to_the_saved_checklist_of_addresses():
        guild = _guild_with_list(LIST_ADDRESS, "skip-zorblax@example.com")

        poll = _poll(guild, recipient_selection={"users": [], "custom": [LIST_ADDRESS]})

        assert list(poll.recipients.filter(member__isnull=True).values_list("email", flat=True)) == [LIST_ADDRESS]

    def it_leaves_out_an_address_that_unsubscribed_even_on_the_saved_checklist():
        guild = _guild_with_list(LIST_ADDRESS, "left-zorblax@example.com")
        GuildMailingListOptOut.objects.create(guild=guild, email="left-zorblax@example.com")

        poll = _poll(guild, recipient_selection={"users": [], "custom": [LIST_ADDRESS, "left-zorblax@example.com"]})

        assert list(poll.recipients.filter(member__isnull=True).values_list("email", flat=True)) == [LIST_ADDRESS]

    def it_sends_no_address_the_poll_with_its_email_off():
        poll = _poll(_guild_with_list(), send_email=False)

        assert not poll.recipients.filter(member__isnull=True).exists()

    def it_has_no_addresses_for_any_other_audience():
        draft = AnnouncementDraftFactory(kind=AnnouncementDraft.Kind.POLL, audience=AnnouncementDraft.Audience.SITE)

        assert draft.poll_recipient_emails() == set()

    def it_records_an_address_once_however_often_it_is_recorded():
        poll = _poll(_guild_with_list())

        poll.record_addresses({LIST_ADDRESS, f" {LIST_ADDRESS.upper()} ", ""})

        assert poll.recipients.filter(member__isnull=True).count() == 1

    def it_counts_addresses_among_those_sent_it():
        guild = _guild_with_list()
        _member(guild)

        poll = EmailPoll.objects.with_counts().get(pk=_poll(guild).pk)

        assert poll.sent_count == 2

    def it_holds_a_row_to_exactly_one_of_member_and_address():
        poll = _poll(_guild_with_list())

        with pytest.raises(IntegrityError), transaction.atomic():
            EmailPollRecipient.objects.create(poll=poll, member=None, email="")
        with pytest.raises(IntegrityError), transaction.atomic():
            EmailPollRecipient.objects.create(poll=poll, member=_member(), email="both-zorblax@example.com")
        with pytest.raises(IntegrityError), transaction.atomic():
            EmailPollRecipient.objects.create(poll=poll, email=LIST_ADDRESS)

    def it_reads_each_row_in_words():
        poll = _poll(_guild_with_list())
        row = poll.recipients.get(member__isnull=True)
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll), now=timezone.now())

        assert str(row) == f"Poll {poll.pk} sent to {LIST_ADDRESS}"
        assert str(EmailPollResponse.objects.get()) == f"{LIST_ADDRESS} answered poll {poll.pk}"


def describe_the_email():
    def it_emails_each_address_its_own_link_and_no_polls_page():
        guild = _guild_with_list()
        mail.outbox.clear()
        poll = _poll(guild)

        assert poll.deliver() == 1
        (sent,) = [message for message in mail.outbox if message.to == [LIST_ADDRESS]]
        # The token carries a timestamp, so read it back rather than compare strings.
        token = re.search(r"/polls/ask/address/([^/\s]+)/", sent.body).group(1)
        assert EmailPoll.read_address_token(token, timezone.now()) == (poll, LIST_ADDRESS)
        assert "Hi there," in sent.body
        assert "All your polls" not in sent.body
        assert "See all your polls" not in sent.alternatives[0][0]
        # A guild mailing list guest's email (#1766): its own unsubscribe line and headers, no account footer.
        url = re.search(r"Unsubscribe: (\S+)", sent.body).group(1)
        assert f"You're on the {guild.name} mailing list. Unsubscribe: {url}" in sent.body
        assert f"You're on the {guild.name} mailing list." in sent.alternatives[0][0]
        assert sent.extra_headers["List-Unsubscribe"] == f"<{url}>"
        assert "Manage your email preferences" not in sent.body
        assert "because you have a Past Lives Makerspace account" not in sent.alternatives[0][0]

    def it_skips_an_address_that_unsubscribed_after_the_poll_opened():
        guild = _guild_with_list()
        poll = _poll(guild)
        GuildMailingListOptOut.objects.create(guild=guild, email=LIST_ADDRESS)
        mail.outbox.clear()

        assert poll.deliver() == 0
        assert [message for message in mail.outbox if message.to == [LIST_ADDRESS]] == []

    def it_never_emails_an_address_twice():
        poll = _poll(_guild_with_list())
        poll.deliver()
        mail.outbox.clear()

        assert poll.deliver() == 0
        assert mail.outbox == []


def describe_the_address_link():
    def it_answers_as_the_address_without_signing_in(client: Client):
        poll = _poll(_guild_with_list())
        url = reverse("polls:email_poll_address_link", args=[poll.make_address_token(LIST_ADDRESS)])

        page = client.get(url)
        response = client.post(url, {f"q{pk}": value for pk, value in _post(poll).items()})

        assert page.status_code == 200
        assert "data-email-poll-submit" in page.content.decode()
        assert response.status_code == 302
        assert response.url == url
        answer = EmailPollResponse.objects.get()
        assert (answer.member_id, answer.email) == (None, LIST_ADDRESS)
        assert "_auth_user_id" not in client.session

    def it_updates_its_answers_until_the_poll_closes():
        poll = _poll(_guild_with_list())
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll, "Monday"), now=timezone.now())
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll, "Tuesday", "Zorblax note"), now=timezone.now())

        saved = poll.answers_of(None, email=LIST_ADDRESS)

        when, notes = poll.questions.order_by("position")
        assert saved.answers == {when.pk: [when.options.get(text="Tuesday").pk], notes.pk: "Zorblax note"}
        assert EmailPollResponse.objects.count() == 1
        _close(poll)
        poll.refresh_from_db()
        with pytest.raises(AnswerRefusedError, match=POLL_CLOSED):
            poll.answer(email=LIST_ADDRESS, answers=_answers(poll), now=timezone.now())

    def it_refuses_an_address_the_poll_was_not_sent_to():
        poll = _poll(_guild_with_list())

        with pytest.raises(AnswerRefusedError, match=DIFFERENT_GROUP):
            poll.answer(email="stranger-zorblax@example.com", answers=_answers(poll), now=timezone.now())

    def it_answers_as_a_member_or_an_address_never_both_or_neither():
        poll = _poll(_guild_with_list())

        with pytest.raises(ValueError, match="exactly one"):
            poll.answer(answers=_answers(poll), now=timezone.now())
        with pytest.raises(ValueError, match="exactly one"):
            poll.answer(member=_member(), email=LIST_ADDRESS, answers=_answers(poll), now=timezone.now())

    def it_refuses_a_tampered_token_or_a_members_token():
        poll = _poll(_guild_with_list())
        member = _member()

        for token in ("not-a-token", poll.make_answer_token(member)):
            with pytest.raises(BadPollLinkError, match=BAD_LINK):
                EmailPoll.read_address_token(token, timezone.now())

    def it_refuses_a_token_for_an_address_the_poll_was_not_sent_to():
        poll = _poll(_guild_with_list())
        token = dumps({"poll": poll.pk, "email": "stranger-zorblax@example.com"}, salt="polls.email-poll-address")

        with pytest.raises(BadPollLinkError, match=BAD_LINK):
            EmailPoll.read_address_token(token, timezone.now())

    def it_lands_a_closed_poll_and_a_bad_link_on_the_friendly_page(client: Client):
        poll = _poll(_guild_with_list())
        token = poll.make_address_token(LIST_ADDRESS)
        _close(poll)

        closed = client.get(reverse("polls:email_poll_address_link", args=[token]))
        bad = client.get(reverse("polls:email_poll_address_link", args=["nope"]))

        assert closed.status_code == 200
        assert "This Poll Has Closed" in closed.content.decode()
        assert bad.status_code == 400

    def it_shows_an_address_the_totals_only_while_results_are_public():
        poll = _poll(_guild_with_list())
        now = timezone.now()

        assert EmailPollPage.for_address(poll, LIST_ADDRESS, now).results is None
        EmailPoll.objects.filter(pk=poll.pk).update(public_results=True)
        poll.refresh_from_db()
        page = EmailPollPage.for_address(poll, LIST_ADDRESS, now)
        assert page.results is not None
        assert page.results.full is False
        assert (page.can_answer, page.has_answered, page.outsider) == (True, False, False)


def _post(poll: EmailPoll) -> dict:
    when, notes = poll.questions.order_by("position")
    return {when.pk: str(when.options.get(text="Monday").pk), notes.pk: ""}


def describe_the_reminder():
    def _due(poll: EmailPoll) -> None:
        now = timezone.now()
        EmailPoll.objects.filter(pk=poll.pk).update(remind_at=now - timedelta(minutes=1), reminder_sent_at=None)

    def it_reminds_an_address_still_on_the_list_that_has_not_answered():
        poll = _poll(_guild_with_list(LIST_ADDRESS, "answered-zorblax@example.com", "gone-zorblax@example.com"))
        poll.answer(email="answered-zorblax@example.com", answers=_answers(poll), now=timezone.now())
        poll.draft.guild.mailing_list_emails.filter(email="gone-zorblax@example.com").delete()
        mail.outbox.clear()

        assert poll.remind() == 1
        assert [message.to for message in mail.outbox] == [[LIST_ADDRESS]]

    def it_skips_an_address_that_unsubscribed_though_its_list_row_stays():
        guild = _guild_with_list()
        poll = _poll(guild)
        GuildMailingListOptOut.objects.create(guild=guild, email=LIST_ADDRESS)
        mail.outbox.clear()

        assert poll.remind() == 0
        assert mail.outbox == []

    def it_still_reminds_members_once_an_address_has_answered():
        guild = _guild_with_list()
        waiting = _member(guild)
        poll = _poll(guild)
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll), now=timezone.now())
        _due(poll)
        mail.outbox.clear()

        send_due_poll_reminders(timezone.now())

        assert [message.to for message in mail.outbox] == [[waiting.user.email]]


def describe_results():
    """#1764 AC11: an address's answer shows by its address."""

    def it_names_an_address_by_its_address_in_the_table_and_written_answers():
        guild = _guild_with_list()
        member = _member(guild)
        poll = _poll(guild)
        poll.answer(member=member, answers=_answers(poll, note="Zorblax member note"), now=timezone.now())
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll, "Tuesday", "Zorblax list note"), now=timezone.now())

        results = poll.results(show_addresses=True)

        assert [row.name for row in results.rows] == [member.display_name, LIST_ADDRESS]
        notes = results.questions[1]
        assert [(reply.name, reply.text) for reply in notes.written] == [
            (member.display_name, "Zorblax member note"),
            (LIST_ADDRESS, "Zorblax list note"),
        ]
        assert results.response_count == 2

    def it_reads_mailing_list_guest_for_an_address_without_show_addresses():
        guild = _guild_with_list()
        poll = _poll(guild)
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll, note="Zorblax list note"), now=timezone.now())

        results = poll.results()

        assert [row.name for row in results.rows] == [MAILING_LIST_GUEST]
        assert [reply.name for reply in results.questions[1].written] == [MAILING_LIST_GUEST]

    def it_puts_the_addresses_on_the_results_emails_checklist():
        poll = _poll(_guild_with_list())

        draft = poll.create_results_draft()

        assert draft.recipient_selection["custom"] == [LIST_ADDRESS]


def describe_who_sees_an_address_in_results():
    """Felix (#1764): only the poll's senders and admins see a mailing list address; a member who answered reads "Mailing list guest"."""

    def _answered_poll(*, public: bool = False) -> tuple[EmailPoll, Member, Member]:
        guild = _guild_with_list()
        author = _member()
        voter = _member(guild)
        poll = _poll(guild, author=author.user)
        if public:
            EmailPoll.objects.filter(pk=poll.pk).update(public_results=True)
            poll.refresh_from_db()
        when, notes = poll.questions.order_by("position")
        write_in = when.options.get(is_write_in=True)
        poll.answer(
            email=LIST_ADDRESS,
            answers={when.pk: [write_in.pk], notes.pk: "Zorblax list note"},
            write_ins={when.pk: "Zorblax Sunday"},
            now=timezone.now(),
        )
        return poll, author, voter

    def _page(member: Member, poll: EmailPoll) -> str:
        client = Client()
        client.force_login(member.user)
        return client.get(poll.answer_path).content.decode()

    def it_shows_the_sender_the_address_everywhere():
        poll, author, _voter = _answered_poll()

        html = _page(author, poll)

        assert html.count(LIST_ADDRESS) >= 3  # the write-in, the written answer and the Responses row
        assert MAILING_LIST_GUEST not in html

    def it_shows_an_admin_the_address():
        poll, _author, _voter = _answered_poll()
        admin = _member()
        Member.objects.filter(pk=admin.pk).update(fog_role=Member.FogRole.ADMIN)
        admin.refresh_from_db()

        html = _page(admin, poll)

        assert LIST_ADDRESS in html
        assert MAILING_LIST_GUEST not in html

    def it_shows_a_member_who_answered_mailing_list_guest_instead():
        poll, _author, voter = _answered_poll()
        poll.answer(member=voter, answers=_answers(poll), now=timezone.now())

        html = _page(voter, poll)

        assert LIST_ADDRESS not in html
        assert html.count(MAILING_LIST_GUEST) >= 3
        assert "Zorblax Sunday" in html and "Zorblax list note" in html

    def it_shows_a_totals_viewer_neither():
        poll, _author, voter = _answered_poll(public=True)

        html = _page(voter, poll)

        assert LIST_ADDRESS not in html
        assert MAILING_LIST_GUEST not in html
        assert "Zorblax list note" not in html


def describe_the_composer():
    def it_counts_mailing_list_addresses_in_the_send_confirm():
        client = Client()
        User.objects.create_superuser(username="zorblax_p2_admin", email="zp2@example.com", password="p")
        client.login(username="zorblax_p2_admin", password="p")

        html = client.get(f"{reverse('hub_compose')}?kind=poll").content.decode()

        assert "data-compose-poll-addresses-line" in html
        assert "if (this.audience.startsWith('guild') &amp;&amp; this.pollEmailOn)" in html or (
            "if (this.audience.startsWith('guild') && this.pollEmailOn)" in html
        )


def describe_the_migration():
    def it_drops_address_rows_when_undone_so_member_can_be_required_again():
        from importlib import import_module

        migration = import_module("polls.migrations.0008_drop_address_rows_on_undo")
        guild = _guild_with_list()
        member = _member(guild)
        poll = _poll(guild)
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll), now=timezone.now())
        poll.answer(member=member, answers=_answers(poll), now=timezone.now())

        migration.drop_address_rows(apps, connection.schema_editor())

        assert list(EmailPollRecipient.objects.values_list("member_id", flat=True)) == [member.pk]
        assert list(EmailPollResponse.objects.values_list("member_id", flat=True)) == [member.pk]


@pytest.mark.postgres_only
@pytest.mark.django_db(transaction=True)
def describe_undoing_the_migration_on_postgres():
    """The real backward migration with an address that answered: PostgreSQL defers foreign key
    checks, so the deletes must commit before ``member`` turns NOT NULL again (0008, then 0007)."""

    def it_goes_back_to_0006_and_forward_again_with_an_address_answer():
        from django.db.migrations.executor import MigrationExecutor

        guild = _guild_with_list()
        member = _member(guild)
        poll = _poll(guild)
        poll.answer(email=LIST_ADDRESS, answers=_answers(poll, note="Zorblax list note"), now=timezone.now())
        poll.answer(member=member, answers=_answers(poll), now=timezone.now())

        try:
            MigrationExecutor(connection).migrate([("polls", "0006_email_poll_public_results")])
            with connection.cursor() as cursor:
                cursor.execute("SELECT member_id FROM polls_emailpollresponse")
                assert [row[0] for row in cursor.fetchall()] == [member.pk]
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes("polls"))

        assert EmailPollResponse.objects.get().member_id == member.pk
        assert not EmailPollRecipient.objects.filter(member__isnull=True).exists()
