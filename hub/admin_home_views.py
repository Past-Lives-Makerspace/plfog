"""Home's Admin tab (#1360): its context and its CSV download, and the Guild Officers tab's CSV (#1514).

Admin is the effective role (``request.view_as``), as ``_require_admin`` gates every admin page:
an admin previewing as a member gets no Admin tab, and the CSV answers 403. ``hub.views.home``
calls :func:`admin_tab_context` only for an admin on the Admin tab, so none of its queries run
for anyone else. The numbers are built in ``hub/admin_home.py``.

:func:`home_officers_csv` writes the Guild Officers tab's dashboard (``hub/officer_dashboard.py``)
the same way, gated as that tab is (``hq.access.runs_hq`` by the effective role) with the themed
404 the council notes give anyone else.
"""

from __future__ import annotations

import csv
from typing import Any
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.utils import timezone
from django.utils.cache import patch_cache_control

from classes.exports import _neutralise_formula
from hq.access import runs_hq
from hub.admin_home import (
    CSV_HEADERS,
    PERMISSION_FILTERS,
    PRESETS,
    AdminHomeForm,
    admin_home,
    csv_filename,
    csv_rows,
    greeting,
)
from hub.officer_dashboard import officer_csv_filename, officer_csv_rows, viewer_dashboard
from hub.views import _require_admin


def admin_tab_context(request: HttpRequest, name: str) -> dict[str, Any]:
    """What ``templates/hub/partials/_home_admin.html`` draws for the period the query string asks for."""
    now = timezone.now()
    form = AdminHomeForm(request.GET, today=timezone.localdate(now))
    form.is_valid()
    selection = form.selection()
    period = selection.period_query
    return {
        "admin_greeting": greeting(name, now),
        "admin_form": form,
        "admin": admin_home(selection, now),
        "admin_presets": [(key, label, urlencode({"tab": "admin", "range": key})) for key, label in PRESETS[:-1]],
        "admin_period_query": urlencode(period),
        "admin_permission_chips": [
            (key, label, urlencode({**period, "perm": key} if key else period)) for key, label in PERMISSION_FILTERS
        ],
    }


@login_required
def home_admin_csv(request: HttpRequest) -> HttpResponse:
    """The Admin tab's period as one CSV: the tiles, then every list in full."""
    refused = _require_admin(request)
    if refused is not None:
        return refused
    now = timezone.now()
    form = AdminHomeForm(request.GET, today=timezone.localdate(now))
    form.is_valid()
    home = admin_home(form.selection(), now, for_csv=True)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{csv_filename(home.rng)}"'
    # Names and who did what: one admin's download, never a shared cache's.
    patch_cache_control(response, private=True, no_store=True)
    writer = csv.writer(response)
    writer.writerow(CSV_HEADERS)
    # Names are what members typed: a cell a spreadsheet would run as a formula opens as text.
    writer.writerows([_neutralise_formula(cell) for cell in row] for row in csv_rows(home))
    return response


@login_required
def home_officers_csv(request: HttpRequest) -> HttpResponse:
    """The Guild Officers tab's guild and period as one CSV: the tiles, then every list in full (#1514).

    The guild and the period come from the query string exactly as the tab reads them (``viewer_dashboard``): a guild
    off the viewer's switcher falls back to its first chip, and a viewer in no guild gets a 404, as does anyone the tab
    is not for.
    """
    if not runs_hq(request):
        raise Http404("No such page.")
    now = timezone.now()
    found = viewer_dashboard(request, now, for_csv=True)
    if found is None:
        raise Http404("No such page.")
    dash, _form = found
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{officer_csv_filename(dash.guild, dash.rng)}"'
    # Names and who did what: one officer's download, never a shared cache's.
    patch_cache_control(response, private=True, no_store=True)
    writer = csv.writer(response)
    writer.writerow(CSV_HEADERS)
    # Names are what members typed: a cell a spreadsheet would run as a formula opens as text.
    writer.writerows([_neutralise_formula(cell) for cell in row] for row in officer_csv_rows(dash))
    return response
