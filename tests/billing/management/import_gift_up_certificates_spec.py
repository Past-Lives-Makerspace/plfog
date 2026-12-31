"""#1931: the one import of Gift Up's certificates. A dry run unless told to write, and all or nothing."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

import pytest
from django.core import mail
from django.core.management import CommandError, call_command
from django.utils import timezone

from billing.management.commands.import_gift_up_certificates import COLUMNS
from billing.models import Credit, GiftCertificate
from core.models import EventDelivery, SiteActivity

pytestmark = pytest.mark.django_db

_ROW = {
    "code": "FERN-4821-KQ7",
    "balance": "$1,050.25",
    "buyer_name": "Pimsleur Quaintance",
    "buyer_email": "pim@example.com",
    "recipient_name": "Odalys Fernwhistle",
    "recipient_email": "odalys@example.com",
}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "codes.csv"


def _file(path: Path, *rows: dict[str, str], extra: str = "") -> None:
    """A CSV with a row per dict, each :data:`_ROW` with what it changes."""
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(COLUMNS.values())
    for row in rows:
        writer.writerow([{**_ROW, **row}[name] for name in COLUMNS])
    path.write_text(text.getvalue() + extra, encoding="utf-8-sig")


def _run(path: Path, *flags: str) -> str:
    out = io.StringIO()
    call_command("import_gift_up_certificates", str(path), *flags, stdout=out)
    return out.getvalue()


def _portal(code: str) -> GiftCertificate:
    return GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Tamsin Holloway",
        recipient_email="tamsin@example.com",
        from_name="Jordan",
        buyer_name="Jordan Merriweather",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=timezone.now(),
    )


def describe_a_dry_run():
    def it_lists_what_it_would_add_and_every_row_it_refuses_and_writes_nothing(path: Path):
        _file(path, {}, {"code": "WILL0W99", "balance": "7.5"}, {"code": "ASH11111", "balance": "0.00"})

        out = _run(path)

        assert "line 2: add $1050.25, code ending 1KQ7" in out
        assert "line 3: add $7.50, code ending 0W99" in out
        assert "line 4: refused, nothing is left on it" in out
        assert "2 to add ($1,057.75), 0 already imported, 1 refused. Nothing was written." in out
        assert "FERN4821KQ7" not in out and "Quaintance" not in out  # a code is money, and logs keep names
        assert not GiftCertificate.objects.exists()
        assert not Credit.objects.exists()


def describe_writing():
    def it_imports_each_certificate_dated_today_with_the_line_its_code_holds(path: Path):
        _file(path, {})
        before = timezone.now()

        out = _run(path, "--write")

        certificate = GiftCertificate.objects.get()
        assert (certificate.source, certificate.code, certificate.amount_cents) == ("gift_up", "FERN4821KQ7", 105025)
        assert (certificate.buyer_name, certificate.from_name, certificate.recipient_name) == (
            "Pimsleur Quaintance",
            "Pimsleur Quaintance",
            "Odalys Fernwhistle",
        )
        assert (certificate.buyer_email, certificate.recipient_email) == ("pim@example.com", "odalys@example.com")
        assert certificate.issued_at is not None and certificate.issued_at >= before
        assert certificate.stripe_payment_id == ""
        line = Credit.objects.get()
        assert (line.kind, line.amount, line.member, line.certificate) == ("imported", 105025, None, certificate)
        assert "Imported 1 ($1,050.25)." in out

    def it_adds_nothing_twice(path: Path):
        _file(path, {}, {"code": "WILLOW99"})
        _run(path, "--write")

        out = _run(path, "--write")

        assert "line 2: already imported, skipped" in out and "0 to add ($0.00), 2 already imported" in out
        assert (GiftCertificate.objects.count(), Credit.objects.count()) == (2, 2)

    def it_writes_nothing_at_all_when_one_row_is_refused(path: Path):
        _file(path, {}, {"code": "WILLOW99", "balance": "lots"})

        with pytest.raises(CommandError, match="1 refused. Nothing was written: fix or take out the refused rows"):
            _run(path, "--write")

        assert not GiftCertificate.objects.exists()

    def it_tells_nobody(path: Path, django_capture_on_commit_callbacks: Any):
        _file(path, {}, {"code": "WILLOW99"})
        activity = SiteActivity.objects.count()

        with django_capture_on_commit_callbacks(execute=True) as queued:
            _run(path, "--write")

        assert GiftCertificate.objects.count() == 2
        assert mail.outbox == []
        assert not EventDelivery.objects.exists()
        assert SiteActivity.objects.count() == activity  # the activity feed, which is also what posts to Discord
        assert queued == []  # no email, Discord post or other task is waiting

    def it_makes_it_the_buyers_own_when_nobody_else_is_named_and_needs_no_address(path: Path):
        _file(path, {"recipient_name": "", "recipient_email": "", "buyer_email": ""})
        _run(path, "--write")
        certificate = GiftCertificate.objects.get()
        assert (certificate.recipient_name, certificate.buyer_email) == ("Pimsleur Quaintance", "")


def describe_a_row_it_refuses():
    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"code": " "}, "it has no code"),
            ({"code": "1.23E+12"}, "its code holds something other than letters, digits, spaces and dashes"),
            ({"code": "FÉRN4821"}, "its code holds something other than letters, digits, spaces and dashes"),
            ({"code": "- -"}, "its code holds something other than letters, digits, spaces and dashes"),
            ({"code": "A" * 41}, "code: Ensure this value has at most 40 characters"),
            ({"balance": ""}, 'its balance "" is not an amount like 25.00'),
            ({"balance": "-5.00"}, 'its balance "-5.00" is not an amount like 25.00'),
            ({"balance": "25,00"}, 'its balance "25,00" is not an amount like 25.00'),
            ({"balance": "0"}, "nothing is left on it"),
            ({"buyer_name": ""}, "it names no buyer"),
            ({"recipient_email": "nowhere"}, "recipient email: Enter a valid email address."),
        ],
    )
    def it_says_why(path: Path, change: dict[str, str], reason: str):
        _file(path, change)
        assert f"line 2: refused, {reason}" in _run(path)

    @pytest.mark.parametrize("name", ["buyer_name", "recipient_name"])
    @pytest.mark.parametrize("bad", ["\n", "\r\n", "\t", "\x07", "\x85", "\u2028"])
    def it_refuses_a_name_with_a_line_break_or_another_control_character(path: Path, name: str, bad: str):
        _file(path, {name: f"Pim{bad}Quaintance"})
        reason = f"{COLUMNS[name]} holds a line break or another character that does not print"
        assert re.search(rf"line \d+: refused, {reason}", _run(path))
        with pytest.raises(CommandError, match="1 refused. Nothing was written"):
            _run(path, "--write")
        assert not GiftCertificate.objects.exists()

    def it_refuses_two_codes_in_the_file_that_read_alike(path: Path):
        _file(path, {"code": "WREN2468"}, {"code": "pl-wren-2468"})
        assert "line 3: refused, its code reads the same as line 2's" in _run(path)

    def it_refuses_a_code_that_reads_like_one_the_portal_sold(path: Path):
        _portal("PL-WREN-2468")
        _file(path, {"code": "wren2468"})
        assert "line 2: refused, its code reads the same as one the portal sold" in _run(path)

    def it_refuses_a_code_already_imported_with_another_amount(path: Path):
        _file(path, {"balance": "20"})
        _run(path, "--write")
        _file(path, {"balance": "30"})
        assert "line 2: refused, its code was already imported with $20 on it" in _run(path)

    def it_refuses_a_row_an_unquoted_comma_pushed_along(path: Path):
        _file(path, extra="FERN4821KQ7,1,050.25,Pim,pim@example.com,Odalys,odalys@example.com\n")
        assert "line 2: refused, it has more cells than the headings" in _run(path)

    def it_stops_at_a_file_without_the_columns(path: Path):
        path.write_text("Code,Amount\nFERN4821KQ7,5\n", encoding="utf-8")
        with pytest.raises(CommandError, match="The file has no column named Balance, Buyer Name"):
            _run(path)

    @pytest.mark.parametrize("encoding", ["cp1252", "utf-16"])
    @pytest.mark.parametrize("flags", [[], ["--write"]])
    def it_stops_at_a_file_that_is_not_utf_8(path: Path, encoding: str, flags: list[str]):
        _file(path, {}, {"code": "WILL0W99", "buyer_name": "Zoë Quaintance"})
        path.write_bytes(path.read_text(encoding="utf-8-sig").encode(encoding))
        with pytest.raises(CommandError, match="The file is not UTF-8. Save it as CSV UTF-8 and run this again."):
            _run(path, *flags)
        assert not GiftCertificate.objects.exists()

    def it_reads_an_accented_name_from_a_utf_8_file(path: Path):
        _file(path, {"buyer_name": "Zoë Quaintance"})
        _run(path, "--write")
        assert GiftCertificate.objects.get().buyer_name == "Zoë Quaintance"

    def it_stops_at_an_empty_file(path: Path):
        path.write_text("", encoding="utf-8")
        with pytest.raises(CommandError, match="The file has no column named Code"):
            _run(path)
