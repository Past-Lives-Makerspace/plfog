"""Loading part of a multi-piece ticket: the rest stay in the queue as a new ticket (#1595)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.files.storage import default_storage
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from kiln import models as kiln_models
from kiln.models import KilnFiring, KilnFlag, KilnTicket, KilnTicketPhoto
from kiln.services import LoadResult, LoadSplit, load_kiln
from tests.kiln.factories import (
    ClayOptionFactory,
    GlazeOptionFactory,
    KilnFlagFactory,
    KilnTicketFactory,
    KilnTicketPhotoFactory,
)

pytestmark = pytest.mark.django_db

LOAD = reverse("kiln:load")
Status = KilnTicket.Status


def _glaze_ticket(pieces: int = 6, **kwargs: object) -> KilnTicket:
    """A glaze ticket in the queue with every answer given, two photos (the second the cover) and flags."""
    ticket = KilnTicketFactory(
        status=Status.SUBMITTED,
        firing_type="glaze",
        submitted_at=timezone.now() - timedelta(days=5),
        quantity=pieces,
        height_in=4,
        width_in=6,
        length_in=6,
        clay=ClayOptionFactory(),
        clay_other_cone6=True,
        glaze_studio=True,
        glaze_commercial=True,
        commercial_glaze_name="Amaco Celadon",
        bottom_free_of_glaze=False,
        stilts_added=True,
        glaze_cone6=True,
        **kwargs,
    )
    ticket.studio_glazes.add(GlazeOptionFactory(), GlazeOptionFactory())
    KilnTicketPhotoFactory(ticket=ticket, sort_order=0)
    KilnTicketPhotoFactory(ticket=ticket, sort_order=1, is_cover=True)
    return ticket


def _files(ticket: KilnTicket) -> list[str]:
    return [file.name for file in KilnTicket.objects.get(pk=ticket.pk).photo_files]


def _rest_of(ticket: KilnTicket) -> KilnTicket:
    return KilnTicket.objects.exclude(pk=ticket.pk).get()


def describe_split_off():
    def it_keeps_the_number_and_moves_every_answer_to_a_new_ticket_at_the_front_of_the_queue(maker):
        ticket = _glaze_ticket(maker=maker, maker_type="staff")

        rest = ticket.split_off(4)

        ticket.refresh_from_db()
        rest.refresh_from_db()
        assert (ticket.quantity, rest.quantity) == (4, 2)
        assert rest.pk != ticket.pk and rest.status == Status.SUBMITTED
        assert (rest.firing, rest.fired_at) == (None, None)
        assert rest.submitted_at == ticket.submitted_at
        answers = [
            "maker_id",
            "maker_type",
            "firing_type",
            "height_in",
            "width_in",
            "length_in",
            "clay_id",
            "clay_other",
            "clay_other_name",
            "clay_other_cone6",
            "walls_under_inch",
            "glaze_studio",
            "glaze_commercial",
            "commercial_glaze_name",
            "glaze_self_made",
            "self_made_glaze_description",
            "bottom_free_of_glaze",
            "stilts_added",
            "glaze_cone6",
        ]
        assert [getattr(rest, a) for a in answers] == [getattr(ticket, a) for a in answers]
        assert rest.clay_other_cone6 and rest.glaze_cone6
        assert set(rest.studio_glazes.all()) == set(ticket.studio_glazes.all())
        assert KilnTicket.objects.waiting().first() == ticket

    def it_copies_the_open_flags_and_leaves_the_cleared_ones(crew):
        ticket = _glaze_ticket()
        ticket.sync_automatic_flags()
        KilnFlagFactory(ticket=ticket, kind=KilnFlag.Kind.MANUAL, note="Lid glazed shut?", added_by=crew)
        cleared = KilnFlagFactory(ticket=ticket, kind=KilnFlag.Kind.MANUAL, note="Checked the foot")
        cleared.clear(crew)

        rest = ticket.split_off(1)

        copied = [(f.kind, f.note, f.answer, f.added_by_id, f.cleared_at) for f in rest.flags.order_by("kind", "pk")]
        assert copied == [
            (KilnFlag.Kind.COMMERCIAL_GLAZE, "", "Amaco Celadon", None, None),
            (KilnFlag.Kind.GLAZE_ON_BOTTOM, "", "glazed bottom, stilts added", None, None),
            (KilnFlag.Kind.MANUAL, "Lid glazed shut?", "", crew.pk, None),
        ]
        assert ticket.flags.count() == 4  # the original keeps every flag, cleared one included

    def it_copies_the_photos_into_files_of_their_own_in_order_with_the_same_cover():
        ticket = _glaze_ticket()

        rest = ticket.split_off(3)

        original = list(ticket.photos.all())
        copies = list(rest.photos.all())
        assert [(p.sort_order, p.is_cover) for p in copies] == [(0, False), (1, True)]
        assert rest.cover_photo().sort_order == ticket.cover_photo().sort_order == 1
        assert not set(_files(ticket)) & set(_files(rest))
        for source, copy in zip(original, copies, strict=True):
            for a, b in ((source.image, copy.image), (source.tile, copy.tile)):
                with a.open("rb"), b.open("rb"):
                    assert a.read() == b.read()

    def it_never_takes_the_other_tickets_photos_when_one_is_deleted(django_capture_on_commit_callbacks):
        ticket = _glaze_ticket()
        rest = ticket.split_off(2)
        kept = _files(rest)

        with django_capture_on_commit_callbacks(execute=True):
            KilnTicket.objects.get(pk=ticket.pk).delete_with_photos()

        assert all(default_storage.exists(name) for name in kept)
        assert KilnTicketPhoto.objects.filter(ticket=rest).count() == 2

    @pytest.mark.parametrize("going_in", [0, 6, 7])
    def it_refuses_a_count_that_leaves_either_ticket_empty(going_in):
        ticket = _glaze_ticket()

        with pytest.raises(ValueError, match="cannot load"):
            ticket.split_off(going_in)

        assert KilnTicket.objects.count() == 1

    def it_removes_the_copies_already_written_when_a_copy_fails():
        ticket = _glaze_ticket()
        before = set(KilnTicketPhoto.objects.values_list("image", flat=True))
        real_copy = kiln_models._copy_file
        calls: list[str] = []

        def copy_then_fail(source, target, name):  # the third file (second photo's image) fails
            if len(calls) == 2:
                raise OSError("storage is down")
            real_copy(source, target, name)
            calls.append(target.name)

        with patch("kiln.models._copy_file", side_effect=copy_then_fail), pytest.raises(OSError):
            ticket.split_off(2)

        assert len(calls) == 2
        assert not any(default_storage.exists(name) for name in calls)
        assert set(KilnTicketPhoto.objects.values_list("image", flat=True)) == before
        assert KilnTicket.objects.count() == 1 and KilnTicket.objects.get().quantity == 6


def describe_load_kiln_with_going_in():
    def it_loads_the_number_going_in_and_leaves_the_rest_in_the_queue(crew):
        ticket = _glaze_ticket()
        whole = _glaze_ticket(pieces=3)

        result = load_kiln(firing_type="glaze", ticket_pks=[ticket.pk, whole.pk], by=crew, pieces={ticket.pk: 4})

        rest = KilnTicket.objects.exclude(pk__in=[ticket.pk, whole.pk]).get()
        ticket.refresh_from_db()
        whole.refresh_from_db()
        assert (ticket.status, ticket.quantity, ticket.firing) == (Status.LOADED, 4, result.firing)
        assert (whole.status, whole.quantity) == (Status.LOADED, 3)
        assert (rest.status, rest.quantity, rest.firing) == (Status.SUBMITTED, 2, None)
        assert result.loaded == 2
        assert result.splits == (LoadSplit(ticket=ticket.pk, loaded=4, rest_ticket=rest.pk, rest=2),)

    def it_loads_the_whole_ticket_when_the_maker_lowered_the_count_meanwhile(crew):
        ticket = _glaze_ticket()
        KilnTicket.objects.filter(pk=ticket.pk).update(quantity=4)

        result = load_kiln(firing_type="glaze", ticket_pks=[ticket.pk], by=crew, pieces={ticket.pk: 4})

        assert result.splits == ()
        assert KilnTicket.objects.count() == 1
        assert KilnTicket.objects.get(pk=ticket.pk).quantity == 4

    def it_loads_whole_without_a_count_exactly_as_before(crew):
        ticket = _glaze_ticket()

        result = load_kiln(firing_type="glaze", ticket_pks=[ticket.pk], by=crew)

        assert (result.loaded, result.splits) == (1, ())
        assert KilnTicket.objects.get(pk=ticket.pk).quantity == 6

    def it_splits_nothing_when_the_ticket_is_left_out(crew):
        ticket = _glaze_ticket()

        result = load_kiln(firing_type="bisque", ticket_pks=[ticket.pk], by=crew, pieces={ticket.pk: 2})

        assert result.firing is None and result.skipped == 1
        assert KilnTicket.objects.count() == 1

    def it_removes_the_copied_photos_and_rolls_back_when_the_load_fails(crew):
        first, second = _glaze_ticket(), _glaze_ticket()
        real_split = KilnTicket.split_off
        copied: list[str] = []

        def split_then_fail(ticket, going_in):
            if copied:
                raise RuntimeError("database went away")
            rest = real_split(ticket, going_in)
            copied.extend(file.name for file in rest.photo_files)
            return rest

        pieces = {first.pk: 1, second.pk: 1}
        with patch.object(KilnTicket, "split_off", autospec=True, side_effect=split_then_fail):
            with pytest.raises(RuntimeError):
                load_kiln(firing_type="glaze", ticket_pks=[first.pk, second.pk], by=crew, pieces=pieces)

        assert len(copied) == 4
        assert not any(default_storage.exists(name) for name in copied)
        assert KilnTicket.objects.count() == 2 and KilnFiring.objects.count() == 0
        assert KilnTicket.objects.get(pk=first.pk).quantity == 6


def describe_load_result_with_splits():
    def it_names_each_split_after_the_load(crew):
        firing = KilnFiring(firing_type="glaze", number=12, loaded_by=crew)
        split = LoadSplit(ticket=88, loaded=4, rest_ticket=91, rest=2)

        assert LoadResult(firing, 3, 1, splits=(split,)).message == (
            "Glaze firing 12 is loaded with 3 tickets. Ticket 88 split: 4 in the kiln, 2 back in the queue as "
            "ticket 91. 1 ticket was left out: already loaded by someone else, changed by the maker, or not this "
            "firing's type."
        )


def describe_load_page_going_in():
    def it_shows_going_in_on_a_multi_piece_tile_only(crew_client):
        many = _glaze_ticket()
        one = _glaze_ticket(pieces=1)

        body = crew_client.get(f"{LOAD}?type=glaze").content.decode()

        assert f'name="pieces-{many.pk}" value="6" min="1" max="6"' in body
        assert f'name="pieces-of-{many.pk}" value="6"' in body
        assert f'name="pieces-{one.pk}"' not in body
        assert "data-kiln-going" in body

    def it_splits_and_says_so_in_the_toast(crew_client):
        ticket = _glaze_ticket()

        response = crew_client.post(
            LOAD,
            {"firing_type": "glaze", "tickets": [ticket.pk], f"pieces-{ticket.pk}": "4", f"pieces-of-{ticket.pk}": "6"},
            follow=True,
        )

        rest = _rest_of(ticket)
        toast = [str(m) for m in response.context["messages"]]
        assert toast == [
            f"Glaze firing 1 is loaded with 1 ticket. Ticket {ticket.pk} split: 4 in the kiln, "
            f"2 back in the queue as ticket {rest.pk}."
        ]
        assert f'data-ticket="{rest.pk}"' in response.content.decode()

    @pytest.mark.parametrize(
        ("going_in", "shown", "error"),
        [
            ("0", "6", "must be a number from 1 to 6."),
            ("7", "6", "must be a number from 1 to 6."),
            ("two", "6", "must be a number from 1 to 6."),
            ("-1", "6", "must be a number from 1 to 6."),
            ("3", "", "must be a number from 1 to its pieces."),
        ],
    )
    def it_refuses_a_going_in_outside_the_pieces_and_loads_nothing(crew_client, going_in, shown, error):
        ticket = _glaze_ticket()
        other = _glaze_ticket(pieces=1)

        response = crew_client.post(
            LOAD,
            {
                "firing_type": "glaze",
                "tickets": [ticket.pk, other.pk],
                f"pieces-{ticket.pk}": going_in,
                f"pieces-of-{ticket.pk}": shown,
            },
            follow=True,
        )

        assert [str(m) for m in response.context["messages"]] == [f"Going in for ticket {ticket.pk} {error}"]
        assert KilnFiring.objects.count() == 0
        assert list(KilnTicket.objects.values_list("status", flat=True)) == [Status.SUBMITTED, Status.SUBMITTED]

    def it_ignores_the_count_of_a_tile_left_unticked(crew_client):
        ticket, unticked = _glaze_ticket(), _glaze_ticket()

        crew_client.post(
            LOAD,
            {
                "firing_type": "glaze",
                "tickets": [ticket.pk],
                f"pieces-{unticked.pk}": "0",
                f"pieces-of-{unticked.pk}": "6",
            },
        )

        assert KilnTicket.objects.get(pk=ticket.pk).status == Status.LOADED
        assert KilnTicket.objects.count() == 2

    def it_shows_the_maker_both_tickets_and_sends_no_notice(crew_client, maker, maker_client):
        ticket = _glaze_ticket(maker=maker)
        mail.outbox.clear()

        crew_client.post(
            LOAD,
            {"firing_type": "glaze", "tickets": [ticket.pk], f"pieces-{ticket.pk}": "5", f"pieces-of-{ticket.pk}": "6"},
        )

        rest = _rest_of(ticket)
        mine = maker_client.get(reverse("kiln:mine"), follow=True).content.decode()
        queued = mine[mine.index('data-group="submitted"') : mine.index('data-group="loaded"')]
        loaded = mine[mine.index('data-group="loaded"') :]
        assert f"Ticket {rest.pk}" in queued and f"Ticket {ticket.pk}" not in queued
        assert f"Ticket {ticket.pk}" in loaded
        assert mail.outbox == []
        assert not Notification.objects.exists()
