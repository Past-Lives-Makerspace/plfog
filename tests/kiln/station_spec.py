"""The kiln station (#1659 part 2): a shared iPad's dummy account files each ticket for whoever it asks about."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.factories import _MembershipPlanFactory
from core.events.registry import KILN_READY_FOR_PICKUP
from core.models import Notification
from kiln.access import KilnNav, Station
from kiln.models import ClayOption, KilnTicket
from kiln.services import load_kiln, unload_kiln
from membership.models import Member
from tests.kiln.conftest import photo_upload, signed_in
from tests.kiln.factories import ClayOptionFactory, KilnTicketFactory, KilnTicketPhotoFactory

pytestmark = pytest.mark.django_db

User = get_user_model()

MINE = reverse("kiln:mine")
NEW = reverse("kiln:new")
PICK = reverse("kiln:station")
CLEAR = reverse("kiln:station_clear")
PHOTO_NEW = reverse("kiln:photo_new")


@pytest.fixture(autouse=True)
def _ceramics_guild(kiln_guild):
    """The guild that makes the crew (``maker_type_for`` reads it)."""


@pytest.fixture
def station(make_member) -> Member:
    """The kiln iPad's dummy account: a guest with ``shared_device`` on, as an admin sets it up."""
    return make_member(Member.Status.GUEST, preferred_name="", full_legal_name="Kiln Station iPad", shared_device=True)


@pytest.fixture
def ipad(station) -> Client:
    return signed_in(station)


@pytest.fixture
def potter(make_member) -> Member:
    return make_member(preferred_name="Wren", full_legal_name="Quinn Ashdown")


@pytest.fixture
def clay() -> ClayOption:
    return ClayOptionFactory()


def _choose(client: Client, member: Member) -> Any:
    return client.post(PICK, {"path": "member", "member": member.public_name})


def _by_email(client: Client, email: str, name: str = "", confirmed: str = "") -> Any:
    return client.post(PICK, {"path": "email", "email": email, "name": name, "confirmed_email": confirmed})


def _chosen(client: Client) -> dict[str, Any] | None:
    chosen: dict[str, Any] | None = client.session.get(Station.SESSION_KEY)
    return chosen


def _bisque(clay: ClayOption, action: str = "submit", **extra: Any) -> dict[str, Any]:
    return {"firing_type": "bisque", "clay_choice": str(clay.pk), "walls_under_inch": "yes", "action": action, **extra}


def _errors(response: Any) -> dict[str, list[str]]:
    return {key: [str(e) for e in value] for key, value in response.context["form"].errors.items()}


def describe_the_blank_start():
    def it_asks_whose_piece_it_is_and_lists_no_tickets(ipad, potter):
        ticket = KilnTicketFactory(maker=potter)

        response = ipad.get(MINE)

        assert response.status_code == 200
        body = response.content.decode()
        assert "Whose Piece Is This?" in body
        assert "data-kiln-station" in body
        assert '<p class="pl-field-hint" data-kiln-station-note>' in body
        assert reverse("kiln:detail", args=[ticket.pk]) not in body
        assert reverse("kiln:edit", args=[ticket.pk]) not in body

    def it_offers_members_by_their_public_name_never_a_legal_name_or_an_email(ipad, potter, station, make_member):
        no_preferred = make_member(preferred_name="", full_legal_name="Sam Ottley")
        former = make_member(Member.Status.FORMER, preferred_name="Gone Potter")

        options = ipad.get(MINE).context["form"].member_options

        assert "Wren" in options and "Sam Ottley" in options
        assert "Quinn Ashdown" not in " ".join(options)
        assert all("@" not in label for label in options)
        assert station.public_name not in options
        assert former.public_name not in options
        body = ipad.get(MINE).content.decode()
        assert potter.user.email not in body and no_preferred.user.email not in body

    def it_leaves_out_members_with_no_login(ipad):
        from tests.membership.factories import MemberFactory

        MemberFactory(preferred_name="Paper Only", user=None)

        assert "Paper Only" not in ipad.get(MINE).context["form"].member_options

    def it_changes_nothing_when_opened_since_a_get_may_be_a_prefetch(ipad, potter):
        _choose(ipad, potter)

        ipad.get(MINE)

        assert _chosen(ipad) == {"maker": potter.pk, "tickets": []}

    def it_replaces_an_earlier_choice_with_the_next_pick(ipad, potter, make_member):
        _choose(ipad, potter)
        ipad.post(PHOTO_NEW, {"photo": photo_upload()})
        nxt = make_member(preferred_name="Next Potter")

        _choose(ipad, nxt)

        assert _chosen(ipad) == {"maker": nxt.pk, "tickets": []}

    def it_is_the_way_back_on_every_kiln_page(station, make_member):
        not_a_guest = make_member(shared_device=True)

        assert KilnNav(station).home_url == MINE
        assert KilnNav(not_a_guest).home_url == MINE
        assert KilnNav(not_a_guest).home_label == "Kiln Tickets"


