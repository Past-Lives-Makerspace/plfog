"""Session-backed "Viewing as" role preview for the hub.

A user's *actual* roles are derived from ``member.fog_role``. Admins can pick
a *view-as* role via the topbar dropdown — the picked role name is stored in
``request.session["view_as_role"]``.

Hierarchy roles are a linear ladder: admin > member. There is no guild officer
rung (ADR 0004): guild authority comes from leading or staffing a guild, which a
member keeps under any preview. A session still holding the retired
``"guild_officer"`` pick is ignored and reads as the user's actual roles.
Effective roles are every role from the user's actual set that sits at or
below the picked role. When no role is picked (or the picked role is the
user's highest), effective == actual.

``guest`` sits outside the hierarchy — assigned to anonymous visitors so
view-as checks work uniformly on public-facing pages.

Every hub-side UI gate should read ``request.view_as`` (attached by
``ViewAsMiddleware``) so the session override is respected uniformly.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
    from django.http import HttpRequest, HttpResponseBase

    from classes.models import ClassOffering

_ViewFunc = Callable[..., "HttpResponseBase"]

ROLE_MEMBER = "member"
ROLE_ADMIN = "admin"
ROLE_GUEST = "guest"

ALL_ROLES: frozenset[str] = frozenset({ROLE_MEMBER, ROLE_ADMIN, ROLE_GUEST})

ROLE_HIERARCHY: tuple[str, ...] = (ROLE_MEMBER, ROLE_ADMIN)

ROLE_LABELS: tuple[tuple[str, str], ...] = (
    (ROLE_ADMIN, "Admin"),
    (ROLE_MEMBER, "Member"),
    (ROLE_GUEST, "Guest"),
)

SESSION_ROLE_KEY = "view_as_role"


def compute_actual_roles(user: "AbstractBaseUser | AnonymousUser | None") -> frozenset[str]:
    """Derive the set of roles a user actually holds.

    Anonymous visitors get ``{ROLE_GUEST}``. Superusers without a linked
    Member still get the full hierarchy set so emergency access is never
    dependent on Member data being correct.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return frozenset({ROLE_GUEST})

    from membership.models import Member as MemberModel

    member = MemberModel.objects.filter(user_id=user.pk).first()  # type: ignore[misc]

    roles: set[str] = set()
    if member is not None and member.status == MemberModel.Status.ACTIVE:
        if member.fog_role == MemberModel.FogRole.ADMIN:
            roles.update({ROLE_ADMIN, ROLE_MEMBER})
        else:
            roles.add(ROLE_MEMBER)
    if getattr(user, "is_superuser", False):
        roles.update({ROLE_ADMIN, ROLE_MEMBER})
    if not roles:
        roles.add(ROLE_GUEST)
    return frozenset(roles)


def _highest_role(actual: frozenset[str]) -> str | None:
    for role in reversed(ROLE_HIERARCHY):
        if role in actual:
            return role
    return None


def _roles_up_to(picked: str, actual: frozenset[str]) -> frozenset[str]:
    """Return the subset of ``actual`` at or below ``picked`` in the hierarchy."""
    idx = ROLE_HIERARCHY.index(picked)
    allowed = frozenset(ROLE_HIERARCHY[: idx + 1])
    return actual & allowed


def _read_picked_role(session, actual: frozenset[str]) -> str | None:  # noqa: ANN001 — Django session is untyped
    """Return the session-picked role if the user is allowed to hold or preview it.

    Admins can preview any role (including Guest and Instructor) by picking
    it in the dropdown, even if it's not in their actual set. Non-admins are
    restricted to roles they already hold.
    """
    raw = session.get(SESSION_ROLE_KEY) if session is not None else None
    if raw is None:
        return None
    if raw in actual:
        return raw
    if ROLE_ADMIN in actual and raw in ALL_ROLES:
        return raw
    return None


