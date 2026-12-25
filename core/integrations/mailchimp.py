"""Mailchimp v3 REST client.

Reads credentials from ``core.models.SiteConfiguration``. All public methods
return ``bool`` and never raise — failures are logged, the caller decides what
to do. We deliberately do not pull in the official SDK; the v3 surface we use
is tiny and a bare ``requests`` client keeps tests fast and the dep tree small.

The single audience referenced by ``mailchimp_list_id`` is segmented via tags
(``class-registrant``, ``newsletter``, ``member``) so one Mailchimp list backs
every subscribe path the app cares about.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

import requests

logger = logging.getLogger(__name__)


_DEFAULT_TIMEOUT_SECONDS = 5.0
#: A click lookup runs while a sign-up's emails are being sent: it must never hold them up for long.
CLICK_LOOKUP_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class EmailClick:
    """One click on a link in one of our campaigns, as Mailchimp's activity feed records it."""

    campaign_id: str
    title: str
    at: datetime


class TagWrite(StrEnum):
    """What a tags write did (``MailchimpClient.update_member_tags``)."""

    OK = "ok"
    NOT_IN_AUDIENCE = "not_in_audience"  # 404: no contact at that address, nothing to do
    FAILED = "failed"  # worth retrying: malformed key, network error, any other non 2xx
    DISABLED = "disabled"  # Mailchimp is not set up: nothing was sent


@dataclass(frozen=True)
class MailchimpConfig:
    """Resolved Mailchimp credentials. Use ``MailchimpClient.from_site_config()``."""

    api_key: str
    list_id: str

    @property
    def datacenter(self) -> str:
        """Mailchimp API keys end in ``-<datacenter>`` (e.g. ``abc123-us17``)."""
        if "-" not in self.api_key:
            raise ValueError("Mailchimp API key is malformed (missing datacenter suffix)")
        return self.api_key.rsplit("-", 1)[1]

    @property
    def base_url(self) -> str:
        return f"https://{self.datacenter}.api.mailchimp.com/3.0"


