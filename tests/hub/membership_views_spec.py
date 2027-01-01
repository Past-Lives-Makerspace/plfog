"""Manage Memberships (#1894): who may open it, the list, each window and the Plans tab."""

from __future__ import annotations

import html
import json
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from airtable_sync.membership_push import PlanInUseError
from core.models import ScheduledJobState, SiteActivity
from membership import memberships
from membership.memberships import Terms
from membership.models import DISCORD_REMOVAL_TASK_KEY, Member, MembershipPlan
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

User = get_user_model()
LIST = "hub_admin_memberships"
HTMX = {"HTTP_HX_REQUEST": "true"}


@pytest.fixture()
def admin_member():
    MembershipPlan.objects.no_plan()
    user = User.objects.create_user(username="ada-admin", email="ada@example.com", first_name="Ada", last_name="Admin")
    member = user.member
    member.fog_role = Member.FogRole.ADMIN
    member.save()
    return member


@pytest.fixture()
def admin(admin_member):
    client = Client()
    client.force_login(admin_member.user)
    return client


@pytest.fixture()
def plan():
    return MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))


def _body(client: Client, name: str = LIST, query: str = "", **kwargs) -> str:
    response = client.get(reverse(name, **kwargs) + query)
    assert response.status_code == 200
    return response.content.decode()


def _said(response) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def _names(client: Client, query: str) -> set[str]:
    response = client.get(reverse(LIST) + query)
    return {row.member.full_legal_name for row in response.context["rows"]} - {"Ada Admin"}


def _later(days: int = 10):
    return timezone.localdate() + timedelta(days=days)


def _terms(plan=None, **values) -> dict:
    return {"plan": plan.pk if plan else "", "paid": "outside", "own_price": "", **values}


def describe_who_may_use_it():
    READS = ("GET",)
    BOTH = ("GET", "POST")
    WRITES = ("POST",)

    @pytest.mark.parametrize(
        ("name", "methods"),
        [
            ("hub_admin_memberships", READS),
            ("hub_admin_membership_plans", READS),
            ("hub_admin_membership_add", BOTH),
            ("hub_admin_membership_edit", BOTH),
            ("hub_admin_membership_cancel", BOTH),
            ("hub_admin_membership_restart", BOTH),
            ("hub_admin_membership_undo_cancel", WRITES),
            ("hub_admin_membership_remove_start", WRITES),
            ("hub_admin_membership_plan_add", WRITES),
            ("hub_admin_membership_plan_edit", WRITES),
            ("hub_admin_membership_plan_delete", WRITES),
        ],
    )
    def it_answers_403_to_a_member_on_every_read_and_write(name, methods):
        MembershipPlan.objects.no_plan()
        target, plan = MemberFactory(), MembershipPlanFactory()
        whole_page = ("hub_admin_memberships", "hub_admin_membership_plans", "hub_admin_membership_add")
        if name in (*whole_page, "hub_admin_membership_plan_add"):
            args = []
        else:
            args = [plan.pk if "_plan_" in name else target.pk]
        client = Client()
        client.force_login(User.objects.create_user(username="mel", email="mel@example.com"))
        for method in methods:
            assert client.generic(method, reverse(name, args=args)).status_code == 403
        target.refresh_from_db()
        assert target.status == Member.Status.ACTIVE
        assert MembershipPlan.objects.filter(pk=plan.pk).exists()

    def it_sends_a_signed_out_visitor_to_sign_in():
        assert Client().get(reverse(LIST)).status_code == 302

    def it_has_a_memberships_card_for_admins_only(admin):
        body = _body(admin, "hub_admin_tools")
        assert "data-tool-memberships" in body
        assert reverse(LIST) in body
        assert "<h1" in _body(admin) and "Manage Memberships</h1>" in _body(admin)


