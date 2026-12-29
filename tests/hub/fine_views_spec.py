"""BDD specs for the fines pages (#1676, part 1): who may write, see, approve, contest and decide one, and the form."""

from __future__ import annotations

from copy import copy
import io
import re
from datetime import timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib import messages as django_messages
from django.contrib.auth.models import User
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver, reverse
from django.utils import timezone
from PIL import Image

from billing import fines
from billing.models import Fine
from hub.fine_forms import FineForm
from membership.models import Guild, GuildStaffMembership, Member
from tests.billing.factories import FineFactory
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    LeadershipListingFactory,
    LeadershipRoleFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

Role = GuildStaffMembership.Role
NEW = reverse("hub_fine_new")
_numbers = count()


def _person(name: str, *, admin: bool = False, listed: bool = True) -> Member:
    MembershipPlanFactory()
    username = f"{name.lower().replace(' ', '')}{next(_numbers)}"
    member = User.objects.create_user(username=username, email=f"{username}@example.com").member
    member.full_legal_name = name
    member.status = Member.Status.ACTIVE
    member.fog_role = Member.FogRole.ADMIN if admin else Member.FogRole.MEMBER
    member.show_in_directory = listed
    member.save()
    return member


def _as(member: Member) -> Client:
    client = Client()
    client.force_login(member.user)
    return client


def _officer(guild: Guild, role: str = Role.TREASURER, **fields: Any) -> Member:
    member = _person("Olive Officer")
    GuildStaffMembershipFactory(guild=guild, member=member, role=role, **fields)
    return member


def _executor() -> Member:
    member = _person("Casey Decider")
    LeadershipRoleFactory(listing=LeadershipListingFactory(member=member), title="guild executor")
    return member


def _draft(officer: Member, guild: Guild | None, *, member: Member | None = None, **fields: Any) -> Fine:
    fine = FineFactory.build(
        member=member or _person("Finn Fined"),
        guild=guild,
        issued_by=officer,
        source_of_authority=fields.pop("source_of_authority", officer),
        **fields,
    )
    return fines.save_draft(fine, nuisance_amount=Decimal(20) if fine.tier == 1 else None)


def _data(member: Member, guild: Guild | str, authority: Member, **fields: Any) -> dict[str, Any]:
    return {
        "form_key": str(uuid4()),
        "action": "send",
        "member": member.pk,
        "guild": guild if isinstance(guild, str) else guild.pk,
        "incident_date": timezone.localdate().isoformat(),
        "description": "Left the saw running.",
        "tier": "1",
        "nuisance_amount": "20",
        "source_of_authority": authority.pk,
        **fields,
    }


def _errors(response: Any) -> dict[str, list[str]]:
    assert response.status_code == 200
    return dict(response.context["form"].errors)


def _said(response: Any) -> str:
    return " ".join(str(message) for message in django_messages.get_messages(response.wsgi_request))


def _preview_as(client: Client, role: str) -> None:
    session = client.session
    session["view_as_role"] = role
    session.save()


def _photo(size: tuple[int, int] = (2400, 1200)) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    Image.new("RGB", size, "red").save(buffer, "JPEG", exif=exif)
    return SimpleUploadedFile("my-face.jpg", buffer.getvalue(), content_type="image/jpeg")


