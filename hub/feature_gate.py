"""The page gate for a feature in the Admins and chosen people state (#1815).

Each ``core.features.Feature`` names the URL names of its pages (``Feature.pages``). While that
feature is in the Admins and chosen people state, this middleware refuses those pages on the
members surface to anyone ``core.features.visitor_has`` says no to. It acts in no other state, so On,
Coming soon and Hidden keep every page open by its link, exactly as before.

The refusal is ``fog_admin_required``'s own: a signed out visitor goes to sign in and comes back,
a signed in one gets its 403. Admins pass it, which is why handing the request to it is enough:
the visitor it gets here is never an admin, because ``visitor_has`` already let every admin through.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.http import HttpRequest, HttpResponseBase

from core.features import FeatureState, feature_owning, features_for
from hub.view_as import fog_admin_required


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
        if getattr(request, "surface", None) != "members":
            return None
        feature = feature_owning(request.resolver_match.view_name)  # type: ignore[union-attr]
        if feature is None:
            return None
        view = features_for(request)[feature.key]
        if view.site_state != FeatureState.CHOSEN or view.is_on:
            return None
        return fog_admin_required(view_func)(request, *view_args, **view_kwargs)
