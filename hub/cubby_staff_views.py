"""The staff Cubbies manager's Rentals tab (#979): who rents what, Assign a Cubby, End Rental and the CSV.

Its Waitlist chip (#980, ``?show=waitlist``) lists who waits for a cubby, with Remove
(``hub/cubby_waitlist_views.py``). Link Existing Subscription (#1533, ``mockups/1533-link-subscription.html``)
is an open cubby's own page here too: the guild account's live subscriptions, and Link.

Mockup views manage-rentals, rentals-phone, rentals-end and assign in ``mockups/guild-cubbies.html``.
Every view reads its guild and answers 404 to anyone :func:`membership.permissions.can_manage_cubbies`
refuses (#1015): a guild's lead and staff reach only their own guild, admins every guild. End
Rental reads the guild from the rental, and Assign checks that the posted cubby is this guild's, so a
crafted POST naming another guild's rental or cubby is a 404 for this guild's staff. The rules and
every change are :mod:`membership.cubby_rentals`; these views parse, call and answer.
"""

from __future__ import annotations

import logging
from typing import Any

import stripe
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from billing import stripe_utils
from billing.models import StripeAccount
from classes.table import prepare_table
from hub.cubby_forms import CubbyAssignForm, CubbyEndRentalForm, CubbyLinkForm
from hub.cubby_views import manage_context
from hub.views import _get_hub_context, _get_member
from membership import cubbies, cubby_rentals, cubby_waitlist
from membership.cubby_exports import stream_rentals_csv
from membership.guild_roster import preselected_member
from membership.models import Cubby, CubbyRental, Guild
from membership.permissions import actionable_members, can_manage_cubbies

logger = logging.getLogger(__name__)

#: Stripe errors that are no answer (a timeout, a dropped connection, a 5xx, a rate limit): the cancel may have landed.
_NO_ANSWER = (stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError)

#: The ``?show=`` of the Waitlist chip (#980), beside the rental filters.
WAITLIST_CHIP = "waitlist"

#: The Rentals table's sortable columns, by ``?sort=``; Cubby is the default.
_SORTABLE = frozenset(
    {"member__full_legal_name", "cubby__label", "amount_cents", "start_date", "current_period_end", "status"}
)


def _staff_guild(request: HttpRequest, pk: int) -> Guild:
    """The guild in the URL, for someone who runs it (or an admin); 404 for anyone else."""
    guild = get_object_or_404(Guild, pk=pk)
    if not can_manage_cubbies(request, guild):
        raise Http404("No such guild among the ones you run.")
    return guild


def _render_rentals(request: HttpRequest, guild: Guild, *, assign_form: CubbyAssignForm | None = None) -> HttpResponse:
    # The member Actions menu's Assign Cubby (#1735, #1889) links here with ?member=<pk>: anyone the
    # viewer may act on opens Assign a Cubby with them picked (an empty box when the picker leaves
    # them out); any other pk is ignored.
    preselect = (
        preselected_member(actionable_members(request), request.GET.get("member")) if assign_form is None else None
    )
    context: dict[str, Any] = {
        **manage_context(request, guild, "rentals"),
        "summary": cubbies.RentalsSummary.load(guild),
        "waitlist_count": cubby_waitlist.waiting_count(guild),
        "assign_form": assign_form or CubbyAssignForm(guild=guild, member_pk=preselect),
        "open_assign_modal": assign_form is not None or preselect is not None,
    }
    if request.GET.get("show") == WAITLIST_CHIP:
        # The Waitlist chip (#980): who waits for a cubby here, in the order they hear.
        context["show"] = WAITLIST_CHIP
        context["waitlist_rows"] = cubbies.WaitlistRow.for_guild(guild)
    else:
        show = cubbies.rental_filter(request.GET.get("show", ""))
        table = prepare_table(
            request,
            cubbies.staff_rentals(guild, show),
            search_fields=[],
            default_sort="cubby__label",
            sortable=_SORTABLE,
        )
        context.update(table)
        context["rows"] = [cubbies.RentalRow.build(rental) for rental in table["page"].object_list]
        context["show"] = show
    # A refused Assign renders at 200: a boosted 4xx becomes a fresh GET (hub_boot.js) and loses what was typed.
    return render(request, "hub/cubbies/manage.html", context)


