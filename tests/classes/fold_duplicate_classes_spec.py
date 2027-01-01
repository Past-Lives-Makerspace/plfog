"""BDD specs for folding duplicate classes into one (#1617, ``classes.folding``).

Classes with the same Class Type, instructors and description are one class: the migration folds
each existing group into its oldest class, and a Duplicate published unchanged joins the class it
copied. A folded class's old address 301s to the class it joined; runs, registrations and payments
are moved, never changed or deleted, and the fold sends nothing.
"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core import mail
from django.test import Client
from django.utils import timezone

from classes import folding
from classes.factories import (
    READY_DESCRIPTION,
    CategoryFactory,
    ClassImageFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
)
from classes.grouping import catalog_key
from classes.models import Category, ClassOffering, ClassRecord, FoldedClass, Registration
from core.integrations.eventbrite import EventbriteSync
from membership.models import Member
from social.models import Submission
from tests.social.factories import SubmissionFactory

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
GLEN_DESCRIPTION = "<p>This three part class will introduce students to the basic techniques of blacksmithing.</p>"
MIGRATION = "classes.migrations.0126_fold_duplicate_classes"


@pytest.fixture(autouse=True)
def _hosts(settings: Any) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.BOOK_BASE_URL = f"https://{CLASSES}"


def _publish_quietly(offering: ClassOffering) -> None:
    """Publish without ``save``, as the duplicates in production went live before #1617 folded them."""
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.status = ClassOffering.Status.PUBLISHED
    offering.class_record.refresh_state()


def _dated(offering: ClassOffering, days: int) -> None:
    start = timezone.now() + timedelta(days=days)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def _class(
    title: str,
    *,
    category: Category,
    instructor: Member,
    description: str = GLEN_DESCRIPTION,
    days: int = 30,
    **kwargs: Any,
) -> ClassOffering:
    """A published run on a class of its own (its title is its own), with one date ``days`` out."""
    kwargs.setdefault("status", ClassOffering.Status.PUBLISHED)
    offering = ClassOfferingFactory(
        title=title, category=category, instructor=instructor, description=description, **kwargs
    )
    _dated(offering, days)
    offering.class_record.refresh_state()
    return offering


def _glen_group(source_days: int = 20) -> tuple[ClassOffering, list[ClassOffering]]:
    """Glen's Blacksmithing 101 as production had it: the class and seven Duplicates retitled with dates."""
    category = CategoryFactory(name="Metalworking", slug="metalworking")
    glen = InstructorFactory()
    source = _class("Blacksmithing 101 with Glen", category=category, instructor=glen, days=source_days)
    copies = []
    for week in range(7):
        copy = ClassOffering.objects.get(pk=source.pk).duplicate()
        copy.title = f"Blacksmithing 101 with Glen {week + 1}-5, {week + 1}-12, {week + 1}-19"
        copy.save()
        _dated(copy, 30 + week * 7)
        _publish_quietly(copy)
        copies.append(copy)
    return source, copies


_FOLD = {"path": "migration"}


def _mig() -> Any:
    return import_module(MIGRATION)


def _migrate() -> None:
    """Fold every group: through migration 0126, or its groups through the live ``folding.fold``."""
    if _FOLD["path"] == "migration":
        _mig().fold_duplicates(apps, None)
        return
    now = timezone.now()
    for group in _mig().duplicate_groups(apps, now):
        folding.fold(apps, group[0], group[1:], now)


def _get(client: Client, path: str) -> Any:
    return client.get(path, HTTP_HOST=CLASSES, secure=True)


