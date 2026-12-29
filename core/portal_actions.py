"""Every portal page and button an API token can use, for ``GET /api/v1/actions/`` (#1899).

:func:`portal_actions` walks the URLconf the site runs on, so a new view is in the list by itself.
All four surfaces share that URLconf; which of them serves a route is settled by
``core.middleware.SurfaceMiddleware``, and :func:`_surfaces` reads the same settings.

Left out: the areas every token is refused (``core.portal_token.REFUSED_AREAS``) and ``/api/``, whose
reference is ``/api/v1/docs/``. A view whose writes are refused, always or sometimes, is listed with
``refused``, from the rule the middleware applies (:func:`core.portal_token.refused_write_rule`).
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache

from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver
from django.urls.resolvers import RoutePattern

from core.action_fields import FieldReader, ViewCode, declared_methods
from core.middleware import MEMBERS_HOST_URL_NAMES
from core.portal_token import API_PREFIX, refused_area, refused_write_rule

logger = logging.getLogger(__name__)

ROUTE_PARAMETER = re.compile(r"<(?:(?P<type>[^>:]+):)?(?P<name>[^>]+)>")
#: The URL namespaces whose views answer on the tours host alone (``tours.public_views.tours_surface_only``).
TOURS_ONLY = ("tours_public:", "tours_kiosk:")


@dataclass(frozen=True)
class ActionParameter:
    """One value in an action's address. ``type`` is Django's converter (``int``, ``slug``), or ``regex``."""

    name: str
    type: str


@dataclass(frozen=True)
class ActionField:
    """One name an action reads, and where: ``form``, ``file``, ``query`` or ``json``."""

    name: str
    where: str


@dataclass(frozen=True)
class RefusedWrites:
    """Why a token's writes to an action are refused: ``when`` is ``always`` or ``sometimes``."""

    when: str
    reason: str


@dataclass(frozen=True)
class PortalAction:
    """One portal route."""

    name: str
    surfaces: tuple[str, ...]
    path: str
    parameters: tuple[ActionParameter, ...]
    methods: tuple[str, ...]
    description: str
    fields: tuple[ActionField, ...]
    fields_complete: bool
    refused: RefusedWrites | None

    def matches(self, words: list[str]) -> bool:
        """Whether every one of ``words`` (lower case) is in the name, the path or the description."""
        text = f"{self.name}\n{self.path}\n{self.description}".lower()
        return all(word in text for word in words)


@dataclass(frozen=True)
class _Route:
    name: str
    path: str
    parameters: tuple[ActionParameter, ...]
    pattern: URLPattern


def search(query: str) -> list[PortalAction]:
    """The actions that match every word of ``query``, in the order of the URLconf; all of them for none."""
    words = query.lower().split()
    return [action for action in portal_actions() if action.matches(words)]


@cache
def portal_actions() -> tuple[PortalAction, ...]:
    """Every action, built at the first call in each process: neither the routes nor the code change after that."""
    reader = FieldReader()
    return tuple(_action(route, reader) for route in _routes(get_resolver()) if not _is_left_out(route.path))


def _is_left_out(path: str) -> bool:
    return path.startswith(API_PREFIX) or bool(refused_area(path))


def _routes(
    resolver: URLResolver,
    path: str = "/",
    namespaces: tuple[str, ...] = (),
    parameters: tuple[ActionParameter, ...] = (),
) -> Iterator[_Route]:
    """Every route below ``resolver``, named as ``request.resolver_match.view_name`` names it."""
    for entry in resolver.url_patterns:
        entry_path = path + str(entry.pattern).removeprefix("^")
        entry_parameters = parameters + _parameters(entry)
        if isinstance(entry, URLResolver):
            inside = (*namespaces, entry.namespace) if entry.namespace else namespaces
            yield from _routes(entry, entry_path, inside, entry_parameters)
        else:
            name = ":".join((*namespaces, entry.name or entry.lookup_str))
            yield _Route(name, entry_path, entry_parameters, entry)


def _parameters(entry: URLPattern | URLResolver) -> tuple[ActionParameter, ...]:
    if isinstance(entry.pattern, RoutePattern):
        found = ROUTE_PARAMETER.finditer(str(entry.pattern))
        return tuple(ActionParameter(match["name"], match["type"] or "str") for match in found)
    return tuple(ActionParameter(name, "regex") for name in entry.pattern.regex.groupindex)


def _action(route: _Route, reader: FieldReader) -> PortalAction:
    callback = route.pattern.callback
    try:
        code = reader.read(callback)
    except Exception:  # One view written in a way the reader never met must not take the whole list down.
        logger.exception("Could not read the fields of %s", route.name)
        code = ViewCode(fields_complete=False)
    rule = refused_write_rule(route.name)
    return PortalAction(
        name=route.name,
        surfaces=_surfaces(route.name, route.path),
        path=route.path,
        parameters=route.parameters,
        methods=_methods(declared_methods(callback), code),
        description=" ".join((inspect.getdoc(callback) or "").split("\n\n")[0].split()),
        fields=tuple(ActionField(name, where) for name, where in sorted(code.fields)),
        fields_complete=code.fields_complete,
        refused=None if rule is None else RefusedWrites("always" if rule.applies is None else "sometimes", rule.reason),
    )


def _methods(declared: frozenset[str], code: ViewCode) -> tuple[str, ...]:
    """What the view declares; without that, GET and whatever its code tests for or reads a body from."""
    if declared:
        return tuple(sorted(declared))
    reads_a_body = any(where != "query" for _, where in code.fields)
    return tuple(sorted({"GET"} | code.methods | ({"POST"} if reads_a_body else set())))


def _surfaces(name: str, path: str) -> tuple[str, ...]:
    """The hosts that serve a route: ``members``, ``public`` (the classes host), ``tours`` or ``signage``."""
    if name in settings.SIGNAGE_ALLOWED_VIEW_NAMES:
        return ("signage",)
    if name.startswith(TOURS_ONLY):
        return ("tours",)
    is_public = path != "/" and name not in MEMBERS_HOST_URL_NAMES
    serves = {
        "members": not path.startswith(settings.PUBLIC_ONLY_PATH_PREFIXES),
        "public": is_public and not path.startswith(settings.MEMBER_ONLY_PATH_PREFIXES),
        "tours": name in settings.TOURS_ALLOWED_VIEW_NAMES,
    }
    return tuple(surface for surface, is_served in serves.items() if is_served)
