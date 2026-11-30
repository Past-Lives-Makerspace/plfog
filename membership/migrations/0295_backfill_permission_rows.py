"""Give every dated past permission grant its Activity Feed row, quietly (#1378).

Permission rows (``PERMISSION_GRANTED`` / ``PERMISSION_REMOVED``, #1361) are written only since
2026-11-28, so Admin Home's Permission Changes card counted nothing before then. Forward, in order:

1. The old kinds are rewritten in place, keeping their actor, target and ``created_at``:
   ``teaching_granted`` and ``teaching_revoked`` become an Instructor grant and removal, and the two
   self serve kinds a self serve Instructor or Tour Guide grant. The old self serve Instructor path
   wrote a ``teaching_granted`` row just before its ``instructor_self_serve`` row; that row is
   folded into the self serve one, so the grant shows once.
2. Each ``AdminCapability`` (actor ``granted_by``), each ``GuildStaffMembership`` (the guild and the
   staff title, no actor; the row keeps no granter) and each member's ``instructor_oriented_at``
   (no actor) that no permission row already records gets one ``PERMISSION_GRANTED`` row dated
   with the grant's own time. A row "records" a grant when it names the same member and grant (and
   guild and title for staff) and is dated no more than a minute before it, so a row the live code
   wrote, a converted one, or this migration's own on a rerun all count.

Guild leads, the Admin role and Class Reviewer are left out: nothing dates when they were given.

Silent by construction: rows are written with the historical model, never ``SiteActivity.log``,
so ``core.activity_log.post_activity`` is never enqueued and no email is sent. The payload is the
one ``membership.permission_grants.log_change`` writes, plus a ``backfill`` key naming the source
(and ``folded`` on a self serve Instructor row that absorbed its twin), which the reverse reads: it restores every converted row to its old kind with its old empty
payload (the folded ``teaching_granted`` row is written back beside its self serve row) and
deletes every row it created.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db import migrations

_GRANTED = "permission_granted"
_REMOVED = "permission_removed"
_TEACHING_GRANTED = "teaching_granted"
_TEACHING_REVOKED = "teaching_revoked"
_INSTRUCTOR_SELF_SERVE = "instructor_self_serve"
_TOUR_GUIDE_SELF_SERVE = "tour_guide_self_serve"

#: Old kind -> (new kind, payload). Each payload is what ``log_change`` writes for that change.
_CONVERSIONS: dict[str, tuple[str, dict[str, Any]]] = {
    _TEACHING_GRANTED: (_GRANTED, {"grant": "instructor", "change": "granted"}),
    _TEACHING_REVOKED: (_REMOVED, {"grant": "instructor", "change": "removed"}),
    _INSTRUCTOR_SELF_SERVE: (_GRANTED, {"grant": "instructor", "change": "granted", "self_serve": True}),
    _TOUR_GUIDE_SELF_SERVE: (_GRANTED, {"grant": "tour_guide", "change": "granted", "self_serve": True}),
}

#: The ``backfill`` value on a row this migration created, by source.
_CREATED = ("admin_capability", "guild_staff", "instructor_oriented_at")

#: How long before a grant its own row may be dated and still record it. The live code and the old
#: kinds write the row in the grant's own transaction, a moment after it.
_SLACK = timedelta(minutes=1)

#: How long before a self serve Instructor row its ``teaching_granted`` twin was written.
_PAIR_WINDOW = timedelta(seconds=10)


def _member_type(apps: Any) -> Any:
    content_type = apps.get_model("contenttypes", "ContentType")
    return content_type.objects.get_or_create(app_label="membership", model="member")[0]


def _convert_old_kinds(activity: Any, member_type: Any) -> None:
    """Rewrite the old kinds as permission rows, folding each self serve Instructor pair into one."""
    old = activity.objects.filter(kind__in=list(_CONVERSIONS), target_ct=member_type)
    folded: set[int] = set()
    for self_serve in old.filter(kind=_INSTRUCTOR_SELF_SERVE):
        twin = (
            old.filter(
                kind=_TEACHING_GRANTED,
                target_id=self_serve.target_id,
                actor_id=self_serve.actor_id,
                created_at__gte=self_serve.created_at - _PAIR_WINDOW,
                created_at__lte=self_serve.created_at,
            )
            .order_by("-created_at")
            .first()
        )
        if twin is not None:
            twin.delete()
            folded.add(self_serve.pk)
    for row in old:
        kind, payload = _CONVERSIONS[row.kind]
        marks = {"backfill": row.kind, **({"folded": True} if row.pk in folded else {})}
        activity.objects.filter(pk=row.pk).update(kind=kind, payload={**payload, **marks})


def _recorded(activity: Any, member_type: Any, member_id: int, at: Any, **payload: Any) -> bool:
    lookups = {f"payload__{key}": value for key, value in payload.items()}
    return activity.objects.filter(
        kind=_GRANTED, target_ct=member_type, target_id=member_id, created_at__gte=at - _SLACK, **lookups
    ).exists()


def _create(
    activity: Any, member_type: Any, member_id: int, at: Any, actor_id: int | None, payload: dict[str, Any]
) -> None:
    row = activity.objects.create(
        kind=_GRANTED, actor_id=actor_id, target_ct=member_type, target_id=member_id, payload=payload
    )
    activity.objects.filter(pk=row.pk).update(created_at=at)  # auto_now_add stamped it now


def backfill(apps: Any, schema_editor: Any) -> None:
    """Forward: convert the old kinds, then give every dated grant no row records its own."""
    activity = apps.get_model("core", "SiteActivity")
    capability = apps.get_model("membership", "AdminCapability")
    staff = apps.get_model("membership", "GuildStaffMembership")
    member = apps.get_model("membership", "Member")
    member_type = _member_type(apps)
    _convert_old_kinds(activity, member_type)
    for cap in capability.objects.order_by("pk"):
        if not _recorded(activity, member_type, cap.member_id, cap.created_at, grant=cap.capability):
            payload = {"grant": cap.capability, "change": "granted", "backfill": "admin_capability"}
            _create(activity, member_type, cap.member_id, cap.created_at, cap.granted_by_id, payload)
    for role in staff.objects.select_related("guild").order_by("pk"):
        title = role.custom_title or role.get_role_display()
        where = {"grant": "guild_staff", "guild_id": role.guild_id, "title": title}
        if not _recorded(activity, member_type, role.member_id, role.created_at, **where):
            payload = {
                "grant": "guild_staff",
                "change": "granted",
                "guild_id": role.guild_id,
                "guild_name": role.guild.name,
                "title": title,
                "backfill": "guild_staff",
            }
            _create(activity, member_type, role.member_id, role.created_at, None, payload)
    for teacher in member.objects.filter(instructor_oriented_at__isnull=False).order_by("pk"):
        at = teacher.instructor_oriented_at
        if not _recorded(activity, member_type, teacher.pk, at, grant="instructor"):
            payload = {"grant": "instructor", "change": "granted", "backfill": "instructor_oriented_at"}
            _create(activity, member_type, teacher.pk, at, None, payload)


def undo(apps: Any, schema_editor: Any) -> None:
    """Reverse: delete the rows forward created and put every converted row back as its old kind."""
    activity = apps.get_model("core", "SiteActivity")
    activity.objects.filter(payload__backfill__in=list(_CREATED)).delete()
    for row in activity.objects.filter(payload__backfill__in=list(_CONVERSIONS)):
        old_kind = row.payload["backfill"]
        if row.payload.get("folded"):
            twin = activity.objects.create(
                kind=_TEACHING_GRANTED, actor_id=row.actor_id, target_ct_id=row.target_ct_id, target_id=row.target_id
            )
            activity.objects.filter(pk=twin.pk).update(created_at=row.created_at)
        activity.objects.filter(pk=row.pk).update(kind=old_kind, payload={})


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("core", "0149_permission_activity"),
        ("membership", "0294_guildmeetingnote_council"),
    ]

    operations = [migrations.RunPython(backfill, undo)]
