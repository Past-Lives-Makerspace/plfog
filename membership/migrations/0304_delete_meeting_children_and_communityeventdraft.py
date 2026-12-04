"""Drop the retired Meetings child tables and the Discord ``/create`` draft table (#1117, #1171, #1437).

Meetings has been scheduling only since #1113 and its page went in #1171, so nothing reads or
writes the attendance, agenda item, action item, attachment or proposal tables. The ``/create``
command that wrote ``CommunityEventDraft`` is gone too. Referencing models go first so each
delete sees nothing pointing at it.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0303_forget_leadershippage_retired_headings_state"),
    ]

    operations = [
        migrations.DeleteModel(name="MeetingActionItem"),
        migrations.DeleteModel(name="MeetingItemProposal"),
        migrations.DeleteModel(name="MeetingAttachment"),
        migrations.DeleteModel(name="MeetingAttendee"),
        migrations.DeleteModel(name="MeetingAgendaItem"),
        migrations.DeleteModel(name="CommunityEventDraft"),
    ]
