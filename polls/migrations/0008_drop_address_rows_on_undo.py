from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def drop_address_rows(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Undoing #1764 part 2: a mailing list address's answers, responses and receipts go, so 0007 can require ``member`` again.

    Its own migration, so its own transaction: the deletes commit (and PostgreSQL fires their
    deferred foreign key checks) before 0007's backward step alters the tables. Run in the same
    transaction, the ALTER failed with "pending trigger events". Answers go first, explicitly.
    """
    apps.get_model("polls", "EmailPollAnswer").objects.filter(response__member__isnull=True).delete()
    apps.get_model("polls", "EmailPollResponse").objects.filter(member__isnull=True).delete()
    apps.get_model("polls", "EmailPollRecipient").objects.filter(member__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("polls", "0007_email_poll_addresses"),
    ]

    operations = [
        # Nothing to do going forward; backward it clears the address rows before 0007 is undone.
        migrations.RunPython(migrations.RunPython.noop, drop_address_rows),
    ]
