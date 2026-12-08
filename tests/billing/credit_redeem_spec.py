"""BDD specs for a member's credit and Redeem a Code (#1490 part 3).

A member's credit is one dollar balance and an hours balance per item, read from the ledger.
Redeeming a code moves everything the code still holds onto the member, once, under the
certificate's row lock; every code that matches nothing gets one identical refusal and counts
against a per member cap.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing import gift_certificates
from billing.exceptions import GiftCodeNotFoundError, GiftCodeTriesExceededError, GiftCodeUsedError
from billing.forms import RedeemCodeForm
from billing.models import Credit, CreditSummary, GiftCertificate, HoursBalance, dollars_label, hours_label
from membership.models import Member
from tests.membership.factories import EquipmentFactory, GuildFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    cache.clear()


def _member(username: str = "redeemer") -> Member:
    member: Member = User.objects.create_user(username=username).member
    return member


def _issued(code: str = "PL-7KQ4-M2XD", amount_cents: int = 5000, **fields: Any) -> GiftCertificate:
    values: dict[str, Any] = {
        "amount_cents": amount_cents,
        "recipient_name": "Sam Okafor",
        "recipient_email": "sam@example.com",
        "message": "For the mugs you keep promising me.",
        "from_name": "Jordan",
        "buyer_name": "Jordan Lee",
        "buyer_email": "jordan@example.com",
        "code": code,
        "issued_at": timezone.now(),
        **fields,
    }
    certificate = GiftCertificate.objects.create(**values)
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=amount_cents, certificate=certificate, kind=Credit.Kind.BOUGHT
    )
    return certificate


def _hours(member: Member, minutes: int, kind: str = Credit.Kind.GRANTED, **fields: Any) -> Credit:
    equipment = fields.pop("equipment", None) or EquipmentFactory()
    return Credit.objects.create(
        unit=Credit.Unit.HOURS, amount=minutes, member=member, equipment=equipment, kind=kind, **fields
    )


def describe_normalize_code():
    @pytest.mark.parametrize("typed", ["PL-7KQ4-M2XD", "pl 7kq4 m2xd", "7kq4m2xd", " PL7KQ4M2XD ", "pl-7kq4-m2xd"])
    def it_reads_any_spelling_as_the_stored_code(typed: str):
        assert gift_certificates.normalize_code(typed) == "PL-7KQ4-M2XD"

    def it_leaves_a_wrong_length_as_typed_upper_cased():
        assert gift_certificates.normalize_code("pl-7kq4") == "PL7KQ4"


def describe_find_code():
    def it_finds_an_issued_certificate_however_it_is_typed():
        certificate = _issued()
        assert gift_certificates.find_code(_member(), "pl 7kq4 m2xd") == certificate

    def it_gives_every_miss_the_same_message():
        _issued()
        member = _member()
        messages = set()
        for typed in ("PL-7KQ4-M2XA", "PL-ZZZZ-ZZZZ", "hello"):
            with pytest.raises(GiftCodeNotFoundError) as caught:
                gift_certificates.find_code(member, typed)
            messages.add(str(caught.value))
        assert messages == {"That code does not match a gift certificate. Check it against the email and try again."}

    def it_never_finds_a_pending_certificate():
        GiftCertificate.objects.create(
            amount_cents=5000,
            recipient_name="Sam",
            recipient_email="sam@example.com",
            from_name="Jordan",
            buyer_name="Jordan",
            buyer_email="jordan@example.com",
        )
        with pytest.raises(GiftCodeNotFoundError):
            gift_certificates.find_code(_member(), "")

    def it_refuses_every_code_once_a_member_has_missed_too_often():
        certificate = _issued()
        member = _member()
        for _ in range(gift_certificates.MISS_HOURLY_LIMIT):
            with pytest.raises(GiftCodeNotFoundError):
                gift_certificates.find_code(member, "PL-AAAA-AAAA")
        with pytest.raises(GiftCodeTriesExceededError) as caught:
            gift_certificates.find_code(member, certificate.code)
        assert str(caught.value) == "Too many codes that did not match. Wait an hour, then try again."

    def it_counts_misses_per_member():
        certificate = _issued()
        guesser = _member("guesser")
        for _ in range(gift_certificates.MISS_HOURLY_LIMIT):
            with pytest.raises(GiftCodeNotFoundError):
                gift_certificates.find_code(guesser, "PL-AAAA-AAAA")
        assert gift_certificates.find_code(_member("someone_else"), certificate.code) == certificate

    def it_never_counts_a_code_that_matched():
        certificate = _issued()
        member = _member()
        for _ in range(gift_certificates.MISS_HOURLY_LIMIT + 1):
            gift_certificates.find_code(member, certificate.code)


def describe_preview_code():
    def it_shows_what_the_code_holds_and_who_it_is_from():
        _issued()
        preview = gift_certificates.preview_code(_member(), "PL-7KQ4-M2XD")
        assert (preview.code, preview.from_name, preview.cents, preview.amount) == (
            "PL-7KQ4-M2XD",
            "Jordan",
            5000,
            "$50.00",
        )

    def it_moves_nothing():
        certificate = _issued()
        gift_certificates.preview_code(_member(), certificate.code)
        assert Credit.objects.count() == 1

    def it_refuses_a_code_already_redeemed():
        certificate = _issued()
        gift_certificates.redeem(_member("first"), certificate.code)
        with pytest.raises(GiftCodeUsedError):
            gift_certificates.preview_code(_member("second"), certificate.code)


def describe_redeem():
    def it_moves_the_whole_balance_onto_the_member():
        certificate = _issued()
        member = _member()

        line = gift_certificates.redeem(member, "pl7kq4m2xd")

        assert (line.member, line.certificate, line.amount, line.kind) == (member, certificate, 5000, "redeemed")
        assert Credit.objects.dollar_balance(member) == 5000
        assert Credit.objects.code_balance(certificate) == 0

    def it_writes_the_move_as_two_lines_that_cancel_out():
        certificate = _issued()
        gift_certificates.redeem(_member(), certificate.code)
        redeemed = Credit.objects.filter(kind=Credit.Kind.REDEEMED).order_by("amount")
        assert [(line.amount, line.member_id is None) for line in redeemed] == [(-5000, True), (5000, False)]

    def it_refuses_a_second_redeem_by_the_same_member():
        certificate = _issued()
        member = _member()
        gift_certificates.redeem(member, certificate.code)
        with pytest.raises(GiftCodeUsedError) as caught:
            gift_certificates.redeem(member, certificate.code)
        assert "already been redeemed" in str(caught.value)
        assert Credit.objects.dollar_balance(member) == 5000

    def it_refuses_a_second_redeem_by_anyone_else():
        certificate = _issued()
        gift_certificates.redeem(_member("first"), certificate.code)
        second = _member("second")
        with pytest.raises(GiftCodeUsedError):
            gift_certificates.redeem(second, certificate.code)
        assert Credit.objects.dollar_balance(second) == 0

    def it_refuses_a_code_that_matches_nothing():
        with pytest.raises(GiftCodeNotFoundError):
            gift_certificates.redeem(_member(), "PL-AAAA-AAAA")

    def it_adds_to_what_the_member_already_holds():
        member = _member()
        gift_certificates.redeem(member, _issued("PL-AAAA-BBBB", 2500).code)
        gift_certificates.redeem(member, _issued("PL-CCCC-DDDD", 10000).code)
        assert Credit.objects.dollar_balance(member) == 12500

    @pytest.mark.postgres_only
    def it_reads_the_balance_under_the_certificate_row_lock():
        certificate = _issued()
        with CaptureQueriesContext(connection) as queries:
            gift_certificates.redeem(_member(), certificate.code)
        locked = [query["sql"] for query in queries if "FOR UPDATE" in query["sql"]]
        assert len(locked) == 1
        assert "billing_giftcertificate" in locked[0]


def describe_the_owner_constraint():
    def it_lets_a_members_dollar_line_name_the_code_it_came_from():
        certificate = _issued()
        line = Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=100, member=_member(), certificate=certificate, kind=Credit.Kind.REDEEMED
        )
        assert line.pk is not None

    def it_refuses_an_hours_line_that_names_a_certificate():
        with pytest.raises(IntegrityError), transaction.atomic():
            Credit.objects.create(
                unit=Credit.Unit.HOURS,
                amount=60,
                member=_member(),
                equipment=EquipmentFactory(),
                certificate=_issued(),
                kind=Credit.Kind.GRANTED,
            )

    def it_refuses_a_line_with_no_owner():
        with pytest.raises(IntegrityError), transaction.atomic():
            Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=100, kind=Credit.Kind.REDEEMED)

    def it_keeps_a_members_line_out_of_the_codes_balance():
        certificate = _issued()
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=700, member=_member(), certificate=certificate, kind=Credit.Kind.REDEEMED
        )
        assert Credit.objects.code_balance(certificate) == 5000


def describe_a_members_balances():
    def it_sums_only_the_members_dollar_lines():
        member = _member()
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=4000, member=member, kind=Credit.Kind.REDEEMED, certificate=_issued()
        )
        _hours(member, 120)
        _issued("PL-ZZZZ-YYYY")
        assert Credit.objects.dollar_balance(member) == 4000

    def it_reads_zero_with_no_lines():
        assert Credit.objects.dollar_balance(_member()) == 0

    def it_lists_hours_above_zero_per_item_by_name():
        member = _member()
        laser = EquipmentFactory(name="Laser Engraver")
        cnc = EquipmentFactory(name="ShopBot CNC")
        lathe = EquipmentFactory(name="Lathe")
        _hours(member, 90, equipment=laser)
        _hours(member, 120, equipment=cnc)
        _hours(member, 60, equipment=lathe)
        _hours(member, -60, kind=Credit.Kind.TAKEN_BACK, equipment=lathe)
        _hours(_member("other"), 300, equipment=lathe)

        balances = Credit.objects.hours_by_item(member)

        assert [(balance.equipment.name, balance.label) for balance in balances] == [
            ("Laser Engraver", "1.5 hrs"),
            ("ShopBot CNC", "2 hrs"),
        ]

    def it_reads_any_number_of_items_in_two_queries():
        member = _member()
        for _ in range(4):
            _hours(member, 60, equipment=EquipmentFactory(guild=GuildFactory()))
        with CaptureQueriesContext(connection) as queries:
            balances = Credit.objects.hours_by_item(member)
            [balance.equipment.guild.name for balance in balances]
        assert len(queries) == 2

    def it_summarises_dollars_and_hours():
        member = _member()
        gift_certificates.redeem(member, _issued().code)
        _hours(member, 120)
        summary = Credit.objects.summary_for(member)
        assert (summary.dollars_cents, len(summary.hours), summary.has_any) == (5000, 1, True)


def describe_credit_summary():
    def it_sets_the_big_number_in_two_parts():
        summary = CreditSummary(dollars_cents=123456, hours=[])
        assert (summary.dollars, summary.dollars_whole, summary.dollars_cents_part) == ("$1,234.56", "$1,234", ".56")

    def it_drops_whole_cents_from_the_sidebar_pill():
        assert CreditSummary(dollars_cents=4000, hours=[]).pill == "$40 credit"
        assert CreditSummary(dollars_cents=4050, hours=[]).pill == "$40.50 credit"

    def it_has_nothing_with_no_dollars_and_no_hours():
        assert CreditSummary(dollars_cents=0, hours=[]).has_any is False

    def it_has_something_with_hours_alone():
        balance = HoursBalance(equipment=EquipmentFactory(), minutes=30)
        assert CreditSummary(dollars_cents=0, hours=[balance]).has_any is True


def describe_labels():
    @pytest.mark.parametrize(("minutes", "label"), [(60, "1 hr"), (30, "0.5 hrs"), (90, "1.5 hrs"), (120, "2 hrs")])
    def it_writes_hours_in_words(minutes: int, label: str):
        assert hours_label(minutes) == label

    def it_writes_dollars_with_cents():
        assert dollars_label(5) == "$0.05"


def describe_recent_credit():
    def it_lists_the_newest_lines_first_up_to_the_limit():
        member = _member()
        lines = [_hours(member, 30 * (n + 1)) for n in range(3)]
        assert Credit.objects.recent_for(member, limit=2) == [lines[2], lines[1]]

    def it_reads_the_words_of_every_line_in_one_query():
        member = _member()
        gift_certificates.redeem(member, _issued().code)
        for _ in range(3):
            _hours(member, 60, equipment=EquipmentFactory(guild=GuildFactory()))
        with CaptureQueriesContext(connection) as queries:
            [line.words for line in Credit.objects.recent_for(member)]
        assert len(queries) == 1


def describe_the_words():
    def it_names_who_sent_a_redeemed_gift_with_their_message_and_code():
        member = _member()
        line = gift_certificates.redeem(member, _issued().code)
        words = Credit.objects.recent_for(member)[0].words
        assert (words.text, words.quote, words.detail) == (
            "Jordan sent you a gift certificate",
            "For the mugs you keep promising me.",
            "code PL-7KQ4-M2XD",
        )
        assert line.amount_label == "+$50.00"

    def it_falls_back_to_the_kind_for_any_other_dollar_line():
        line = Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-2500, member=_member(), kind=Credit.Kind.SPENT)
        assert line.words.text == "Spent on a booking"
        assert line.amount_label == "−$25.00"

    def it_names_the_guild_that_gave_hours_and_the_managers_note():
        guild = GuildFactory(name="Wood Shop Guild")
        line = _hours(
            _member(),
            120,
            equipment=EquipmentFactory(name="ShopBot CNC", guild=guild),
            note="thanks for the open house",
        )
        assert line.words.text == "The Wood Shop Guild gave you 2 hrs on the ShopBot CNC: thanks for the open house"
        assert line.amount_label == "+2 hrs"

    def it_says_a_manager_gave_hours_on_an_item_with_no_guild():
        line = _hours(_member(), 60, equipment=EquipmentFactory(name="Kiln"))
        assert line.words.text == "A manager gave you 1 hr on the Kiln"

    @pytest.mark.parametrize(
        ("kind", "minutes", "text"),
        [
            (Credit.Kind.UNUSED, 60, "Time you did not use on the Laser, given back as credit"),
            (Credit.Kind.TAKEN_BACK, -60, "Your hours on the Laser were taken back"),
            (Credit.Kind.SPENT, -90, "Used on your Laser booking"),
            (Credit.Kind.RESTORED, 90, "Back from your Laser booking, which did not go ahead"),
            (Credit.Kind.ENDED_EARLY, 90, "Back from your Laser booking: you finished 1.5 hrs early"),
        ],
    )
    def it_says_each_hours_kind_in_plain_words(kind: str, minutes: int, text: str):
        line = _hours(_member(), minutes, kind=kind, equipment=EquipmentFactory(name="Laser"))
        assert line.words.text == text


def describe_the_redeem_form():
    def it_checks_a_new_code():
        form = RedeemCodeForm({"code": "PL-7KQ4-M2XD", "shown": ""})
        assert form.is_valid()
        assert form.confirms_shown_code is False

    def it_adds_the_code_it_just_showed_however_it_was_typed():
        form = RedeemCodeForm({"code": "pl 7kq4 m2xd", "shown": "PL-7KQ4-M2XD"})
        assert form.is_valid()
        assert form.confirms_shown_code is True

    def it_checks_again_when_the_code_was_changed_after_showing():
        form = RedeemCodeForm({"code": "PL-AAAA-BBBB", "shown": "PL-7KQ4-M2XD"})
        assert form.is_valid()
        assert form.confirms_shown_code is False

    def it_needs_a_code():
        assert RedeemCodeForm({"code": ""}).is_valid() is False
