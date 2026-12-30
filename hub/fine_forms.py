"""Forms for fines (#1676): writing one, contesting it, deciding it, and agreeing work instead of payment.

The money is never worked out here: :func:`billing.fines.split_fine` is, from the cleaned inputs, for the
saved fine and for the form's live amount alike.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms.models import construct_instance
from django.urls import reverse
from django.utils import timezone

from billing import fines
from billing.models import Fine, FineRecompense
from core.images import image_upload_refusal
from membership.models import Guild, Member
from membership.permissions import actionable_members, fining_guilds, is_effective_staff

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile
    from django.http import HttpRequest

#: The guild choice that means none: told apart from a guild not picked yet.
NO_GUILD = "none"
TEXT_LIMIT = 2000
NOTE_LIMIT = 500


class _MemberChoice(forms.ModelChoiceField):
    """A member picked from a list, named the way staff screens name them."""

    def label_from_instance(self, obj: Any) -> str:
        return str(obj.staff_label)


class _Words(forms.CharField):
    """What a person typed, its line breaks one character each.

    A browser counts a line break as one against ``maxlength`` and posts it as two, so the limit is checked
    on the text as the browser counted it.
    """

    def to_python(self, value: Any) -> Any:
        text = super().to_python(value) or ""
        return text.replace("\r\n", "\n").replace("\r", "\n")


class FineForm(forms.ModelForm):
    """Write or edit an unsent fine, for a member the viewer may act on and a guild they may fine for.

    A draft may leave out what is not known yet; :attr:`sending` asks for all of it. What a tier does not
    use is cleared, so a fine moved from one tier to another keeps nothing of the first.
    """

    guild = forms.ChoiceField(label="Guild")
    nuisance_amount = forms.TypedChoiceField(
        label="Amount",
        coerce=Decimal,
        empty_value=None,
        required=False,
        choices=[("", "Choose an amount"), *((str(amount), f"${amount}") for amount in fines.NUISANCE_AMOUNTS)],
    )
    tier = forms.TypedChoiceField(
        label="Tier", coerce=int, choices=Fine.Tier.choices, widget=forms.RadioSelect(attrs={"x-model": "tier"})
    )
    form_key = forms.UUIDField(widget=forms.HiddenInput)
    remove_photo = forms.BooleanField(label="Remove the photo", required=False)

    #: One line under each tier's name on the form, by the choice's value as it posts.
    TIER_HINTS = {
        "1": "$5 to $50. For breaking a rule.",
        "2": "$50 an hour of work to put it right.",
        "3": "Parts at cost plus 20%, and any labor.",
        "4": "SawStop activation $200, dumpster misuse $100.",
    }

    #: What each tier reads; the rest is cleared.
    _USED = {
        Fine.Tier.NUISANCE: {"nuisance_amount"},
        Fine.Tier.LABOR: {"labor_hours", "labor_payee"},
        Fine.Tier.DAMAGE: {"parts_cost", "parts_payee", "labor_hours", "labor_payee"},
        Fine.Tier.NAMED: {"named_fine"},
    }

    class Meta:
        model = Fine
        fields = [
            "member",
            "incident_date",
            "description",
            "photo",
            "tier",
            "named_fine",
            "labor_hours",
            "labor_payee",
            "parts_cost",
            "parts_payee",
            "source_of_authority",
        ]
        field_classes = {
            "member": _MemberChoice,
            "description": _Words,
            "labor_payee": _MemberChoice,
            "parts_payee": _MemberChoice,
            "source_of_authority": _MemberChoice,
        }
        labels = {
            "member": "Member",
            "incident_date": "When it happened",
            "description": "What happened",
            "photo": "Photo (optional)",
            "named_fine": "Which fine",
            "labor_hours": "Hours of labor",
            "labor_payee": "Who did the work",
            "parts_cost": "What the parts cost ($)",
            "parts_payee": "Who paid for the parts",
            "source_of_authority": "Source of authority",
        }
        help_texts = {
            "member": "",
            "incident_date": "",
            "description": "The member reads this in the notice.",
            "photo": "",
            "named_fine": "",
            "labor_hours": "$50 an hour. For damage with no labor, leave it blank.",
            "labor_payee": "",
            "parts_cost": "At cost. Not in yet? Save a draft and send it when the receipt is.",
            "parts_payee": "",
            "source_of_authority": "Whose call this fine is: an officer of the guild, or an admin.",
        }
        widgets = {
            "incident_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "description": forms.Textarea(attrs={"rows": 4, "maxlength": TEXT_LIMIT}),
            "labor_hours": forms.NumberInput(attrs={"min": "0.01", "step": "0.01", "inputmode": "decimal"}),
            "parts_cost": forms.NumberInput(attrs={"min": "0.01", "step": "0.01", "inputmode": "decimal"}),
        }

    def __init__(self, *args: Any, request: HttpRequest, sending: bool = False, **kwargs: Any) -> None:
        """Offer only what this viewer may pick; a GET may name the member and guild it opens on."""
        super().__init__(*args, **kwargs)
        self.request = request
        self.sending = sending
        self.writer: Member = request.user.member  # type: ignore[union-attr]  # the view requires one
        self._guilds = list(fining_guilds(request))
        people = actionable_members(request).active().order_by("full_legal_name")  # type: ignore[attr-defined]
        self.fields["member"].queryset = people.exclude(pk=self.writer.pk)  # type: ignore[attr-defined]
        payees = Member.objects.active().filter(
            Q(pk__in=people.order_by().values("pk")) | Q(pk__in=self._already_named())
        )
        for name in ("labor_payee", "parts_payee"):
            self.fields[name].queryset = payees.order_by("full_legal_name")  # type: ignore[attr-defined]
            self.fields[name].empty_label = "Choose a member"  # type: ignore[attr-defined]
        self.fields["member"].empty_label = "Choose a member"  # type: ignore[attr-defined]
        self._offer_authorities()
        self._offer_guilds()
        self.fields["incident_date"].widget.attrs["max"] = timezone.localdate().isoformat()
        self.fields["member"].widget.attrs.update(
            {"hx-get": reverse("hub_fine_history"), "hx-trigger": "change", "hx-target": "[data-fine-history]"}
        )
        self.fields["named_fine"].widget.attrs["x-model"] = "named"
        self.fields["named_fine"].required = False
        self.fields["named_fine"].choices = [("", "Choose a fine"), *Fine.Named.choices]  # type: ignore[attr-defined]
        if self.instance.pk is None:
            self.initial.setdefault("form_key", uuid4())
            self.initial.setdefault("incident_date", timezone.localdate())
            self.initial.setdefault("source_of_authority", self.writer.pk)
        else:
            self.fields["member"].disabled = True
            self.fields["member"].queryset = Member.objects.filter(pk=self.instance.member_id)  # type: ignore[attr-defined]
            self.initial["form_key"] = self.instance.form_key
            self.initial["guild"] = str(self.instance.guild_id or NO_GUILD)
            if self.instance.tier == Fine.Tier.NUISANCE and self.instance.amount:
                self.initial["nuisance_amount"] = str(self.instance.amount.quantize(Decimal("1")))

    def _already_named(self) -> set[int]:
        """The writer, and whoever an edited fine names already, stay on the payee lists."""
        named = {self.writer.pk, self.instance.labor_payee_id, self.instance.parts_payee_id}
        return {pk for pk in named if pk is not None}

    def _offer_authorities(self) -> None:
        """Every officer of a guild on offer, and the admins; :meth:`clean` holds the pick to the chosen guild."""
        field = self.fields["source_of_authority"]
        field.queryset = fines.authorities(*self._guilds).order_by("full_legal_name")  # type: ignore[attr-defined]
        field.empty_label = "Choose who"  # type: ignore[attr-defined]

    def _offer_guilds(self) -> None:
        choices = [(str(guild.pk), guild.name) for guild in self._guilds]
        if is_effective_staff(self.request):
            choices.append((NO_GUILD, "No guild space involved"))
        if len(choices) > 1:
            choices.insert(0, ("", "Choose a guild"))
        self.fields["guild"].choices = choices  # type: ignore[attr-defined]

    def clean_guild(self) -> Guild | None:
        picked = self.cleaned_data["guild"]
        if picked == NO_GUILD:
            return None
        return next(guild for guild in self._guilds if str(guild.pk) == picked)

    def clean_incident_date(self) -> Any:
        day = self.cleaned_data["incident_date"]
        if day > timezone.localdate():
            raise ValidationError("Pick today or a day before it.")
        return day

    def clean_description(self) -> str:
        text: str = self.cleaned_data["description"].strip()
        if len(text) > TEXT_LIMIT:
            raise ValidationError(f"Keep it to {TEXT_LIMIT:,} characters.")
        return text

    def clean_photo(self) -> Any:
        photo: UploadedFile | None = self.cleaned_data.get("photo")
        if photo and "photo" in self.files:
            refusal = image_upload_refusal(photo)
            if refusal:
                raise ValidationError(refusal)
        return photo

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        tier = cleaned.get("tier")
        if tier is None:
            return cleaned
        used = set(self._USED[tier])
        if tier == Fine.Tier.NAMED and cleaned.get("named_fine") == Fine.Named.SAWSTOP:
            used |= {"labor_payee", "parts_payee"}
        for name in ("nuisance_amount", "labor_hours", "labor_payee", "parts_cost", "parts_payee"):
            if name not in used:
                cleaned[name] = None
                self.errors.pop(name, None)  # a leftover in a field this tier hides
        if tier != Fine.Tier.NAMED:
            cleaned["named_fine"] = ""
        elif not cleaned.get("named_fine"):
            self.add_error("named_fine", "Choose which fine.")
        self._check_split(cleaned)
        self._check_people(cleaned)
        return cleaned

    def _check_split(self, cleaned: dict[str, Any]) -> None:
        if self.errors.keys() & {"guild", "named_fine", "nuisance_amount", "labor_hours", "parts_cost"}:
            return
        try:
            self.lines(cleaned)
        except fines.FineError as error:
            text = str(error)
            field = "labor_hours" if "labor" in text else "parts_cost" if "cost" in text else "guild"
            self.add_error(field, text)

    def _check_people(self, cleaned: dict[str, Any]) -> None:
        member = cleaned.get("member")
        for name in ("labor_payee", "parts_payee"):
            if member is not None and cleaned.get(name) == member:
                self.add_error(name, "The member being fined can't be paid by their own fine.")
        authority = cleaned.get("source_of_authority")
        if authority is None or "guild" not in cleaned:
            return
        if member is not None and authority == member:
            self.add_error("source_of_authority", "The member being fined can't be the source of authority.")
        elif not fines.authorities(*([cleaned["guild"]] if cleaned["guild"] else [])).filter(pk=authority.pk).exists():
            self.add_error("source_of_authority", "Pick an officer of that guild, or an admin.")

    def lines(self, cleaned: dict[str, Any] | None = None) -> list[fines.Line]:
        """The split of what is on the form now.

        Raises:
            FineError: An input is outside the policy's bounds.
        """
        data = self.cleaned_data if cleaned is None else cleaned
        return fines.split_fine(
            tier=data["tier"],
            has_guild=data["guild"] is not None,
            named_fine=data["named_fine"],
            nuisance_amount=data.get("nuisance_amount"),
            labor_hours=data.get("labor_hours"),
            parts_cost=data.get("parts_cost"),
        )

    def fine(self) -> Fine:
        """The unsaved fine the cleaned form describes, for the live amount and for :meth:`save_draft`."""
        fine = self.instance
        fine.guild = self.cleaned_data["guild"]
        if fine.pk is None:
            fine.issued_by = self.writer
            fine.form_key = self.cleaned_data["form_key"]
        if self.cleaned_data.get("remove_photo") and "photo" not in self.files:
            fine.photo = ""
        return fine

    def _post_clean(self) -> None:
        """Fill the instance, then ask for what a draft may wait for and a notice may not.

        The model's own validation is skipped: a draft may be incomplete, and :mod:`billing.fines` holds the rules.
        """
        self.instance = construct_instance(self, self.instance, self._meta.fields, self._meta.exclude)
        # construct_instance leaves a field with a default alone when the post never named it.
        self.instance.named_fine = self.cleaned_data.get("named_fine", "")
        if self.sending and "tier" in self.cleaned_data:
            for name in fines.missing(self.instance):
                if self.cleaned_data.get(name) is None and name not in self.errors:
                    self.add_error(name, "The notice can't go out without this.")

    def save_draft(self) -> Fine:
        return fines.save_draft(self.fine(), nuisance_amount=self.cleaned_data.get("nuisance_amount"))


class ContestForm(forms.Form):
    """Why the member contests their fine."""

    text = _Words(
        label="Why are you contesting it?",
        max_length=TEXT_LIMIT,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Whoever decides it reads this. Say what they should know.",
    )


class DecisionForm(forms.Form):
    """Uphold, reduce or void a contested fine, and say why. One that stands is only reduced or voided."""

    decision = forms.ChoiceField(
        label="Decision",
        widget=forms.RadioSelect(attrs={"x-model": "decision"}),
        choices=[
            (Fine.Decision.UPHOLD, "Uphold"),
            (Fine.Decision.REDUCE, "Reduce"),
            (Fine.Decision.VOID, "Void"),
        ],
    )
    amount = forms.DecimalField(
        label="New amount ($)",
        required=False,
        max_digits=10,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"min": "0.01", "step": "0.01", "inputmode": "decimal"}),
    )
    note = _Words(
        label="Why",
        max_length=TEXT_LIMIT,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="The member reads this.",
    )

    def __init__(self, *args: Any, fine: Fine, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fine = fine
        if fine.can_change:
            decision = cast("forms.ChoiceField", self.fields["decision"])
            decision.choices = [(Fine.Decision.REDUCE, "Reduce"), (Fine.Decision.VOID, "Void")]

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        if cleaned.get("decision") != Fine.Decision.REDUCE:
            cleaned["amount"] = None
            self.errors.pop("amount", None)  # typed before another choice hid it
        elif "amount" not in self.errors:
            problem = fines.reduction_problem(self.fine, cleaned.get("amount"))
            if problem:
                self.add_error("amount", problem)
        return cleaned


class HoldForm(forms.Form):
    """Work the member may do instead of paying a fine: which kind, how much of it that covers, by when, and what."""

    ALL, PART = "all", "part"

    kind = forms.ChoiceField(label="What kind", widget=forms.RadioSelect, choices=FineRecompense.Kind.choices)
    scope = forms.ChoiceField(
        label="What it covers",
        widget=forms.RadioSelect(attrs={"x-model": "scope"}),
        choices=[(ALL, "All of the fine"), (PART, "Part of the fine")],
    )
    covers = forms.DecimalField(
        label="Amount it takes off ($)",
        required=False,
        max_digits=10,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"min": "0.01", "step": "0.01", "inputmode": "decimal"}),
    )
    due_on = forms.DateField(label="Finish by", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    note = _Words(
        label="What they will do",
        max_length=NOTE_LIMIT,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="The member reads this.",
    )

    def __init__(self, *args: Any, fine: Fine, **kwargs: Any) -> None:
        # Ids of its own: the decision form can be on the same page, with a note too.
        super().__init__(*args, **{**kwargs, "auto_id": "id_work_%s"})
        self.fine = fine
        self.fields["due_on"].widget.attrs["min"] = timezone.localdate().isoformat()

    def clean_due_on(self) -> date:
        day: date = self.cleaned_data["due_on"]
        if day < timezone.localdate():
            raise ValidationError("Pick today or a later day.")
        return day

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or self.cleaned_data
        if cleaned.get("scope") != self.PART:
            cleaned["covers"] = None
            self.errors.pop("covers", None)  # typed before another choice hid it
        elif "covers" not in self.errors:
            problem = fines.covers_problem(self.fine, cleaned.get("covers") or Decimal(0))
            if problem:
                self.add_error("covers", problem)
        return cleaned