def describe_the_list():
    def it_shows_the_columns_and_what_each_person_pays(admin, plan):
        MemberFactory(full_legal_name="Alex Demo", membership_plan=plan, airtable_type="Paying Member")
        MemberFactory(
            full_legal_name="Casey Comped", membership_plan=plan, own_monthly_price=0, airtable_type="Work Trade"
        )
        MemberFactory(full_legal_name="Jamie Own", membership_plan=plan, own_monthly_price=100)
        body = _body(admin)
        for heading in ("Name", "Plan", "Price a Month", "Paid", "Status", "Started", "Last Day"):
            assert f'<th scope="col">{heading}</th>' in body
        for shown in ("$130", "Comped", "Work Trade", "$100", "Own price", "Outside the portal", "Jan 1, 2024"):
            assert shown in body
        assert "Paying Member" not in body
        assert "Nothing on this page charges anyone." in body

    def it_shows_no_plan_and_no_price_for_a_placeholder(admin):
        placeholder = MembershipPlanFactory(name="Old Default", monthly_price=130, is_placeholder=True)
        MemberFactory(membership_plan=placeholder)
        body = _body(admin)
        assert "No plan" in body and "No price" in body
        assert "$130" not in body and "Old Default" not in body

    def it_never_shows_an_active_members_old_cancellation_date(admin):
        MemberFactory(cancellation_date=timezone.localdate().replace(year=2021, month=5, day=5))
        assert "May 5, 2021" not in _body(admin)
        MemberFactory(
            status=Member.Status.FORMER, cancellation_date=timezone.localdate().replace(year=2022, month=6, day=6)
        )
        assert "Jun 6, 2022" in _body(admin, query="?status=former")

    def it_filters_and_searches(admin, plan):
        other = MembershipPlanFactory(name="Studio")
        MemberFactory(full_legal_name="Ann", membership_plan=plan, _pre_signup_email="ann@findme.example")
        MemberFactory(full_legal_name="Bea", membership_plan=other, own_monthly_price=0)
        MemberFactory(full_legal_name="Cy", membership_plan=plan, membership_ends_on=_later())
        MemberFactory(full_legal_name="Di", membership_plan=MembershipPlan.objects.no_plan())
        MemberFactory(full_legal_name="Ed", membership_plan=plan, status=Member.Status.FORMER)
        MemberFactory(full_legal_name="Flo", membership_plan=plan, status=Member.Status.SUSPENDED)
        MemberFactory(full_legal_name="Gus", membership_plan=plan, status=Member.Status.GUEST)
        assert _names(admin, "") == {"Ann", "Bea", "Cy", "Di"}
        assert _names(admin, "?status=ending") == {"Cy"}
        assert _names(admin, "?status=former") == {"Ed"}
        assert _names(admin, "?status=all") == {"Ann", "Bea", "Cy", "Di", "Ed", "Flo"}
        assert _names(admin, f"?plan={other.pk}") == {"Bea"}
        assert _names(admin, "?plan=none") == {"Di"}
        assert _names(admin, "?paid=comped") == {"Bea"}
        assert _names(admin, "?paid=outside") == {"Ann", "Cy", "Di"}
        assert _names(admin, "?q=FINDME") == {"Ann"}
        assert _names(admin, "?status=nonsense&plan=nonsense") == {"Ann", "Bea", "Cy", "Di"}

    def it_says_when_nothing_matches_and_when_there_is_nobody(admin, admin_member):
        assert "No memberships match." in _body(admin, query="?q=nobodyhere")
        admin_member.user.is_superuser = True  # An admin login with no member record of its own.
        admin_member.user.save()
        Member.objects.filter(pk=admin_member.pk).update(user=None, status=Member.Status.INVITED)
        assert "No active memberships yet." in _body(admin)

    def it_pages_and_keeps_the_filters(admin, plan):
        MemberFactory.create_batch(55, membership_plan=plan)
        body = _body(admin, query=f"?plan={plan.pk}")
        assert body.count("data-membership=") == 50
        assert f"?page=2&plan={plan.pk}" in body
        assert _body(admin, query=f"?plan={plan.pk}&page=2").count("data-membership=") == 5

    def it_costs_the_same_for_more_people(admin, plan, django_assert_max_num_queries):
        for number in range(20):
            user = User.objects.create_user(username=f"u{number}", email=f"u{number}@example.com")
            Member.objects.filter(user=user).update(membership_plan=plan)
        admin.get(reverse(LIST))
        with django_assert_max_num_queries(60) as few:
            admin.get(reverse(LIST))
        for number in range(20, 40):
            user = User.objects.create_user(username=f"u{number}", email=f"u{number}@example.com")
            Member.objects.filter(user=user).update(membership_plan=plan)
        with django_assert_max_num_queries(len(few.captured_queries)):
            admin.get(reverse(LIST))

    def it_lists_a_later_start_apart(admin, plan, admin_member):
        assert "Nobody is waiting to start." in _body(admin)
        memberships.add(
            name="Morgan Soon",
            email="morgan@example.com",
            terms=Terms(plan, None),
            starts_on=_later(),
            by=admin_member.user,
        )
        body = _body(admin)
        assert "data-upcoming-member=" in body and "Standard, $130 a month" in body
        assert f"Starts {_later():%b} {_later().day}, {_later().year}" in body
        assert "Morgan Soon" not in _names(admin, "?status=all")


