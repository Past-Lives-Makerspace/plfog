"""Council Meeting reminders (#1737): the Council Secretary capability, the reminder schedule and its send ledger.

The schedule ships with three reminders: Email and Discord 3 days before at 10:00 am, and Discord the day of at
12:00 pm. A reminder is not sent for a meeting whose send time came before it was saved
(``CouncilReminder.is_due`` reads ``updated_at``), so the defaults are stamped no earlier than the start of
December 18 2026: the December 17 meeting's day of post went out by hand, and a deploy before noon that day must
not post it again.
"""

from datetime import datetime, time
from zoneinfo import ZoneInfo

import django.core.validators
import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone

#: The earliest moment the shipped defaults count as saved: the day after the first deploy's meeting.
FIRST_DAY = datetime(2026, 12, 18, tzinfo=ZoneInfo("America/Los_Angeles"))

DEFAULTS = (
    ("email", 3, time(10, 0)),
    ("discord", 3, time(10, 0)),
    ("discord", 0, time(12, 0)),
)


def seed_defaults(apps, schema_editor) -> None:
    """The three default reminders, stamped as saved no earlier than :data:`FIRST_DAY`."""
    CouncilReminder = apps.get_model("membership", "CouncilReminder")
    CouncilReminder.objects.bulk_create(
        CouncilReminder(channel=channel, days_before=days, send_time=at) for channel, days, at in DEFAULTS
    )
    floor = max(timezone.now(), FIRST_DAY)
    CouncilReminder.objects.update(created_at=floor, updated_at=floor)