class ViewAs:
    """Effective-role wrapper attached to every request by the middleware."""

    def __init__(self, actual: frozenset[str], picked: str | None) -> None:
        self.actual = actual
        self.view_as_role = picked or _highest_role(actual)
        if picked is None:
            self.effective = actual
        elif picked in ROLE_HIERARCHY:
            self.effective = _roles_up_to(picked, actual)
        elif picked == ROLE_GUEST:
            self.effective = frozenset({ROLE_GUEST})
        else:
            self.effective = frozenset()

    def has(self, role: str) -> bool:
        return role in self.effective

    def has_actual(self, role: str) -> bool:
        return role in self.actual

    @property
    def is_admin(self) -> bool:
        return self.has(ROLE_ADMIN)

    @property
    def actual_is_admin(self) -> bool:
        return self.has_actual(ROLE_ADMIN)

    @property
    def is_member(self) -> bool:
        return self.has(ROLE_MEMBER)

    @property
    def is_guest(self) -> bool:
        return ROLE_GUEST in self.effective

    @property
    def is_previewing(self) -> bool:
        """True when this request is looking through a role other than the user's own.

        ``__init__`` sets ``effective = actual`` when nothing is picked *and* when the
        pick is the user's own highest role, so the inequality is exactly "the viewer
        chose to see something other than everything they hold". Gates that should be
        invisible during a preview — a capability grant the previewed role would not
        have — read this rather than comparing role names themselves.
        """
        return self.effective != self.actual

    @property
    def has_member_role(self) -> bool:
        return ROLE_MEMBER in self.actual

    @property
    def show_dropdown(self) -> bool:
        """The "Viewing as" dropdown is for users who can preview other roles.

        Admins can preview every role. Plain members and guests don't see it.
        """
        return ROLE_ADMIN in self.actual

    @property
    def current_label(self) -> str:
        """Human label for the currently-viewed role."""
        for name, label in ROLE_LABELS:
            if name == self.view_as_role:
                return label
        return ""

    @property
    def dropdown_options(self) -> list[dict[str, object]]:
        """Ordered ``{name, label, selected}`` dicts for the dropdown menu — highest role first.

        Admins see every role (so they can preview what each viewer type sees).
        Non-admins only see roles from their own ``actual`` set — for them the
        dropdown is a downgrade tool.
        """
        selectable: frozenset[str]
        if ROLE_ADMIN in self.actual:
            selectable = ALL_ROLES
        else:
            selectable = self.actual
        options = []
        for name, label in ROLE_LABELS:
            if name not in selectable:
                continue
            options.append({"name": name, "label": label, "selected": name == self.view_as_role})
        return options

    @classmethod
    def for_request(cls, request: "HttpRequest") -> "ViewAs":
        actual = compute_actual_roles(request.user)
        picked = _read_picked_role(getattr(request, "session", None), actual)
        return cls(actual=actual, picked=picked)


def fog_admin_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator that allows users whose actual role includes admin.

    Wraps ``@login_required``: anonymous users get bounced to login; authenticated
    non-admins get a 403. The check honors ``has_actual`` so a session view-as
    preview can't grant or revoke access.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        view_as = getattr(request, "view_as", None)
        if view_as is None or not view_as.has_actual(ROLE_ADMIN):
            return HttpResponseForbidden("Admin access required.")
        return view_func(request, *args, **kwargs)

    return login_required(wrapper)  # type: ignore[return-value]