def describe_picking_a_member():
    def it_chooses_them_and_opens_a_new_ticket_for_them(ipad, potter):
        response = _choose(ipad, potter)

        assert response.status_code == 302 and response["Location"] == NEW
        assert _chosen(ipad) == {"maker": potter.pk, "tickets": []}
        form_page = ipad.get(NEW)
        assert form_page.status_code == 200
        assert "Filing for <strong>Wren</strong>" in form_page.content.decode()
        assert "data-kiln-station-clear" in form_page.content.decode()

    def it_refuses_a_name_not_on_the_list(ipad):
        response = ipad.post(PICK, {"path": "member", "member": "Nobody Here"})

        assert response.status_code == 200
        assert _errors(response) == {"member": ["Pick a name from the list."]}
        assert _chosen(ipad) is None

    def it_refuses_an_unknown_path(ipad):
        response = ipad.post(PICK, {"path": "elsewhere"})

        assert response.status_code == 200
        assert "path" in _errors(response)
        assert _chosen(ipad) is None


def describe_typing_an_email():
    def it_finds_the_account_it_belongs_to_and_makes_none(ipad, potter):
        users = User.objects.count()

        response = _by_email(ipad, potter.user.email.upper(), name="Ignored Name")

        assert response.status_code == 302 and response["Location"] == NEW
        assert _chosen(ipad)["maker"] == potter.pk
        assert User.objects.count() == users

    def it_shows_a_new_email_back_once_before_making_an_account(ipad):
        _MembershipPlanFactory()

        first = _by_email(ipad, "new.student@example.com", name="Kit Rowe")

        assert first.status_code == 200
        assert _errors(first) == {
            "email": ["No account uses this email yet. Check it, then press the button again to make one."]
        }
        body = first.content.decode()
        assert 'name="confirmed_email" value="new.student@example.com"' in body
        assert "Make Account and Continue" in body
        assert not User.objects.filter(email="new.student@example.com").exists()

    def it_makes_a_guest_account_on_the_second_press_and_chooses_it(ipad):
        _MembershipPlanFactory()

        response = _by_email(ipad, "new.student@example.com", name="Kit Rowe", confirmed="new.student@example.com")

        assert response.status_code == 302 and response["Location"] == NEW
        made = Member.objects.get(user__email="new.student@example.com")
        assert made.status == Member.Status.GUEST
        assert made.user.first_name == "Kit"
        assert _chosen(ipad)["maker"] == made.pk

    def it_asks_again_when_the_email_changed_after_the_check(ipad):
        response = _by_email(ipad, "other@example.com", name="Kit Rowe", confirmed="new.student@example.com")

        assert "email" in _errors(response)
        assert not User.objects.filter(email="other@example.com").exists()

    def it_needs_a_name_for_a_new_account_and_keeps_the_check(ipad):
        response = _by_email(ipad, "new.student@example.com", confirmed="new.student@example.com")

        assert _errors(response) == {"name": ["Type their name for the new account."]}
        assert 'name="confirmed_email" value="new.student@example.com"' in response.content.decode()
        assert not User.objects.filter(email="new.student@example.com").exists()

    def it_needs_an_email(ipad):
        assert _errors(_by_email(ipad, "")) == {"email": ["Type an email."]}

    def it_refuses_a_malformed_email(ipad):
        assert "email" in _errors(_by_email(ipad, "not-an-email"))

    def it_refuses_an_account_that_cannot_file_tickets(ipad, make_member):
        former = make_member(Member.Status.FORMER)

        response = _by_email(ipad, former.user.email)

        assert _errors(response) == {"email": ["This email cannot file kiln tickets. Ask the crew."]}
        assert _chosen(ipad) is None

    def it_refuses_the_station_itself(ipad, station):
        response = _by_email(ipad, station.user.email)

        assert _errors(response) == {"email": ["This email cannot file kiln tickets. Ask the crew."]}

    def it_refuses_an_account_with_no_member(ipad):
        user = User.objects.create_user(username="bare", email="bare@example.com")
        Member.objects.filter(user=user).delete()

        assert _errors(_by_email(ipad, "bare@example.com")) == {
            "email": ["This email cannot file kiln tickets. Ask the crew."]
        }


