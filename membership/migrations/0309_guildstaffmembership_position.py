"""Guild staff rows gain a place on the Guild Staff card (#1535), filled with today's order.

Every existing row gets its index in the order the card showed before this change (#1529): people in
role order (Co-Lead, Secretary, Treasurer, Orientor, then custom titles alphabetically), each placed
by their highest title, ties by legal name ignoring case, and each person's rows together in title
order. The logic is copied from ``Guild._staff_default_order`` on purpose: a migration may not call
model methods that can change later. The reverse puts every row back on position 0, the column's
default, so a rollback leaves the order to the #1529 fallback before the column itself is dropped.
"""

from django.db import migrations, models

ROLE_ORDER = ["co_lead", "secretary", "treasurer", "orienter"]


def _title_key(row):
    if row.role:
        return (ROLE_ORDER.index(row.role), "")
    return (len(ROLE_ORDER), row.custom_title.lower())


def backfill_positions(apps, schema_editor):
    GuildStaffMembership = apps.get_model("membership", "GuildStaffMembership")
    by_guild = {}
    for row in GuildStaffMembership.objects.select_related("member").order_by("pk"):
        by_guild.setdefault(row.guild_id, []).append(row)
    changed = []
    for rows in by_guild.values():
        by_member = {}
        for row in rows:
            by_member.setdefault(row.member_id, []).append(row)
        for member_rows in by_member.values():
            member_rows.sort(key=_title_key)

        def rank(member_id, by_member=by_member):
            first = by_member[member_id][0]
            return (_title_key(first), (first.member.full_legal_name or "").lower())

        ordered = [row for member_id in sorted(by_member, key=rank) for row in by_member[member_id]]
        for index, row in enumerate(ordered):
            if row.position != index:
                row.position = index
                changed.append(row)
    GuildStaffMembership.objects.bulk_update(changed, ["position"])


def clear_positions(apps, schema_editor):
    apps.get_model("membership", "GuildStaffMembership").objects.update(position=0)


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0308_move_equipment_credit_to_billing"),
    ]

    operations = [
        migrations.AddField(
            model_name="guildstaffmembership",
            name="position",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Where this row sits on the guild page's Guild Staff card, set by drag or arrow on Guild Settings > Staff (#1535). A new row lands last.",
            ),
        ),
        migrations.RunPython(backfill_positions, clear_positions),
    ]