def _capability_or_admin_required(capability: str, forbidden_message: str) -> Callable[[_ViewFunc], _ViewFunc]:
    """Decorator factory: pass fog-admins (actual role, preview-independent) or capability holders.

    Like :func:`fog_admin_required`, the admin check honors ``has_actual`` so a
    session view-as preview can't grant or revoke access. The capability check
    reads the user's linked member; a user with no member fails it.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    def decorator(view_func: _ViewFunc) -> _ViewFunc:
        @wraps(view_func)
        def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
            view_as = getattr(request, "view_as", None)
            if view_as is not None and view_as.has_actual(ROLE_ADMIN):
                return view_func(request, *args, **kwargs)
            member = getattr(request.user, "member", None)
            if member is not None and member.has_admin_capability(capability):
                return view_func(request, *args, **kwargs)
            return HttpResponseForbidden(forbidden_message)

        return login_required(wrapper)  # type: ignore[return-value]

    return decorator


def _request_test_required(
    test: "Callable[[HttpRequest], bool]", forbidden_message: str
) -> Callable[[_ViewFunc], _ViewFunc]:
    """Decorator factory: pass whoever ``test`` says yes to; a login redirect or a 403 for anyone else."""
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    def decorator(view_func: _ViewFunc) -> _ViewFunc:
        @wraps(view_func)
        def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
            if not test(request):
                return HttpResponseForbidden(forbidden_message)
            return view_func(request, *args, **kwargs)

        return login_required(wrapper)  # type: ignore[return-value]

    return decorator


def financials_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the actions that change or freeze Past Lives' money on Reconciliation (#1892).

    Passes holders of Financials alone. The Admin role does not pass by itself, and a View As preview
    neither grants nor removes it.
    """
    from membership import financials

    return _request_test_required(
        lambda request: financials.is_holder(request.user), "This needs the Financials permission."
    )(view_func)


def billing_admin_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the admin Payments dashboard: whoever :func:`has_billing_admin_access` passes.

    The ``BILLING_APPROVER`` capability now gates the billing admin views (it was
    alert-only before). Views that touch Stripe credentials or billing config stay
    ``fog_admin_required`` — a Billing Administrator sees Overview / Open Tabs /
    Payments; the Settings and Stripe tabs stay admin-only.
    """
    return _request_test_required(
        has_billing_admin_access,
        "Billing dashboard access requires admin privileges or the Billing Administrator permission.",
    )(view_func)


def payments_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the read only Payments and Reports views (#1294).

    Passes admins and Billing Administrators, who see every payment, and anyone whose
    :class:`billing.scope.PaymentsScope` is not empty: a guild lead or staffer, or someone
    who teaches a class. What each of them sees is the view's business, read from the same
    scope. Every money changing view keeps its own stricter decorator.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        from billing.scope import PaymentsScope

        if PaymentsScope.for_request(request).is_empty:
            return HttpResponseForbidden("Payments are for guild leads, guild staff, instructors and admins.")
        return view_func(request, *args, **kwargs)

    return login_required(wrapper)  # type: ignore[return-value]


def billing_dashboard_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Payments dashboard page, which holds both the Payments and the Reports tab (#1311).

    Passes anyone :func:`payments_access_required` passes, and also anyone whose Reports scope is not empty though
    their Payments scope is: a member whose only earning is a tour or referral credit. The page then offers them
    Reports alone (``billing.views._DashboardTabs``); every Payments view keeps ``payments_access_required``.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        from billing.scope import PaymentsScope

        if PaymentsScope.for_request(request).is_empty and PaymentsScope.for_request(request, reports=True).is_empty:
            return HttpResponseForbidden("Payments are for guild leads, guild staff, instructors and admins.")
        return view_func(request, *args, **kwargs)

    return login_required(wrapper)  # type: ignore[return-value]


def reports_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the read only Reports views, the Reconciliation tab's table, CSV and print (#1294).

    Passes holders of Financials, who see every recipient, and anyone whose Reports
    :class:`billing.scope.PaymentsScope` is not empty: an admin, a guild lead or staffer, or someone who
    teaches. A Billing Administrator who does neither is refused, as the Reconciliation tab always
    refused them. Adjusting, marking paid and snapshots are :func:`financials_required` (#1892).
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        from billing.scope import PaymentsScope

        if PaymentsScope.for_request(request, reports=True).is_empty:
            return HttpResponseForbidden("Reports are for guild leads, guild staff, instructors and admins.")
        return view_func(request, *args, **kwargs)

    return login_required(wrapper)  # type: ignore[return-value]


def classes_review_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the class review surfaces: fog-admins or CMS Administrators.

    The ``CLASS_APPROVER`` capability's contract is approve/validate classes, and
    its notifications point holders at these pages — so the classes list, class
    detail, approve action, and review page admit capability holders alongside
    admins. Every other classes admin surface (registrations, settings,
    categories, discount codes, …) stays ``classes_admin_access_required``.
    """
    from membership.models import AdminCapability

    return _capability_or_admin_required(
        AdminCapability.Capability.CLASS_APPROVER,
        "Class review access requires admin privileges or the CMS Administrator permission.",
    )(view_func)


