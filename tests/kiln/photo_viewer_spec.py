"""Kiln ticket photos open full size in the shared photo viewer (#1364).

Every kiln page that shows a ticket's photo gives it a trigger carrying the ticket's full size
photos in order (never the tiles) and where to start: the detail page's large photo, a My
Tickets cover, the magnifier on a Load the Kiln tile and an Unload row, a firing row's photo,
and a message photo. The viewer itself is drawn once per page by hub/base.html. Opening,
stepping and closing it, and the magnifier leaving a tick alone, are browser behaviour, driven
in tests/e2e/kiln_photo_viewer_spec.py.
"""

from __future__ import annotations

import json
import re

import pytest
from django.urls import reverse
from django.utils import timezone

from kiln.access import kiln_home_url
from kiln.models import KilnFiring, KilnTicket, KilnTicketPhoto
from kiln.services import load_kiln, post_reply
from membership.models import Member
from tests.kiln.conftest import photo_upload
from tests.kiln.factories import KilnTicketFactory, KilnTicketPhotoFactory

pytestmark = pytest.mark.django_db

Status = KilnTicket.Status
HOME = kiln_home_url()


@pytest.fixture(autouse=True)
def _ceramics_guild(kiln_guild):
    """The guild page that holds a member's kiln home."""


def _with_photos(
    maker: Member, status: str = Status.SUBMITTED, count: int = 3
) -> tuple[KilnTicket, list[KilnTicketPhoto]]:
    """A glaze ticket with ``count`` photos, the second of them the cover."""
    ticket = KilnTicketFactory(maker=maker, status=status, firing_type="glaze", submitted_at=timezone.now())
    photos = [KilnTicketPhotoFactory(ticket=ticket, sort_order=i, is_cover=i == 1) for i in range(count)]
    return ticket, photos


def _loaded(by: Member, *tickets: KilnTicket) -> KilnFiring:
    result = load_kiln(firing_type=tickets[0].firing_type, ticket_pks=[t.pk for t in tickets], by=by)
    assert result.firing is not None
    return result.firing


def _triggers(body: str) -> list[tuple[list[str], int]]:
    """Every viewer trigger on the page: its photo URLs and start index, as the viewer reads them."""
    found = re.findall(r'data-photo-viewer="([^"]*)" data-photo-index="(\d+)"', body)
    return [(json.loads(urls.replace("&quot;", '"')), int(index)) for urls, index in found]


def _full(photos: list[KilnTicketPhoto]) -> list[str]:
    return [photo.image.url for photo in photos]


def _assert_one_viewer(body: str) -> None:
    assert body.count("data-photo-viewer-box") == 1


def describe_the_ticket_detail_page():
    def it_opens_the_large_photo_on_the_cover_with_every_photo_full_size(maker, maker_client, crew_client):
        ticket, photos = _with_photos(maker)

        for client in (maker_client, crew_client):
            body = client.get(reverse("kiln:detail", args=[ticket.pk])).content.decode()

            main = body[body.index("data-kiln-gallery-main") - 400 : body.index("data-kiln-gallery-main")]
            assert _triggers(main) == [(_full(photos), 1)]
            assert all(photo.tile.url not in urls for urls, _ in _triggers(body) for photo in photos)
            _assert_one_viewer(body)

    def it_moves_the_start_with_a_strip_tap(maker, maker_client):
        ticket, _ = _with_photos(maker)

        body = maker_client.get(reverse("kiln:detail", args=[ticket.pk])).content.decode()

        assert "$refs.main.dataset.photoIndex = '2'" in body

    def it_offers_no_viewer_trigger_without_photos(maker, maker_client):
        ticket = KilnTicketFactory(maker=maker, status=Status.SUBMITTED)

        body = maker_client.get(reverse("kiln:detail", args=[ticket.pk])).content.decode()

        assert _triggers(body) == [] and "data-kiln-gallery-main" not in body


def describe_my_tickets():
    def it_opens_a_cover_on_the_tickets_photos(maker, maker_client):
        ticket, photos = _with_photos(maker)

        body = maker_client.get(HOME).content.decode()

        assert (_full(photos), 1) in _triggers(body)
        assert f'aria-label="See the photos of ticket {ticket.pk} full screen"' in body
        _assert_one_viewer(body)

    def it_leaves_a_draft_row_as_one_link_to_finish_it(maker, maker_client):
        _with_photos(maker, status=Status.DRAFT)

        body = maker_client.get(HOME).content.decode()

        assert _triggers(body) == [] and "data-kiln-cover-zoom" not in body

    def it_offers_no_trigger_for_a_ticket_without_photos(maker, maker_client):
        KilnTicketFactory(maker=maker, status=Status.SUBMITTED)

        assert _triggers(maker_client.get(HOME).content.decode()) == []


def describe_load_the_kiln():
    def it_puts_a_magnifier_on_each_tile_with_a_photo(maker, crew_client):
        ticket, photos = _with_photos(maker)
        bare = KilnTicketFactory(maker=maker, status=Status.SUBMITTED, firing_type="glaze", submitted_at=timezone.now())

        body = crew_client.get(reverse("kiln:load")).content.decode()

        tile = body[body.index(f'data-ticket="{ticket.pk}"') :]
        tile = tile[: tile.index("</label>")]
        assert _triggers(tile) == [(_full(photos), 1)]
        assert "data-photo-zoom" in tile and 'type="button"' in tile
        assert f'aria-label="See the photos of ticket {ticket.pk} full screen"' in tile
        bare_tile = body[body.index(f'data-ticket="{bare.pk}"') :]
        assert "data-photo-zoom" not in bare_tile[: bare_tile.index("</label>")]
        _assert_one_viewer(body)


def describe_unload():
    def it_puts_a_magnifier_on_each_row_photo(maker, crew, crew_client):
        ticket, photos = _with_photos(maker)
        firing = _loaded(crew, ticket)

        body = crew_client.get(reverse("kiln:unload", args=[firing.pk])).content.decode()

        row = body[body.index(f'data-ticket="{ticket.pk}"') :]
        row = row[: row.index("</label>")]
        assert _triggers(row) == [(_full(photos), 1)] and "data-photo-zoom" in row
        _assert_one_viewer(body)


def describe_a_firings_page():
    def it_opens_a_rows_photo_outside_the_link_to_the_ticket(maker, crew, crew_client):
        ticket, photos = _with_photos(maker)
        firing = _loaded(crew, ticket)

        body = crew_client.get(reverse("kiln:firing", args=[firing.pk])).content.decode()

        row = body[body.index(f'data-ticket="{ticket.pk}"') :]
        row = row[: row.index("</li>")]
        assert _triggers(row) == [(_full(photos), 1)]
        link = row[row.index("<a ") :]
        assert f'href="{reverse("kiln:detail", args=[ticket.pk])}"' in link and "data-photo-viewer" not in link
        assert row.index("data-kiln-cover-zoom") < row.index("<a ")
        _assert_one_viewer(body)


def describe_a_message_photo():
    def it_opens_the_photo_full_size(maker, crew, crew_client):
        ticket, _ = _with_photos(maker)
        post_reply(ticket, author=crew, body="See the foot.", photo=photo_upload())
        reply = ticket.replies.get()

        body = crew_client.get(reverse("kiln:detail", args=[ticket.pk])).content.decode()

        message = body[body.index(f'data-reply="{reply.pk}"') :]
        assert _triggers(message[: message.index("</li>")]) == [([reply.image.url], 0)]