def describe_add_new_member():
    def _post(client, plan, **values):
        data = {
            **_terms(plan),
            "full_legal_name": "Robin  Example",
            "email": "robin@example.com",
            "starts_on": timezone.localdate().isoformat(),
            **values,
        }
        return client.post(reverse("hub_admin_membership_add"), data)

    def it_opens_on_today_with_the_real_plans(admin, plan):
        MembershipPlanFactory(name="Old Default", is_placeholder=True)
        body = _body(admin, "hub_admin_membership_add")
        assert f'value="{timezone.localdate():%Y-%m-%d}"' in body
        assert "Standard, $130 a month" in body
        assert "Old Default" not in body

    def it_makes_a_member_at_once(admin, admin_member, plan):
        response = _post(admin, plan)
        assert response.status_code == 302
        member = Member.objects.get(full_legal_name="Robin Example")
        assert (member.status, member.plan) == (Member.Status.ACTIVE, plan)
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.MEMBERSHIP_ADDED)
        assert row.actor == admin_member.user

    def it_says_when_a_later_member_starts(admin, plan):
        response = _post(admin, plan, starts_on=_later().isoformat())
        assert "Robin Example starts on" in _said(response)

    def it_comps_whatever_was_left_in_the_price_box(admin, plan):
        _post(admin, plan, paid="comped", own_price="75")
        assert Member.objects.get(full_legal_name="Robin Example").own_monthly_price == 0

    def it_needs_a_plan_or_a_price(admin):
        response = _post(admin, None)
        assert "Pick a plan, or give them their own price." in response.content.decode()

    def it_refuses_a_members_email_and_links_to_them(admin, plan):
        known = MemberFactory(full_legal_name="Kim Known", _pre_signup_email="robin@example.com")
        response = _post(admin, plan, email="ROBIN@example.com", existing=known.pk)
        body = response.content.decode()
        assert "already belongs to a member" in body
        assert reverse("hub_admin_member_edit", args=[known.pk]) in body
        assert not Member.objects.filter(full_legal_name="Robin Example").exists()

    @pytest.mark.parametrize(
        ("status", "words"),
        [
            (Member.Status.GUEST, "a guest"),
            (Member.Status.FORMER, "a former member"),
            (Member.Status.INVITED, "someone invited who has not joined yet"),
        ],
    )
    def it_offers_to_start_the_membership_of_someone_on_file(admin, plan, status, words):
        known = MemberFactory(full_legal_name="Kim Known", _pre_signup_email="robin@example.com", status=status)
        offer = _post(admin, plan).content.decode()
        assert words in offer and "Start Their Membership" in offer
        known.refresh_from_db()
        assert known.status == status
        _post(admin, plan, existing=known.pk)
        known.refresh_from_db()
        assert (known.status, known.full_legal_name) == (Member.Status.ACTIVE, "Kim Known")
        assert Member.objects.filter(_pre_signup_email="robin@example.com").count() == 1

    def it_points_to_a_start_already_waiting(admin, plan):
        _post(admin, plan, starts_on=_later().isoformat())
        assert "already starts on" in _post(admin, plan).content.decode()

    def it_shows_a_refusal_that_came_after_the_check(admin, plan):
        with patch("membership.memberships.add", side_effect=memberships.MembershipError("Too late.")):
            assert "Too late." in _post(admin, plan).content.decode()

    def it_shows_an_ordinary_mistake_on_its_field(admin, plan):
        body = _post(admin, plan, email="nope").content.decode()
        assert "Enter a valid email address." in body and "data-membership-on-file" not in body


def _opened(client: Client, url: str, name: str = "opened") -> str:
    """The hidden opening values an edit window was drawn with."""
    body = client.get(url, **HTMX).content.decode()
    return html.unescape(re.search(rf'name="{name}" value="([^"]*)"', body)[1])


