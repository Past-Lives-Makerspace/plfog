"""BDD specs for the pieces admin (#1484): an admin finds any piece and hides it."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from sell.models import Piece
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

CHANGELIST = "/admin/sell/piece/"


def describe_PieceAdmin():
    def it_lists_every_piece(client: Client):
        User.objects.create_superuser(username="admin", password="pass", email="admin@example.com")
        client.login(username="admin", password="pass")
        PieceFactory(title="Brindlecup")
        assert "Brindlecup" in client.get(CHANGELIST).content.decode()

    def it_hides_any_piece(client: Client):
        User.objects.create_superuser(username="admin", password="pass", email="admin@example.com")
        client.login(username="admin", password="pass")
        pieces = [PieceFactory(), PieceFactory()]
        response = client.post(
            CHANGELIST, {"action": "hide_pieces", "_selected_action": [p.pk for p in pieces]}, follow=True
        )
        assert "Hid 2 pieces." in response.content.decode()
        assert all(p.status == Piece.Status.HIDDEN for p in Piece.objects.all())

    def it_marks_a_hidden_piece_changed(client: Client):
        User.objects.create_superuser(username="admin", password="pass", email="admin@example.com")
        client.login(username="admin", password="pass")
        piece = PieceFactory()
        before = piece.updated_at
        client.post(CHANGELIST, {"action": "hide_pieces", "_selected_action": [piece.pk]})
        piece.refresh_from_db()
        assert piece.updated_at > before

    def it_says_one_piece_in_the_singular(client: Client):
        User.objects.create_superuser(username="admin", password="pass", email="admin@example.com")
        client.login(username="admin", password="pass")
        piece = PieceFactory()
        response = client.post(CHANGELIST, {"action": "hide_pieces", "_selected_action": [piece.pk]}, follow=True)
        assert "Hid 1 piece." in response.content.decode()