def describe_the_base_title():
    @pytest.mark.parametrize("module", ["live", "migration"])
    @pytest.mark.parametrize(
        ("title", "base"),
        [
            ("Blacksmithing 101 with Glen 1-1, 1-8, 1-15", "Blacksmithing 101 with Glen"),
            ("Blacksmithing 101 with Glen 2-6,2-13, 2-20", "Blacksmithing 101 with Glen"),
            ("Intro to Knife Making with Glen 1-5, 1-7, 1-12, 1-14", "Intro to Knife Making with Glen"),
            ("'Lil Guy Class with Sam - 4/8", "'Lil Guy Class with Sam"),
            ("Make a Sleeping Bat with Jacqueline – 07/22 & 07/29", "Make a Sleeping Bat with Jacqueline"),
            ("Make a Sleeping Bat with Jacqueline – 9/9 &", "Make a Sleeping Bat with Jacqueline"),
            ("Blacksmithing 101 with Billy - 10/15, 10/22, & 10/29", "Blacksmithing 101 with Billy"),
            ("Intro to Welding - 6/5/26", "Intro to Welding"),
            ("Blacksmithing 101 with Glen (copy)", "Blacksmithing 101 with Glen"),
            (
                "Blacksmithing 101 with BillyO - Pick Your November Time",
                "Blacksmithing 101 with BillyO - Pick Your November Time",
            ),
            ("Blacksmithing 101 with Billy - September Daytimes", "Blacksmithing 101 with Billy - September Daytimes"),
            ("Blacksmithing 101", "Blacksmithing 101"),
            ("Kids Clay Ages 6-10", "Kids Clay Ages 6-10"),
            ("Kids Clay Ages 11-14", "Kids Clay Ages 11-14"),
            ("Wheel Throwing Level 1-2", "Wheel Throwing Level 1-2"),
            ("Wheel Throwing - Level 3-4", "Wheel Throwing - Level 3-4"),
            ("Forge a Chain with Mona! 5/24", "Forge a Chain with Mona!"),
            ("Weld a Gate 3-5 and 3-12", "Weld a Gate"),
        ],
    )
    def it_drops_only_a_trailing_date_list(module: str, title: str, base: str):
        source = folding if module == "live" else _mig()
        assert source.base_title(title) == base


def describe_the_match_rule():
    def it_reads_a_description_as_plain_text():
        text = folding.description_text("<p>Forge  a\n<strong>hook</strong>&nbsp;&amp; a&#39;dish</p>")
        assert text == "Forge a hook & a'dish"

    def it_never_matches_a_blank_description():
        assert folding.signature(1, [2], "<p> </p>") is None

    def it_matches_the_same_text_whatever_the_markup():
        assert folding.signature(1, [3, 2], "<p>Forge a hook.</p>") == folding.signature(1, {2, 3}, "Forge  a hook.")

    def it_finds_classes_with_the_same_class_type_instructors_and_description():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen)
        second = _class("Forge a Hook 2-5", category=category, instructor=glen, description="Forge a hook . ")
        assert _mig().duplicate_groups(apps, timezone.now()) == []
        ClassOffering.objects.filter(pk=second.pk).update(description=f"  {GLEN_DESCRIPTION}\n")

        assert _mig().duplicate_groups(apps, timezone.now()) == [[first.class_record_id, second.class_record_id]]

    def it_does_not_fold_another_instructor_or_class_type():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen)
        _class("Forge a Hook with Billy", category=category, instructor=InstructorFactory())
        _class("Forge a Hook in Wood", category=CategoryFactory(), instructor=glen)

        assert _mig().duplicate_groups(apps, timezone.now()) == []

    def it_does_not_fold_on_a_blank_description():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen, description="")
        _class("Forge a Hook 2-5", category=category, instructor=glen, description="<p></p>")

        assert _mig().duplicate_groups(apps, timezone.now()) == []

    def it_judges_a_class_only_by_runs_its_page_may_show():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen)
        _class("Forge a Hook 2-5", category=category, instructor=glen, status=ClassOffering.Status.DRAFT)
        _class("Forge a Hook 3-5", category=category, instructor=glen, is_private=True)

        assert _mig().duplicate_groups(apps, timezone.now()) == []

    def it_judges_a_class_by_its_newest_shown_run():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen, description="Old words.")
        newer = ClassOffering.objects.get(pk=first.pk).duplicate_as_new_run()
        ClassOffering.objects.filter(pk=newer.pk).update(
            status=ClassOffering.Status.PUBLISHED, description=GLEN_DESCRIPTION
        )
        second = _class("Forge a Hook 2-5", category=category, instructor=glen)

        assert _mig().duplicate_groups(apps, timezone.now()) == [[first.class_record_id, second.class_record_id]]

    def it_leaves_out_a_class_with_no_date_to_book():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen)
        _class("Forge a Hook 2-5", category=category, instructor=glen, days=-10)
        _class("Forge a Hook 3-5", category=category, instructor=glen, scheduling_model="flexible")
        _class(
            "Forge a Hook 4-5",
            category=category,
            instructor=glen,
            scheduling_model="flexible",
            flexible_ends_on=timezone.localdate() - timedelta(days=1),
        )

        groups = _mig().duplicate_groups(apps, timezone.now())

        assert [len(group) for group in groups] == [2]

    def it_offers_no_class_to_join_for_a_private_run():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen)
        private = _class("Forge a Hook for Two", category=category, instructor=glen, is_private=True)

        assert folding.class_to_join(apps, private.pk, timezone.now()) is None

    def it_offers_no_class_to_join_whose_description_is_blank():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen, description="")
        run = _class("Forge a Hook 2-5", category=category, instructor=glen)

        assert folding.class_to_join(apps, run.pk, timezone.now()) is None

    def it_offers_no_class_to_join_for_a_blank_description():
        category, glen = CategoryFactory(), InstructorFactory()
        _class("Forge a Hook", category=category, instructor=glen, description="")
        blank = _class("Forge a Hook 2-5", category=category, instructor=glen, description="")

        assert folding.class_to_join(apps, blank.pk, timezone.now()) is None