def describe_who_may_fine():
    def it_opens_for_the_lead_each_officer_role_and_admins():
        guild = GuildFactory()
        lead = _person("Lee Lead")
        guild.guild_lead = lead
        guild.save()
        people = [lead, _person("Ad Min", admin=True)]
        people += [_officer(guild, role) for role in (Role.CO_LEAD, Role.SECRETARY, Role.TREASURER)]
        for person in people:
            assert _as(person).get(NEW, {"guild": guild.pk}).status_code == 200

    def it_refuses_orientors_custom_titles_other_guilds_and_plain_members():
        guild, other = GuildFactory(), GuildFactory()
        for person in (
            _officer(guild, Role.ORIENTER),
            _officer(guild, "", custom_title="Studio Technician"),
            _officer(other),
            _person("Plain Member"),
        ):
            client = _as(person)
            assert client.get(NEW, {"guild": guild.pk}).status_code == 403
            target = _person("Tar Get")
            response = client.post(NEW, _data(target, guild, person))
            assert response.status_code == 403 or "guild" in _errors(response)
        assert not Fine.objects.exists()

    def it_refuses_an_orientor_who_is_an_officer_elsewhere_in_that_guild_only():
        mine, theirs = GuildFactory(), GuildFactory()
        officer = _officer(mine)
        GuildStaffMembershipFactory(guild=theirs, member=officer, role=Role.ORIENTER)
        page = _as(officer).get(NEW)
        assert page.context["form"].fields["guild"].choices == [(str(mine.pk), mine.name)]

    def it_follows_an_admins_preview():
        for role in ("member", "guest"):
            client = _as(_person("Ad Min", admin=True))
            _preview_as(client, role)
            assert client.get(NEW).status_code == 403

    def it_keeps_fines_with_no_guild_for_admins():
        guild, target, admin = GuildFactory(), _person("Tar Get"), _person("Ad Min", admin=True)
        officer = _officer(guild)
        assert _as(officer).get(NEW, {"guild": "none"}).status_code == 403
        assert "guild" in _errors(_as(officer).post(NEW, _data(target, "none", officer)))
        page = _as(admin).get(NEW, {"guild": "none", "member": target.pk})
        assert (page.context["form"]["guild"].value(), page.context["form"]["member"].value()) == ("none", target.pk)
        _as(admin).post(NEW, _data(target, "none", admin))
        fine = Fine.objects.get()
        assert (fine.guild, [split.recipient_type for split in fine.splits.all()]) == (None, ["admin"])

    def it_asks_a_visitor_to_sign_in():
        assert "/login" in Client().get(NEW)["Location"]

    def it_never_lets_an_officer_fine_themselves():
        guild = GuildFactory()
        officer = _officer(guild)
        authority = _officer(guild)
        assert "member" in _errors(_as(officer).post(NEW, _data(officer, guild, authority)))
        assert not Fine.objects.exists()

    @pytest.mark.parametrize("field", ["labor_payee", "parts_payee"])
    def it_pays_only_members_the_officer_can_act_on(field):
        guild, hidden = GuildFactory(), _person("Hid Den", listed=False)
        officer, target = _officer(guild), _person("Tar Get")
        payees = {"labor_payee": officer.pk, "parts_payee": officer.pk, field: hidden.pk}
        data = _data(target, guild, officer, tier="4", named_fine="sawstop", **payees)
        assert set(_errors(_as(officer).post(NEW, data))) == {field}
        GuildMembershipFactory(guild=guild, member=hidden)
        assert _as(officer).post(NEW, data).status_code == 302

    def it_reaches_only_members_the_officer_can_act_on():
        guild, hidden = GuildFactory(), _person("Hid Den", listed=False)
        officer = _officer(guild)
        client = _as(officer)
        assert client.get(NEW, {"member": hidden.pk}).status_code == 404
        assert client.get(NEW, {"member": officer.pk}).status_code == 404
        assert client.get(NEW, {"member": "x"}).status_code == 404
        assert "member" in _errors(client.post(NEW, _data(hidden, guild, officer)))
        GuildMembershipFactory(guild=guild, member=hidden)
        page = client.get(NEW, {"member": hidden.pk, "guild": guild.pk})
        assert (page.context["form"]["member"].value(), page.context["form"]["guild"].value()) == (
            hidden.pk,
            str(guild.pk),
        )


