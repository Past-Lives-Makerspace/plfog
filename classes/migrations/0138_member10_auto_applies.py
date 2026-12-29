"""MEMBER10 applies itself at checkout for a signed in active member, who can take it off (#1901).

Switches ``auto_apply`` on for the one code MEMBER10, which is already Members only (0100). No other
code is touched, and nothing happens when there is no MEMBER10. The release before this one ignores
the switch on a site wide code, so it is safe while both serve. The reverse switches it back off.
"""

from __future__ import annotations

from typing import Any

from django.db import migrations

MEMBER_CODE = "MEMBER10"


def _set_auto_apply(apps: Any, auto_apply: bool) -> None:
    DiscountCode = apps.get_model("classes", "DiscountCode")
    DiscountCode.objects.filter(code=MEMBER_CODE).update(auto_apply=auto_apply)


def forwards(apps: Any, schema_editor: Any) -> None:
    _set_auto_apply(apps, True)


def backwards(apps: Any, schema_editor: Any) -> None:
    _set_auto_apply(apps, False)


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0137_price_options"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
