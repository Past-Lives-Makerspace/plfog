"""The one-off refile after #1551 part 2 (``social.refile``, ``refile_class_posts``): a dry run first, then
keys, the Dec 5 imports, the Inbox posts the cadence replaces, and a refresh. A second run changes nothing.
"""

from __future__ import annotations

import datetime
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from social import tasks
from social.models import Submission
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
TZ = timezone.get_current_timezone()


@pytest.fixture(autouse=True)
def no_rendering(monkeypatch) -> list[str]:
    """The refresh at the end is the daily job's own (specced in cadence_spec); here it only says it ran."""
    ran: list[str] = []
    monkeypatch.setattr(tasks, "refresh_every_class", lambda: ran.append("refreshed") or ["refreshed"])
    monkeypatch.setattr(tasks, "redraw_every_month", lambda: [])
    return ran


def _ahead(days: int) -> datetime.date:
    return timezone.localdate() + datetime.timedelta(days=days)


def _run(days: list[datetime.date], title: str = "Glimmerwick Torchcraft", **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title=title, **fields)
    for day in days:
        start = datetime.datetime.combine(day, datetime.time(18), tzinfo=TZ)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _legacy(offering: ClassOffering, day: datetime.date, status: str = S.INBOX, **fields: Any) -> Submission:
    """A class post filed by month before keys existed: linked to its run, no class, no key."""
    return make_post(
        class_offering=offering,
        plan_kind=Submission.PlanKind.SINGLE,
        plan_month=day.replace(day=1),
        plan_first_starts_on=day,
        status=status,
        **fields,
    )


def _import(day: datetime.date, caption: str, **fields: Any) -> Submission:
    """A Dec 5 import: a class post with no run and no class, its caption starting with the class's title."""
    return make_post(
        plan_kind=Submission.PlanKind.SINGLE,
        plan_first_starts_on=day,
        plan_last_starts_on=day,
        caption=caption,
        status=S.SCHEDULED,
        scheduled_for=day - datetime.timedelta(days=10),
        **fields,
    )


def _refile(*args: str) -> str:
    out = StringIO()
    call_command("refile_class_posts", *args, stdout=out)
    return out.getvalue()


def describe_the_dry_run():
    def it_prints_every_section_and_writes_nothing(no_rendering):
        day = _ahead(40)
        offering = _run([day, day + datetime.timedelta(days=1)])
        post = _legacy(offering, day)
        out = _refile()
        assert "1. Keys (1)" in out and f"post {post.pk} [inbox]" in out
        assert "4. Refresh (1)" in out and f"class {offering.class_record_id}: month:{day:%Y-%m}" in out
        assert out.endswith("Dry run: nothing was written. Run again with --apply to do it.\n")
        post.refresh_from_db()
        assert (post.class_record_id, post.plan_key, no_rendering) == (None, "", [])


def describe_keys():
    def it_gives_each_filed_post_its_class_and_month_key(no_rendering):
        day = _ahead(40)
        offering = _run([day, day + datetime.timedelta(days=1)])
        post = _legacy(offering, day)
        out = _refile("--apply")
        post.refresh_from_db()
        assert (post.class_record_id, post.plan_key) == (offering.class_record_id, f"month:{day:%Y-%m}")
        assert out.endswith("   refreshed\nApplied.\n") and no_rendering == ["refreshed"]

    def it_keys_the_furthest_along_of_two_and_lists_the_other():
        # Sushi Set, December: the declined original and the copy filed after it, now scheduled.
        day = _ahead(40)
        offering = _run([day, day + datetime.timedelta(days=1)], "Pebblecrest Sushi Set")
        declined = _legacy(offering, day, S.DECLINED)
        copy = _legacy(offering, day, S.SCHEDULED, scheduled_for=day - datetime.timedelta(days=10))
        out = _refile("--apply")
        copy.refresh_from_db()
        declined.refresh_from_db()
        assert copy.plan_key == f"month:{day:%Y-%m}" and declined.plan_key == ""
        assert f"post {declined.pk} [declined]" in out and "left without a key" in out

    def it_leaves_a_post_without_a_key_when_another_already_holds_it():
        day = _ahead(40)
        offering = _run([day, day + datetime.timedelta(days=1)])
        make_post(
            class_record=offering.class_record, plan_kind=Submission.PlanKind.SINGLE, plan_key=f"month:{day:%Y-%m}"
        )
        late = _legacy(offering, day)
        assert "left without a key" in _refile("--apply")
        late.refresh_from_db()
        assert late.plan_key == ""