def describe_the_form():
    @pytest.fixture
    def shop():
        guild = GuildFactory()
        officer = _officer(guild)
        return guild, officer, _person("Tar Get"), _as(officer)

    def it_says_what_each_tier_costs(shop):
        page = shop[3].get(NEW).content.decode()
        hints = re.findall(r'pl-radio-option__hint">([^<]+)<', page)
        assert hints == list(FineForm.TIER_HINTS.values())

    def it_counts_a_line_break_in_the_description_once(shop):
        guild, officer, target, client = shop
        words = "\n".join(["x" * 99] * 20)
        client.post(NEW, _data(target, guild, officer, description=words.replace("\n", "\r\n")))
        assert Fine.objects.get().description == words

    def it_costs_the_same_queries_for_any_number_of_guilds():
        def _queries(guild_count: int) -> list[int]:
            officer = _person("Olive Officer")
            for _ in range(guild_count):
                GuildStaffMembershipFactory(guild=GuildFactory(), member=officer, role=Role.TREASURER)
            guild = officer.staffed_guilds.first()
            client, data = _as(officer), _data(_person("Tar Get"), guild, officer)
            counts = []
            for ask in (lambda: client.get(NEW), lambda: client.post(reverse("hub_fine_preview"), data)):
                ask()  # the first request of a session writes more
                with CaptureQueriesContext(connection) as queries:
                    ask()
                counts.append(len(queries))
            return counts

        assert _queries(2) == _queries(7)

    def it_sends_a_fine(shop):
        guild, officer, target, client = shop
        response = client.post(NEW, _data(target, guild, officer), follow=True)
        fine = Fine.objects.get()
        assert (fine.status, fine.issued_by, fine.source_of_authority) == ("sent", officer, officer)
        assert (fine.member, fine.guild, fine.amount) == (target, guild, 20)
        assert response.redirect_chain[-1][0] == reverse("hub_fine", args=[fine.pk])
        assert b"The notice was sent to" in response.content
        assert [email.to for email in mail.outbox] == [[target.user.email]]

    def it_makes_one_fine_when_posted_twice(shop):
        guild, officer, target, client = shop
        data = _data(target, guild, officer)
        first, second = client.post(NEW, data), client.post(NEW, data)
        assert first["Location"] == second["Location"]
        assert (Fine.objects.count(), len(mail.outbox)) == (1, 1)

    def it_makes_one_fine_when_two_posts_race(shop):
        guild, officer, target, client = shop
        save_draft = fines.save_draft

        def _the_other_post_saves_first(fine: Fine, **options: object) -> Fine:
            save_draft(copy(fine), **options)
            return save_draft(fine, **options)  # the database refuses the second row

        with patch("billing.fines.save_draft", side_effect=_the_other_post_saves_first):
            response = client.post(NEW, _data(target, guild, officer))
        assert response["Location"] == reverse("hub_fine", args=[Fine.objects.get().pk])
        assert not mail.outbox  # the post that made the fine is the one that sends it

    def it_does_not_hide_another_database_error(shop):
        guild, officer, target, client = shop
        with patch("billing.fines.save_draft", side_effect=IntegrityError("other")), pytest.raises(IntegrityError):
            client.post(NEW, _data(target, guild, officer))

    def it_saves_a_draft_with_the_parts_cost_not_known_and_sends_nothing(shop):
        guild, officer, target, client = shop
        client.post(NEW, _data(target, guild, officer, action="draft", tier="3", labor_hours="1"))
        fine = Fine.objects.get()
        assert (fine.status, fine.sent_at, fine.parts_cost, fine.amount) == ("draft", None, None, 50)
        assert not mail.outbox
        page = client.get(reverse("hub_fine", args=[fine.pk])).content.decode()
        assert "It still needs who did the work, what the parts cost, who paid for the parts." in page
        assert "data-fine-send" not in page

    def it_asks_for_everything_before_sending(shop):
        guild, officer, target, client = shop
        errors = _errors(client.post(NEW, _data(target, guild, officer, tier="3", labor_hours="1")))
        assert set(errors) == {"parts_cost", "parts_payee", "labor_payee"}
        assert set(_errors(client.post(NEW, _data(target, guild, officer, nuisance_amount="")))) == {"nuisance_amount"}
        assert not Fine.objects.exists()

    @pytest.mark.parametrize(
        ("fields", "field"),
        [
            ({"nuisance_amount": "7"}, "nuisance_amount"),
            ({"nuisance_amount": "55"}, "nuisance_amount"),
            ({"tier": "2", "labor_hours": "0"}, "labor_hours"),
            ({"tier": "2", "labor_hours": "-1"}, "labor_hours"),
            ({"tier": "3", "parts_cost": "0"}, "parts_cost"),
            ({"tier": "3", "parts_cost": "1.001"}, "parts_cost"),
            ({"tier": "4"}, "named_fine"),
            ({"tier": "9"}, "tier"),
            ({"incident_date": "2999-01-01"}, "incident_date"),
            ({"description": " "}, "description"),
            ({"description": "x" * 2001}, "description"),
        ],
    )
    def it_refuses_what_is_out_of_bounds_even_on_a_draft(shop, fields, field):
        guild, officer, target, client = shop
        assert field in _errors(client.post(NEW, _data(target, guild, officer, action="draft", **fields)))
        assert not Fine.objects.exists()

    def it_needs_a_guild_for_labor():
        admin, target = _person("Ad Min", admin=True), _person("Tar Get")
        data = _data(target, "none", admin, tier="2", labor_hours="1")
        assert "guild" in _errors(_as(admin).post(NEW, data))

    def it_clears_what_the_tier_does_not_use(shop):
        guild, officer, target, client = shop
        leftovers = {"labor_hours": "abc", "labor_payee": officer.pk, "parts_cost": "9", "named_fine": "sawstop"}
        client.post(NEW, _data(target, guild, officer, **leftovers))
        fine = Fine.objects.get()
        assert (fine.labor_hours, fine.labor_payee, fine.parts_cost, fine.named_fine) == (None, None, None, "")

    def it_holds_the_source_of_authority_to_the_guilds_officers_and_admins(shop):
        guild, officer, target, client = shop
        elsewhere = GuildFactory()
        GuildStaffMembershipFactory(guild=elsewhere, member=officer, role=Role.CO_LEAD)
        stranger = _officer(elsewhere)
        assert "source_of_authority" in _errors(client.post(NEW, _data(target, guild, stranger)))
        admin = _person("Ad Min", admin=True)
        client.post(NEW, _data(target, guild, admin))
        assert Fine.objects.get().source_of_authority == admin

    def it_never_lets_the_fined_member_be_paid_or_be_the_authority(shop):
        guild, officer, _target, client = shop
        fined = _officer(guild)
        data = _data(fined, guild, fined, tier="2", labor_hours="1", labor_payee=fined.pk)
        assert set(_errors(client.post(NEW, data))) == {"source_of_authority", "labor_payee"}

    def it_offers_no_link_to_itself_anywhere(shop):
        guild, _officer_, _target, client = shop
        for url in (reverse("hub_guild_detail", args=[guild.slug]), reverse("hub_member_directory"), "/tools/"):
            assert "/fines/" not in client.get(url, follow=True).content.decode()

    def it_shows_the_members_fines_from_the_last_6_months(shop):
        guild, officer, target, client = shop
        admin = _person("Ad Min", admin=True)
        past = fines.submit(_draft(admin, GuildFactory(name="Far Guild"), member=target, description="Private words."))
        for page in (
            client.get(NEW, {"member": target.pk}),
            client.get(reverse("hub_fine_history"), {"member": target.pk}, headers={"HX-Request": "true"}),
        ):
            body = page.content.decode()
            assert f'data-fine-past="{past.pk}"' in body and "Far Guild" in body
            assert "Private words." not in body
        empty = client.get(reverse("hub_fine_history"), {"member": ""}, headers={"HX-Request": "true"})
        assert "Last 6 Months" not in empty.content.decode()
        nobody = client.get(NEW, {"member": _person("Clean Record").pk}).content.decode()
        assert "None for Clean Record." in nobody

    def it_guards_the_history(shop):
        _guild, _officer_, _target, client = shop
        url, headers = reverse("hub_fine_history"), {"HX-Request": "true"}
        hidden = _person("Hid Den", listed=False)
        assert client.get(url, {"member": hidden.pk}, headers=headers).status_code == 404
        assert client.get(url)["Location"] == NEW
        assert _as(hidden).get(url, {"member": hidden.pk}, headers=headers).status_code == 403


