"""The page gate for a feature in the Admins and chosen people state (#1815).

Each ``core.features.Feature`` names the URL names of its pages (``Feature.pages``). While that
feature is in the Admins and chosen people state, this middleware refuses those pages, on every
surface, to anyone ``core.features.visitor_has`` says no to. It acts in no other state, so On,
Coming soon and Hidden keep every page open by its link, exactly as before.

Every surface, because several owned paths (``/spaces/``, ``/reservations/``, ``/orientations/``)
also resolve on the public classes host. The one exception is the class catalog on that host
(:data:`OPEN_ON_PUBLIC_HOST`): the public booking site is not the portal's Classes entry, and the
catalog feature's description promises it is untouched.

The refusal is the portal's usual one, as ``fog_admin_required`` gives it: a signed out visitor
is sent to sign in through ``login_required`` and comes back, a signed in one gets a plain 403,
here naming the feature they do not have.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponseBase, HttpResponseForbidden

from core.features import Feature, feature_owning, features_for

# Owned pages that stay open on the public classes host whatever the state: the booking site.
OPEN_ON_PUBLIC_HOST: frozenset[str] = frozenset({"classes:public_list"})


def refusing_feature(request: HttpRequest, view_name: str) -> Feature | None:
    """The feature that refuses this request's visitor the page ``view_name``, or None when it opens.

    The one answer for the gate below and for guided tours (``core.tours``), which leave out a stop
    on a page the gate would refuse (#1954).
    """
    if getattr(request, "surface", None) == "public" and view_name in OPEN_ON_PUBLIC_HOST:
        return None
    feature = feature_owning(view_name)
    if feature is None or not features_for(request)[feature.key].is_refused:
        return None
    return feature


class FeatureGateMiddleware:
    """Refuse a chosen people feature's own pages to everyone who does not have it."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        return self.get_response(request)

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponseBase],
        view_args: tuple[Any, ...],
        view_kwargs: dict[str, Any],
    ) -> HttpResponseBase | None:
        feature = refusing_feature(request, request.resolver_match.view_name)  # type: ignore[union-attr]
        if feature is None:
            return None

        def refuse(request: HttpRequest) -> HttpResponseBase:
            return HttpResponseForbidden(f"You don't have access to {feature.name}.")

        return login_required(refuse)(request)