def describe_the_dec_5_imports():
    def it_links_an_import_to_its_class_and_keeps_its_slides():
        day = _ahead(40)
        offering = _run([day], "Lanternfold Wheel 1-1")
        ClassOffering.objects.filter(pk=offering.pk).update(title=f"Lanternfold Wheel {day.month}-{day.day}")
        imported = _import(day, "Lanternfold Wheel\n\nA hands-on class.")
        out = _refile("--apply")
        imported.refresh_from_db()
        assert imported.class_record_id == offering.class_record_id and imported.class_offering_id is None
        assert imported.plan_key == f"every14:{(day - datetime.timedelta(days=10)).isoformat()}"
        assert imported.plan_post_on == day - datetime.timedelta(days=10)
        assert "2. Dec 5 imports (1)" in out

    def it_refuses_to_apply_while_an_import_with_dates_ahead_matches_no_class():
        day = _ahead(40)
        stray = _import(day, "Pebblecrest Nowhere")
        legacy = _legacy(_run([day, day + datetime.timedelta(days=1)]), day)
        with pytest.raises(CommandError, match=f"Posts {stray.pk} are imports"):
            _refile("--apply")
        legacy.refresh_from_db()
        assert legacy.plan_key == ""
        _refile("--apply", "--allow-unlinked")
        legacy.refresh_from_db()
        assert legacy.plan_key != ""

    def it_links_one_by_hand_and_lists_two_that_both_match():
        day = _ahead(40)
        first = _run([day], "Glimmer Forge")
        _run([day], "Glimmer Forge", slug="glimmer-forge-second-listing")
        twice = _import(day, "Glimmer Forge")
        assert "2 classes match" in _refile()
        _refile("--apply", "--link", f"{twice.pk}={first.class_record_id}")
        twice.refresh_from_db()
        assert twice.class_record_id == first.class_record_id

    def it_lists_a_past_import_without_refusing():
        day = _ahead(-30)
        old = _import(day, "Pebblecrest Bygone")
        assert f"post {old.pk}" in _refile("--apply")

    def it_lists_an_import_linked_by_hand_that_names_no_date():
        offering = _run([_ahead(40)])
        undated = make_post(plan_kind=Submission.PlanKind.SINGLE, caption="Glimmerwick Torchcraft")
        out = _refile("--link", f"{undated.pk}={offering.class_record_id}")
        assert f"post {undated.pk}" in out and "no period naming its date" in out

    def it_passes_over_a_run_with_no_date_when_matching():
        day = _ahead(40)
        ClassOfferingFactory(title="Lanternfold Wheel", status=ClassOffering.Status.PUBLISHED)
        offering = _run([day], "Lanternfold Wheel", slug="lanternfold-wheel-dated")
        imported = _import(day, "Lanternfold Wheel")
        _refile("--apply")
        imported.refresh_from_db()
        assert imported.class_record_id == offering.class_record_id

    def it_refuses_a_link_that_is_not_two_numbers():
        with pytest.raises(CommandError, match="--link takes"):
            _refile("--link", "41-224")


def describe_posts_the_cadence_replaces():
    def it_takes_down_inbox_ones_and_lists_scheduled_ones_untouched():
        day = _ahead(40).replace(day=10)
        offering = _run([day], "Lanternfold Wheel")
        rerun = ClassOffering.objects.get(pk=offering.pk).duplicate_as_new_run()
        later = day + datetime.timedelta(days=7)
        start = datetime.datetime.combine(later, datetime.time(18), tzinfo=TZ)
        ClassSessionFactory(class_offering=rerun, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
        ClassOffering.objects.filter(pk=rerun.pk).update(status=ClassOffering.Status.PUBLISHED)
        inbox = _legacy(offering, day)
        scheduled = _legacy(offering, later, S.SCHEDULED, scheduled_for=day - datetime.timedelta(days=10))
        keyed = _legacy(offering, later, plan_key=f"every14:{(day - datetime.timedelta(days=10)).isoformat()}")
        out = _refile("--apply")
        inbox.refresh_from_db()
        scheduled.refresh_from_db()
        assert inbox.deleted_at is not None and "3. Replaced by the new cadence (1)" in out
        assert scheduled.deleted_at is None and scheduled.status == S.SCHEDULED
        keyed.refresh_from_db()
        assert keyed.deleted_at is None  # already on the new cadence: not the refile's to replace
        assert "Scheduled, check by hand (1)" in out and f"post {scheduled.pk} [scheduled]" in out


def describe_running_it_again():
    def it_changes_nothing_the_second_time():
        day = _ahead(40)
        offering = _run([day, day + datetime.timedelta(days=1)])
        _legacy(offering, day)
        _refile("--apply")
        before = list(Submission.all_objects.values_list("pk", "plan_key", "class_record_id", "deleted_at"))
        out = _refile("--apply")
        assert "1. Keys (0)" in out and "2. Dec 5 imports (0)" in out and "3. Replaced by the new cadence (0)" in out
        assert list(Submission.all_objects.values_list("pk", "plan_key", "class_record_id", "deleted_at")) == before