def describe_the_migration():
    @pytest.fixture(autouse=True, params=["migration", "live"])
    def fold_path(request: pytest.FixtureRequest) -> Any:
        """Each spec runs through migration 0126's frozen fold and through the live ``folding.fold``."""
        _FOLD["path"] = request.param
        yield
        _FOLD["path"] = "migration"

    def it_folds_glens_eight_classes_into_the_oldest(client: Client):
        source, copies = _glen_group()
        survivor = source.class_record
        slugs = [copy.class_record.slug for copy in copies]
        assert "blacksmithing-101-with-glen-copy-metalworking-2" in slugs

        _migrate()

        assert ClassRecord.objects.filter(runs__in=[source, *copies]).distinct().get() == survivor
        runs = list(ClassOffering.objects.filter(class_record=survivor))
        assert len(runs) == 8
        assert {run.title for run in runs} == {"Blacksmithing 101 with Glen"}
        assert {run.grouping_key for run in runs} == {source.grouping_key}
        assert {catalog_key(run) for run in runs} == {f"class:{survivor.pk}"}
        assert set(FoldedClass.objects.values_list("slug", flat=True)) == set(slugs)
        assert str(FoldedClass.objects.get(slug=slugs[0])) == f"{slugs[0]} folded into {survivor.pk}"
        survivor.refresh_from_db()
        assert survivor.slug == "blacksmithing-101-with-glen"
        assert survivor.state == ClassRecord.State.SCHEDULED
        page = _get(client, survivor.public_path)
        assert page.status_code == 200
        assert len(page.context["sibling_offerings"]) == 8

    def it_sends_an_old_address_to_the_class_it_joined_with_its_query(client: Client):
        source, _copies = _glen_group()

        _migrate()

        response = _get(client, "/classes/blacksmithing-101-with-glen-copy-metalworking-2/?discount_code=GLEN")
        assert response.status_code == 301
        assert response["Location"] == "/classes/blacksmithing-101-with-glen/?discount_code=GLEN"
        bare = _get(client, "/classes/blacksmithing-101-with-glen-copy/")
        assert bare["Location"] == "/classes/blacksmithing-101-with-glen/"

    def it_leaves_registrations_and_payments_as_they_were():
        _source, copies = _glen_group()
        paid = RegistrationFactory(
            class_offering=copies[0], amount_paid_cents=24500, status=Registration.Status.CONFIRMED
        )
        refunded = RegistrationFactory(
            class_offering=copies[3], amount_paid_cents=24500, status=Registration.Status.REFUNDED
        )
        before = list(
            Registration.objects.order_by("pk").values_list("pk", "class_offering_id", "amount_paid_cents", "status")
        )

        _migrate()

        after = list(
            Registration.objects.order_by("pk").values_list("pk", "class_offering_id", "amount_paid_cents", "status")
        )
        assert after == before
        assert {paid.pk, refunded.pk} <= {row[0] for row in after}

    def it_announces_nothing_and_sends_no_mail():
        _source, copies = _glen_group()
        ClassOffering.objects.filter(pk=copies[0].pk).update(channel_announced_at=None)
        mail.outbox.clear()

        with patch("core.tasks.enqueue_on_commit") as enqueue:
            _migrate()

        assert mail.outbox == []
        enqueue.assert_not_called()
        assert ClassOffering.objects.get(pk=copies[0].pk).channel_announced_at is None

    def it_queues_a_listed_run_whose_name_changed_for_eventbrite():
        _source, copies = _glen_group()
        listed = ClassOffering.objects.filter(pk=copies[1].pk)
        listed.update(
            eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED, eventbrite_rules_agreed_at=timezone.now()
        )

        _migrate()

        run = listed.get()
        assert run.eventbrite_sync_state == ClassOffering.EventbriteSyncState.PENDING
        assert run.eventbrite_sync_error == EventbriteSync.EDIT_SAVED

    def it_folds_live_copies_into_a_retired_original_and_brings_it_back(client: Client):
        source, copies = _glen_group(source_days=-400)
        original = ClassRecord.objects.get(pk=source.class_record_id)
        assert original.state == ClassRecord.State.RETIRED
        original.mark_no_longer_offered(None)

        _migrate()

        original.refresh_from_db()
        assert (original.state, original.no_longer_offered) == (ClassRecord.State.SCHEDULED, False)
        assert original.no_longer_offered_at is None
        runs = ClassOffering.objects.filter(pk__in=[copy.pk for copy in copies])
        assert {(run.class_record_id, run.title) for run in runs} == {(original.pk, "Blacksmithing 101 with Glen")}
        response = _get(client, "/classes/blacksmithing-101-with-glen-copy/")
        assert response["Location"] == "/classes/blacksmithing-101-with-glen/"

    def it_renames_a_survivor_titled_with_old_dates_and_every_run_of_it():
        category, billy = CategoryFactory(), InstructorFactory()
        original = _class(
            "Introduction to Blacksmithing with Billy - 9/10 & 9/13", category=category, instructor=billy, days=-400
        )
        ClassOffering.objects.filter(pk=original.pk).update(
            eventbrite_sync_state=ClassOffering.EventbriteSyncState.LISTED, eventbrite_rules_agreed_at=timezone.now()
        )
        first = _class("Introduction to Blacksmithing with Billy 1-5, 1-12", category=category, instructor=billy)
        second = _class("Introduction to Blacksmithing with Billy 2-5, 2-12", category=category, instructor=billy)

        _migrate()

        record = ClassRecord.objects.get(pk=original.class_record_id)
        assert record.title == "Introduction to Blacksmithing with Billy"
        runs = ClassOffering.objects.filter(pk__in=[original.pk, first.pk, second.pk])
        assert {(run.class_record_id, run.title, run.grouping_key) for run in runs} == {
            (
                record.pk,
                "Introduction to Blacksmithing with Billy",
                f"introduction-to-blacksmithing-with-billy:{category.pk}",
            )
        }
        old = runs.get(pk=original.pk)
        assert (old.eventbrite_sync_state, old.eventbrite_sync_error) == (
            ClassOffering.EventbriteSyncState.PENDING,
            EventbriteSync.EDIT_SAVED,
        )

    def it_leaves_a_group_alone_when_every_survivor_would_keep_old_dates():
        category, mona = CategoryFactory(), InstructorFactory()
        _class("Forge a Chain with Mona", category=category, instructor=mona, description="Another chain.", days=-400)
        first = _class("Forge a Chain with Mona! 5/24", category=category, instructor=mona)
        second = _class("Forge a Chain with Mona! 6/1", category=category, instructor=mona)
        before = list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title"))

        _migrate()

        assert list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title")) == before
        assert first.class_record_id != second.class_record_id
        assert not FoldedClass.objects.exists()

    def it_never_folds_or_moves_a_past_class():
        category, glen = CategoryFactory(), InstructorFactory()
        past = _class("Forge a Hook", category=category, instructor=glen, days=-30)
        live = _class("Forge a Hook 2-5", category=category, instructor=glen)
        before = list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title"))

        _migrate()

        assert list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title")) == before
        assert ClassRecord.objects.filter(pk__in=[past.class_record_id, live.class_record_id]).count() == 2
        assert not FoldedClass.objects.exists()

    def it_keeps_the_oldest_live_class_when_an_older_retired_one_matches():
        category, glen = CategoryFactory(), InstructorFactory()
        retired = _class("Forge a Hook", category=category, instructor=glen, days=-400)
        older_live = _class("Forge a Hook Evenings", category=category, instructor=glen)
        newer_live = _class("Forge a Hook 2-5", category=category, instructor=glen)
        assert retired.class_record.state == ClassRecord.State.RETIRED

        _migrate()

        assert ClassOffering.objects.get(pk=newer_live.pk).class_record_id == older_live.class_record_id
        assert ClassOffering.objects.get(pk=newer_live.pk).title == "Forge a Hook Evenings"
        assert ClassOffering.objects.get(pk=retired.pk).class_record_id == retired.class_record_id
        assert ClassOffering.objects.get(pk=retired.pk).title == "Forge a Hook"

    def it_gives_the_survivor_the_newest_search_text_and_square_it_lacks():
        category, glen = CategoryFactory(), InstructorFactory()
        survivor = _class("Forge a Hook", category=category, instructor=glen).class_record
        older = _class("Forge a Hook 2-5", category=category, instructor=glen)
        newer = _class("Forge a Hook 3-5", category=category, instructor=glen)
        ClassRecord.objects.filter(pk=older.class_record_id).update(
            search_title="Older search title", search_description="Older search description"
        )
        ClassRecord.objects.filter(pk=newer.class_record_id).update(search_title="Newer search title")
        photo = ClassImageFactory(class_offering=newer)
        ClassRecord.objects.filter(pk=newer.class_record_id).update(
            square_photo=photo, square_crop_x=0, square_crop_y=0, square_crop_size=4
        )

        _migrate()

        survivor.refresh_from_db()
        assert survivor.search_title == "Newer search title"
        assert survivor.search_description == "Older search description"
        assert (survivor.square_photo, survivor.square_box) == (photo, (0, 0, 4))

    def it_keeps_the_survivors_own_search_text_and_square():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen)
        own_photo = ClassImageFactory(class_offering=first)
        ClassRecord.objects.filter(pk=first.class_record_id).update(
            search_title="Own title", square_photo=own_photo, square_crop_x=1, square_crop_y=1, square_crop_size=2
        )
        other = _class("Forge a Hook 2-5", category=category, instructor=glen)
        ClassRecord.objects.filter(pk=other.class_record_id).update(
            search_title="Other title", square_photo=ClassImageFactory(class_offering=other), square_crop_size=4
        )

        _migrate()

        survivor = ClassRecord.objects.get(pk=first.class_record_id)
        assert survivor.search_title == "Own title"
        assert (survivor.square_photo, survivor.square_box) == (own_photo, (1, 1, 2))

    def it_drops_a_banner_square_once_a_run_with_another_banner_is_newest():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen)
        ClassRecord.objects.filter(pk=first.class_record_id).update(
            square_crop_x=0, square_crop_y=0, square_crop_size=3
        )
        _class("Forge a Hook 2-5", category=category, instructor=glen)

        _migrate()

        assert ClassRecord.objects.get(pk=first.class_record_id).square_box is None

    def it_keeps_a_banner_square_when_the_newest_banner_is_the_same_file():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen)
        ClassRecord.objects.filter(pk=first.class_record_id).update(
            square_crop_x=0, square_crop_y=0, square_crop_size=3
        )
        other = _class("Forge a Hook 2-5", category=category, instructor=glen)
        ClassOffering.objects.filter(pk=other.pk).update(image=ClassOffering.objects.get(pk=first.pk).image.name)

        _migrate()

        assert ClassRecord.objects.get(pk=first.class_record_id).square_box == (0, 0, 3)

    def it_offers_the_survivor_again_when_an_offered_class_with_a_date_folds_in():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen, days=20)
        first.class_record.mark_no_longer_offered(None)
        _class("Forge a Hook 2-5", category=category, instructor=glen, days=10)

        _migrate()

        survivor = ClassRecord.objects.get(pk=first.class_record_id)
        assert survivor.no_longer_offered is False
        assert survivor.no_longer_offered_at is None
        assert survivor.state == ClassRecord.State.SCHEDULED
        assert survivor.state_changed_at is not None

    def it_keeps_the_survivor_retired_when_nothing_offered_folds_in():
        category, glen = CategoryFactory(), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen, days=10)
        first.class_record.mark_no_longer_offered(None)
        other = _class("Forge a Hook 2-5", category=category, instructor=glen, days=10)
        other.class_record.mark_no_longer_offered(None)

        _migrate()

        survivor = ClassRecord.objects.get(pk=first.class_record_id)
        assert (survivor.no_longer_offered, survivor.state) == (True, ClassRecord.State.RETIRED)

    def it_moves_class_posts_and_takes_down_a_second_copy_of_one():
        source, copies = _glen_group()
        member = InstructorFactory()

        def post(record_id: int, key: str, **fields: Any) -> Submission:
            return SubmissionFactory(submitted_by=member, class_record_id=record_id, plan_key=key, **fields)

        january = post(copies[0].class_record_id, "month:2027-01", status=Submission.Status.SCHEDULED)
        second_january = post(copies[1].class_record_id, "month:2027-01", status=Submission.Status.INBOX)
        posted = post(copies[2].class_record_id, "month:2027-01", status=Submission.Status.POSTED)
        publishing = post(
            copies[3].class_record_id,
            "month:2027-01",
            status=Submission.Status.SCHEDULED,
            publish_status=Submission.PublishStatus.PUBLISHING,
        )
        unkeyed = post(copies[4].class_record_id, "")

        _migrate()

        rows = {
            row.pk: (row.class_record_id, row.deleted_at is not None)
            for row in Submission.all_objects.filter(
                pk__in=[january.pk, second_january.pk, posted.pk, publishing.pk, unkeyed.pk]
            )
        }
        survivor_id = source.class_record_id
        assert rows == {
            january.pk: (survivor_id, False),
            second_january.pk: (None, True),
            posted.pk: (None, False),
            publishing.pk: (None, False),
            unkeyed.pk: (survivor_id, False),
        }

    def it_brings_each_folded_class_back_on_the_way_back():
        source, copies = _glen_group()
        before = {
            copy.pk: (copy.class_record.slug, copy.title, copy.grouping_key, copy.class_record.state) for copy in copies
        }

        _migrate()
        import_module(MIGRATION).unfold(apps, None)

        assert not FoldedClass.objects.exists()
        for copy in ClassOffering.objects.filter(pk__in=before).select_related("class_record"):
            assert (copy.class_record.slug, copy.title, copy.grouping_key, copy.class_record.state) == before[copy.pk]
        assert ClassOffering.objects.get(pk=source.pk).class_record.slug == "blacksmithing-101-with-glen"

    def it_brings_back_no_empty_class():
        _source, copies = _glen_group()
        _migrate()
        copies[0].delete()

        import_module(MIGRATION).unfold(apps, None)

        assert not ClassRecord.objects.filter(slug="blacksmithing-101-with-glen-copy").exists()
        assert ClassRecord.objects.filter(slug="blacksmithing-101-with-glen-copy-metalworking").exists()


