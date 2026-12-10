"""The Social Media tab's row of tabs (#1457, part 3): who sees which, in one place for every page."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.urls import reverse

from hub.view_as import (
    has_social_archive_access,
    has_social_calendar_access,
    has_social_manager_access,
    has_social_submit_access,
)

if TYPE_CHECKING:
    from django.http import HttpRequest


@dataclass(frozen=True)
class Tab:
    """One tab: its key (``data-social-tab``), its label and where it goes."""

    key: str
    label: str
    url_name: str

    @property
    def url(self) -> str:
        return reverse(self.url_name)


SUBMIT = Tab("submit", "Submit a Post", "social:submit")
INBOX = Tab("inbox", "Inbox", "social:inbox")
CALENDAR = Tab("calendar", "Content Calendar", "social:calendar")
CLASS_CALENDAR = Tab("classes", "Class Calendar", "social:class_calendar")
ARCHIVE = Tab("archive", "Archive", "social:archive")
NEWSLETTER = Tab("newsletter", "Newsletter", "social:newsletter")
SETTINGS = Tab("settings", "Settings", "social:settings")


#: Past Lives' Instagram account, named on every preview card.
INSTAGRAM_HANDLE = "pastlivesmakerspace"


def social_tabs(request: HttpRequest, current: str) -> dict[str, Any]:
    """The tabs this viewer sees, which is open, and the account the preview cards name, for every page.

    Read by ``social/partials/_top.html`` and ``social/partials/_post_card.html``.

    Submit a Post is every active member's and admins' (``has_social_submit_access``); Inbox is the Social
    Media Managers' and admins'; Content Calendar and the Class Calendar beside it are every member's, read only, and the team's;
    Archive is the team's and the Archive Viewers'; Newsletter (the month's class newsletter, tested
    then sent) and Settings, all about boosting, is the Social Media
    Managers' and admins' alone. A viewer with one tab gets no row at all.
    """
    tabs = [SUBMIT] if has_social_submit_access(request) else []
    if has_social_manager_access(request):
        tabs.append(INBOX)
    if has_social_calendar_access(request):
        tabs.extend([CALENDAR, CLASS_CALENDAR])
    if has_social_archive_access(request):
        tabs.append(ARCHIVE)
    if has_social_manager_access(request):
        tabs.extend([NEWSLETTER, SETTINGS])
    return {"tab": current, "tabs": tabs if len(tabs) > 1 else [], "instagram_handle": INSTAGRAM_HANDLE}
