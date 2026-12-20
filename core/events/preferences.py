"""Channel-generic preference resolution on the unified per-channel model (§2.7).

Each channel adapter asks one question: *"should this user receive event K on
channel C?"* This module answers it against the cutover-era
:class:`core.models.NotificationPreference` — now keyed
``(user, event_key, channel)`` with a single ``enabled`` boolean (one row per
channel), replacing the old two-boolean ``push_enabled`` / ``email_enabled``
columns.

Resolution rules, in order:

1. **The event must declare the channel.** A channel the event doesn't fan out to
   is never wanted.
2. **Forced channels are always on.** A ``FORCED`` channel default ignores all
   preferences (Decision 1: essentials + operational mail).
3. **IN_APP is always on** when the event declares the channel — the bell row is
   non-optional (mirrors the historical ``dispatch()`` which always wrote one).
4. **Otherwise the per-channel preference decides:** an explicit
   :class:`NotificationPreference` row for ``(user, event_key, channel)`` uses its
   ``enabled`` flag; absent a row, the event's channel **default** applies (``ON`` →
   opt-in, ``OFF`` → opted out). This now governs *every* opt-out-able channel —
   email, push, scheduled email, digest, and per-user Discord — so a new channel
   honors real per-channel preferences instead of only the event default.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.events.registry import Channel, ChannelDefault, get_event
from core.models import NotificationPreference

if TYPE_CHECKING:
    from django.contrib.auth.models import User


def wants(user: User, event_key: str, channel: Channel) -> bool:
    """Return whether ``user`` should receive ``event_key`` on ``channel``.

    FORCED channels always return ``True`` (a forced channel is an essential the user can't
    opt out of). IN_APP is always on, else an explicit per-channel row wins, else the
    event's channel default decides.
    """
    event = get_event(event_key)
    spec = event.channel(channel)
    if spec is None:
        # The event does not fan out to this channel at all.
        return False
    if spec.is_forced:
        return True
    if channel is Channel.IN_APP:
        # In-app is always delivered (the bell row is non-optional).
        return True

    pref = (
        NotificationPreference.objects.filter(user=user, event_key=event_key, channel=channel.value)
        .only("enabled")
        .first()
    )
    if pref is None:
        # No explicit preference row → the event's channel default decides.
        return spec.default is ChannelDefault.ON
    return pref.enabled


def enabled_channels(user: User, event_key: str) -> list[Channel]:
    """All channels ``user`` should receive ``event_key`` on, in declared order."""
    event = get_event(event_key)
    return [spec.channel for spec in event.channels if wants(user, event_key, spec.channel)]


#: The switchable emails on an instructor's Teaching rows: "Updates to your class". The new
#: registration email is forced, so it has no switch.
INSTRUCTOR_EMAIL_KEYS = (
    "instructor_class_approved",
    "instructor_changes_requested",
)


def turn_on_instructor_emails(user: User, *, actor: User | None = None) -> int:
    """Switch every instructor email back on for ``user`` as they become an instructor.

    A member who saved their settings before they taught (or before #612 made these default
    on) holds explicit off rows for emails about classes they had no reason to want yet.
    Flipping those rows on, stamped with ``actor``, means a new instructor hears about their
    own class; a switch they turn off afterwards is theirs. Returns the rows flipped.
    """
    from django.utils import timezone

    return NotificationPreference.objects.filter(
        user=user, event_key__in=INSTRUCTOR_EMAIL_KEYS, channel=Channel.EMAIL.value, enabled=False
    ).update(enabled=True, changed_at=timezone.now(), changed_by=actor)


def turn_off_email(user: User, event_key: str) -> None:
    """Switch off ``event_key``'s email for ``user``: the stop link at the foot of that email (#1778).

    Saves the row as the member's own choice, the way the settings page does, so the switch reads
    off there and every later send skips them. Turning it off again changes nothing but the stamp.

    Raises:
        KeyError: ``event_key`` is not a registered event.
        ValueError: The event has no switchable email, so there is nothing to turn off.
    """
    from django.utils import timezone

    spec = get_event(event_key).channel(Channel.EMAIL)
    if spec is None or spec.is_forced:
        raise ValueError(f"{event_key!r} has no email a member can turn off")
    NotificationPreference.objects.update_or_create(
        user=user,
        event_key=event_key,
        channel=Channel.EMAIL.value,
        defaults={"enabled": False, "changed_at": timezone.now(), "changed_by": user},
    )
