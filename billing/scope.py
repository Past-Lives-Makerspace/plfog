"""Whose money a viewer of Payments and Reports may see (#1294).

Holders of Financials (#1892) see every payment and every amount. Admins and Billing Administrators
without it still see every row on Payments, with the amounts hidden (:attr:`PaymentsScope.hides_amounts`)
but for the guilds they run and the classes they teach, and on Reports only their own share.
Guild leads and staff see their guilds' money: class registrations in the guild's classes, orientation bookings, equipment
reservations, the late fees on those bookings and reservations, cubby rent and My Tab purchases of
the guild's products. Instructors see the registrations of every class they teach, whether or not
they are its payee. Someone who is both sees both. A fine (#1676) is seen only by who may open it: officers who
may fine for its guild (:func:`membership.permissions.fining_guilds`), never an Orientor or staff with a custom title. Piece sales (#1484) and gift certificate sales
(#1826) are nobody's guild or class, so their amounts are for holders alone; a piece's artist sees
their own on Sell Your Work.

:class:`PaymentsScope` is the one place that rule lives. The Payments ledger
(:func:`billing.payments_panel.build_payments_ledger`) narrows each source's queryset through
:meth:`PaymentsScope.restrict`, and the Reports tab narrows a built reconciliation through
:meth:`PaymentsScope.scope_reconciliation`. Nothing is hidden in a template: a row outside the
scope is never read into the page, the table refresh or the CSV, and a hidden amount is taken off
its row before any of them sees it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, TypeVar

from django.db.models import Model, Q, QuerySet

if TYPE_CHECKING:
    from django.http import HttpRequest

    from billing.reconciliation import (
        RecipientAllocation,
        RecipientKey,
        RecipientKind,
        ReconciliationResult,
        TransactionLine,
    )

_M = TypeVar("_M", bound=Model)

#: The sources :meth:`PaymentsScope.restrict` knows, as ``TransactionLine.source_kind`` and
#: ``PaymentRow.source_kind`` spell them. ``tab`` is a :class:`~billing.models.TabEntry`, ``piece`` a
#: :class:`~sell.models.Sale`, ``tour_credit`` a :class:`~billing.models.TourCredit` (#1311), the viewer's own,
#: ``certificate`` a :class:`~billing.models.GiftCertificate` (#1826), nobody's guild or class.
SOURCE_KINDS = frozenset(
    {"tab", "class", "orientation", "reservation", "late_fee", "cubby", "piece", "tour_credit", "certificate", "fine"}
)


@dataclass(frozen=True)
class PaymentsScope:
    """What one viewer may see on Payments and Reports.

    Attributes:
        everything: True when every row is theirs to see: a holder of Financials, and on Payments an admin or a
            Billing Administrator too.
        hides_amounts: True for an admin or a Billing Administrator without Financials (#1892), on Payments: they
            see every row, and an amount only on the rows :meth:`own_pks` finds. The fields below say which.
        guild_ids: the guilds the viewer leads or staffs.
        fine_guild_ids: the ones among them whose fines the viewer may open (#1676).
        instructor_id: the viewer's member pk when they teach any class, else None.
        member_id: the viewer's member pk, whose own orientor and equipment manager shares are theirs
            (Felix, #1297); it opens nothing on its own.
        tour_credits: True on Reports when the viewer earned a tour or referral credit (#1311): Reports then shows
            them their own credits, even if they neither lead, staff nor teach. Payments stays closed to them.
        admin: True on Reports for an admin without Financials: the page opens for them even while it holds nothing
            of theirs, so the links admins have to it still work.
    """

    everything: bool
    hides_amounts: bool = False
    guild_ids: frozenset[int] = frozenset()
    fine_guild_ids: frozenset[int] = frozenset()
    instructor_id: int | None = None
    member_id: int | None = None
    tour_credits: bool = False
    admin: bool = False

    @classmethod
    def for_request(cls, request: HttpRequest, *, reports: bool = False) -> PaymentsScope:
        """The scope of the signed in viewer.

        A holder of Financials (:func:`membership.financials.is_holder`) sees everything on both. Payments
        shows every row to admins and Billing Administrators (``has_billing_admin_access``) with the
        amounts hidden; Reports (the Reconciliation tab, ``reports=True``) shows them their own share
        like anyone else. Both standings are the actual ones, so a View as preview neither grants nor
        narrows them. The guilds are the ones an admin leads or staffs, never every guild the role
        lets them edit; for anyone else, :func:`~membership.permissions.manageable_guilds`. Teaching is an instructors row on any
        class, any status (``ClassOffering.objects.for_instructor``). Built once per request and kind
        (``reports``), since the decorator, the dashboard's tab set and the panel all ask.
        """
        cache: dict[bool, PaymentsScope] = request.__dict__.setdefault("_payments_scopes", {})
        if reports not in cache:
            cache[reports] = cls._build(request, reports=reports)
        return cache[reports]

    @classmethod
    def _build(cls, request: HttpRequest, *, reports: bool) -> PaymentsScope:
        """Read the scope; :meth:`for_request` keeps it on the request, so one page load reads it once per kind."""
        from billing.models import TourCredit
        from classes.models import ClassOffering
        from hub.view_as import ROLE_ADMIN, has_billing_admin_access
        from membership import financials
        from membership.models import Guild
        from membership.permissions import fining_guilds, manageable_guilds

        if financials.is_holder(request.user):
            # Which fines they may open is their guilds' to say (#1676): Financials shows a fine's money alone.
            return cls(everything=True, fine_guild_ids=frozenset(fining_guilds(request).values_list("pk", flat=True)))
        view_as = getattr(request, "view_as", None)
        is_admin = view_as is not None and view_as.has_actual(ROLE_ADMIN)
        every_row = not reports and has_billing_admin_access(request)
        member = getattr(request.user, "member", None)
        if is_admin:
            guilds = member.staffed_guilds if member is not None else Guild.objects.none()
        else:
            guilds = manageable_guilds(request)
        guild_ids = frozenset(guilds.values_list("pk", flat=True))
        # An admin may open any fine, so of the guilds that are theirs, all of them.
        fine_guild_ids = guild_ids if is_admin else frozenset(fining_guilds(request).values_list("pk", flat=True))
        instructor_id = (
            member.pk if member is not None and ClassOffering.objects.for_instructor(member).exists() else None
        )
        return cls(
            everything=every_row,
            hides_amounts=every_row,
            guild_ids=guild_ids,
            fine_guild_ids=fine_guild_ids,
            instructor_id=instructor_id,
            member_id=member.pk if member is not None else None,
            # Reports only: a credit is no payment, so it never opens Payments (#1311).
            tour_credits=reports and member is not None and TourCredit.objects.filter(earner=member).exists(),
            admin=reports and is_admin,
        )

    @property
    def is_scoped(self) -> bool:
        """True when the viewer sees only part of the money."""
        return not self.everything

    @property
    def sees_fines(self) -> bool:
        """True when Payments can hold a fine for the viewer, so it offers the Fines filter (#1676)."""
        return self.everything or bool(self.fine_guild_ids)

    @property
    def is_empty(self) -> bool:
        """True when these pages are not for the viewer: no guild, no class, no billing role, no credit of their own."""
        return (
            self.is_scoped
            and not self.guild_ids
            and self.instructor_id is None
            and not self.tour_credits
            and not self.admin
        )

    @property
    def shows_credits(self) -> bool:
        """Whether the Credits tab has anything for this Reports viewer (#1897), whatever dates it is on: a tour or
        referral credit they may see, or for a holder of Financials a gift certificate ever issued."""
        from billing.models import GiftCertificate, TourCredit

        if self.is_scoped:
            return self.tour_credits
        return TourCredit.objects.exists() or GiftCertificate.objects.filter(issued_at__isnull=False).exists()

    @property
    def recipient_keys(self) -> frozenset[RecipientKey]:
        """The reconciliation recipients whose share is the viewer's.

        Their guilds, themselves as instructor, and (Felix, #1297) themselves as orientor and as an
        equipment item's manager, so Your Share counts a staffer's own orientor fee and manager share
        on the lines in scope beside the guild's cut.
        """
        keys: set[RecipientKey] = {("guild", guild_id) for guild_id in self.guild_ids}
        if self.instructor_id is not None:
            keys.add(("instructor", self.instructor_id))
        if self.member_id is not None:
            keys |= {("orientator", self.member_id), ("manager", self.member_id), ("artist", self.member_id)}
            keys.add(("tour_credit", self.member_id))  # their own tour and referral credits (#1311)
            # Their labor and parts, on the fines of guilds they may fine for alone: anywhere else a payee is never
            # shown the fine, so theirs is on their Payouts tab only (#1676).
            keys.add(("fine_payee", self.member_id))
        return frozenset(keys)

    def opens_statement(self, key: RecipientKey) -> bool:
        """Whether the viewer may open the statement of the recipient ``key`` (#1897), on Reports: anyone's for a holder
        of Financials, else their guilds' and their own, whichever way they are paid. A cubby's payee is listed to their
        guild's leads, but the statement is that person's."""
        kind, pk = key
        if self.everything:
            return True
        if self.is_empty or pk is None:
            return False
        return pk in self.guild_ids if kind == "guild" else pk == self.member_id

    def holds(self, line: TransactionLine, key: RecipientKey) -> bool:
        """Whether the share ``key`` of ``line`` is one the viewer may see: every one, or their own (#1897)."""
        return self.everything or key in _line_keys(line, self.recipient_keys)

    def _filter(self, kind: str) -> Q | None:
        """The filter for one source's model, or None when this scope matches none of its rows."""
        if kind == "class":
            return self._class_filter()
        if kind in ("piece", "certificate"):
            # No guild or class owns a piece's sale (#1484) or a gift certificate's (#1826).
            return None
        if kind == "tour_credit":
            # A viewer sees only the credits they earned (#1311).
            return None if self.member_id is None else Q(earner_id=self.member_id)
        if kind == "fine":
            # One with no guild is an admin's alone, as on its own page.
            return Q(guild_id__in=self.fine_guild_ids) if self.fine_guild_ids else None
        if not self.guild_ids:
            return None
        return _guild_filter(kind, self.guild_ids)

    def _class_filter(self) -> Q | None:
        """Registrations in the viewer's guilds' classes, or in a class they teach, or both."""
        from classes.models import ClassOffering

        legs: list[Q] = []
        if self.guild_ids:
            legs.append(Q(class_offering__category__guild_id__in=self.guild_ids))
        if self.instructor_id is not None:
            # A subquery, not a join on the instructors rows: a class taught by two people
            # would list each registration twice through the guild leg's OR.
            taught = ClassOffering.objects.filter(instructors__pk=self.instructor_id).values("pk")
            legs.append(Q(class_offering_id__in=taught))
        if not legs:
            return None
        return legs[0] if len(legs) == 1 else legs[0] | legs[1]

    def restrict(self, kind: str, queryset: QuerySet[_M]) -> QuerySet[_M]:
        """``queryset`` of one source's rows narrowed to this scope.

        Args:
            kind: one of :data:`SOURCE_KINDS`; the queryset is of that source's model
                (``Registration``, ``OrientationBooking``, ``EquipmentReservation``,
                ``LateCancellationFee``, ``CubbyPayment``, ``TabEntry``, ``sell.Sale`` or ``Fine``).
            queryset: the rows to narrow.

        Returns:
            ``queryset`` unchanged for an unscoped viewer, else only the rows in scope.

        Raises:
            ValueError: ``kind`` is not a known source.
        """
        if kind not in SOURCE_KINDS:
            raise ValueError(f"Unknown payment source {kind!r}.")
        if self.everything:
            return queryset
        return self._own(kind, queryset)

    def _own(self, kind: str, queryset: QuerySet[_M]) -> QuerySet[_M]:
        """``queryset``'s rows in the viewer's own guilds and classes, whatever else they may see."""
        q = self._filter(kind)
        return queryset.none() if q is None else queryset.filter(q)

    def own_pks(self, kind: str, pks: Iterable[int]) -> set[int]:
        """Which of the Payments rows ``pks`` of ``kind`` are the viewer's guilds' or classes', amounts and all.

        A ``tab`` row here is a whole charge, which bundles everything a member bought: it is theirs only when
        every purchase on it is their guilds', since its total would otherwise give away the rest.
        """
        from billing.models import LateCancellationFee, TabEntry

        if kind == "tab":
            entries = TabEntry.objects.filter(tab_charge_id__in=list(pks), voided_at__isnull=True)
            own_entries = self._own("tab", entries)
            others = entries.exclude(pk__in=own_entries.values("pk")).values_list("tab_charge_id", flat=True)
            charges = own_entries.values_list("tab_charge_id", flat=True)
            return {pk for pk in charges if pk is not None} - {pk for pk in others if pk is not None}
        if self._filter(kind) is None:
            return set()
        model = {**_line_models(), "late_fee": LateCancellationFee}[kind]
        return set(self._own(kind, model.objects.filter(pk__in=list(pks))).values_list("pk", flat=True))

    def scope_reconciliation(self, result: ReconciliationResult) -> ReconciliationResult:
        """``result`` as this viewer may see it: their payments, their recipient rows, their share.

        Lines are kept by :meth:`restrict`, so an instructor sees every registration of a class they
        teach even when a co-instructor is its payee (their share of it is then 0). A tab charge
        bundles every product a member bought, so its line is replaced by one line per purchase of
        the viewer's guilds' products. Each kept line carries ``viewer_share_cents``, and the
        recipient groups keep only the viewer's own rows, so the totals are theirs. A fine the viewer may not
        open (#1676) comes off their guild's row too, so its amount can't be read there.
        """
        from billing.reconciliation import RecipientKind, _owed_for, _paid_for, note_tour_credits

        if self.everything:
            return result
        keys = self.recipient_keys
        lines = self._scoped_lines(result.lines, keys)
        if self.guild_ids:
            lines.extend(self._tab_entry_lines(result.lines, keys))
            lines.sort(key=lambda line: line.date, reverse=True)
        # A line paid earlier is in these dates only for a share that fell due in them, so it is listed for that share's
        # own payee: seeing it come and go would tell anyone else how the payee is paid (#1897).
        due_earlier = [
            line
            for line in self._scoped_lines(result.due_earlier_lines, keys)
            if _owed_for(line, result.window) or _paid_for(line, result.window)
        ]
        groups = {
            kind: [alloc for alloc in rows if (kind.value, alloc.recipient_id) in keys]
            for kind, rows in result.groups.items()
        }
        shown = {line.source_pk for line in lines if line.source_kind == "fine"}
        hidden = [line for line in result.lines if line.source_kind == "fine" and line.source_pk not in shown]
        groups[RecipientKind.GUILD] = _without(groups[RecipientKind.GUILD], hidden)
        # A producer row counts every payment of that person's, in scope or not, so every producer row the
        # viewer sees is rebuilt from the lines shown and the scoped lines paid earlier that fell due in these
        # dates, with every money column from those lines' payout state. Any guild's cubby payee is its guild's.
        payees = {
            key
            for line in [*lines, *due_earlier]
            if line.source_kind == "cubby"
            for key in line.shares
            if key[0] == "cubby_payee"
        }
        # A tour credit in scope is the viewer's own (#1311), whichever row holds it.
        payees |= {key for line in [*lines, *due_earlier] if line.source_kind == "tour_credit" for key in line.shares}
        rebuilt = _scoped_producer_groups(result, lines, due_earlier, keys | payees)
        for kind in (
            RecipientKind.INSTRUCTOR,
            RecipientKind.ORIENTATOR,
            RecipientKind.MANAGER,
            RecipientKind.CUBBY_PAYEE,
            RecipientKind.ARTIST,
            RecipientKind.FINE_PAYEE,
            RecipientKind.TOUR_CREDIT,
        ):
            groups[kind] = rebuilt[kind]
        # A guild's row counts the lines shown here: one per purchase of its products, never one per tab charge, so the
        # number is what its link opens (#1897).
        groups[RecipientKind.GUILD] = [
            replace(
                alloc,
                transaction_count=sum(line.counts_for((alloc.kind.value, alloc.recipient_id)) for line in lines),
            )
            for alloc in groups[RecipientKind.GUILD]
        ]
        note_tour_credits(groups, lines, due_earlier)
        groups[RecipientKind.PL] = []
        for alloc in (alloc for rows in groups.values() for alloc in rows):
            alloc.opens = self.opens_statement((alloc.kind.value, alloc.recipient_id))
        pre_cms = [line for line in lines if line.pre_cms]
        counted = [line for line in lines if not line.omitted and not line.pre_cms]
        return replace(
            result,
            groups=groups,
            lines=lines,
            due_earlier_lines=due_earlier,
            grand_total_cents=sum(line.net_cents for line in counted),
            unassigned_note_count=sum(1 for line in counted if line.unassigned),
            omitted_count=len(lines) - len(counted) - len(pre_cms),
            pre_cms_total_cents=sum(line.net_cents for line in pre_cms),
            pre_cms_count=len(pre_cms),
            gift_credit=None,  # certificates are Past Lives' to account for, never a guild's or instructor's (#1490 part 5)
        )

    def _scoped_lines(self, lines: Iterable[TransactionLine], keys: frozenset[RecipientKey]) -> list[TransactionLine]:
        """The non tab ``lines`` in scope, each with the viewer's share; one query per source kind.

        How anyone else's share is paid is the treasurer's, so it is taken off the line here, before any page or export
        reads one: their payout states, whether a payee kept a refunded share, and the notes, which say so too.
        """
        models = _line_models()
        listed = [line for line in lines if line.source_kind in models]
        wanted: dict[str, set[int]] = {}
        for kind, model in models.items():
            pks = [line.source_pk for line in listed if line.source_kind == kind]
            if pks:
                kept = self.restrict(kind, model.objects.filter(pk__in=pks))
                wanted[kind] = set(kept.values_list("pk", flat=True))
        return [_as_theirs(line, keys) for line in listed if line.source_pk in wanted.get(line.source_kind, set())]

    def own_line(self, line: TransactionLine) -> TransactionLine:
        """``line`` for its own page (#1897), of a transaction already known to be in this scope: as Reports lists it,
        and with other people's shares taken off it too, so the page has none of them to show."""
        if self.everything:
            return line
        keys = _line_keys(line, self.recipient_keys)
        theirs = _as_theirs(line, self.recipient_keys)
        return replace(
            theirs,
            shares={key: cents for key, cents in line.shares.items() if key in keys},
            labels={key: label for key, label in line.labels.items() if key in keys},
            paid_out={key: cents for key, cents in line.paid_out.items() if key in keys},
            covered={key: cents for key, cents in line.covered.items() if key in keys},
        )

    def purchase_line(self, entry_pk: int, charge_line: TransactionLine) -> TransactionLine | None:
        """The line of one My Tab purchase on ``charge_line``'s tab charge, as Reports lists it (#1897); None when it is
        not one of the viewer's guilds'."""
        purchases = self._tab_entry_lines([charge_line], self.recipient_keys)
        return next((self.own_line(line) for line in purchases if line.source_pk == entry_pk), None)

    def _tab_entry_lines(
        self, charge_lines: Iterable[TransactionLine], keys: frozenset[RecipientKey]
    ) -> list[TransactionLine]:
        """One line per My Tab purchase of the viewer's guilds' products on ``charge_lines``' succeeded charges.

        The same charges the reconciliation's tab lines cover (an omitted charge's purchases are
        omitted too), read as purchases so a member's other products never show. Gross is what
        the purchase cost; the share is its frozen ``TabEntrySplit`` for the viewer's guilds.
        """
        from billing.models import TabEntry, TabEntrySplit
        from billing.reconciliation import TransactionLine

        charges = {line.source_pk: line for line in charge_lines if line.source_kind == "tab"}
        if not charges:
            return []
        entries = self.restrict(
            "tab",
            TabEntry.objects.filter(tab_charge_id__in=list(charges), voided_at__isnull=True),
        ).prefetch_related("splits__guild")
        lines: list[TransactionLine] = []
        for entry in entries:
            charge_line = charges[entry.tab_charge_id]  # type: ignore[index]  # filtered on tab_charge_id above
            shares: dict[RecipientKey, int] = {}
            labels: dict[RecipientKey, str] = {}
            for split in entry.splits.all():
                if split.recipient_type == TabEntrySplit.RecipientType.GUILD:
                    key: RecipientKey = ("guild", split.guild_id)
                    labels[key] = split.guild.name  # type: ignore[union-attr]  # a GUILD split names its guild
                    shares[key] = shares.get(key, 0) + _to_cents(split.amount)
            gross = _to_cents(entry.amount)
            lines.append(
                TransactionLine(
                    source_kind="tab",
                    source_pk=entry.pk,
                    date=charge_line.date,
                    payer_name=charge_line.payer_name,
                    item=entry.description,
                    gross_cents=gross,
                    refunded_cents=0,
                    net_cents=gross,
                    shares=shares,
                    labels=labels,
                    omitted=charge_line.omitted,
                    viewer_share_cents=_share_of(shares, keys, omitted=charge_line.omitted),
                )
            )
        return lines


def _line_models() -> dict[str, Any]:
    """The model behind each source a Reports line can name, but for a tab charge (:meth:`PaymentsScope._tab_entry_lines`)."""
    from billing.models import Fine, TourCredit
    from classes.models import Registration
    from membership.models import CubbyPayment, EquipmentReservation, OrientationBooking
    from sell.models import Sale

    return {
        "class": Registration,
        "orientation": OrientationBooking,
        "reservation": EquipmentReservation,
        "cubby": CubbyPayment,
        "piece": Sale,
        "tour_credit": TourCredit,
        "fine": Fine,
    }


def _without(rows: list[RecipientAllocation], lines: list[TransactionLine]) -> list[RecipientAllocation]:
    """The recipient ``rows`` with what ``lines`` gave each taken off, and a row left with nothing dropped.

    Largest first again, since the order alone would say one row held more. The caller counts what is left.
    """
    kept: list[RecipientAllocation] = []
    for alloc in rows:
        taken = sum(line.shares.get((alloc.kind.value, alloc.recipient_id), 0) for line in lines)
        less = replace(alloc, total_cents=alloc.total_cents - taken)
        if not taken or less.combined_cents:
            kept.append(less)
    return sorted(kept, key=lambda alloc: (-alloc.combined_cents, alloc.label))


def _guild_filter(kind: str, guilds: frozenset[int]) -> Q:
    """The filter for one non class source's rows that belong to ``guilds``.

    An orientation booking is its ``guild``'s, the one the reconciliation credits; a reservation
    and its late fee are the item's guild's; a cubby payment is its unit's guild's; a My Tab
    purchase is a guild's when one of its frozen splits names that guild.
    """
    from billing.models import TabEntrySplit

    if kind == "tab":
        entries = TabEntrySplit.objects.filter(
            recipient_type=TabEntrySplit.RecipientType.GUILD, guild_id__in=guilds
        ).values("entry_id")
        return Q(pk__in=entries)
    filters = {
        "orientation": Q(guild_id__in=guilds),
        "reservation": Q(equipment__guild_id__in=guilds),
        "late_fee": Q(orientation_booking__guild_id__in=guilds) | Q(reservation__equipment__guild_id__in=guilds),
        "cubby": Q(rental__cubby__unit__guild_id__in=guilds),
    }
    return filters[kind]


def _scoped_producer_groups(
    result: ReconciliationResult,
    lines: list[TransactionLine],
    due_earlier: list[TransactionLine],
    wanted: frozenset[RecipientKey] | set[RecipientKey],
) -> dict[RecipientKind, list[RecipientAllocation]]:
    """The viewer's producer rows (instructor, orientor, manager, fine payee, a guild's cubby payee), built from
    scoped lines only.

    The reconciliation's own aggregation (``_aggregate_lines``, ``_build_groups``) runs over the
    lines in scope and the scoped lines paid earlier that fell due in these dates (#985), so Amount,
    Transactions (a line counts only when its share is not zero), Sent through Stripe, Owed now,
    Not yet due, Stripe retrying and Paid by hand all come from those lines' payout state. A row
    built over the whole makerspace is never kept, because a payee paid by another guild too would
    carry that guild's money (#1297 review). A row whose only activity is a share paid earlier that
    fell due in these dates still shows. The account badge is the payee's own and is carried over.
    Tab purchase lines carry no producer share and are left out.
    """
    from billing.reconciliation import _aggregate_lines, _build_groups

    aggregate = _aggregate_lines([line for line in lines if line.source_kind != "tab"], due_earlier, result.window)
    built = _build_groups(aggregate, {}, True, include_voting=False)
    badges = {
        (alloc.kind.value, alloc.recipient_id): alloc.payout_badge for rows in result.groups.values() for alloc in rows
    }
    scoped: dict[RecipientKind, list[RecipientAllocation]] = {}
    for kind, rows in built.items():
        kept = [alloc for alloc in rows if (kind.value, alloc.recipient_id) in wanted]
        for alloc in kept:
            alloc.payout_badge = badges.get((kind.value, alloc.recipient_id))
        scoped[kind] = kept
    return scoped


def _line_keys(line: TransactionLine, keys: frozenset[RecipientKey]) -> frozenset[RecipientKey]:
    """The recipients whose share of ``line`` is the viewer's.

    A cubby's guild share is paid to the payee the guild picked (#979), so on a cubby line, which
    is in scope only for its guild's leads and staff, that payee's share is the guild's. A tour credit (#1311) is in
    scope only for its earner, so its share is theirs whichever row holds it.
    """
    if line.source_kind == "tour_credit":
        return keys | set(line.shares)
    if line.source_kind != "cubby":
        return keys
    return keys | {key for key in line.shares if key[0] == "cubby_payee"}


def _as_theirs(line: TransactionLine, keys: frozenset[RecipientKey]) -> TransactionLine:
    """``line`` with the viewer's share on it, and how anyone else is paid and what Stripe kept taken off it."""
    theirs = _line_keys(line, keys)
    return replace(
        line,
        # An old class site signup (#1003) counts nothing, like an omitted line.
        viewer_share_cents=_share_of(line.shares, theirs, omitted=line.omitted or line.pre_cms),
        payouts={key: state for key, state in line.payouts.items() if key in theirs},
        payee_kept_share=False,
        kept_note="",
        note="",
        stripe_payment_intent_id="",
        stripe_balance_payment_intent_id="",
        stripe_fee_cents=None,
        stripe_net_cents=None,
        unread_fee=None,
    )


def _share_of(shares: dict[RecipientKey, int], keys: frozenset[RecipientKey], *, omitted: bool) -> int:
    """The viewer's cents of one line: the shares of every recipient that is theirs; nothing when omitted."""
    if omitted:
        return 0
    return sum(cents for key, cents in shares.items() if key in keys)


def _to_cents(amount: Decimal) -> int:
    """A dollar ``Decimal`` as whole cents, half up, as the reconciliation's tab lines round."""
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