def describe_the_live_amount():
    def _ask(client: Client, data: dict[str, Any], query: str = "") -> str:
        return client.post(reverse("hub_fine_preview") + query, data).content.decode()

    def it_answers_with_the_split_and_saves_nothing():
        guild, target = GuildFactory(name="Wood Shop"), _person("Tar Get")
        officer = _officer(guild)
        client = _as(officer)
        base = {"labor_payee": officer.pk, "parts_payee": target.pk}
        body = _ask(client, _data(target, guild, officer, tier="4", named_fine="sawstop", **base))
        assert "$200.00" in body and "Cartridge" in body and "$130.00" in body and "Olive Officer" in body
        assert "for their own labor" in body
        body = _ask(client, _data(target, guild, officer, tier="3", parts_cost="100", labor_hours="2"))
        assert "$220.00" in body and "Wood Shop" in body and "Not named yet" in body and "It is over $200." in body
        assert "The parts are not in this yet" in _ask(client, _data(target, guild, officer, tier="3"))
        assert not Fine.objects.exists()

    def it_answers_only_someone_who_may_fine():
        guild = GuildFactory()
        for person in (_person("Plain Member"), _officer(guild, Role.ORIENTER)):
            response = _as(person).post(reverse("hub_fine_preview"), _data(_person("Tar Get"), guild, person))
            assert response.status_code == 403

    def it_waits_for_a_guild_and_a_tier():
        guild = GuildFactory()
        body = _ask(_as(_officer(guild)), {})
        assert "Pick a guild and a tier" in body

    def it_does_not_count_the_fine_being_edited_twice():
        guild = GuildFactory()
        officer, worker = _officer(guild), _person("Work Er")
        fine = _draft(officer, guild, tier=2, labor_hours=Decimal(3), labor_payee=worker)
        data = _data(
            fine.member, guild, officer, tier="2", labor_hours="4", labor_payee=worker.pk, incident_date="2026-12-01"
        )
        assert "data-fine-approval" not in _ask(_as(officer), data, f"?fine={fine.pk}")
        other = _officer(guild)
        response = _as(other).post(f"{reverse('hub_fine_preview')}?fine={fine.pk}", data)
        assert response.status_code == 403


def describe_editing():
    def it_is_the_writers_alone_until_it_is_sent():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild)
        url = reverse("hub_fine_edit", args=[fine.pk])
        for other in (_officer(guild), _person("Ad Min", admin=True)):
            assert _as(other).get(url).status_code == 403
        client = _as(officer)
        form = client.get(url).context["form"]
        assert (form["nuisance_amount"].value(), form["guild"].value()) == ("20", str(guild.pk))
        response = client.post(url, _data(_person("Swapped In"), guild, officer, nuisance_amount="35"))
        assert response["Location"] == reverse("hub_fine", args=[fine.pk])
        sent = Fine.objects.get()
        assert (sent.member, sent.amount, sent.status, sent.form_key) == (fine.member, 35, "sent", fine.form_key)
        assert client.get(url).status_code == 403

    def it_stops_once_the_writer_is_no_longer_an_officer():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild)
        officer.guild_staff_roles.all().delete()
        assert _as(officer).get(reverse("hub_fine", args=[fine.pk])).status_code == 200  # still its authority
        assert _as(officer).post(reverse("hub_fine_send", args=[fine.pk])).status_code == 403

    def it_shows_a_refused_edit_again():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild, tier=4, named_fine="dumpster")
        response = _as(officer).post(
            reverse("hub_fine_edit", args=[fine.pk]), _data(fine.member, guild, officer, tier="")
        )
        assert "tier" in _errors(response)

    @pytest.mark.parametrize("own_key", [True, False])
    def it_moves_off_a_named_fine_even_when_the_post_leaves_it_out(own_key):
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild, tier=4, named_fine="dumpster")
        data = _data(fine.member, guild, officer, action="draft")
        if own_key:
            data["form_key"] = str(fine.form_key)
        assert "Saved as a draft" in _said(_as(officer).post(reverse("hub_fine_edit", args=[fine.pk]), data))
        fine.refresh_from_db()
        assert (fine.tier, fine.named_fine, fine.amount) == (1, "", 20)

    def it_never_reads_a_database_error_on_an_edit_as_a_double_submit():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild)
        data = _data(fine.member, guild, officer, form_key=str(fine.form_key))
        with patch("billing.fines.save_draft", side_effect=IntegrityError("other")), pytest.raises(IntegrityError):
            _as(officer).post(reverse("hub_fine_edit", args=[fine.pk]), data)

    def it_says_so_when_it_was_sent_from_another_tab():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild)
        with patch("billing.fines.save_draft", side_effect=fines.FineError("This fine was already sent.")):
            response = _as(officer).post(reverse("hub_fine_edit", args=[fine.pk]), _data(fine.member, guild, officer))
        assert response["Location"] == reverse("hub_fine", args=[fine.pk])
        assert "already sent" in _said(response)


