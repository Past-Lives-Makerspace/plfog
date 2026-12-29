"""One makerspace whose dates hold every kind of reconciliation line, for the Payments Dashboard's tabs (#1897).

Every source, and every reason a line can be listed without being counted: paid before the dates and due in them,
omitted, refunded in full, from the old class site. Everything is dated back from ``now``, so it reads the same any day.
Names are made up.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from django.utils import timezone

from billing import fines
from billing.models import (
    PAYOUT_LOOKUP_UNREACHABLE,
    BillingSettings,
    Credit,
    Fine,
    GiftCertificate,
    PaymentRefund,
    Payout,
    PayoutAccount,
    ShareReversal,
    StripeAccount,
    StripeFeeRecord,
    TabCharge,
    TabEntrySplit,
    TourCredit,
    TransactionAdjustment,
)
from billing.payments_panel import PanelWindow
from billing.payouts import mark_paid_by_hand
from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import LEGACY_SIGNUP_SOURCE, CmsActivity, Registration
from membership.models import CubbyPayment, Guild, Member, OrientationBooking
from sell.models import Sale
from tests.billing.factories import (
    FineFactory,
    LateCancellationFeeFactory,
    PaymentRefundFactory,
    TabChargeFactory,
    TabEntryFactory,
    TabEntrySplitFactory,
    TabFactory,
)
from tests.membership.factories import (
    CubbyFactory,
    CubbyPaymentFactory,
    CubbyRentalFactory,
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    ShelfUnitFactory,
)
from tests.sell.factories import PieceFactory


def person(name: str, *, connected_at: datetime | None = None) -> Member:
    """A member; ``connected_at`` gives them automatic payouts from then."""
    member = MemberFactory(full_legal_name=name, preferred_name="")
    if connected_at is not None:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=connected_at,
        )
    return member


@dataclass
class World:
    """The people and rows the specs name; ``window`` holds every line but the ones paid before it."""

    now: datetime
    window: PanelWindow
    metal: Guild
    wood: Guild
    by_hand: Member  # an instructor with no payout account
    automatic: Member  # an instructor Stripe pays
    orientor: Member
    guide: Member  # earns tour credits and nothing else
    artist: Member
    worker: Member  # owed the labor on a Wood fine, and nothing else
    rows: dict[str, Any]

    @property
    def params(self) -> dict[str, str]:
        return {"start": self.window.start.isoformat(), "end": self.window.end.isoformat()}


class _Builder:
    def __init__(self, now: datetime, again: str) -> None:
        self.now = now
        self.again = again
        self.titled = again  # what tells a second world's titles apart
        self.number = 0

    def ago(self, days: float) -> datetime:
        return self.now - timedelta(days=days)

    def intent(self, *, cents: int, fee: int | None = None) -> str:
        """A Stripe payment id, with its fee read when ``fee`` is given."""
        self.number += 1
        payment_intent = f"pi_ledger{self.again}_{self.number}"
        if fee is not None:
            StripeFeeRecord.objects.create(
                stripe_payment_intent_id=payment_intent,
                status=StripeFeeRecord.Status.RECORDED,
                amount_cents=cents,
                fee_cents=fee,
                net_cents=cents - fee,
            )
        return payment_intent

    def signup(
        self,
        title: str,
        guild: Guild | None,
        instructors: list[Member],
        *,
        paid: float,
        held: float | None,
        cents: int = 10000,
        payer: str = "Ana Marsh",
        fee: int | None = 320,
        **fields: Any,
    ) -> Registration:
        """A class signup paid ``paid`` days ago for a class that meets ``held`` days ago (negative is ahead)."""
        offering = ClassOfferingFactory(
            category=CategoryFactory(guild=guild), instructor=instructors[0], title=f"{title}{self.titled}"
        )
        if len(instructors) > 1:
            offering.set_instructors(instructors)
        if held is not None:
            ClassSessionFactory(class_offering=offering, starts_at=self.ago(held))
        first, _space, last = payer.partition(" ")
        fields.setdefault("stripe_payment_id", self.intent(cents=cents, fee=fee))
        registration = RegistrationFactory(
            class_offering=offering, amount_paid_cents=cents, first_name=first, last_name=last, **fields
        )
        Registration.objects.filter(pk=registration.pk).update(
            confirmed_at=self.ago(paid), status=Registration.Status.CONFIRMED
        )
        type(offering).objects.filter(pk=offering.pk).update(status=offering.Status.PUBLISHED)
        registration.refresh_from_db()
        return registration

    def orientation(self, guild: Guild, orientor: Member, *, paid: float, held: float) -> OrientationBooking:
        starts = self.ago(held)
        booking = OrientationBookingFactory(
            slot=OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1)),
            member=person("Theo Granger"),
            oriented_by=orientor,
            amount_paid_cents=7500,
            stripe_payment_id=self.intent(cents=7500, fee=248),
            status=OrientationBooking.Status.CONFIRMED,
        )
        OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=self.ago(paid))
        return booking

    def tour_credit(self, earner: Member, joined: str, *, recorded: float) -> TourCredit:
        credit = TourCredit.objects.create(
            kind=TourCredit.Kind.TOUR,
            earner=earner,
            new_member=MemberFactory(full_legal_name=joined, preferred_name="", join_date=date(2026, 11, 30)),
            matched_by=TourCredit.MatchedBy.EMAIL,
            origin=TourCredit.Origin.JOINED,
        )
        TourCredit.objects.filter(pk=credit.pk).update(created_at=self.ago(recorded))
        return credit

    def tab_charge(self, metal: Guild, wood: Guild, *, paid: float) -> TabCharge:
        """$80.00 on one tab: two Metal purchases ($20 and $10), a Wood one ($30) and one of Past Lives' own ($20)."""
        tab = TabFactory(member=person("Priya Raman"))
        charge = TabChargeFactory(
            tab=tab,
            status=TabCharge.Status.SUCCEEDED,
            amount=Decimal("80.00"),
            stripe_payment_intent_id=self.intent(cents=8000),
        )
        TabCharge.objects.filter(pk=charge.pk).update(charged_at=self.ago(paid))
        for guild, amount, item in (
            (metal, "20.00", "Welding Rod Bundle"),
            (metal, "10.00", "Grinding Disc"),
            (wood, "30.00", "Walnut Offcuts"),
            (None, "20.00", "Shop Apron"),
        ):
            TabEntrySplitFactory(
                entry=TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal(amount), description=item),
                recipient_type=TabEntrySplit.RecipientType.ADMIN
                if guild is None
                else TabEntrySplit.RecipientType.GUILD,
                guild=guild,
                percent=Decimal("100"),
                amount=Decimal(amount),
            )
        return charge

    def fine(self, guild: Guild, worker: Member, *, paid: float) -> Fine:
        """A paid $148.00 fine (#1676): $40 of parts and 20% on them, and two hours of ``worker``'s labor."""
        fine = fines.save_draft(
            FineFactory(
                member=person("Quinn Ellery"),
                guild=guild,
                tier=Fine.Tier.DAMAGE,
                parts_cost=Decimal(40),
                parts_payee=person("Parker Lane"),
                labor_hours=Decimal(2),
                labor_payee=worker,
            )
        )
        sent, at = self.ago(paid + 3), self.ago(paid)
        Fine.objects.filter(pk=fine.pk).update(
            status=Fine.Status.SENT,
            sent_at=sent,
            contest_deadline=sent + timedelta(hours=48),
            original_amount=fine.amount,
            invoiced_at=at - timedelta(hours=1),
            paid_at=at,
            paid_cents=14800,
            stripe_payment_id=self.intent(cents=14800, fee=459),
        )
        fine.refresh_from_db()
        return fine

    def sale(self, artist: Member, title: str, *, sold: float, refunded: bool = False) -> Sale:
        piece = PieceFactory(created_by=artist, title=title)
        piece.set_artists([], [100])
        sale = Sale.record(
            piece,
            payment_intent=self.intent(cents=2800, fee=140),
            session_id=f"cs_{title}{self.again}",
            amount_cents=2800,
        )
        Sale.objects.filter(pk=sale.pk).update(sold_at=self.ago(sold))
        if refunded:
            PaymentRefundFactory(registration=None, sale=sale, amount_cents=2800, status=PaymentRefund.Status.SUCCEEDED)
        return sale