def describe_an_edit_window_left_open():
    @pytest.fixture()
    def member(plan):
        return MemberFactory(membership_plan=plan, notes=" kept\nas is ")

    @pytest.fixture()
    def url(member):
        return reverse("hub_admin_membership_edit", args=[member.pk])

    def _data(plan, opened: str, **typed) -> dict:
        return _terms(plan, **{"starts_on": "2024-01-01", "note": "kept\r\nas is", "opened": opened, **typed})

    def it_leaves_another_admins_plan_alone_when_saving_a_note(admin, plan, member, url):
        opened, other = _opened(admin, url), MembershipPlanFactory(name="Studio")
        Member.objects.filter(pk=member.pk).update(membership_plan=other)
        assert admin.post(url, _data(plan, opened, note="Mine"), **HTMX).status_code == 204
        member.refresh_from_db()
        assert (member.plan, member.notes) == (other, "Mine")

    def it_counts_no_edit_when_only_the_browser_changed_the_spacing(admin, plan, member, url):
        admin.post(url, _data(plan, _opened(admin, url)), **HTMX)
        member.refresh_from_db()
        assert member.notes == " kept\nas is "
        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.MEMBERSHIP_EDITED).exists()

    def it_refuses_a_clash_beside_the_field_then_saves_on_a_second_press(admin, plan, member, url):
        opened, other = _opened(admin, url), MembershipPlanFactory(name="Studio", monthly_price=200)
        Member.objects.filter(pk=member.pk).update(membership_plan=other, own_monthly_price=60)
        refused = admin.post(url, _data(None, opened), **HTMX)
        body = refused.content.decode()
        assert "Someone changed this to Studio, $200 a month while this window was open." in body
        assert 'value="60.00"' in body  # Their price, which this admin never touched, is up to date.
        assert set(refused.context["form"].errors) == {"plan"}
        fresh = html.unescape(re.search(r'name="opened" value="([^"]*)"', body)[1])
        assert admin.post(url, _data(None, fresh, own_price="60.00"), **HTMX).status_code == 204
        member.refresh_from_db()
        assert (member.plan, member.own_monthly_price) == (None, Decimal(60))

    @pytest.mark.parametrize(
        ("theirs", "typed", "words", "field"),
        [
            ({"own_monthly_price": 0}, {"own_price": "50"}, "to Comped while", "own_price"),
            ({"own_monthly_price": 70}, {"paid": "comped"}, "to $70 while", "paid"),
            ({"join_date": "2025-02-03"}, {"starts_on": "2025-05-05"}, "to Feb 3, 2025 while", "starts_on"),
            ({"join_date": None}, {"starts_on": "2025-05-05"}, "to no date while", "starts_on"),
            ({"notes": "Hers"}, {"note": "Mine"}, 'to "Hers" while', "note"),
            ({"notes": ""}, {"note": "Mine"}, "to an empty note while", "note"),
        ],
    )
    def it_names_what_the_field_holds_now(admin, plan, member, url, theirs, typed, words, field):
        opened = _opened(admin, url)
        Member.objects.filter(pk=member.pk).update(**theirs)
        form = admin.post(url, _data(plan, opened, **typed), **HTMX).context["form"]
        assert set(form.errors) == {field}
        assert words in form.errors[field][0]

    def it_names_the_plan_price_when_their_own_was_taken_away(admin, plan, member, url):
        Member.objects.filter(pk=member.pk).update(
            own_monthly_price=90, membership_plan=MembershipPlan.objects.no_plan()
        )
        opened = _opened(admin, url)
        Member.objects.filter(pk=member.pk).update(own_monthly_price=None)
        body = admin.post(url, _data(None, opened, own_price="50"), **HTMX).content.decode()
        assert "Someone changed this to the plan price while" in body

    GOOD = {"plan": None, "own_price": "", "starts_on": "2024-01-01", "note": ""}

    @pytest.mark.parametrize(
        "opened",
        [
            "",
            "not json",
            "[" * 200_000,
            "[]",
            "{}",
            *(
                json.dumps({**GOOD, **bad})
                for bad in (
                    {"plan": "abc"},
                    {"plan": [1]},
                    {"plan": float("inf")},
                    {"own_price": "abc"},
                    {"own_price": "sNaN"},
                    {"own_price": {"a": 1}},
                    {"starts_on": "soon"},
                    {"starts_on": 5},
                    {"note": None},
                )
            ),
        ],
    )
    def it_asks_to_open_again_when_the_opening_values_are_not_ours(admin, plan, member, url, opened):
        response = admin.post(url, _data(plan, opened, note="Mine"), **HTMX)
        assert response.status_code == 200
        assert "Close this window and open it again." in response.content.decode()
        member.refresh_from_db()
        assert member.notes == " kept\nas is "


