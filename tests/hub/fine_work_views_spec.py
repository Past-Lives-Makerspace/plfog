"""BDD specs for work instead of paying a fine, on its page and on the violation register (#1676, part 4)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing import fines
from billing.models import Fine
from membership.models import Member
from tests.billing.fine_work_spec import _work_pk
from tests.hub.fine_views_spec import _as, _executor, _officer, _person, _preview_as, _said
from tests.hub.violation_register_spec import _admin, _row, _sent
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db


def _invoiced(**fields: Any) -> Fine:
    fine = _sent(**fields)
    Fine.objects.filter(pk=fine.pk).update(contest_deadline=fine.sent_at - timedelta(minutes=1))
    assert fines.invoice(fine) == "sent"
    mail.outbox.clear()
    return Fine.objects.get(pk=fine.pk)


def _agreed(**fields: Any) -> dict[str, Any]:
    due = timezone.localdate() + timedelta(days=10)
    return {"kind": "repair", "scope": "all", "due_on": due.isoformat(), "note": "Resurface the bench.", **fields}


def _url(fine: Fine, move: str = "") -> str:
    return reverse(f"hub_fine{move}", args=[fine.pk])


def _mark_url(fine: Fine) -> str:
    return reverse("hub_fine_mark_work", args=[fine.pk, _work_pk(fine)])


def _held(*, guild: Any = None, **fields: Any) -> Fine:
    fine = _invoiced(guild=guild)
    _as(fine.source_of_authority).post(_url(fine, "_hold"), _agreed(**fields))
    mail.outbox.clear()
    fine.refresh_from_db()
    assert fine.is_held
    return fine


def _page(member: Member, fine: Fine) -> str:
    return _as(member).get(_url(fine)).content.decode()


def describe_approving_work():
    def it_holds_the_fine_and_says_who_was_emailed():
        fine = _invoiced()
        client = _as(fine.source_of_authority)
        assert "data-fine-hold>" in client.get(_url(fine)).content.decode()
        response = client.post(_url(fine, "_hold"), _agreed(kind="other", scope="part", covers="5.50"))
        assert response.url == _url(fine)
        assert _said(response) == "This fine is on hold. We emailed Finn Fined."
        work = Fine.objects.get(pk=fine.pk).recompense
        assert (work.kind, str(work.covers), work.note) == ("other", "5.50", "Resurface the bench.")
        assert work.approved_by == fine.source_of_authority

    def it_ignores_an_amount_typed_before_all_of_it_was_picked():
        assert _held(scope="all", covers="nonsense").recompense.covers is None

    @pytest.mark.parametrize(
        ("typed", "field", "says"),
        [
            ({"kind": ""}, "kind", "required"),
            ({"scope": ""}, "scope", "required"),
            ({"note": ""}, "note", "required"),
            ({"note": "x" * 501}, "note", "500"),
            ({"scope": "part"}, "covers", "Say how much"),
            ({"scope": "part", "covers": "20"}, "covers", "That is all of it"),
            ({"scope": "part", "covers": "x"}, "covers", "Enter a number"),
            ({"due_on": "2020-01-01"}, "due_on", "today or a later day"),
        ],
    )
    def it_comes_back_open_with_what_was_typed(typed, field, says):
        fine = _invoiced()
        response = _as(fine.source_of_authority).post(_url(fine, "_hold"), _agreed(**typed))
        assert response.status_code == 200
        assert says in " ".join(response.context["hold_form"].errors[field])
        assert b"data-fine-hold-refused" in response.content
        assert not Fine.objects.get(pk=fine.pk).is_held

    def it_is_refused_to_everyone_but_the_source_of_authority():
        guild = GuildFactory()
        fine = _invoiced(guild=guild)
        others = [_person("Ada Admin", admin=True), _officer(guild, "secretary"), _executor(), fine.member]
        for person in others:
            assert "data-fine-hold>" not in _page(person, fine)
            assert _as(person).post(_url(fine, "_hold"), _agreed()).status_code == 403
            assert _as(person).post(_mark_url(fine), {"outcome": "done"}).status_code == 403
        stranger = _as(_person("Sid Stranger"))
        assert stranger.post(_url(fine, "_hold"), _agreed()).status_code == 404
        assert _as(fine.source_of_authority).get(_url(fine, "_hold")).status_code == 405
        assert not Fine.objects.get(pk=fine.pk).is_held

    def it_falls_to_an_admin_in_effect_when_that_person_has_left():
        admin, fine = _person("Ada Admin", admin=True), _invoiced()
        Member.objects.filter(pk=fine.source_of_authority_id).update(status=Member.Status.FORMER)
        client = _as(admin)
        _preview_as(client, "member")
        assert client.post(_url(fine, "_hold"), _agreed()).status_code == 404
        assert _as(admin).post(_url(fine, "_hold"), _agreed()).status_code == 302
        assert Fine.objects.get(pk=fine.pk).is_held

    def it_never_falls_to_an_admin_previewing_as_a_member():
        guild = GuildFactory()
        admin = _person("Ada Admin", admin=True)
        GuildStaffMembershipFactory(guild=guild, member=admin, role="secretary")  # so the preview still sees the fine
        fine = _held(guild=guild)
        Member.objects.filter(pk=fine.source_of_authority_id).update(status=Member.Status.FORMER)
        client = _as(admin)
        assert "data-fine-work-done" in client.get(_url(fine)).content.decode()
        _preview_as(client, "member")
        page = client.get(_url(fine))
        assert page.status_code == 200 and b"data-fine-work-done" not in page.content
        assert client.post(_mark_url(fine), {"outcome": "done"}).status_code == 403
        assert client.post(_url(fine, "_hold"), _agreed()).status_code == 403

    def it_says_why_it_cannot_be_held_now():
        fine = _held()
        client = _as(fine.source_of_authority)
        assert _said(client.post(_url(fine, "_hold"), _agreed())) == "This fine is already on hold for work."
        other = _invoiced()
        with patch("billing.fines.hold", side_effect=fines.FineError("Stripe said no.")):
            response = _as(other.source_of_authority).post(_url(other, "_hold"), _agreed())
        assert _said(response) == "Stripe said no."


def describe_the_page_while_it_is_held():
    def it_tells_the_member_what_to_do_and_offers_no_pay_button():
        fine = _held(scope="part", covers="5")
        page = _page(fine.member, fine)
        assert "On hold for repair" in page and "Resurface the bench." in page
        assert "$5.00 comes off your fine and you owe the rest." in page
        for hidden in ("data-fine-pay", "data-fine-work-done", "data-fine-damage", "email you an invoice"):
            assert hidden not in page
        assert "on hold" in _said(_as(fine.member).post(_url(fine, "_pay")))

    def it_offers_its_source_of_authority_both_marks_and_a_fine_for_new_damage():
        fine = _held()
        page = _page(fine.source_of_authority, fine)
        assert "data-fine-work-done" in page and "data-fine-work-refused" in page
        form = f"{reverse('hub_fine_new')}?member={fine.member_id}&guild={fine.guild_id}"
        assert form.replace("&", "&amp;") in page
        opened = _as(fine.source_of_authority).get(form).context["form"]
        assert (opened["member"].value(), opened["guild"].value()) == (fine.member_id, str(fine.guild_id))

    def it_offers_no_new_fine_for_somebody_no_longer_active():
        fine = _held()
        Member.objects.filter(pk=fine.member_id).update(status=Member.Status.FORMER)
        assert "data-fine-damage" not in _page(fine.source_of_authority, fine)

    def it_cannot_be_marked_while_contested():
        fine = _sent()
        client = _as(fine.source_of_authority)
        client.post(_url(fine, "_hold"), _agreed())
        page = _page(fine.member, fine)
        assert "data-fine-contest>" in page and "If you don't" not in page
        _as(fine.member).post(_url(fine, "_contest"), {"text": "Not me."})
        assert "data-fine-work-done" not in _page(fine.source_of_authority, fine)
        assert "waits for a decision" in _said(client.post(_mark_url(fine), {"outcome": "done"}))


def describe_marking_it():
    def it_settles_the_fine_when_the_work_is_done():
        fine = _held()
        response = _as(fine.source_of_authority).post(_mark_url(fine), {"outcome": "done"})
        assert _said(response) == "Marked. We emailed Finn Fined."
        assert "The work you agreed on is done. You owe nothing." in _page(fine.member, fine)
        staff = _page(fine.source_of_authority, fine)
        assert "The work was marked done by Olive Officer" in staff
        assert "The work settled it, so nothing is owed and nobody is paid." in staff
        assert "data-fine-decide" not in staff and "data-fine-hold>" not in staff

    def it_owes_it_in_full_when_the_work_is_not_good_enough():
        fine = _held()
        client = _as(fine.source_of_authority)
        with patch("billing.fines._email_member", return_value=False):
            response = client.post(_mark_url(fine), {"outcome": "not_accepted"})
        assert "The invoice did not go out. We try again every hour." in _said(response)
        assert "marked not good enough by Olive Officer" in _page(fine.source_of_authority, fine)
        assert fines.send_due_invoices().sent == 1
        page = _page(fine.member, fine)
        assert "not good enough. You owe $20.00." in page and "data-fine-pay" in page

    def it_strikes_the_old_amount_once_part_of_it_came_off():
        fine = _held(scope="part", covers="5")
        _as(fine.source_of_authority).post(_mark_url(fine), {"outcome": "done"})
        page = _page(fine.member, fine)
        assert "$15.00" in page and "$20.00</s>" in page and "Pay $15.00" in page

    def it_refuses_a_page_left_open_on_earlier_work():
        fine = _held()
        client, stale = _as(fine.source_of_authority), _mark_url(fine)
        client.post(stale, {"outcome": "not_accepted"})
        client.post(_url(fine, "_hold"), _agreed(kind="other"))
        assert "Other work was agreed on since" in _said(client.post(stale, {"outcome": "done"}))
        assert Fine.objects.get(pk=fine.pk).is_held

    def it_says_nothing_of_a_contest_deadline_once_worked_off_inside_the_48_hours():
        fine = _sent()
        client = _as(fine.source_of_authority)
        client.post(_url(fine, "_hold"), _agreed())
        client.post(_mark_url(fine), {"outcome": "done"})
        for viewer in (fine.member, fine.source_of_authority):
            page = _page(viewer, fine)
            assert "It was not contested by" not in page and "data-fine-work=" in page

    def it_confirms_that_nothing_is_owed_when_a_reduction_left_no_more_than_the_work_covers():
        fine = _held(scope="part", covers="10")
        assert "$10.00 comes off the fine and the rest is owed." in _page(fine.source_of_authority, fine)
        fines.decide(fine, by=_executor(), decision="reduce", note="Less.", amount=Decimal(10))
        page = _page(fine.source_of_authority, fine)
        assert "They owe nothing on this fine" in page and "the rest is owed" not in page

    def it_refuses_an_outcome_it_does_not_know():
        fine = _held()
        assert _as(fine.source_of_authority).post(_mark_url(fine), {"outcome": "maybe"}).status_code == 400

    def it_keeps_what_was_agreed_on_a_fine_voided_meanwhile():
        executor, fine = _executor(), _held()
        fines.decide(fine, by=executor, decision="void", note="No.")
        page = _page(fine.source_of_authority, fine)
        assert "It was on hold for repair." in page and "data-fine-work-done" not in page


def describe_the_return_from_stripe():
    def it_says_the_money_goes_back_when_the_work_had_settled_it():
        fine = _held()
        fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=True)
        with patch("billing.fines.reconcile", return_value=True):
            response = _as(fine.member).get(reverse("hub_fine_return", args=[fine.pk]))
        assert "had already settled it, so you get that money back" in _said(response)


def describe_the_violation_register():
    def it_says_where_each_one_stands():
        client = _admin()
        held, done, late, upheld = _held(), _held(), _invoiced(), _held()
        fines.mark_work(done, by=done.source_of_authority, work_pk=_work_pk(done), done=True)
        Fine.objects.filter(pk=late.pk).update(invoiced_at=timezone.now() - timedelta(days=30))
        assert "On hold for repair" in _row(client, held)
        assert "Settled by repair" in _row(client, done)
        assert "Unpaid over 30 days" in _row(client, late)
        fines.decide(upheld, by=_executor(), decision="reduce", note="Less.", amount=Decimal(5))
        assert "$5.00 was $20.00" in _row(client, upheld)
        assert "On hold for repair Reduced" in _row(client, upheld)

    def it_reads_the_work_in_one_query_however_long_it_is():
        client, url = _admin(), reverse("hub_violation_register")

        def _queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                assert client.get(url).status_code == 200
            return len(captured)

        _held()
        _queries()  # the first load fills caches of its own
        before = _queries()
        for _ in range(3):
            _held()
        assert _queries() == before
