"""The forms on Manage Memberships (#1894): the list's filters, a membership's terms, its last day, and a plan."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from airtable_sync.membership_push import mark, push_plan
from core.tasks import enqueue_on_commit
from membership import memberships
from membership.forms import tidy_name
from membership.memberships import EditClashError, EditValues, Terms
from membership.models import Member, MembershipPlan, plain_dollars

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import MemberQuerySet

#: What Paid says for someone who is not comped; the portal charges nobody for a membership yet.
OUTSIDE = "outside"
COMPED = "comped"
PAID_CHOICES = [(OUTSIDE, "Outside the Portal"), (COMPED, "Comped")]


class PlanChoiceField(forms.ModelChoiceField):
    """A plan picker naming each plan with its price; blank is no plan."""

    def label_from_instance(self, obj: Any) -> str:
        return cast(MembershipPlan, obj).choice_label


def _date_field(label: str, **kwargs: Any) -> forms.DateField:
    """A native date input whose whole box opens the picker (FRONTEND rule 14)."""
    return forms.DateField(
        label=label,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={
                "type": "date",
                "class": "pl-memberships-date",
                "@click": "(() => { try { $el.showPicker() } catch (e) {} })()",
            },
        ),
        **kwargs,
    )


class MembershipFilterForm(forms.Form):
    """The list's search and filters, all optional; a value it does not know is read as that filter's default."""

    ACTIVE = "active"
    ENDING = "ending"
    FORMER = "former"
    ALL = "all"
    NO_PLAN = "none"

    q = forms.CharField(
        required=False,
        label="Search",
        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Name or email", "autocomplete": "off"}),
    )
    status = forms.ChoiceField(
        required=False,
        label="Status",
        choices=[(ACTIVE, "Active"), (ENDING, "Ending"), (FORMER, "Former"), (ALL, "All")],
    )
    plan = forms.ChoiceField(required=False, label="Plan")
    paid = forms.ChoiceField(required=False, label="Paid", choices=[("", "Any"), *PAID_CHOICES])

    def __init__(self, data: Any) -> None:
        chosen = {name: data.get(name, "") for name in ("q", "status", "plan", "paid")}
        super().__init__({**chosen, "status": chosen["status"] or self.ACTIVE})
        plans = [(str(plan.pk), plan.name) for plan in MembershipPlan.objects.real()]
        cast(forms.ChoiceField, self.fields["plan"]).choices = [
            ("", "Any Plan"),
            *plans,
            (self.NO_PLAN, "No Plan"),
        ]
        for name in ("status", "plan", "paid"):
            self.fields[name].widget.attrs["onchange"] = "this.form.requestSubmit()"

    @property
    def params(self) -> dict[str, str]:
        """The filters in force, for the page links and to say whether anything is filtered."""
        self.is_valid()
        return {
            name: value for name, value in self.cleaned_data.items() if value and (name, value) != ("status", "active")
        }

    def rows(self) -> MemberQuerySet:
        """The memberships these filters leave, by name."""
        self.is_valid()
        chosen = self.cleaned_data
        rows = Member.objects.memberships()
        status = chosen.get("status", self.ACTIVE)
        if status == self.ACTIVE:
            rows = rows.filter(status=Member.Status.ACTIVE)
        elif status == self.ENDING:
            rows = rows.filter(membership_ends_on__isnull=False)
        elif status == self.FORMER:
            rows = rows.filter(status=Member.Status.FORMER)
        if plan := chosen.get("plan"):
            on_plan = (
                {"membership_plan__is_placeholder": True} if plan == self.NO_PLAN else {"membership_plan_id": plan}
            )
            rows = rows.filter(**on_plan)
        if paid := chosen.get("paid"):
            rows = rows.filter(own_monthly_price=0) if paid == COMPED else rows.exclude(own_monthly_price=0)
        if text := chosen.get("q"):
            rows = rows.filter(pk__in=Member.objects.matching_name_or_email(text).values("pk"))
        return rows.order_by("full_legal_name", "pk")


class TermsForm(forms.Form):
    """What someone pays: a plan, how it is paid, and their own price. The base of every membership form."""

    plan = PlanChoiceField(queryset=MembershipPlan.objects.none(), required=False, empty_label="No Plan", label="Plan")
    paid = forms.ChoiceField(
        choices=PAID_CHOICES, initial=OUTSIDE, label="Paid", widget=forms.Select(attrs={"x-model": "paid"})
    )
    own_price = forms.DecimalField(
        required=False,
        min_value=Decimal(0),
        max_digits=6,
        decimal_places=2,
        label="Their Own Price ($)",
        help_text="Leave empty to use the plan price.",
        widget=forms.NumberInput(attrs={"class": "pl-memberships-price", "inputmode": "decimal", "step": "0.01"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        cast(forms.ModelChoiceField, self.fields["plan"]).queryset = MembershipPlan.objects.real()

    @staticmethod
    def initial_terms(member: Member) -> dict[str, Any]:
        """The terms ``member`` is on now, as this form's initial values."""
        return {
            "plan": member.plan,
            "paid": COMPED if member.is_comped else OUTSIDE,
            "own_price": None if member.is_comped else member.own_monthly_price,
        }

    def terms(self) -> Terms:
        """The terms chosen; comped is an own price of $0, whatever was left typed in the hidden price box."""
        comped = self.cleaned_data["paid"] == COMPED
        return Terms(plan=self.cleaned_data["plan"], own_price=Decimal(0) if comped else self.cleaned_data["own_price"])