@login_required
@require_GET
def hub_guild_cubbies_rentals(request: HttpRequest, pk: int) -> HttpResponse:
    """The Rentals tab: the tiles, the filter chips, the sortable table (cards on a phone) and Assign a Cubby."""
    return _render_rentals(request, _staff_guild(request, pk))


@login_required
@require_GET
def hub_guild_cubbies_rentals_csv(request: HttpRequest, pk: int) -> StreamingHttpResponse:
    """Export CSV: one row per rental the guild's cubbies have had."""
    return stream_rentals_csv(_staff_guild(request, pk))


@login_required
@require_POST
def hub_guild_cubby_assign(request: HttpRequest, pk: int) -> HttpResponse:
    """Assign a Cubby: Comped or Paid Another Way, Active today. A refusal reopens the modal with it."""
    guild = _staff_guild(request, pk)
    posted = request.POST.get("cubby", "")
    if posted.isdigit():
        cubby = Cubby.objects.select_related("unit").filter(pk=int(posted)).first()
        if cubby is not None and cubby.unit.guild_id != guild.pk:
            raise Http404("That cubby is another guild's.")
    form = CubbyAssignForm(request.POST, guild=guild)
    if not form.is_valid():
        return _render_rentals(request, guild, assign_form=form)
    cubby = form.cleaned_data["cubby_obj"]
    member = form.cleaned_data["member"]
    try:
        rental = cubby_rentals.assign_rental(
            cubby,
            member,
            source=form.cleaned_data["source"],
            amount_cents=form.cleaned_data["amount_cents"],
            actor=_get_member(request),
        )
    except cubby_rentals.CubbyRentalError as refusal:
        form.add_error(None, str(refusal))
        return _render_rentals(request, guild, assign_form=form)
    messages.success(request, f"{rental.cubby.label} assigned to {member.staff_label}.")
    return redirect("hub_guild_cubbies_rentals", pk=guild.pk)


@login_required
@require_POST
def hub_cubby_rental_end(request: HttpRequest, rental_pk: int) -> HttpResponse:
    """End Rental: ends today, opens the cubby, tells the member why. No refund."""
    rental = get_object_or_404(CubbyRental.objects.select_related("cubby__unit__guild", "member"), pk=rental_pk)
    guild = rental.cubby.unit.guild
    if not can_manage_cubbies(request, guild):
        raise Http404("No such rental among the guilds you run.")
    back = reverse("hub_guild_cubbies_rentals", args=[guild.pk])
    form = CubbyEndRentalForm(request.POST)
    if not form.is_valid():
        messages.error(request, CubbyEndRentalForm.REASON_REQUIRED)  # a blank reason is its only error
        return redirect(back)
    try:
        cubby_rentals.end_rental(rental, reason=form.cleaned_data["reason"])
    except cubby_rentals.CubbyRentalError as refusal:
        messages.error(request, str(refusal))
        return redirect(back)
    except _NO_ANSWER:
        # No answer: Stripe may have cancelled it anyway, and its webhook then ends the rental here.
        logger.exception("Stripe gave no answer cancelling cubby rental %s.", rental.pk)
        messages.error(request, "Stripe didn't answer. Check again in a minute.")
        return redirect(back)
    except stripe.StripeError:
        logger.exception("Stripe refused to cancel the subscription of cubby rental %s.", rental.pk)
        messages.error(request, "Stripe refused, so nothing changed. Try again in a minute.")
        return redirect(back)
    messages.success(request, f"{rental.cubby.label} is open again. We told {rental.member.staff_label}.")
    return redirect(back)


# ── Link Existing Subscription (#1533) ──────────────────────────────────────

_STRIPE_SILENT = "Stripe didn't answer, so nothing was linked. Try again in a minute."


def _link_cubby(request: HttpRequest, cubby_pk: int) -> tuple[Cubby, StripeAccount]:
    """The cubby and its guild's own account, for someone who runs the guild; 404 otherwise."""
    cubby = get_object_or_404(Cubby.objects.active().with_renter().select_related("unit__guild"), pk=cubby_pk)
    guild = cubby.unit.guild
    if not can_manage_cubbies(request, guild):
        raise Http404("No such cubby among the guilds you run.")
    account_row = guild.linked_stripe_account()
    if account_row is None:
        raise Http404("This guild has no Stripe account of its own linked.")
    return cubby, account_row