def describe_filing_the_ticket():
    def it_files_the_ticket_for_the_person_chosen(ipad, potter, station, clay):
        _choose(ipad, potter)
        response = ipad.get(NEW)
        token = response.context["new_token"]

        saved = ipad.post(NEW, _bisque(clay, new_token=token, photos=[photo_upload()]))

        ticket = KilnTicket.objects.get()
        assert ticket.maker == potter
        assert ticket.maker_type == KilnTicket.MakerType.MEMBER
        assert ticket.status == KilnTicket.Status.SUBMITTED
        assert not KilnTicket.objects.filter(maker=station).exists()
        assert saved.status_code == 302 and saved["Location"] == MINE

    def it_goes_back_to_a_blank_start_after_submit_and_says_whose_it_was(ipad, potter, clay):
        _choose(ipad, potter)

        response = ipad.post(NEW, _bisque(clay, photos=[photo_upload()]), follow=True)

        ticket = KilnTicket.objects.get()
        assert _chosen(ipad) is None
        assert response.templates[0].name == "kiln/station.html"
        assert f"Ticket {ticket.pk} is in the queue for Wren." in response.content.decode()

    def it_goes_back_to_a_blank_start_after_a_draft_too(ipad, potter, clay):
        _choose(ipad, potter)

        response = ipad.post(NEW, _bisque(clay, action="draft"), follow=True)

        assert KilnTicket.objects.get().status == KilnTicket.Status.DRAFT
        assert _chosen(ipad) is None
        assert "Draft saved for Wren." in response.content.decode()

    def it_keeps_the_choice_for_the_photo_buttons(ipad, potter, clay):
        _choose(ipad, potter)
        ipad.post(NEW, _bisque(clay, action="draft", photos=[photo_upload("a.jpg"), photo_upload("b.jpg")]))
        _choose(ipad, potter)
        ticket = KilnTicket.objects.get()
        ipad.post(PHOTO_NEW, {"photo": photo_upload()})  # a second ticket, started under this choice
        started = _chosen(ipad)["tickets"][0]
        photo = KilnTicket.objects.get(pk=started).photos.get()

        response = ipad.post(reverse("kiln:edit", args=[started]), _bisque(clay, action=f"cover:{photo.pk}"))

        assert response.status_code == 302
        assert response["Location"].startswith(reverse("kiln:edit", args=[started]))
        assert _chosen(ipad)["maker"] == potter.pk
        assert ticket.pk != started

    def it_tells_the_person_chosen_when_the_piece_is_ready(ipad, potter, crew, clay):
        _choose(ipad, potter)
        ipad.post(NEW, _bisque(clay, photos=[photo_upload()]))
        ticket = KilnTicket.objects.get()
        firing = load_kiln(firing_type=ticket.firing_type, ticket_pks=[ticket.pk], by=crew).firing
        assert firing is not None

        unload_kiln(firing_pk=firing.pk, exceptions={}, by=crew)

        assert Notification.objects.filter(user=potter.user, trigger=KILN_READY_FOR_PICKUP).count() == 1
        assert not Notification.objects.filter(trigger=KILN_READY_FOR_PICKUP).exclude(user=potter.user).exists()

    def it_files_a_new_guest_as_a_student(ipad, clay):
        _MembershipPlanFactory()
        _by_email(ipad, "new.student@example.com", name="Kit Rowe", confirmed="new.student@example.com")

        ipad.post(NEW, _bisque(clay, photos=[photo_upload()]))

        ticket = KilnTicket.objects.get()
        assert ticket.maker.user.email == "new.student@example.com"
        assert ticket.maker_type == KilnTicket.MakerType.STUDENT