def build_world(now: datetime | None = None, *, again: str = "") -> World:
    """Every kind of line, for the 15 days ending ``now``. Automatic payouts are on, for those who connected.

    ``again`` (one character) tells a second one built beside it apart.
    """
    now = timezone.now() if now is None else now
    b = _Builder(now, again)
    settings_obj = BillingSettings.load()
    settings_obj.class_instructor_percent = Decimal("70")
    settings_obj.class_guild_percent = Decimal("10")
    settings_obj.class_pl_percent = Decimal("20")
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=b.ago(80))

    metal = GuildFactory(name="Metalworkers and Blacksmithing Guild")
    wood = GuildFactory(name="Woodworkers Guild")
    by_hand = person("Casey Montgomery-Lundqvist")
    automatic = person("Alexandria Reyes", connected_at=b.ago(70))
    orientor = person("Samuel Ortiz-Vandermeer")
    guide = person("Robin Vale")
    artist = person("Mika Thornbury")
    manager = person("Morgan Diaz")
    worker = person("Wes Holm")
    cubby_payee = person("Jordan Pike")
    rows: dict[str, Any] = {}

    rows["owed"] = b.signup("Intro to Blacksmithing", metal, [by_hand], paid=10, held=6)
    rows["split"] = b.signup(
        "Damascus Steel Weekend Intensive", metal, [by_hand, automatic], paid=9, held=5, cents=24000
    )
    rows["automatic"] = b.signup("Welding Basics", metal, [automatic], paid=8, held=4, fee=None, payer="Ben Tran")
    rows["ahead"] = b.signup("Cutting Boards", wood, [by_hand], paid=7, held=-6, payer="Cleo Ruiz")
    rows["marked"] = b.signup("Dovetail Joints", wood, [by_hand], paid=9, held=7, payer="Dev Shah")
    mark_paid_by_hand([("class", rows["marked"].pk, by_hand.pk)], by=None, now=now)
    rows["refunded"] = b.signup("Spoon Carving", wood, [by_hand], paid=6, held=5, payer="Ella Wong")
    PaymentRefundFactory(
        registration=rows["refunded"], amount_cents=10000, status=PaymentRefund.Status.SUCCEEDED, settled_at=b.ago(5)
    )
    rows["part_refunded"] = b.signup("Bowl Turning", wood, [by_hand], paid=6, held=4, payer="Finn Olsen")
    PaymentRefundFactory(registration=rows["part_refunded"], amount_cents=2500, status=PaymentRefund.Status.SUCCEEDED)
    rows["omitted"] = b.signup("Staff Practice Night", metal, [by_hand], paid=5, held=4, payer="Gus Park")
    TransactionAdjustment.objects.create(source_kind="class", source_pk=rows["omitted"].pk, is_omitted=True)
    rows["adjusted"] = b.signup("Forge Safety", metal, [by_hand], paid=5, held=3, payer="Hana Kim")
    TransactionAdjustment.objects.create(
        source_kind="class",
        source_pk=rows["adjusted"].pk,
        override_percents={"instructor": "50", "guild": "30", "pl": "20"},
        reason="Agreed with the instructor",
    )
    rows["no_guild"] = b.signup("Open Studio Night", None, [by_hand], paid=5, held=4, payer="Ivy Lund")
    rows["cash"] = b.signup(
        "Tool Sharpening",
        wood,
        [by_hand],
        paid=4,
        held=3,
        payer="Jude Nash",
        stripe_payment_id="",
        hand_paid_cents=10000,
    )
    certificate = GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=f"PL-LEDG-000{again or 1}",
        stripe_payment_id=f"pi_ledger{again}_certificate",
        issued_at=b.ago(12),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
    student = person("Kit Barlow")
    rows["credit"] = b.signup(
        "Copper Bracelets", metal, [automatic], paid=4, held=3, payer="Kit Barlow", member=student, credit_cents=4000
    )
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS,
        amount=-4000,
        member=student,
        certificate=certificate,
        kind=Credit.Kind.SPENT,
        registration=rows["credit"],
    )
    rows["old_site"] = b.signup("Enameling on the Old Site", metal, [by_hand], paid=8, held=6, payer="Lena Fox")
    CmsActivity.objects.create(
        kind=CmsActivity.Kind.REGISTRATION_CREATED,
        registration=rows["old_site"],
        payload={"source": LEGACY_SIGNUP_SOURCE, "legacy_signup_uuid": f"old-ledger{again}"},
    )
    rows["earlier"] = b.signup("Knife Making", metal, [by_hand], paid=30, held=13, payer="Mara Quinn")
    rows["failing"] = b.signup("TIG Welding", metal, [automatic], paid=9, held=6, payer="Noor Haddad")
    Payout.objects.create(
        registration=rows["failing"],
        payee=automatic,
        amount_cents=7000,
        due_at=b.ago(4),
        status=Payout.Status.FAILED,
        failure_reason="Insufficient funds in your Stripe balance.",
    )

    rows["orientation"] = b.orientation(metal, orientor, paid=9, held=5)
    equipment = EquipmentFactory(guild=wood, name="Wide Belt Sander", payee=manager)
    rows["reservation"] = EquipmentReservationFactory(
        equipment=equipment,
        member=person("Omar Haines"),
        amount_paid_cents=3000,
        stripe_payment_id=b.intent(cents=3000, fee=117),
        starts_at=b.ago(4),
        ends_at=b.ago(4) + timedelta(hours=2),
    )
    type(rows["reservation"]).objects.filter(pk=rows["reservation"].pk).update(created_at=b.ago(6))
    rental = CubbyRentalFactory(cubby=CubbyFactory(unit=ShelfUnitFactory(guild=wood)), member=person("Wren Jacobs"))
    rows["cubby"] = CubbyPaymentFactory(rental=rental, payee=cubby_payee, amount_cents=2000)
    CubbyPayment.objects.filter(pk=rows["cubby"].pk).update(paid_at=b.ago(7))
    rows["tab"] = b.tab_charge(metal, wood, paid=3)
    rows["fine"] = b.fine(wood, worker, paid=5)
    rows["piece"] = b.sale(artist, "Thistledown Teapot with a Bamboo Handle", sold=6)
    rows["piece_refunded"] = b.sale(artist, "Salt Pig", sold=5, refunded=True)
    # The orientor's credit is held in their Orientors row; the guide has no other row.
    rows["folded_credit"] = b.tour_credit(orientor, "Olivia Vantongeren", recorded=6)
    rows["own_credit"] = b.tour_credit(guide, "Nico Dale", recorded=5)
    rows["earlier_credit"] = b.tour_credit(guide, "Priya Anand", recorded=16)
    rows["late_fee"] = LateCancellationFeeFactory(
        status="paid", paid_at=b.ago(5), stripe_payment_id=f"pi_ledger{again}_fee"
    )
    rows["certificate"] = certificate

    end = timezone.localdate(now)
    return World(
        now=now,
        window=PanelWindow(start=end - timedelta(days=15), end=end),
        metal=metal,
        wood=wood,
        by_hand=by_hand,
        automatic=automatic,
        orientor=orientor,
        guide=guide,
        artist=artist,
        worker=worker,
        rows=rows,
    )


