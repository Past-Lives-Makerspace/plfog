"""Who may give Financials or take it away, and who counts as holding it (#1892)."""

from __future__ import annotations

import importlib
import json
from io import StringIO

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.core.management import CommandError, call_command
from django.test import Client
from django.urls import reverse

from billing.spec.financials import give_financials
from core.models import SiteActivity
from membership import financials
from membership.models import AdminCapability, Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

FINANCIALS = AdminCapability.Capability.FINANCIALS
BILLING = AdminCapability.Capability.BILLING_APPROVER


@pytest.fixture(autouse=True)
def plan():
    MembershipPlanFactory()


def _user(username: str, *, admin: bool = False, status: str = Member.Status.ACTIVE) -> User:
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member  # type: ignore[attr-defined]
    member.fog_role = Member.FogRole.ADMIN if admin else Member.FogRole.MEMBER
    member.status = status
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    return User.objects.get(pk=user.pk)


def _held(user: User) -> set[str]:
    return set(AdminCapability.objects.filter(member__user=user).values_list("capability", flat=True))


def _rows() -> list[tuple[str, str]]:
    kinds = (SiteActivity.Kind.PERMISSION_GRANTED, SiteActivity.Kind.PERMISSION_REMOVED)
    found = SiteActivity.objects.filter(kind__in=kinds).order_by("pk")
    return [(row.payload["grant"], row.payload["change"]) for row in found]


def describe_who_counts_as_a_holder():
    def it_is_an_active_member_with_the_grant():
        holder = give_financials(_user("holder"))
        assert financials.is_holder(holder)
        assert list(financials.holders()) == [holder.member]  # type: ignore[attr-defined]

    def it_is_never_the_admin_role_alone():
        assert not financials.is_holder(_user("boss", admin=True))

    def it_is_nobody_signed_out_or_unknown():
        give_financials(_user("holder"))
        assert not financials.is_holder(AnonymousUser())
        assert not financials.is_holder(None)

    @pytest.mark.parametrize("status", [Member.Status.SUSPENDED, Member.Status.FORMER])
    def it_leaves_out_a_member_who_left(status: str):
        assert not financials.is_holder(give_financials(_user("gone", status=status)))

    def it_leaves_out_an_account_that_cannot_sign_in():
        gone = give_financials(_user("gone"))
        User.objects.filter(pk=gone.pk).update(is_active=False)
        assert not financials.is_holder(gone)


def describe_the_first_grant():
    def it_may_be_given_by_any_admin_while_nobody_holds_it():
        boss, target = _user("boss", admin=True), _user("target")
        target.member.set_admin_capability(FINANCIALS, True, granted_by=boss)  # type: ignore[attr-defined]
        assert _held(target) == {"financials"}

    def it_is_refused_to_a_member_who_is_not_an_admin():
        plain = _user("plain")
        with pytest.raises(financials.FinancialsGrantError, match="Only someone who holds Financials"):
            plain.member.set_admin_capability(FINANCIALS, True, granted_by=plain)  # type: ignore[attr-defined]

    def it_is_refused_when_nobody_is_named_as_giving_it():
        target = _user("target")
        with pytest.raises(financials.FinancialsGrantError):
            target.member.sync_admin_capabilities([FINANCIALS])  # type: ignore[attr-defined]
        assert _held(target) == set()


def describe_an_admin_without_financials():
    @pytest.fixture
    def boss() -> User:
        give_financials(_user("holder"))
        return _user("boss", admin=True)

    def it_cannot_give_it_to_themselves_or_anyone(boss: User):
        for target in (boss, _user("target")):
            with pytest.raises(financials.FinancialsGrantError):
                target.member.set_admin_capability(FINANCIALS, True, granted_by=boss)  # type: ignore[attr-defined]
            with pytest.raises(financials.FinancialsGrantError):
                target.member.sync_admin_capabilities([FINANCIALS, BILLING], granted_by=boss)  # type: ignore[attr-defined]
            assert _held(target) == set()

    def it_cannot_take_it_away(boss: User):
        second = give_financials(_user("second"))
        with pytest.raises(financials.FinancialsGrantError, match="Only someone who holds Financials"):
            second.member.set_admin_capability(FINANCIALS, False, granted_by=boss)  # type: ignore[attr-defined]
        assert _held(second) == {"financials"}

    def it_keeps_the_grant_when_saving_the_other_duties(boss: User):
        second = give_financials(_user("second"))
        second.member.sync_admin_capabilities([BILLING], granted_by=boss)  # type: ignore[attr-defined]
        assert _held(second) == {"financials", "billing_approver"}
        assert _rows() == [("billing_approver", "granted")]


def _suspend(user: User) -> None:
    Member.objects.filter(user=user).update(status=Member.Status.SUSPENDED)


