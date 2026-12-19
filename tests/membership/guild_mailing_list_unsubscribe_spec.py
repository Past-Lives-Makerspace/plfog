"""A guest on a guild mailing list can unsubscribe, stays off the list, and the guild's staff are told (#1763).

Covers the signed link (``core.email_prefs``), the guest only footer line and ``List-Unsubscribe`` headers on a
guild announcement, the no login page, the send skipping an opted out address, the form, import, composer and
remembered list refusing it, the "Unsubscribed" tag in Guild Settings, and the staff notice going out once.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.core import mail, signing
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals

from core.email import send
from core.email_prefs import (
    GuildListLink,
    finalize_guild_list_link,
    guild_list_url,
    make_guild_list_token,
    read_guild_list_token,
)
from core.models import Notification
from membership.guild_mailing_list import notify_unsubscribed
from membership.models import GuildMailingListEmail, GuildMailingListOptOut, Member
from tests.membership.factories import (
    GuildAnnouncementFactory,
    GuildFactory,
    GuildMailingListEmailFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

_seq = {"n": 0}


def _account(email: str) -> Member:
    _seq["n"] += 1
    member = MemberFactory()
    with mute_signals(post_save):
        user = User.objects.create_user(
            username=f"unsub_{_seq['n']}", email=email, password="pw", last_login=timezone.now()
        )
    member.user = user
    member.save(update_fields=["user"])
    return member


def _guild_with_lead(name: str = "Writers Guild"):
    guild = GuildFactory(name=name)
    lead = _account(f"lead{_seq['n']}@example.com")
    guild.guild_lead = lead
    guild.save(update_fields=["guild_lead"])
    return guild, lead


def _login_lead(client: Client, guild) -> None:
    MembershipPlanFactory()
    user = User.objects.create_user(username=f"ll_{guild.pk}", email=f"ll_{guild.pk}@x.com", password="p")
    guild.guild_lead = user.member
    guild.save(update_fields=["guild_lead"])
    client.login(username=user.username, password="p")


def _page(guild, email: str) -> str:
    return reverse("hub_guild_mailing_list_unsubscribe", args=[make_guild_list_token(guild.pk, email)])


def _to(address: str):
    return next(message for message in mail.outbox if message.to == [address])


def describe_the_token():
    def it_round_trips_the_guild_and_the_lowercased_address():
        assert read_guild_list_token(make_guild_list_token(7, " Guest@Example.com ")) == (7, "guest@example.com")

    def it_refuses_a_token_this_site_did_not_sign():
        forged = signing.dumps([7, "a@b.co"], key="not-the-site-key", salt="guild-mailing-list-unsubscribe")
        assert read_guild_list_token(forged) is None
        assert read_guild_list_token("nonsense") is None

    def it_refuses_a_signed_payload_of_the_wrong_shape():
        for payload in ([7], ["7", "a@b.co"], [7, ""], {"guild": 7}):
            token = signing.dumps(payload, salt="guild-mailing-list-unsubscribe")
            assert read_guild_list_token(token) is None

    def it_points_at_the_unsubscribe_page_on_the_members_site():
        assert guild_list_url("tok").endswith(reverse("hub_guild_mailing_list_unsubscribe", args=["tok"]))


def describe_finalize_guild_list_link():
    def it_touches_nothing_without_a_link_or_for_several_recipients():
        assert finalize_guild_list_link("t", "<p>h</p>", ["a@b.co"], None) == ("t", "<p>h</p>", "")
        link = GuildListLink(guild_pk=1, guild_name="Writers Guild")
        assert finalize_guild_list_link("t", "<p>h</p>", ["a@b.co", "c@d.co"], link) == ("t", "<p>h</p>", "")

    def it_adds_the_line_before_the_body_end_when_there_is_no_footer():
        link = GuildListLink(guild_pk=1, guild_name="Writers Guild")
        text, html, url = finalize_guild_list_link("Hi", "<html><body><p>Hi</p></body></html>", ["a@b.co"], link)
        assert html is not None and html.endswith("Unsubscribe</a></span></p></body></html>")
        assert text == f"Hi\n\nYou're on the Writers Guild mailing list. Unsubscribe: {url}"

    def it_adds_the_line_at_the_end_of_a_fragment_and_leaves_no_html_alone():
        link = GuildListLink(guild_pk=1, guild_name="Writers Guild")
        _text, html, _url = finalize_guild_list_link("Hi", "<p>Hi</p>", ["a@b.co"], link)
        assert html is not None and html.startswith("<p>Hi</p><p") and "data-guild-list-unsubscribe" in html
        assert finalize_guild_list_link("Hi", None, ["a@b.co"], link)[1] is None

    def it_swaps_the_text_footers_preferences_line():
        link = GuildListLink(guild_pk=1, guild_name="Writers Guild")
        body = "Hi\nManage your email preferences or unsubscribe: https://x/settings/?t=\n"
        text, _html, _url = finalize_guild_list_link(body, None, ["a@b.co"], link)
        assert "Manage your email preferences" not in text
        assert text.endswith("Unsubscribe: " + _url)


def describe_a_guild_announcement_to_its_mailing_list():
    def it_gives_the_guest_an_unsubscribe_line_and_headers_and_the_member_neither(mailoutbox):
        guild, _lead = _guild_with_lead()
        member = _account("member@example.com")
        GuildMembershipFactory(guild=guild, member=member)
        GuildMailingListEmailFactory(guild=guild, email="guest@example.com")
        GuildAnnouncementFactory(guild=guild, send_email=True).notify_members()

        guest = _to("guest@example.com")
        url = guild_list_url(make_guild_list_token(guild.pk, "guest@example.com"))
        html = guest.alternatives[0][0]
        assert "You're on the Writers Guild mailing list." in html
        assert f'<a href="{url}"' in html
        assert "because you have a Past Lives Makerspace account" not in html
        assert f"You're on the Writers Guild mailing list. Unsubscribe: {url}" in guest.body
        assert guest.extra_headers["List-Unsubscribe"] == f"<{url}>"
        assert guest.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"

        to_member = _to("member@example.com")
        assert "mailing list. Unsubscribe" not in to_member.body
        assert "data-guild-list-unsubscribe" not in to_member.alternatives[0][0]
        assert "List-Unsubscribe" not in to_member.extra_headers

    def it_skips_an_address_that_unsubscribed_and_still_emails_it_for_another_guild(mailoutbox):
        guild, _lead = _guild_with_lead()
        other = GuildFactory(name="Wood Guild")
        GuildMailingListEmailFactory(guild=guild, email="guest@example.com")
        GuildMailingListEmailFactory(guild=other, email="guest@example.com")
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        GuildAnnouncementFactory(guild=guild, send_email=True).notify_members()
        assert all(message.to != ["guest@example.com"] for message in mailoutbox)
        GuildAnnouncementFactory(guild=other, send_email=True).notify_members()
        assert any(message.to == ["guest@example.com"] for message in mailoutbox)

    def it_leaves_the_address_out_of_the_composer_list():
        guild, _lead = _guild_with_lead()
        GuildMailingListEmailFactory(guild=guild, email="guest@example.com")
        GuildMailingListEmailFactory(guild=guild, email="stays@example.com")
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        assert guild.mailing_list_emails_deduped(set()) == ["stays@example.com"]

    def it_sends_any_other_email_without_the_line(mailoutbox):
        send(to="a@b.co", subject="S", trigger_kind="t", text_body="Hi", html_body="<p>Hi</p>")
        assert "List-Unsubscribe" not in mailoutbox[0].extra_headers
        assert mailoutbox[0].body == "Hi"


def describe_the_unsubscribe_page():
    def it_only_shows_a_button_on_a_get_or_head():
        guild, _lead = _guild_with_lead()
        client = Client()
        response = client.get(_page(guild, "guest@example.com"))
        assert response.status_code == 200
        assert b"data-guild-list-unsubscribe-confirm" in response.content
        assert b"The Writers Guild mailing list" in response.content
        assert client.head(_page(guild, "guest@example.com")).status_code == 200
        assert not GuildMailingListOptOut.objects.exists()

    def it_unsubscribes_on_a_post_with_no_csrf_token_once(django_capture_on_commit_callbacks):
        guild, _lead = _guild_with_lead()
        client = Client(enforce_csrf_checks=True)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(_page(guild, "Guest@Example.com"), {"List-Unsubscribe": "One-Click"})
        assert response.status_code == 200
        assert b"data-guild-list-unsubscribed" in response.content
        assert b"You're unsubscribed from the Writers Guild mailing list." in response.content
        with django_capture_on_commit_callbacks(execute=True):
            client.post(_page(guild, "guest@example.com"))
        assert list(GuildMailingListOptOut.objects.values_list("guild_id", "email")) == [
            (guild.pk, "guest@example.com")
        ]

    def it_is_a_404_for_a_link_this_site_did_not_sign_or_a_guild_no_longer_here():
        url = reverse("hub_guild_mailing_list_unsubscribe", args=["forged"])
        assert Client().post(url).status_code == 404
        gone = reverse("hub_guild_mailing_list_unsubscribe", args=[make_guild_list_token(999999, "a@b.co")])
        assert Client().post(gone).status_code == 404
        assert not GuildMailingListOptOut.objects.exists()

    def it_refuses_other_methods():
        guild, _lead = _guild_with_lead()
        assert Client().put(_page(guild, "guest@example.com")).status_code == 405


def describe_the_staff_notice():
    def it_tells_the_guilds_lead_once_by_bell_and_email(mailoutbox, django_capture_on_commit_callbacks):
        guild, lead = _guild_with_lead()
        with django_capture_on_commit_callbacks(execute=True):
            GuildMailingListOptOut.objects.record(guild=guild, email="guest@example.com")
        with django_capture_on_commit_callbacks(execute=True):
            GuildMailingListOptOut.objects.record(guild=guild, email="guest@example.com")
        notices = Notification.objects.filter(user=lead.user)
        assert notices.count() == 1
        assert notices.get().title == "guest@example.com unsubscribed from the Writers Guild mailing list"
        emails = [message for message in mailoutbox if message.to == [lead.user.email]]
        assert len(emails) == 1
        assert emails[0].subject == "guest@example.com unsubscribed from the Writers Guild mailing list"
        assert f"/guilds/{guild.pk}/" in emails[0].body

    def it_is_safe_to_run_twice_and_sends_nothing_for_a_deleted_opt_out(mailoutbox):
        guild, _lead = _guild_with_lead()
        row = GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        notify_unsubscribed.call(row.pk)
        notify_unsubscribed.call(row.pk)
        assert len(mailoutbox) == 1
        row.delete()
        notify_unsubscribed.call(row.pk or 999999)
        assert len(mailoutbox) == 1

    def it_names_the_guild_in_its_str():
        guild, _lead = _guild_with_lead()
        row = GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        assert str(row) == "guest@example.com unsubscribed from Writers Guild"


def describe_adding_the_address_back():
    def it_is_skipped_by_an_import_and_counted():
        guild, _lead = _guild_with_lead()
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        result = GuildMailingListEmail.import_from_text(guild, "Guest@Example.com\nnew@example.com")
        assert result.imported == 1
        assert result.skipped_unsubscribed == 1
        assert result.summary == "Imported 1 address. Skipped 1 that unsubscribed."
        assert list(guild.mailing_list_emails.values_list("email", flat=True)) == ["new@example.com"]

    def it_is_never_saved_back_by_an_announcement_send():
        guild, _lead = _guild_with_lead()
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        saved = guild.remember_announcement_recipients(user_ids=[], emails=["guest@example.com", "new@example.com"])
        assert saved == 1
        assert list(guild.mailing_list_emails.values_list("email", flat=True)) == ["new@example.com"]

    def it_is_refused_on_the_custom_addresses_form(client: Client):
        guild = GuildFactory(name="Writers Guild")
        _login_lead(client, guild)
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        response = client.post(
            reverse("hub_guild_mailing_list_save", args=[guild.pk]),
            {
                "mailing_list-TOTAL_FORMS": "1",
                "mailing_list-INITIAL_FORMS": "0",
                "mailing_list-MIN_NUM_FORMS": "0",
                "mailing_list-MAX_NUM_FORMS": "1000",
                "mailing_list-0-email": "Guest@Example.com",
                "mailing_list-0-label": "",
                "mailing_list-0-sort_order": "0",
                "mailing_list-0-id": "",
            },
        )
        assert response.status_code == 200
        assert "guest@example.com unsubscribed from this mailing list and can&#x27;t be added back." in (
            response.content.decode()
        )
        assert not guild.mailing_list_emails.exists()

    def it_is_refused_when_typed_into_a_guild_announcement(client: Client):
        guild = GuildFactory(name="Writers Guild")
        _login_lead(client, guild)
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        response = client.post(
            reverse("hub_compose_add_addresses"),
            {"audience": f"guild:{guild.pk}", "add_addresses": "guest@example.com, new@example.com"},
        )
        body = response.content.decode()
        assert 'value="custom:new@example.com"' in body
        assert "custom:guest@example.com" not in body
        assert "guest@example.com unsubscribed from this mailing list" in response.headers["HX-Trigger"]

    def it_refuses_only_for_the_guild_the_address_left(client: Client):
        guild = GuildFactory(name="Writers Guild")
        _login_lead(client, guild)
        GuildMailingListOptOut.objects.create(guild=GuildFactory(name="Wood Guild"), email="guest@example.com")
        response = client.post(
            reverse("hub_compose_add_addresses"),
            {"audience": f"guild:{guild.pk}", "add_addresses": "guest@example.com"},
        )
        assert 'value="custom:guest@example.com"' in response.content.decode()
        assert "HX-Trigger" not in response.headers


def describe_the_mailing_list_in_guild_settings():
    def it_tags_the_row_unsubscribed_read_only_and_keeps_delete(client: Client):
        guild = GuildFactory(name="Writers Guild")
        _login_lead(client, guild)
        row = GuildMailingListEmailFactory(guild=guild, email="guest@example.com")
        GuildMailingListEmailFactory(guild=guild, email="stays@example.com")
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        response = client.get(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=announcements")
        body = response.content.decode()
        assert f'data-mailing-list-unsubscribed="{row.pk}"' in body
        assert body.count('pl-mailing-list-member__tag">Unsubscribed</span>') == 1
        forms = {form.instance.email: form for form in response.context["mailing_list_formset"]}
        assert forms["guest@example.com"].fields["email"].disabled
        assert not forms["stays@example.com"].fields["email"].disabled

    def it_reads_the_mark_from_the_database_for_a_row_read_on_its_own():
        guild, _lead = _guild_with_lead()
        row = GuildMailingListEmailFactory(guild=guild, email="Guest@Example.com")
        assert not GuildMailingListEmail.objects.get(pk=row.pk).is_unsubscribed
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        assert GuildMailingListEmail.objects.get(pk=row.pk).is_unsubscribed

    def it_keeps_an_unsubscribed_row_on_a_save_and_still_deletes_it(client: Client):
        guild = GuildFactory(name="Writers Guild")
        _login_lead(client, guild)
        row = GuildMailingListEmailFactory(guild=guild, email="guest@example.com")
        GuildMailingListOptOut.objects.create(guild=guild, email="guest@example.com")
        payload = {
            "mailing_list-TOTAL_FORMS": "1",
            "mailing_list-INITIAL_FORMS": "1",
            "mailing_list-MIN_NUM_FORMS": "0",
            "mailing_list-MAX_NUM_FORMS": "1000",
            "mailing_list-0-email": "guest@example.com",
            "mailing_list-0-label": "Old friend",
            "mailing_list-0-sort_order": "0",
            "mailing_list-0-id": str(row.pk),
        }
        assert client.post(reverse("hub_guild_mailing_list_save", args=[guild.pk]), payload).status_code == 302
        row.refresh_from_db()
        assert row.label == "Old friend"
        payload["mailing_list-0-DELETE"] = "on"
        client.post(reverse("hub_guild_mailing_list_save", args=[guild.pk]), payload)
        assert not guild.mailing_list_emails.exists()
        assert GuildMailingListOptOut.objects.filter(guild=guild).exists()