def describe_who_sees_a_fine():
    def it_is_a_404_to_everyone_the_policy_does_not_name():
        guild = GuildFactory()
        officer, authority = _officer(guild), _person("Ada Authority", admin=True)
        fine = fines.submit(_draft(officer, guild, source_of_authority=authority))
        authority.fog_role = Member.FogRole.MEMBER
        authority.save()
        url = reverse("hub_fine", args=[fine.pk])
        for person in (fine.member, officer, _officer(guild), authority, _executor(), _person("Ad Min", admin=True)):
            assert _as(person).get(url).status_code == 200
        for person in (_officer(GuildFactory()), _officer(guild, Role.ORIENTER), _person("Plain Member")):
            client = _as(person)
            assert client.get(url).status_code == 404
            for name in ("send", "approve", "delete", "cancel", "contest", "decide"):
                assert client.post(reverse(f"hub_fine_{name}", args=[fine.pk])).status_code == 404

    def it_hides_an_unsent_fine_from_its_member_whatever_else_they_are():
        guild = GuildFactory()
        fined = _person("Ad Min", admin=True)
        GuildStaffMembershipFactory(guild=guild, member=fined, role=Role.CO_LEAD)
        fine = _draft(_officer(guild), guild, member=fined)
        for status in ("draft", "awaiting_approval", "approved"):
            Fine.objects.update(status=status)
            assert _as(fined).get(reverse("hub_fine", args=[fine.pk])).status_code == 404

    def it_is_closed_to_an_admin_previewing_as_a_member():
        fine = fines.submit(_draft(_person("Wri Ter", admin=True), None))
        client = _as(_person("Ad Min", admin=True))
        _preview_as(client, "member")
        assert client.get(reverse("hub_fine", args=[fine.pk])).status_code == 404

    def it_is_closed_to_an_admin_previewing_as_a_guest():
        fine = fines.submit(_draft(_person("Wri Ter", admin=True), None))
        client = _as(_person("Ad Min", admin=True))
        _preview_as(client, "guest")
        assert client.get(reverse("hub_fine", args=[fine.pk])).status_code == 404

    def it_tells_the_member_what_the_notice_did_and_not_who_is_paid():
        guild = GuildFactory()
        officer, worker = _officer(guild), _person("Work Er")
        fine = fines.submit(_draft(officer, guild, tier=2, labor_hours=Decimal(2), labor_payee=worker))
        response = _as(fine.member).get(reverse("hub_fine", args=[fine.pk]))
        page = response.content.decode()
        for words in (fine.description, "Tier 2: Labor", "$100.00", "to contest this.", "data-fine-contest"):
            assert words in page
        assert "Work Er" not in page and "data-fine-splits" not in page
        assert "no-store" in response["Cache-Control"]
        assert "Work Er" in _as(officer).get(reverse("hub_fine", args=[fine.pk])).content.decode()


def describe_the_photo():
    def it_is_shrunk_stripped_and_served_only_to_people_who_see_the_fine(settings, tmp_path):
        settings.MEDIA_ROOT = tmp_path
        guild = GuildFactory()
        officer, target = _officer(guild), _person("Tar Get")
        _as(officer).post(NEW, {**_data(target, guild, officer), "photo": _photo()})
        fine = Fine.objects.get()
        assert "my-face" not in fine.photo.name and len(fine.photo.name) > 64
        url = reverse("hub_fine_photo", args=[fine.pk])
        response = _as(target).get(url)
        content = b"".join(response.streaming_content)
        assert Image.open(io.BytesIO(content)).size == (1600, 800) and b"SecretCamera" not in content
        assert (response["Content-Type"], response["X-Content-Type-Options"]) == ("image/jpeg", "nosniff")
        assert "no-store" in response["Cache-Control"]
        assert _as(_person("Plain Member")).get(url).status_code == 404
        page = _as(target).get(reverse("hub_fine", args=[fine.pk])).content.decode()
        assert url in page and fine.photo.name not in page
        assert "There is a photo on" in mail.outbox[0].body

    def it_refuses_what_is_not_a_photo_and_is_a_404_when_there_is_none():
        guild = GuildFactory()
        officer = _officer(guild)
        client = _as(officer)
        fake = SimpleUploadedFile("a.jpg", b"not a photo", content_type="image/jpeg")
        assert "photo" in _errors(client.post(NEW, {**_data(_person("Tar Get"), guild, officer), "photo": fake}))
        with patch("hub.fine_forms.image_upload_refusal", return_value="Too big."):
            data = {**_data(_person("Tar Get"), guild, officer), "photo": _photo((10, 10))}
            assert _errors(client.post(NEW, data))["photo"] == ["Too big."]
        assert client.get(reverse("hub_fine_photo", args=[_draft(officer, guild).pk])).status_code == 404

    def it_leaves_storage_when_removed_or_when_the_draft_is_deleted(
        settings, tmp_path, django_capture_on_commit_callbacks
    ):
        settings.MEDIA_ROOT = tmp_path
        guild = GuildFactory()
        officer = _officer(guild)
        client = _as(officer)

        def stored() -> int:
            return sum(1 for path in tmp_path.rglob("*") if path.is_file())

        kept, removed = (_draft(officer, guild, photo=ContentFile(_photo((9, 9)).read(), "a.jpg")) for _ in range(2))
        assert stored() == 2
        data = _data(removed.member, guild, officer, action="draft")
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("hub_fine_edit", args=[removed.pk]), {**data, "remove_photo": "on"})
        assert stored() == 1 and not Fine.objects.get(pk=removed.pk).photo
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("hub_fine_delete", args=[kept.pk]))
        assert stored() == 0 and response["Location"] == reverse("hub_home")