def has_classes_review_access(request: "HttpRequest") -> bool:
    """True when the user may open the class review pages: fog-admin (actual) or ``CLASS_APPROVER`` holder.

    The template-side twin of :func:`classes_review_access_required`, for the Classes portal's All
    Classes tab (#1167); it grants nothing, and the views stay decorator gated regardless.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.CLASS_APPROVER)


def events_admin_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating Manage Events: fog-admins or Calendar Administrators.

    The ``EVENTS_APPROVER`` capability's contract is reviewing the Calendar's proposals
    site-wide, and Manage Events is where that review now lives (#831), so the list, the
    per-event screen and its Duplicate and Unpublish actions admit holders alongside admins.
    Actual-role based like every gate here, while the Admin Tools card reads
    :func:`has_events_admin_access`; follow the billing precedent and do not unify the two.
    """
    from membership.models import AdminCapability

    return _capability_or_admin_required(
        AdminCapability.Capability.EVENTS_APPROVER,
        "Manage Events requires admin privileges or the Calendar Administrator permission.",
    )(view_func)


def refund_authority_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating refund actions: fog-admins or holders of the ``REFUNDS`` capability.

    A ``REFUNDS`` holder may refund ANY registration — that is what the grant
    means: a trusted duty handed to a person, not per-class scoping. The grant
    opens no pages on its own; it adds Refund/Retry actions on payment surfaces
    the holder can already reach.
    """
    from membership.models import AdminCapability

    return _capability_or_admin_required(
        AdminCapability.Capability.REFUNDS,
        "Refunds require admin privileges or the Refunds permission.",
    )(view_func)


def has_refund_authority(request: "HttpRequest") -> bool:
    """True when the request's user may issue refunds — fog-admin (actual) or ``REFUNDS`` holder.

    The template-side twin of :func:`refund_authority_required`: views compute it
    once so templates can gate Refund/Retry buttons without granting anything —
    the endpoints stay decorator-gated regardless.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    return _holds_refunds(request.user)


def _holds_refunds(user: "AbstractBaseUser | AnonymousUser") -> bool:
    """Whether ``user``'s member holds the ``REFUNDS`` capability."""
    from membership.models import AdminCapability

    member = getattr(user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.REFUNDS)


def _teaches(user: "AbstractBaseUser | AnonymousUser", offering: "ClassOffering") -> bool:
    member = getattr(user, "member", None)
    return member is not None and offering.teaches(member)


def has_class_refund_authority(request: "HttpRequest", offering: "ClassOffering") -> bool:
    """True when the request's user may refund ``offering``'s registrations (#1613).

    :func:`has_refund_authority` reaches every registration; a class's own instructor
    reaches that class's only. Guild leads and staff who manage the roster without
    teaching it get nothing here. Only :func:`has_refund_authority` may choose that
    Past Lives covers a sent share; an instructor's refund always takes it back.
    """
    return has_refund_authority(request) or _teaches(request.user, offering)


def user_has_refund_authority(user: "AbstractBaseUser | AnonymousUser") -> bool:
    """:func:`has_refund_authority` for a user with no browser request: an API token's (#1794).

    The same rule: an actual admin (:func:`compute_actual_roles`, which the middleware puts on
    ``request.view_as``: an ACTIVE member with the admin role, or a superuser) or a ``REFUNDS``
    holder. An admin whose membership is suspended, former or still invited is neither. An account
    the portal locks out (:func:`core.member_lockout.lockout_reason`: Former, Guest, Suspended)
    has none, whatever its roles, as it reaches no members page to refund from.
    """
    from core.member_lockout import lockout_reason

    if lockout_reason(user) is not None:
        return False
    return ROLE_ADMIN in compute_actual_roles(user) or _holds_refunds(user)