def _payout(payee: Member, cents: int, due_at: datetime, **fields: Any) -> Payout:
    """A share's row, made the day it fell due as the send job makes it."""
    payout = Payout.objects.create(payee=payee, amount_cents=cents, due_at=due_at, **fields)
    Payout.objects.filter(pk=payout.pk).update(created_at=due_at)
    return payout


def add_settled_states(world: World, treasurer: Any) -> dict[str, Any]:
    """The states only time makes, for a transaction's own page (#1897): shares sent, taken back, given up, chosen for
    Stripe and paid by ``treasurer``, two card charges, one charge for two seats, a tab charge that failed, rent on a
    guild's own Stripe account. Built beside :func:`build_world`, whose rows and counts stay as they are."""
    b = _Builder(world.now, "x")
    b.titled = ""
    metal, automatic, by_hand = world.metal, world.automatic, world.by_hand
    rows: dict[str, Any] = {}

    rows["taken_back"] = b.signup(
        "Coal Forge Weekend", metal, [by_hand, automatic], paid=9, held=6, cents=24000, fee=726, payer="Rosa Bright"
    )
    _payout(
        by_hand,
        6300,  # paid after the refund, so what Owed now asked by then
        b.ago(4),
        registration=rows["taken_back"],
        status=Payout.Status.OWED_MANUALLY,
        owed_reason=Payout.OwedReason.NOT_CONNECTED,
        paid_by_hand_at=b.ago(2),
        paid_by_hand_by=treasurer,
    )
    sent = _payout(
        automatic,
        8400,
        b.ago(4),
        registration=rows["taken_back"],
        status=Payout.Status.SENT,
        stripe_transfer_id="tr_ledger_sent",
        sent_at=b.ago(3.9),
        reversed_cents=2100,
    )
    refund = PaymentRefundFactory(
        registration=rows["taken_back"],
        amount_cents=6000,
        status=PaymentRefund.Status.SUCCEEDED,
        settled_at=b.ago(3),
        stripe_refund_id="re_ledger_half",
        reason="Could not make the second day",
        initiated_by=treasurer,
        share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        stripe_transfer_reversal_id="trr_ledger",
        share_reversed_cents=2100,
    )
    reversal = ShareReversal.objects.create(
        refund=refund, payout=sent, stripe_transfer_reversal_id="trr_ledger", amount_cents=2100
    )
    ShareReversal.objects.filter(pk=reversal.pk).update(created_at=b.ago(3))
    StripeFeeRecord.objects.filter(stripe_payment_intent_id=rows["taken_back"].stripe_payment_id).update(
        refunded_cents=6000, available_on=b.ago(7), stripe_payout_id="po_ledger"
    )

    rows["kept"] = b.signup("Copper Bowls", metal, [automatic], paid=9, held=6, payer="Sol Avery")
    _payout(
        automatic,
        7000,
        b.ago(4),
        registration=rows["kept"],
        status=Payout.Status.SENT,
        stripe_transfer_id="tr_ledger_kept",
        sent_at=b.ago(4),
    )
    PaymentRefundFactory(
        registration=rows["kept"],
        amount_cents=5000,
        status=PaymentRefund.Status.SUCCEEDED,
        settled_at=b.ago(2),
        source=PaymentRefund.Source.STRIPE_DASHBOARD,
        share_decision=PaymentRefund.ShareDecision.NOT_ASKED,
    )
    rows["given_up"] = b.signup("Arc Welding", metal, [automatic], paid=9, held=7, payer="Tess Moor")
    _payout(
        automatic,
        7000,
        b.ago(5),
        registration=rows["given_up"],
        status=Payout.Status.OWED_MANUALLY,
        owed_reason=Payout.OwedReason.TRANSFER_FAILED,
        owed_since=b.ago(2),
        failure_reason="No such destination.",
    )
    for key, reason in (("sending", ""), ("unconfirmed", PAYOUT_LOOKUP_UNREACHABLE)):
        rows[key] = b.signup(f"Pipe Bending {key}", metal, [automatic], paid=9, held=6, payer="Uma Reed")
        _payout(automatic, 7000, b.ago(4), registration=rows[key], status=Payout.Status.PENDING, failure_reason=reason)
    rows["stripe_ahead"] = b.signup("Brazing", metal, [automatic], paid=4, held=-3, payer="Vic Hale")
    rows["no_date"] = b.signup("Someday Smithing", metal, [by_hand], paid=4, held=None, payer="Wyn Cole")

    rows["balance"] = b.signup(
        "Anvil Making",
        metal,
        [by_hand],
        paid=8,
        held=5,
        cents=12000,
        fee=175,
        payer="Xena Pratt",
        balance_payment_id=b.intent(cents=7000, fee=233),
        balance_paid_cents=7000,
    )
    shared = b.intent(cents=20000, fee=610)
    for key, payer in (("seat_one", "Yan Frost"), ("seat_two", "Zoe Frost")):
        rows[key] = b.signup(
            f"Rivets {key}", metal, [by_hand], paid=7, held=5, payer=payer, stripe_payment_id=shared, fee=None
        )

    rows["chosen"] = b.tour_credit(automatic, "Abel Stone", recorded=6)
    _payout(
        automatic,
        5000,
        b.ago(4),
        tour_credit=rows["chosen"],
        status=Payout.Status.PENDING,
        stripe_chosen_at=b.ago(0.01),
        stripe_chosen_by=treasurer,
    )
    rows["credited"] = b.tour_credit(world.guide, "Bea Winter", recorded=6)
    mark_paid_by_hand(
        [("tour_credit", rows["credited"].pk, world.guide.pk)],
        by=treasurer,
        now=b.ago(1),
        paid_as=Payout.PaidAs.CREDIT,
    )

    tab = TabFactory(member=person("Cora Finch"))
    rows["failed_tab"] = TabChargeFactory(
        tab=tab,
        status=TabCharge.Status.FAILED,
        amount=Decimal("35.00"),
        failure_reason="Your card was declined.",
        retry_count=1,
        next_retry_at=world.now + timedelta(days=1),
    )
    TabCharge.objects.filter(pk=rows["failed_tab"].pk).update(created_at=b.ago(2))
    rows["failed_purchase"] = TabEntryFactory(
        tab=tab, tab_charge=rows["failed_tab"], amount=Decimal("35.00"), description="Copper Sheet"
    )
    TabEntrySplitFactory(
        entry=rows["failed_purchase"],
        recipient_type=TabEntrySplit.RecipientType.GUILD,
        guild=metal,
        percent=Decimal("100"),
        amount=Decimal("35.00"),
    )

    account = StripeAccount.all_objects.create(guild=metal, stripe_account_id="acct_metal", display_name="Metal")
    own = CubbyRentalFactory(
        cubby=CubbyFactory(unit=ShelfUnitFactory(guild=metal)), member=person("Dana Holt"), stripe_account=account
    )
    rows["own_account"] = CubbyPaymentFactory(rental=own, payee=None, amount_cents=1500)
    rental = CubbyRentalFactory(cubby=CubbyFactory(unit=ShelfUnitFactory(guild=metal)), member=person("Eli Marsh"))
    rows["rent_back"] = CubbyPaymentFactory(rental=rental, payee=None, amount_cents=1500, stripe_refund_id="re_rent")
    CubbyPayment.objects.filter(pk__in=[rows["own_account"].pk, rows["rent_back"].pk]).update(paid_at=b.ago(6))
    return rows