class StartMembershipForm(TermsForm):
    """Restart Membership: the terms, and the day it starts."""

    starts_on = _date_field(
        "Membership Starts",
        initial=timezone.localdate,
        help_text="A later day lists them under Starting Soon until it comes.",
    )

    def clean(self) -> dict[str, Any]:
        """Someone new to a membership has a price: a plan, their own price, or comped."""
        cleaned = super().clean() or {}
        if not self.errors and cleaned["plan"] is None and self.terms().own_price is None:
            self.add_error("plan", "Pick a plan, or give them their own price.")
        return cleaned

    def start(self, member: Member, *, by: User) -> Member:
        """Start ``member``'s membership with these terms."""
        return memberships.start(member, starts_on=self.cleaned_data["starts_on"], terms=self.terms(), by=by)


class AddMembershipForm(StartMembershipForm):
    """Add New Member. An email already on file is never made into a second person.

    After :meth:`is_valid` answers False, ``on_file`` is whoever the email belongs to, and ``can_start`` says the
    page may offer to start that person's membership: posting again with ``existing`` set to them accepts it.
    """

    # The account a new person signs in with holds each half of a name, and a login name, of at most 150 characters.
    full_legal_name = forms.CharField(max_length=150, label="Full Legal Name")
    email = forms.EmailField(max_length=150, label="Email")
    existing = forms.ModelChoiceField(
        queryset=Member.objects.filter(deleted_at=None), required=False, widget=forms.HiddenInput
    )

    field_order = ["full_legal_name", "email", "plan", "paid", "own_price", "starts_on", "existing"]

    on_file: Member | None = None

    @property
    def can_start(self) -> bool:
        """Whether the person on file holds no membership and is not already waiting to start one."""
        person = self.on_file
        return person is not None and not person.has_membership and person.membership_starts_on is None

    def clean_full_legal_name(self) -> str:
        return tidy_name(self.cleaned_data["full_legal_name"])

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        email = cleaned.get("email")
        if email:
            self.on_file = memberships.find(email)
        if self.on_file is not None and not (self.can_start and cleaned.get("existing") == self.on_file):
            raise ValidationError("That email is already on file.", code="on_file")
        return cleaned

    def save(self, *, by: User) -> Member:
        """Add the new person, or start the membership of the one on file the admin accepted."""
        if self.on_file is not None:
            return self.start(self.on_file, by=by)
        return memberships.add(
            name=self.cleaned_data["full_legal_name"],
            email=self.cleaned_data["email"],
            terms=self.terms(),
            starts_on=self.cleaned_data["starts_on"],
            by=by,
        )


class OpenedField(forms.CharField):
    """What an edit window showed when it opened, as JSON in a hidden input.

    A save is compared with it, so a window left open changes only what its admin changed. It decides nothing
    about access: a doctored one can only do what typing the values would.
    """

    widget = forms.HiddenInput

    def __init__(self) -> None:
        super().__init__(strip=False)

    def to_python(self, value: Any) -> Any:
        """The opening values; anything else refuses the save."""
        try:
            opened = json.loads(value or "")
        except (ValueError, RecursionError):
            opened = None
        if not isinstance(opened, dict):
            raise ValidationError(self.default_error_messages["required"])
        return opened

    def validate(self, value: Any) -> None:
        """Nothing more: :meth:`to_python` already refused a missing value."""


#: Shown above the form when its opening values never arrived, whose own field nobody can see.
_REOPEN = "Close this window and open it again."


def _opened_price(text: str) -> Decimal | None:
    price = Decimal(text) if text else None
    if price is not None and not price.is_finite():
        raise ValueError(text)
    return price