def describe_the_windows():
    def _url(action: str, member: Member) -> str:
        return reverse(f"hub_admin_membership_{action}", args=[member.pk])

    @pytest.mark.parametrize("action", ["edit", "cancel", "restart"])
    def it_goes_to_the_list_when_opened_by_its_address(admin, action):
        assert admin.get(_url(action, MemberFactory())).url == reverse(LIST)

    def it_opens_edit_on_what_they_have(admin, plan):
        member = MemberFactory(membership_plan=plan, own_monthly_price=100, notes="Pays by check")
        body = admin.get(_url("edit", member), **HTMX).content.decode()
        assert f'<option value="{plan.pk}" selected>' in body
        assert 'value="100.00"' in body and "Pays by check" in body and 'value="2024-01-01"' in body

    def it_saves_an_edit_and_refreshes_the_list(admin, plan):
        member = MemberFactory(membership_plan=plan, notes="one\ntwo")
        opened = _opened(admin, _url("edit", member))
        data = _terms(plan, own_price="99.50", starts_on="2024-01-01", note="one\r\ntwo", opened=opened)
        response = admin.post(_url("edit", member), data, **HTMX)
        assert (response.status_code, response["HX-Refresh"]) == (204, "true")
        member.refresh_from_db()
        assert (member.own_monthly_price, member.notes) == (Decimal("99.50"), "one\ntwo")
        [row] = SiteActivity.objects.filter(kind=SiteActivity.Kind.MEMBERSHIP_EDITED)
        assert row.payload["note"] == "Changed: price."

    def it_lets_a_record_with_no_start_date_keep_none(admin, plan):
        member = MemberFactory(membership_plan=plan, join_date=None)
        admin.post(
            _url("edit", member),
            _terms(plan, own_price="5", starts_on="", note="", opened=_opened(admin, _url("edit", member))),
            **HTMX,
        )
        member.refresh_from_db()
        assert (member.join_date, member.own_monthly_price) == (None, Decimal(5))

    def it_keeps_a_refused_edit_in_the_window(admin, plan):
        member = MemberFactory(membership_plan=plan)
        opened = _opened(admin, _url("edit", member))
        late = _terms(plan, starts_on=_later().isoformat(), note="", opened=opened)
        too_late = admin.post(_url("edit", member), late, **HTMX)
        assert "already started" in too_late.content.decode()
        blank = admin.post(_url("edit", member), _terms(plan, starts_on="", note="", opened=opened), **HTMX)
        assert "This field is required." in blank.content.decode()

    def it_cancels_naming_the_consequence(admin, plan):
        member = MemberFactory(full_legal_name="Alex Demo", membership_plan=plan)
        body = admin.get(_url("cancel", member), **HTMX).content.decode()
        assert "Alex Demo, Standard, $130 a month" in body
        assert "loses portal access after this day" in body
        assert "Discord" not in body
        assert f'value="{timezone.localdate():%Y-%m-%d}"' in body
        data = {"last_day": timezone.localdate().isoformat(), "reason": ""}
        assert "has ended" in _said(admin.post(_url("cancel", member), data, **HTMX))
        member.refresh_from_db()
        assert member.status == Member.Status.FORMER

    def it_names_discord_in_cancel_only_while_removals_are_on(admin):
        ScheduledJobState.objects.set_enabled(DISCORD_REMOVAL_TASK_KEY, True)
        body = admin.get(_url("cancel", MemberFactory()), **HTMX).content.decode()
        assert "loses portal access and Discord after this day" in body

    def it_cancels_for_later_and_undoes_it(admin):
        member = MemberFactory()
        response = admin.post(_url("cancel", member), {"last_day": _later().isoformat(), "reason": "Moving"}, **HTMX)
        assert "last day is" in _said(response)
        assert "Ending" in _body(admin, query="?status=ending")
        assert "stays a member" in _said(admin.post(_url("undo_cancel", member)))
        member.refresh_from_db()
        assert (member.membership_ends_on, member.cancellation_date) == (None, None)
        assert "no cancellation to undo" in _said(admin.post(_url("undo_cancel", member)))

    def it_opens_cancel_with_no_old_reason_but_keeps_one_just_typed(admin):
        member = MemberFactory(leaving_reason="Too far, in 2023")
        assert "Too far" not in admin.get(_url("cancel", member), **HTMX).content.decode()
        admin.post(_url("cancel", member), {"last_day": _later().isoformat(), "reason": "Moving"}, **HTMX)
        body = admin.get(_url("cancel", member), **HTMX).content.decode()
        assert "Moving" in body and "Too far" not in body

    def it_restarts_someone_who_left(admin, plan):
        member = MemberFactory(status=Member.Status.FORMER, membership_plan=plan, cancellation_date=_later(-5))
        assert "Restart Membership" in admin.get(_url("restart", member), **HTMX).content.decode()
        data = _terms(plan, starts_on=timezone.localdate().isoformat())
        assert "is a member" in _said(admin.post(_url("restart", member), data, **HTMX))
        member.refresh_from_db()
        assert (member.status, member.join_date) == (Member.Status.ACTIVE, timezone.localdate())

    def it_edits_and_removes_a_later_start(admin, admin_member, plan):
        member = memberships.add(
            name="Morgan Soon",
            email="morgan@example.com",
            terms=Terms(plan, None),
            starts_on=_later(),
            by=admin_member.user,
        )
        assert "Membership Starts" in admin.get(_url("edit", member), **HTMX).content.decode()
        assert "no longer an upcoming member" in _said(admin.post(_url("remove_start", member)))
        assert not Member.objects.upcoming_members().exists()

    def it_has_no_window_for_a_deleted_account(admin):
        gone = MemberFactory(status=Member.Status.FORMER, deleted_at=timezone.now())
        assert admin.get(_url("restart", gone), **HTMX).status_code == 404