def _deactivate(user: User) -> None:
    User.objects.filter(pk=user.pk).update(is_active=False)


def _make_guest(user: User) -> None:
    Member.objects.filter(user=user).update(status=Member.Status.GUEST)


def _unlink(user: User) -> None:
    Member.objects.filter(user=user).update(user=None)


def describe_making_every_holder_unusable():
    """No admin gets in by locking the holders out: a grant nobody can use still closes the first one."""

    @pytest.fixture(params=[_suspend, _deactivate, _make_guest, _unlink])
    def boss(request) -> User:
        for name in ("holder", "second"):
            request.param(give_financials(_user(name)))
        assert not financials.holders().exists()
        return _user("boss", admin=True)

    def it_leaves_an_admin_refused_by_the_model(boss: User):
        with pytest.raises(financials.FinancialsGrantError):
            boss.member.set_admin_capability(FINANCIALS, True, granted_by=boss)  # type: ignore[attr-defined]
        assert _held(boss) == set()

    def it_leaves_an_admin_refused_by_the_page_and_a_crafted_post(client: Client, boss: User):
        client.force_login(boss)
        url = reverse("hub_admin_member_edit", args=[boss.member.pk])  # type: ignore[attr-defined]
        assert financials.LOCKED_MESSAGE in client.get(url).content.decode()
        client.post(url, {"form_id": "capabilities", "cap_financials": "on"})
        assert _held(boss) == set()

    def it_leaves_an_admin_refused_by_view_as(client: Client, boss: User):
        client.force_login(boss)
        rows = client.get(reverse("hub_home"), follow=True).context["view_as_capabilities"]
        assert "financials" not in {row["value"] for row in rows}
        body = json.dumps({"capability": "financials", "enabled": True})
        response = client.post(reverse("hub_view_as_capability_set"), body, content_type="application/json")
        assert response.status_code == 403
        assert _held(boss) == set()


def describe_the_give_financials_command():
    def _run(member: str = "target@example.com", by: str = "boss@example.com") -> None:
        call_command("give_financials", member=member, by=by, stdout=StringIO())

    def it_gives_it_when_every_holder_is_gone(mailoutbox, django_capture_on_commit_callbacks):
        give_financials(_user("gone", status=Member.Status.FORMER))
        boss, target = _user("boss", admin=True), _user("target")
        with django_capture_on_commit_callbacks(execute=True):
            _run()
        assert financials.is_holder(target)
        assert AdminCapability.objects.get(member__user=target).granted_by == boss
        assert _rows() == [("financials", "granted")]
        assert "You have been granted Financials" in [message.subject for message in mailoutbox]

    def it_gives_it_while_someone_else_holds_it():
        holder = give_financials(_user("holder"))
        _user("boss", admin=True)
        target = _user("target")
        _run()
        assert financials.is_holder(target)
        assert financials.is_holder(holder)

    def it_lets_an_admin_be_named_on_both_sides():
        give_financials(_user("holder"))
        boss = _user("boss", admin=True)
        _run(member="boss@example.com")
        assert financials.is_holder(boss)

    def it_refuses_someone_who_already_has_it():
        _user("boss", admin=True)
        give_financials(_user("target"))
        with pytest.raises(CommandError, match="already has Financials"):
            _run()

    def it_refuses_an_unknown_email_on_either_side():
        _user("boss", admin=True)
        _user("target")
        for options in ({"member": "nobody@example.com"}, {"by": "nobody@example.com"}):
            with pytest.raises(CommandError, match="No member found with email 'nobody@example.com'"):
                _run(**options)

    def it_refuses_a_by_who_is_not_an_admin():
        _user("plain")
        target = _user("target")
        with pytest.raises(CommandError, match="is not an admin"):
            _run(by="plain@example.com")
        assert _held(target) == set()

    def it_refuses_a_member_who_could_not_use_it():
        _user("boss", admin=True)
        target = _user("target", status=Member.Status.FORMER)
        with pytest.raises(CommandError, match="must be an Active member"):
            _run()
        assert _held(target) == set()


