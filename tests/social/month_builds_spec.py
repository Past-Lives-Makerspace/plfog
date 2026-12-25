"""social.month_builds: a month's newsletter and catalog are built when the team asks, and say when they go stale (#1865)."""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering
from membership.models import AdminCapability, Member
from social import class_posts, month_builds, newsletter
from social.models import MonthBuild, Newsletter, Submission
from social.render.catalog import CoverDoesNotFit
from social.tasks import build_month
from tests.membership.factories import GuildFactory, MemberFactory
from tests.social.conftest import signed_in
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

Kind = MonthBuild.Kind
S = Submission.Status
TZ = timezone.get_current_timezone()
BOTH = pytest.mark.parametrize("kind", [Kind.NEWSLETTER, Kind.CATALOG])


@pytest.fixture
def month() -> datetime.date:
    return (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=1)


@pytest.fixture
def drawn(monkeypatch) -> list[tuple[str, int, int]]:
    """Every month drawn, by kind; the drawing itself is specced in newsletter_spec and class_posts_spec."""
    calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(newsletter, "build", lambda y, m: calls.append(("newsletter", y, m)) or "built")
    monkeypatch.setattr(class_posts, "file_catalog", lambda y, m: calls.append(("catalog", y, m)) or "updated")
    return calls


@pytest.fixture
def queued(settings) -> Any:
    """The database queue, as production runs it: a task waits in its table instead of running at once."""
    from django_tasks_db.models import DBTaskResult

    settings.TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
    return DBTaskResult.objects.filter(task_path=build_month.module_path)


