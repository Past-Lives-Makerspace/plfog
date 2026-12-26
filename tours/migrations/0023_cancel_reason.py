"""Why a tour was cancelled (#1885), read back for old cancels from the activity log (#1410).

``db_default`` keeps the release still serving able to insert a booking without the column.
"""

from __future__ import annotations

from typing import Any

from django.db import migrations, models

#: The activity row that says why, by kind; a cancel is the guide's or the visitor's by its actor.
LOGGED = {"tour_lapsed": "lapsed", "tour_declined": "declined", "tour_cancelled": ""}


def read_reasons(apps: Any, schema_editor: Any) -> None:
    """Fill ``cancel_reason`` from the latest activity row; a cancel with no row and no canceller stays blank."""
    TourBooking = apps.get_model("tours", "TourBooking")
    SiteActivity = apps.get_model("core", "SiteActivity")
    ContentType = apps.get_model("contenttypes", "ContentType")
    logged: dict[int, str] = {}
    content_type = ContentType.objects.filter(app_label="tours", model="tourbooking").first()
    if content_type is not None:
        rows = SiteActivity.objects.filter(target_ct=content_type, kind__in=LOGGED).order_by("created_at", "pk")
        for target_id, kind, actor_id in rows.values_list("target_id", "kind", "actor_id"):
            logged[target_id] = LOGGED[kind] or ("visitor" if actor_id is None else "staff")
    for booking in TourBooking.objects.filter(status="cancelled", cancel_reason=""):
        reason = logged.get(booking.pk, "")
        if not reason and booking.cancelled_by_id:
            # A guide's Confirm cancels the other copies of a shared request (#1255) and logs only its own row.
            reason = "taken" if booking.request_group else "staff"
        if reason:
            TourBooking.objects.filter(pk=booking.pk).update(cancel_reason=reason)


def forget_reasons(apps: Any, schema_editor: Any) -> None:
    apps.get_model("tours", "TourBooking").objects.exclude(cancel_reason="").update(cancel_reason="")


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("core", "0172_feature_access"),
        ("tours", "0022_found_us_racc"),
    ]

    operations = [
        migrations.AddField(
            model_name="tourbooking",
            name="cancel_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("visitor", "Cancelled by the visitor"),
                    ("staff", "Cancelled by a guide or an admin"),
                    ("declined", "Declined by its guide"),
                    ("lapsed", "Lapsed: nobody confirmed it in time"),
                    ("taken", "Taken by another guide"),
                ],
                db_default="",
                default="",
                help_text="How it came to be cancelled (#1885). Empty while not cancelled, or when an old cancel left no record.",
                max_length=12,
            ),
        ),
        migrations.RunPython(read_reasons, forget_reasons),
    ]