def describe_a_holder():
    def it_gives_it_and_takes_it_away(django_capture_on_commit_callbacks):
        holder, target = give_financials(_user("holder")), _user("target")
        target.member.sync_admin_capabilities([FINANCIALS], granted_by=holder)  # type: ignore[attr-defined]
        assert _held(target) == {"financials"}
        target.member.sync_admin_capabilities([], granted_by=holder)  # type: ignore[attr-defined]
        assert _held(target) == set()
        assert _rows() == [("financials", "granted"), ("financials", "removed")]

    def it_does_nothing_when_nothing_changes():
        holder = give_financials(_user("holder"))
        holder.member.set_admin_capability(FINANCIALS, True, granted_by=holder)  # type: ignore[attr-defined]
        assert _rows() == []

    def it_cannot_be_the_last_to_go():
        holder = give_financials(_user("holder"))
        for take in (
            lambda: holder.member.set_admin_capability(FINANCIALS, False, granted_by=holder),  # type: ignore[attr-defined]
            lambda: holder.member.sync_admin_capabilities([BILLING], granted_by=holder),  # type: ignore[attr-defined]
        ):
            with pytest.raises(financials.FinancialsGrantError, match="is the last person with Financials"):
                take()
        assert _held(holder) == {"financials"}

    def it_is_still_the_last_when_the_other_grant_is_on_someone_who_left():
        holder = give_financials(_user("holder"))
        give_financials(_user("gone", status=Member.Status.FORMER))
        with pytest.raises(financials.FinancialsGrantError, match="last person"):
            holder.member.set_admin_capability(FINANCIALS, False, granted_by=holder)  # type: ignore[attr-defined]

    def it_clears_the_grant_of_someone_who_left():
        holder = give_financials(_user("holder"))
        gone = give_financials(_user("gone", status=Member.Status.FORMER))
        gone.member.set_admin_capability(FINANCIALS, False, granted_by=holder)  # type: ignore[attr-defined]
        assert _held(gone) == set()


def describe_deleting_the_last_holders_account():
    def it_goes_through_and_any_admin_may_then_give_the_first_one():
        from membership.services.account_deletion import delete_own_account

        holder, boss = give_financials(_user("holder")), _user("boss", admin=True)
        assert not financials.may_change(boss)
        delete_own_account(holder.member)  # type: ignore[attr-defined]
        assert _held(holder) == set()
        assert financials.may_change(boss)


def describe_a_member_with_no_account():
    def it_cannot_be_given_it_so_no_later_account_inherits_it():
        holder = give_financials(_user("holder"))
        waiting = Member.objects.create(
            full_legal_name="Ottilie Marsh",
            status=Member.Status.INVITED,
            _pre_signup_email="ottilie@example.com",
            membership_plan=MembershipPlanFactory(),
        )
        with pytest.raises(financials.FinancialsGrantError, match="needs an account"):
            waiting.set_admin_capability(FINANCIALS, True, granted_by=holder)
        assert not waiting.admin_capabilities.exists()


def describe_the_permissions_tab():
    def _save(client: Client, target: User, **checked: str):
        url = reverse("hub_admin_member_edit", args=[target.member.pk])  # type: ignore[attr-defined]
        return client.post(url, {"form_id": "capabilities", **checked}, follow=True)

    def _toggle(client: Client, target: User) -> str:
        page = client.get(reverse("hub_admin_member_edit", args=[target.member.pk])).content.decode()  # type: ignore[attr-defined]
        start = page.index('id="id_cap_financials_helptext"')
        return page[start : page.index("</label>", start)]

    def it_lists_financials_with_its_sentence(client: Client):
        client.force_login(_user("boss", admin=True))
        html = _toggle(client, _user("target"))
        assert AdminCapability.DESCRIPTIONS[FINANCIALS] in html
        assert "disabled" not in html

    def it_locks_the_switch_for_an_admin_without_it_and_ignores_a_crafted_post(client: Client):
        give_financials(_user("holder"))
        boss, target = _user("boss", admin=True), _user("target")
        client.force_login(boss)
        html = _toggle(client, target)
        assert financials.LOCKED_MESSAGE in html
        assert "disabled" in html[html.index('name="cap_financials"') :]
        for person in (boss, target):
            _save(client, person, cap_financials="on", cap_billing_approver="on")
            assert _held(person) == {"billing_approver"}

    def it_never_drops_a_grant_the_saving_admin_cannot_change(client: Client):
        holder = give_financials(_user("holder"))
        client.force_login(_user("boss", admin=True))
        _save(client, holder, cap_refunds="on")
        assert _held(holder) == {"financials", "refunds"}

    def it_says_why_the_last_holder_stays_and_saves_nothing(client: Client):
        holder = give_financials(_user("holder", admin=True))
        client.force_login(holder)
        page = _save(client, holder, cap_refunds="on").content.decode()
        assert "Nothing was saved." in page
        assert "is the last person with Financials" in page
        assert _held(holder) == {"financials"}

    def it_sends_the_grant_email_and_writes_the_activity_row(
        client: Client, mailoutbox, django_capture_on_commit_callbacks
    ):
        client.force_login(_user("boss", admin=True))
        target = _user("target")
        with django_capture_on_commit_callbacks(execute=True):
            _save(client, target, cap_financials="on")
        sent = [message for message in mailoutbox if message.to == ["target@example.com"]]
        assert [message.subject for message in sent] == ["You have been granted Financials"]
        assert "?tab=reconciliation" in sent[0].body
        assert _rows() == [("financials", "granted")]


