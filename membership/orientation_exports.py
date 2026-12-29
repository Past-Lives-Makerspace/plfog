"""CSV exports for the orientations dashboard (mirrors ``classes/exports.py``) and the discounts report (#1856)."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, cast

from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone

from core.csv_cells import neutralise_formula

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from membership.models import OrientationBooking

ORIENTATIONS_CSV_HEADERS = [
    "Member",
    "Guild",
    "Type",
    "Orientor",
    "When",
    "Status",
    "Completed",
    "Oriented by",
    "Requested at",
    "Paid",
    "Refund status",
]


DISCOUNTS_CSV_HEADERS = [
    "Date",
    "Member",
    "Orientation",
    "Guild",
    "Discount type",
    "Regular price",
    "Paid",
    "Discount",
    "Status",
]


class _Echo:
    """File-like object whose ``write()`` returns the payload (for StreamingHttpResponse)."""

    def write(self, value: str) -> str:
        return value


def stream_orientations_csv(bookings: QuerySet[OrientationBooking]) -> StreamingHttpResponse:
    """Stream an (already filtered) orientation-booking queryset as a CSV download."""
    pseudo = _Echo()
    writer = csv.writer(pseudo)
    bookings = (
        bookings.select_related(
            "slot",
            "slot__orienter",
            "guild",
            "member",
            "oriented_by",
            "orientation_type__guild",
            "orientation_type__equipment",
        )
        .prefetch_related("refunds")
        .order_by("-slot__starts_at")
    )

    def iter_rows() -> Iterator[str]:
        yield writer.writerow(ORIENTATIONS_CSV_HEADERS)
        for booking in bookings.iterator(chunk_size=500):
            yield writer.writerow(
                [
                    # Typed by anyone who books a class, or by staff for a visitor (#1893).
                    neutralise_formula(booking.member.staff_label),
                    neutralise_formula(booking.orientation_type.owner_name),
                    neutralise_formula(booking.orientation_type.name),
                    neutralise_formula(booking.slot.orienter.staff_label) if booking.slot.orienter is not None else "",
                    booking.slot.starts_at.strftime("%Y-%m-%d %H:%M"),
                    booking.get_status_display(),
                    "yes" if booking.is_completed else "no",
                    neutralise_formula(booking.oriented_by.staff_label) if booking.oriented_by is not None else "",
                    booking.requested_at.strftime("%Y-%m-%d %H:%M"),
                    f"{booking.amount_paid_cents / 100:.2f}" if booking.amount_paid_cents else "",
                    booking.refund_state if booking.amount_paid_cents else "",
                ]
            )

    response = StreamingHttpResponse(iter_rows(), content_type="text/csv")
    stamp = timezone.now().strftime("%Y%m%d")
    response["Content-Disposition"] = f'attachment; filename="orientations-{stamp}.csv"'
    return response


def _dollars(cents: int) -> str:
    """Cents as a plain number a spreadsheet can sum: "1240.00"."""
    return f"{cents / 100:.2f}"


def discounts_csv(bookings: Iterable[OrientationBooking], file_stamp: str) -> HttpResponse:
    """The discounts report's bookings as a CSV named for its period: ``orientation-discounts-2026-12.csv``.

    ``bookings`` carry what :meth:`~membership.models.OrientationBookingQuerySet.discounted` adds. Member,
    orientation and guild names are typed by people, so each goes through ``neutralise_formula``.
    """
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="orientation-discounts-{file_stamp}.csv"'
    writer = csv.writer(response)
    writer.writerow(DISCOUNTS_CSV_HEADERS)
    for booking in bookings:
        writer.writerow(
            [
                timezone.localtime(booking.discounted_at).strftime("%Y-%m-%d"),  # type: ignore[attr-defined]
                neutralise_formula(booking.member.staff_label),
                neutralise_formula(booking.report_name),
                neutralise_formula(booking.owner_name),  # type: ignore[attr-defined]
                booking.discount_label,
                _dollars(cast(int, booking.regular_price_cents)),
                _dollars(booking.amount_paid_cents),
                _dollars(booking.discount_cents),  # type: ignore[attr-defined]
                booking.get_status_display(),
            ]
        )
    return response