def user_has_class_refund_authority(user: "AbstractBaseUser | AnonymousUser", offering: "ClassOffering") -> bool:
    """:func:`has_class_refund_authority` for a user with no browser request (#1794); none for a locked-out account."""
    from core.member_lockout import lockout_reason

    if lockout_reason(user) is not None:
        return False
    return user_has_refund_authority(user) or _teaches(user, offering)


def _class_refund_gate(
    offering_for: Callable[[int], "ClassOffering | None"], pk_kwarg: str
) -> Callable[[_ViewFunc], _ViewFunc]:
    """Decorator factory: login, then :func:`has_class_refund_authority` on the class ``offering_for`` finds.

    A full refunder passes before any lookup, so the view keeps its own 404. Anyone else is
    refused with 403 whether the row is missing, is no class's (``offering_for`` gives
    ``None``) or is another class's, so a probe never learns which rows exist.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import Http404, HttpResponseForbidden

    def decorator(view_func: _ViewFunc) -> _ViewFunc:
        @wraps(view_func)
        def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
            if has_refund_authority(request):
                return view_func(request, *args, **kwargs)
            try:
                offering = offering_for(kwargs[pk_kwarg])
            except Http404:
                offering = None
            if offering is None or not has_class_refund_authority(request, offering):
                return HttpResponseForbidden(
                    "Refunds require admin privileges, the Refunds permission, or teaching the class."
                )
            return view_func(request, *args, **kwargs)

        return login_required(wrapper)  # type: ignore[return-value]

    return decorator


def _registration_offering(pk: int) -> "ClassOffering":
    from django.shortcuts import get_object_or_404

    from classes.models import Registration

    return get_object_or_404(Registration.objects.select_related("class_offering"), pk=pk).class_offering


def _refund_offering(pk: int) -> "ClassOffering | None":
    from django.shortcuts import get_object_or_404

    from billing.models import PaymentRefund

    refund = get_object_or_404(PaymentRefund.objects.select_related("registration__class_offering"), pk=pk)
    registration = refund.registration
    return registration.class_offering if registration is not None else None


def registration_refund_authority_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating a class registration's refund views (``pk``): full refunders, or the class's instructor (#1613)."""
    return _class_refund_gate(_registration_offering, "pk")(view_func)


def refund_retry_authority_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating Retry Refund (``refund_pk``): full refunders, or the instructor of the class it refunds (#1613)."""
    return _class_refund_gate(_refund_offering, "refund_pk")(view_func)


def has_billing_admin_access(request: "HttpRequest") -> bool:
    """True when the user may reach the billing admin pages: fog-admin (actual), ``BILLING_APPROVER`` or ``FINANCIALS`` holder.

    The test behind :func:`billing_admin_access_required`, also read for the visibility of the Admin
    Tools Payments card. Reaching the pages is not seeing the amounts: those are ``FINANCIALS``' alone
    (:class:`billing.scope.PaymentsScope`).
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    opens = (AdminCapability.Capability.BILLING_APPROVER, AdminCapability.Capability.FINANCIALS)
    return member is not None and member.admin_capabilities.filter(capability__in=opens).exists()


def has_events_admin_access(request: "HttpRequest") -> bool:
    """True when the user may open Manage Events — fog-admin (actual) or ``EVENTS_APPROVER`` holder.

    The template-side twin of :func:`events_admin_access_required`: it decides whether the
    Admin Tools Manage Events card shows without granting anything — the views stay
    decorator-gated regardless.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.EVENTS_APPROVER)


