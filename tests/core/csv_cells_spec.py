"""The one rule for text a spreadsheet would run (#1897), and the exports that share it."""

from __future__ import annotations

import csv
import io
from typing import Any

import pytest

from core.csv_cells import neutralise_formula
from membership.models import OrientationBooking
from tests.membership.factories import MemberFactory, OrientationBookingFactory, OrientationSlotFactory

_FORMULA = '=HYPERLINK("https://example.com","Click")'


@pytest.mark.parametrize("lead", ["=", "+", "-", "@", "\t", "\r"])
def it_makes_a_cell_that_would_run_open_as_text(lead: str):
    assert neutralise_formula(f"{lead}SUM(1)") == f"'{lead}SUM(1)"


def it_leaves_other_text_alone():
    assert [neutralise_formula(text) for text in ("", "Ana = Bo", "3 + 4")] == ["", "Ana = Bo", "3 + 4"]


def it_is_the_rule_every_export_that_had_its_own_uses():
    from hq import exports as hq_exports
    from membership import cubby_exports

    assert hq_exports.neutralise_formula is cubby_exports.neutralise_formula is neutralise_formula


@pytest.mark.django_db
def it_covers_every_name_in_the_orientations_export():
    from membership.orientation_exports import stream_orientations_csv

    member, orientor = (MemberFactory(full_legal_name=name, preferred_name="") for name in (_FORMULA, "+orientor"))
    booking = OrientationBookingFactory(
        member=member, slot=OrientationSlotFactory(orienter=orientor), oriented_by=orientor, amount_paid_cents=4000
    )
    kind: Any = booking.orientation_type
    type(kind).objects.filter(pk=kind.pk).update(name="@type")
    type(kind.guild).objects.filter(pk=kind.guild_id).update(name="-Guild")
    response = stream_orientations_csv(OrientationBooking.objects.filter(pk=booking.pk))
    [_header, row] = csv.reader(io.StringIO(b"".join(response.streaming_content).decode()))  # type: ignore[arg-type]
    assert row[:4] == [f"'{_FORMULA}", "'-Guild", "'@type", "'+orientor"]
    assert (row[7], row[9]) == ("'+orientor", "40.00")