def describe_sending_approving_and_deleting():
    def it_sends_a_draft_from_its_page_and_reports_a_failure():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = _draft(officer, guild)
        url = reverse("hub_fine_send", args=[fine.pk])
        with patch("billing.fines._send_notice", return_value=False):
            assert "could not be sent" in _said(_as(officer).post(url))
        assert "The notice was sent" in _said(_as(officer).post(url))
        assert "already sent" in _said(_as(officer).post(url))
        assert "can't be deleted" in _said(_as(officer).post(reverse("hub_fine_delete", args=[fine.pk])))

    def it_waits_for_an_admin_who_did_not_write_it():
        guild = GuildFactory()
        writer = _person("Wri Ter", admin=True)
        fine = _draft(writer, guild, tier=2, labor_hours=Decimal(1), labor_payee=writer)
        page, approve = (reverse(name, args=[fine.pk]) for name in ("hub_fine", "hub_fine_approve"))
        said = _said(_as(writer).post(reverse("hub_fine_send", args=[fine.pk])))
        assert "nobody has been asked yet" in said and "We emailed" not in said  # its writer is the only admin
        assert "data-fine-approve" not in _as(writer).get(page).content.decode()
        fine.refresh_from_db()
        seen = {"seen": fines.version(fine)}
        assert "Another admin" in _said(_as(writer).post(approve, seen))
        assert _as(_officer(guild)).post(approve, seen).status_code == 403
        assert _as(writer).post(reverse("hub_fine_send", args=[fine.pk])).status_code == 403
        admin = _as(_person("Ad Min", admin=True))
        body = admin.get(page)
        assert "data-fine-approve" in body.content.decode()
        assert "The notice was sent" in _said(admin.post(approve, {"seen": body.context["seen"]}))

    def it_lets_an_admin_send_an_approved_fine_whose_notice_failed():
        guild = GuildFactory()
        admin, officer = _person("Ad Min", admin=True), _officer(guild)
        fine = _draft(officer, guild)
        Fine.objects.update(status="approved", approved_by=admin, approved_at=timezone.now())
        client = _as(admin)
        assert "the notice did not go out" in client.get(reverse("hub_fine", args=[fine.pk])).content.decode()
        client.post(reverse("hub_fine_send", args=[fine.pk]))
        assert Fine.objects.get().status == "sent"

    def it_says_the_admins_were_emailed_when_they_were():
        guild = GuildFactory()
        _person("Ad Min", admin=True)
        officer = _officer(guild)
        fine = _draft(officer, guild, tier=2, labor_hours=Decimal(1), labor_payee=officer)
        assert "We emailed them." in _said(_as(officer).post(reverse("hub_fine_send", args=[fine.pk])))

    def it_lets_only_the_writer_or_an_admin_who_could_approve_it_resend_an_approved_fine():
        guild = GuildFactory()
        officer = _officer(guild)
        paid, admin = _person("Paid Admin", admin=True), _person("Ad Min", admin=True)
        fine = _draft(officer, guild, tier=2, labor_hours=Decimal(1), labor_payee=paid)
        Fine.objects.update(status="approved", approved_by=admin, approved_at=timezone.now())
        page, send = (reverse(name, args=[fine.pk]) for name in ("hub_fine", "hub_fine_send"))
        for person in (_officer(guild), paid):
            assert "data-fine-send" not in _as(person).get(page).content.decode()
            assert _as(person).post(send).status_code == 403
        for person in (officer, admin):
            assert "data-fine-send" in _as(person).get(page).content.decode()
        assert "The notice was sent" in _said(_as(officer).post(send))

    def it_deletes_a_draft_for_its_writer_or_an_admin():
        guild = GuildFactory()
        officer = _officer(guild)
        first, second = _draft(officer, guild), _draft(officer, guild)
        assert _as(_officer(guild)).post(reverse("hub_fine_delete", args=[first.pk])).status_code == 403
        _as(officer).post(reverse("hub_fine_delete", args=[first.pk]))
        _as(_person("Ad Min", admin=True)).post(reverse("hub_fine_delete", args=[second.pk]))
        assert not Fine.objects.exists()

    def it_needs_a_member_record_to_sign_with():
        root = User.objects.create_superuser("root", "root@example.com")
        Member.objects.filter(user=root).delete()
        client = Client()
        client.force_login(root)
        assert client.get(NEW).status_code == 403


