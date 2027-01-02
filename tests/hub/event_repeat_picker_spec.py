"""BDD specs for the event composer's repeat picker (#1780 part 2): the quick picks built from
the start, the Custom builder, what a save stores, reopening on the same state, the refusals,
and the partial that re-draws the picker as the start or the picker changes."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfiguration
from hub.forms import CommunityEventForm, _RepeatFieldsMixin
from membership.models import CommunityEvent, Guild
from tests.hub.community_event_scheduling_spec import _user_with_role
from tests.membership.factories import CommunityEventFactory, GuildFactory

pytestmark = pytest.mark.django_db

Recurrence = CommunityEvent.Recurrence

# Wednesday, December 30 2037, 6 PM: the 5th, and so the last, Wednesday of its month.
START = "2037-12-30T18:00"
END = "2037-12-30T20:00"


def _local(value: str) -> datetime:
    return timezone.make_aware(datetime.strptime(value, "%Y-%m-%dT%H:%M"))


def _payload(**overrides: str | list[str]) -> dict:
    data: dict[str, str | list[str]] = {
        "title": "Woodshop Guild meeting",
        "starts_at": START,
        "ends_at": END,
        "location": "",
        "description": "",
        "repeat": "none",
    }
    data.update(overrides)
    return data


def _custom(**overrides: str | list[str]) -> dict:
    return _payload(**{"repeat": "custom", "repeat_interval": "1", "repeat_unit": "WEEKLY", **overrides})


def _lead(client: Client, username: str) -> Guild:
    user = _user_with_role(username)
    client.login(username=username, password="pass")
    return GuildFactory(guild_lead=user.member)


def _selected(content: bytes) -> str:
    match = re.search(rb'<select name="repeat" id="id_repeat"[^>]*>(.*?)</select>', content, re.S)
    assert match, "no Repeats select"
    chosen = re.search(rb'<option value="([a-z_]+)" selected>', match.group(1))
    assert chosen, "no selected pick"
    return chosen.group(1).decode()


def _options(content: bytes) -> list[str]:
    match = re.search(rb'<select name="repeat" id="id_repeat"[^>]*>(.*?)</select>', content, re.S)
    assert match, "no Repeats select"
    return [label.decode() for label in re.findall(rb"<option[^>]*>([^<]*)</option>", match.group(1))]


def _saved(guild: Guild) -> CommunityEvent:
    return CommunityEvent.objects.get(guild=guild)


def describe_the_composer():
    def it_puts_repeats_under_the_start_and_end(client: Client):
        guild = _lead(client, "rp_order")
        event = CommunityEventFactory(guild=guild)
        content = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content.decode()
        assert content.index('id="id_ends_at"') < content.index('id="id_repeat"') < content.index('id="id_area"')

    def it_offers_the_quick_picks_for_the_events_start(client: Client):
        guild = _lead(client, "rp_picks")
        event = CommunityEventFactory(guild=guild, starts_at=_local(START), ends_at=_local(END))
        content = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content
        assert _options(content) == [
            "Does not repeat",
            "Weekly on Wednesday",
            "Monthly on the last Wednesday",
            "Annually on December 30",
            "Custom…",
        ]
        assert _selected(content) == "none"

    def it_shows_the_picker_on_the_propose_page(client: Client):
        _user_with_role("rp_propose")
        config = SiteConfiguration.load()
        config.member_event_policy = SiteConfiguration.MemberEventPolicy.OPEN
        config.save()
        client.login(username="rp_propose", password="pass")
        content = client.get(reverse("hub_propose_event"), follow=True).content
        assert _options(content) == ["Does not repeat", "Weekly", "Monthly", "Annually", "Custom…"]

    def it_lets_the_reminder_times_follow_the_picker(client: Client):
        guild = _lead(client, "rp_toggles")
        content = client.get(reverse("hub_guild_event_add", args=[guild.pk]), follow=True).content
        assert b"change from:#event-repeat-host" in content
        assert b'hx-include="#id_starts_at, #event-repeat-host, #id_publish_at, #event-send-toggles"' in content


def describe_saving():
    def it_stores_a_quick_pick_built_from_the_start(client: Client):
        guild = _lead(client, "rp_quick")
        resp = client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=_payload(repeat="monthly_last"))
        assert resp.status_code == 302
        event = _saved(guild)
        assert (event.rrule, event.recurrence) == ("FREQ=MONTHLY;BYDAY=-1WE", Recurrence.CUSTOM)
        assert event.starts_at == _local(START)

    def it_stores_a_custom_rule_and_begins_on_its_first_date(client: Client):
        guild = _lead(client, "rp_custom")
        data = _custom(repeat_interval="2", repeat_days=["0", "3"])
        resp = client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=data)
        assert resp.status_code == 302
        event = _saved(guild)
        assert event.rrule == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"
        # Wednesday the 30th is neither, so the series begins on Thursday the 31st, same hours.
        assert event.starts_at == _local("2037-12-31T18:00")
        assert event.ends_at == _local("2037-12-31T20:00")

    def it_stores_a_day_of_the_month(client: Client):
        guild = _lead(client, "rp_day")
        data = _custom(repeat_unit="MONTHLY", repeat_monthly="day", repeat_month_day="15")
        client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=data)
        event = _saved(guild)
        assert event.rrule == "FREQ=MONTHLY;BYMONTHDAY=15"
        assert timezone.localtime(event.starts_at).date().isoformat() == "2038-01-15"

    def it_stores_an_nth_weekday(client: Client):
        guild = _lead(client, "rp_nth")
        data = _custom(repeat_unit="MONTHLY", repeat_monthly="weekday", repeat_ordinal="-1", repeat_weekday="2")
        client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=data)
        assert _saved(guild).rrule == "FREQ=MONTHLY;BYDAY=-1WE"

    def it_stores_no_rule_for_does_not_repeat(client: Client):
        guild = _lead(client, "rp_none")
        event = CommunityEventFactory(
            guild=guild, starts_at=_local(START), ends_at=_local(END), recurrence=Recurrence.WEEKLY
        )
        client.post(reverse("hub_guild_event_edit", args=[guild.pk, event.pk]), data=_payload())
        event.refresh_from_db()
        assert (event.rrule, event.recurrence, event.is_recurring) == ("", Recurrence.NONE, False)

    def it_keeps_a_rule_the_builder_cannot_say(client: Client):
        guild = _lead(client, "rp_keep")
        # An old Twice a month on the 1st Wednesday: the 1st and 3rd Wednesday.
        start = _local("2037-12-02T18:00")
        event = CommunityEventFactory(
            guild=guild, starts_at=start, ends_at=start + timedelta(hours=2), recurrence=Recurrence.SEMI_MONTHLY
        )
        url = reverse("hub_guild_event_edit", args=[guild.pk, event.pk])
        content = client.get(url).content
        assert _selected(content) == "current"
        assert "Every month on the 1st and 3rd Wednesday" in _options(content)
        assert b'name="repeat_current" value="FREQ=MONTHLY;BYDAY=1WE,3WE"' in content
        data = _payload(starts_at="2037-12-02T18:00", ends_at="2037-12-02T20:00", repeat="current", title="Renamed")
        assert client.post(url, data=data).status_code == 302
        event.refresh_from_db()
        assert (event.title, event.rrule) == ("Renamed", "FREQ=MONTHLY;BYDAY=1WE,3WE")


def describe_reopening():
    def it_restores_the_builder(client: Client):
        guild = _lead(client, "rp_reopen")
        client.post(
            reverse("hub_guild_event_add", args=[guild.pk]), data=_custom(repeat_interval="2", repeat_days=["0", "3"])
        )
        event = _saved(guild)
        content = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content
        assert _selected(content) == "custom"
        assert b'name="repeat_interval" id="id_repeat_interval" class="pl-repeat__num" value="2"' in content
        assert b'<option value="WEEKLY" selected' in content
        checked = re.findall(rb'name="repeat_days" value="(\d)" checked', content)
        assert checked == [b"0", b"3"]
        assert b"Every 2 weeks on Monday and Thursday" in content

    def it_restores_an_nth_weekday(client: Client):
        guild = _lead(client, "rp_reopen_nth")
        start = _local("2037-12-09T18:00")
        event = CommunityEventFactory(guild=guild, starts_at=start, ends_at=start + timedelta(hours=2))
        CommunityEvent.objects.filter(pk=event.pk).update(
            rrule="FREQ=MONTHLY;INTERVAL=3;BYDAY=2WE", recurrence="custom"
        )
        content = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content
        assert _selected(content) == "custom"
        assert b'<option value="MONTHLY" selected' in content
        assert b'name="repeat_monthly" value="weekday" x-model="monthly" checked' in content
        assert b'<option value="2" selected>2nd</option>' in content

    def it_reopens_a_quick_pick_as_that_pick(client: Client):
        guild = _lead(client, "rp_reopen_quick")
        client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=_payload(repeat="weekly"))
        event = _saved(guild)
        assert _selected(client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk])).content) == "weekly"


def describe_refusals():
    def it_refuses_a_weekly_rule_with_no_day(client: Client):
        guild = _lead(client, "rp_no_day")
        resp = client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=_custom())
        assert resp.status_code == 200
        assert b"Pick at least one day of the week." in resp.content
        assert not CommunityEvent.objects.filter(guild=guild).exists()
        # The builder comes back open, as it was posted.
        assert _selected(resp.content) == "custom"

    @pytest.mark.parametrize("day", ["0", "32"])
    def it_refuses_a_day_of_the_month_outside_1_to_31(client: Client, day: str):
        guild = _lead(client, f"rp_bad_day_{day}")
        data = _custom(repeat_unit="MONTHLY", repeat_monthly="day", repeat_month_day=day)
        resp = client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=data)
        assert b"Pick a day of the month from 1 to 31." in resp.content
        assert not CommunityEvent.objects.filter(guild=guild).exists()

    def it_refuses_a_rule_that_never_lands(client: Client):
        guild = _lead(client, "rp_never")
        data = _custom(
            starts_at="2037-04-01T18:00",
            ends_at="2037-04-01T20:00",
            repeat_unit="MONTHLY",
            repeat_interval="12",
            repeat_monthly="day",
            repeat_month_day="31",
        )
        resp = client.post(reverse("hub_guild_event_add", args=[guild.pk]), data=data)
        assert b"This repeat never lands on a date." in resp.content


def describe_the_picker_partial():
    def _get(client: Client, **params: str | list[str]) -> bytes:
        if not User.objects.filter(username="rp_partial").exists():
            _user_with_role("rp_partial")
        client.login(username="rp_partial", password="pass")
        resp = client.get(reverse("hub_event_repeat"), params)
        assert resp.status_code == 200
        return resp.content

    def it_names_the_quick_picks_for_the_start_being_typed(client: Client):
        content = _get(client, starts_at=START, repeat="weekly")
        assert content.lstrip().startswith(b'<div class="pl-form-group" id="event-repeat"')
        assert _selected(content) == "weekly"
        assert b"Every week on Wednesday" in content
        assert b"<strong>Wed, Dec 30</strong>" in content

    def it_says_the_sentence_the_next_dates_and_the_note(client: Client):
        content = _get(
            client,
            starts_at=START,
            repeat="custom",
            repeat_unit="MONTHLY",
            repeat_interval="1",
            repeat_monthly="day",
            repeat_month_day="15",
        )
        assert b"Every month on the 15th" in content
        assert b"<strong>Fri, Jan 15</strong>" in content
        assert b"Dec 30 is not the 15th, so the series starts Fri, Jan 15." in content

    def it_opens_a_closed_builder_on_the_start_being_typed(client: Client):
        # The builder was drawn for another day (a Sunday) and never opened: it follows the new start.
        content = _get(client, starts_at=START, repeat="weekly", repeat_unit="WEEKLY", repeat_days=["6"])
        assert re.findall(rb'name="repeat_days" value="(\d)" checked', content) == [b"2"]

    def it_keeps_an_open_builder_when_the_start_changes(client: Client):
        content = _get(
            client, starts_at=START, repeat="custom", repeat_unit="WEEKLY", repeat_interval="1", repeat_days=["6"]
        )
        assert re.findall(rb'name="repeat_days" value="(\d)" checked', content) == [b"6"]

    def it_moves_a_monthly_pick_to_the_one_the_new_start_offers(client: Client):
        # Monthly on the nth was picked for an earlier start; the 30th offers only the last.
        assert _selected(_get(client, starts_at=START, repeat="monthly")) == "monthly_last"

    def it_says_what_is_refused_while_typing(client: Client):
        content = _get(client, starts_at=START, repeat="custom", repeat_unit="WEEKLY", repeat_interval="1")
        assert b"Pick at least one day of the week." in content

    def it_refuses_a_builder_with_no_start_yet(client: Client):
        content = _get(client, repeat="custom", repeat_unit="WEEKLY", repeat_interval="1")
        assert b"Pick at least one day of the week." in content

    def it_carries_a_kept_rule_and_drops_one_that_does_not_parse(client: Client):
        kept = _get(client, starts_at="2037-12-02T18:00", repeat="current", repeat_current="FREQ=MONTHLY;BYDAY=1WE,3WE")
        assert b"Every month on the 1st and 3rd Wednesday" in kept
        assert b'name="repeat_current"' in kept
        for rule in ("FREQ=DAILY;COUNT=3", "FREQ=MONTHLY;INTERVAL=0;BYMONTHDAY=3"):
            dropped = _get(client, starts_at="2026-01-01T18:00", repeat="current", repeat_current=rule)
            assert b'name="repeat_current"' not in dropped

    def it_needs_a_signed_in_member(client: Client):
        assert client.get(reverse("hub_event_repeat"), {"starts_at": START}).status_code == 302


def describe_the_send_toggles_follow_the_picker():
    def it_times_each_date_of_a_custom_series(client: Client):
        _user_with_role("rp_sends")
        client.login(username="rp_sends", password="pass")
        params = {
            "starts_at": START,
            "repeat": "custom",
            "repeat_unit": "WEEKLY",
            "repeat_interval": "1",
            "repeat_days": ["3"],
        }
        content = client.get(reverse("hub_event_send_toggles"), params).content
        assert b"before each date" in content


def describe_the_form():
    def it_leaves_the_start_and_the_stored_rule_to_each_form():
        mixin = _RepeatFieldsMixin()
        with pytest.raises(NotImplementedError):
            mixin._repeat_local_start()
        with pytest.raises(NotImplementedError):
            mixin._repeat_stored_rule()

    def it_refuses_on_the_repeat_field():
        form = CommunityEventForm(data=_custom())
        assert not form.is_valid()
        assert form.errors["repeat"] == ["Pick at least one day of the week."]

    def it_reads_no_picker_from_an_unbound_form_with_no_start():
        picker = CommunityEventForm().repeat_picker()
        assert picker.pick == "none"
        assert picker.preview.sentence == ""