def describe_migration_0126():
    def it_is_safe_to_run_twice(capsys: pytest.CaptureFixture[str]):
        _glen_group()
        _mig().fold_duplicates(apps, None)
        rows = list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title"))

        _mig().fold_duplicates(apps, None)

        assert list(ClassOffering.objects.order_by("pk").values_list("pk", "class_record_id", "title")) == rows
        assert capsys.readouterr().out.splitlines()[-1] == "Folded 0 classes into 0."

    def it_folds_on_the_historical_models_it_was_written_for(client: Client):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        source, copies = _glen_group(source_days=-400)
        state = MigrationExecutor(connection).loader.project_state(
            [("classes", "0126_fold_duplicate_classes"), ("social", "0011_socialsettings_cadence_live_since")]
        )

        _mig().fold_duplicates(state.apps, None)

        runs = ClassOffering.objects.filter(pk__in=[source.pk, *(copy.pk for copy in copies)])
        assert {(run.class_record_id, run.title) for run in runs} == {
            (source.class_record_id, "Blacksmithing 101 with Glen")
        }
        assert ClassRecord.objects.get(pk=source.class_record_id).state == ClassRecord.State.SCHEDULED
        response = _get(client, "/classes/blacksmithing-101-with-glen-copy-metalworking-2/")
        assert response["Location"] == "/classes/blacksmithing-101-with-glen/"

    def it_marks_eventbrite_with_the_reason_an_edit_save_gives():
        assert _mig()._EDIT_SAVED == EventbriteSync.EDIT_SAVED


