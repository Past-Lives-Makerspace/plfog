"""Decline orientation requests nobody confirmed in time and release their card holds (#1128, #1469)."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from membership import orientations


class Command(BaseCommand):
    help = (
        "Decline orientation requests nobody confirmed within 72 hours, by their start time or before their card "
        "hold runs out, releasing any hold and emailing the member, then retry any hold Stripe did not release."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        declined, released = orientations.release_unconfirmed_holds()
        self.stdout.write(f"Declined {declined} unconfirmed request(s); released {released} leftover hold(s).")
