"""A named admin's API token on portal pages, end to end through the test client (#1899).

Every client here enforces CSRF, so a write that works proves the token skipped it and nothing else did.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse
from django.test import Client
from django.urls import URLResolver, get_resolver, reverse
from rest_framework.authtoken.models import Token

from billing.models import TabEntry
from classes.eventbrite_orders import EventbriteRefundRefusedError
from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.forms import PaymentRefundForm
from classes.models import Registration
from core.models import PortalTokenCall, SiteConfiguration
from core.portal_token import ADMIN_EMAIL_WRITES, REFUSED_AREAS, REFUSED_WRITES
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import Guild, GuildImage, GuildStaffMembership, Member, WikiReport
from tests.billing.factories import ProductFactory
from tests.membership.factories import GuildFactory, MemberFactory, WikiPageFactory, acting_admin

pytestmark = pytest.mark.django_db

User = get_user_model()
CLASSES = "classes.testserver"
TOURS = "tours.testserver"


def _account(*, role: str = Member.FogRole.ADMIN, status: str = Member.Status.ACTIVE) -> Any:
    user = acting_admin()
    Member.objects.filter(user=user).update(fog_role=role, status=status)
    return User.objects.get(pk=user.pk)


def _client(user: Any, **extra: Any) -> Client:
    key = Token.objects.get_or_create(user=user)[0].key
    return Client(enforce_csrf_checks=True, headers={"authorization": f"Token {key}"}, **extra)


@pytest.fixture(autouse=True)
def _hosts(settings: Any) -> None:
    settings.ALLOWED_HOSTS = ["testserver", CLASSES, TOURS]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.TOURS_HOSTS = [TOURS]


@pytest.fixture
def admin(settings: Any) -> Any:
    """The account named in PORTAL_TOKEN_USER_IDS."""
    user = _account()
    settings.PORTAL_TOKEN_USER_IDS = frozenset({user.pk})
    return user


@pytest.fixture
def agent(admin: Any) -> Client:
    return _client(admin)


@pytest.fixture
def guild() -> Guild:
    return GuildFactory(name="Weaving")


def _add_staff(client: Client, guild: Guild, member: Any, **extra: Any) -> Any:
    data = {"member": member, "role": GuildStaffMembership.Role.ORIENTER, "custom_title": ""}
    return client.post(reverse("hub_guild_staff_add", args=[guild.pk]), data, **extra)


def describe_a_named_admins_token():
    def it_adds_guild_staff_as_the_button_does(agent: Client, guild: Guild):
        member = MemberFactory()

        response = _add_staff(agent, guild, member.pk)

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["status"] == 200
        assert body["errors"] == {}
        assert body["redirect"] == f"/guilds/{guild.pk}/edit/?tab=staff"
        assert [message["level"] for message in body["messages"]] == ["success"]
        assert guild.name in body["messages"][0]["text"]
        assert GuildStaffMembership.objects.filter(guild=guild, member=member).exists()

    def it_answers_a_refused_form_with_the_reasons_by_field(agent: Client, guild: Guild):
        response = _add_staff(agent, guild, "")

        assert response.status_code == 400
        body = response.json()
        assert body["ok"] is False
        assert body["errors"]["member"]
        assert body["messages"][0]["level"] == "error"
        assert not GuildStaffMembership.objects.filter(guild=guild).exists()

    def it_answers_a_page_drawn_again_with_its_errors_as_a_400(agent: Client):
        response = agent.post(reverse("billing_admin_add_entry"), {"amount": "5.00"})

        assert response.status_code == 400
        assert response.json()["errors"]["member"] == ["This field is required."]
        assert response.json()["page"]["controls"]

    def it_runs_a_money_action(agent: Client):
        member = MemberFactory()
        product = ProductFactory(price=Decimal("12.50"))

        response = agent.post(
            reverse("billing_admin_add_entry"),
            {"member": member.pk, "product": product.pk, "amount": "12.50", "description": "Clay"},
        )

        assert response.status_code == 200, response.json()
        assert response.json()["messages"][0]["level"] == "success"
        assert TabEntry.objects.get(tab__member=member).amount == Decimal("12.50")

    def it_uploads_a_file_and_passes_the_views_own_json_through(agent: Client, guild: Guild):
        photo = SimpleUploadedFile("loom.png", b"\x89PNG", content_type="image/png")

        response = agent.post(reverse("hub_guild_image_upload", args=[guild.pk]), {"image": photo})

        image = GuildImage.objects.get(guild=guild)
        assert response.json() == {"id": image.pk, "url": image.image.url, "alt_text": ""}

    def it_passes_a_csv_download_through(agent: Client):
        response = agent.get(reverse("billing_admin_payments_csv"))

        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/csv")

    def it_works_on_the_classes_host(agent: Client):
        offering = ClassOfferingFactory(status="published")

        response = agent.get(f"/classes/{offering.slug}/", headers={"host": CLASSES})

        assert response.status_code == 200
        assert offering.title in response.json()["page"]["text"]

    def it_reads_a_page_with_the_form_that_adds_staff(agent: Client, guild: Guild):
        member = MemberFactory(full_legal_name="Example Weaver")

        response = agent.get(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")

        page = response.json()["page"]
        address = reverse("hub_guild_staff_add", args=[guild.pk])
        control = next(c for c in page["controls"] if c["address"] == address)
        assert control["method"] == "POST"
        fields = {field["name"]: field for field in control["fields"]}
        assert fields["member"]["required"] is True
        assert str(member.pk) in [choice["value"] for choice in fields["member"]["choices"]]
        assert page["title"]
        assert guild.name in page["text"]
        assert page["links"]
        assert "csrf" not in response.content.decode().lower()

    def it_keeps_a_404_and_a_405(agent: Client, guild: Guild):
        missing = agent.get(reverse("hub_guild_edit", args=[999_999]))
        wrong_method = agent.get(reverse("hub_guild_staff_add", args=[guild.pk]))

        assert (missing.status_code, missing.json()["ok"], missing.json()["status"]) == (404, False, 404)
        assert (wrong_method.status_code, wrong_method["Allow"]) == (405, "POST")
        assert wrong_method.json()["errors"] == {"__all__": ["Method Not Allowed"]}

    def it_is_the_actual_admin_whatever_the_browser_previews(agent: Client, admin: Any, guild: Guild):
        browser = Client()
        browser.force_login(admin)
        session = browser.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        agent.cookies = browser.cookies

        assert _add_staff(agent, guild, MemberFactory().pk).status_code == 200


def describe_who_may():
    def it_refuses_everyone_while_the_setting_is_empty(settings: Any, guild: Guild):
        settings.PORTAL_TOKEN_USER_IDS = frozenset()

        response = _add_staff(_client(_account()), guild, MemberFactory().pk)

        assert response.status_code == 403
        assert response.json()["ok"] is False
        assert not GuildStaffMembership.objects.exists()

    def it_refuses_an_admin_who_is_not_listed(admin: Any, guild: Guild):
        response = _add_staff(_client(_account()), guild, MemberFactory().pk)

        assert response.status_code == 403
        assert "/api/v1/ only" in response.json()["errors"]["__all__"][0]
        assert not GuildStaffMembership.objects.exists()

    def it_refuses_a_listed_account_that_is_no_longer_an_admin(settings: Any, guild: Guild):
        user = _account(role=Member.FogRole.MEMBER)
        settings.PORTAL_TOKEN_USER_IDS = frozenset({user.pk})

        response = _add_staff(_client(user), guild, MemberFactory().pk)

        assert response.status_code == 403
        assert not GuildStaffMembership.objects.exists()

    def it_refuses_a_listed_admin_the_portal_locks_out(settings: Any):
        user = _account(status=Member.Status.SUSPENDED)
        settings.PORTAL_TOKEN_USER_IDS = frozenset({user.pk})

        response = _client(user).get("/settings/")

        assert response.status_code == 403
        assert "suspended" in response.json()["errors"]["__all__"][0]

    def it_answers_an_inactive_account_as_a_wrong_token(admin: Any):
        client = _client(admin)
        User.objects.filter(pk=admin.pk).update(is_active=False)

        assert client.get("/settings/").status_code == 401

    @pytest.mark.parametrize("header", ["Token " + "0" * 40, "Token", "Token a b", "token not-a-key", "Token \xe9"])
    def it_answers_a_wrong_token_with_a_401_and_no_row(admin: Any, header: str):
        response = Client(headers={"authorization": header}).get("/settings/")

        assert response.status_code == 401
        assert response.json()["errors"] == {"__all__": ["Invalid token."]}
        assert not PortalTokenCall.objects.exists()

    def it_judges_a_wrong_token_by_itself_even_beside_a_signed_in_session(admin: Any, guild: Guild):
        client = Client(headers={"authorization": "Token " + "0" * 40})
        client.force_login(admin)

        assert _add_staff(client, guild, MemberFactory().pk).status_code == 401
        assert not GuildStaffMembership.objects.exists()


def describe_the_browser_is_untouched():
    def it_still_refuses_a_session_post_without_a_csrf_token(admin: Any, guild: Guild):
        client = Client(enforce_csrf_checks=True)
        client.force_login(admin)

        response = _add_staff(client, guild, MemberFactory().pk)

        assert response.status_code == 403
        assert response["Content-Type"].startswith("text/html")

    @pytest.mark.parametrize("header", ["", "Bearer abc", "Tokenish abc"])
    def it_reads_any_other_header_as_no_token(admin: Any, guild: Guild, header: str):
        client = Client(enforce_csrf_checks=True, headers={"authorization": header})
        client.force_login(admin)

        assert _add_staff(client, guild, MemberFactory().pk)["Content-Type"].startswith("text/html")
        assert not PortalTokenCall.objects.exists()

    def it_draws_pages_for_a_browser(admin: Any):
        client = Client()
        client.force_login(admin)

        assert client.get("/settings/")["Content-Type"].startswith("text/html")

    def it_leaves_no_session_and_sets_no_cookie(agent: Client, guild: Guild):
        response = _add_staff(agent, guild, MemberFactory().pk)
        page = agent.get("/settings/")

        assert not response.cookies
        assert not page.cookies
        assert not Session.objects.exists()

    def it_leaves_a_session_that_came_along_as_it_was(agent: Client, admin: Any):
        other = _account(role=Member.FogRole.MEMBER)
        browser = Client()
        browser.force_login(other)
        before = Session.objects.get().session_data
        agent.cookies = browser.cookies

        response = agent.get("/settings/")

        assert not response.cookies
        assert Session.objects.get().session_data == before
        assert PortalTokenCall.objects.get().user == admin


def describe_the_refused_areas():
    @pytest.mark.parametrize("host", ["testserver", CLASSES, TOURS])
    @pytest.mark.parametrize(
        "path",
        [
            "/accounts/login/",
            "/accounts/email/",
            "/accounts",
            "/accounts/biometric/enroll/",
            "/admin/",
            "/admin",
            "/%61dmin/",
            "/admin/membership/member/",
            "/o/authorize/",
            "/auth/relay/",
        ],
    )
    def it_refuses_by_the_path_the_portal_routes(agent: Client, path: str, host: str):
        response = agent.post(path, headers={"host": host})

        assert response.status_code == 403
        assert response.json()["ok"] is False
        assert PortalTokenCall.objects.get().status == 403

    @pytest.mark.parametrize("path", ["/Admin/", "//admin/", "/x/../admin/"])
    def it_finds_nothing_at_a_disguised_path(agent: Client, path: str):
        response = agent.get("/", PATH_INFO=path)

        assert response.status_code == 404

    @pytest.mark.parametrize("form_id", ["api_token_create", "api_token_replace", "api_token_revoke"])
    def it_never_makes_replaces_or_revokes_a_token(agent: Client, admin: Any, form_id: str):
        key = Token.objects.get(user=admin).key

        response = agent.post("/settings/?tab=api", {"form_id": form_id})

        assert response.status_code == 403
        assert Token.objects.get(user=admin).key == key
        assert PortalTokenCall.objects.get().status == 403

    def it_is_not_fooled_by_a_second_form_id(agent: Client):
        response = agent.post("/settings/", {"form_id": ["api_token_replace", "profile"]})

        assert response.status_code == 403

    def it_leaves_the_rest_of_settings_open(agent: Client):
        response = agent.post("/settings/", {"form_id": "profile"})

        assert response.json()["errors"]
        assert "API token" not in str(response.json()["errors"])

    def it_names_the_sign_in_a_password_change_asks_for(agent: Client):
        response = agent.get(reverse("hub_own_password"))

        assert response.status_code == 403
        assert "proof of who you are" in response.json()["errors"]["__all__"][0]


def describe_a_token_never_becomes_a_login():
    PASSWORD = "Example-pw-1899"

    @pytest.fixture
    def member_account() -> Any:
        return _account(role=Member.FogRole.MEMBER)

    def _address_of(user: Any) -> EmailAddress:
        EmailAddress.objects.filter(user=user).delete()
        EmailAddress.objects.create(user=user, email=f"first-{user.pk}@example.com", verified=True, primary=True)
        return EmailAddress.objects.create(user=user, email=f"second-{user.pk}@example.com", verified=True)

    def _change_emails(client: Client, who: str, pk: int, alias: EmailAddress) -> list[Any]:
        """Every email write for one account: add, toggle verified off and on, set primary, remove."""
        added = client.post(reverse(f"hub_admin_{who}_email_add", args=[pk]), {"email": f"new-{pk}@example.com"})
        names = [
            f"hub_admin_{who}_email_{action}"
            for action in ("toggle_verified", "toggle_verified", "set_primary", "remove")
        ]
        return [added, *(client.post(reverse(name, args=[pk, alias.pk])) for name in names)]

    def _emails(user: Any) -> list[Any]:
        return list(EmailAddress.objects.filter(user=user).order_by("pk").values("email", "verified", "primary"))

    @pytest.mark.parametrize("data", [{"password": PASSWORD}, {"action": "off"}])
    def it_never_changes_a_password_sign_in(agent: Client, admin: Any, member_account: Any, data: dict[str, str]):
        for user in (admin, member_account):
            _address_of(user)
            before = User.objects.get(pk=user.pk).password

            response = agent.post(reverse("hub_admin_member_password_sign_in", args=[user.member.pk]), data)

            assert response.status_code == 403
            assert User.objects.get(pk=user.pk).password == before
            assert not Member.objects.get(user=user).may_sign_in_with_password

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    @pytest.mark.parametrize("name", ["hub_own_password", "hub_own_password_remove", "hub_account_delete"])
    def it_never_writes_to_its_own_password_or_deletes_the_account(agent: Client, admin: Any, name: str, method: str):
        with patch("hub.own_password.did_recently_reauthenticate", return_value=True):
            response = getattr(agent, method)(reverse(name))

        assert response.status_code == 403
        assert "by a person" in response.json()["errors"]["__all__"][0] or "by its owner" in response.content.decode()
        assert User.objects.get(pk=admin.pk).is_active

    @pytest.mark.parametrize("status", [Member.Status.ACTIVE, Member.Status.INVITED])
    def it_never_changes_an_admins_emails(agent: Client, status: str):
        target = _account(status=status)
        alias = _address_of(target)
        before = _emails(target)

        responses = _change_emails(agent, "member", target.member.pk, alias)
        responses += _change_emails(agent, "user", target.pk, alias)

        assert [response.status_code for response in responses] == [403] * 10
        assert _emails(target) == before

    def it_refuses_an_invited_admin_who_has_no_account_yet(agent: Client):
        invited = MemberFactory(fog_role=Member.FogRole.ADMIN, status=Member.Status.INVITED)

        response = agent.post(reverse("hub_admin_member_email_add", args=[invited.pk]), {"email": "x@example.com"})

        assert response.status_code == 403

    def it_never_changes_a_superusers_emails(agent: Client, member_account: Any):
        alone = acting_admin(with_member=False)
        User.objects.filter(pk__in=[alone.pk, member_account.pk]).update(is_superuser=True)
        alias = _address_of(alone)
        before = _emails(alone)

        responses = _change_emails(agent, "user", alone.pk, alias)
        responses += _change_emails(agent, "member", member_account.member.pk, _address_of(member_account))

        assert [response.status_code for response in responses] == [403] * 10
        assert _emails(alone) == before

    def it_still_changes_an_ordinary_accounts_emails(agent: Client, member_account: Any):
        visitor = acting_admin(with_member=False)

        responses = _change_emails(agent, "member", member_account.member.pk, _address_of(member_account))
        responses += _change_emails(agent, "user", visitor.pk, _address_of(visitor))

        assert [response.json()["ok"] for response in responses] == [True] * 10
        assert EmailAddress.objects.filter(email=f"new-{member_account.member.pk}@example.com").exists()

    #: Routes named for an email or a password that can change neither. Read the view before adding one here.
    HARMLESS = {
        "classes:stop_past_student_emails",
        "classes:teach_class_emails",
        "classes:teach_registrations_email",
        "classes:admin_class_emails",
        "polls:email_poll",
        "polls:email_poll_link",
        "polls:email_poll_address_link",
        "hub_email_members_release",
        "hub_guild_emails_save",
        "hub_guild_welcome_test",
        "hub_guild_welcome_preview",
        "hub_guild_mailing_list_unsubscribe",
        "hub_email_stop",
        "hub_notification_email_set",
        "hub_admin_notification_visual",
    }

    def it_sorts_every_password_and_email_route():
        """A new one fails here until someone decides: refuse it in ``core.portal_token``, or list it as harmless."""
        found = {
            name or address
            for address, name in _routes(get_resolver().url_patterns)
            if re.search("password|email", f"{address} {name}", re.IGNORECASE)
            and not f"/{address}".startswith((*REFUSED_AREAS, "/api/"))
        }
        refused = {name for name in {*REFUSED_WRITES, *ADMIN_EMAIL_WRITES} if re.search("password|email", name)}

        assert found - refused - HARMLESS == set()
        assert (refused | HARMLESS) - found == set()


def _routes(patterns: Any, address: str = "", namespace: str = "") -> Iterator[tuple[str, str]]:
    for pattern in patterns:
        full = address + str(pattern.pattern).removeprefix("^")
        if isinstance(pattern, URLResolver):
            inner = f"{namespace}{pattern.namespace}:" if pattern.namespace else namespace
            yield from _routes(pattern.url_patterns, full, inner)
        else:
            yield full, namespace + pattern.name if pattern.name else ""


def describe_what_a_real_view_said():
    def it_never_calls_a_refused_eventbrite_refund_done(agent: Client):
        registration = RegistrationFactory(amount_paid_cents=5000)
        refused = EventbriteRefundRefusedError("Eventbrite refused the refund.")

        def valid(form: PaymentRefundForm) -> bool:
            form.cleaned_data = {"reason": "Sick"}
            return True

        with (
            patch.object(Registration, "is_eventbrite", True),
            patch.object(PaymentRefundForm, "is_valid", valid),
            patch("classes.eventbrite_orders.refund_registration", side_effect=refused),
        ):
            response = agent.post(reverse("classes:admin_registration_refund", args=[registration.pk]))

        assert response.status_code == 200
        assert response.json()["ok"] is None
        assert "Eventbrite refused the refund." in response.json()["page"]["text"]

    def it_does_not_know_after_an_info_message(agent: Client):
        with patch("core.features.is_on", return_value=False):
            response = agent.post(reverse("billing_admin_add_entry"), {"amount": "5.00"})

        assert response.status_code == 200
        assert response.json()["ok"] is None
        assert response.json()["messages"][0]["level"] == "info"

    def it_does_not_know_after_an_info_toast(agent: Client, admin: Any):
        page = WikiPageFactory()
        WikiReport.file(page=page, reporter=admin.member, reason="The photo is out of date")

        response = agent.post(reverse("hub_wiki_report", args=[page.slug]), {"reason": "The photo is out of date"})

        assert response.json()["ok"] is None
        assert response.json()["messages"][0]["level"] == "info"

    def it_does_not_know_after_a_warning_that_nothing_was_done(agent: Client):
        response = agent.post(reverse("hub_admin_voting_snapshot_take"), {"title": "January"})

        assert response.status_code == 200
        assert response.json()["ok"] is None
        assert response.json()["messages"][0]["level"] == "warning"

    def it_does_not_know_after_a_warning_on_a_change_that_was_made(agent: Client):
        user = _account(role=Member.FogRole.MEMBER)
        EmailAddress.objects.filter(user=user).delete()
        email = EmailAddress.objects.create(user=user, email="only@example.com", verified=True, primary=True)

        response = agent.post(reverse("hub_admin_member_email_toggle_verified", args=[user.member.pk, email.pk]))

        assert response.json()["ok"] is None
        assert "now un-verified" in response.json()["messages"][0]["text"]
        assert not EmailAddress.objects.get(pk=email.pk).verified

    def it_does_not_know_after_a_redirect_without_a_word(agent: Client):
        no_account = MemberFactory()

        response = agent.post(reverse("hub_admin_member_email_add", args=[no_account.pk]), {"email": "x@example.com"})

        assert response.status_code == 200
        assert response.json()["ok"] is None
        assert response.json()["redirect"] == reverse("hub_admin_member_edit", args=[no_account.pk])


def describe_the_agreement():
    @pytest.mark.parametrize("headers", [{}, {"hx-request": "true"}])
    def it_is_a_403_that_names_it(agent: Client, headers: dict[str, str]):
        config = SiteConfiguration.load()
        config.member_agreement_required = True
        config.member_agreement_url = "https://example.com/agreement"
        config.save()

        response = agent.get("/settings/", headers=headers)

        assert response.status_code == 403
        assert response.json()["ok"] is False
        assert "Member Agreement" in response.json()["errors"]["__all__"][0]


def describe_the_log():
    def it_writes_one_row_for_a_call_without_its_query_or_values(agent: Client, admin: Any, guild: Guild):
        agent.post(
            f"{reverse('hub_guild_staff_add', args=[guild.pk])}?note=private-note",
            {"member": "", "custom_title": "private-title"},
        )

        call = PortalTokenCall.objects.get()
        assert (call.user, call.method, call.status) == (admin, "POST", 400)
        assert call.view_name == "hub_guild_staff_add"
        assert call.path == reverse("hub_guild_staff_add", args=[guild.pk])
        stored = str(PortalTokenCall.objects.values().get())
        assert "private" not in stored
        assert Token.objects.get(user=admin).key not in stored
        assert str(call).startswith(f"POST {call.path} @ ")

    def it_stores_a_path_that_is_a_credential_as_token(agent: Client):
        agent.get("/classes/my/Ab3_defghijklmnopqrstuvw/")

        assert PortalTokenCall.objects.get().path == "/classes/my/[token]/"

    def it_names_the_view_the_tours_host_really_serves(agent: Client):
        agent.get("/", headers={"host": TOURS})

        assert PortalTokenCall.objects.get().view_name == "tours_public:book"

    def it_logs_a_refused_call_by_a_known_account(admin: Any):
        other = _account()

        _client(other).post("/settings/")

        call = PortalTokenCall.objects.get()
        assert (call.user, call.status, call.view_name) == (other, 403, "hub_user_settings")

    def it_keeps_the_row_and_the_error_log_when_the_view_raises(
        agent: Client, guild: Guild, caplog: pytest.LogCaptureFixture
    ):
        agent.raise_request_exception = False
        django_log = logging.getLogger("django.request")
        django_log.addHandler(caplog.handler)
        try:
            with patch.object(Guild, "add_staff", side_effect=RuntimeError("boom")):
                response = _add_staff(agent, guild, MemberFactory().pk)
        finally:
            django_log.removeHandler(caplog.handler)

        assert response.status_code == 500
        assert response.json()["ok"] is False
        assert "boom" not in response.content.decode()
        assert PortalTokenCall.objects.get().status == 500
        assert any(record.exc_info for record in caplog.records if record.name == "django.request")

    def it_is_there_before_the_view_runs(agent: Client, guild: Guild):
        def killed(*args: Any, **kwargs: Any) -> None:
            assert PortalTokenCall.objects.get().status is None
            raise SystemExit

        with patch.object(Guild, "add_staff", side_effect=killed), pytest.raises(SystemExit):
            _add_staff(agent, guild, MemberFactory().pk)

        assert PortalTokenCall.objects.get().status is None

    def it_runs_nothing_when_the_row_cannot_be_written(agent: Client, guild: Guild):
        with patch.object(PortalTokenCall.objects, "create", side_effect=DatabaseError):
            response = _add_staff(agent, guild, MemberFactory().pk)

        assert response.status_code == 503
        assert not GuildStaffMembership.objects.exists()

    def it_still_refuses_when_the_row_cannot_be_written(admin: Any):
        with patch.object(PortalTokenCall.objects, "create", side_effect=DatabaseError):
            assert _client(_account()).get("/settings/").status_code == 403

    def it_tells_the_truth_when_the_status_cannot_be_added(agent: Client, guild: Guild):
        with patch.object(PortalTokenCall, "finish", side_effect=DatabaseError):
            response = _add_staff(agent, guild, MemberFactory().pk)

        assert response.json()["ok"] is True
        assert PortalTokenCall.objects.get().status is None

    def it_is_read_only_in_django_admin(agent: Client):
        agent.get("/settings/")
        call = PortalTokenCall.objects.get()
        superuser = User.objects.create_superuser("log-reader", "log-reader@example.com", "pw")
        browser = Client()
        browser.force_login(superuser)

        assert browser.get(reverse("admin:core_portaltokencall_changelist")).status_code == 200
        address = reverse("admin:core_portaltokencall_change", args=[call.pk])
        assert browser.get(address).status_code == 200
        assert browser.post(address, {"method": "PUT"}).status_code == 403
        assert browser.get(reverse("admin:core_portaltokencall_add")).status_code == 403
        assert browser.post(reverse("admin:core_portaltokencall_delete", args=[call.pk])).status_code == 403


def describe_the_key():
    def it_is_off_the_request_before_the_view(agent: Client, admin: Any):
        seen: dict[str, Any] = {}

        def spy(request: HttpRequest) -> HttpResponse:
            seen["meta"] = str(request.META)
            seen["headers"] = dict(request.headers)
            return HttpResponse("fine")

        with patch("hub.view_as.ViewAsMiddleware.__call__", lambda self, request: spy(request)):
            agent.get("/settings/")

        assert Token.objects.get(user=admin).key not in seen["meta"]
        assert "Authorization" not in seen["headers"]

    def it_stays_out_of_the_log_when_it_cannot_be_checked(agent: Client, admin: Any, caplog: pytest.LogCaptureFixture):
        key = Token.objects.get(user=admin).key
        with patch("core.portal_token.get_user_model", side_effect=DatabaseError(f"params: {key}")):
            response = agent.get("/settings/")

        assert response.status_code == 503
        assert "DatabaseError" in caplog.text
        assert key not in caplog.text + response.content.decode()
        assert all(record.exc_info is None for record in caplog.records if record.name == "core.portal_token")


def describe_the_rest_api():
    def it_answers_as_before_for_an_account_not_on_the_list(settings: Any):
        settings.PORTAL_TOKEN_USER_IDS = frozenset()

        response = _client(_account()).get("/api/v1/members/")

        assert response.status_code == 200
        assert set(response.json()) >= {"count", "results"}
        assert not PortalTokenCall.objects.exists()

    def it_keeps_drfs_own_refusals(admin: Any):
        response = Client(headers={"authorization": "Token " + "0" * 40}).get("/api/v1/members/")

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid token."}


def describe_a_wrong_address():
    def it_sends_the_right_address_when_no_view_ran(agent: Client):
        response = agent.post("/settings?tab=profile")

        assert response.status_code == 404
        assert response.json()["redirect"] == "/settings/?tab=profile"
        assert response.json()["ok"] is False