def describe_the_plans_tab():
    PLANS = "hub_admin_membership_plans"

    def _post(client, action: str, plan: MembershipPlan | None = None, **values):
        prefix = f"p{plan.pk}" if plan else "add"
        if action == "edit" and "opened" not in values:
            values["opened"] = _opened(client, reverse(PLANS), f"{prefix}-opened")
        data = {f"{prefix}-{name}": value for name, value in values.items()}
        return client.post(reverse(f"hub_admin_membership_plan_{action}", args=[plan.pk] if plan else []), data)

    def it_lists_real_plans_with_who_is_on_them(admin, plan):
        MembershipPlanFactory(name="Old Default", is_placeholder=True)
        MemberFactory.create_batch(2, membership_plan=plan)
        MemberFactory(membership_plan=plan, status=Member.Status.FORMER)
        body = _body(admin, PLANS)
        assert "Old Default" not in body
        assert '<td data-label="Active Members">2</td>' in body
        assert "3 people are on it, former members included, so it cannot be deleted." in " ".join(body.split())

    def it_says_when_there_are_none(admin):
        assert "No plans yet." in _body(admin, PLANS)

    def it_confirms_with_how_many_people_a_price_reaches(admin, plan):
        MemberFactory.create_batch(2, membership_plan=plan)
        MemberFactory(membership_plan=plan, own_monthly_price=90)
        MemberFactory(membership_plan=plan, status=Member.Status.FORMER)
        body = _body(admin, PLANS)
        assert "2 active members without their own price will show the new one." in body
        assert "The price is not changed in Stripe." in body
        Member.objects.filter(own_monthly_price=None, membership_plan=plan).last().delete()
        MemberFactory.create_batch(1, membership_plan=MembershipPlanFactory(name="Solo"))
        assert "1 active member without their own price will show the new one." in _body(admin, PLANS)

    def it_adds_a_plan_and_sends_it(admin, settings):
        settings.AIRTABLE_SYNC_ENABLED = True
        with patch("hub.membership_forms.enqueue_on_commit") as queued:
            _post(admin, "add", name=" Night  Owl ", monthly_price="80")
        made = MembershipPlan.objects.real().get()
        assert (made.name, made.monthly_price) == ("Night Owl", Decimal(80))
        assert set(made.airtable_pending) == {"name", "monthly_price"}
        assert queued.call_args.args[1] == made.pk

    def it_changes_what_everyone_without_their_own_price_shows(admin, settings, plan):
        settings.AIRTABLE_SYNC_ENABLED = True
        shared = MemberFactory(membership_plan=plan)
        own = MemberFactory(membership_plan=plan, own_monthly_price=90)
        with patch("hub.membership_forms.enqueue_on_commit"):
            _post(admin, "edit", plan, name="Standard", monthly_price="140")
        plan.refresh_from_db()
        assert set(plan.airtable_pending) == {"monthly_price"}
        assert Member.objects.get(pk=shared.pk).price_label == "$140"
        assert Member.objects.get(pk=own.pk).price_label == "$90"

    def it_never_puts_back_a_price_another_admin_changed(admin, plan):
        opened = _opened(admin, reverse(PLANS), f"p{plan.pk}-opened")
        _post(admin, "edit", plan, name="Standard", monthly_price="140")
        _post(admin, "edit", plan, name="Classic", monthly_price="130.00", opened=opened)
        plan.refresh_from_db()
        assert (plan.name, plan.monthly_price) == ("Classic", Decimal(140))

    @pytest.mark.parametrize(("theirs", "words"), [(Decimal(140), "to $140 while"), (None, "to no price while")])
    def it_refuses_a_price_two_admins_changed_then_saves_on_a_second_press(admin, plan, theirs, words):
        opened = _opened(admin, reverse(PLANS), f"p{plan.pk}-opened")
        MembershipPlan.objects.filter(pk=plan.pk).update(monthly_price=theirs, name="Classic")
        body = _post(admin, "edit", plan, name="Standard", monthly_price="150", opened=opened).content.decode()
        assert words in body and 'value="Classic"' in body and 'value="150"' in body
        fresh = html.unescape(re.search(rf'name="p{plan.pk}-opened" value="([^"]*)"', body)[1])
        _post(admin, "edit", plan, name="Classic", monthly_price="150", opened=fresh)
        plan.refresh_from_db()
        assert (plan.name, plan.monthly_price) == ("Classic", Decimal(150))

    @pytest.mark.parametrize(
        "opened",
        ["", "{}", '{"name": 5, "monthly_price": ""}', '{"name": "Standard", "monthly_price": "abc"}'],
    )
    def it_asks_to_open_a_plan_again_when_its_opening_values_are_not_ours(admin, plan, opened):
        body = _post(admin, "edit", plan, name="Standard", monthly_price="1", opened=opened).content.decode()
        assert "Close this window and open it again." in body
        plan.refresh_from_db()
        assert plan.monthly_price == Decimal(130)

    def it_sends_nothing_for_a_plan_left_as_it_was(admin, plan):
        with patch("hub.membership_forms.enqueue_on_commit") as queued:
            _post(admin, "edit", plan, name="Standard", monthly_price="130.00")
        queued.assert_not_called()

    def it_reopens_a_refused_window(admin, plan):
        taken = _post(admin, "add", name="standard", monthly_price="10").content.decode()
        assert "Another plan has that name." in taken and "'open-modal', 'plan-add'" in taken
        negative = _post(admin, "edit", plan, name="Standard", monthly_price="-1").content.decode()
        assert "A price cannot be below $0." in negative and f"'open-modal', 'plan-{plan.pk}'" in negative

    def it_deletes_a_plan_nobody_is_on(admin, plan):
        assert "Deleted Standard." in _said(_post(admin, "delete", plan))
        assert not MembershipPlan.objects.filter(pk=plan.pk).exists()

    def it_deletes_the_airtable_record_first(admin, plan):
        MembershipPlan.objects.filter(pk=plan.pk).update(airtable_record_id="recPLAN1")
        with patch("airtable_sync.membership_push.delete_plan_from_airtable") as delete:
            _post(admin, "delete", plan)
        delete.assert_called_once_with("recPLAN1")
        assert not MembershipPlan.objects.filter(pk=plan.pk).exists()

    def it_says_who_blocks_a_delete(admin, plan):
        MemberFactory(membership_plan=plan, status=Member.Status.FORMER)
        assert "1 person is on Standard, former members included." in _said(_post(admin, "delete", plan))
        assert MembershipPlan.objects.filter(pk=plan.pk).exists()

    @pytest.mark.parametrize(
        ("error", "words"),
        [
            (PlanInUseError(2), "2 people are on Standard in Airtable"),
            (ConnectionError("down"), "Airtable did not answer, so Standard was not deleted."),
        ],
    )
    def it_keeps_the_plan_when_airtable_refuses(admin, plan, error, words):
        MembershipPlan.objects.filter(pk=plan.pk).update(airtable_record_id="recPLAN1")
        with patch("airtable_sync.membership_push.delete_plan_from_airtable", side_effect=error):
            assert words in _said(_post(admin, "delete", plan))
        assert MembershipPlan.objects.filter(pk=plan.pk).exists()
