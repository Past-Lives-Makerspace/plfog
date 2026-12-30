"""How many sales made on this site recorded no source, month by month (read only; 2026-12-29).

A confirmed sign-up with no ``came_from_source``, ``came_from_site`` or ``came_via`` is one the portal
cannot credit to any marketing. "Email seen before" counts the ones whose email is on an older sign-up:
a returning buyer, whose source was most likely lost to an ended session rather than never there.
Run it before and after the 90-day cookie (``core.visit_source``) to see whether the gap closes.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef
from django.db.models.functions import TruncMonth

from classes.models import Registration

_ROW = "{:<7}{:>11}{:>11}{:>29}"


class Command(BaseCommand):
    help = "Count confirmed site sign-ups with no recorded source, by month, and how many came from a known email."

    def handle(self, *args: Any, **options: Any) -> None:
        older = Registration.objects.filter(
            email__iexact=OuterRef("email"), registered_at__lt=OuterRef("registered_at")
        )
        rows = (
            Registration.objects.filter(status=Registration.Status.CONFIRMED, source=Registration.Source.SITE)
            .annotate(month=TruncMonth("registered_at"), seen_before=Exists(older))
            .values_list("month", "came_from_source", "came_from_site", "came_via", "seen_before")
        )
        months: dict[str, list[int]] = {}
        for month, source, site, via, seen_before in rows:
            counts = months.setdefault(f"{month:%Y-%m}", [0, 0, 0])
            counts[0] += 1
            if not (source or site or via):
                counts[1] += 1
                counts[2] += int(seen_before)
        if not months:
            self.stdout.write("No confirmed sign-ups made on this site yet.")
            return
        self.stdout.write(_ROW.format("month", "confirmed", "no source", "of those, email seen before"))
        for month in sorted(months):
            self.stdout.write(_ROW.format(month, *months[month]))
        self.stdout.write(_ROW.format("total", *(sum(column) for column in zip(*months.values(), strict=True))))
