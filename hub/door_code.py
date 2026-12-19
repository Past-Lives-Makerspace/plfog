"""The Door Code on the member portal home page (#813): a box in the header on wide screens, a card under the quick links on narrower ones.

``DoorCodeView.for_request`` decides what one viewer gets: the code for an active member or a
signed in INVITED member (#1776), the code plus the Change control and the changer's name for an
admin, and nothing for anyone else. Both gates read ``request.view_as``, so an admin previewing as
Guest sees what a guest sees.
``DoorCodeForm`` is the admin's one field; ``hub.door_code_views`` saves it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django import forms
from django.db import transaction

from core.models import SiteConfiguration
from membership.models import AnnouncementDraft, Member
from membership.names import user_name_or_email

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.http import HttpRequest

DOOR_CODE_MAX_LENGTH = SiteConfiguration._meta.get_field("door_code").max_length
BLANK_MESSAGE = "Enter a door code."


@dataclass(frozen=True)
class DoorCodeView:
    """What the home page's Door Code shows one viewer, once tapped to reveal.

    ``code`` is blank while none is set; the template shows members nothing then and shows
    admins a prompt to set one. ``changed_by`` is filled for admins only.
    """

    # Kept out of the repr so a Sentry frame dump or a log line never carries the code.
    code: str = field(repr=False)
    changed_at: datetime | None
    can_change: bool
    changed_by: str = ""

    @classmethod
    def for_request(cls, request: HttpRequest) -> DoorCodeView | None:
        """The door code for this viewer, or None when they may not see the code.

        A viewer holding the member role sees it, and ``compute_actual_roles`` gives that role
        to an ACTIVE member (or a superuser) alone. A signed in INVITED member sees it too
        (#1776), without Change, though they hold no member role: their Pending paperwork
        should not keep them at the door. An unlinked account, a guest, a former or suspended
        member never sees it. An admin previewing a role below admin loses the Change control;
        previewing Guest loses the door code, since an admin's actual roles hold admin and so
        never pass the invited check.
        """
        view_as = request.view_as  # type: ignore[attr-defined]  # ViewAsMiddleware sets it
        if view_as.is_member:
            can_change = bool(view_as.is_admin)
        elif not view_as.actual_is_admin and _is_invited(request):
            can_change = False
        else:
            return None
        config = SiteConfiguration.load()
        changed_by = ""
        if can_change and config.door_code_changed_by_id is not None:
            changed_by = user_name_or_email(config.door_code_changed_by)  # type: ignore[arg-type]  # id checked
        return cls(
            code=config.door_code,
            changed_at=config.door_code_changed_at,
            can_change=can_change,
            changed_by=changed_by,
        )

    @property
    def is_shown(self) -> bool:
        """Members see the door code only once a code is set; admins always, to set one."""
        return bool(self.code) or self.can_change


def _is_invited(request: HttpRequest) -> bool:
    """True when the signed in viewer's own linked Member is INVITED (a missing Member reads as False)."""
    member: Member | None = getattr(request.user, "member", None)
    return member is not None and member.status == Member.Status.INVITED


class DoorCodeForm(forms.Form):
    """The admin's Change form: any short text, trimmed, 1 to 20 characters."""

    door_code = forms.CharField(
        max_length=DOOR_CODE_MAX_LENGTH,
        strip=True,
        label="Door code",
        help_text=f"Up to {DOOR_CODE_MAX_LENGTH} characters. Members see it on their home page as soon as you save.",
        error_messages={
            "required": BLANK_MESSAGE,
            "max_length": f"Keep the door code to {DOOR_CODE_MAX_LENGTH} characters or fewer.",
        },
        widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # No HTML maxlength: the browser counts a pasted leading space before the server trims
        # it, so " " plus a 20 character code would arrive cut to a wrong 19. The server's
        # message covers a code that really is too long.
        self.fields["door_code"].widget.attrs.pop("maxlength", None)

    def save(self, *, by: User, now: datetime) -> AnnouncementDraft | None:
        """Store the code and draft its announcement to every member (#1416).

        Who saved it and when are stamped only when it changed, and only then is the
        announcement drafted (:meth:`AnnouncementDraft.draft_door_code`), in the same transaction.

        Returns:
            The drafted announcement, or None when the code was already the stored one.
        """
        code = self.cleaned_data["door_code"]
        with transaction.atomic():
            if not SiteConfiguration.load().set_door_code(code, by=by, now=now):
                return None
            return AnnouncementDraft.draft_door_code(code, by=by)
