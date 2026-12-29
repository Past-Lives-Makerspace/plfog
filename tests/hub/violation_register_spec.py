"""BDD specs for the violation register (#1676, part 3): every fine sent, its 6 month window, and who may open it."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing import fines
from billing.models import Fine
from membership.models import GuildStaffMembership, LeadershipListing, Member
from tests.hub.fine_views_spec import _as, _draft, _executor, _officer, _person, _preview_as
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

REGISTER = reverse("hub_violation_register")
SIX_MONTHS = f"{REGISTER}?period=6-months"
TOOLS = reverse("hub_admin_tools")


def _sent(at: datetime | None = None, *, guild: Any = None, **fields: Any) -> Fine:
    guild = guild or GuildFactory()
    fine = _draft(fields.pop("officer", None) or _officer(guild), guild, **fields)
    if at is None:
        return fines.submit(fine)
    with patch("django.utils.timezone.now", return_value=at):
        return fines.submit(fine)


def _admin() -> Client:
    return _as(_person("Ada Admin", admin=True))


def _listed(client: Client, url: str = REGISTER) -> list[int]:
    return [fine.pk for fine in client.get(url).context["page"]]


def _row(client: Client, fine: Fine) -> str:
    """The fine's row, its tags gone."""
    from django.utils.html import strip_tags

    row = client.get(REGISTER).content.decode().split(f'data-violation="{fine.pk}"')[1].split("</tr>")[0]
    return " ".join(strip_tags(f"<tr {row}").split())


def describe_who_may_open_it():
    def it_opens_for_an_admin_and_the_guild_executor():
        for client in (_admin(), _as(_executor())):
            response = client.get(REGISTER)
            assert response.status_code == 200
            assert "no-store" in response["Cache-Control"]

    @pytest.mark.parametrize("role", GuildStaffMembership.Role.values)
    def it_refuses_every_officer(role):
        guild = GuildFactory()
        fine = _sent(guild=guild)
        response = _as(_officer(guild, role)).get(REGISTER)
        assert response.status_code == 403
        assert fine.member.full_legal_name not in response.content.decode()

    def it_refuses_a_guild_lead_the_fined_member_and_everyone_named_on_the_fine():
        lead = _person("Lead Er")
        fine = _sent(guild=GuildFactory(guild_lead=lead), labor_payee=_person("Wendy Worker"))
        for member in (lead, fine.member, fine.issued_by, fine.labor_payee, _person("Any Member")):
            assert _as(member).get(REGISTER).status_code == 403

    def it_asks_a_signed_out_visitor_to_sign_in():
        response = Client().get(REGISTER)
        assert response.status_code == 302 and "login" in response["Location"]

    def it_refuses_an_admin_previewing_as_a_member():
        client = _admin()
        _preview_as(client, "member")
        assert client.get(REGISTER).status_code == 403

    def it_closes_for_someone_who_no_longer_holds_the_title():
        former = _executor()
        LeadershipListing.objects.filter(member=former).update(is_listed=False)
        assert _as(former).get(REGISTER).status_code == 403

    def it_answers_no_post():
        assert _admin().post(REGISTER).status_code == 405


def describe_a_row():
    def it_shows_who_issued_it_on_whose_authority_the_member_guild_tier_amount_and_outcome():
        guild = GuildFactory(name="Wood Shop")
        authority = _officer(guild, GuildStaffMembership.Role.SECRETARY)
        Member.objects.filter(pk=authority.pk).update(full_legal_name="Sol Authority")
        fine = _sent(datetime(2026, 12, 28, 20, tzinfo=dt_timezone.utc), guild=guild, source_of_authority=authority)
        assert _row(_admin(), fine).startswith(
            "Finn Fined Wood Shop Tier 1: Nuisance $20.00 Sent Olive Officer Sol Authority Dec 28, 2026"
        )

    def it_opens_the_fine_from_its_menu_for_the_executor_too():
        fine = _sent()
        client = _as(_executor())
        page = client.get(REGISTER).content.decode()
        url = reverse("hub_fine", args=[fine.pk])
        assert f'<a href="{url}" class="pl-row-menu__item" role="menuitem">View Fine</a>' in page
        assert "Actions for Finn Fined&#x27;s fine" in page or "Actions for Finn Fined's fine" in page
        assert client.get(url).status_code == 200

    def it_says_what_became_of_each_one():
        executor = _executor()

        def _decided(decision: str, amount: Decimal | None = None) -> Fine:
            fine = fines.contest(_sent(), text="Not me.")
            return fines.decide(fine, by=executor, decision=decision, note="Why.", amount=amount)

        client = _admin()
        contested, cancelled, plain = fines.contest(_sent(), text="Not me."), _sent(), _sent()
        fines.cancel(cancelled, by=cancelled.issued_by)
        upheld, reduced, voided = _decided("uphold"), _decided("reduce", Decimal(5)), _decided("void")
        assert "$20.00 Contested " in _row(client, contested)
        assert "$20.00 Cancelled " in _row(client, cancelled)
        assert "$20.00 Sent " in _row(client, plain)
        assert "$20.00 Unpaid Upheld " in _row(client, upheld)
        assert "$5.00 was $20.00 Unpaid Reduced " in _row(client, reduced)
        assert "$20.00 Voided " in _row(client, voided)
        fines.mark_paid(upheld, payment_intent="pi_1", session_id="cs_1", amount_total=2000)
        assert "$20.00 Paid Upheld " in _row(client, upheld)

    def it_names_no_guild_when_none_was_involved():
        admin = _person("Ada Admin", admin=True)
        fine = fines.submit(_draft(admin, None))
        assert "No guild space involved" in _row(_as(admin), fine)