@pytest.fixture
def manager() -> Member:
    member: Member = MemberFactory(full_legal_name="Fenwick Sallowmere")
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def _publish(day: datetime.date, title: str = "Glimmerwick Torchcraft", **fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(title=title, price_cents=6000, **fields)
    start = datetime.datetime.combine(day, datetime.time(18), tzinfo=TZ)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _print(month: datetime.date, kind: str) -> str:
    return month_builds.MonthClasses(month).fingerprint(kind)


def _catalog(month: datetime.date, **fields: Any) -> Submission:
    return make_post(plan_kind=Submission.PlanKind.CATALOG, plan_month=month, **fields)


def _letter(month: datetime.date, **fields: Any) -> Newsletter:
    return Newsletter.objects.create(month=month, html="<html>v1</html>", class_count=1, **fields)


def _building(kind: str, month: datetime.date, ago: datetime.timedelta = datetime.timedelta()) -> MonthBuild:
    return MonthBuild.objects.create(kind=kind, month=month, requested_at=timezone.now() - ago)


def _tab(client: Any, month: datetime.date) -> str:
    return client.get(f"{reverse('social:newsletter')}?month={month:%Y-%m}").content.decode()


def _build_url(kind: str, month: datetime.date) -> str:
    return reverse("social:build_month", args=[kind, month.year, month.month])


def describe_what_a_months_classes_say():
    def it_reads_the_classes_the_catalog_lists_in_its_order(month):
        _publish(month.replace(day=9), "Pebblecrest Glazing")
        _publish(month.replace(day=5), "Lanternfold Wheel")
        _publish((month + datetime.timedelta(days=40)).replace(day=1), "Cindermoss Enamel")
        _publish(month - datetime.timedelta(days=1), "Hollowfen Felting")
        listed = [post.title for post, _guild, _lead in class_posts.catalog_entries(month.year, month.month)]
        assert [post.title for post in month_builds.MonthClasses(month).posts] == listed
        assert listed == ["Lanternfold Wheel", "Pebblecrest Glazing"]

    @BOTH
    @pytest.mark.parametrize(
        "change",
        [
            {"title": "Pebblecrest Glazing"},
            {"price_cents": 7500},
            {"image": "classes/another.jpg"},
            {"status": ClassOffering.Status.CANCELLED},
            {"is_private": True},
        ],
    )
    def it_changes_when_something_both_print_changes(month, kind, change):
        offering = _publish(month.replace(day=5))
        before = _print(month, kind)
        assert _print(month, kind) == before
        ClassOffering.objects.filter(pk=offering.pk).update(**change)
        assert _print(month, kind) != before

    @BOTH
    def it_changes_when_a_date_an_instructor_or_the_guild_changes(month, kind):
        offering = _publish(month.replace(day=5))
        seen = [_print(month, kind)]
        session = offering.sessions.get()
        session.starts_at += datetime.timedelta(days=1)
        session.ends_at += datetime.timedelta(days=1)
        session.save()
        seen.append(_print(month, kind))
        offering.set_instructors([MemberFactory(preferred_name="Thistlewick")])
        seen.append(_print(month, kind))
        offering.category.guild = GuildFactory(name="Quillmarsh Guild")
        offering.category.save()
        seen.append(_print(month, kind))
        assert len(set(seen)) == 4

    def it_counts_what_only_the_newsletter_prints_for_the_newsletter_alone(month):
        offering = _publish(month.replace(day=5), capacity=2)
        letter, catalog = _print(month, Kind.NEWSLETTER), _print(month, Kind.CATALOG)
        ClassOffering.objects.filter(pk=offering.pk).update(description="<p>Bend copper into a leaf.</p>")
        described = _print(month, Kind.NEWSLETTER)
        RegistrationFactory(class_offering=offering)
        one_left = _print(month, Kind.NEWSLETTER)
        any_time = ClassOfferingFactory(
            title="Boro Basics", scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE, price_cents=12000
        )
        ClassOffering.objects.filter(pk=any_time.pk).update(status=ClassOffering.Status.PUBLISHED)
        assert len({letter, described, one_left, _print(month, Kind.NEWSLETTER)}) == 4
        assert _print(month, Kind.CATALOG) == catalog

    def it_reads_each_added_class_in_no_more_than_one_query(month):
        # One count of its open seats; the rest is fetched for the month at once.
        def _queries() -> int:
            with CaptureQueriesContext(connection) as seen:
                _print(month, Kind.CATALOG)
            return len(seen.captured_queries)

        _publish(month.replace(day=5), "Lanternfold Wheel")
        one = _queries()
        for number in range(4):
            _publish(month.replace(day=6 + number), f"Pebblecrest Glazing {'ABCD'[number]}")
        assert _queries() <= one + 4


def describe_building():
    @BOTH
    def it_draws_that_month_and_keeps_when_and_what_from(month, kind, drawn):
        _publish(month.replace(day=5))
        build_month.call(kind, month.year, month.month)
        record = MonthBuild.objects.get(kind=kind, month=month)
        assert drawn == [(kind, month.year, month.month)]
        assert record.built_at is not None and record.error == ""
        assert record.fingerprint == _print(month, kind)

    def it_shows_a_class_saved_while_it_draws_as_changed_since(month, monkeypatch):
        def draw(year: int, number: int) -> str:
            _publish(month.replace(day=8), "Pebblecrest Glazing")
            return "built"

        _publish(month.replace(day=5))
        monkeypatch.setattr(newsletter, "build", draw)
        month_builds.build(Kind.NEWSLETTER, month.year, month.month)
        status = month_builds.newsletter_status(_letter(month), month_builds.MonthClasses(month))
        assert status.changed

    @pytest.mark.parametrize(
        ("error", "shown"),
        [
            (CoverDoesNotFit("Shorten the longest class names."), "Shorten the longest class names."),
            (OSError("bucket secret detail"), "Something went wrong while drawing it (OSError)."),
        ],
    )
    def it_keeps_why_it_broke_and_still_fails(month, monkeypatch, error, shown):
        def broken(year: int, number: int) -> str:
            raise error

        monkeypatch.setattr(newsletter, "build", broken)
        with pytest.raises(type(error)):
            build_month.call(Kind.NEWSLETTER, month.year, month.month)
        record = MonthBuild.objects.get(kind=Kind.NEWSLETTER, month=month)
        assert record.error.startswith(shown) and "secret" not in record.error
        assert record.built_at is None and record.finished_at is not None

    def it_does_not_count_a_refused_catalog_as_built(month, monkeypatch):
        monkeypatch.setattr(class_posts, "file_catalog", lambda y, m: "publishing, left alone")
        month_builds.build(Kind.CATALOG, month.year, month.month)
        record = MonthBuild.objects.get(kind=Kind.CATALOG, month=month)
        assert record.built_at is None and "being posted" in record.error

    def it_clears_an_old_error_once_it_draws(month, drawn):
        MonthBuild.objects.create(kind=Kind.CATALOG, month=month, error="It broke.")
        month_builds.build(Kind.CATALOG, month.year, month.month)
        assert MonthBuild.objects.get(kind=Kind.CATALOG).error == ""


def describe_asking_for_a_build():
    def it_names_the_build_in_words(month):
        assert str(MonthBuild(kind=Kind.CATALOG, month=month)) == f"{month:%B %Y} catalog build"

    def it_queues_one_and_no_second_while_it_builds(month, queued):
        assert MonthBuild.request(Kind.CATALOG, month) is True
        assert MonthBuild.request(Kind.CATALOG, month) is False
        assert MonthBuild.request(Kind.NEWSLETTER, month) is True
        assert sorted(row.args_kwargs["args"] for row in queued) == [
            ["catalog", month.year, month.month],
            ["newsletter", month.year, month.month],
        ]

    def it_can_be_asked_again_once_the_last_one_is_lost_or_done(month, queued):
        build = _building(Kind.CATALOG, month, ago=datetime.timedelta(hours=2))
        assert build.is_lost and not build.is_building
        assert MonthBuild.request(Kind.CATALOG, month) is True
        build.refresh_from_db()
        assert build.is_building
        build.finish(fingerprint="x")
        assert not build.is_unfinished
        assert MonthBuild.request(Kind.CATALOG, month) is True


def describe_the_newsletter_tab():
    @BOTH
    def it_queues_a_build_from_the_button_and_shows_it_building(manager, month, queued, kind):
        _publish(month.replace(day=5))
        client = signed_in(manager)
        assert f'data-social-build="{kind}"' in _tab(client, month)

        response = client.post(_build_url(kind, month))

        assert response.url == f"{reverse('social:newsletter')}?month={month:%Y-%m}"
        assert "It takes a minute or two" in str(list(get_messages(response.wsgi_request))[0])
        page = _tab(client, month)
        assert queued.count() == 1 and "data-social-build-poll" in page and "Building now" in page
        again = client.post(_build_url(kind, month))
        assert "already being built" in str(list(get_messages(again.wsgi_request))[-1]) and queued.count() == 1

    def it_is_the_teams_alone(month, queued):
        client = signed_in(MemberFactory())
        assert client.post(_build_url(Kind.CATALOG, month)).status_code in (302, 403)
        assert client.get(reverse("social:build_progress", args=[2027, 1])).status_code in (302, 403)
        assert queued.count() == 0

    def it_404s_for_another_kind_or_no_such_month(manager, month):
        client = signed_in(manager)
        assert client.post(_build_url("poster", month)).status_code == 404
        assert client.post(reverse("social:build_month", args=["catalog", 2027, 13])).status_code == 404

    def it_reloads_the_page_only_once_nothing_is_building(manager, month):
        client = signed_in(manager)
        url = reverse("social:build_progress", args=[month.year, month.month])
        build = _building(Kind.CATALOG, month)
        waiting = client.get(url)
        assert waiting.status_code == 204 and "HX-Refresh" not in waiting
        build.finish(fingerprint="x")
        assert client.get(url)["HX-Refresh"] == "true"

    def it_says_when_classes_changed_and_warns_before_the_send(manager, month, drawn):
        offering = _publish(month.replace(day=5))
        letter = _letter(month)
        letter.tested_hash = letter.html_hash
        letter.save()
        _catalog(month)
        for kind in Kind.values:
            build_month.call(kind, month.year, month.month)
        client = signed_in(manager)
        page = _tab(client, month)
        assert page.count("Last built") == 2 and "data-social-build-changed" not in page
        assert "confirm('Send the" in page

        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)

        page = _tab(client, month)
        assert page.count("data-social-build-changed") == 2
        assert "confirm('Classes have changed since this was built. Send the" in page

    def it_shows_why_a_build_failed_and_one_that_never_finished(manager, month):
        _publish(month.replace(day=5))
        MonthBuild.objects.create(kind=Kind.NEWSLETTER, month=month, error="Shorten the longest class names.")
        _building(Kind.CATALOG, month, ago=datetime.timedelta(hours=2))
        page = _tab(signed_in(manager), month)
        assert "The last build failed. Shorten the longest class names." in page
        assert "never finished. Try again." in page

    def it_cannot_vouch_for_one_built_before_builds_were_recorded(manager, month):
        _letter(month, built_at=timezone.now())
        _catalog(month)
        page = _tab(signed_in(manager), month)
        assert page.count("data-social-build-undated") == 2
        assert "Last built" in page and "Built before this page kept the date." in page

    def it_offers_nothing_to_build_in_an_empty_month(manager, month):
        page = _tab(signed_in(manager), month)
        assert page.count(f"No classes in {month:%B} yet.") == 2 and "data-social-build=" not in page

    def it_offers_no_build_once_sent_and_posted(manager, month):
        _publish(month.replace(day=5))
        _letter(month, status=Newsletter.Status.SENT, sent_at=timezone.now())
        _catalog(month, status=S.POSTED, posted_at=timezone.now())
        page = _tab(signed_in(manager), month)
        assert "data-social-catalog-posted" in page and "data-social-build=" not in page

    @pytest.mark.parametrize("move", ["newsletter_test", "newsletter_send"])
    def it_refuses_a_test_and_a_send_while_it_rebuilds(manager, month, monkeypatch, move):
        monkeypatch.setattr(newsletter, "send_test", lambda *a: pytest.fail("must not test"))
        monkeypatch.setattr(newsletter, "send", lambda *a: pytest.fail("must not send"))
        letter = _letter(month)
        _building(Kind.NEWSLETTER, month)
        client = signed_in(manager)
        assert "data-social-newsletter-send" not in _tab(client, month)
        response = client.post(reverse(f"social:{move}", args=[letter.pk]))
        assert "is being rebuilt" in str(list(get_messages(response.wsgi_request))[0])


def describe_a_catalog_in_the_inbox_and_on_its_page():
    def it_says_it_is_stale_and_builds_again_from_there(r2, manager, month, queued):
        offering = _publish(month.replace(day=5))
        catalog = _catalog(month)
        MonthBuild.objects.create(
            kind=Kind.CATALOG, month=month, built_at=timezone.now(), fingerprint=_print(month, Kind.CATALOG)
        )
        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)
        client = signed_in(manager)
        for url in (reverse("social:inbox"), reverse("social:post", args=[catalog.pk])):
            page = client.get(url).content.decode()
            assert "data-social-build-changed" in page and f'name="next" value="{url}"' in page
        inbox = reverse("social:inbox")
        assert client.post(_build_url(Kind.CATALOG, month), {"next": inbox}).url == inbox

    def it_tells_no_member_and_marks_no_other_post(r2, manager, month):
        catalog = _catalog(month, status=S.SCHEDULED, scheduled_for=month)
        member = signed_in(MemberFactory())
        assert b"data-social-build" not in member.get(reverse("social:post", args=[catalog.pk])).content
        other = make_post()
        assert month_builds.status_of_post(other) is None
        assert month_builds.status_of_post(_catalog(month, status=S.POSTED)) is None