def describe_with_nobody_chosen():
    def it_sends_the_new_ticket_form_back_to_the_start(ipad):
        assert ipad.get(NEW)["Location"] == MINE

    def it_saves_nothing_from_a_form_left_open(ipad, potter, clay):
        _choose(ipad, potter)
        page = ipad.get(NEW)
        ipad.post(CLEAR)  # someone pressed Start Over

        response = ipad.post(NEW, _bisque(clay, new_token=page.context["new_token"], photos=[photo_upload()]))

        assert response["Location"] == MINE
        assert not KilnTicket.objects.exists()

    def it_refuses_a_photo(ipad):
        response = ipad.post(PHOTO_NEW, {"photo": photo_upload()})

        assert response.status_code == 409
        assert response.json() == {"error": "Nobody is chosen for this ticket. Press Start Over."}
        assert not KilnTicket.objects.exists()

    def it_sends_an_edit_back_to_the_start(ipad, potter):
        ticket = KilnTicketFactory(maker=potter)

        assert ipad.get(reverse("kiln:edit", args=[ticket.pk]))["Location"] == MINE

    def it_drops_a_person_who_can_no_longer_file_tickets(ipad, potter):
        _choose(ipad, potter)
        potter.status = Member.Status.FORMER
        potter.save(update_fields=["status"])

        assert ipad.get(NEW)["Location"] == MINE


def describe_start_over():
    def it_forgets_the_person_and_goes_to_the_blank_start(ipad, potter):
        _choose(ipad, potter)

        response = ipad.post(CLEAR)

        assert response.status_code == 302 and response["Location"] == MINE
        assert _chosen(ipad) is None

    def it_answers_only_a_post(ipad):
        assert ipad.get(CLEAR).status_code == 405


def describe_photos_on_a_station():
    def it_starts_a_draft_for_the_person_chosen_and_remembers_it(ipad, potter):
        _choose(ipad, potter)

        response = ipad.post(PHOTO_NEW, {"photo": photo_upload(), "new_token": "ipad-1"})

        assert response.status_code == 200
        ticket = KilnTicket.objects.get()
        assert ticket.maker == potter
        assert _chosen(ipad)["tickets"] == [ticket.pk]
        again = ipad.post(reverse("kiln:photo_add", args=[ticket.pk]), {"photo": photo_upload()})
        assert again.status_code == 200
        assert ticket.photos.count() == 2
        assert _chosen(ipad)["tickets"] == [ticket.pk]

    def it_never_reaches_the_persons_older_tickets(ipad, potter):
        older = KilnTicketFactory(maker=potter)
        _choose(ipad, potter)

        assert ipad.post(reverse("kiln:photo_add", args=[older.pk]), {"photo": photo_upload()}).status_code == 404
        assert ipad.get(reverse("kiln:edit", args=[older.pk])).status_code == 404
        assert not older.photos.exists()

    def it_never_reaches_a_ticket_started_for_someone_chosen_before(ipad, potter, make_member):
        _choose(ipad, potter)
        ipad.post(PHOTO_NEW, {"photo": photo_upload()})
        earlier = KilnTicket.objects.get()
        _choose(ipad, make_member(preferred_name="Next Potter"))

        assert ipad.get(reverse("kiln:edit", args=[earlier.pk])).status_code == 404


def describe_what_a_station_never_shows():
    def it_opens_no_ticket(ipad, potter):
        ticket = KilnTicketFactory(maker=potter)
        _choose(ipad, potter)

        assert ipad.get(reverse("kiln:detail", args=[ticket.pk])).status_code == 404
        assert ipad.get(f"{NEW}?from={ticket.pk}").status_code == 404
        assert ipad.post(reverse("kiln:reply", args=[ticket.pk]), {"body": "Hi"}).status_code == 404

    def it_lands_on_the_start_when_the_piece_was_loaded_meanwhile(ipad, potter, crew, clay):
        _choose(ipad, potter)
        ipad.post(PHOTO_NEW, {"photo": photo_upload()})
        ticket = KilnTicket.objects.get()
        ticket.status = KilnTicket.Status.SUBMITTED
        ticket.firing_type = KilnTicket.FiringType.BISQUE
        ticket.submitted_at = timezone.now()
        ticket.save()
        load_kiln(firing_type=ticket.firing_type, ticket_pks=[ticket.pk], by=crew)

        assert ipad.get(reverse("kiln:edit", args=[ticket.pk]))["Location"] == MINE


def describe_who_may_use_the_station_pages():
    def it_is_a_404_for_an_ordinary_member(maker_client, potter):
        assert _choose(maker_client, potter).status_code == 404
        assert maker_client.post(CLEAR).status_code == 404

    def it_leaves_an_ordinary_members_tickets_as_they_were(maker_client, maker, clay):
        KilnTicketPhotoFactory(ticket=KilnTicketFactory(maker=maker))

        response = maker_client.post(NEW, _bisque(clay, photos=[photo_upload()]))

        assert response.status_code == 302
        assert KilnTicket.objects.filter(maker=maker).count() == 2
