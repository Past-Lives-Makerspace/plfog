"""The forms on Manage Memberships (#1894): the list's filters, a membership's terms, its last day, and a plan."""

from __future__ import annotations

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
from membership.memberships import Terms
from membership.models import Member, MembershipPlan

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


class EditMembershipForm(TermsForm):
    """Edit Membership: the terms, the start date and the private note."""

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
        super().__init__(data, initial={**self.initial_terms(member), "starts_on": started, "note": member.notes})
        self.fields["starts_on"].label = "Membership Starts" if upcoming else "Started"
        # Old records have no start date, and an edit of their price must not make an admin invent one.
        self.fields["starts_on"].required = started is not None

    def clean_note(self) -> str:
        """The note as Airtable had it when only the browser's line endings differ, so opening it changes nothing."""
        return str(self.cleaned_data["note"]).replace("\r\n", "\n")

    def save(self, *, by: User) -> Member:
        """Save what changed."""
        return memberships.edit(
            self.member,
            terms=self.terms(),
            starts_on=self.cleaned_data["starts_on"],
            note=self.cleaned_data["note"],
            by=by,
        )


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
        super().__init__(data, initial={"last_day": last_day, "reason": member.leaving_reason})

    def clean_reason(self) -> str:
        """As :meth:`EditMembershipForm.clean_note`."""
        return str(self.cleaned_data["reason"]).replace("\r\n", "\n")

    def save(self, *, by: User) -> Member:
        """End the membership after the chosen day."""
        return memberships.cancel(
            self.member, last_day=self.cleaned_data["last_day"], reason=self.cleaned_data["reason"], by=by
        )


class MembershipPlanForm(forms.ModelForm):
    """Add or edit a plan on the Plans tab; what changed is written to Airtable's PLANS table."""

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
        if not self.changed_data:
            return plan
        mark(plan, self.changed_data)
        plan.save()
        enqueue_on_commit(push_plan, plan.pk)
        return plan
