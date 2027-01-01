"""Class runs and class posts for the Social Media specs, now that the portal files no class posts itself (#1946).

A class post is made here the way the portal used to file one: a complete submission tied to its class and run,
under the key its dates give it (``social.class_post_rules.periods``). Names are factory strings no changelog
could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime
from typing import Any

from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from social.models import Submission
from tests.social.factories import make_post

TZ = timezone.get_current_timezone()


def at(day: datetime.date, hour: int = 18) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ)


def ahead(days: int) -> datetime.date:
    return timezone.localdate() + datetime.timedelta(days=days)


def run(days: list[datetime.date], title: str = "Glimmerwick Torchcraft", **fields: Any) -> ClassOffering:
    """A published public run with one session on each of ``days``."""
    offering = ClassOfferingFactory(title=title, price_cents=6000, **fields)
    for day in days:
        ClassSessionFactory(class_offering=offering, starts_at=at(day), ends_at=at(day, 20))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def single_days(days: list[datetime.date], title: str = "Lanternfold Wheel") -> ClassOffering:
    """One class run on each of ``days`` (one run a date, as Split into runs makes them); returns the first run."""
    first = run([days[0]], title)
    for day in days[1:]:
        rerun = ClassOffering.objects.get(pk=first.pk).duplicate_as_new_run()
        ClassSessionFactory(class_offering=rerun, starts_at=at(day), ends_at=at(day, 20))
        ClassOffering.objects.filter(pk=rerun.pk).update(status=ClassOffering.Status.PUBLISHED)
    return first


def class_post(offering: ClassOffering, key: str, caption: str = "Come make a thing", **fields: Any) -> Submission:
    """A class post of ``offering``'s class under ``key``, dated from the run, waiting in the Inbox."""
    days = [timezone.localtime(s.starts_at).date() for s in offering.sessions.order_by("starts_at")]
    values: dict[str, Any] = {
        "submitted_by": offering.instructor_list[0],
        "caption": caption,
        "class_offering": offering,
        "class_record": offering.class_record,
        "plan_kind": Submission.PlanKind.SINGLE,
        "plan_key": key,
        "plan_month": days[0].replace(day=1),
        "plan_first_starts_on": days[0],
        "plan_last_starts_on": days[0],
    }
    return make_post(**{**values, **fields})
