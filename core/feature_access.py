"""Change a feature's state and its chosen people (#1815): the one write path.

Manage Features and the admin API (``core.api_views.FeatureViewSet``) call these same three, so
the two can never save differently. Each records the acting admin the way
:meth:`core.models.FeatureSwitch.save_change` always has: the state's ``updated_by``, and for a
chosen person also ``FeatureAccess.granted_by``. Adding or removing a person stamps the feature's
switch too, so "who last changed this feature" answers for the people as well as the state.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.db import transaction

from core.features import FEATURES, FEATURES_BY_KEY, FeatureState
from core.models import FeatureAccess, FeatureSwitch

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import Member


class UnknownFeatureError(ValueError):
    """A key that names no feature in ``core.features.FEATURES``."""


def _known(key: str) -> str:
    if key not in FEATURES_BY_KEY:
        raise UnknownFeatureError(f"No feature '{key}'.")
    return key


def _switch(key: str) -> FeatureSwitch:
    switch, _ = FeatureSwitch.objects.get_or_create(feature_key=_known(key), defaults={"state": FeatureState.ON})
    return switch


def set_state(key: str, state: str, *, by: User, message: str | None = None) -> FeatureSwitch:
    """Put ``key``'s feature in ``state``, keeping its chosen people whatever the state.

    Args:
        key: a registry key.
        state: a :class:`core.features.FeatureState` value.
        by: the acting admin, stamped as ``updated_by``.
        message: a new Coming soon message, or None to keep the current one.

    Raises:
        UnknownFeatureError: ``key`` is not in the registry.
        ValueError: ``state`` is not a feature state.
    """
    if state not in FeatureState.values:
        raise ValueError(f"No feature state '{state}'.")
    switch = _switch(key)
    switch.state = state
    if message is not None:
        switch.message = message
    switch.save_change(by=by)
    return switch


def grant(key: str, member: Member, *, by: User) -> FeatureAccess:
    """Add ``member`` to ``key``'s chosen people; adding someone already there changes nothing.

    Raises:
        UnknownFeatureError: ``key`` is not in the registry.
    """
    with transaction.atomic():
        access, created = FeatureAccess.objects.get_or_create(
            feature_key=_known(key), member=member, defaults={"granted_by": by}
        )
        if created:
            _switch(key).save_change(by=by)
    return access


def revoke(key: str, member: Member, *, by: User) -> bool:
    """Take ``member`` off ``key``'s chosen people. Their next request no longer has the feature.

    Returns:
        Whether they were on the list.

    Raises:
        UnknownFeatureError: ``key`` is not in the registry.
    """
    with transaction.atomic():
        deleted, _ = FeatureAccess.objects.filter(feature_key=_known(key), member=member).delete()
        if deleted:
            _switch(key).save_change(by=by)
    return bool(deleted)


def feature_rows(keys: Iterable[str]) -> list[dict[str, Any]]:
    """Each of ``keys``'s features in registry order with its state, stored message and chosen people.

    Two queries whatever the number of keys. A feature with no switch row reads On, with no message.
    The admin API answers with these (``core.serializers.FeatureSerializer``).
    """
    wanted = set(keys)
    switches = {row.feature_key: row for row in FeatureSwitch.objects.filter(feature_key__in=wanted)}
    people: dict[str, list[FeatureAccess]] = defaultdict(list)
    for access in FeatureAccess.objects.filter(feature_key__in=wanted).select_related("member"):
        people[access.feature_key].append(access)
    rows = []
    for feature in FEATURES:
        if feature.key not in wanted:
            continue
        switch = switches.get(feature.key)
        rows.append(
            {
                "key": feature.key,
                "name": feature.name,
                "state": switch.state if switch is not None else FeatureState.ON,
                "message": switch.message if switch is not None else "",
                "people": people[feature.key],
            }
        )
    return rows
