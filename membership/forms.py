"""Forms for the membership app."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any, cast

from django import forms
from django.core.exceptions import ValidationError

from core.models import Invite

from .models import Location, Member, MembershipPlan

#: The hint under every Location picker (#616).
LOCATION_HINT = "The area of the building it uses. Its guild page shows when the area is in use. Optional."


class LocationChoiceField(forms.ModelChoiceField):
    """A Location picker: each choice reads "Name (Guild)" so areas of different guilds stay apart."""

    def label_from_instance(self, obj: Any) -> str:
        return str(obj.picker_label)


def setup_location_field(form: forms.ModelForm, hint: str = LOCATION_HINT) -> None:
    """Turn a model form's ``area`` field into the Location picker.

    Lists the active locations plus the one the record already holds (``offered``), so a
    location deactivated since does not refuse every later save. Blank is always allowed.
    """
    current_id = form.instance.area_id
    form.fields["area"] = LocationChoiceField(
        queryset=Location.objects.offered(current_id=current_id),
        required=False,
        label="Location",
        empty_label="No location",
        help_text=hint,
    )


def tidy_name(text: str) -> str:
    """``text`` with its spaces collapsed and trimmed: how a stored name is shown and matched (#805)."""
    return " ".join(text.split())


def member_picker_key(text: str) -> str:
    """What a member picker matches on: ``text`` with its spaces collapsed and trimmed, case folded.

    A label and whatever was posted for it both go through this, so a name stored or typed
    with a leading, trailing or doubled space still finds its member (#805).
    """
    return tidy_name(text).casefold()


def _staff_label(member: Member) -> str:
    return member.staff_label


def member_picker_labels(
    members: Iterable[Member], *, name_of: Callable[[Member], str] = _staff_label
) -> dict[str, Member]:
    """The labels a member picker offers for ``members``, each to its member.

    A member is labelled by ``name_of``, their staff label ("Wren (Quinn Ashdown)") unless a picker
    shown to everyone asks for less (the kiln station passes the public name, #1659), with its spaces collapsed and trimmed (#805:
    36 stored names end in a space); two whose names then match get their member number
    after it (``"Sam Lee (#42)"``), so every label names exactly one person. The keys keep
    the members' order; look a posted value up with :func:`member_picker_key` against
    :func:`member_picker_lookup`. The Record Orientation and Give Credit pickers and the
    Add Inquiry picker (#794) share it.
    """
    named = [(tidy_name(name_of(m)), m) for m in members]
    name_counts = Counter(name.casefold() for name, _ in named)
    labels: dict[str, Member] = {}
    for name, candidate in named:
        labels[name if name_counts[name.casefold()] == 1 else f"{name} (#{candidate.pk})"] = candidate
    return labels


def member_picker_lookup(labels: dict[str, Member]) -> dict[str, Member]:
    """``labels`` keyed by :func:`member_picker_key`, for matching what was posted."""
    return {member_picker_key(label): member for label, member in labels.items()}


class MemberAdminForm(forms.ModelForm):
    """Admin form for Member with optional User creation."""

    create_user = forms.BooleanField(
        required=False,
        label="Create login immediately",
        help_text="Creates a User account so this person can log in right away.",
    )

    class Meta:
        model = Member
        fields = "__all__"


class InviteMemberForm(forms.Form):
    """Form for inviting a new member by email."""

    email = forms.EmailField(help_text="The person will receive a signup link at this address.")

    def clean_email(self) -> str:
        email = self.cleaned_data["email"]
        if Member.objects.filter(_pre_signup_email__iexact=email).exclude(status=Member.Status.INVITED).exists():
            raise ValidationError("A member with this email already exists.")
        if Invite.objects.filter(email__iexact=email, accepted_at__isnull=True).exists():
            raise ValidationError("A pending invite for this email already exists.")
        return email


class AddMemberForm(forms.Form):
    """Create a member directly, without the invite-plus-email flow.

    Staff use this to add someone straight to the roster. No invite is created and
    no email is sent; the person signs in later with a passwordless login code (an
    ACTIVE member is given a login-ready account automatically on save, and any
    other status has its User auto-created from this email on first sign-in — see
    ``plfog.adapters.AutoCreateUserLoginCodeForm``).
    """

    full_legal_name = forms.CharField(
        max_length=255,
        label="Full legal name",
        help_text="The name on their membership record.",
        error_messages={"required": "Enter the member's full legal name."},
    )
    email = forms.EmailField(
        label="Email",
        help_text="Where their one-time login code will be sent. No invite email goes out.",
    )
    membership_plan = forms.ModelChoiceField(
        queryset=MembershipPlan.objects.all(),
        label="Membership plan",
        help_text="Which plan this member is on.",
    )
    preferred_name = forms.CharField(
        max_length=255,
        required=False,
        label="Preferred name",
        help_text="What they like to be called, if different (optional).",
    )
    status = forms.ChoiceField(
        choices=Member.Status.choices,
        initial=Member.Status.ACTIVE,
        label="Status",
        help_text="Membership status. Active members get a login-ready account right away.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Placeholder plans are not offered once real ones exist (#1894).
        cast(forms.ModelChoiceField, self.fields["membership_plan"]).queryset = MembershipPlan.objects.offered()

    def clean_email(self) -> str:
        email = self.cleaned_data["email"]
        if Member.objects.filter(_pre_signup_email__iexact=email).exclude(status=Member.Status.INVITED).exists():
            raise ValidationError("A member with this email already exists.")
        return email

    def create_member(self) -> Member:
        """Create and return the Member from validated data.

        Must be called only after ``is_valid()``. The email is stored on
        ``_pre_signup_email``; an ACTIVE member is auto-provisioned a linked,
        passwordless User by the ``auto_provision_member_user`` signal (silently,
        no email), so no invite flow is involved.
        """
        return Member.objects.create(
            full_legal_name=self.cleaned_data["full_legal_name"],
            _pre_signup_email=self.cleaned_data["email"],
            preferred_name=self.cleaned_data["preferred_name"],
            membership_plan=self.cleaned_data["membership_plan"],
            status=self.cleaned_data["status"],
        )


class AddEmailAliasForm(forms.Form):
    """Admin form for adding an email alias to a linked member's User.

    Lives here rather than in plfog/ because email/user identity is a
    membership-domain concern. Validation rules:

    1. Email must not already exist on this user (case-insensitive).
    2. Email must not already exist on any other user (allauth unique-email
       handling is the ultimate guard, but we check first for a nicer message).

    THREE-EMAIL-STORE NOTE: This form only operates on allauth.EmailAddress.
    It never touches Member._pre_signup_email or MemberEmail staging rows.
    See the Email Model section of membership/AGENTS.md.
    """

    email = forms.EmailField(
        label="Email address",
        help_text="The new alias. It will be created verified and non-primary.",
    )

    def __init__(self, *args: Any, user: Any, **kwargs: Any) -> None:
        self._user = user
        super().__init__(*args, **kwargs)

    def clean_email(self) -> str:
        from allauth.account.models import EmailAddress

        email = self.cleaned_data["email"].lower()
        if EmailAddress.objects.filter(user=self._user, email__iexact=email).exists():
            raise ValidationError("This address is already on this member.")
        if EmailAddress.objects.filter(email__iexact=email).exclude(user=self._user).exists():
            raise ValidationError("This address is already tied to a different account.")
        return email