def _opened_text(text: Any) -> str:
    if not isinstance(text, str):
        raise TypeError("not text")
    return text


#: What reading opening values that are not the page's own can raise.
_NOT_OURS = (KeyError, TypeError, ValueError, ArithmeticError)


def _clash_message(shown: str) -> str:
    return f"Someone changed this to {shown} while this window was open. Save again to use yours instead."


def _price_shown(price: Decimal | None) -> str:
    if price is None:
        return "the plan price"
    return "Comped" if price == 0 else plain_dollars(price)


def _price_text(price: Decimal | None) -> str:
    """A price as the hidden and number inputs carry it, "" for none."""
    return "" if price is None else str(price)


class EditMembershipForm(TermsForm):
    """Edit Membership: the terms, the start date and the private note."""

    opened = OpenedField()

    starts_on = _date_field("Started")
    note = forms.CharField(
        required=False,
        label="Private Note",
        help_text="Only admins see this. It is the Notes field in Airtable.",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, member: Member, data: Any = None) -> None:
        upcoming = member.membership_starts_on is not None
        self.member = member
        started = member.membership_starts_on if upcoming else member.join_date
        super().__init__(
            data,
            initial={
                **self.initial_terms(member),
                "starts_on": started,
                "note": member.notes,
                "opened": self._dump(EditValues.of(member)),
            },
        )
        self.fields["starts_on"].label = "Membership Starts" if upcoming else "Started"
        # Old records have no start date, and an edit of their price must not make an admin invent one.
        self.fields["starts_on"].required = started is not None

    @staticmethod
    def _dump(values: EditValues) -> str:
        return json.dumps(
            {
                "plan": values.plan.pk if values.plan is not None else None,
                "own_price": _price_text(values.own_price),
                "starts_on": values.starts_on.isoformat() if values.starts_on is not None else "",
                "note": values.note,
            }
        )

    def clean_note(self) -> str:
        """The note with the browser's line endings undone."""
        return str(self.cleaned_data["note"]).replace("\r\n", "\n")

    def clean(self) -> dict[str, Any]:
        """Read back what the window opened with, for :meth:`save`."""
        cleaned = super().clean() or {}
        opened = cleaned.get("opened")
        if opened is None:
            raise ValidationError(_REOPEN)
        try:
            self.opened_with = EditValues(
                plan=MembershipPlan.objects.filter(pk=opened["plan"]).first(),
                own_price=_opened_price(opened["own_price"]),
                starts_on=date.fromisoformat(opened["starts_on"]) if opened["starts_on"] else None,
                note=_opened_text(opened["note"]),
            )
        except _NOT_OURS as exc:
            raise ValidationError(_REOPEN) from exc
        if cleaned.get("note") == self.opened_with.note.replace("\r\n", "\n").strip():
            cleaned["note"] = self.opened_with.note  # Only spacing the browser dropped, which is no edit.
        return cleaned

    def save(self, *, by: User) -> Member:
        """Save what changed since the window opened.

        Raises:
            EditClashError: Somebody else changed the same field; :meth:`show_clashes` puts that on the form.
        """
        return memberships.edit(
            self.member,
            terms=self.terms(),
            starts_on=self.cleaned_data["starts_on"],
            note=self.cleaned_data["note"],
            by=by,
            opened=self.opened_with,
        )

    def show_clashes(self, error: EditClashError) -> None:
        """Say beside each clashing field what it holds now, and bring the rest of the window up to date.

        What this admin typed stays in their own fields; saving again then replaces the value they were just shown.
        """
        now = error.current
        day = now.starts_on
        current: dict[str, dict[str, Any]] = {
            "plan": {"plan": now.plan.pk if now.plan is not None else ""},
            "own_price": {
                "paid": COMPED if now.own_price == 0 else OUTSIDE,
                "own_price": "" if now.own_price == 0 else _price_text(now.own_price),
            },
            "starts_on": {"starts_on": day.isoformat() if day is not None else ""},
            "note": {"note": now.note},
        }
        comped = self.cleaned_data["paid"] == COMPED
        data = {name: self.data.get(name, "") for name in self.fields}
        for name, values in current.items():
            if name not in error.changed:
                data.update(values)
        self.data = {**data, "opened": self._dump(now)}
        shown = {
            "plan": now.plan.choice_label if now.plan is not None else "No Plan",
            "own_price": _price_shown(now.own_price),
            "starts_on": f"{day:%b} {day.day}, {day.year}" if day is not None else "no date",
            "note": f'"{now.note}"' if now.note else "an empty note",
        }
        for name in sorted(error.clashes):
            # A comped member's price box is hidden, so the message goes by Paid.
            self.add_error("paid" if name == "own_price" and comped else name, _clash_message(shown[name]))