def tour_guide_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Tours page (#947): fog-admins or Tour Guides.

    Admins always have the Tour Guide abilities, by the actual role like every gate here. Which
    guide's hours a request may touch is the view's own check (``tours.views``): a guide their own,
    an admin anyone's. Anyone else who opens a Tours page (a GET) lands on Give Tours (#1278), the
    page that recruits guides, never a 403; htmx gets ``HX-Redirect`` so the whole page changes. A
    POST from them is still refused.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponse, HttpResponseForbidden
    from django.shortcuts import redirect
    from django.urls import reverse

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_tour_guide_access(request):
            return view_func(request, *args, **kwargs)
        if request.method not in ("GET", "HEAD"):
            return HttpResponseForbidden("The Tours page requires admin privileges or the Tour Guide permission.")
        give = reverse("tours:give")
        if request.headers.get("HX-Request") == "true":
            response = HttpResponse(status=204)
            response["HX-Redirect"] = give
            return response
        return redirect(give)

    return login_required(wrapper)  # type: ignore[return-value]


def give_tours_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating Give Tours (#1278): Tour Guides and admins, and every active member.

    Give Tours recruits guides, so it is open to the members it recruits; a guest account, a lapsed
    member or an account with no member record gets a 403, and may not become a guide.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    from membership.models import Member

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        member = getattr(request.user, "member", None)
        if has_tour_guide_access(request) or (member is not None and member.status == Member.Status.ACTIVE):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("Give Tours is for active members.")

    return login_required(wrapper)  # type: ignore[return-value]


def social_submit_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating Submit Content on the Social Media tab (#1457): every active member, and admins.

    The test is :func:`has_social_submit_access`; anyone else gets a 403.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_social_submit_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("Submit Content is for active members.")

    return login_required(wrapper)  # type: ignore[return-value]


def has_social_submit_access(request: "HttpRequest") -> bool:
    """True when the user may send content to the Social Media tab (#1457).

    Every active member may; an admin (the actual role, as the Tours entry reads it) may whatever
    their member status says. An account with no member record may not, because a submission
    belongs to a member.
    """
    from membership.models import Member

    member = getattr(request.user, "member", None)
    if member is None:
        return False
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    return bool(member.status == Member.Status.ACTIVE)


def piece_sales_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating Sell Your Work (#1484): every active member and admins, while Piece sales is on.

    The test is :func:`has_piece_sales_access`; anyone else gets a 403. Which pieces a member may
    change inside it (their own) is each view's own check.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_piece_sales_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("Sell Your Work is for active members, while piece sales are on.")

    return login_required(wrapper)  # type: ignore[return-value]


def has_piece_sales_access(request: "HttpRequest") -> bool:
    """True when the user may list and manage pieces on Sell Your Work (#1484, every member since #1752).

    Only while ``BillingSettings.piece_sales_enabled`` is on, and never for an account with no member
    record, since a piece belongs to the member who lists it. Then an admin by the actual role, or any
    active member. The tests that cost no query come first, so the sidebar asks the switch only for an
    admin or an active member.
    """
    from billing.models import BillingSettings
    from membership.models import Member

    member = getattr(request.user, "member", None)
    if member is None:
        return False
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return BillingSettings.piece_sales_on()
    if member.status != Member.Status.ACTIVE:
        return False
    return BillingSettings.piece_sales_on()


def social_manager_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Social Media team's pages and every move on a post (#1457): admins or Social Media Managers.

    By the actual role, like every gate here; anyone else gets a 403.
    """
    from membership.models import AdminCapability

    return _capability_or_admin_required(
        AdminCapability.Capability.SOCIAL_MEDIA_MANAGER,
        "The Social Media team's pages require admin privileges or the Social Media Manager permission.",
    )(view_func)


def has_social_manager_access(request: "HttpRequest") -> bool:
    """True when the user may run the Social Media tab: fog-admin (actual) or ``SOCIAL_MEDIA_MANAGER`` holder.

    The template-side twin of :func:`social_manager_required`, deciding which tabs and buttons show;
    it grants nothing, and the views stay decorator gated regardless.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)


def council_secretary_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Council Reminders page and its every write (#1737): admins or Council Secretaries.

    By the actual role, like every gate here; anyone else gets a 403.
    """
    from membership.models import AdminCapability

    return _capability_or_admin_required(
        AdminCapability.Capability.COUNCIL_SECRETARY,
        "Council Reminders require admin privileges or the Council Secretary permission.",
    )(view_func)


def has_council_secretary_access(request: "HttpRequest") -> bool:
    """True when the user may keep the Council Reminders: fog-admin (actual) or ``COUNCIL_SECRETARY`` holder.

    The template-side twin of :func:`council_secretary_required`, deciding whether the Reminders link shows; it
    grants nothing.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.COUNCIL_SECRETARY)


def social_archive_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Social Media Archive and its downloads (#1457): admins, Managers and Archive Viewers.

    The test is :func:`has_social_archive_access`; anyone else gets a 403. What a viewer may open
    inside it (posted posts only) is the view's own check.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_social_archive_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden(
            "The Social Media Archive requires admin privileges or the Social Media Manager or "
            "Social Archive Viewer permission."
        )

    return login_required(wrapper)  # type: ignore[return-value]


def has_social_archive_access(request: "HttpRequest") -> bool:
    """True when the user may open the Social Media Archive: anyone :func:`has_social_manager_access` admits,
    or a ``SOCIAL_ARCHIVE_VIEWER`` holder, who may look and download but never change anything.
    """
    from membership.models import AdminCapability

    if has_social_manager_access(request):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER)


def social_calendar_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating the Content Calendar (#1457): every active member, read only, and the team.

    The test is :func:`has_social_calendar_access`; anyone else gets a 403. Every move on the
    calendar keeps :func:`social_manager_required`.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_social_calendar_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("The Content Calendar is for active members.")

    return login_required(wrapper)  # type: ignore[return-value]


def has_social_calendar_access(request: "HttpRequest") -> bool:
    """True when the user may look at the Content Calendar: anyone who may submit, or the team."""
    return has_social_submit_access(request) or has_social_manager_access(request)


def social_post_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating a post's own page (#1457): anyone who reaches the Content Calendar or the Archive.

    Which posts each may open (scheduled ones from the calendar, posted ones from the archive, any
    for the team) is the view's own check; anyone else gets a 403.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_social_calendar_access(request) or has_social_archive_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("Social Media posts are for active members.")

    return login_required(wrapper)  # type: ignore[return-value]


def has_tour_guide_access(request: "HttpRequest") -> bool:
    """True when the user may open the Tours page: fog-admin (actual) or ``TOUR_GUIDE`` holder.

    The test :func:`tour_guide_access_required` applies, and what Give Tours (#1278) reads to tell a
    guide from a member it is recruiting. Like :func:`has_billing_admin_access` it reads the actual
    role.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and member.has_admin_capability(AdminCapability.Capability.TOUR_GUIDE)


def hours_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator gating My Hours (#1300): admins, Tour Guides and current orientors of a guild or tool.

    By the actual role, like the Tours gate. Whose hours a request reads is the view's own check
    (``hours.views``): their own, or anyone's for an admin. Anyone else gets a 403.
    """
    from functools import wraps
    from typing import Any

    from django.contrib.auth.decorators import login_required
    from django.http import HttpResponseForbidden

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if has_hours_access(request):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("My Hours is for Tour Guides, orientors and admins.")

    return login_required(wrapper)  # type: ignore[return-value]


def has_hours_access(request: "HttpRequest") -> bool:
    """True when the user may open My Hours: fog-admin (actual), or someone ``hours.page.hours_people_q`` names."""
    from hours.page import hours_people_q
    from membership.models import Member

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual(ROLE_ADMIN):
        return True
    member = getattr(request.user, "member", None)
    return member is not None and Member.objects.filter(pk=member.pk).filter(hours_people_q()).exists()


class ViewAsMiddleware:
    """Attach ``request.view_as`` to every request.

    Must run after ``AuthenticationMiddleware`` (needs ``request.user``) and
    ``SessionMiddleware`` (needs ``request.session``).
    """

    def __init__(self, get_response) -> None:  # noqa: ANN001
        self.get_response = get_response

    def __call__(self, request: "HttpRequest"):
        request.view_as = ViewAs.for_request(request)  # type: ignore[attr-defined]
        return self.get_response(request)
