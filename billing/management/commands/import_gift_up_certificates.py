"""Import the gift certificates bought on Gift Up, the gift card shop before the portal's (#1931).

Reads a CSV and lists what it would add and every row it refuses, with the reason. Nothing is written without
``--write``, and one refused row stops the whole write. A code already imported is skipped, so running it twice adds
nothing twice. Each certificate is dated the day it is imported. Nobody is emailed, and nothing is posted.

:data:`COLUMNS` awaits the real export: Gift Up's file has not arrived, so its headings are placeholders of ours, not
Gift Up's. When it does, change them there and nowhere else. Nothing is assumed about a code beyond letters and digits,
with or without spaces and dashes.

    python manage.py import_gift_up_certificates codes.csv
    python manage.py import_gift_up_certificates codes.csv --write
"""

from __future__ import annotations

import csv
import re
from argparse import ArgumentParser
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from billing.gift_certificates import CONTROL_CHARACTERS, normalize_code
from billing.models import GiftCertificate, dollars_label

#: The file's headings, by what the import reads from each. Placeholders until the real export arrives.
COLUMNS = {
    "code": "Code",
    "balance": "Balance",
    "buyer_name": "Buyer Name",
    "buyer_email": "Buyer Email",
    "recipient_name": "Recipient Name",
    "recipient_email": "Recipient Email",
}

_MONEY = re.compile(r"\$?(?P<dollars>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<cents>\d{1,2}))?")


class RowRefusedError(Exception):
    """A row that cannot be imported; ``str()`` is the reason."""


@dataclass
class ImportPlan:
    """What a file would do, by its line numbers."""

    adding: list[tuple[int, GiftCertificate]] = field(default_factory=list)
    already: list[int] = field(default_factory=list)
    refused: list[tuple[int, str]] = field(default_factory=list)


class Command(BaseCommand):
    help = "Import gift certificates bought on Gift Up from a CSV (#1931). Lists them; add --write to import."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("csv_path", help="The CSV of certificates, one row each.")
        parser.add_argument("--write", action="store_true", help="Import them. Without it nothing changes.")

    def handle(self, *args: Any, **options: Any) -> None:
        with open(options["csv_path"], encoding="utf-8-sig", newline="") as file, transaction.atomic():
            try:
                plan = read_plan(file)
            except UnicodeDecodeError as exc:
                raise CommandError("The file is not UTF-8. Save it as CSV UTF-8 and run this again.") from exc
            self._list(plan)
            total = dollars_label(sum(certificate.amount_cents for _line, certificate in plan.adding))
            summary = f"{len(plan.adding)} to add ({total}), {len(plan.already)} already imported, {len(plan.refused)} refused."
            if not options["write"]:
                self.stdout.write(f"{summary} Nothing was written. Add --write to import.")
                return
            if plan.refused:
                raise CommandError(f"{summary} Nothing was written: fix or take out the refused rows first.")
            for _line, certificate in plan.adding:
                certificate.add_imported()
        self.stdout.write(self.style.SUCCESS(f"Imported {len(plan.adding)} ({total}). {summary}"))

    def _list(self, plan: ImportPlan) -> None:
        """Each row by its line. A code is money, so only its last four characters are printed."""
        for line, certificate in plan.adding:
            self.stdout.write(f"  line {line}: add {certificate.amount_display}, code ending {certificate.code[-4:]}")
        for line in plan.already:
            self.stdout.write(f"  line {line}: already imported, skipped")
        for line, reason in plan.refused:
            self.stdout.write(self.style.ERROR(f"  line {line}: refused, {reason}"))


def read_plan(file: Any) -> ImportPlan:
    """What importing ``file`` would add, skip and refuse. Writes nothing.

    Raises:
        CommandError: If a heading in :data:`COLUMNS` is missing.
    """
    reader = csv.DictReader(file)
    missing = [heading for heading in COLUMNS.values() if heading not in (reader.fieldnames or [])]
    if missing:
        raise CommandError(f"The file has no column named {', '.join(missing)}.")
    plan = ImportPlan()
    seen: dict[str, int] = {}
    for row in reader:
        line = reader.line_num
        try:
            certificate = _certificate(row)
            if certificate.code in seen:
                raise RowRefusedError(f"its code reads the same as line {seen[certificate.code]}'s")
            seen[certificate.code] = line
            if _is_imported(certificate):
                plan.already.append(line)
            else:
                plan.adding.append((line, certificate))
        except RowRefusedError as exc:
            plan.refused.append((line, str(exc)))
    return plan


def _certificate(row: dict[Any, Any]) -> GiftCertificate:
    """The unsaved certificate of one row. Gift Up let people buy for themselves, so with no recipient it is the buyer's.

    Raises:
        RowRefusedError: If the row cannot be one.
    """
    if None in row:
        raise RowRefusedError("it has more cells than the headings")
    cells = {name: (row[heading] or "").strip() for name, heading in COLUMNS.items()}
    if not cells["buyer_name"]:
        raise RowRefusedError("it names no buyer")
    for name in ("buyer_name", "recipient_name"):
        if CONTROL_CHARACTERS.search(cells[name]):
            raise RowRefusedError(f"{COLUMNS[name]} holds a line break or another character that does not print")
    certificate = GiftCertificate(
        source=GiftCertificate.Source.GIFT_UP,
        code=_code(cells["code"]),
        amount_cents=_cents(cells["balance"]),
        buyer_name=cells["buyer_name"],
        buyer_email=cells["buyer_email"],
        from_name=cells["buyer_name"][:60],
        recipient_name=cells["recipient_name"] or cells["buyer_name"],
        recipient_email=cells["recipient_email"],
    )
    # An address may be blank: the import emails nobody.
    blank = {name for name in ("buyer_email", "recipient_email") if not cells[name]}
    try:
        certificate.clean_fields(exclude=blank)
    except ValidationError as exc:
        reasons = [f"{name.replace('_', ' ')}: {' '.join(found)}" for name, found in exc.message_dict.items()]
        raise RowRefusedError("; ".join(reasons)) from exc
    return certificate


def _code(typed: str) -> str:
    """A code as :func:`~billing.gift_certificates.normalize_code` reads it when someone types it."""
    if not typed:
        raise RowRefusedError("it has no code")
    letters = re.sub(r"[\s-]", "", typed)
    if not (letters.isascii() and letters.isalnum()):
        raise RowRefusedError("its code holds something other than letters, digits, spaces and dashes")
    return normalize_code(typed)


def _cents(typed: str) -> int:
    money = _MONEY.fullmatch(typed)
    if money is None:
        raise RowRefusedError(f'its balance "{typed}" is not an amount like 25.00')
    cents = int(money["dollars"].replace(",", "")) * 100 + int((money["cents"] or "").ljust(2, "0"))
    if not cents:
        raise RowRefusedError("nothing is left on it")
    return cents


def _is_imported(certificate: GiftCertificate) -> bool:
    """Whether this very certificate is on file already.

    Raises:
        RowRefusedError: If its code belongs to another one, so typing it could mean either.
    """
    held = GiftCertificate.objects.filter(code=certificate.code).first()
    if held is None:
        return False
    if not held.is_imported:
        raise RowRefusedError("its code reads the same as one the portal sold")
    if held.amount_cents != certificate.amount_cents:
        raise RowRefusedError(f"its code was already imported with {held.amount_display} on it")
    return True