def describe_what_is_listed():
    def it_leaves_out_a_draft_and_one_waiting_for_approval():
        guild = GuildFactory()
        writer = _officer(guild)
        _draft(writer, guild)
        waiting = fines.submit(_draft(writer, guild, tier=Fine.Tier.LABOR, labor_hours=Decimal(1), labor_payee=writer))
        assert waiting.status == "awaiting_approval"
        client = _admin()
        assert _listed(client) == []
        assert "No fines yet." in client.get(REGISTER).content.decode()
        assert "No fines in the last 6 months." in client.get(SIX_MONTHS).content.decode()

    def it_never_shows_an_admin_a_fine_of_their_own_that_was_not_sent():
        admin, guild = _person("Ada Admin", admin=True), GuildFactory()
        _draft(_officer(guild), guild, member=admin)
        assert _listed(_as(admin)) == []

    def it_lists_the_newest_first_and_all_of_them_until_narrowed():
        now = datetime(2026, 12, 28, 20, tzinfo=dt_timezone.utc)
        start = datetime(2026, 6, 28, 20, tzinfo=dt_timezone.utc)
        old = _sent(start - timedelta(microseconds=1))
        on_the_edge, recent = _sent(start), _sent(now - timedelta(days=1))
        client = _admin()
        with patch("django.utils.timezone.now", return_value=now):
            assert _listed(client) == [recent.pk, on_the_edge.pk, old.pk]
            assert _listed(client, SIX_MONTHS) == [recent.pk, on_the_edge.pk]
            assert _listed(client, f"{REGISTER}?period=nonsense") == [recent.pk, on_the_edge.pk, old.pk]
            page = client.get(SIX_MONTHS).content.decode()
        chips = page.split('aria-label="Which fines"')[1].split("</div>")[0]
        assert chips.count('aria-current="true"') == 1 and 'aria-current="true">Last 6 Months</a>' in chips

    def it_keeps_the_filter_from_page_to_page():
        for _ in range(3):
            _sent()
        client = _admin()
        with patch("hub.fine_views.REGISTER_PAGE_SIZE", 2):
            first = client.get(SIX_MONTHS)
            assert len(first.context["page"]) == 2
            assert "?page=2&period=6-months" in first.content.decode()
            assert len(_listed(client, f"{SIX_MONTHS}&page=2")) == 1

    def it_reads_the_same_number_of_queries_for_any_number_of_fines():
        client = _admin()

        def _count() -> int:
            with CaptureQueriesContext(connection) as queries:
                client.get(REGISTER)
            return len(queries)

        _sent()
        _count()
        one = _count()
        for _ in range(3):
            _sent()
        assert _count() == one


def describe_finding_it():
    def it_is_a_card_on_admin_tools_for_an_admin_and_the_guild_executor():
        for client in (_admin(), _as(_executor())):
            page = client.get(TOOLS)
            assert page.status_code == 200
            assert f'href="{REGISTER}" data-tool-violations' in page.content.decode()

    def it_gives_the_executor_that_card_alone_and_the_way_to_it():
        page = _as(_executor()).get(TOOLS)
        shown = {name: cards for name, cards in page.context["tool_sections"].items() if cards}
        assert [card.title for card in shown.pop("admin")] == ["Violation Register"] and not shown
        assert page.context["tools_page_title"] == "Admin Tools"

    def it_adds_the_card_for_an_executor_who_also_leads_a_guild():
        executor = _executor()
        GuildFactory(guild_lead=executor)
        sections = _as(executor).get(TOOLS).context["tool_sections"]
        assert [card.title for card in sections["admin"]] == ["Violation Register"] and "guild" in sections

    def it_is_no_card_for_an_officer():
        page = _as(_officer(GuildFactory())).get(TOOLS)
        assert page.status_code == 200 and "data-tool-violations" not in page.content.decode()

    def it_is_found_by_searching_for_fines():
        found = _as(_executor()).get(reverse("hub_search_index")).content.decode()
        assert "Violation Register" in found