class MailchimpClient:
    """Minimal Mailchimp v3 client. Disabled when site config is missing."""

    def __init__(self, config: MailchimpConfig | None) -> None:
        self.config = config

    @classmethod
    def from_site_config(cls) -> MailchimpClient:
        """Build a client from ``SiteConfiguration``, falling back to env vars.

        Each credential resolves independently: the ``SiteConfiguration`` value
        wins when set, otherwise ``MAILCHIMP_API_KEY`` / ``MAILCHIMP_LIST_ID``
        from the environment is used. That keeps the admin UI authoritative for
        anyone who has already pasted credentials in, while letting a deployment
        enable Mailchimp without storing an account-scoped key in the database
        in plaintext.

        Returns a disabled client when either credential is blank after that
        resolution — callers check ``client.enabled`` (or rely on ``subscribe()``
        returning False).
        """
        from django.conf import settings

        from core.models import SiteConfiguration

        site = SiteConfiguration.load()
        # Strip before testing truthiness: a stray space pasted into Site Settings
        # would otherwise count as "configured" and beat a valid env var.
        api_key = site.mailchimp_api_key.strip() or getattr(settings, "MAILCHIMP_API_KEY", "").strip()
        list_id = site.mailchimp_list_id.strip() or getattr(settings, "MAILCHIMP_LIST_ID", "").strip()
        if not api_key or not list_id:
            return cls(config=None)
        return cls(config=MailchimpConfig(api_key=api_key, list_id=list_id))

    @property
    def enabled(self) -> bool:
        return self.config is not None

    def subscribe(
        self,
        *,
        email: str,
        first_name: str = "",
        last_name: str = "",
        tags: list[str] | None = None,
    ) -> bool:
        """Add or update a subscriber in the configured audience.

        Uses the v3 ``PUT /lists/{id}/members/{md5(email)}`` upsert endpoint so
        the call is idempotent — re-subscribing an existing member succeeds and
        does not flip ``unsubscribed`` users back to ``subscribed``.

        Args:
            email: Subscriber email. Lowercased before hashing.
            first_name: Stored as the ``FNAME`` merge field.
            last_name: Stored as the ``LNAME`` merge field.
            tags: Optional list of tag names applied to the subscriber.

        Returns:
            True on 2xx, False otherwise (including disabled state, network
            errors, malformed API key, and 4xx/5xx responses).
        """
        if not self.enabled:
            return False
        if self.config is None:  # pragma: no cover - guarded by self.enabled
            return False

        try:
            datacenter_url = self.config.base_url
        except ValueError:
            logger.warning("Mailchimp subscribe skipped: malformed API key (no datacenter suffix)")
            return False

        subscriber_hash = hashlib.md5(email.lower().encode()).hexdigest()  # noqa: S324
        url = f"{datacenter_url}/lists/{self.config.list_id}/members/{subscriber_hash}"
        payload: dict[str, object] = {
            "email_address": email,
            "status_if_new": "subscribed",
            "merge_fields": {"FNAME": first_name, "LNAME": last_name},
        }
        if tags is not None:
            payload["tags"] = tags

        try:
            response = requests.put(
                url,
                json=payload,
                auth=("anystring", self.config.api_key),
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            logger.warning("Mailchimp subscribe network error for %s: %s", email, exc)
            return False

        if response.ok:
            return True
        logger.warning(
            "Mailchimp subscribe failed for %s: %s %s",
            email,
            response.status_code,
            response.text[:300],
        )
        return False

    def member_tags_remove(self, email: str, tags: list[str]) -> bool:
        """Remove tags from a subscriber."""
        if not self.enabled:
            return False
        if self.config is None:
            return False

        try:
            datacenter_url = self.config.base_url
        except ValueError:
            return False

        subscriber_hash = hashlib.md5(email.lower().encode()).hexdigest()  # noqa: S324
        url = f"{datacenter_url}/lists/{self.config.list_id}/members/{subscriber_hash}/tags"
        payload = {"tags": [{"name": tag, "status": "inactive"} for tag in tags]}

        try:
            response = requests.post(
                url,
                json=payload,
                auth=("anystring", self.config.api_key),
                timeout=_DEFAULT_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            logger.warning("Mailchimp tag-remove network error for %s: %s", email, exc)
            return False

        if response.ok:
            return True
        logger.warning(
            "Mailchimp tag-remove failed for %s: %s %s",
            email,
            response.status_code,
            response.text[:300],
        )
        return False

    def update_member_tags(self, email: str, *, active: list[str], inactive: list[str]) -> TagWrite:
        """Turn tags on and off for a contact already in the audience, in one call (#1396).

        Posts to ``/lists/{id}/members/{hash}/tags``, which never creates a contact and never
        changes a contact's subscription status: for an address not in the audience Mailchimp
        answers 404, which is ``NOT_IN_AUDIENCE`` and not a failure.

        Args:
            email: The contact's address. Lowercased before hashing.
            active: Tags to add.
            inactive: Tags to remove.

        Returns:
            ``OK`` on 2xx, ``NOT_IN_AUDIENCE`` on 404, ``DISABLED`` with no credentials,
            ``FAILED`` otherwise (malformed key, network error, any other status).
        """
        if self.config is None:
            return TagWrite.DISABLED
        try:
            datacenter_url = self.config.base_url
        except ValueError:
            logger.warning("Mailchimp tags write skipped: malformed API key (no datacenter suffix)")
            return TagWrite.FAILED

        subscriber_hash = hashlib.md5(email.lower().encode()).hexdigest()  # noqa: S324
        url = f"{datacenter_url}/lists/{self.config.list_id}/members/{subscriber_hash}/tags"
        payload = {
            "tags": [{"name": tag, "status": "active"} for tag in active]
            + [{"name": tag, "status": "inactive"} for tag in inactive]
        }
        try:
            response = requests.post(
                url, json=payload, auth=("anystring", self.config.api_key), timeout=_DEFAULT_TIMEOUT_SECONDS
            )
        except requests.RequestException as exc:
            logger.warning("Mailchimp tags write network error for %s: %s", email, exc)
            return TagWrite.FAILED

        if response.ok:
            return TagWrite.OK
        if response.status_code == 404:
            return TagWrite.NOT_IN_AUDIENCE
        logger.warning("Mailchimp tags write failed for %s: %s %s", email, response.status_code, response.text[:300])
        return TagWrite.FAILED

    def email_clicks(self, email: str, *, timeout: float = CLICK_LOOKUP_TIMEOUT_SECONDS) -> list[EmailClick]:
        """The contact's clicks on our campaigns, newest first. Read-only.

        Reads ``GET /lists/{id}/members/{hash}/activity-feed``; nothing is written to Mailchimp.

        Args:
            email: The contact's address. Lowercased before hashing.
            timeout: Seconds to wait for Mailchimp before giving up.

        Returns:
            The clicks, or ``[]`` with no credentials, an address not in the audience, or any failure
            (logged): a lookup that cannot answer is the same as no click.
        """
        if self.config is None:
            return []
        try:
            datacenter_url = self.config.base_url
        except ValueError:
            logger.warning("Mailchimp click lookup skipped: malformed API key (no datacenter suffix)")
            return []
        subscriber_hash = hashlib.md5(email.lower().encode()).hexdigest()  # noqa: S324
        url = f"{datacenter_url}/lists/{self.config.list_id}/members/{subscriber_hash}/activity-feed"
        try:
            response = requests.get(
                url, params={"count": 100}, auth=("anystring", self.config.api_key), timeout=timeout
            )
        except requests.RequestException as exc:
            logger.warning("Mailchimp click lookup network error: %s", exc)
            return []
        if response.status_code == 404:
            return []
        if not response.ok:
            logger.warning("Mailchimp click lookup failed: %s %s", response.status_code, response.text[:300])
            return []
        try:
            activity = response.json().get("activity", [])
        except ValueError:  # a 200 that is not JSON is still no answer, never an error in the sign-up emails
            logger.warning("Mailchimp click lookup: the reply was not JSON")
            return []
        clicks = []
        for item in activity:
            if item.get("activity_type") != "click" or not item.get("created_at_timestamp"):
                continue
            try:
                at = datetime.fromisoformat(item["created_at_timestamp"].replace("Z", "+00:00"))
            except ValueError:
                continue
            clicks.append(EmailClick(str(item.get("campaign_id") or ""), str(item.get("campaign_title") or ""), at))
        return sorted(clicks, key=lambda c: c.at, reverse=True)


class CampaignState(StrEnum):
    """Where a campaign stands in Mailchimp (:func:`campaign_state`)."""

    DRAFT = "draft"  # still editable there: nothing went out
    OUT = "out"  # sent, sending or scheduled: people have it or will
    GONE = "gone"  # deleted there
    UNKNOWN = "unknown"  # no clear answer: never read this as "not sent"


class CampaignDraft:
    """What a regular campaign needs; ``save_campaign_draft`` writes it, never sends it."""

    def __init__(
        self, *, subject: str, preview_text: str, title: str, from_name: str, reply_to: str, html: str
    ) -> None:
        self.subject, self.preview_text, self.title = subject, preview_text, title
        self.from_name, self.reply_to, self.html = from_name, reply_to, html


def _campaign_request(
    client: MailchimpClient, method: str, path: str, payload: dict[str, object] | None = None
) -> requests.Response | None:
    """One campaign API call; Mailchimp's answer, refusals included, or None when there was none. Failures are logged."""
    if client.config is None:
        return None
    try:
        url = f"{client.config.base_url}{path}"
        response = requests.request(method, url, json=payload, auth=("anystring", client.config.api_key), timeout=30)
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Mailchimp %s %s failed: %s", method, path, exc)
        return None
    if not response.ok:
        logger.warning("Mailchimp %s %s failed: %s %s", method, path, response.status_code, response.text[:300])
    return response


def _campaign_call(
    client: MailchimpClient, method: str, path: str, payload: dict[str, object] | None = None
) -> dict[str, object] | None:
    """One campaign API call; the parsed body (``{}`` for an empty one), or None on any failure, logged."""
    response = _campaign_request(client, method, path, payload)
    if response is None or not response.ok:
        return None
    return response.json() if response.content else {}


def campaign_state(client: MailchimpClient, campaign_id: str) -> CampaignState:
    """Ask Mailchimp where a campaign stands. Read-only."""
    response = _campaign_request(client, "GET", f"/campaigns/{campaign_id}?fields=status")
    if response is None:
        return CampaignState.UNKNOWN
    if response.status_code == 404:
        return CampaignState.GONE
    try:
        status = response.json().get("status") if response.ok else None
    except ValueError:  # a 200 that is not JSON is no answer
        status = None
    if status == "save":
        return CampaignState.DRAFT
    return CampaignState.OUT if status in ("schedule", "sending", "sent") else CampaignState.UNKNOWN


def save_campaign_draft(client: MailchimpClient, draft: CampaignDraft, campaign_id: str = "") -> str:
    """Create (no ``campaign_id``) or update a regular campaign to the configured audience, and set its HTML.

    Returns the campaign id, or ``""`` when Mailchimp is not set up or refused. A ``campaign_id`` is only ever
    updated, never replaced by a new campaign: whether it is still a draft is the caller's to ask first
    (:func:`campaign_state`), since a second campaign is how a list gets an email twice (#1867).
    """
    if client.config is None:
        return ""
    settings = {
        "subject_line": draft.subject,
        "preview_text": draft.preview_text,
        "title": draft.title,
        "from_name": draft.from_name,
        "reply_to": draft.reply_to,
    }
    if campaign_id:
        if _campaign_call(client, "PATCH", f"/campaigns/{campaign_id}", {"settings": settings}) is None:
            return ""
    else:
        made = _campaign_call(
            client,
            "POST",
            "/campaigns",
            {"type": "regular", "recipients": {"list_id": client.config.list_id}, "settings": settings},
        )
        campaign_id = str((made or {}).get("id", ""))
        if not campaign_id:
            return ""
    if _campaign_call(client, "PUT", f"/campaigns/{campaign_id}/content", {"html": draft.html}) is None:
        return ""
    return campaign_id


def send_campaign_test(client: MailchimpClient, campaign_id: str, emails: list[str]) -> bool:
    """Send the draft as a test to ``emails`` only. Mailchimp marks the subject "[Test]"."""
    path = f"/campaigns/{campaign_id}/actions/test"
    return _campaign_call(client, "POST", path, {"test_emails": emails, "send_type": "html"}) is not None


def send_campaign(client: MailchimpClient, campaign_id: str) -> bool | None:
    """Send the campaign to its whole audience. There is no undo.

    Returns:
        True when Mailchimp took it, False when it said no, None when there was no clear answer (a timeout, a
        server error): it may be going out, so ask :func:`campaign_state` before saying or trying anything.
    """
    response = _campaign_request(client, "POST", f"/campaigns/{campaign_id}/actions/send")
    if response is None or response.status_code >= 500:
        return None
    return bool(response.ok)
