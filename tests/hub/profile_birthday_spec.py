"""Birthdays on profiles (#1956): saving one, refusing a bad one, who sees it, and that the year stays private."""

from __future__ import annotations

import re
from datetime import datetime
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfiguration
from hub.forms import ProfileSettingsForm
from membership.models import Member
from membership.serializers import MemberSerializer, MemberWriteSerializer
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

#: A year no page carries for any other reason.
YEAR = 1937


def _login(client: Client, username: str = "viewer", *, admin: bool = False) -> Member:
    """Log in a listed member, auto-provisioned by the user-create signal."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pw")
    member = user.member
    member.show_in_directory = True
    if admin:
        member.fog_role = Member.FogRole.ADMIN
    member.save()
    member.sync_user_permissions()
    client.login(username=username, password="pw")
    return member


def _save_profile(client: Client, **extra: str) -> HttpResponse:
    data = {
        "contacts-TOTAL_FORMS": "0",
        "contacts-INITIAL_FORMS": "0",
        "form_id": "profile",
        "preferred_name": "Sam",
        "show_in_directory": "on",
        **extra,
    }
    return client.post(reverse("hub_user_settings"), data)


def _birthday_of(member: Member) -> tuple[int | None, int | None, int | None]:
    member.refresh_from_db()
    return member.birth_month, member.birth_day, member.birth_year


def _form(month: str = "", day: str = "", year: str = "") -> ProfileSettingsForm:
    return ProfileSettingsForm(
        {"preferred_name": "Sam", "birth_month": month, "birth_day": day, "birth_year": year},
        instance=MemberFactory(),
    )


def _listed(**overrides) -> Member:
    values = {
        "full_legal_name": "Birdie Example",
        "show_in_directory": True,
        "birth_month": 3,
        "birth_day": 14,
        "birth_year": YEAR,
    }
    return MemberFactory(**{**values, **overrides})


def _directory(client: Client) -> str:
    return client.get(reverse("hub_member_directory")).content.decode()


def describe_saving_a_birthday():
    def it_saves_a_month_and_day_with_no_year(client: Client):
        member = _login(client)
        _save_profile(client, birth_month="3", birth_day="14", birth_year="")
        assert _birthday_of(member) == (3, 14, None)

    def it_adds_a_year_changes_each_part_and_clears(client: Client):
        member = _login(client)
        _save_profile(client, birth_month="3", birth_day="14", birth_year=str(YEAR))
        assert _birthday_of(member) == (3, 14, YEAR)
        _save_profile(client, birth_month="4", birth_day="15", birth_year="1938")
        assert _birthday_of(member) == (4, 15, 1938)
        _save_profile(client, birth_month="", birth_day="", birth_year="")
        assert _birthday_of(member) == (None, None, None)

    def it_keeps_the_birthday_and_its_switch_when_a_post_has_no_birthday_row(client: Client):
        member = _login(client)
        _save_profile(client, birth_month="3", birth_day="14", birth_year=str(YEAR), show_birthday="on")
        _save_profile(client, pronouns="they/them")
        assert _birthday_of(member) == (3, 14, YEAR)
        assert member.pronouns == "they/them"
        assert member.is_public("birthday") is True

    def it_shows_the_member_their_saved_birthday(client: Client):
        member = _login(client)
        Member.objects.filter(pk=member.pk).update(birth_month=3, birth_day=14, birth_year=YEAR)
        html = client.get(reverse("hub_user_settings")).content.decode()
        assert '<option value="3" selected>March</option>' in html
        assert '<option value="14" selected>14</option>' in html
        assert f'name="birth_year" value="{YEAR}"' in html


def describe_refusing_a_birthday():
    @pytest.mark.parametrize(
        ("parts", "field", "message"),
        [
            (("3", "", ""), "birth_day", "Pick a day to go with the month."),
            (("", "14", ""), "birth_month", "Pick a month to go with the day."),
            (("", "", "1990"), "birth_year", "Pick a month and day to go with the year."),
            (("2", "30", ""), "birth_day", "February 30 is not a real date."),
            (("2", "29", "1990"), "birth_day", "February 29, 1990 is not a real date."),
            (("3", "14", "90"), "birth_year", "Enter the year as four digits, like 1990."),
            (("3", "14", "3000000000"), "birth_year", "Enter the year as four digits, like 1990."),
            (("3", "14", "soon"), "birth_year", "Enter the year as four digits, like 1990."),
        ],
    )
    def it_says_why_beside_the_field(parts, field, message):
        form = _form(*parts)
        assert not form.is_valid()
        assert form.errors == {field: [message]}

    def it_refuses_a_date_that_has_not_happened_yet():
        now = timezone.make_aware(datetime(2026, 6, 15, 12))
        with patch("django.utils.timezone.now", return_value=now):
            assert _form("6", "15", "2026").is_valid()
            for year, day in (("2027", "1"), ("2026", "16")):
                form = _form("6", day, year)
                assert form.errors == {"birth_year": ["That date has not happened yet."]}

    @pytest.mark.parametrize("year", ["", "1992"])
    def it_accepts_february_29(year):
        assert _form("2", "29", year).is_valid()

    def it_draws_the_error_in_the_birthday_row_and_saves_nothing(client: Client):
        member = _login(client)
        html = _save_profile(client, birth_month="2", birth_day="30").content.decode()
        row = html[html.index('data-guidance-target="account.birthday"') :]
        assert '<span class="hub-field-error">February 30 is not a real date.</span>' in row[:8000]
        assert _birthday_of(member) == (None, None, None)


def describe_the_visibility_switch():
    @pytest.mark.parametrize("saved", [{}, {"phone": True, "skills": True}])
    def it_is_hidden_with_no_saved_choice(client: Client, saved):
        member = _login(client)
        Member.objects.filter(pk=member.pk).update(directory_visibility=saved)
        member.refresh_from_db()
        assert member.is_public("birthday") is False
        assert member.is_public("pronouns") is True
        assert re.search(r"birthday: false,", client.get(reverse("hub_user_settings")).content.decode())

    def it_stays_hidden_when_the_rest_of_the_profile_is_saved(client: Client):
        member = _login(client)
        _save_profile(client, birth_month="3", birth_day="14", show_birthday="", show_phone="on")
        member.refresh_from_db()
        assert member.is_public("birthday") is False
        assert member.is_public("phone") is True

    def it_turns_on_and_stays_on(client: Client):
        member = _login(client)
        _save_profile(client, birth_month="3", birth_day="14", show_birthday="on")
        member.refresh_from_db()
        assert member.is_public("birthday") is True
        assert re.search(r"birthday: true,", client.get(reverse("hub_user_settings")).content.decode())


def describe_the_directory_card():
    def it_shows_the_month_and_day_when_the_switch_is_on(client: Client):
        _login(client)
        _listed(directory_visibility={"birthday": True})
        html = _directory(client)
        assert "data-directory-birthday" in html
        assert "<span>March 14</span>" in html

    def it_shows_a_birthday_that_is_the_only_thing_shared(client: Client):
        _login(client)
        everything_off = dict.fromkeys(Member.DIRECTORY_TOGGLEABLE_FIELDS, False)
        _listed(directory_visibility={**everything_off, "birthday": True})
        assert "<span>March 14</span>" in _directory(client)

    @pytest.mark.parametrize("visibility", [{}, {"birthday": False}])
    @pytest.mark.parametrize("admin", [False, True])
    def it_shows_nothing_when_hidden_or_never_chosen(client: Client, visibility, admin):
        _login(client, admin=admin)
        _listed(directory_visibility=visibility)
        html = _directory(client)
        assert "Birdie Example" in html
        assert "data-directory-birthday" not in html
        assert "March 14" not in html

    def it_draws_no_row_for_a_member_with_no_birthday(client: Client):
        _login(client)
        _listed(birth_month=None, birth_day=None, birth_year=None, directory_visibility={"birthday": True})
        assert "data-directory-birthday" not in _directory(client)

    def it_keeps_birthdays_from_signed_out_visitors_of_a_public_directory(client: Client):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"member_directory_public": True})
        _listed(directory_visibility={"birthday": True})
        html = _directory(client)
        assert "Birdie Example" in html
        assert "data-directory-birthday" not in html


def describe_the_year():
    def it_never_reaches_another_member_in_page_source(client: Client):
        _login(client)
        _listed(directory_visibility={"birthday": True})
        html = _directory(client)
        assert "<span>March 14</span>" in html
        assert str(YEAR) not in html

    @pytest.mark.parametrize("serializer", [MemberSerializer, MemberWriteSerializer])
    def it_is_in_no_member_api_serializer(serializer):
        names = set(serializer().fields)
        assert not {"birth_month", "birth_day", "birth_year", "birthday", "directory_visibility"} & names

    def it_is_refused_to_a_member_who_opens_the_admin_page(client: Client):
        _login(client)
        response = client.get(reverse("hub_admin_member_edit", args=[_listed().pk]))
        assert response.status_code in (302, 403, 404)
        assert str(YEAR).encode() not in response.content


def describe_the_admin_page():
    def _shown(client: Client, member: Member) -> str:
        html = client.get(reverse("hub_admin_member_edit", args=[member.pk])).content.decode()
        row = re.search(r"data-member-birthday>.*?<dd>(.*?)</dd>", html, re.DOTALL)
        assert row
        return row.group(1)

    def it_shows_the_whole_birthday_even_when_hidden(client: Client):
        _login(client, admin=True)
        assert _shown(client, _listed(directory_visibility={"birthday": False})) == f"March 14, {YEAR}"

    def it_leaves_out_a_year_that_was_not_given(client: Client):
        _login(client, admin=True)
        assert _shown(client, _listed(birth_year=None)) == "March 14"

    def it_says_when_none_was_given(client: Client):
        _login(client, admin=True)
        assert "Not given" in _shown(client, _listed(birth_month=None, birth_day=None, birth_year=None))


def describe_profile_completeness():
    def it_ignores_the_birthday():
        without = MemberFactory()
        with_one = MemberFactory(birth_month=3, birth_day=14)
        assert with_one.profile_completeness == without.profile_completeness
        assert with_one.has_started_profile is False