def drop_defaults(apps, schema_editor) -> None:
    apps.get_model("membership", "CouncilReminder").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0326_orientationbooking_change"),
    ]

    operations = [
        migrations.AlterField(
            model_name="admincapability",
            name="capability",
            field=models.CharField(
                choices=[
                    ("class_approver", "CMS Administrator"),
                    ("space_approver", "Space & Cubby Administrator"),
                    ("discount_approver", "Discount Code Administrator"),
                    ("events_approver", "Calendar Administrator"),
                    ("billing_approver", "Billing Administrator"),
                    ("refunds", "Refunds"),
                    ("equipment", "Equipment Administrator"),
                    ("space_manager", "Space Manager"),
                    ("event_creator", "Can create events"),
                    ("webmaster", "Webmaster"),
                    ("tour_guide", "Tour Guide"),
                    ("full_tour_guide", "Full Tour Guide"),
                    ("social_media_manager", "Social Media Manager"),
                    ("social_archive_viewer", "Social Archive Viewer"),
                    ("sell_your_work", "Sell Your Work"),
                    ("council_secretary", "Council Secretary"),
                ],
                help_text="Which scoped admin authority this grant confers.",
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="leadershipbadge",
            name="permission",
            field=models.CharField(
                blank=True,
                choices=[
                    ("class_approver", "CMS Administrator"),
                    ("space_approver", "Space & Cubby Administrator"),
                    ("discount_approver", "Discount Code Administrator"),
                    ("events_approver", "Calendar Administrator"),
                    ("billing_approver", "Billing Administrator"),
                    ("refunds", "Refunds"),
                    ("equipment", "Equipment Administrator"),
                    ("space_manager", "Space Manager"),
                    ("event_creator", "Can create events"),
                    ("webmaster", "Webmaster"),
                    ("tour_guide", "Tour Guide"),
                    ("full_tour_guide", "Full Tour Guide"),
                    ("social_media_manager", "Social Media Manager"),
                    ("social_archive_viewer", "Social Archive Viewer"),
                    ("sell_your_work", "Sell Your Work"),
                    ("council_secretary", "Council Secretary"),
                    ("instructor", "Instructor"),
                    ("admin_role", "Admin"),
                    ("class_reviewer", "Class Reviewer"),
                ],
                db_default="",
                default="",
                help_text="The permission whose Get Set Up earns this badge (#1167), or blank for a badge admins give by hand.",
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="permissionsetup",
            name="permission",
            field=models.CharField(
                choices=[
                    ("class_approver", "CMS Administrator"),
                    ("space_approver", "Space & Cubby Administrator"),
                    ("discount_approver", "Discount Code Administrator"),
                    ("events_approver", "Calendar Administrator"),
                    ("billing_approver", "Billing Administrator"),
                    ("refunds", "Refunds"),
                    ("equipment", "Equipment Administrator"),
                    ("space_manager", "Space Manager"),
                    ("event_creator", "Can create events"),
                    ("webmaster", "Webmaster"),
                    ("tour_guide", "Tour Guide"),
                    ("full_tour_guide", "Full Tour Guide"),
                    ("social_media_manager", "Social Media Manager"),
                    ("social_archive_viewer", "Social Archive Viewer"),
                    ("sell_your_work", "Sell Your Work"),
                    ("council_secretary", "Council Secretary"),
                    ("instructor", "Instructor"),
                    ("admin_role", "Admin"),
                    ("class_reviewer", "Class Reviewer"),
                ],
                help_text="Which permission this progress is for.",
                max_length=30,
            ),
        ),
        migrations.AlterField(
            model_name="wikipage",
            name="guide_for",
            field=models.CharField(
                blank=True,
                choices=[
                    ("class_approver", "CMS Administrator"),
                    ("space_approver", "Space & Cubby Administrator"),
                    ("discount_approver", "Discount Code Administrator"),
                    ("events_approver", "Calendar Administrator"),
                    ("billing_approver", "Billing Administrator"),
                    ("refunds", "Refunds"),
                    ("equipment", "Equipment Administrator"),
                    ("space_manager", "Space Manager"),
                    ("event_creator", "Can create events"),
                    ("webmaster", "Webmaster"),
                    ("tour_guide", "Tour Guide"),
                    ("full_tour_guide", "Full Tour Guide"),
                    ("social_media_manager", "Social Media Manager"),
                    ("social_archive_viewer", "Social Archive Viewer"),
                    ("sell_your_work", "Sell Your Work"),
                    ("council_secretary", "Council Secretary"),
                    ("instructor", "Instructor"),
                    ("admin_role", "Admin"),
                    ("class_reviewer", "Class Reviewer"),
                ],
                db_default="",
                default="",
                help_text="The permission whose Guide tab shows this page (#1167). An admin picks it on the edit page; one page per permission.",
                max_length=30,
            ),
        ),
        migrations.CreateModel(
            name="CouncilReminder",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "channel",
                    models.CharField(
                        choices=[("discord", "Discord"), ("email", "Email")],
                        help_text="Discord posts in #leadership-general and mentions @Leadership; Email goes to every guild lead and staffer.",
                        max_length=10,
                    ),
                ),
                (
                    "days_before",
                    models.PositiveSmallIntegerField(
                        help_text="How many days before the meeting it goes out. 0 means the day of the meeting.",
                        validators=[django.core.validators.MaxValueValidator(30)],
                    ),
                ),
                (
                    "send_time",
                    models.TimeField(help_text="The time of day it goes out, in the makerspace's local time."),
                ),
                (
                    "created_at",
                    models.DateTimeField(auto_now_add=True, help_text="When this reminder was added."),
                ),
                (
                    "updated_at",
                    models.DateTimeField(
                        auto_now=True,
                        help_text="When this reminder was last saved; a meeting whose send time came before this is not reminded.",
                    ),
                ),
            ],
            options={
                "ordering": ["-days_before", "send_time", "-channel"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("channel", "days_before", "send_time"),
                        name="uq_councilreminder_schedule",
                        violation_error_message="There is already a reminder sent that way at that time.",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="CouncilReminderSend",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "meeting_date",
                    models.DateField(help_text="The local date of the Council Meeting it reminded about."),
                ),
                (
                    "sent_at",
                    models.DateTimeField(auto_now_add=True, help_text="When it went out."),
                ),
                (
                    "reminder",
                    models.ForeignKey(
                        help_text="The reminder that went out.",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="sends",
                        to="membership.councilreminder",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("reminder", "meeting_date"),
                        name="uq_councilremindersend_once",
                    )
                ],
            },
        ),
        migrations.RunPython(seed_defaults, drop_defaults),
    ]