def _link_rows(cubby: Cubby, account_row: StripeAccount) -> list[cubbies.LinkRow] | None:
    """The guild account's live subscriptions as rows, or None when Stripe did not answer."""
    try:
        return cubbies.LinkRow.build_all(
            stripe_utils.list_live_subscriptions(account=account_row.account()), cubby=cubby
        )
    except stripe.StripeError:
        logger.warning("Listing %s's subscriptions failed.", account_row.guild.name, exc_info=True)
        return None


def _link(request: HttpRequest, form: CubbyLinkForm, cubby: Cubby, account_row: StripeAccount) -> bool:
    """Link what ``form`` names; a refusal lands on the form. Whether it linked."""
    if not form.is_valid():
        return False
    member = form.cleaned_data["member"]
    try:
        cubby_rentals.link_subscription(cubby, member, form.cleaned_data["subscription"], account_row=account_row)
    except cubby_rentals.CubbyRentalError as refusal:
        form.add_error(None, str(refusal))
        return False
    except stripe.StripeError:
        logger.warning("Linking a subscription to cubby %s failed.", cubby.pk, exc_info=True)
        form.add_error(None, _STRIPE_SILENT)
        return False
    messages.success(
        request, f"{cubby.label} is linked to {member.staff_label}'s subscription. Nothing changed on Stripe."
    )
    return True


@login_required
@require_http_methods(["GET", "POST"])
def hub_cubby_link(request: HttpRequest, cubby_pk: int) -> HttpResponse:
    """Link Existing Subscription on an open cubby: list the guild account's live subscriptions, and Link one.

    404 unless the viewer runs the cubby's guild and the guild has its own Stripe account linked. A
    cubby that is not open goes back to its page. ``?link=<subscription id>`` opens the Link modal on
    that row, with its matched member filled in; a refused Link renders the page again with the
    modal open and the answers kept. Only reads from Stripe: the link itself writes nothing there.
    """
    cubby, account_row = _link_cubby(request, cubby_pk)
    guild = cubby.unit.guild
    if cubby.state != Cubby.State.OPEN:
        messages.error(request, f"{cubby.label} isn't open, so no subscription can be linked to it.")
        return redirect("hub_cubby_edit", cubby_pk=cubby.pk)
    rows = _link_rows(cubby, account_row)
    linkable = {row.subscription_id: row for row in rows or [] if row.is_linkable}
    form: CubbyLinkForm | None = None
    if request.method == "POST" and rows is not None:
        form = CubbyLinkForm(request.POST, guild=guild, linkable=set(linkable))
        if _link(request, form, cubby, account_row):
            return redirect("hub_cubby_edit", cubby_pk=cubby.pk)
    elif request.GET.get("link", "") in linkable:
        row = linkable[request.GET["link"]]
        form = CubbyLinkForm(guild=guild, linkable=set(linkable))
        form.initial = {"subscription": row.subscription_id, "member": form.label_for(row.member)}
    link_row = linkable.get(str(form["subscription"].value() or "")) if form is not None else None
    if form is not None and link_row is None:
        # Linked from another tab, or gone from Stripe, since the page was drawn: say so above the list.
        messages.error(request, "That subscription can't be linked any more. Pick another.")
    return _render_link(request, cubby, rows, form if link_row is not None else None, link_row)


def _render_link(
    request: HttpRequest,
    cubby: Cubby,
    rows: list[cubbies.LinkRow] | None,
    form: CubbyLinkForm | None,
    link_row: cubbies.LinkRow | None,
) -> HttpResponse:
    show = request.GET.get("show", "")
    show = show if show in {key for key, _label in cubbies.LINK_FILTERS} else "unlinked"
    query = request.GET.get("q", "").strip()
    every = rows or []
    linked_count = sum(1 for row in every if row.state == "linked")
    counts = {"unlinked": len(every) - linked_count, "linked": linked_count, "all": len(every)}
    context: dict[str, Any] = {
        **_get_hub_context(request),
        "guild": cubby.unit.guild,
        "cubby": cubby,
        "rows": None if rows is None else cubbies.link_rows_shown(rows, show, query),
        "total": len(every),
        "filters": [(key, label, counts[key]) for key, label in cubbies.LINK_FILTERS],
        "show": show,
        "query": query,
        "link_form": form,
        "link_row": link_row,
    }
    # A refused Link renders at 200: a boosted 4xx becomes a fresh GET (hub_boot.js) and loses what was picked.
    return render(request, "hub/cubbies/link.html", context)