def describe_cancelling():
    @pytest.fixture
    def sent():
        guild = GuildFactory()
        return fines.submit(_draft(_officer(guild), guild))

    def it_is_the_writers_or_an_admins(sent):
        page, url = (reverse(name, args=[sent.pk]) for name in ("hub_fine", "hub_fine_cancel"))
        preview = _person("Pre View", admin=True)
        GuildStaffMembershipFactory(guild=sent.guild, member=preview, role=Role.SECRETARY)
        previewing = _as(preview)
        _preview_as(previewing, "member")
        refused = [_as(sent.member), _as(_officer(sent.guild)), _as(_executor()), previewing]
        for client in refused:
            assert "data-fine-cancel>" not in client.get(page).content.decode()
            assert client.post(url).status_code == 403
        assert _as(_person("Plain Member")).post(url).status_code == 404
        for person in (sent.issued_by, _person("Ad Min", admin=True)):
            assert "data-fine-cancel>" in _as(person).get(page).content.decode()
        assert Fine.objects.get().status == "sent"

    def it_is_never_a_fined_admins_own_to_cancel():
        guild = GuildFactory()
        fined = _person("Ad Min", admin=True)
        fine = fines.submit(_draft(_officer(guild), guild, member=fined))
        assert "data-fine-cancel>" not in _as(fined).get(reverse("hub_fine", args=[fine.pk])).content.decode()
        assert _as(fined).post(reverse("hub_fine_cancel", args=[fine.pk])).status_code == 403

    def it_stops_once_the_writer_is_no_longer_an_officer(sent):
        sent.issued_by.guild_staff_roles.all().delete()
        assert _as(sent.issued_by).post(reverse("hub_fine_cancel", args=[sent.pk])).status_code == 403

    def it_reads_cancelled_to_the_member_the_officer_and_in_the_history(sent):
        page, url = (reverse(name, args=[sent.pk]) for name in ("hub_fine", "hub_fine_cancel"))
        officer = _as(sent.issued_by)
        assert "We emailed Finn Fined that they owe nothing." in _said(officer.post(url))
        theirs = _as(sent.member).get(page).content.decode()
        assert "This fine was cancelled. You owe nothing." in theirs and "data-fine-contest" not in theirs
        body = officer.get(page).content.decode()
        assert "Cancelled by Olive Officer" in body and "nobody is paid" in body and "data-fine-cancel>" not in body
        assert re.search("data-fine-outcome>Cancelled<", body)
        history = officer.get(
            reverse("hub_fine_history"), {"member": sent.member.pk}, headers={"HX-Request": "true"}
        ).content.decode()
        assert f'data-fine-past="{sent.pk}"' in history and "<small>Cancelled</small>" in history
        assert "already cancelled" in _said(officer.post(url))

    def it_says_so_when_the_member_was_not_emailed(sent):
        with patch("core.events.emit.emit", side_effect=RuntimeError("boom")):
            said = _said(_as(sent.issued_by).post(reverse("hub_fine_cancel", args=[sent.pk])))
        assert "Cancelled, but we couldn't email Finn Fined." in said
        assert Fine.objects.get().status == "cancelled"

    def it_is_gone_from_the_page_at_the_deadline(sent):
        with patch("django.utils.timezone.now", return_value=sent.contest_deadline):
            page = _as(sent.issued_by).get(reverse("hub_fine", args=[sent.pk])).content.decode()
        assert "data-fine-cancel>" not in page


