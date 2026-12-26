"""social.class_posts: a class's post built from its own records, and kept in step (Morlock, 2026-12-05).

The wording cases are December 2026's real ones, so the automatic posts read like the approved hand-made set.
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, InstructorFactory
from classes.models import ClassOffering
from social import class_posts
from social.class_posts import (
    Run,
    caption,
    listed_text,
    note_dates,
    note_text,
    person,
    plain_text,
    time_range,
    when_line,
)
from social.models import Submission, SubmissionStatusError
from tests.membership.factories import MemberFactory

D = datetime.date
TZ = timezone.get_current_timezone()


def _at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=TZ)


def describe_wording():
    def it_writes_times_with_one_meridiem_when_both_ends_share_it():
        day = D(2030, 1, 16)
        assert time_range(_at(day, 15), _at(day, 17)) == "3 to 5 PM"
        assert time_range(_at(day, 18), _at(day, 19, 30)) == "6 to 7:30 PM"
        assert time_range(_at(day, 10), _at(day, 13)) == "10 AM to 1 PM"

    def it_words_a_single_session_and_its_choices():
        assert when_line([Run((D(2026, 12, 16),), "6 to 7:30 PM")]) == "Wed Dec 16 · 6 to 7:30 PM"
        runs = [Run((D(2026, 12, 12),), "10 AM to 1 PM"), Run((D(2026, 12, 19),), "10 AM to 1 PM")]
        assert when_line(runs) == "Dec 12 or 19 · 10 AM to 1 PM"
        assert note_dates(runs) == ("Choose one", ["Sat Dec 12 · 10 AM to 1 PM", "Sat Dec 19 · 10 AM to 1 PM"])

    def it_words_a_two_day_class_and_a_weekly_series():
        days = [Run((D(2026, 12, 5), D(2026, 12, 6)), ""), Run((D(2026, 12, 19), D(2026, 12, 20)), "")]
        assert when_line(days) == "2-day class · Dec 5 to 6 or 19 to 20"
        series = [Run((D(2026, 12, 13), D(2026, 12, 20)), "3 to 5 PM")]
        assert when_line(series) == "2-week series · starts Sun Dec 13 · 3 to 5 PM"
        assert note_dates(series) == ("Two-week series", ["Sundays Dec 13 & 20 · 3 to 5 PM"])

    def it_keeps_the_no_experience_line_when_it_trims_a_long_description():
        text = " ".join(f"Sentence {i} about the class goes here." for i in range(30)) + " No experience needed."
        kept = note_text(text)
        assert (
            len(kept) <= class_posts.NOTE_LIMIT
            and kept.startswith("Sentence 0")
            and kept.endswith("No experience needed.")
        )

    def it_reads_the_editors_html_as_plain_sentences():
        assert plain_text("<p>Make a <b>cup</b>!</p><p>Glaze &amp; fire.</p>") == "Make a cup ! Glaze & fire."

    def it_puts_the_full_description_in_the_caption():
        text = caption("Make a Cup!", "Hand-build a cup.", "Wed Dec 16 · 6 to 7:30 PM", "Erin", "$60")
        assert text == (
            "Make a Cup!\n\nHand-build a cup.\n\nWed Dec 16 · 6 to 7:30 PM\nTaught by Erin · $60\n\n"
            "Sign up at the link in bio. Class sizes are small."
        )


class _Bucket:
    """Stands in for R2: remembers what was put, sends nothing."""

    def __init__(self) -> None:
        self.sizes: dict[str, int] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.sizes[kwargs["Key"]] = len(kwargs["Body"])

    def head_object(self, **kwargs: Any) -> dict[str, int]:
        return {"ContentLength": self.sizes[kwargs["Key"]]}

    def generate_presigned_url(self, *args: Any, **kwargs: Any) -> str:
        return "https://r2.invalid/signed"


@pytest.fixture
def bucket(r2, monkeypatch) -> _Bucket:
    from social import uploads

    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)
    return fake


def _published(day: datetime.date, **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title="Make a Cup!", price_cents=6000, **fields)
    ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 19, 30))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


@pytest.mark.django_db
def describe_filing():
    def _future_month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)

    def it_files_a_two_slide_post_in_the_inbox_and_updates_it_in_place(bucket):
        day = _future_month()
        offering = _published(day)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        post = Submission.objects.get()
        assert (post.status, post.plan_kind, post.class_offering_id, post.scheduled_for) == (
            Submission.Status.INBOX,
            Submission.PlanKind.SINGLE,
            offering.pk,
            None,
        )
        # It waits for review with its planned day and boost ready for Schedule.
        assert post.suggested_day is not None and post.suggested_day >= timezone.localdate()
        assert post.boost_budget_cents and post.boost_starts_on == post.suggested_day
        assert [a.original_name for a in post.assets.order_by("position")] == ["make-a-cup.png", "make-a-cup-2.png"]
        assert len(bucket.sizes) == 2 and "Taught by" in post.caption and "$60" in post.caption
        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=6500)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        post.refresh_from_db()
        assert "$65" in post.caption and Submission.objects.count() == 1

    def it_takes_the_post_down_when_the_class_is_cancelled_and_leaves_a_posted_one_alone(bucket):
        day = _future_month()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "taken down"
        assert not Submission.objects.exists()
        assert Submission.all_objects.get().deleted_at is not None

    def it_does_not_touch_a_post_already_on_instagram(bucket):
        day = _future_month()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        Submission.objects.update(status=Submission.Status.POSTED)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "posted already"

    def it_queues_a_refresh_when_a_class_run_is_saved(bucket, django_capture_on_commit_callbacks):
        day = _future_month()
        # Committed, as in production, so its own refresh has run before the save under test (#1553).
        with django_capture_on_commit_callbacks(execute=True):
            offering = _published(day)
        offering.refresh_from_db()
        offering.price_cents = 6500
        with django_capture_on_commit_callbacks(execute=True):
            offering.save()
        posts = Submission.objects.filter(class_offering__class_record=offering.class_record)
        assert posts.count() == 1 and "$65" in posts.get().caption


@pytest.mark.django_db
def describe_the_catalog():
    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def it_files_a_cover_and_two_classes_a_page_then_grows_a_page_in_place(bucket):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        assert class_posts.file_catalog(month.year, month.month) == "filed"
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        assert [a.original_name for a in catalog.assets.order_by("position")] == ["book.png", "page-1.png"]
        assert catalog.caption.startswith(f"{month:%B} classes at Past Lives Makerspace.")
        _publish(month.replace(day=9), "Sushi Set")
        _publish(month.replace(day=12), "Welding 101")
        assert class_posts.file_catalog(month.year, month.month) == "updated"
        names = [a.original_name for a in catalog.assets.order_by("position")]
        assert names == ["book.png", "page-1.png", "page-2.png"]
        assert Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG).count() == 1

    def it_leaves_a_posted_catalog_alone_and_takes_down_an_empty_month(bucket):
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_catalog(month.year, month.month) == "taken down"
        other = _publish(month.replace(day=6), "Sushi Set")
        class_posts.file_catalog(month.year, month.month)
        Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG).update(status=Submission.Status.POSTED)
        ClassOffering.objects.filter(pk=other.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_catalog(month.year, month.month) == "posted already"

    def it_names_a_class_in_two_guilds_once_for_both():
        class _Guild:
            def __init__(self, name: str) -> None:
                self.name = name

        class _Category:
            def __init__(self, name: str) -> None:
                self.guild = _Guild(name)

        class _Others:
            def all(self) -> list[_Category]:
                return [_Category("Art Framers Guild")]

        class _Offering:
            category = _Category("Woodworkers Guild")
            also_listed_under = _Others()

        assert class_posts.guild_label(_Offering()) == "Woodworkers & Art Framers Guilds"


@pytest.mark.django_db
def describe_review_in_the_inbox():
    """Automatic posts wait in the Inbox for a look (Edit Layout) and one press of Schedule (Morlock, 2026-12-05)."""

    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def it_files_the_catalog_in_the_inbox_with_its_boost(bucket):
        month = _month()
        offering = ClassOfferingFactory(title="Quillmere Saddlework", price_cents=6000)
        ClassSessionFactory(
            class_offering=offering, starts_at=_at(month.replace(day=8), 18), ends_at=_at(month.replace(day=8), 20)
        )
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        assert class_posts.file_catalog(month.year, month.month) == "filed"
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        assert catalog.status == Submission.Status.INBOX and catalog.scheduled_for is None
        assert catalog.boost_budget_cents and catalog.boost_starts_on == catalog.suggested_day

    def it_suggests_no_day_for_a_post_no_rule_covers():
        from tests.social.factories import SubmissionFactory

        assert SubmissionFactory(status=Submission.Status.INBOX).suggested_day is None

    def it_fills_in_the_planned_day_and_boost_on_the_inbox_card_and_leaves_others_blank(bucket):
        from django.urls import reverse

        from membership.models import AdminCapability
        from tests.membership.factories import MemberFactory
        from tests.social.conftest import signed_in
        from tests.social.factories import make_post

        day = (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        auto = Submission.objects.get(plan_kind=Submission.PlanKind.SINGLE)
        other = make_post(status=Submission.Status.INBOX)
        manager = MemberFactory(full_legal_name="Tobin Ashgrove")
        manager.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
        response = signed_in(manager).get(reverse("social:inbox"))
        items = {item["card"].submission.pk: item for item in response.context["cards"]}
        assert items[auto.pk]["suggested_day"] == auto.suggested_day
        assert items[auto.pk]["boost_form"].initial["boost_starts_on"] == auto.suggested_day
        assert items[other.pk]["suggested_day"] is None
        page = response.content.decode()
        assert f'value="{auto.suggested_day:%Y-%m-%d}"' in page and "data-social-suggested" in page


def describe_wording_of_other_shapes():
    """The class shapes December's set did not have: sessions on uneven days, and a description that runs long."""

    def it_words_sessions_on_uneven_days_as_a_session_class():
        assert (
            when_line([Run((D(2026, 12, 3), D(2026, 12, 5)), "6 to 8 PM")]) == "2-session class · Dec 3 & 5 · 6 to 8 PM"
        )
        two = [
            Run((D(2026, 12, 3), D(2026, 12, 5), D(2026, 12, 8)), ""),
            Run((D(2026, 12, 10), D(2026, 12, 12), D(2026, 12, 15)), ""),
        ]
        assert when_line(two) == "3-session class · Dec 3 to 8 or 10 to 15"
        three = [*two, Run((D(2026, 12, 17), D(2026, 12, 19), D(2026, 12, 22)), "")]
        assert when_line(three) == "3-session class · offered 3 times in December"

    def it_spells_out_every_day_on_the_back_for_day_and_session_classes():
        days = [Run((D(2026, 12, 5), D(2026, 12, 6)), "10 AM to 1 PM")]
        assert note_dates(days) == ("Two-day class", ["Sat Dec 5 & Sun Dec 6 · 10 AM to 1 PM"])
        sessions = [Run((D(2026, 12, 3), D(2026, 12, 5)), ""), Run((D(2026, 12, 10), D(2026, 12, 12)), "")]
        assert note_dates(sessions) == (
            "Two-session class · choose one",
            ["Thu Dec 3 & Sat Dec 5", "Thu Dec 10 & Sat Dec 12"],
        )

    def it_keeps_the_no_experience_line_from_wherever_it_sits():
        text = "No experience needed. " + " ".join(f"Sentence {i} about the class goes here." for i in range(30))
        kept = note_text(text)
        assert kept.startswith("Sentence 0") and kept.endswith("No experience needed.")
        assert kept.count("No experience needed.") == 1

    def it_leaves_the_description_out_of_the_caption_when_there_is_none():
        assert caption("Make a Cup!", "", "Wed Dec 16", "Erin", "") == (
            "Make a Cup!\n\nWed Dec 16\nTaught by Erin\n\nSign up at the link in bio. Class sizes are small."
        )

    def it_cuts_a_long_description_at_a_sentence_to_fit_instagram():
        about = " ".join(f"Sentence {i} says one more thing about the class." for i in range(80))
        text = caption("Make a Cup!", about, "Wed Dec 16", "Erin", "$60")
        assert len(text) <= class_posts.CAPTION_LIMIT
        body = text.split("\n\n")[1]
        assert body.startswith("Sentence 0") and body.endswith("class.") and len(body) < len(about)

    def it_keeps_a_description_whole_when_only_its_spacing_runs_over():
        tail_len = len(caption("T", "x", "W", "E", "").split("\n\n", 2)[2])
        room = class_posts.CAPTION_LIMIT - 1 - tail_len - 4
        words = "A short sentence."
        about = "   ".join([words] * (room // (len(words) + 1)))
        assert len(about) > room and len(" ".join([words] * (room // (len(words) + 1)))) <= room
        assert caption("T", about, "W", "E", "").split("\n\n")[1] == " ".join([words] * (room // (len(words) + 1)))


@pytest.mark.django_db
def describe_filing_edge_cases():
    def _future_month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)

    def it_has_nothing_to_do_for_a_class_with_no_runs_that_month(bucket):
        day = _future_month()
        offering = _published(day)
        later = (day.replace(day=1) + datetime.timedelta(days=40)).replace(day=10)
        assert class_posts.file_class_post(offering.class_record_id, later.year, later.month) == "nothing to do"
        assert not Submission.objects.exists()

    def it_skips_a_run_with_no_sessions_and_a_run_in_another_month(bucket):
        day = _future_month()
        offering = _published(day)
        empty = ClassOfferingFactory(class_record=offering.class_record, title="Make a Cup!", slug="make-a-cup-empty")
        later = ClassOfferingFactory(class_record=offering.class_record, title="Make a Cup!", slug="make-a-cup-later")
        next_month = (day.replace(day=1) + datetime.timedelta(days=40)).replace(day=10)
        ClassSessionFactory(class_offering=later, starts_at=_at(next_month, 18), ends_at=_at(next_month, 20))
        ClassOffering.objects.filter(pk__in=[empty.pk, later.pk]).update(status=ClassOffering.Status.PUBLISHED)
        post = class_posts.class_post(offering.class_record, day.year, day.month)
        assert post is not None and [run.days for run in post.runs] == [(day,)]

    def it_files_nothing_when_the_class_has_no_instructor(bucket):
        day = _future_month()
        offering = _published(day)
        offering.instructor_rows.all().delete()
        ClassOffering.objects.filter(pk=offering.pk).update(instructor=None)
        outcome = class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert outcome == "no instructor to file it under" and not Submission.objects.exists()

    def it_files_under_the_first_listed_instructor_whatever_the_payee_column_holds(bucket):
        # #780: the roster names who the post is filed under; the payee column is never read.
        day = _future_month()
        first, second = InstructorFactory(), InstructorFactory()
        offering = _published(day, instructor=first, instructors=[first, second])
        ClassOffering.objects.filter(pk=offering.pk).update(instructor=None)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        assert Submission.objects.get().submitted_by == first

    def it_does_not_boost_a_full_class_and_clears_the_boost_when_one_fills(bucket):
        day = _future_month()
        offering = _published(day)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        assert Submission.objects.get().boost_budget_cents
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=0)
        outcome = class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert outcome == "updated, boost cleared (full)" and not Submission.objects.get().boost_budget_cents
        Submission.objects.all().delete()
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "filed"
        assert not Submission.objects.get().boost_budget_cents


@pytest.mark.django_db
def describe_the_catalog_edge_cases():
    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def it_has_nothing_to_do_for_an_empty_month_and_leaves_out_next_months_classes(bucket):
        month = _month()
        _publish((month + datetime.timedelta(days=40)).replace(day=3), "Sushi Set")
        assert class_posts.catalog_entries(month.year, month.month) == []
        assert class_posts.file_catalog(month.year, month.month) == "nothing to do"

    def it_lists_a_run_that_runs_into_the_month_while_its_sign_up_is_still_open():
        # Morlock 2026-12-23, "put beadmaking in": the Dec 27 + Jan 3 Beadmaking run belongs in January's email
        # too. A run already under way (its sign up closed) never shows in a later month, where it can't be booked.
        month = _month()
        before = month - datetime.timedelta(days=4)
        straddles = _publish(before, "Glass Beadmaking")
        ClassSessionFactory(
            class_offering=straddles, starts_at=_at(month.replace(day=3), 18), ends_at=_at(month.replace(day=3), 20)
        )
        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        under_way = _publish(yesterday, "Make a Lil Guy!")
        ClassSessionFactory(
            class_offering=under_way, starts_at=_at(month.replace(day=8), 18), ends_at=_at(month.replace(day=8), 20)
        )

        assert [post.title for post, _g, _l in class_posts.catalog_entries(month.year, month.month)] == [
            "Glass Beadmaking"
        ]
        assert [post.title for post, _g, _l in class_posts.catalog_entries(before.year, before.month)] == [
            "Glass Beadmaking"
        ]

    def it_drops_a_page_when_a_class_leaves(bucket):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        _publish(month.replace(day=9), "Sushi Set")
        third = _publish(month.replace(day=12), "Welding 101")
        class_posts.file_catalog(month.year, month.month)
        ClassOffering.objects.filter(pk=third.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_catalog(month.year, month.month) == "updated"
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        assert [a.original_name for a in catalog.assets.order_by("position")] == ["book.png", "page-1.png"]

    def it_files_no_catalog_when_no_class_has_an_instructor(bucket):
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        offering.instructor_rows.all().delete()
        ClassOffering.objects.filter(pk=offering.pk).update(instructor=None)
        assert class_posts.file_catalog(month.year, month.month) == "no member to file it under"

    def it_files_the_catalog_under_the_first_listed_instructor_whatever_the_payee_column_holds(bucket):
        # #780: the roster names who the catalog is filed under; the payee column is never read.
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        first, second = InstructorFactory(), InstructorFactory()
        offering.set_instructors([first, second])
        ClassOffering.objects.filter(pk=offering.pk).update(instructor=None)
        assert class_posts.file_catalog(month.year, month.month) == "filed"
        assert Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG).submitted_by == first


@pytest.mark.django_db
def describe_which_run_leads():
    """The post and the catalog are filed under a public run: a private run of the same class is someone's
    booked lesson and never stands for the class (review on #1486)."""

    def _month_day() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)

    def it_files_the_class_post_under_the_public_run_not_a_private_one(bucket):
        day = _month_day()
        public = _published(day, slug="make-a-cup-public")
        # Runs list newest first, so the private run, added later, is the one a bare .first() picks.
        private = ClassOfferingFactory(class_record=public.class_record, title="Make a Cup!", slug="make-a-cup-private")
        ClassSessionFactory(class_offering=private, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=private.pk).update(status=ClassOffering.Status.PUBLISHED, is_private=True)
        assert class_posts.file_class_post(public.class_record_id, day.year, day.month) == "filed"
        assert Submission.objects.get().class_offering_id == public.pk
        [(_post, _guild, lead)] = class_posts.catalog_entries(day.year, day.month)
        assert lead.pk == public.pk


@pytest.mark.django_db
def describe_catalog_queries():
    """Building the catalog costs the same few queries per class however its guilds and photo are set up
    (review on #1486: square photo, category, guild and other listings were each fetched per class)."""

    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _class(day: datetime.date, n: int) -> None:
        from classes.factories import CategoryFactory, ClassImageFactory
        from tests.membership.factories import GuildFactory

        offering = ClassOfferingFactory(
            title=f"Quillmere {n}", slug=f"quillmere-{n}", category=CategoryFactory(guild=GuildFactory())
        )
        offering.also_listed_under.add(CategoryFactory(guild=GuildFactory()), CategoryFactory(guild=GuildFactory()))
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        record = offering.class_record
        record.square_photo = ClassImageFactory(class_offering=offering)
        record.square_crop_x = record.square_crop_y = 0
        record.square_crop_size = 2
        record.save()

    def it_costs_a_fixed_number_of_queries_per_class():
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        month = _month()
        for n in range(2):
            _class(month.replace(day=5 + n), n)
        with CaptureQueriesContext(connection) as two:
            assert len(class_posts.catalog_entries(month.year, month.month)) == 2
        for n in range(2, 6):
            _class(month.replace(day=5 + n), n)
        with CaptureQueriesContext(connection) as six:
            assert len(class_posts.catalog_entries(month.year, month.month)) == 6
        per_class = (len(six) - len(two)) / 4
        # Its runs, their sessions, instructors, other listings and those listings' guilds, price options, the
        # seat count and the registration cutoff: eight, however many guilds a class is listed under. It was twelve.
        assert per_class <= 8, f"{per_class} queries per class"


@pytest.mark.django_db
def describe_post_title():
    """Dates an instructor typed into a class name never reach the post (#1551, AC5); numbers that are not
    the class's own dates always do."""

    JAN = [D(2027, 1, 1), D(2027, 1, 8), D(2027, 1, 15)]

    def it_drops_the_tickets_titles_when_they_are_the_classs_own_dates():
        assert (
            class_posts.post_title("Blacksmithing 101 with Glen 1-1, 1-8, 1-15", JAN) == "Blacksmithing 101 with Glen"
        )
        feb = [D(2027, 2, 6), D(2027, 2, 13), D(2027, 2, 20)]
        assert class_posts.post_title("Glimmer Forge 2-6,2-13, 2-20", feb) == "Glimmer Forge"
        march = [D(2027, 3, 2), D(2027, 3, 4), D(2027, 3, 9), D(2027, 3, 11)]
        assert class_posts.post_title("Quillon Smithing 3-2, 3-4, 3-9, 3-11", march) == "Quillon Smithing"
        assert class_posts.post_title("Quillon Smithing 3-2, 3-4", march) == "Quillon Smithing"

    def it_drops_slash_dates_and_a_lone_date_that_are_the_classs_own():
        assert class_posts.post_title("Glimmer Glass - 6/5/26", [D(2026, 6, 5)]) == "Glimmer Glass"
        assert class_posts.post_title("Glimmer Wheel: 1-9", [D(2031, 1, 9)]) == "Glimmer Wheel"

    def it_keeps_number_pairs_that_are_not_all_its_dates():
        survivors = [
            "Kids Wheel Ages 8-12, 13-15",
            "Youth Clay 6-9 & 10-12",
            "Glass 5-8 and 9-12",
            "Kids Glimmer Wheel Ages 8-12",
            "3D Glimmer Printing 101",
            "Glimmer Molds 2-Part",
            "1-8, 1-15",
        ]
        for title in survivors:
            assert class_posts.post_title(title, JAN + [D(2027, 8, 12)]) == title, title
        # Some of its dates are not enough: every trailing one has to be the class's.
        assert class_posts.post_title("Glimmer Forge 1-1, 1-8, 1-22", JAN) == "Glimmer Forge 1-1, 1-8, 1-22"
        assert class_posts.post_title("Blacksmithing 101 with Glen 1-1, 1-8, 1-15", []) == (
            "Blacksmithing 101 with Glen 1-1, 1-8, 1-15"
        )

    def it_files_the_post_slides_and_caption_under_the_clean_title(bucket):
        day = (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)
        offering = _published(day)
        ClassOffering.objects.filter(pk=offering.pk).update(title=f"Glimmer Forge {day.month}-{day.day}")
        post = class_posts.class_post(offering.class_record, day.year, day.month)
        assert post is not None and post.title == "Glimmer Forge" and post.slides().title == "Glimmer Forge"
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        filed = Submission.objects.get()
        assert filed.caption.startswith("Glimmer Forge\n") and f"{day.month}-{day.day}" not in filed.caption
        assert [a.original_name for a in filed.assets.order_by("position")] == [
            "glimmer-forge.png",
            "glimmer-forge-2.png",
        ]


@pytest.mark.django_db
def describe_a_cover_that_does_not_fit():
    """A catalog cover is never drawn with text over text; the post carries the reason instead (#1551, AC7)."""

    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def it_files_a_new_catalog_with_its_pages_only_and_the_reason(bucket):
        month = _month()
        _publish(month.replace(day=5), "Glimmerwick " * 30)
        assert class_posts.file_catalog(month.year, month.month) == "filed"
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        assert "too long for its line" in catalog.render_error
        assert [a.original_name for a in catalog.assets.order_by("position")] == ["page-1.png"]

    def it_keeps_an_existing_catalogs_slides_then_clears_the_reason_once_it_fits(bucket):
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        sizes = dict(bucket.sizes)
        ClassOffering.objects.filter(pk=offering.pk).update(title="Glimmerwick " * 30)
        assert class_posts.file_catalog(month.year, month.month) == "cover does not fit"
        catalog.refresh_from_db()
        assert catalog.render_error and bucket.sizes == sizes
        ClassOffering.objects.filter(pk=offering.pk).update(title="Make a Cup!")
        assert class_posts.file_catalog(month.year, month.month) == "updated"
        catalog.refresh_from_db()
        assert catalog.render_error == ""

    def it_cannot_be_scheduled_until_it_draws(bucket):
        from social.models import SubmissionStatusError
        from tests.membership.factories import MemberFactory

        month = _month()
        _publish(month.replace(day=5), "Glimmerwick " * 30)
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        with pytest.raises(SubmissionStatusError, match="didn't draw"):
            catalog.schedule(timezone.localdate() + datetime.timedelta(days=3), by=MemberFactory())
        catalog.refresh_from_db()
        assert catalog.status == Submission.Status.INBOX


@pytest.mark.django_db
def describe_a_post_being_published():
    """A redraw never touches the files of a post the auto poster is sending to Instagram (#1545, #1553)."""

    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def _publishing(post: Submission) -> None:
        Submission.objects.filter(pk=post.pk).update(
            status=Submission.Status.SCHEDULED,
            scheduled_for=timezone.localdate(),
            publish_status=Submission.PublishStatus.PUBLISHING,
            publish_claimed_at=timezone.now(),
        )

    def it_leaves_a_catalog_alone_while_it_publishes_even_as_its_classes_change(bucket):
        month = _month()
        first = _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        _publishing(catalog)
        files = list(catalog.assets.order_by("position").values_list("pk", "key", "size_bytes"))
        puts = dict(bucket.sizes)
        _publish(month.replace(day=9), "Sushi Set")
        _publish(month.replace(day=12), "Welding 101")
        assert class_posts.file_catalog(month.year, month.month) == "publishing, left alone"
        ClassOffering.objects.filter(pk=first.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_catalog(month.year, month.month) == "publishing, left alone"
        catalog.refresh_from_db()
        assert list(catalog.assets.order_by("position").values_list("pk", "key", "size_bytes")) == files
        assert bucket.sizes == puts and catalog.deleted_at is None

    def it_does_not_take_down_a_catalog_whose_month_emptied_while_it_publishes(bucket):
        month = _month()
        only = _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        _publishing(catalog)
        ClassOffering.objects.filter(pk=only.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_catalog(month.year, month.month) == "publishing, left alone"
        catalog.refresh_from_db()
        assert catalog.deleted_at is None and catalog.assets.count() == 2

    def it_leaves_a_class_post_alone_while_it_publishes(bucket):
        day = _month().replace(day=10)
        offering = _publish(day, "Make a Cup!")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        _publishing(post)
        caption, puts = post.caption, dict(bucket.sizes)
        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "publishing, left alone"
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "publishing, left alone"
        post.refresh_from_db()
        assert (post.caption, post.deleted_at, bucket.sizes) == (caption, None, puts)


@pytest.mark.django_db
def describe_a_post_published_while_it_redraws():
    """The auto poster can claim and finish a post in the seconds its slides take to render. The redraw then
    leaves it posted, and it is never published twice (#1553)."""

    PERMALINK = "https://www.instagram.com/p/Glimmerquay/"

    def _month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)

    def _publish(day: datetime.date, title: str) -> ClassOffering:
        offering = ClassOfferingFactory(title=title, price_cents=6000)
        ClassSessionFactory(class_offering=offering, starts_at=_at(day, 18), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        return offering

    def _scheduled_today(post: Submission) -> None:
        Submission.objects.filter(pk=post.pk).update(
            status=Submission.Status.SCHEDULED, scheduled_for=timezone.localdate()
        )

    def _published_mid_render(monkeypatch, post: Submission) -> None:
        real = class_posts._png

        def render_then_publish(image: Any) -> bytes:
            Submission.objects.filter(pk=post.pk).update(
                status=Submission.Status.POSTED,
                publish_status=Submission.PublishStatus.PUBLISHED,
                posted_at=timezone.now(),
                instagram_url=PERMALINK,
            )
            return real(image)

        monkeypatch.setattr(class_posts, "_png", render_then_publish)

    def _still_posted(post: Submission) -> None:
        post.refresh_from_db()
        assert (post.status, post.publish_status, post.instagram_url) == (
            Submission.Status.POSTED,
            Submission.PublishStatus.PUBLISHED,
            PERMALINK,
        )
        assert post.deleted_at is None
        assert not Submission.objects.awaiting_publish(timezone.localdate()).filter(pk=post.pk).exists()

    def it_leaves_a_class_post_posted(bucket, monkeypatch):
        day = _month().replace(day=10)
        offering = _publish(day, "Make a Cup!")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        _scheduled_today(post)
        _published_mid_render(monkeypatch, post)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "posted already"
        _still_posted(post)

    def it_leaves_a_post_unscheduled_mid_render_for_the_next_refresh(bucket, monkeypatch):
        day = _month().replace(day=10)
        offering = _publish(day, "Make a Cup!")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        _scheduled_today(post)
        caption = Submission.objects.get(pk=post.pk).caption
        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)
        real = class_posts._png

        def render_then_unschedule(image: Any) -> bytes:
            Submission.objects.filter(pk=post.pk).update(status=Submission.Status.INBOX, scheduled_for=None)
            return real(image)

        monkeypatch.setattr(class_posts, "_png", render_then_unschedule)
        outcome = class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert outcome == "changed since, left for the next refresh"
        post.refresh_from_db()
        assert (post.status, post.caption) == (Submission.Status.INBOX, caption)
        monkeypatch.setattr(class_posts, "_png", real)
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        post.refresh_from_db()
        assert "$99" in post.caption

    def it_leaves_a_catalog_posted(bucket, monkeypatch):
        month = _month()
        _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        _scheduled_today(catalog)
        _published_mid_render(monkeypatch, catalog)
        assert class_posts.file_catalog(month.year, month.month) == "posted already"
        _still_posted(catalog)

    def it_leaves_a_catalog_posted_when_its_cover_no_longer_fits(bucket, monkeypatch):
        month = _month()
        offering = _publish(month.replace(day=5), "Make a Cup!")
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        _scheduled_today(catalog)
        ClassOffering.objects.filter(pk=offering.pk).update(title="Glimmerwick " * 30)
        _published_mid_render(monkeypatch, catalog)
        assert class_posts.file_catalog(month.year, month.month) == "posted already"
        _still_posted(catalog)
        catalog.refresh_from_db()
        assert catalog.render_error == ""


def describe_house_style():
    """No en or em dash in anything a post says (QC, 2026-12-11: post #20's slides read "10 AM – 12 PM")."""

    @pytest.mark.parametrize(
        "runs",
        [
            [Run((D(2026, 12, 16),), "")],
            [Run((D(2026, 12, 12),), ""), Run((D(2026, 12, 19),), "")],
            [Run((D(2026, 12, 5), D(2026, 12, 6)), ""), Run((D(2026, 12, 19), D(2026, 12, 20)), "")],
            [Run((D(2026, 12, 13), D(2026, 12, 20)), "")],
            [
                Run((D(2026, 12, 3), D(2026, 12, 5), D(2026, 12, 8)), ""),
                Run((D(2026, 12, 10), D(2026, 12, 12), D(2026, 12, 15)), ""),
            ],
        ],
    )
    def it_writes_no_dash_in_a_dates_line_a_back_or_a_caption(runs: list[Run]):
        day = runs[0].days[0]
        timed = [Run(run.days, time_range(_at(day, 10), _at(day, 12))) for run in runs]
        label, lines = note_dates(timed)
        words = [when_line(timed), label, *lines, caption("Make Two Mugs", "Throw.", when_line(timed), "Erin", "$95")]
        assert not [w for w in words if "\u2013" in w or "\u2014" in w]

    def it_writes_a_time_range_with_to():
        day = D(2030, 1, 16)
        assert time_range(_at(day, 10), _at(day, 12)) == "10 AM to 12 PM"


LISTED = (
    "<p>Learn to stitch. No prior experience required.</p><p>You’ll learn:</p>"
    "<ul><li>A set of foundational stitches</li><li>Starting and ending your stitches</li></ul>"
    "<p><strong>What's Included:</strong></p><ul><li>3-hour instructed session</li><li>Project samples</li></ul>"
    "<p>Wear cotton.</p>"
)


def describe_lists_in_a_description():
    """QC, 2026-12-11: a class's bullet lists ran together into one sentence ("You'll learn: A set of
    foundational stitches Starting and ending your stitches Shortcuts ..."), in captions and on the back."""

    def it_keeps_each_list_item_on_its_own_line():
        assert listed_text(LISTED) == (
            "Learn to stitch. No prior experience required. You’ll learn:\n"
            "• A set of foundational stitches\n• Starting and ending your stitches\n"
            "What's Included:\n• 3-hour instructed session\n• Project samples\nWear cotton."
        )

    def it_reads_a_markdown_list_the_same_way():
        assert listed_text("Bring:\n- an apron\n* old shoes") == "Bring:\n• an apron\n• old shoes"

    def it_puts_the_lists_in_the_caption_line_by_line():
        text = caption("Stitch", listed_text(LISTED), "Sat Dec 19 · 10 AM to 1 PM", "Lu", "$85")
        assert "You’ll learn:\n• A set of foundational stitches\n• Starting and ending" in text

    def it_leaves_the_lists_and_their_lead_ins_off_the_note():
        assert note_text(listed_text(LISTED)) == "Learn to stitch. No prior experience required. Wear cotton."

    def it_cuts_a_long_caption_between_lines_and_keeps_the_breaks():
        about = listed_text(LISTED)
        text = caption("Stitch", about, "Sat", "Lu", "$85")
        assert about in text
        cut = class_posts.caption("Stitch", about + "\n" + "Long words here. " * 200, "Sat", "Lu", "$85")
        assert len(cut) <= class_posts.CAPTION_LIMIT
        assert "\n• Project samples\n" in cut


def describe_instructor_names():
    """QC, 2026-12-11: "Jacqueline Sowell  · $185", a name saved with a trailing space."""

    def it_trims_and_closes_up_the_spaces_in_a_name():
        assert person(" Jacqueline  Sowell ") == "Jacqueline Sowell"

    def it_still_capitalises_a_name_typed_in_lowercase():
        assert person("dylan ") == "Dylan"

    def it_cuts_inside_a_line_when_only_part_of_it_fits():
        assert class_posts._cut("Short.\nOne. Two. " + "Three is long. " * 40, 20) == "Short.\nOne. Two."

    def it_drops_a_line_whose_first_sentence_alone_does_not_fit():
        assert class_posts._cut("Short.\n" + "x" * 50 + ".", 20) == "Short."


@pytest.mark.django_db
def describe_tagging_the_instructor():
    """Morlock, 2026-12-16: "make sure to tag the person if you have them." Every automated post was filed with
    no tags at all; the handle comes from the instructor's own contacts, and a missing one is never guessed."""

    def _future_month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)

    def _instagram(member: Any, value: str, label: str = "Instagram") -> None:
        from membership.models import MemberContact

        MemberContact.objects.create(member=member, label=label, value=value, kind=MemberContact.Kind.SOCIAL)

    def it_tags_the_instructor_s_instagram(bucket):
        day = _future_month()
        offering = _published(day)
        _instagram(offering.instructor_list[0], "@anjali.makes")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert Submission.objects.get().instagram_handles == ["anjali.makes"]

    def it_tags_nobody_without_a_class():
        assert class_posts.instructor_handles(None) == []

    def it_tags_nobody_when_the_instructor_has_no_instagram(bucket):
        day = _future_month()
        offering = _published(day)
        _instagram(offering.instructor_list[0], "@anjali.makes", label="TikTok")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert Submission.objects.get().instagram_handles == []

    def it_tags_every_instructor_once(bucket):
        day = _future_month()
        offering = _published(day)
        second = InstructorFactory()
        offering.set_instructors([offering.instructor_list[0], second])
        offering = ClassOffering.objects.get(pk=offering.pk)
        _instagram(offering.instructor_list[0], "@anjali.makes")
        _instagram(offering.instructor_list[0], "https://www.instagram.com/anjali.makes/", label="Website")
        _instagram(second, "IG @glenforges", label="Social")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        assert Submission.objects.get().instagram_handles == ["anjali.makes", "glenforges"]

    def it_adds_a_handle_on_redraw_and_keeps_the_team_s_own_tags(bucket):
        day = _future_month()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        Submission.objects.update(instagram_handles=["pastlivesmakerspace"])
        _instagram(offering.instructor_list[0], "@anjali.makes")
        assert class_posts.file_class_post(offering.class_record_id, day.year, day.month) == "updated"
        assert Submission.objects.get().instagram_handles == ["pastlivesmakerspace", "anjali.makes"]


@pytest.mark.django_db
def describe_the_caption_naming_the_instructor():
    """Morlock, 2026-12-17: "in the copy of each post, always include the ig handle of instructors" and "make sure
    this doesn't happen again". The caption names each instructor with their @handle; a class post whose instructor
    has no handle on file waits in the Inbox and cannot be scheduled, so it never reaches Instagram without one."""

    def _future_month() -> datetime.date:
        return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)

    def _instagram(member: Any, value: str) -> None:
        from membership.models import MemberContact

        MemberContact.objects.create(member=member, label="Instagram", value=value, kind=MemberContact.Kind.SOCIAL)

    def _day() -> datetime.date:
        return timezone.localdate() + datetime.timedelta(days=3)

    def it_names_the_instructor_with_their_handle_in_the_caption(bucket):
        day = _future_month()
        offering = _published(day)
        teacher = offering.instructor_list[0]
        _instagram(teacher, "@anjali.makes")

        class_posts.file_class_post(offering.class_record_id, day.year, day.month)

        assert f"Taught by {teacher.public_name} (@anjali.makes) · $60" in Submission.objects.get().caption

    def it_names_every_instructor_with_their_own_handle(bucket):
        day = _future_month()
        offering = _published(day)
        second = InstructorFactory()
        offering.set_instructors([offering.instructor_list[0], second])
        offering = ClassOffering.objects.get(pk=offering.pk)
        first = offering.instructor_list[0]
        _instagram(first, "@anjali.makes")
        _instagram(second, "IG @glenforges")

        class_posts.file_class_post(offering.class_record_id, day.year, day.month)

        caption = Submission.objects.get().caption
        assert f"Taught by {first.public_name} (@anjali.makes) & {second.public_name} (@glenforges)" in caption

    def it_refuses_to_schedule_a_class_post_whose_instructor_has_no_handle(bucket):
        day = _future_month()
        offering = _published(day)
        teacher = offering.instructor_list[0]
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        assert "@" not in post.caption

        with pytest.raises(SubmissionStatusError, match=teacher.public_name):
            post.schedule(_day(), by=MemberFactory())

        post.refresh_from_db()
        assert post.status == Submission.Status.INBOX

    def it_schedules_once_the_handle_is_on_file_and_the_post_refreshed(bucket):
        day = _future_month()
        offering = _published(day)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        _instagram(offering.instructor_list[0], "@anjali.makes")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()

        post.schedule(_day(), by=MemberFactory())

        assert post.status == Submission.Status.SCHEDULED

    def it_refuses_when_the_handle_was_taken_out_of_the_caption(bucket):
        day = _future_month()
        offering = _published(day)
        _instagram(offering.instructor_list[0], "@anjali.makes")
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get()
        Submission.objects.filter(pk=post.pk).update(caption=post.caption.replace(" (@anjali.makes)", ""))
        post.refresh_from_db()

        with pytest.raises(SubmissionStatusError, match="@anjali.makes"):
            post.schedule(_day(), by=MemberFactory())