def describe_a_fold_into_a_class_that_was_itself_folded():
    def it_sends_the_older_address_on_to_the_last_class():
        category, glen = CategoryFactory(), InstructorFactory()
        first, second, third = (
            _class(title, category=category, instructor=glen)
            for title in ("Forge a Hook", "Forge a Hook 2-5", "Forge a Hook 3-5")
        )
        first_slug = first.class_record.slug
        folding.fold(apps, second.class_record_id, [first.class_record_id], timezone.now())

        folding.fold(apps, third.class_record_id, [second.class_record_id], timezone.now())

        assert FoldedClass.objects.get(slug=first_slug).into_id == third.class_record_id


def describe_a_new_class_address():
    def it_skips_a_folded_class_address():
        category, glen = CategoryFactory(slug="metal"), InstructorFactory()
        first = _class("Forge a Hook", category=category, instructor=glen)
        other = _class("Forge a Hook 2-5", category=category, instructor=glen)
        _migrate()
        ClassOffering.objects.filter(pk=other.pk).update(slug="moved-run")

        assert ClassRecord.free_slug("forge-a-hook-2-5", "metal", []) == "forge-a-hook-2-5-metal"
        assert first.class_record.slug == "forge-a-hook"


def describe_publishing_a_duplicate():
    def _source() -> ClassOffering:
        source = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, ready=True, title="Forge a Hook")
        source.class_record.refresh_state()
        return source

    def _copy_of(source: ClassOffering, **changes: Any) -> ClassOffering:
        copy = ClassOffering.objects.get(pk=source.pk).duplicate()
        for name, value in changes.items():
            setattr(copy, name, value)
        copy.save()
        _dated(copy, 40)
        return copy

    def it_joins_the_class_it_copied(client: Client):
        from core.sitemaps import ClassSitemap

        source = _source()
        copy = _copy_of(source, title="Forge a Hook 2-5, 2-12")
        copy_slug = copy.class_record.slug
        pages = ClassSitemap(CLASSES).items().count()

        with patch("core.tasks.enqueue_on_commit") as enqueue:
            copy.publish(None)

        assert copy.class_record_id == source.class_record_id
        assert copy.title == "Forge a Hook"
        stored = ClassOffering.objects.get(pk=copy.pk)
        assert (stored.class_record_id, stored.title, stored.grouping_key) == (
            source.class_record_id,
            "Forge a Hook",
            source.grouping_key,
        )
        assert not ClassRecord.objects.filter(slug=copy_slug).exists()
        assert ClassSitemap(CLASSES).items().count() == pages
        from social.tasks import refresh_class_posts

        # The portal draws no class posts any more (#1946), so the fold queues no redraw of them.
        assert not any(c.args and c.args[0] is refresh_class_posts for c in enqueue.call_args_list)
        response = _get(client, f"/classes/{copy_slug}/")
        assert (response.status_code, response["Location"]) == (301, source.class_record.public_path)

    def it_sends_no_mail_for_the_move():
        source = _source()
        joining = _copy_of(source)
        alone = ClassOfferingFactory(ready=True, title="Weld a Gate", instructor=source.instructor)
        mail.outbox.clear()
        alone.publish(None)
        sent_alone = len(mail.outbox)
        mail.outbox.clear()

        joining.publish(None)

        assert len(mail.outbox) == sent_alone
        assert joining.class_record_id == source.class_record_id

    def it_stays_its_own_class_with_another_description():
        source = _source()
        copy = _copy_of(source, description=f"{READY_DESCRIPTION} A new project.")

        copy.publish(None)

        assert copy.class_record_id != source.class_record_id
        assert ClassRecord.objects.filter(pk=copy.class_record_id).exists()

    def it_stays_with_its_class_when_that_class_has_other_runs():
        source = _source()
        copy = _copy_of(source)
        second = ClassOffering.objects.get(pk=copy.pk).duplicate_as_new_run()
        _dated(second, 50)

        second.publish(None)

        assert second.class_record_id == copy.class_record_id != source.class_record_id

    def it_does_not_join_on_a_save_that_leaves_the_status_alone():
        source = _source()
        copy = _copy_of(source)
        copy.status = ClassOffering.Status.PUBLISHED

        copy.save(update_fields=["title"])

        assert copy.class_record_id != source.class_record_id

    def it_brings_back_a_retired_original_of_the_same_name():
        category, glen = CategoryFactory(), InstructorFactory()
        retired = _class("Forge a Hook", category=category, instructor=glen, description=READY_DESCRIPTION, days=-400)
        retired.class_record.mark_no_longer_offered(None)
        copy = ClassOffering.objects.get(pk=retired.pk).duplicate()
        _dated(copy, 40)

        copy.publish(None)

        assert (copy.class_record_id, copy.title) == (retired.class_record_id, "Forge a Hook")
        record = ClassRecord.objects.get(pk=retired.class_record_id)
        assert (record.state, record.no_longer_offered) == (ClassRecord.State.SCHEDULED, False)

    def it_drops_a_retired_originals_old_dates_when_a_copy_joins_it():
        from classes.tasks import sync_class_google_events

        category, billy = CategoryFactory(), InstructorFactory()
        retired = _class(
            "Introduction to Blacksmithing with Billy - 9/10 & 9/13",
            category=category,
            instructor=billy,
            description=READY_DESCRIPTION,
            days=-400,
        )
        copy = ClassOffering.objects.get(pk=retired.pk).duplicate()
        _dated(copy, 40)

        with patch("core.tasks.enqueue_on_commit") as enqueue:
            copy.publish(None)

        assert (copy.class_record_id, copy.title) == (
            retired.class_record_id,
            "Introduction to Blacksmithing with Billy",
        )
        assert ClassOffering.objects.get(pk=retired.pk).title == "Introduction to Blacksmithing with Billy"
        assert any(c.args == (sync_class_google_events, retired.pk) for c in enqueue.call_args_list)

    def it_does_not_join_a_class_stuck_with_old_dates_in_its_name():
        category, mona = CategoryFactory(), InstructorFactory()
        _class("Forge a Chain with Mona", category=category, instructor=mona, description="Another chain.", days=-400)
        source = _class(
            "Forge a Chain with Mona! 5/24", category=category, instructor=mona, description=READY_DESCRIPTION
        )
        copy = _copy_of(source, title="Forge a Chain with Mona! 1/10")

        copy.publish(None)

        assert copy.class_record_id != source.class_record_id
        assert ClassOffering.objects.get(pk=copy.pk).title == "Forge a Chain with Mona! 1/10"
        assert ClassOffering.objects.get(pk=source.pk).title == "Forge a Chain with Mona! 5/24"

    def it_does_not_join_when_an_established_class_is_approved_again():
        source = _source()
        established = _copy_of(source, title="Forge a Hook Evenings", description=f"{READY_DESCRIPTION} Bring gloves.")
        established.publish(None)
        ClassOffering.objects.filter(pk=established.pk).update(description=READY_DESCRIPTION)
        established = ClassOffering.objects.get(pk=established.pk)
        established.unpublish(None)

        established.publish(None)

        assert established.class_record_id != source.class_record_id
        assert established.title == "Forge a Hook Evenings"

    def it_does_not_join_once_the_run_was_posted_to_classes():
        source = _source()
        copy = _copy_of(source)
        ClassOffering.objects.filter(pk=copy.pk).update(channel_announced_at=timezone.now())
        copy.channel_announced_at = timezone.now()

        copy.publish(None)

        assert copy.class_record_id != source.class_record_id

    def it_does_not_join_a_run_someone_signed_up_for():
        source = _source()
        copy = _copy_of(source)
        RegistrationFactory(class_offering=copy)

        copy.publish(None)

        assert copy.class_record_id != source.class_record_id

    def it_does_not_join_a_past_class_under_another_name():
        category, glen = CategoryFactory(), InstructorFactory()
        retired = _class("Forge a Hook", category=category, instructor=glen, description=READY_DESCRIPTION, days=-400)
        copy = _copy_of(retired, title="Weld a Hook Evenings")

        copy.publish(None)

        assert copy.class_record_id != retired.class_record_id
        assert ClassRecord.objects.filter(pk=copy.class_record_id).exists()

    def it_joins_a_live_class_under_another_name():
        source = _source()
        copy = _copy_of(source, title="Forge Hooks Evenings")

        copy.publish(None)

        assert (copy.class_record_id, copy.title) == (source.class_record_id, "Forge a Hook")

    def it_does_not_join_when_nothing_matches():
        source = _source()
        copy = _copy_of(source, category=CategoryFactory())

        copy.publish(None)

        assert copy.class_record_id != source.class_record_id