class CancelMembershipForm(forms.Form):
    """Cancel Membership: the last day with access, today by default, and why they are leaving."""

    last_day = _date_field("Last Day")
    reason = forms.CharField(
        required=False,
        label="Reason (Optional)",
        help_text="Saved in Airtable as their reason for leaving.",
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def __init__(self, member: Member, data: Any = None) -> None:
        self.member = member
        last_day: date = member.membership_ends_on or timezone.localdate()
        super().__init__(data, initial={"last_day": last_day, "reason": member.typed_leaving_reason})

    def clean_reason(self) -> str:
        """The reason with the browser's line endings undone."""
        return str(self.cleaned_data["reason"]).replace("\r\n", "\n")

    def save(self, *, by: User) -> Member:
        """End the membership after the chosen day."""
        return memberships.cancel(
            self.member, last_day=self.cleaned_data["last_day"], reason=self.cleaned_data["reason"], by=by
        )


class MembershipPlanForm(forms.ModelForm):
    """Add or edit a plan on the Plans tab; what changed is written to Airtable's PLANS table.

    An edit takes its plan locked, and like :class:`EditMembershipForm` applies only what differs from what the
    window opened with.
    """

    opened = OpenedField()

    class Meta:
        model = MembershipPlan
        fields = ["name", "monthly_price"]
        labels = {"name": "Plan Name", "monthly_price": "Price a Month ($)"}
        help_texts = {"name": "", "monthly_price": ""}
        widgets = {
            "name": forms.TextInput(attrs={"autocomplete": "off"}),
            "monthly_price": forms.NumberInput(
                attrs={"class": "pl-memberships-price", "inputmode": "decimal", "step": "0.01", "min": "0"}
            ),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["monthly_price"].required = True
        self.current = {"name": self.instance.name, "monthly_price": self.instance.monthly_price}
        if self.instance.pk is None:
            del self.fields["opened"]
        else:
            self.initial["opened"] = self._dump()

    def _dump(self) -> str:
        price = self.current["monthly_price"]
        return json.dumps({"name": self.current["name"], "monthly_price": _price_text(price)})

    def clean(self) -> dict[str, Any]:
        """Keep a value somebody else changed since, unless this admin changed the same one: then refuse, naming it."""
        cleaned = super().clean() or {}
        if self.instance.pk is None:
            return cleaned
        opened = cleaned.get("opened")
        if opened is None:
            raise ValidationError(_REOPEN)
        try:
            had = {"name": _opened_text(opened["name"]), "monthly_price": _opened_price(opened["monthly_price"])}
        except _NOT_OURS as exc:
            raise ValidationError(_REOPEN) from exc
        if self.errors:
            return cleaned
        typed = {name: cleaned[name] for name in self.current}
        touched = {name for name in typed if typed[name] != had[name]}
        clashes = [name for name in typed if name in touched and self.current[name] not in (had[name], typed[name])]
        cleaned.update({name: value for name, value in self.current.items() if name not in touched})
        if clashes:
            price = self.current["monthly_price"]
            shown = {
                "name": self.current["name"],
                "monthly_price": "no price" if price is None else plain_dollars(price),
            }
            fresh = {"name": self.current["name"], "monthly_price": _price_text(price)}
            data = {key: self.data[key] for key in self.data}
            data.update({self.add_prefix(name): value for name, value in fresh.items() if name not in touched})
            self.data = {**data, self.add_prefix("opened"): self._dump()}
            for name in clashes:
                self.add_error(name, _clash_message(shown[name]))
        return cleaned

    def clean_name(self) -> str:
        name = tidy_name(self.cleaned_data["name"])
        if MembershipPlan.objects.real().exclude(pk=self.instance.pk).filter(name__iexact=name).exists():
            raise ValidationError("Another plan has that name.")
        return name

    def clean_monthly_price(self) -> Decimal:
        price: Decimal = self.cleaned_data["monthly_price"]
        if price < 0:
            raise ValidationError("A price cannot be below $0.")
        return price

    def save(self, commit: bool = True) -> MembershipPlan:
        """Save the plan and queue its changed fields for Airtable; an unchanged one queues nothing."""
        plan: MembershipPlan = super().save(commit=False)
        changed = [name for name, value in self.current.items() if self.cleaned_data[name] != value]
        if not changed:
            return plan
        mark(plan, changed)
        plan.save()
        enqueue_on_commit(push_plan, plan.pk)
        return plan
