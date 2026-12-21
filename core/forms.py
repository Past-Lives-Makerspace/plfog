"""Core app forms."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django import forms
from django.db import models

from core.features import FeatureState
from core.models import FeedbackRequest
from membership.models import Member


class NewsletterSignupForm(forms.Form):
    """Standalone newsletter signup — anyone can subscribe to the audience."""

    email = forms.EmailField(label="Email address")
    first_name = forms.CharField(max_length=100, required=False, label="First name (optional)")
    last_name = forms.CharField(max_length=100, required=False, label="Last name (optional)")

    def subscribe(self) -> bool:
        """Push the form data to Mailchimp. Returns True on success.

        Returns False when Mailchimp is disabled (no api_key/list_id) or when
        the subscribe call fails. The view turns this into a user-facing error.
        """
        from core.integrations.mailchimp import MailchimpClient

        client = MailchimpClient.from_site_config()
        if not client.enabled:
            return False
        return client.subscribe(
            email=self.cleaned_data["email"],
            first_name=self.cleaned_data.get("first_name", ""),
            last_name=self.cleaned_data.get("last_name", ""),
            tags=["newsletter"],
        )


class FindAccountForm(forms.Form):
    """Look up a member by name and send a login link to the email on file."""

    name = forms.CharField(
        max_length=255,
        help_text="Enter your full legal name or preferred name.",
    )

    def send_login_email(self) -> None:
        """If a matching member exists, send a login link to their email on file."""
        name = self.cleaned_data["name"].strip()
        member = (
            Member.objects.filter(status=Member.Status.ACTIVE)
            .filter(
                models.Q(full_legal_name__iexact=name) | models.Q(preferred_name__iexact=name),
            )
            .first()
        )
        if member is None or not member.primary_email:
            return

        current_site = Site.objects.get_current()
        protocol = "https" if not settings.DEBUG else "http"
        login_url = f"{protocol}://{current_site.domain}/accounts/login/"

        from core import email as core_email

        core_email.send(
            to=member.primary_email,
            subject="Your Past Lives Account",
            trigger_kind="core.find_account",
            text_body=(
                f"Hi {member.greeting_name},\n\n"
                f"Welcome back! Your account email is: {member.primary_email}\n\n"
                f"You can log in here:\n{login_url}\n\n"
                f"If you didn't request this, you can safely ignore this email."
            ),
        )


class FeedbackApiUpdateForm(forms.Form):
    """A ``PATCH /api/v1/feedback/<pk>/`` body, with what was left out filled from the saved request (#1220).

    Checks only the shape of each value. Which status a request may take, and when a comment
    is required, is :meth:`core.models.FeedbackRequest.update_refusal`'s, so the API refuses
    in the inbox page's words.
    """

    status = forms.ChoiceField(choices=[])
    comment = forms.CharField(required=False, strip=False)
    github_issue_url = forms.URLField(required=False, assume_scheme="https")
    # A user id, or null to unassign (#1678). Left out, the field is dropped (``changes_assignee``),
    # so a saved assignee who has since been deactivated never blocks a status or comment PATCH.
    assignee = forms.ModelChoiceField(
        queryset=get_user_model().objects.filter(is_active=True),
        required=False,
        error_messages={"invalid_choice": "No active account has that id."},
    )

    def __init__(self, data: Mapping[str, Any], *, feedback_request: FeedbackRequest) -> None:
        saved = {
            "status": feedback_request.status,
            "comment": "",
            "github_issue_url": feedback_request.github_issue_url,
        }
        filled = {key: data.get(key, default) for key, default in saved.items()}
        #: Whether this PATCH sent ``assignee``; only then is it checked and saved.
        self.changes_assignee = "assignee" in data
        if self.changes_assignee:
            filled["assignee"] = data["assignee"]
        super().__init__(filled)
        if not self.changes_assignee:
            del self.fields["assignee"]
        cast(forms.ChoiceField, self.fields["status"]).choices = FeedbackRequest.Status.choices


class FeedbackApiCommentForm(forms.Form):
    """A ``POST /api/v1/feedback/<pk>/comment/`` body: the comment's text. Photos go through the inbox page."""

    body = forms.CharField()


class FeatureApiStateForm(forms.Form):
    """A ``PATCH /api/v1/features/<key>/`` body (#1815): the state, and the Coming soon message when sent.

    The same choices and length Manage Features' card allows. ``message`` left out keeps the saved
    one (:attr:`message_or_none`), as a card whose message box was not touched does.
    """

    state = forms.ChoiceField(choices=FeatureState.choices)
    message = forms.CharField(max_length=200, required=False, strip=False)

    def __init__(self, data: Mapping[str, Any]) -> None:
        #: Whether this PATCH sent ``message``; only then is it saved.
        self.changes_message = "message" in data
        super().__init__(data)

    @property
    def message_or_none(self) -> str | None:
        """The message to save, or None to keep the saved one."""
        return self.cleaned_data["message"] if self.changes_message else None


class FeatureApiPersonForm(forms.Form):
    """A ``POST /api/v1/features/<key>/people/`` body (#1815): the member to add.

    Only the members the Manage Features search offers: active, and not hidden from pickers.
    """

    member = forms.ModelChoiceField(
        queryset=Member.objects.active().without_hidden(),
        error_messages={"invalid_choice": "No active member has that id."},
    )