def describe_the_view_as_menu():
    def _set(client: Client, enabled: bool):
        return client.post(
            reverse("hub_view_as_capability_set"),
            json.dumps({"capability": "financials", "enabled": enabled}),
            content_type="application/json",
        )

    def _listed(client: Client) -> bool:
        rows = client.get(reverse("hub_home"), follow=True).context["view_as_capabilities"]
        return "financials" in {row["value"] for row in rows}

    def it_refuses_an_admin_without_it_and_leaves_it_off_the_list(client: Client):
        give_financials(_user("holder"))
        boss = _user("boss", admin=True)
        client.force_login(boss)
        response = _set(client, True)
        assert (response.status_code, response.json()["error"]) == (403, financials.LOCKED_MESSAGE)
        assert _held(boss) == set()
        assert not _listed(client)

    def it_gives_an_admin_the_first_one(client: Client):
        boss = _user("boss", admin=True)
        client.force_login(boss)
        assert _listed(client)
        assert _set(client, True).status_code == 200
        assert _held(boss) == {"financials"}

    def it_refuses_the_last_holder_with_the_reason(client: Client):
        holder = give_financials(_user("holder", admin=True))
        client.force_login(holder)
        assert _listed(client)
        response = _set(client, False)
        assert response.status_code == 403
        assert "last person with Financials" in response.json()["error"]


def describe_the_django_admin():
    def _url(name: str, *args: int) -> str:
        return reverse(f"admin:membership_admincapability_{name}", args=args)

    def it_cannot_make_edit_or_delete_a_financials_row(client: Client):
        holder, boss = give_financials(_user("holder")), _user("boss", admin=True)
        grant = AdminCapability.objects.get(member__user=holder)
        client.force_login(boss)
        client.post(_url("add"), {"member": boss.member.pk, "capability": "financials"})  # type: ignore[attr-defined]
        assert client.post(_url("change", grant.pk), {"member": boss.member.pk}).status_code == 403  # type: ignore[attr-defined]
        assert client.post(_url("delete", grant.pk), {"post": "yes"}).status_code == 403
        chosen = {"action": "delete_selected", "_selected_action": [grant.pk], "post": "yes"}
        client.post(_url("changelist"), chosen)
        assert _held(holder) == {"financials"}
        assert _held(boss) == set()

    def it_cannot_move_a_holders_member_onto_another_account(client: Client):
        holder, boss = give_financials(_user("holder")), _user("boss", admin=True)
        client.force_login(boss)
        own, theirs = boss.member, holder.member  # type: ignore[attr-defined]
        for member, user in ((own, ""), (theirs, boss.pk)):
            url = reverse("admin:membership_member_change", args=[member.pk])
            form = client.get(url).context["adminform"].form
            data = {name: value for name, value in form.initial.items() if value is not None}
            client.post(url, {**data, "user": user, "notes": "saved"})
        theirs.refresh_from_db()
        assert (theirs.user_id, theirs.notes) == (holder.pk, "saved")  # the rest of the page still saves
        assert not financials.is_holder(boss)

    def it_lets_a_holder_move_one(client: Client):
        holder = give_financials(_user("holder", admin=True))
        client.force_login(holder)
        url = reverse("admin:membership_member_change", args=[holder.member.pk])  # type: ignore[attr-defined]
        assert "user" in client.get(url).context["adminform"].form.fields

    def it_leaves_everyone_elses_account_editable(client: Client):
        give_financials(_user("holder"))
        client.force_login(_user("boss", admin=True))
        url = reverse("admin:membership_member_change", args=[_user("plain").member.pk])  # type: ignore[attr-defined]
        assert "user" in client.get(url).context["adminform"].form.fields

    def it_still_handles_the_other_permissions(client: Client):
        boss, target = _user("boss", admin=True), _user("target")
        client.force_login(boss)
        client.post(_url("add"), {"member": target.member.pk, "capability": "refunds"})  # type: ignore[attr-defined]
        assert _held(target) == {"refunds"}
        grant = AdminCapability.objects.get(member__user=target)
        client.post(_url("change", grant.pk), {"member": target.member.pk, "capability": "financials"})  # type: ignore[attr-defined]
        assert _held(target) == {"refunds"}
        client.post(_url("delete", grant.pk), {"post": "yes"})
        assert _held(target) == set()


def describe_the_migration():
    def it_only_widens_the_choices():
        migration = importlib.import_module("membership.migrations.0339_financials_permission").Migration
        assert {type(operation).__name__ for operation in migration.operations} == {"AlterField"}