def describe_contesting():
    def it_is_the_members_own_for_48_hours():
        guild = GuildFactory()
        officer = _officer(guild)
        fine = fines.submit(_draft(officer, guild))
        url, page = (reverse(name, args=[fine.pk]) for name in ("hub_fine_contest", "hub_fine"))
        assert _as(officer).post(url, {"text": "x"}).status_code == 403
        client = _as(fine.member)
        assert client.post(url, {"text": " "}).context["contest_form"].errors == {"text": ["This field is required."]}
        with patch("django.utils.timezone.now", return_value=fine.contest_deadline):
            late = client.get(page)
            assert late.context["contest_form"] is None
            assert "data-fine-contest" not in late.content.decode()
            assert "so this fine stands" in late.content.decode()
        Fine.objects.update(contest_deadline=timezone.now() - timedelta(seconds=1))
        late = client.post(url, {"text": "I wrote all this in time."})
        body = late.content.decode()
        assert late.context["contest_form"].non_field_errors() == ["The 48 hours to contest this fine are over."]
        assert "are over" in body and "I wrote all this in time." in body
        assert "data-fine-contest-refused" in body and "data-fine-contest>" not in body
        assert late["HX-Push-Url"] == page
        assert Fine.objects.get().status == "sent"
        Fine.objects.update(contest_deadline=fine.contest_deadline)
        assert "You contested this fine" in _said(client.post(url, {"text": "Not me."}))
        assert Fine.objects.get().status == "contested"
        assert "data-fine-contest" not in client.get(page).content.decode()

    def it_counts_a_line_break_once_as_the_browser_does():
        guild = GuildFactory()
        fine = fines.submit(_draft(_officer(guild), guild))
        client, url = _as(fine.member), reverse("hub_fine_contest", args=[fine.pk])
        typed = "\n".join(["x" * 99] * 20)  # 1,999 characters over 20 lines, posted as 2,018
        too_long = client.post(url, {"text": (typed + "yy").replace("\n", "\r\n")})
        body = too_long.content.decode().replace("\r\n", "\n")  # as a browser reads the page
        assert "data-fine-contest-refused" in body and typed + "yy" in body
        assert "at most 2000 characters" in body
        assert client.post(url, {"text": typed.replace("\n", "\r\n")}).status_code == 302
        assert Fine.objects.get().contest_text == typed

    def it_keeps_the_words_of_a_second_contest():
        guild = GuildFactory()
        fine = fines.submit(_draft(_officer(guild), guild))
        client, url = _as(fine.member), reverse("hub_fine_contest", args=[fine.pk])
        client.post(url, {"text": "First."})
        again = client.post(url, {"text": "Better words."}).content.decode()
        assert "You already contested this fine." in again and "Better words." in again


def describe_deciding():
    @pytest.fixture
    def contested():
        guild = GuildFactory()
        fine = fines.submit(_draft(_officer(guild), guild))
        return fines.contest(fine, text="Not me.")

    def it_is_the_guild_executors_on_the_fines_page(contested):
        executor, admin = _executor(), _person("Ad Min", admin=True)
        page, url = (reverse(name, args=[contested.pk]) for name in ("hub_fine", "hub_fine_decide"))
        voiding = {"decision": "void", "note": "Wrong person."}
        for person in (admin, contested.member, contested.issued_by):
            assert _as(person).get(page).context["decision_form"] is None
            assert _as(person).post(url, voiding).status_code == 403
        client = _as(executor)
        assert "data-fine-decide" in client.get(page).content.decode()
        bad = client.post(url, {"decision": "reduce", "amount": "20", "note": "Less."})
        assert bad.context["decision_form"].errors == {"amount": ["A reduced fine must be less than $20.00."]}
        assert set(client.post(url, {"decision": "uphold", "amount": "x"}).context["decision_form"].errors) == {"note"}
        assert "amount" in client.post(url, {"decision": "reduce", "amount": "x"}).context["decision_form"].errors
        client.post(url, {"decision": "reduce", "amount": "10", "note": "Less."})
        contested.refresh_from_db()
        assert (contested.decision, contested.amount, contested.decided_by) == ("reduce", 10, executor)
        assert contested.decided_at is not None
        assert bad["HX-Push-Url"] == page
        assert "already decided" in _said(client.post(url, voiding))
        assert "Your fine was reduced from $20.00 to $10.00." in _as(contested.member).get(page).content.decode()

    def it_counts_a_line_break_in_the_note_once(contested):
        note = "\n".join(["x" * 99] * 20)
        url = reverse("hub_fine_decide", args=[contested.pk])
        _as(_executor()).post(url, {"decision": "void", "note": note.replace("\n", "\r\n")})
        contested.refresh_from_db()
        assert contested.decision_note == note

    def it_says_so_when_the_member_was_not_emailed(contested):
        url = reverse("hub_fine_decide", args=[contested.pk])
        with patch("core.events.emit.emit", side_effect=RuntimeError("boom")):
            said = _said(_as(_executor()).post(url, {"decision": "void", "note": "No."}))
        assert "could not email" in said

    def it_falls_to_the_admins_and_follows_their_preview(contested):
        client = _as(_person("Ad Min", admin=True))
        url = reverse("hub_fine_decide", args=[contested.pk])
        with patch("billing.fines.decide", side_effect=fines.FineError("Someone else got there first.")):
            assert "got there first" in _said(client.post(url, {"decision": "void", "note": "No."}))
        client.post(url, {"decision": "void", "note": "No."})
        contested.refresh_from_db()
        assert contested.is_void
        assert "nobody is paid" in client.get(reverse("hub_fine", args=[contested.pk])).content.decode()

    def it_is_not_an_admins_while_previewing_as_a_member_who_may_still_see_it(contested):
        admin = _person("Ad Min", admin=True)
        GuildStaffMembershipFactory(guild=contested.guild, member=admin, role=Role.SECRETARY)
        client = _as(admin)
        _preview_as(client, "member")
        assert client.get(reverse("hub_fine", args=[contested.pk])).context["decision_form"] is None


def it_answers_only_posts_on_every_move():
    client = _as(_person("Plain Member"))
    for name in (
        "hub_fine_cancel",
        "hub_fine_send",
        "hub_fine_approve",
        "hub_fine_delete",
        "hub_fine_contest",
        "hub_fine_decide",
    ):
        assert name in get_resolver().reverse_dict
        assert client.get(reverse(name, args=[1])).status_code == 405
